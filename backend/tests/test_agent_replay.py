from __future__ import annotations

import copy
import json
import socket
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from backend.app.core import config
from backend.app.services import llm_verdict, model_health, page_fetcher
from backend.app.services.agent_replay import (
    RecordedBoundaries,
    fingerprint,
    load_fixture,
    replay_case,
    replay_directory,
)
from backend.app.services.analyze_pipeline import AnalyzePipeline
from backend.scripts.replay_agent import main

FIXTURES = Path(__file__).resolve().parents[2] / "evals" / "agent_replay"


def test_deep_replay_runs_real_tools_and_is_deterministic():
    first = replay_directory(FIXTURES)
    assert first["passed"], [(case["case_id"], case["failures"]) for case in first["cases"]]
    assert first == replay_directory(FIXTURES)
    supported, missing_price, timeout = first["cases"]
    assert supported["claims"][0]["verdict"] == "supported"
    assert "SYNTHESIS_CRITIC_SYSTEM_PROMPT" in [call["template"] for call in supported["model_calls"]]
    assert missing_price["claims"][0]["evidence_gaps"] == ["price"]
    assert "CRITIC_REFINE_SYSTEM_PROMPT" in [call["template"] for call in missing_price["model_calls"]]
    assert any(call["stage"] == "per_claim_retrieval" for call in missing_price["retrieval_calls"])
    assert timeout["model_calls"][1]["outcome"] == "timeout"
    assert len(timeout["page_calls"]) == 1
    assert timeout["claims"][0]["verdict"] == "insufficient"
    assert "judge_claims" in [action["action"] for action in timeout["actions"]]
    assert supported["model_calls"][1]["input_evidence_ids"] == ["q0-museum_notice"]
    assert all(len(call["prompt_sha256"]) == 64 for case in first["cases"] for call in case["model_calls"])
    serialized = json.dumps(first, ensure_ascii=False)
    assert "青岚市" not in serialized
    assert "synthetic-replay-key" not in serialized
    assert "system_prompt" not in serialized
    assert "user_prompt" not in serialized


def test_replay_verdict_date_and_fingerprints_do_not_follow_wall_clock(monkeypatch):
    fixture = load_fixture(FIXTURES / "03_model_timeout.json")
    baseline = replay_case(fixture)

    class FutureDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2040, 1, 1, tzinfo=tz)

    monkeypatch.setattr(llm_verdict, "datetime", FutureDatetime)
    replayed = replay_case(fixture)
    assert baseline["passed"] and replayed["passed"]
    assert replayed == baseline


def test_unrecorded_retrieval_fails_even_when_production_falls_back():
    fixture = load_fixture(FIXTURES / "01_supported.json")
    fixture["retrieval"].pop()
    result = replay_case(fixture)
    assert not result["passed"]
    assert any(error.startswith("unrecorded_retrieval:") for error in result["failures"])


def test_unrecorded_model_call_and_unused_response_fail():
    fixture = load_fixture(FIXTURES / "01_supported.json")
    missing = copy.deepcopy(fixture)
    missing["completions"].pop()
    assert any(error.startswith("unrecorded_model_call:") for error in replay_case(missing)["failures"])
    fixture["completions"].append(fixture["completions"][-1])
    assert "unconsumed_model_responses" in replay_case(fixture)["failures"]


def test_wrong_gold_is_not_silently_accepted():
    fixture = load_fixture(FIXTURES / "01_supported.json")
    claim = next(iter(fixture["expected"]["claims"]))
    fixture["expected"]["claims"][claim] = "refuted"
    result = replay_case(fixture)
    assert not result["passed"]
    assert any(error.startswith("verdict_mismatch:") for error in result["failures"])


@pytest.mark.parametrize(("cited", "missing"), [
    ((0, 1), ()),
    ((2, 3), ()),
    ((0, 2), ((1, 1), (2, 3))),
])
def test_replay_requires_one_complete_alternative_group(cited, missing):
    fixture = load_fixture(FIXTURES / "01_supported.json")
    claim, = fixture["completions"][1]["response"]["claims"]
    entry, = claim["evidence"]
    quotes = [entry["quote"], "维护工作已经完成", "2026年9月2日起恢复开放。", "青岚市博物馆公告"]
    citations = [{"source_id": "museum_notice", "quote": quote} for quote in quotes]
    fixture["expected"]["citation_groups"][claim["claim"]] = [citations[:2], citations[2:]]
    claim["evidence"] = [entry | {"quote": quotes[index]} for index in cited]

    result = replay_case(fixture)

    assert result["passed"] == (not missing)
    assert result["failures"] == [
        f"citation_quote_or_anchor_mismatch:{fingerprint(claim['claim'])}:{group}:museum_notice:{fingerprint(quotes[index])}"
        for group, index in missing
    ]


def test_replay_rejects_a_wrong_quote_from_the_right_url():
    fixture = load_fixture(FIXTURES / "01_supported.json")
    claim, = fixture["completions"][1]["response"]["claims"]
    evidence, = claim["evidence"]
    expected_quote = evidence["quote"]
    evidence["quote"] = "维护工作已经完成"

    result = replay_case(fixture)

    assert not result["passed"]
    assert result["claims"][0]["verdict"] == "supported"
    assert result["output_evidence_ids"] == ["museum_notice"]
    assert result["failures"] == [
        f"citation_quote_or_anchor_mismatch:{fingerprint(claim['claim'])}:1:museum_notice:{fingerprint(expected_quote)}"
    ]
    serialized = json.dumps(result, ensure_ascii=False)
    assert all(text not in serialized for text in (claim["claim"], expected_quote, evidence["quote"], fixture["sources"][0]["url"]))


@pytest.mark.parametrize("anchor_update", [{"quote_start": 0}, {"snapshot_id": "0" * 64}, {"quote_status": "unmatched"}])
def test_replay_checks_report_snapshot_and_offsets(monkeypatch, anchor_update):
    fixture = load_fixture(FIXTURES / "01_supported.json")
    analyze = AnalyzePipeline.analyze

    def corrupt_anchor(self, request):
        report = analyze(self, request)
        claim, = report.claim_results
        evidence, = claim.evidence
        claim.evidence = [evidence.model_copy(update=anchor_update)]
        return report

    monkeypatch.setattr(AnalyzePipeline, "analyze", corrupt_anchor)
    result = replay_case(fixture)
    assert not result["passed"]
    assert [failure.split(":")[0] for failure in result["failures"]] == ["citation_quote_or_anchor_mismatch"]


def test_replay_rejects_a_citation_attached_to_another_claim(monkeypatch):
    fixture = load_fixture(FIXTURES / "01_supported.json")
    other_claim = "青岚市博物馆完成了维护。"
    fixture["expected"]["claims"][other_claim] = "supported"
    analyze = AnalyzePipeline.analyze

    def move_citation(self, request):
        report = analyze(self, request)
        primary, = report.claim_results
        other = primary.model_copy(update={"claim": other_claim})
        report.claim_results = [primary.model_copy(update={"evidence": []}), other]
        return report

    monkeypatch.setattr(AnalyzePipeline, "analyze", move_citation)
    result = replay_case(fixture)
    assert not result["passed"]
    assert [claim["verdict"] for claim in result["claims"]] == ["supported", "supported"]
    assert result["output_evidence_ids"] == ["museum_notice"]
    claim, = fixture["expected"]["citation_groups"]
    quote = fixture["expected"]["citation_groups"][claim][0][0]["quote"]
    assert result["failures"] == [f"citation_not_linked_to_claim:{fingerprint(claim)}:1:museum_notice:{fingerprint(quote)}"]


def test_replay_distinguishes_sources_never_returned_by_provider():
    fixture = load_fixture(FIXTURES / "01_supported.json")
    source, = fixture["sources"]
    fixture["sources"].append(source | {"result_id": "other_notice", "url": "https://museum.example.org/other"})
    claim, = fixture["expected"]["citation_groups"]
    citation = fixture["expected"]["citation_groups"][claim][0][0]
    citation["source_id"] = "other_notice"

    result = replay_case(fixture)

    assert not result["passed"]
    assert result["failures"] == [
        f"citation_provider_not_returned:{fingerprint(claim)}:1:other_notice:{fingerprint(citation['quote'])}"
    ]


def test_unrecorded_http_is_blocked_before_any_transport():
    original_complete = RecordedBoundaries.complete

    def unexpected_http(boundaries, **kwargs):
        try:
            httpx.get("https://unrecorded.invalid/private")
        except Exception:
            pass
        return original_complete(boundaries, **kwargs)

    with patch.object(RecordedBoundaries, "complete", unexpected_http):
        result = replay_case(load_fixture(FIXTURES / "01_supported.json"))
    assert not result["passed"]
    assert "unrecorded_http_request" in result["failures"]


def test_replay_restores_settings_network_and_process_state(monkeypatch):
    original_settings = config.get_settings
    original_connect = socket.socket.connect
    original_cache = page_fetcher._cache
    original_registry = model_health._registry
    monkeypatch.setenv("LLM_API_KEY", "must-not-be-read")
    monkeypatch.setenv("LLM_BASE_URL", "https://must-not-be-read.invalid")
    result = replay_case(load_fixture(FIXTURES / "01_supported.json"))
    assert result["passed"]
    assert config.get_settings is original_settings
    assert socket.socket.connect is original_connect
    assert page_fetcher._cache is original_cache
    assert model_health._registry is original_registry
    assert "must-not-be-read" not in json.dumps(result)
    from backend.app.services.claim_correction import get_settings as correction_settings
    assert correction_settings is original_settings


def test_fixture_requires_synthetic_declaration_and_directory_is_not_empty(tmp_path):
    fixture = tmp_path / "unsafe.json"
    fixture.write_text(json.dumps({"synthetic": False}), encoding="utf-8")
    with pytest.raises(ValueError, match="synthetic"):
        load_fixture(fixture)
    with pytest.raises(ValueError, match="No agent replay"):
        replay_directory(tmp_path / "missing")


@pytest.mark.parametrize(("groups", "message"), [
    (None, "must name expected claims"),
    ([], "at least one alternative"),
    ([[]], "at least one citation"),
    ([[{"source_id": "museum_notice"}]], "must specify source_id and quote"),
    ([[{"source_id": "unknown_id", "quote": "维护工作已经完成"}]], "must reference a recorded source ID"),
    ([[{"source_id": "museum_notice", "quote": " "}]], "must be nonempty text"),
    ([[{"source_id": "museum_notice", "quote": "未经录制的片段"}]], "must occur verbatim"),
    ([[{"source_id": "museum_notice", "quote": "维护工作已经完成"}] * 2], "Duplicate citation"),
])
def test_fixture_rejects_invalid_citation_groups(tmp_path, groups, message):
    fixture = load_fixture(FIXTURES / "01_supported.json")
    claim, = fixture["expected"]["claims"]
    fixture["expected"]["citation_groups"] = {claim: groups} if groups is not None else {"unknown claim": []}
    path = tmp_path / "case.json"
    path.write_text(json.dumps(fixture), encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_fixture(path)


def test_fixture_accepts_quotes_in_recorded_page_text(tmp_path):
    fixture = load_fixture(FIXTURES / "03_model_timeout.json")
    claim, = fixture["expected"]["claims"]
    fixture["expected"]["citation_groups"] = {
        claim: [[{"source_id": "museum_booking", "quote": "预约成功后保管好二维码。"}]],
    }
    path = tmp_path / "case.json"
    path.write_text(json.dumps(fixture), encoding="utf-8")
    assert load_fixture(path) == fixture


def test_cli_json_and_nonzero_failure_exit(tmp_path, monkeypatch, capsys):
    output = tmp_path / "result.json"
    monkeypatch.setattr(sys, "argv", ["replay_agent", "--dir", str(FIXTURES), "--output", str(output), "--json"])
    assert main() == 0
    assert json.loads(capsys.readouterr().out) == json.loads(output.read_text())
    wrong = load_fixture(FIXTURES / "01_supported.json")
    claim, = wrong["expected"]["citation_groups"]
    wrong["expected"]["citation_groups"][claim][0][0]["quote"] = "维护工作已经完成"
    fixture_dir = tmp_path / "fixtures"
    fixture_dir.mkdir()
    (fixture_dir / "case.json").write_text(json.dumps(wrong), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["replay_agent", "--dir", str(fixture_dir), "--json"])
    assert main() == 1
    result = json.loads(capsys.readouterr().out)
    assert not result["passed"]
    assert result["cases"][0]["failures"][0].startswith("citation_quote_or_anchor_mismatch:")
