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
from backend.app.services import agent_replay, llm_verdict, model_health, page_fetcher
from backend.app.services.agent_replay import (
    RecordedBoundaries,
    fingerprint,
    load_fixture,
    replay_case,
    replay_directory,
)
from backend.app.services.analyze_pipeline import AnalyzePipeline
from backend.app.services.evidence_context import build_evidence_prompt
from backend.scripts.replay_agent import main

FIXTURES = Path(__file__).resolve().parents[2] / "evals" / "agent_replay"


def test_deep_replay_runs_real_tools_and_is_deterministic():
    first = replay_directory(FIXTURES)
    assert first["passed"], [(case["case_id"], case["failures"]) for case in first["cases"]]
    assert first == replay_directory(FIXTURES)
    assert first["citation_coverage_counts"] == {
        stage: {"hits": 4, "denominator": 4, "unknown": 0}
        for stage in ("candidate", "visible", "cited")
    }
    supported, missing_price, timeout, refuted, conflicting = first["cases"]
    assert refuted["claims"][0]["verdict"] == "refuted"
    assert conflicting["claims"][0]["verdict"] == "conflicting"
    assert supported["claims"][0]["verdict"] == "supported"
    assert missing_price["citation_coverage"]["items"] == []
    for case, total in [(supported, 1), (conflicting, 2), (timeout, 0)]:
        coverage = case["citation_coverage"]
        assert len(coverage["items"]) == total
        assert coverage["counts"] == {
            stage: {"hits": total, "denominator": total, "unknown": 0}
            for stage in ("candidate", "visible", "cited")
        }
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


@pytest.mark.parametrize("structured", [True, False])
def test_deep_replay_rejects_a_directory_citation_after_critic_downgrade(structured):
    fixture = load_fixture(FIXTURES / "02_missing_price.json")
    directory = "museum_directory"
    fixture["sources"].append({
        "result_id": directory,
        "title": "青岚市博物馆周三免费开放与门票价格索引",
        "url": "https://directory.example.org/museum/opening-information.html",
        "source_name": "青岚城市服务",
        "published_at": "2026-09-01T10:00:00+08:00",
        "snippet": "",
        "source_tier": "A",
        "source_category": "mainstream_media",
        "independence_key": "directory.example.org",
    })
    for retrieval in fixture["retrieval"]:
        if retrieval["stage"] == "retrieval_initial":
            retrieval["source_ids"].append(directory)

    directory_id = f"q0-{directory}"
    citations = (
        {"evidence": [{"result_id": directory_id, "stance": "supports", "quote": "周三免费开放"}]}
        if structured else {"evidence_result_ids": [directory_id]}
    )
    fixture["completions"][4]["response"]["refined_claims"] = [
        {"index": 0, "verdict": "supported", "confidence": "high", **citations},
    ]

    result = replay_case(fixture)

    first_pass, critic, refine = result["model_calls"][2:5]
    assert first_pass["output_evidence_ids"] == ["q0-museum_hours"]
    assert critic["template"] == "SYNTHESIS_CRITIC_SYSTEM_PROMPT"
    assert refine["template"] == "CRITIC_REFINE_SYSTEM_PROMPT"
    assert directory_id in refine["input_evidence_ids"]
    assert refine["output_evidence_ids"] == [directory_id]
    assert result["claims"][0]["verdict"] == "insufficient"
    assert result["output_evidence_ids"] == ["museum_hours"]
    assert result["passed"], result["failures"]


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
    coverage = result["citation_coverage"]
    assert coverage["counts"]["cited"] == {"hits": 2, "denominator": 4, "unknown": 0}
    assert [(item["group"], item["quote_sha256"], item["cited"]) for item in coverage["items"]] == [
        (index // 2 + 1, fingerprint(quote), "hit" if index in cited else "miss")
        for index, quote in enumerate(quotes)
    ]
    assert result["failures"] == [
        f"citation_quote_or_anchor_mismatch:{fingerprint(claim['claim'])}:{group}:museum_notice:{fingerprint(quotes[index])}"
        for group, index in missing
    ]


@pytest.mark.parametrize(("filename", "index", "wrong_stance"), [
    ("01_supported.json", 0, "refutes"),
    ("04_refuted.json", 0, "supports"),
    ("05_conflicting.json", 1, "supports"),
])
def test_cli_rejects_reversed_stance_with_unchanged_verdict_and_quote(
    tmp_path, monkeypatch, capsys, filename, index, wrong_stance,
):
    fixture = json.loads((FIXTURES / filename).read_text(encoding="utf-8"))
    claim, = fixture["completions"][1]["response"]["claims"]
    claim["evidence"][index]["stance"] = wrong_stance
    citation = fixture["expected"]["citation_groups"][claim["claim"]][0][index]
    path = tmp_path / filename
    monkeypatch.setattr(sys, "argv", ["replay_agent", "--dir", str(tmp_path), "--json"])

    path.write_text(json.dumps(fixture), encoding="utf-8")
    assert main() == 1
    result, = json.loads(capsys.readouterr().out)["cases"]
    assert result["claims"][0]["verdict"] == claim["verdict"]
    assert result["failures"] == [
        f"citation_stance_mismatch:{fingerprint(claim['claim'])}:1:{citation['source_id']}:{fingerprint(citation['quote'])}"
    ]

    # The same recording still passes when a legacy gold citation has no stance assertion.
    del citation["stance"]
    path.write_text(json.dumps(fixture), encoding="utf-8")
    assert main() == 0
    legacy, = json.loads(capsys.readouterr().out)["cases"]
    assert legacy["failures"] == []
    assert legacy["claims"] == result["claims"]
    assert legacy["output_evidence_ids"] == result["output_evidence_ids"]


@pytest.mark.parametrize(("filename", "wrong_verdict"), [
    ("01_supported.json", "refuted"),
    ("04_refuted.json", "supported"),
    ("04_refuted.json", "insufficient"),
    ("05_conflicting.json", "insufficient"),
])
def test_replay_rejects_wrong_verdict_even_with_correct_citations(monkeypatch, filename, wrong_verdict):
    fixture = load_fixture(FIXTURES / filename)
    analyze = AnalyzePipeline.analyze

    def change_report_verdict(self, request):
        report = analyze(self, request)
        claim, = report.claim_results
        claim.verdict = wrong_verdict
        return report

    monkeypatch.setattr(AnalyzePipeline, "analyze", change_report_verdict)
    result = replay_case(fixture)

    assert not result["passed"]
    assert result["claims"][0]["verdict"] == wrong_verdict
    claim, = fixture["expected"]["claims"]
    assert result["failures"] == [f"verdict_mismatch:{fingerprint(claim)}"]
    assert result["citation_coverage"]["items"][0]["cited"] == "hit"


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


def test_replay_distinguishes_truncated_passage_from_visible_wrong_quote():
    fixture = load_fixture(FIXTURES / "01_supported.json")
    claim, = fixture["expected"]["citation_groups"]
    citation = fixture["expected"]["citation_groups"][claim][0][0]
    fixture["sources"][0]["snippet"] += "其他事项。" * 100 + "最终确认日期。"
    citation["quote"] = "最终确认日期。"
    truncated = replay_case(fixture)
    citation["quote"] = "维护工作已经完成"
    visible = replay_case(fixture)

    for result in (truncated, visible):
        assert result["model_calls"][1]["input_evidence_ids"] == ["q0-museum_notice"]
        assert result["failures"][0].startswith("citation_quote_or_anchor_mismatch:")
        assert result["claims"][0]["verdict"] == "supported"
    assert truncated["citation_coverage"]["items"][0]["visible"] == "miss"
    assert visible["citation_coverage"]["items"][0]["visible"] == "hit"
    for result in (truncated, visible):
        item, = result["citation_coverage"]["items"]
        assert item["candidate"] == "hit"
        assert item["cited"] == "miss"


@pytest.mark.parametrize("both_visible", [True, False])
def test_replay_does_not_credit_identical_text_from_a_different_source(both_visible):
    fixture = load_fixture(FIXTURES / "01_supported.json")
    source, = fixture["sources"]
    fixture["sources"].append(source | {
        "result_id": "other_notice", "url": "https://other.example.org/notice",
        "independence_key": "other.example.org", "snippet": "另有公告，" + source["snippet"],
    })
    if not both_visible:
        # The provider returns identical text, but deduplication retains only the first URL.
        fixture["sources"][1]["snippet"] = source["snippet"]
    fixture["retrieval"][0]["source_ids"].append("other_notice")
    claim, = fixture["expected"]["citation_groups"]
    citation = fixture["expected"]["citation_groups"][claim][0][0]
    citation["source_id"] = "other_notice"
    result = replay_case(fixture)
    assert result["output_evidence_ids"] == ["museum_notice"]
    assert result["model_calls"][1]["input_evidence_ids"] == (
        ["q0-museum_notice", "q0-other_notice"] if both_visible else ["q0-museum_notice"]
    )
    assert result["citation_coverage"]["items"] == [{
        "claim_sha256": fingerprint(claim), "group": 1, "source_id": "other_notice",
        "quote_sha256": fingerprint(citation["quote"]), "candidate": "hit",
        "visible": "hit" if both_visible else "miss",
        "cited": "miss", "citation_failure": "citation_not_linked_to_claim",
    }]


def test_replay_scopes_passages_to_the_refined_claim_without_extra_calls():
    fixture = load_fixture(FIXTURES / "01_supported.json")
    source, = fixture["sources"]
    claim, = fixture["expected"]["claims"]
    other = "博物馆周末开放。"
    quote = "每周六开放。"
    # The initial query selects the announcement. Only the weekend claim's
    # refinement query selects the later passage with the annotated quote.
    source["snippet"] += "其他事项。" * 100 + other * 3 + quote
    fixture["expected"]["claims"][other] = "supported"
    calls = fixture["completions"]
    original, = calls[1]["response"]["claims"]
    calls[1]["response"]["claims"].append(original | {"claim": other})
    calls[2]["response"]["revisions"].append({"index": 1, "keep": False, "reason": "核实周末开放时间"})
    calls[3]["response"].append({"correction": None})
    calls.insert(3, {
        "template": "CRITIC_REFINE_SYSTEM_PROMPT",
        "response": {"refined_claims": [{
            "index": 1, "verdict": "supported", "confidence": "high",
            "evidence": [original["evidence"][0] | {"quote": quote}],
        }]},
    })
    baseline = replay_case(fixture)
    assert baseline["passed"]
    fixture["expected"]["citation_groups"] = {
        text: [[{"source_id": source["result_id"], "quote": quote}]] for text in (claim, other)
    }
    result = replay_case(fixture)
    for key in ("model_calls", "model_call_count", "retrieval_calls", "page_calls"):
        assert result[key] == baseline[key]
    assert result["model_calls"][3]["template"] == "CRITIC_REFINE_SYSTEM_PROMPT"
    assert result["failures"] == [
        f"citation_quote_or_anchor_mismatch:{fingerprint(claim)}:1:museum_notice:{fingerprint(quote)}"
    ]
    coverage = result["citation_coverage"]
    assert [(item["claim_sha256"], item["candidate"], item["visible"], item["cited"])
            for item in coverage["items"]] == [
        (fingerprint(claim), "hit", "miss", "miss"), (fingerprint(other), "hit", "hit", "hit"),
    ]
    assert coverage["counts"]["visible"] == {"hits": 1, "denominator": 2, "unknown": 0}


def test_visible_passages_maps_batched_page_excerpts_to_the_recorded_source():
    source, = load_fixture(FIXTURES / "01_supported.json")["sources"]
    claim = "博物馆周末开放。"
    quote = "每周六开放。"
    rid = "b1-q0-museum_notice"
    prompt = build_evidence_prompt(
        context={"flagged_claims": [{"claim": claim, "index": 0}]},
        hits=[source | {"result_id": rid}], fetched_bodies={rid: quote},
        query=claim, system_prompt="refine", context_limit=32000, output_reserve=4096,
        playbooks=[], layered=True,
    )
    scope, passages = agent_replay._visible_passages([("CRITIC_REFINE_SYSTEM_PROMPT", prompt)])[0]
    assert scope == {claim}
    assert passages[source["result_id"], source["url"]] == [source["snippet"], quote]


def test_replay_distinguishes_unknown_stages_from_observed_misses(monkeypatch):
    fixture = load_fixture(FIXTURES / "01_supported.json")
    fixture["retrieval"].pop()
    fixture["retrieval"][0]["source_ids"] = []
    fixture["retrieval"][1]["source_ids"] = []
    analyze = AnalyzePipeline.analyze

    def interrupted(self, request):
        analyze(self, request)
        raise RuntimeError("interrupted")

    monkeypatch.setattr(AnalyzePipeline, "analyze", interrupted)
    result = replay_case(fixture)
    assert "pipeline_exception:RuntimeError" in result["failures"]
    assert any(not call["recorded"] for call in result["retrieval_calls"])
    assert result["citation_coverage"]["counts"] == {
        stage: {"hits": 0, "denominator": 0, "unknown": 1}
        for stage in ("candidate", "visible", "cited")
    }
    item, = result["citation_coverage"]["items"]
    assert item["citation_failure"] is None


def test_replay_distinguishes_sources_never_returned_by_provider():
    fixture = load_fixture(FIXTURES / "01_supported.json")
    source, = fixture["sources"]
    fixture["sources"].append(source | {"result_id": "other_notice", "url": "https://museum.example.org/other"})
    claim, = fixture["expected"]["citation_groups"]
    citation = fixture["expected"]["citation_groups"][claim][0][0]
    citation["source_id"] = "other_notice"

    result = replay_case(fixture)

    assert not result["passed"]
    item, = result["citation_coverage"]["items"]
    assert (item["candidate"], item["visible"], item["cited"]) == ("miss", "miss", "miss")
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
    original_page_reads = page_fetcher._page_reads.get()
    original_registry = model_health._registry
    monkeypatch.setenv("LLM_API_KEY", "must-not-be-read")
    monkeypatch.setenv("LLM_BASE_URL", "https://must-not-be-read.invalid")
    result = replay_case(load_fixture(FIXTURES / "01_supported.json"))
    assert result["passed"]
    assert config.get_settings is original_settings
    assert socket.socket.connect is original_connect
    assert page_fetcher._page_reads.get() is original_page_reads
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
    ([[{"source_id": "museum_notice", "quote": "维护工作已经完成", "stance": "supported"}]], "invalid stance"),
    ([[{"source_id": "museum_notice", "quote": "维护工作已经完成", "stance": None}]], "invalid stance"),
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


@pytest.mark.parametrize(("filename", "reason", "error"), [
    ("03-duplicate.json", "duplicate_evidence_id", "ValueError"),
    ("04-unknown.json", "unknown_citation_source", "ValueError"),
    ("05-bad\n\x1b[2J‮.json", "invalid_json", "JSONDecodeError"),
    ("06-unsafe.json", "non_synthetic_fixture", "ValueError"),
    ("07-encoding.json", "invalid_encoding", "UnicodeDecodeError"),
    ("08-unreadable.json", "fixture_read_error", "IsADirectoryError"),
    ("09-shape.json", "invalid_fixture", "AttributeError"),
    ("10-nesting.json", "invalid_json", "RecursionError"),
])
def test_cli_reports_fixture_load_failure(tmp_path, monkeypatch, capsys, filename, reason, error):
    fixture_dir = tmp_path / "fixtures"
    fixture_dir.mkdir()
    output = tmp_path / "result.json"
    path = fixture_dir / filename
    if error == "JSONDecodeError":
        path.write_text('{"synthetic": true, "body": "private-content"', encoding="utf-8")
    elif error == "RecursionError":
        path.write_text("[" * 10_000 + "0" + "]" * 10_000, encoding="utf-8")
    elif reason == "invalid_encoding":
        path.write_bytes(b"\xffprivate-content")
    elif reason == "fixture_read_error":
        path.mkdir()
    else:
        fixture = load_fixture(FIXTURES / "01_supported.json")
        fixture["id"] = "private-content"
        if reason == "duplicate_evidence_id":
            fixture["sources"].append(fixture["sources"][0])
        elif reason == "unknown_citation_source":
            claim, = fixture["expected"]["citation_groups"]
            fixture["expected"]["citation_groups"][claim][0][0]["source_id"] = "private-content"
        elif reason == "invalid_fixture":
            fixture["pages"] = ["private-content"]
        else:
            fixture["synthetic"] = False
        path.write_text(json.dumps(fixture), encoding="utf-8")

    display_name = r"05-bad\n\x1b[2J\u" "202e.json" if error == "JSONDecodeError" else filename
    expected = {
        "passed": False,
        "error": error,
        "diagnostic": {"stage": "fixture_load", "file": display_name, "reason": reason},
    }
    argv = ["replay_agent", "--dir", str(fixture_dir), "--output", str(output)]
    monkeypatch.setattr(sys, "argv", argv)
    assert main() == 1
    text = capsys.readouterr()
    assert text.out == f"Agent replay: fixture_load {display_name}: {reason}\n"
    assert text.err == ""
    serialized = output.read_text(encoding="utf-8")
    assert json.loads(serialized) == expected

    monkeypatch.setattr(sys, "argv", [*argv, "--json"])
    assert main() == 1
    machine = capsys.readouterr()
    assert machine.out == serialized == output.read_text(encoding="utf-8")
    assert machine.err == ""


def test_directory_loads_and_runs_in_order_until_first_load_failure(tmp_path, monkeypatch):
    for name in ("04.json", "03.json", "01.json", "02.json"):
        (tmp_path / name).touch()
    calls = []

    def load(path):
        calls.append(("load", path.name))
        if path.name == "03.json":
            raise KeyError("private-content")
        return path.name

    def run(name):
        calls.append(("run", name))
        return {"passed": False}

    monkeypatch.setattr(agent_replay, "load_fixture", load)
    monkeypatch.setattr(agent_replay, "replay_case", run)
    with pytest.raises(ValueError, match=r"03\.json: invalid_fixture"):
        replay_directory(tmp_path)
    assert calls == [
        ("load", "01.json"), ("run", "01.json"),
        ("load", "02.json"), ("run", "02.json"),
        ("load", "03.json"),
    ]


@pytest.mark.parametrize("with_fixture", [False, True], ids=["empty", "runtime-error"])
def test_cli_preserves_error_without_fixture_load_context(tmp_path, monkeypatch, capsys, with_fixture):
    if with_fixture:
        fixture = load_fixture(FIXTURES / "01_supported.json")
        (tmp_path / "case.json").write_text(json.dumps(fixture), encoding="utf-8")

        def fail_run(_fixture):
            raise ValueError("private runtime details")

        monkeypatch.setattr(agent_replay, "replay_case", fail_run)
    argv = ["replay_agent", "--dir", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", argv)
    assert main() == 1
    assert capsys.readouterr().out == "Agent replay: 0/0 passed\n"

    monkeypatch.setattr(sys, "argv", [*argv, "--json"])
    assert main() == 1
    result = capsys.readouterr()
    assert json.loads(result.out) == {"passed": False, "error": "ValueError"}
    assert result.err == ""
