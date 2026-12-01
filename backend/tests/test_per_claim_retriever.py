from __future__ import annotations

import pytest

from backend.app.models.schemas import ClaimItem, ClaimResult, EvidenceGap, NormalizedEvent
from backend.app.services.per_claim_retriever import _build_focused_query, _claim_needs_retrieval
from backend.app.services.retrieval_models import RetrievalBundle, SearchResult


def _make_bundle(evidence_grade: str = "D") -> RetrievalBundle:
    """Create a minimal RetrievalBundle for testing."""
    return RetrievalBundle(
        query="test query",
        provider_name="mock",
        canonical_results=(),
    )


# ---------------------------------------------------------------------------
# _build_focused_query tests
# ---------------------------------------------------------------------------


def test_build_focused_query_with_numbers():
    """When the claim contains numbers, _build_focused_query should produce a
    number-verification query extracting subject + place + numbers."""
    query = _build_focused_query("拼多多在雄安买了5栋楼")

    # Should extract subject "拼多多", place "雄安", and number "5栋"
    assert "拼多多" in query
    assert "雄安" in query
    assert "5栋" in query


def test_build_focused_query_with_numbers_multiple():
    """When claim has multiple numbers, all relevant terms are kept."""
    query = _build_focused_query("拼多多在雄安买了5栋楼招了6000人")

    assert "拼多多" in query
    assert "雄安" in query
    # At least one number should appear
    assert "5栋" in query or "6000人" in query


def test_build_focused_query_without_numbers():
    """Without numbers, filler words are stripped but entities/actions kept."""
    query = _build_focused_query("据称滨海地铁可能全线停运")

    # Filler words like "据称" and "可能" should be stripped
    assert "据称" not in query
    assert "可能" not in query
    # Entity and action words should be preserved
    assert "滨海地铁" in query
    assert "全线停运" in query


def test_build_focused_query_strips_question_filler():
    """Question-style filler like '是不是' and '有没有' should be stripped."""
    query = _build_focused_query("是不是有人说北川中学即将停课")

    assert "是不是" not in query
    assert "有人说" not in query
    assert "即将" not in query
    # Core content preserved
    assert "北川中学" in query
    assert "停课" in query


def test_build_focused_query_short_input_preserved():
    """If after stripping the result is too short (< 6 chars), the original
    claim text is used as the query."""
    query = _build_focused_query("据说是真的")

    # After stripping "据说" the remainder is too short, so original text is used
    assert len(query) >= 5


# ---------------------------------------------------------------------------
# _claim_needs_retrieval tests
# ---------------------------------------------------------------------------


def test_claim_needs_retrieval_fact_type():
    """Only fact-type claims should return True for needing retrieval."""
    bundle = _make_bundle()

    fact_claim = ClaimItem(claim="拼多多在雄安买了5栋楼。", claim_type="fact")
    assert _claim_needs_retrieval(fact_claim, bundle) is True


def test_claim_needs_retrieval_opinion_type():
    """Opinion-type claims should NOT need retrieval."""
    bundle = _make_bundle()

    opinion_claim = ClaimItem(claim="公司明显在甩锅。", claim_type="opinion")
    assert _claim_needs_retrieval(opinion_claim, bundle) is False


def test_claim_needs_retrieval_prediction_type():
    """Prediction-type claims should NOT need retrieval."""
    bundle = _make_bundle()

    prediction_claim = ClaimItem(claim="预计明年会继续裁员。", claim_type="prediction")
    assert _claim_needs_retrieval(prediction_claim, bundle) is False


def test_claim_needs_retrieval_unverifiable_type():
    """Unverifiable-type claims should NOT need retrieval."""
    bundle = _make_bundle()

    unverifiable_claim = ClaimItem(claim="据内部员工透露有问题。", claim_type="unverifiable")
    assert _claim_needs_retrieval(unverifiable_claim, bundle) is False


# ---------------------------------------------------------------------------
# enrich_retrieval_for_claims tests
# ---------------------------------------------------------------------------


def test_enrich_retrieval_skips_when_no_fact_claims(monkeypatch):
    """enrich_retrieval_for_claims should return the original bundle unchanged
    when there are no fact-type claims to enrich."""
    from backend.app.services.per_claim_retriever import enrich_retrieval_for_claims

    # Suppress progress emissions in tests
    monkeypatch.setattr("backend.app.services.per_claim_retriever.emit_stage", lambda **kwargs: None)
    monkeypatch.setattr("backend.app.services.per_claim_retriever.emit_log", lambda **kwargs: None)

    bundle = RetrievalBundle(
        query="test query",
        provider_name="mock",
        canonical_results=(
            SearchResult(
                case_id="test",
                query="test",
                result_id="r1",
                title="Existing result",
                url="https://example.com/article",
                source_name="News",
                published_at="2026-03-10T10:00:00+08:00",
                snippet="Some content.",
                source_tier="A",
            ),
        ),
    )

    claims = [
        ClaimItem(claim="公司明显在甩锅。", claim_type="opinion"),
        ClaimItem(claim="预计明年会继续裁员。", claim_type="prediction"),
    ]

    event = NormalizedEvent(
        summary="某事件讨论",
        input_type="text_news",
        raw_input="某事件讨论",
    )

    # retrieval_service is not called when there are no fact claims,
    # so we can pass a dummy object
    class DummyRetrievalService:
        pass

    result = enrich_retrieval_for_claims(
        claims=claims,
        retrieval_bundle=bundle,
        retrieval_service=DummyRetrievalService(),
        resolved_event=event,
    )

    # Should return the original bundle unchanged
    assert result is bundle


def _fact(text):
    return ClaimItem(claim=text, claim_type="fact")


def _sr(result_id, source="News"):
    return SearchResult(
        case_id="c", query="q", result_id=result_id, title=f"t-{result_id}",
        url=f"https://example.com/{result_id}", source_name=source,
        published_at="2026-03-10T10:00:00+08:00", snippet="s", source_tier="A",
    )


def _base_bundle():
    return RetrievalBundle(query="q", provider_name="live", canonical_results=(_sr("r0"),))


def _event():
    return NormalizedEvent(summary="e", input_type="text_news", raw_input="e")


def test_per_claim_search_runs_concurrently_and_merges_in_order(monkeypatch):
    import threading
    import time

    from backend.app.services import per_claim_retriever as mod

    monkeypatch.setattr(mod, "emit_stage", lambda **k: None)
    monkeypatch.setattr(mod, "emit_log", lambda **k: None)

    active = {"now": 0, "max": 0}
    lock = threading.Lock()
    counter = {"n": 0}

    class SlowService:
        def retrieve_for_event(self, event, request_context):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
                counter["n"] += 1
                tag = counter["n"]
            time.sleep(0.05)
            with lock:
                active["now"] -= 1
            # A uniquely-identified hit per call so the deduped merge keeps all of them.
            return RetrievalBundle(query="q", provider_name="live", canonical_results=(_sr(f"hit-{tag}"),))

    claims = [_fact("拼多多在雄安买了5栋楼"), _fact("拼多多在雄安招了6000人"), _fact("拼多多迁总部到雄安")]
    result = mod.enrich_retrieval_for_claims(
        claims=claims, retrieval_bundle=_base_bundle(),
        retrieval_service=SlowService(), resolved_event=_event(),
    )
    # If the three queries ran serially, max concurrency would be 1.
    assert active["max"] >= 2, "per-claim queries did not run concurrently"
    # The original result plus the three new hits, merged.
    assert len(result.canonical_results) == 4


def test_focused_queries_preserve_request_retrieval_controls():
    from backend.app.services.per_claim_retriever import enrich_retrieval_for_claims

    contexts = []

    class Service:
        def retrieve_for_event(self, event, request_context):
            contexts.append(request_context)
            return RetrievalBundle(query="focused", provider_name="live", canonical_results=(_sr("new"),))

    controls = {"search_sources": ["baidu"], "disable_official_boost": True,
                "retrieval_cache_only": True, "force_retrieval_query": "stale query"}
    enrich_retrieval_for_claims([_fact("地铁宣布涨价")], _base_bundle(), Service(), _event(), request_context=controls)
    assert contexts[0]["search_sources"] == ["baidu"]
    assert contexts[0]["disable_official_boost"] is True
    assert contexts[0]["retrieval_cache_only"] is True
    assert contexts[0]["force_retrieval_query"] != "stale query"
    assert controls["force_retrieval_query"] == "stale query"


def test_focused_queries_rotate_without_starving_unchecked_claims():
    from backend.app.services.per_claim_retriever import enrich_retrieval_for_claims

    selected = []

    class Service:
        def retrieve_for_event(self, event, request_context):
            selected.append(request_context["force_retrieval_query"])
            return RetrievalBundle(query="focused", provider_name="live", canonical_results=(_sr(str(len(selected))),))

    claims = [_fact(f"博物馆{index}门票免费") for index in range(3)] + [_fact("未被核查的声明")]
    results = [ClaimResult(claim=claim.claim, claim_type="fact", verdict="supported", confidence="high",
                           notes="", evidence_gaps=[EvidenceGap(dimension="price", description="票价待核实",
                                                                   suggested_queries=[f"缺口{index}"])])
               for index, claim in enumerate(claims[:3])]
    results.append(ClaimResult(claim=claims[3].claim, claim_type="fact", verdict="insufficient", confidence="low", notes=""))
    searched = set()
    for iteration in range(2):
        enrich_retrieval_for_claims(claims, _base_bundle(), Service(), _event(), iteration=iteration,
                                    claim_results=results, searched_claims=searched)
    assert any("未被核查的声明" in query for query in selected)
    assert searched == {claim.claim for claim in claims}


def test_refinement_rounds_deduplicate_queries_and_prioritize_unsearched_claims():
    from backend.app.services.per_claim_retriever import enrich_retrieval_for_claims

    queries = []

    class Service:
        def retrieve_for_event(self, event, request_context):
            query = request_context["force_retrieval_query"]
            queries.append(query)
            return RetrievalBundle(query=query)

    suggestions = [
        ["共同 公告", "票价一"], ["共同  公告", "票价二"],
        ["运营时间", "开放时间"], ["共同 公告", "首查票价"],
    ]
    claims = [_fact(f"待核声明{index}") for index in range(len(suggestions))]
    results = [ClaimResult(
        claim=claim.claim, claim_type="fact", verdict="supported", confidence="high", notes="",
        evidence_gaps=[EvidenceGap(dimension="price", description="票价待核实", suggested_queries=options)],
    ) for claim, options in zip(claims, suggestions, strict=True)]
    searched = set()
    attempted = set()
    bundle = _base_bundle()
    for iteration, expected in enumerate([{"共同 公告", "运营时间"}, {"首查票价", "票价一", "票价二"}, {"开放时间"}]):
        queries.clear()
        assert enrich_retrieval_for_claims(
            claims, bundle, Service(), _event(), iteration=iteration, claim_results=results,
            searched_claims=searched, attempted_queries=attempted,
        ) is bundle
        assert len(queries) == len(expected)
        assert set(queries) == expected


@pytest.mark.parametrize("text,previous_query,expected", [
    ("博物馆临时关闭", "博物馆临时关闭 真实数量", ["博物馆临时关闭 官方回应"]),
    ("博物馆临时关闭" * 10, "博物馆临时关闭" * 10, []),
])
def test_refinement_query_angles_skip_repeated_options(text, previous_query, expected):
    from backend.app.services.per_claim_retriever import enrich_retrieval_for_claims

    queries = []

    class Service:
        def retrieve_for_event(self, event, request_context):
            query = request_context["force_retrieval_query"]
            queries.append(query)
            return RetrievalBundle(query=query)

    bundle = _base_bundle()
    outcome = ClaimResult(claim=text, claim_type="fact", verdict="insufficient", confidence="low", notes="")
    result = enrich_retrieval_for_claims(
        [_fact(text)], bundle, Service(), _event(), iteration=1, claim_results=[outcome],
        attempted_queries={previous_query},
    )
    assert result is bundle
    assert queries == expected


def test_enrich_preserves_existing_ids_and_pins_new_collisions():
    from backend.app.services.per_claim_retriever import enrich_retrieval_for_claims

    original = _sr("q0-web-1")
    new = SearchResult(case_id="c", query="q", result_id="q0-web-1", title="Other story",
                       url="https://example.com/other", source_name="News", source_tier="A",
                       published_at="", snippet="unrelated")

    class Service:
        def retrieve_for_event(self, event, request_context):
            return RetrievalBundle(query="focused", provider_name="live", canonical_results=(new,))

    result = enrich_retrieval_for_claims([_fact("新消息")],
                                        RetrievalBundle(query="q", provider_name="live", canonical_results=(original,)),
                                        Service(), _event())
    assert original.result_id in [item.result_id for item in result.canonical_results]
    assert len({item.result_id for item in result.canonical_results}) == 2
    assert any(item.url == new.url for item in result.canonical_results)


def test_enrich_preserves_existing_canonical_on_duplicate_url():
    from dataclasses import replace

    from backend.app.services.per_claim_retriever import enrich_retrieval_for_claims

    original = replace(_sr("old"), source_tier="C")
    duplicate = replace(original, result_id="incoming", source_tier="S", snippet="新的摘要")

    class Service:
        def retrieve_for_event(self, event, request_context):
            return RetrievalBundle(query="focused", provider_name="live", canonical_results=(duplicate,))

    result = enrich_retrieval_for_claims([_fact("新消息")],
                                        RetrievalBundle(query="q", provider_name="live", canonical_results=(original,)),
                                        Service(), _event())
    assert len(result.canonical_results) == 1
    assert result.canonical_results[0].result_id == original.result_id
    assert result.canonical_results[0].snippet == "新的摘要"


def test_incoming_merged_ids_cannot_replace_unrelated_existing_source():
    from dataclasses import replace

    from backend.app.services.per_claim_retriever import enrich_retrieval_for_claims

    old = replace(_sr("q0-pw-1"), source_tier="C")
    official = replace(_sr("q0-pw-2"), source_tier="S", merged_result_ids=(old.result_id,))

    class Service:
        def retrieve_for_event(self, event, request_context):
            return RetrievalBundle(query="focused", provider_name="live", canonical_results=(official,))

    merged = enrich_retrieval_for_claims([_fact("新的官方公告")],
                                         RetrievalBundle(query="q", provider_name="live", canonical_results=(old,)),
                                         Service(), _event())
    assert {item.url for item in merged.canonical_results} == {old.url, official.url}
    assert len({item.result_id for item in merged.canonical_results}) == 2
    assert any(item.url == official.url and item.source_tier == "S" for item in merged.canonical_results)


def test_stronger_original_replaces_cross_url_repost_without_aliasing_body():
    from dataclasses import replace

    from backend.app.services.per_claim_retriever import enrich_retrieval_for_claims

    repost = replace(_sr("old"), title="公共公告", source_name="聚合转发", source_tier="C",
                     snippet="相同原文正文" * 10)
    original = replace(repost, result_id="new", url="https://official.example.org/original",
                       source_name="政府机构", source_tier="S")

    class Service:
        def retrieve_for_event(self, event, request_context):
            return RetrievalBundle(query="focused", provider_name="live", canonical_results=(original,))

    merged = enrich_retrieval_for_claims([_fact("公告事实")],
                                         RetrievalBundle(query="q", provider_name="live", canonical_results=(repost,)),
                                         Service(), _event())
    assert len(merged.canonical_results) == 1
    assert merged.canonical_results[0].url == original.url
    assert merged.canonical_results[0].source_tier == "S"
    assert merged.canonical_results[0].result_id != repost.result_id
    assert any(item.result_id == repost.result_id and item.url == repost.url for item in merged.raw_results)


def test_per_claim_search_degrades_when_one_query_fails(monkeypatch):
    from backend.app.services import per_claim_retriever as mod

    monkeypatch.setattr(mod, "emit_stage", lambda **k: None)
    monkeypatch.setattr(mod, "emit_log", lambda **k: None)

    class FlakyService:
        def retrieve_for_event(self, event, request_context):
            q = request_context["force_retrieval_query"]
            if "6000" in q:
                raise RuntimeError("network boom")
            return RetrievalBundle(query=q, provider_name="live", canonical_results=(_sr(f"ok-{q[:4]}"),))

    claims = [_fact("拼多多在雄安买了5栋楼"), _fact("拼多多在雄安招了6000人")]
    result = mod.enrich_retrieval_for_claims(
        claims=claims, retrieval_bundle=_base_bundle(),
        retrieval_service=FlakyService(), resolved_event=_event(),
    )
    # The failing query is skipped; the surviving one still merges in.
    assert len(result.canonical_results) == 2
