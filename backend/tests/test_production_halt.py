import pytest

from backend.app.models.schemas import AnalyzeRequest, ClaimItem, EvidenceItem, NormalizedEvent
from backend.app.services.retrieval_models import RetrievalBundle, SearchResult
from backend.app.services.verdict_engine import VerdictEngine
from backend.tests.conftest import load_eval_fixture

V08 = next(case for case in load_eval_fixture("verdict_cases.json") if case["case_id"] == "V08")
CLAIM = V08["claim"]
SUPPORT, REFUTE = map(EvidenceItem.model_validate, V08["evidence"])


def evaluate(*items, claim=CLAIM, use_bundle=False):
    bundle = None
    if use_bundle:
        records = tuple(
            SearchResult(
                case_id="V08", query=claim, result_id=str(index), title=item.title, snippet=item.snippet,
                url=item.url, published_at=item.published_at, source_name=item.source_name, source_tier=item.source_tier,
            )
            for index, item in enumerate(items)
        )
        bundle = RetrievalBundle(query=claim, raw_results=records, canonical_results=records)
    results, _, _ = VerdictEngine().evaluate(
        request=AnalyzeRequest(raw_input=claim, input_type="text_news", mock_evidence=[] if use_bundle else list(items)),
        retrieval_bundle=bundle,
        event=NormalizedEvent(title=claim, summary=claim, raw_input=claim, input_type="text_news"),
        claims=[ClaimItem(claim=claim, claim_type="fact")],
    )
    return results[0]


@pytest.mark.parametrize(
    ("item", "verdict"),
    [
        (SUPPORT, "supported"),
        (REFUTE, "refuted"),
        (SUPPORT.model_copy(update={"title": "工厂生产情况"}), "supported"),
        (SUPPORT.model_copy(update={"snippet": "北城区化工厂全部产线均已停产整顿。"}), "supported"),
        (SUPPORT.model_copy(update={"snippet": "北城区化工厂全线停产，没有其他变动。"}), "supported"),
        (SUPPORT.model_copy(update={"snippet": "北城区化工厂没有产线继续生产。"}), "supported"),
        (SUPPORT.model_copy(update={"snippet": "北城区化工厂没有任何产线继续生产。"}), "supported"),
        (SUPPORT.model_copy(update={"snippet": "北城区化工厂各条产线全部停止生产。"}), "supported"),
        (REFUTE.model_copy(update={"snippet": "北城区化工厂没有全面停产。"}), "refuted"),
    ],
)
def test_one_source_has_one_stance(item, verdict):
    result = evaluate(item)
    assert (result.verdict, result.confidence) == (verdict, "medium")
    assert [e.url for e in result.evidence] == [item.url]


@pytest.mark.parametrize("items", [(SUPPORT, REFUTE), (REFUTE, SUPPORT)])
def test_conflict_requires_one_source_per_side_at_the_same_cutoff(items):
    result = evaluate(*items)
    assert (result.verdict, result.confidence) == ("conflicting", "medium")
    assert sorted(e.url for e in result.evidence) == sorted(item.url for item in items)


@pytest.mark.parametrize("different_time", ["13时", "12时30分"])
def test_different_cutoffs_are_not_a_conflict(different_time):
    later = REFUTE.model_copy(update={"snippet": REFUTE.snippet.replace("12时", different_time)})
    for items in [(SUPPORT, later), (later, SUPPORT)]:
        assert evaluate(*items).verdict == "insufficient"
        result = evaluate(*items, claim="北城区化工厂截至2026年3月5日12时已经全面停产")
        assert result.verdict == "supported"
        assert [e.url for e in result.evidence] == [SUPPORT.url]


@pytest.mark.parametrize("other", [
    SUPPORT.model_copy(update={"snippet": SUPPORT.snippet.replace("北城区化工厂", "南城区化工厂")}),
    REFUTE.model_copy(update={"snippet": "南城区化工厂称截至2026年3月5日12时，其余产线正常生产。"}),
])
def test_other_factory_cannot_borrow_subject_from_title_or_source(other):
    assert evaluate(other).verdict == "insufficient"
    target = REFUTE if other.url == SUPPORT.url else SUPPORT
    result = evaluate(other, target)
    assert result.verdict == ("refuted" if target is REFUTE else "supported")
    assert [e.url for e in result.evidence] == [target.url]


def test_same_article_with_incompatible_statements_is_not_a_two_source_conflict():
    item = SUPPORT.model_copy(update={"snippet": SUPPORT.snippet + "其余产线正常生产。"})
    assert evaluate(item).verdict == "insufficient"


def test_same_instant_can_use_different_clock_formats():
    item = REFUTE.model_copy(update={"snippet": REFUTE.snippet.replace("12时", "12:00")})
    assert evaluate(SUPPORT, item).verdict == "conflicting"


@pytest.mark.parametrize("time, expected", [
    ("2026年3月5日4时UTC", "conflicting"),
    ("2026年3月5日12时纽约时间", "insufficient"),
    ("2026年3月5日12时伦敦时间", "insufficient"),
    ("2026年3月5日12时", "insufficient"),
])
def test_observations_require_comparable_instants(time, expected):
    first = SUPPORT.model_copy(update={
        "title": "生产简报", "snippet": "北城区化工厂截至2026年3月5日12时北京时间已全面停产。",
    })
    second = REFUTE.model_copy(update={
        "title": "生产简报", "snippet": f"北城区化工厂截至{time}仍有产线正常生产。",
    })
    for items in [(first, second), (second, first)]:
        result = evaluate(*items)
        assert result.verdict == expected
        assert [e.url for e in result.evidence] == ([first.url, second.url] if expected == "conflicting" else [])


@pytest.mark.parametrize("target, expected", [
    ("2026年3月5日4时UTC", "refuted"),
    ("2026年3月5日12时纽约时间", "supported"),
])
def test_denial_object_uses_the_same_instant_as_the_observation(target, expected):
    item = SUPPORT.model_copy(update={
        "title": "生产简报",
        "snippet": "北城区化工厂截至2026年3月5日12时北京时间已全面停产。"
        f"厂方否认该消息，指的是截至{target}，北城区化工厂，已全面停产。",
    })
    assert evaluate(item).verdict == expected


@pytest.mark.parametrize("text, expected", [
    ("此前全面停产，现在已经复产", "refuted"),
    ("此前已经复产，目前已全面停产", "supported"),
    ("此前否认已经复产，目前已全面停产", "supported"),
    ("已复产，随后北城区化工厂再次全面停产", "supported"),
    ("已复产，随后南城区化工厂再次全面停产", "refuted"),
    ("已复产，随后预计全面停产", "insufficient"),
    ("部分产线已复产，随后又全面停产", "supported"),
    ("此前已经复产", "insufficient"),
    ("上周全面停产，本周复产", "insufficient"),
    ("截至2026年3月5日12时已复产，随后又全面停产", "insufficient"),
    ("此前已经复产，目前仍在调查停产原因", "insufficient"),
    ("此前已经复产，南城区化工厂目前已全面停产", "insufficient"),
    ("已经复产，全面停产", "insufficient"),
    ("此前已经复产，目前已全面停产。厂方否认该消息，指的是已复产", "supported"),
    ("此前已经复产，目前已全面停产。厂方否认该消息，指的是已全面停产", "refuted"),
    ("全面停产后已有两条产线复产", "refuted"),
    ("全面停产后，已有两条产线复产", "refuted"),
    ("先是全面停产，随后恢复生产", "refuted"),
    ("此前全面停产，现已全面复产", "refuted"),
    ("已全面停产，正在复产", "insufficient"),
    ("已全面停产，厂方否认已复产", "supported"),
    ("已全面停产，正在研究复产方案", "supported"),
    ("全面停产后，计划明天恢复生产", "supported"),
    ("已全面停产。厂方否认‘并未全面停产’", "supported"),
    ("并未全面停产。厂方否认‘并未全面停产’", "insufficient"),
    ("已全面停产。厂方否认‘全面停产’的传闻", "refuted"),
    ("一度全面停产，目前已全部复产", "refuted"),
    ("已全面停产，随后又恢复生产", "refuted"),
    ("已全面停产，现有三条产线已恢复生产", "refuted"),
    ("三条生产线已经恢复运行", "refuted"),
    ("此前否认全面停产，现已确认全面停产", "supported"),
    ("全面停产，计划两周后恢复生产", "supported"),
    ("全面停产，尚未恢复生产", "supported"),
    ("全面停产，是否已经恢复生产？", "supported"),
    ("全面停产，若订单恢复再考虑复产", "supported"),
    ("全面停产后将恢复生产", "insufficient"),
    ("今日已恢复生产", "insufficient"),
    ("截至2026年3月5日12时已全面停产。随即恢复生产", "insufficient"),
    ("截至2026年3月5日12时已全面停产，13时已恢复生产", "insufficient"),
    ("截至2026年3月5日12时并未全面停产，消息不实", "refuted"),
    ("截至2026年3月5日12时已有两条生产线恢复生产", "refuted"),
    ("仍在生产，另一生产商已全面停产", "insufficient"),
    ("尚在生产。外地同行却全面停产", "insufficient"),
    ("并未全面停产。这条消息不实", "insufficient"),
    ("“并未全面停产”，厂方否认", "insufficient"),
    ("全面停产的消息不实。厂方否认了这一说法", "insufficient"),
    ("已全面停产，其他公司否认这一说法", "insufficient"),
    ("已全面停产，南城区化工厂否认这一说法", "insufficient"),
    ("已全面停产，南城区化工厂否认欠薪", "supported"),
])
def test_state_depends_on_completed_actions_and_what_was_withdrawn(text, expected):
    item = SUPPORT.model_copy(update={"title": "生产简报", "snippet": "北城区化工厂" + text + "。"})
    result = evaluate(item)
    assert result.verdict == expected
    assert [e.url for e in result.evidence] == ([] if expected == "insufficient" else [item.url])


def test_interview_time_does_not_date_the_next_statement():
    item = SUPPORT.model_copy(update={
        "title": "生产简报", "snippet": "北城区化工厂于2026年3月5日12时接受采访。已全面停产。",
    })
    assert evaluate(item, claim="北城区化工厂截至2026年3月5日12时已经全面停产").verdict == "insufficient"
    assert evaluate(item, REFUTE).verdict == "insufficient"


@pytest.mark.parametrize("text", ["工业协会表示全面停产。", "新闻发布会证实全面停产。"])
def test_title_cannot_supply_the_subject_of_an_unattributed_announcement(text):
    item = SUPPORT.model_copy(update={"title": "北城区化工厂生产简报", "snippet": text})
    assert evaluate(item).verdict == "insufficient"


@pytest.mark.parametrize("time, expected", [("12时", "conflicting"), ("13时", "insufficient")])
def test_completed_restart_is_an_observation_at_its_own_time(time, expected):
    item = REFUTE.model_copy(update={
        "title": "生产简报", "snippet": f"北城区化工厂截至2026年3月5日{time}已恢复正常生产。",
    })
    assert evaluate(item).verdict == "refuted"
    for items in [(SUPPORT, item), (item, SUPPORT)]:
        result = evaluate(*items)
        assert result.verdict == expected
        assert [e.url for e in result.evidence] == ([SUPPORT.url, item.url] if expected == "conflicting" else [])
        result = evaluate(*items, claim="北城区化工厂截至2026年3月5日12时已经全面停产")
        assert result.verdict == ("conflicting" if expected == "conflicting" else "supported")


def test_shared_publication_date_cannot_replace_a_missing_cutoff():
    untimed = REFUTE.model_copy(update={"snippet": "公司称只有一条产线停产，其余产线正常生产。"})
    assert evaluate(SUPPORT, untimed).verdict == "insufficient"


def test_explicit_time_uses_the_statement_time_not_publication_date():
    later = REFUTE.model_copy(update={"snippet": REFUTE.snippet.replace("12时", "13时")})
    result = evaluate(SUPPORT, later, claim="北城区化工厂截至2026年3月5日13时已经全面停产")
    assert result.verdict == "refuted"
    assert [e.url for e in result.evidence] == [later.url]


def test_same_origin_cannot_supply_both_sides():
    for duplicate in [
        REFUTE.model_copy(update={"url": SUPPORT.url}),
        REFUTE.model_copy(update={"source_name": SUPPORT.source_name, "snippet": "北城区化工厂" + REFUTE.snippet}),
    ]:
        assert evaluate(SUPPORT, duplicate).verdict == "insufficient"


@pytest.mark.parametrize("time", ["今天12时", "昨日", "上周五", "3月5日12时", "2026年2月30日12时"])
def test_unresolved_time_is_not_inferred_from_publication(time):
    item = SUPPORT.model_copy(update={"snippet": SUPPORT.snippet.replace("2026年3月5日12时", time)})
    assert evaluate(item).verdict == "insufficient"
    assert evaluate(item, claim=f"北城区化工厂截至{time}已经全面停产").verdict == "insufficient"


@pytest.mark.parametrize("extra", ["截至2026年3月5日13时，", "截至2026年3月6日12时，", "12时后，", "次日，"])
def test_multiple_observations_cannot_borrow_the_first_cutoff(extra):
    item = SUPPORT.model_copy(update={"snippet": "截至2026年3月5日12时，厂方发布通知。" + extra + "北城区化工厂全面停产。"})
    assert evaluate(item).verdict == "insufficient"
    assert evaluate(item, REFUTE).verdict != "conflicting"


def test_title_is_not_a_time_anchor_for_a_different_body_state():
    item = SUPPORT.model_copy(update={
        "title": "截至2026年3月5日12时，北城区化工厂全面停产",
        "snippet": "北城区化工厂其余产线仍在生产。",
    })
    assert evaluate(item).verdict == "insufficient"


@pytest.mark.parametrize("snippet", [
    "北城区化工厂将全面停产。",
    "北城区化工厂全面停产的消息尚未证实。",
    "北城区化工厂没有确认全面停产。",
    "北城区化工厂仅一条产线暂停检修。",
    "北城区化工厂停产整顿，具体范围尚不明确。",
    "北城区化工厂一条产线没有继续生产。",
])
def test_uncertain_or_unscoped_statement_is_not_a_factory_wide_observation(snippet):
    item = SUPPORT.model_copy(update={"title": "工厂动态", "snippet": snippet})
    assert evaluate(item).verdict == "insufficient"


@pytest.mark.parametrize("claim", [
    "北城区化工厂今天已经全面停产。",
    "截至昨日，北城区化工厂已经全面停产。",
    "北城区化工厂截至2026年3月5日13时已经全面停产。",
])
def test_claim_time_cannot_be_replaced_by_a_different_observation(claim):
    assert evaluate(SUPPORT, claim=claim).verdict == "insufficient"


@pytest.mark.parametrize("snippet", [
    "北城区化工厂尚未全面停产。",
    "北城区化工厂并未全部停产。",
    "北城区化工厂仍有生产线继续生产。",
    "北城区化工厂只有一条产线停产。",
])
def test_running_lines_and_direct_denials_refute_full_halt(snippet):
    item = REFUTE.model_copy(update={"title": "生产情况", "snippet": snippet})
    assert evaluate(item).verdict == "refuted"


@pytest.mark.parametrize("text", [
    "全面停产的消息不实。",
    "澄清：“全面停产”消息不实。",
    "否认“全面停产”的传闻。",
    "否认已经全面停产。",
    "全面停产的消息并不属实。",
    "没有产线继续生产的说法不实。",
    "否认‘没有任何产线继续生产’的说法。",
    "澄清全面停产是谣言。",
    "全面停产的消息并非事实。",
    "辟谣：全面停产是假的。",
    "通报：‘全面停产’的报道不实。",
    "否认了全面停产的传闻。",
    "并未实现全面停产。",
    "没有一条生产线停止生产。",
])
def test_denial_applies_to_the_entire_quoted_proposition(text):
    item = REFUTE.model_copy(update={"title": "生产动态", "snippet": "北城区化工厂" + text})
    result = evaluate(item)
    assert (result.verdict, result.confidence) == ("refuted", "medium")
    assert [e.url for e in result.evidence] == [item.url]


@pytest.mark.parametrize("text", [
    "尚无法确认是否全面停产。",
    "回应“全面停产”传闻，记者未能确认。",
    "全面停产的消息尚待核实。",
    "全面停产消息未经核实。",
    "全面停产的消息尚在核实。",
    "回应网传“全面停产”一事，称正在调查。",
    "有人说全面停产，记者还在核实。",
    "没有任何产线继续生产的证据。",
    "没有产线继续生产，但仍有设备试运行。",
    "全面停产，另一家公司仍在生产。",
    "全面停产的消息仍待确认。",
    "没有证据证明全面停产。",
    "全面停产的传闻未获确认。",
    "据称全面停产，记者未能核实。",
    "全面停产是谣言吗？",
    "没有产线继续生产的证据。",
    "没有产线继续生产化肥。",
    "没有其他产线继续生产。",
    "正常运行，南城化工有限公司全面停产。",
    "仍在生产，而另一家公司全面停产。",
    "已全面停产，另一家公司截至2026年3月5日12时仍在生产。",
])
def test_incomplete_or_unrelated_predicate_cannot_decide_factory_state(text):
    item = SUPPORT.model_copy(update={"title": "生产动态", "snippet": "北城区化工厂" + text})
    result = evaluate(item)
    assert (result.verdict, result.confidence, result.evidence) == ("insufficient", "low", [])


def test_shared_predicate_applies_to_both_named_factories():
    item = SUPPORT.model_copy(update={"title": "生产动态", "snippet": "北城区化工厂与南城区化工厂均全面停产。"})
    for claim in (CLAIM, CLAIM.replace("北城区", "南城区")):
        result = evaluate(item, claim=claim)
        assert result.verdict == "supported"
        assert [e.url for e in result.evidence] == [item.url]


def test_denial_and_confirmation_at_same_time_are_opposite_stances():
    denial = REFUTE.model_copy(update={
        "title": "北城区化工厂全面停产",
        "snippet": "北城区化工厂截至2026年3月5日12时全面停产的消息不实。",
    })
    for items in [(SUPPORT, denial), (denial, SUPPORT)]:
        result = evaluate(*items)
        assert (result.verdict, result.confidence) == ("conflicting", "medium")
        assert [e.url for e in result.evidence] == [SUPPORT.url, denial.url]


@pytest.mark.parametrize("opening", ["已全面停产", "已复产，目前已全面停产", "此前已复产，目前已全面停产"])
@pytest.mark.parametrize("qualification", [
    "停产范围尚不明确", "停产范围仍待明确", "停产范围不明", "仍在调查", "厂方拒绝确认",
    "厂方表示是否全面停产仍在调查", "是否全厂停产尚待核实", "厂方表示尚未确认全面停产",
    "外界尚不能确认", "全面停产尚不确定", "只是传闻", "停产消息尚未核实", "说法不实",
    "厂方表示停产范围仍在调查", "停产范围尚未明确", "厂方表示仍在调查",
    "厂方表示是否全厂停产仍在调查", "厂方称可能仅一条生产线停产",
])
def test_unconfirmed_halt_does_not_count_toward_either_side(opening, qualification):
    item = SUPPORT.model_copy(update={
        "title": "生产简报", "snippet": f"北城区化工厂{opening}。{qualification}。",
        "source_name": "城市日报", "url": "https://city.example.com/industry",
    })
    assert evaluate(item).evidence == []
    for independent, verdict in [(SUPPORT, "supported"), (REFUTE, "refuted")]:
        for items in [(item, independent), (independent, item)]:
            result = evaluate(*items)
            assert (result.verdict, result.confidence) == (verdict, "medium")
            assert [e.url for e in result.evidence] == [independent.url]


@pytest.mark.parametrize("opening", ["", "已复产，目前"])
@pytest.mark.parametrize("correction", [
    "厂方表示停产范围仅限一条生产线", "其实只有一条生产线暂停", "厂方表示仅一条产线停产",
    "厂方表示停产范围仅限两条生产线", "厂方表示停产范围仅限一条生产线了",
])
def test_explicit_line_limit_corrects_full_halt_in_both_orders(opening, correction):
    item = REFUTE.model_copy(update={
        "title": "生产简报", "snippet": f"北城区化工厂{opening}截至2026年3月5日12时已全面停产。{correction}。",
    })
    assert evaluate(item).verdict == "refuted"
    for items in [(item, SUPPORT), (SUPPORT, item)]:
        result = evaluate(*items)
        assert (result.verdict, result.confidence) == ("conflicting", "medium")
        assert [e.url for e in result.evidence] == [SUPPORT.url, item.url]


@pytest.mark.parametrize("correction, denial, withdrawn", [
    ("停产范围仅限一条生产线", "明确否认该消息，指的是北城区化工厂截至2026年3月5日12时停产范围仅限两条生产线", False),
    ("停产范围仅限两条生产线", "否认该消息，指的是仅一条产线停产", False),
    ("仅一条产线停产", "否认‘停产范围仅限2条生产线’", False),
    ("仅两条产线停产", "否认仅一条产线停产", False),
    ("仅两条产线停产", "否认仅一条产线停产的说法并否认仅两条产线停产的说法", True),
    ("仅两条产线停产", "否认仅两条产线停产的说法并否认仅一条产线停产的说法", True),
    ("仅两条产线停产", "否认仅一条产线停产的说法，厂方否认仅两条产线停产的说法", True),
    ("仅两条产线停产", "否认仅一条产线停产和仅2条产线停产的说法", True),
    ("仅两条产线停产", "否认仅一条产线停产或仅三条产线停产的说法", False),
    ("仅两条产线停产", "否认仅一条产线停产的说法并明确否认停产范围仅限二条生产线", True),
    ("仅两条产线停产", "表示仅一条产线停产的消息不实且仅两条产线停产的消息也不实", True),
    ("仅两条产线停产", "否认仅一条产线停产的说法并确认已全面停产", True),
    ("仅两条产线停产", "否认仅一条产线停产的说法，确认已全面停产", True),
    ("仅两条产线停产", "否认仅一条产线停产的说法并证实全厂已经全面停产", True),
    ("仅两条产线停产", "否认仅一条产线停产的说法并确认停产范围仅限两条生产线", False),
    ("仅两条产线停产", "否认仅一条产线停产的说法并确认停产范围仅限三条生产线。厂方否认仅三条产线停产", True),
    ("仅两条产线停产", "否认仅一条产线停产并否认仅三条产线停产", False),
    ("仅两条产线停产", "否认仅一条产线停产，厂方否认该消息，指的是南城区化工厂仅两条产线停产", False),
    ("仅两条产线停产", "否认仅一条产线停产，厂方否认该消息，指的是北城区化工厂截至2026年3月5日13时仅两条产线停产", False),
    ("仅两条产线停产", "否认仅一条产线停产的说法并确认截至2026年3月5日13时仅两条产线停产", True),
    ("仅两条产线停产", "表示仅一条产线停产的消息不实", False),
    ("停产范围仅限两条生产线", "否认该消息，指的是仅2条产线停产", True),
    ("仅2条产线停产", "否认‘停产范围仅限二条生产线’", True),
    ("停产范围仅限十二条生产线", "否认该消息，指的是仅12条产线停产", True),
    ("停产范围仅限十二条生产线", "否认该消息，指的是仅2条产线停产", False),
    ("仅一条产线停产", "否认该消息，指的是部分产线停产", False),
    ("仅一条产线停产", "否认该消息，指的是停产范围仅限若干条生产线", False),
    ("仅一条产线停产", "否认该消息", True),
    ("仅一条产线停产", "表示停产范围仍不明确", True),
    ("仅一条产线停产", "表示停产范围尚不确定", True),
    ("仅一条产线停产", "表示仅一条产线停产的报道并不属实", True),
])
@pytest.mark.parametrize("use_bundle", [False, True])
def test_line_withdrawal_matches_the_count_in_both_orders(correction, denial, withdrawn, use_bundle):
    item = REFUTE.model_copy(update={
        "title": "生产简报", "source_name": "城市日报", "url": "https://city.example.com/industry",
        "snippet": f"北城区化工厂截至2026年3月5日12时已全面停产。厂方表示{correction}。厂方{denial}。",
    })
    result = evaluate(item, use_bundle=use_bundle)
    assert (result.verdict, result.confidence) == (("insufficient", "low") if withdrawn else ("refuted", "medium"))
    assert [e.url for e in result.evidence] == ([] if withdrawn else [item.url])
    for independent, verdict in [(SUPPORT, "supported"), (REFUTE, "refuted")]:
        for items in [(item, independent), (independent, item)]:
            result = evaluate(*items, use_bundle=use_bundle)
            if withdrawn:
                assert (result.verdict, result.confidence) == (verdict, "medium")
                assert [e.url for e in result.evidence] == [independent.url]
            elif independent is SUPPORT:
                assert (result.verdict, result.confidence) == ("conflicting", "medium")
                assert [e.url for e in result.evidence] == [SUPPORT.url, item.url]
            else:
                assert (result.verdict, result.confidence) == ("refuted", "high")
                assert [e.url for e in result.evidence] == [e.url for e in items]


@pytest.mark.parametrize("correction", [
    "停产范围仅限一条生产线", "仅一条产线停产", "其实只有一条生产线暂停",
])
@pytest.mark.parametrize("followup", [
    "厂方明确否认该消息", "厂方明确否认该消息，指的是停产范围仅限一条产线",
    "厂方明确否认该消息，指的是仅一条生产线停产", "厂方否认‘该厂停产范围仅限一条生产线’",
    "厂方表示停产范围尚不明确", "厂方表示范围仍待明确", "厂方表示是否全面停产仍在调查",
    "厂方表示停产消息尚未核实", "厂方表示停产范围仍未明确", "厂方表示正在调查停产范围",
    "厂方明确否认仅一条生产线停产", "厂方表示停产范围仅限一条生产线的消息不实",
    "厂方否认该消息，指的是本厂，截至2026年3月5日12时，停产范围仅限一条生产线",
    "厂方否认该消息，指的是其实只有一条生产线暂停", "厂方表示上述说法尚不确定",
])
def test_uncertain_or_withdrawn_line_limit_is_excluded_in_both_orders(correction, followup):
    item = REFUTE.model_copy(update={
        "title": "生产简报", "source_name": "城市日报", "url": "https://city.example.com/industry",
        "snippet": f"北城区化工厂截至2026年3月5日12时已全面停产。厂方表示{correction}。{followup}。",
    })
    assert evaluate(item).evidence == []
    for independent, verdict in [(SUPPORT, "supported"), (REFUTE, "refuted")]:
        for items in [(item, independent), (independent, item)]:
            result = evaluate(*items)
            assert (result.verdict, result.confidence) == (verdict, "medium")
            assert [e.url for e in result.evidence] == [independent.url]


@pytest.mark.parametrize("followup", [
    "厂方表示停产原因仍在调查", "厂方否认该消息，指的是欠款金额",
    "厂方否认该消息，指的是南城区化工厂停产范围仅限一条产线",
    "厂方否认该消息，指的是截至2026年3月5日11时停产范围仅限一条生产线",
])
def test_unrelated_followup_preserves_line_limit_as_independent_refutation(followup):
    item = REFUTE.model_copy(update={
        "title": "生产简报", "source_name": "城市日报", "url": "https://city.example.com/industry",
        "snippet": f"北城区化工厂截至2026年3月5日12时已全面停产。厂方表示停产范围仅限一条生产线。{followup}。",
    })
    assert evaluate(item).verdict == "refuted"
    for items in [(item, REFUTE), (REFUTE, item)]:
        result = evaluate(*items)
        assert (result.verdict, result.confidence) == ("refuted", "high")
        assert [e.url for e in result.evidence] == [e.url for e in items]
    for items in [(item, SUPPORT), (SUPPORT, item)]:
        result = evaluate(*items)
        assert (result.verdict, result.confidence) == ("conflicting", "medium")
        assert [e.url for e in result.evidence] == [SUPPORT.url, item.url]


@pytest.mark.parametrize("tail", [
    "", "。为何仍有此说法？", "，原因何在？", "，停产传闻来源正在调查。", "。传闻出处仍在调查。",
])
def test_unrelated_question_or_investigation_preserves_both_sides(tail):
    support = SUPPORT.model_copy(update={"title": "生产简报", "snippet": "北城区化工厂截至2026年3月5日12时已全面停产。"})
    denial = REFUTE.model_copy(update={
        "title": "生产简报", "snippet": "北城区化工厂截至2026年3月5日12时并未全面停产" + tail,
    })
    for items in [(support, denial), (denial, support)]:
        result = evaluate(*items)
        assert (result.verdict, result.confidence) == ("conflicting", "medium")
        assert [e.url for e in result.evidence] == [support.url, denial.url]


@pytest.mark.parametrize("text", [
    "北城区化工厂与南城区化工厂均出席会议，南城区化工厂宣布全面停产。",
    "北城区化工厂与南城区化工厂均出席会议，随后宣布全面停产。",
    "北城区化工厂与南城区化工厂均出席会议，宣布全面停产。",
    "北城区化工厂与南城区化工厂均发布通告，已全面停产。",
    "北城区化工厂与南城区化工厂均发布通告，南城区化工厂并未全面停产。",
    "北城区化工厂与南城区化工厂均正常生产。南城区化工厂的车间全面停产。",
    "北城区化工厂与南城区化工厂均正常生产，后者另有分支全面停产。",
    "北城区化工厂照常生产，南城制造车间全面停产。",
])
def test_joint_activity_does_not_assign_later_predicates_to_both_factories(text):
    item = SUPPORT.model_copy(update={"title": "生产简报", "snippet": text})
    result = evaluate(item)
    assert (result.verdict, result.confidence, result.evidence) == ("insufficient", "low", [])


@pytest.mark.parametrize("text", [
    "已全面停产，事故原因仍在调查。",
    "已全面停产，停产原因尚待核实。",
    "已全面停产，原因尚未核实。",
    "已全面停产，若订单恢复再考虑复产。",
    "若订单恢复。北城区化工厂已全面停产。",
    "已全面停产。何时恢复？",
    "已全面停产，合作公司将负责运输。",
    "已全面停产，其他企业仍正常生产。",
    "已全面停产，客户将收到延期通知。",
    "否认裁员传闻，确认已全面停产。",
    "否认仍有产线继续生产。",
    "否认‘仍有产线继续生产’的说法。",
    "否认有任何生产线继续生产。",
])
def test_independent_clauses_do_not_cancel_a_direct_observation(text):
    item = SUPPORT.model_copy(update={"title": "北城区化工厂全面停产了吗？", "snippet": "北城区化工厂" + text})
    result = evaluate(item)
    assert (result.verdict, result.confidence) == ("supported", "medium")
    assert [e.url for e in result.evidence] == [item.url]


@pytest.mark.parametrize("prefix", ["若", "如", "假如", "除非", "即便", "假设", "一旦"])
def test_conditional_scope_does_not_establish_a_state(prefix):
    for predicate in ("全面停产", "仍有产线继续生产"):
        item = SUPPORT.model_copy(update={"title": "生产简报", "snippet": f"北城区化工厂{prefix}{predicate}，需报告。"})
        assert evaluate(item).verdict == "insufficient"


@pytest.mark.parametrize("tail", ["。何时恢复？", "，事故原因仍在调查。", "，计划明日公布调查结果。"])
def test_unrelated_followup_cannot_supply_an_observation_time(tail):
    item = SUPPORT.model_copy(update={
        "title": "生产简报", "snippet": "北城区化工厂已全面停产" + tail,
    })
    assert evaluate(item, claim="北城区化工厂截至2026年3月5日12时已经全面停产").verdict == "insufficient"
    assert evaluate(item).verdict == "supported"


@pytest.mark.parametrize("text", [
    "已全面停产，厂方表示尚无法确认。",
    "并未全面停产，记者无法确认这一说法。",
    "已全面停产。消息尚未核实。",
    "已全面停产，停产原因尚待核实且消息未经证实。",
    "并未全面停产但否认仍有产线继续生产。",
    "否认仍有产线继续生产棉纱。",
    "否认仍有生产线继续生产的消息属实。",
    "否认仍有产线继续生产但其余产线正常运行。",
    "否认仍有产线继续生产并否认全面停产。",
    "如果情况允许，仍有产线继续生产。",
    "若设备修复，截至2026年3月5日12时仍有产线正常生产。",
    "假设供应中断，截至2026年3月5日12时就会全面停产。",
    "如果及时整改，就不会全面停产。",
])
def test_qualified_observation_cannot_supply_either_side(text):
    item = SUPPORT.model_copy(update={"title": "生产简报", "snippet": "北城区化工厂" + text})
    result = evaluate(item)
    assert (result.verdict, result.confidence, result.evidence) == ("insufficient", "low", [])


@pytest.mark.parametrize("text", [
    "截至2026年3月5日12时已全面停产，消息尚未核实。",
    "截至2026年3月5日12时并未全面停产，消息尚未核实。",
    "截至2026年3月5日12时否认仍有产线继续生产棉纱。",
    "如果情况允许，截至2026年3月5日12时仍有产线继续生产。",
])
def test_qualified_source_cannot_raise_confidence_or_create_conflict(text):
    item = REFUTE.model_copy(update={"title": "生产简报", "snippet": "北城区化工厂" + text})
    for items in [(SUPPORT, item), (item, SUPPORT)]:
        result = evaluate(*items)
        assert (result.verdict, result.confidence) == ("supported", "medium")
        assert [e.url for e in result.evidence] == [SUPPORT.url]


@pytest.mark.parametrize("text", [
    "截至2026年3月5日12时‘已全面停产’，厂方否认。",
    "截至2026年3月5日12时‘全面停产’，这条消息不实。",
    "截至2026年3月5日12时‘没有产线继续生产’，厂方否认。",
    "截至2026年3月5日12时并未全面停产。工伤人数尚待核实。",
    "截至2026年3月5日12时并未全面停产，记者正在核实受伤人数。",
    "截至2026年3月5日12时并未全面停产。损失金额仍待核实。",
    "如实通报，截至2026年3月5日12时并未全面停产。",
    "截至2026年3月5日12时并未全面停产。次日发布新的情况通报。",
    "截至2026年3月5日12时并未全面停产，随后记者询问停产情况。",
    "截至2026年3月5日12时并未全面停产，另一家公司已全面停产。",
])
def test_direct_denial_with_followup_preserves_same_time_conflict(text):
    item = REFUTE.model_copy(update={"title": "生产简报", "snippet": "北城区化工厂" + text})
    claim = "北城区化工厂截至2026年3月5日12时已经全面停产。"
    assert evaluate(item, claim=claim).verdict == "refuted"
    for items in [(SUPPORT, item), (item, SUPPORT)]:
        result = evaluate(*items, claim=claim)
        assert (result.verdict, result.confidence) == ("conflicting", "medium")
        assert [e.url for e in result.evidence] == [SUPPORT.url, item.url]


@pytest.mark.parametrize("text", [
    "截至2026年3月5日12时已全面停产，另一家公司仍有产线继续生产。",
    "截至2026年3月5日12时已全面停产，供应商仍有产线正常运行。",
    "截至2026年3月5日12时已全面停产，厂方否认欠款传闻。",
    "截至2026年3月5日12时已全面停产。人员伤亡尚未确认。",
    "与南城区化工厂均出席会议，两厂均截至2026年3月5日12时已全面停产。",
])
def test_explicit_observation_survives_independent_details(text):
    item = SUPPORT.model_copy(update={"title": "生产简报", "snippet": "北城区化工厂" + text})
    result = evaluate(item, claim="北城区化工厂截至2026年3月5日12时已经全面停产。")
    assert (result.verdict, result.evidence) == ("supported", [item])


@pytest.mark.parametrize("text", [
    "截至2026年3月5日12时发布公告，未全面停产。",
    "截至2026年3月5日12时发布新闻，未全面停产。",
    "截至2026年3月5日12时并未全面停产。次日全面停产。",
])
def test_unrelated_date_or_changed_state_cannot_decide_timed_claim(text):
    item = SUPPORT.model_copy(update={"title": "生产简报", "snippet": "北城区化工厂" + text})
    result = evaluate(item, claim="北城区化工厂截至2026年3月5日12时已经全面停产。")
    assert (result.verdict, result.evidence) == ("insufficient", [])


@pytest.mark.parametrize("text, opposite", [
    ("因供应商断货已全面停产。", REFUTE),
    ("虽有供应商断货但并未全面停产。", SUPPORT),
])
def test_supplier_shortage_is_a_reason_for_the_factory_state(text, opposite):
    item = (SUPPORT if opposite is REFUTE else REFUTE).model_copy(update={
        "title": "生产简报", "snippet": "北城区化工厂截至2026年3月5日12时" + text,
    })
    assert evaluate(item).verdict == ("supported" if opposite is REFUTE else "refuted")
    for items in [(item, opposite), (opposite, item)]:
        result = evaluate(*items)
        assert (result.verdict, result.confidence) == ("conflicting", "medium")
        assert [e.url for e in result.evidence] == [SUPPORT.url, REFUTE.url]


@pytest.mark.parametrize("tail", [
    "供应商称该消息尚未核实。", "供应商否认这一说法。", "供应商表示消息不实。", "消息来源尚未核实。",
])
def test_followup_about_the_previous_message_prevents_reliance(tail):
    for item, state, opposite in [(SUPPORT, "已", REFUTE), (REFUTE, "并未", SUPPORT)]:
        report = item.model_copy(update={
            "title": "生产简报", "snippet": f"北城区化工厂截至2026年3月5日12时{state}全面停产。{tail}",
        })
        assert evaluate(report).evidence == []
        for items in [(report, opposite), (opposite, report)]:
            result = evaluate(*items)
            assert (result.verdict, result.confidence) == ("refuted" if opposite is REFUTE else "supported", "medium")
            assert [e.url for e in result.evidence] == [opposite.url]


@pytest.mark.parametrize("tail", [
    "。欠款金额为十万元。供应商否认这一说法。",
    "。欠款金额为十万元。供应商称该消息尚未核实。",
    "。事故造成三人受伤。供应商表示消息不实。",
    "。供应商表示消息不实，所指为欠款传闻。",
    "。供应商称该消息尚未核实，指的是供货时间。",
    "。供应商称该消息尚未核实，所指为产线维修费用。",
    "。交货日期为下周一。供应商正式否认该说法。",
    "。厂方明确否认欠薪一事。",
    "。厂方明确否认该消息，指的是拖欠工资。",
    "。厂方明确否认该消息，指的是截至2026年3月5日12时，北城区化工厂，已全面停产？",
    "。供应商否认这一说法，指的是北城区化工厂截至2026年3月5日12时，已全面停产？",
    "。厂方明确否认该消息，指的是北城区化工厂截至2026年3月5日11时，已全面停产。",
    "。供应商否认这一说法，指的是截至2026年3月5日12时，南城区化工厂，已全面停产。",
    "。厂方明确否认该消息，指的是截至2026年3月5日11时，北城区化工厂已全面停产。",
    "。厂方明确否认该消息，指的是截至2026年3月5日12时，南城区化工厂已全面停产。",
    "。供应商否认这一说法，指的是截至2026年3月5日11时，北城区化工厂已全面停产。",
    "。供应商否认这一说法，指的是截至2026年3月5日12时，南城区化工厂已全面停产。",
    "。厂方明确否认该消息，指的是北城区化工厂截至2026年3月5日11时已全面停产。",
    "。厂方明确否认该消息，指的是南城区化工厂截至2026年3月5日12时已全面停产。",
    "。供应商否认这一说法，指的是南城区化工厂截至2026年3月5日12时已全面停产。",
    "。供应商否认这一说法，指的是北城区化工厂截至2026年3月5日11时已全面停产。",
    "。供应商否认这一说法，指的是南城区化工厂全面停产。",
    "。供应商否认这一说法，指的是停产损失金额。",
    "。供应商截至2026年3月5日13时已全面停产。",
    "。另一家公司截至2026年3月5日13时宣布停产。",
])
def test_other_facts_do_not_change_the_factories_observation(tail):
    claim = "北城区化工厂截至2026年3月5日12时已经全面停产。"
    for item, state, opposite in [(SUPPORT, "已", REFUTE), (REFUTE, "并未", SUPPORT)]:
        report = item.model_copy(update={
            "title": "生产简报", "snippet": f"北城区化工厂截至2026年3月5日12时{state}全面停产{tail}",
        })
        assert evaluate(report, claim=claim).verdict == ("supported" if item is SUPPORT else "refuted")
        for items in [(report, opposite), (opposite, report)]:
            result = evaluate(*items, claim=claim)
            assert (result.verdict, result.confidence) == ("conflicting", "medium")
            assert [e.url for e in result.evidence] == [SUPPORT.url, REFUTE.url]


@pytest.mark.parametrize("text, opposite", [
    ("已全面停产。北城区化工厂已全面停产。供应商否认这一说法。", REFUTE),
    ("并未全面停产。北城区化工厂并未全面停产。供应商称该消息尚未核实。", SUPPORT),
    ("仍有产线正常生产。供应商否认这一说法。", SUPPORT),
    ("已全面停产。供应商表示消息不实，指的是全厂停工。", REFUTE),
    ("已全面停产。供应商否认这一说法，指的是已全面停产。", REFUTE),
    ("并未全面停产。供应商称该消息尚未核实，所指为并未全面停产。", SUPPORT),
    ("已全面停产。供应商否认这一说法，指的是北城区化工厂全面停产。", REFUTE),
    ("已全面停产。供应商否认这一说法，指的是“全面停产”。", REFUTE),
    ("已全面停产。供应商否认这一说法，指的是截至2026年3月5日12时北城区化工厂已全面停产。", REFUTE),
    ("已全面停产。供应商否认这一说法，指的是截至2026年3月5日12时，北城区化工厂已全面停产。", REFUTE),
    ("已全面停产。供应商否认这一说法，指的是北城区化工厂截至2026年3月5日12时，已全面停产。", REFUTE),
    ("已全面停产。供应商否认这一说法，指的是截至2026年3月5日12时，北城区化工厂，已全面停产。", REFUTE),
    ("已全面停产。供应商否认了这一说法，指的是截至2026年3月5日12时，北城区化工厂，已全面停产的报道。", REFUTE),
    ("已全面停产。供应商明确否认‘截至2026年3月5日12时，北城区化工厂已全面停产’。", REFUTE),
    ("已全面停产。供应商否认这一说法，指的是北城区化工厂截至2026年3月5日12时已全面停产。", REFUTE),
    ("并未全面停产。供应商称该消息尚未核实，所指为北城区化工厂截至2026年3月5日12时并未全面停产。", SUPPORT),
    ("已全面停产。所有产线均已停产。供应商否认这一说法。", REFUTE),
    ("并未全面停产。交货日期为下周一。供应商否认这一说法，指的是全厂停产。", SUPPORT),
])
def test_supplier_dispute_tracks_the_referenced_state(text, opposite):
    item = (SUPPORT if opposite is REFUTE else REFUTE).model_copy(update={
        "title": "生产简报", "snippet": "北城区化工厂截至2026年3月5日12时" + text,
    })
    assert evaluate(item).evidence == []
    for items in [(item, opposite), (opposite, item)]:
        result = evaluate(*items)
        assert (result.verdict, result.confidence) == ("refuted" if opposite is REFUTE else "supported", "medium")
        assert [e.url for e in result.evidence] == [opposite.url]


@pytest.mark.parametrize("denial_text", [
    "明确否认", "正式否认", "再次否认", "明确否认这一消息", "明确否认该消息，指的是全面停产",
    "明确否认该消息，指的是‘已经全面停产’",
    "明确否认该消息，指的是截至2026年3月5日12时北城区化工厂已全面停产",
    "明确否认该消息，指的是截至2026年3月5日12时，北城区化工厂已全面停产",
    "明确否认该消息，指的是北城区化工厂截至2026年3月5日12时，已全面停产",
    "明确否认该消息，指的是截至2026年3月5日12时，北城区化工厂，已全面停产",
    "明确否认该消息，指的是北城区化工厂，截至2026年3月5日12时，已全面停产的报道",
    "明确否认‘截至2026年3月5日12时，北城区化工厂已全面停产’",
    "明确否认该消息，指的是截至2026年3月5日12时，北城区化工厂，已全面停产的传闻",
    "正式否认该消息，指的是北城区化工厂截至2026年3月5日12时，已全面停产的说法",
    "明确否认该消息，指的是该厂已全面停产",
    "明确否认该消息，指的是北城区化工厂“已全面停产”",
    "明确否认该消息，指的是北城区化工厂已经全面停产了",
    "明确否认该消息，所指为北城区化工厂在2026年3月5日12时已全面停产",
    "明确否认该消息，指的是北城区化工厂截至2026年3月5日12时已全面停产",
])
def test_postposed_factory_denial_refutes_the_quoted_halt(denial_text):
    denial = REFUTE.model_copy(update={
        "title": "生产简报", "snippet": f"北城区化工厂截至2026年3月5日12时‘全面停产’，厂方{denial_text}。",
    })
    assert evaluate(denial).verdict == "refuted"
    for items in [(SUPPORT, denial), (denial, SUPPORT)]:
        result = evaluate(*items)
        assert (result.verdict, result.confidence) == ("conflicting", "medium")
        assert [e.url for e in result.evidence] == [SUPPORT.url, REFUTE.url]


@pytest.mark.parametrize("target, expected", [
    ("仍有产线正常生产", "supported"),
    ("北城区化工厂已全面停产", "refuted"),
])
def test_factory_denial_matches_the_proposition_even_after_another_fact(target, expected):
    item = (SUPPORT if expected == "supported" else REFUTE).model_copy(update={
        "title": "生产简报",
        "snippet": f"北城区化工厂截至2026年3月5日12时已全面停产。订单数量下降。厂方否认该消息，指的是{target}。",
    })
    assert evaluate(item).verdict == expected
    opposite = REFUTE if expected == "supported" else SUPPORT
    for items in [(item, opposite), (opposite, item)]:
        result = evaluate(*items)
        assert (result.verdict, result.confidence) == ("conflicting", "medium")
        support, refute = (item, opposite) if expected == "supported" else (opposite, item)
        assert [e.url for e in result.evidence] == [support.url, refute.url]


@pytest.mark.parametrize("target", [
    "南城区化工厂拖欠货款", "本厂欠款", "南城区化工厂已经全面停产", "北城区化工厂已全面停产",
    "截至2026年3月5日12时，南城区化工厂，已全面停产",
])
def test_other_factory_denial_with_explicit_object_preserves_target_observation(target):
    item = SUPPORT.model_copy(update={
        "title": "生产简报",
        "snippet": f"北城区化工厂截至2026年3月5日12时已全面停产。南城区化工厂明确否认该消息，指的是{target}。",
    })
    assert evaluate(item).verdict == "supported"
    for items in [(item, REFUTE), (REFUTE, item)]:
        result = evaluate(*items)
        assert (result.verdict, result.confidence) == ("conflicting", "medium")
        assert [e.url for e in result.evidence] == [item.url, REFUTE.url]


@pytest.mark.parametrize("target", [
    "该厂已经复产", "已经复产", "复产", "本厂恢复生产", "两条生产线已恢复运行",
    "北城区化工厂，截至2026年3月5日12时，已恢复正常生产的报道",
])
def test_explicit_withdrawal_of_restart_removes_only_the_counter_report(target):
    item = REFUTE.model_copy(update={
        "title": "生产简报",
        "snippet": f"北城区化工厂截至2026年3月5日12时已经复产。厂方明确否认该消息，指的是{target}。",
    })
    assert evaluate(item).evidence == []
    for items in [(item, SUPPORT), (SUPPORT, item)]:
        result = evaluate(*items)
        assert (result.verdict, result.confidence) == ("supported", "medium")
        assert [e.url for e in result.evidence] == [SUPPORT.url]


@pytest.mark.parametrize("target", ["欠款金额", "复产计划", "复产原因", "南城区化工厂已复产", "截至2026年3月5日11时已复产"])
def test_unrelated_denial_preserves_completed_restart(target):
    item = REFUTE.model_copy(update={
        "title": "生产简报",
        "snippet": f"北城区化工厂截至2026年3月5日12时已经复产。厂方否认该消息，指的是{target}。",
    })
    assert evaluate(item).verdict == "refuted"
    for items in [(item, SUPPORT), (SUPPORT, item)]:
        result = evaluate(*items)
        assert (result.verdict, result.confidence) == ("conflicting", "medium")
        assert [e.url for e in result.evidence] == [SUPPORT.url, item.url]


@pytest.mark.parametrize("denial", [
    "明确否认", "明确否认该消息", "明确否认该消息，指的是北城区化工厂截至2026年3月5日12时并未全面停产",
])
def test_factory_withdrawal_of_refutation_leaves_only_independent_support(denial):
    item = REFUTE.model_copy(update={
        "title": "生产简报",
        "snippet": f"北城区化工厂截至2026年3月5日12时并未全面停产。厂方{denial}。",
    })
    result = evaluate(item)
    assert (result.verdict, result.confidence, result.evidence) == ("insufficient", "low", [])
    for items in [(item, SUPPORT), (SUPPORT, item)]:
        result = evaluate(*items)
        assert (result.verdict, result.confidence) == ("supported", "medium")
        assert [e.url for e in result.evidence] == [SUPPORT.url]


def test_supplier_state_cannot_decide_factory_state():
    item = SUPPORT.model_copy(update={
        "title": "生产简报", "snippet": "北城区化工厂仍正常生产，供应商已全面停产。",
    })
    assert evaluate(item).evidence == []


def test_unverified_title_qualifies_the_body():
    item = SUPPORT.model_copy(update={"title": "北城区化工厂全面停产消息仍待核实"})
    assert evaluate(item).evidence == []


def test_time_of_an_unrelated_announcement_does_not_date_the_halt():
    item = SUPPORT.model_copy(update={
        "title": "生产简报", "snippet": "北城区化工厂截至2026年3月5日12时发布通告。北城区化工厂全面停产。",
    })
    result = evaluate(item, claim="北城区化工厂截至2026年3月5日12时已经全面停产")
    assert result.verdict == "insufficient"


@pytest.mark.parametrize("text", [
    "并未仅有一条产线停产，实际上所有生产线都已停产。",
    "“全面停产消息不实”这一说法是谣言。",
])
def test_negation_of_the_counterclaim_preserves_positive_scope(text):
    item = SUPPORT.model_copy(update={"title": "生产简报", "snippet": "北城区化工厂" + text})
    assert evaluate(item).verdict == "supported"


def test_same_source_opposing_reports_cannot_create_a_conflict_with_a_third_source():
    duplicate = REFUTE.model_copy(update={"url": SUPPORT.url})
    independent = SUPPORT.model_copy(update={"url": "https://city.example.com/news", "source_name": "城市日报"})
    assert evaluate(SUPPORT, duplicate, independent).verdict == "insufficient"


def test_same_publisher_cannot_raise_confidence_or_supply_both_sides():
    another = SUPPORT.model_copy(update={"url": SUPPORT.url + "?copy=1"})
    result = evaluate(SUPPORT, another)
    assert result.confidence == "medium"
    assert len(result.evidence) == 1
    opposite = REFUTE.model_copy(update={"url": SUPPORT.url + "-response"})
    assert evaluate(SUPPORT, opposite).verdict == "insufficient"


def test_weak_source_does_not_override_direct_support():
    weak = REFUTE.model_copy(update={"source_tier": "C"})
    assert evaluate(weak).verdict == "insufficient"
    assert evaluate(SUPPORT, weak).verdict == "supported"


def test_bare_halt_is_not_enough_for_full_scope():
    item = SUPPORT.model_copy(update={"title": "工厂整顿", "snippet": "北城区化工厂已停产整顿。"})
    assert evaluate(item).verdict == "insufficient"
    assert evaluate(item, claim="北城区化工厂已停产整顿。").verdict == "supported"
