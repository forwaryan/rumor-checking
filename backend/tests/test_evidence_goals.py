import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from backend.app.core.config import get_settings
from backend.app.models.schemas import AnalyzeRequest, ClaimItem, ClaimResult, EvidenceGap, NormalizedEvent
from backend.app.services.agent_reasoner import LlmAgentReasoner
from backend.app.services.analyze_pipeline import AnalyzePipeline
from backend.app.services.evidence_goals import apply_evidence_goals
from backend.app.services.per_claim_retriever import enrich_retrieval_for_claims, refine_evidence_gaps
from backend.app.services.retrieval_models import RetrievalBundle, SearchResult
from backend.app.services.review_scope import restrict_review_results, review_claim_items, select_review_claims
from backend.app.services.verdict_engine import VerdictEngine, VerdictEvaluation


def _result(snippet, title="市立博物馆参观公告"):
    return SearchResult(case_id="test", query="test", result_id="e1", title=title,
                        url="https://museum.example.org/notice", source_name="市立博物馆",
                        published_at="", snippet=snippet, source_tier="S")


def _claim(text, evidence, verdict="supported"):
    return ClaimResult(claim=text, claim_type="fact", verdict=verdict, confidence="high",
                       evidence=[evidence.to_evidence(relevance_reason="相关公告")], notes="判定说明",
                       truth_probability=90, probability_basis="evidence")


@pytest.mark.parametrize("claim,title,snippet,dimension", [
    ("市立博物馆周三免费参观", "市立博物馆参观公告", "周三开放时间为9点至17点。", "price"),
    ("市立博物馆周三免费参观", "市立博物馆周三免费参观", "市立博物馆周三免费参观。开放时间9点至17点。", "price"),
    ("市立博物馆周三免费参观", "市立博物馆参观公告", "本馆提供免费停车服务。", "price"),
    ("市立博物馆周三免费参观", "市立博物馆参观公告", "本馆免费停车场开放至17点。", "price"),
    ("北京至上海有直飞航班", "北京至上海直飞航班", "北京机场航站楼开放时间为6点。", "route"),
    ("北京至上海有直飞航班", "航班公告", "北京至广州已开通直飞航班。", "route"),
    ("北京至上海有直飞航班", "航班公告", "北京至上海航线航班问题请咨询客服。", "route"),
    ("北京直飞上海的航班", "航班公告", "北京至广州已开通直飞航班。", "route"),
    ("北京至上海有直飞航班", "航班公告", "北京至上海航线请咨询客服。北京至广州已开通直飞航班。", "route"),
])
@pytest.mark.parametrize("verdict", ["supported", "refuted", "conflicting"])
def test_missing_property_records_gap_and_guards_direct_flights(claim, title, snippet, dimension, verdict):
    evidence = _result(snippet, title)
    original = _claim(claim, evidence, verdict)
    checked = apply_evidence_goals([original], RetrievalBundle(query=claim, canonical_results=(evidence,)))[0]
    if dimension == "route":
        assert (checked.verdict, checked.confidence, checked.evidence) == ("insufficient", "low", [])
        assert checked.truth_probability is None and checked.probability_basis is None
        assert checked.correction is None
        assert original.notes not in checked.notes
    else:
        assert checked.verdict == original.verdict
        assert checked.confidence == original.confidence
        assert checked.truth_probability == original.truth_probability
        assert checked.correction == original.correction
        assert checked.evidence == original.evidence
    assert checked.evidence_gaps[0].dimension == dimension
    assert checked.evidence_gaps[0].suggested_queries
    ClaimResult.model_validate(checked.model_dump())


@pytest.mark.parametrize("claim,title,snippet", [
    ("市立博物馆周三免费参观", "市立博物馆参观公告", "本馆周三免费开放，需提前预约。"),
    ("市立博物馆门票50元", "市立博物馆参观公告", "成人门票为50元，儿童免票。"),
    ("北京至上海有直飞航班", "航班公告", "北京至上海每天都有直飞航班。"),
    ("北京至上海有直飞航班", "航班公告", "北京至上海无直飞航班，必须在广州转机。"),
    ("从北京直飞上海的航班", "航班公告", "北京至上海有直飞航班。"),
])
def test_property_coverage_preserves_existing_judgment(claim, title, snippet):
    evidence = _result(snippet, title)
    bundle = RetrievalBundle(query=claim, canonical_results=(evidence,))
    for verdict in ("supported", "refuted", "insufficient"):
        checked = apply_evidence_goals([_claim(claim, evidence, verdict)], bundle)[0]
        assert checked.verdict == verdict
        assert not checked.evidence_gaps


@pytest.mark.parametrize("claim,title,snippet", [
    ("某市地铁票价上涨到10元", "某市地铁票价维持2元起步", "某市地铁执行2元起步价，全程最高9元，价格保持不变。"),
    ("某市地铁票价10元", "某市地铁票制公告", "全程最高9元。"),
    ("某市公交票价5元", "某市公交车乘车公告", "公交车执行1.5元起步价。"),
    ("某市有轨电车票价5元", "某市有轨电车票制公告", "乘客支付三元起步价。"),
    ("某市轻轨票价5元", "某市轻轨乘车公告", "单程票价为4元，站内停车收费10元。"),
    ("某市地铁票价10元", "某市地铁乘车公告", "儿童免费乘坐。"),
    ("某市地铁票价10元", "某市地铁服务公告", "停车每小时5元。地铁执行2元起步价。"),
])
@pytest.mark.parametrize("verdict", ["supported", "refuted", "conflicting", "insufficient"])
def test_transit_fare_coverage_preserves_judgment_without_matching_claim_value(claim, title, snippet, verdict):
    evidence = _result(snippet, title)
    checked = apply_evidence_goals([_claim(claim, evidence, verdict)],
                                   RetrievalBundle(query=claim, canonical_results=(evidence,)))[0]
    assert checked.verdict == verdict
    assert not checked.evidence_gaps


@pytest.mark.parametrize("title,snippet", [
    ("某市地铁服务公告", "地铁每天6点开始运营，9点增开列车。"),
    ("某市地铁服务公告", "地铁站提供免费停车服务。"),
    ("某市地铁服务公告", "地铁站停车收费2元起步价，全程最高9元。"),
    ("某市地铁服务公告", "地铁站提供寄存服务，寄存收费2元起步。"),
    ("某市地铁服务公告", "公交执行2元起步价，全程最高9元。"),
    ("某市地铁服务公告", "站内公园门票收费2元。"),
    ("某市地铁服务公告", "出租车执行2元起步价。"),
    ("某市地铁服务公告", "地铁票价尚未公布，出租车执行2元起步价。"),
    ("某市地铁服务公告", "地铁站停车收费2元起步价。全程最高9元。"),
    ("某市地铁票制公告", "地铁站停车收费2元起步价。全程最高9元。"),
    ("某市地铁票制公告", "出租车提供接驳服务。全程最高9元。"),
    ("某市地铁服务公告", "地铁站购物中心游乐设施2元起步价。"),
    ("某市地铁服务公告", "全程最高9元。"),
    ("某市公交票制公告", "全程最高9元。"),
    ("某市地铁票价2元起步", "某市地铁票价2元起步。"),
])
def test_transit_fare_needs_substantive_matching_transport_content(title, snippet):
    claim = "某市地铁票价上涨到10元"
    evidence = _result(snippet, title)
    checked = apply_evidence_goals([_claim(claim, evidence, "refuted")],
                                   RetrievalBundle(query=claim, canonical_results=(evidence,)))[0]
    assert checked.verdict == "refuted"
    assert [gap.dimension for gap in checked.evidence_gaps] == ["price"]


def test_unrecognized_domain_keeps_existing_judgment():
    evidence = _result("这款软件无需付费即可使用。", "产品说明")
    checked = apply_evidence_goals([_claim("这款软件免费", evidence)],
                                   RetrievalBundle(query="软件", canonical_results=(evidence,)))[0]
    assert checked.verdict == "supported"
    assert not checked.evidence_gaps


@pytest.mark.parametrize("claim,snippet,dimension", [
    ("星河公司于2024年5月1日成立", "星河公司提供软件服务。", "time"),
    ("星河公司于2024年5月1日成立", "星河公司于2024年5月1日发布招聘公告。", "time"),
    ("星河公司招聘100名员工", "星河公司发布招聘公告，成立于2024年。", "quantity"),
    ("星河公司招聘100名员工", "星河公司共有100家门店，正在招聘员工。", "quantity"),
    ("星河公司所有门店都已停业", "星河公司门店发布营业安排。", "scope"),
    ("星河公司所有门店都已停业", "星河公司全部员工参加培训，门店营业安排已发布。", "scope"),
    ("星河公司所有门店都已停业", "星河公司部分门店停业。", "scope"),
    ("星河公司于2024年成立", "明月公司于2024年成立。", "time"),
    ("星河公司于2024年成立", "星河公司发布声明，明月公司于2024年成立。", "time"),
    ("星河公司于2024年开业", "星河公司于2023年停业。", "time"),
    ("星河公司招聘100名员工", "明月公司招聘100名员工。", "quantity"),
    ("星河公司所有门店都已停业", "明月公司所有门店都已停业。", "scope"),
])
@pytest.mark.parametrize("verdict", ["supported", "refuted", "conflicting"])
def test_explicit_attribute_gap_is_annotated(claim, snippet, dimension, verdict):
    evidence = _result(snippet, "企业公告")
    original = _claim(claim, evidence, verdict)
    checked = apply_evidence_goals([original], RetrievalBundle(query=claim, canonical_results=(evidence,)))[0]
    assert checked.verdict == original.verdict
    assert dimension in {gap.dimension for gap in checked.evidence_gaps}
    assert checked.truth_probability == original.truth_probability
    assert checked.correction == original.correction


@pytest.mark.parametrize("claim,snippet", [
    ("星河公司于2024年5月1日成立", "星河公司成立于2023年5月1日。"),
    ("星河公司于2024-05-01成立", "星河公司于2023年5月1日成立。"),
    ("星河公司于2024年成立", "星河公司尚未成立。"),
    ("星河公司招聘100名员工", "星河公司本次仅招聘50人。"),
    ("星河公司招聘100名员工", "星河公司没有招聘员工。"),
    ("星河公司招聘一百名员工", "星河公司计划招聘五十人。"),
    ("星河公司招聘100名员工", "星河公司招聘人数为0人。"),
    ("星河公司所有门店都已停业", "星河公司只有部分门店停业。"),
    ("星河公司所有门店都已停业", "星河公司所有门店仍正常营业。"),
    ("星河公司所有门店都已停业", "星河公司并非所有门店都已停业。"),
    ("星河公司仅招聘研发岗位", "星河公司招聘岗位包括研发和销售，并非仅招聘研发。"),
])
@pytest.mark.parametrize("verdict", ["supported", "refuted", "conflicting", "insufficient"])
def test_attribute_coverage_does_not_require_claim_value(claim, snippet, verdict):
    evidence = _result(snippet, "企业公告")
    checked = apply_evidence_goals([_claim(claim, evidence, verdict)],
                                   RetrievalBundle(query=claim, canonical_results=(evidence,)))[0]
    assert checked.verdict == verdict
    assert not checked.evidence_gaps


@pytest.mark.parametrize("claim", ["星河公司于2024年成立", "星河公司招聘100名员工", "星河公司所有门店都已停业"])
def test_new_attributes_need_raw_related_content(claim):
    evidence = _result(f"{claim}。其他服务请查看公告。", claim)
    original = _claim(claim, evidence)
    original.evidence[0].snippet = claim
    bundle = RetrievalBundle(query=claim, canonical_results=(evidence,))
    assert apply_evidence_goals([original], bundle)[0].evidence_gaps
    assert not apply_evidence_goals([original], bundle, {"e1": f"{claim}。"})[0].evidence_gaps


def test_publication_date_and_model_quote_do_not_cover_event_time():
    claim = "星河公司于2024年成立"
    evidence = replace(_result("星河公司提供软件服务。", "星河公司成立公告"), published_at="2024-01-01")
    original = _claim(claim, evidence)
    original.evidence[0].stance_quote = "星河公司于2024年成立。"
    checked = apply_evidence_goals([original], RetrievalBundle(query=claim, canonical_results=(evidence,)))[0]
    assert checked.verdict == original.verdict
    assert checked.evidence_gaps[0].dimension == "time"


@pytest.mark.parametrize("claim_type", ["opinion", "prediction", "unverifiable"])
def test_new_attributes_do_not_change_nonfacts(claim_type):
    evidence = _result("企业简介", "企业公告")
    original = _claim("星河公司2025年招聘100名员工，所有门店都将开业", evidence)
    original.claim_type = claim_type
    assert apply_evidence_goals([original], RetrievalBundle(query="企业", canonical_results=(evidence,))) == [original]


@pytest.mark.parametrize("claim", [
    "这款软件已经开放", "明年情况将完全不同", "公司编号为100", "这个人有百来个想法",
    "公司裁员100人后招聘50人", "该公司预计明年成立", "星河公司于二〇二四年成立",
])
def test_unrecognized_attribute_format_keeps_existing_path(claim):
    evidence = _result("相关材料", "信息")
    checked = apply_evidence_goals([_claim(claim, evidence)],
                                   RetrievalBundle(query=claim, canonical_results=(evidence,)))[0]
    assert checked.verdict == "supported"
    assert not checked.evidence_gaps


@pytest.mark.parametrize("claim,query_term", [
    ("星河公司于2024年成立", "时间"),
    ("星河公司招聘100名员工", "数量"),
    ("星河公司所有门店都已停业", "范围"),
])
def test_new_attribute_gaps_drive_focused_queries(claim, query_term):
    bundle = RetrievalBundle(query=claim, canonical_results=(_result("公司简介", "企业公告"),))
    queries = []

    def retrieve(event, request_context):
        queries.append(request_context["force_retrieval_query"])
        return bundle

    enrich_retrieval_for_claims([ClaimItem(claim=claim, claim_type="fact")], bundle,
                              SimpleNamespace(retrieve_for_event=retrieve),
                              NormalizedEvent(summary=claim, raw_input=claim, input_type="text_news"), iteration=1)
    assert queries
    assert query_term in queries[0]


def test_uncited_property_cannot_fill_cited_evidence_gap():
    evidence = _result("周三9点开放。")
    other = replace(_result("周三免费开放。"), result_id="e2", url="https://other.example.org")
    checked = apply_evidence_goals([_claim("市立博物馆周三免费参观", evidence)],
                                   RetrievalBundle(query="museum", canonical_results=(evidence, other)))[0]
    assert [gap.dimension for gap in checked.evidence_gaps] == ["price"]


def test_raw_body_can_cover_property():
    evidence = _result("周三9点开放。")
    checked = apply_evidence_goals([_claim("市立博物馆周三免费参观", evidence)],
                                   RetrievalBundle(query="museum", canonical_results=(evidence,)),
                                   {"e1": "周三免费开放。"})[0]
    assert not checked.evidence_gaps


def test_fetched_body_retains_substantive_sentence_matching_title():
    claim = "明泉市博物馆周三免费开放"
    evidence = _result(claim, claim)
    bundle = RetrievalBundle(query=claim, canonical_results=(evidence,))
    checked = apply_evidence_goals([_claim(claim, evidence)], bundle, {"e1": f"{claim}。"})[0]
    assert checked.verdict == "supported"
    assert not checked.evidence_gaps
    without_body = apply_evidence_goals([_claim(claim, evidence)], bundle)[0]
    assert without_body.evidence_gaps


def test_fetched_supplement_body_in_snippet_is_not_discarded_as_title():
    claim = "明泉市博物馆周三免费开放"
    evidence = replace(_result(claim, claim), case_id="supplemental")
    checked = apply_evidence_goals([_claim(claim, evidence)], RetrievalBundle(query=claim, canonical_results=(evidence,)))[0]
    assert not checked.evidence_gaps


@pytest.mark.parametrize("snippet,tier,verdict,confidence,cited", [
    ("北京至上海没有任何航班", "S", "refuted", "high", True),
    ("北京至上海没有航班", "S", "refuted", "high", True),
    ("北京至上海没有航班延误", "S", "insufficient", "low", False),
    ("北京至上海没有任何航班，北京至广州直飞", "S", "refuted", "high", True),
    ("北京至上海无直飞航班，必须在广州转机", "S", "refuted", "high", True),
    ("北京至上海没有任何航班", "B", "insufficient", "low", True),
    ("北京至上海每天都有直飞航班", "S", "supported", "high", True),
    ("北京至上海航班请咨询客服，北京至广州直飞", "S", "insufficient", "low", False),
    ("北京至上海航班请咨询客服，北京至广州没有航班", "S", "insufficient", "low", False),
    ("上海至北京没有任何航班", "S", "insufficient", "low", False),
    ("上海至北京有直飞航班", "S", "insufficient", "low", False),
])
def test_direct_flight_verdict_requires_matching_direction_and_predicate(snippet, tier, verdict, confidence, cited):
    _assert_route_verdict("北京至上海有直飞航班", snippet, tier, verdict, confidence, cited)


@pytest.mark.parametrize("claim,snippet,verdict", [
    ("北京至上海没有直飞航班", "北京至上海每天都有直飞航班", "refuted"),
    ("北京至上海有直飞航班", "北京至上海没有开通任何航班", "refuted"),
    ("北京至上海没有直飞航班", "北京至上海没有开通任何航班", "supported"),
    ("北京至上海无直飞航班", "北京至上海没有直飞航班", "supported"),
    ("北京至上海无直飞航班", "北京至上海有直飞航班", "refuted"),
    ("北京至上海没有开通直飞航班", "北京至上海有直飞航班", "refuted"),
    ("北京至上海没有直飞航班", "北京至上海没有直飞航班", "supported"),
    ("上海至北京没有直飞航班", "北京至上海每天都有直飞航班，上海至北京没有航班", "supported"),
    ("上海至北京有直飞航班", "北京至上海每天都有直飞航班，上海至北京没有航班", "refuted"),
])
def test_direct_flight_polarity(claim, snippet, verdict):
    _assert_route_verdict(claim, snippet, "S", verdict, "high", True)


@pytest.mark.parametrize("snippet", ["北京至上海每天都有直飞航班", "北京至上海没有开通任何航班"])
def test_direct_flight_negative_claim_keeps_low_tier_conservatism(snippet):
    _assert_route_verdict("北京至上海没有直飞航班", snippet, "B", "insufficient", "low", True)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("claim,forward,backward,verdict", [
    ("北京至上海有直飞航班", "北京至上海每天都有直飞航班", "上海至北京没有航班", "supported"),
    ("北京至上海没有直飞航班", "北京至上海每天都有直飞航班", "上海至北京没有航班", "refuted"),
    ("北京至上海有直飞航班", "北京至上海没有航班", "上海至北京有直飞航班", "refuted"),
    ("北京至上海没有直飞航班", "北京至上海没有航班", "上海至北京有直飞航班", "supported"),
    ("北京至上海没有直飞航班", "北京至上海航班请咨询客服", "上海至北京没有航班", "insufficient"),
])
def test_direct_flight_polarity_is_local_to_direction(claim, forward, backward, verdict, reverse):
    snippet = f"{backward}，{forward}" if reverse else f"{forward}，{backward}"
    cited = verdict != "insufficient"
    _assert_route_verdict(claim, snippet, "S", verdict, "high" if cited else "low", cited)


@pytest.mark.parametrize("tier,confidence", [("S", "high"), ("A", "medium"), ("B", "low"), ("C", "low")])
@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("snippet", [
    "北京至上海航班全部取消", "北京至上海直飞航班全部取消", "北京至上海所有航班均已取消",
    "北京至上海直飞航班已全部取消", "北京至上海直飞航班全部已取消",
    "北京至上海航班已经全部取消", "北京至上海航班全部已经取消",
    "北京至上海所有直飞航班已取消", "北京至上海全部直飞航班均已取消",
    "北京至上海所有直飞航班已全部取消", "北京至上海所有航班因天气全部取消",
    "北京至上海全部航班已经全部取消", "北京至上海所有直飞航班已全都取消",
    "北京至上海所有航班因天气已全部取消", "北京至上海直飞航班因天气已全部取消",
    "北京至上海因天气取消全部航班", "北京至上海因天气所有直飞航班均已取消",
    "北京至上海所有航班因天气原因已取消", "北京至上海所有航班因恶劣天气全部取消",
    "北京至上海航班因天气全部已取消", "北京至上海所有直飞航班已因天气全部取消",
    "北京至上海所有直飞航班全部因天气取消", "北京至上海所有航班因大雾已全部取消",
    "北京至上海直飞航班已全部取消了", "北京至上海航班已全部取消",
    "北京至上海已取消全部航班", "北京至上海已经取消所有直飞航班",
    "北京至上海没有开通航线", "北京至上海没有开通任何航线",
    "北京至上海没有开通直飞航线", "北京至上海未开通任何直飞航线",
    "北京至上海尚未开通航线", "北京至上海尚未开通任何航班",
    "北京至上海未开通直飞航班", "北京至上海没有开通任何直飞航班",
])
def test_flight_denials_respect_claim_polarity_and_tier(tier, confidence, negative, snippet):
    claim = "北京至上海没有直飞航班" if negative else "北京至上海有直飞航班"
    verdict = "supported" if negative else "refuted"
    _assert_route_verdict(claim, snippet, tier, verdict if confidence != "low" else "insufficient", confidence, True)


@pytest.mark.parametrize("claim", ["北京至上海有直飞航班", "北京至上海没有直飞航班"])
@pytest.mark.parametrize("snippet", [
    "北京至上海航班部分取消", "北京至上海直飞航班部分取消", "北京至上海航班取消",
    "北京至上海直飞航班取消", "北京至上海今天航班全部取消", "北京至上海昨日航班全部取消",
    "北京至上海航班全部取消的消息尚未核实", "北京至上海部分航班全部取消",
    "北京至上海航班请咨询客服，北京至广州航班全部取消", "上海至北京航班全部取消",
    "北京至上海直飞航班已部分取消", "北京至上海已取消部分直飞航班",
    "北京至上海航班尚未全部取消", "北京至上海直飞航班将全部取消",
    "北京至上海直飞航班已取消", "北京至上海直飞航班已全部取消的消息待核实",
    "北京至上海没有开通经停航线", "北京至上海没有开通部分直飞航线",
    "北京至上海没有开通航线的消息不实", "北京至上海未开通新的直飞航线",
    "北京至上海明天直飞航班已全部取消", "北京至上海今日没有开通航线",
    "上海至北京没有开通航线", "上海至北京直飞航班已全部取消",
    "北京至上海部分航班因天气全部取消", "北京至上海所有航班因天气部分取消",
    "北京至上海所有航班因天气将全部取消", "北京至上海所有航班因天气尚未全部取消",
    "北京至上海所有航班因天气全部取消的消息不实", "北京至上海所有航班因天气可能全部取消",
    "北京至上海航班因天气取消", "北京至上海某航空公司所有航班因天气全部取消",
    "北京至上海所有经停航班因天气全部取消", "北京至上海所有直飞航班因天气延误",
    "北京至上海所有航班因天气全部改签", "北京至上海所有航班因天气全部取消的传闻待核实",
    "北京至上海所有直飞航班。已全部取消", "北京至上海所有航班因天气，全部取消",
    "北京至上海航班请咨询客服。北京至广州所有航班因天气全部取消",
    "北京至上海航班请咨询客服，北京至广州所有直飞航班已全部取消",
    "北京至上海所有航班因天气明天全部取消", "上海至北京所有航班因天气全部取消",
    "北京至上海所有航班因天气导致广州至深圳航班全部取消",
    "某航空公司北京至上海所有航班因天气全部取消", "部分航司北京至上海所有直飞航班已全部取消",
    "北京至广州航班转接北京至上海所有航班因天气全部取消",
    "北京至上海所有航班因天气全部取消的传闻未经确认",
    "北京至广州所有航班因天气全部取消，上海至北京直飞航班有变动",
])
def test_cancelled_flights_need_matching_scope_and_time(claim, snippet):
    _assert_route_verdict(claim, snippet, "S", "insufficient", "low", False)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("other,conflict", [
    ("上海至北京没有航班", False), ("上海至北京航班全部取消", False),
    ("北京至上海直飞航班部分取消", False), ("北京至上海航班取消", False),
    ("北京至上海没有航班", True), ("北京至上海航班全部取消", True),
    ("上海至北京直飞航班已全部取消", False), ("上海至北京没有开通航线", False),
    ("北京至上海直飞航班已全部取消", True), ("北京至上海没有开通航线", True),
    ("北京至上海所有直飞航班已全部取消", True), ("北京至上海所有航班因天气全部取消", True),
    ("上海至北京所有航班因天气全部取消", False), ("北京至上海部分航班因天气全部取消", False),
    ("机场公告：北京至上海直飞航班已全部取消", True),
    ("机场公告：北京至上海直飞航班已全部取消，但消息不实", False),
    ("机场公告：北京至上海直飞航班已全部取消，该消息仍在核实", False),
    ("机场公告：某航司所有航班：北京至上海直飞航班已全部取消", False),
    ("机场公告：北京至上海直飞航班已全部取消，但机场关闭已辟谣", True),
    ("机场公告：北京至上海直飞航班已全部取消，但该消息已辟谣", False),
    ("机场公告：某航司所有航班安排：北京至上海直飞航班已全部取消", False),
    ("机场公告：北京至上海直飞航班已全部取消，上海至北京航班取消的消息已辟谣", True),
    ("机场公告：北京至上海直飞航班已全部取消，但机场关闭消息已被官方辟谣", True),
    ("民航局发布的航班公告：北京至上海直飞航班已全部取消", True),
    ("民航局发布的航班公告：北京至上海航班全部取消，官方否认北京至上海航班全部取消", False),
    ("民航局发布的航班公告：某航司所有航班安排：北京至上海直飞航班已全部取消", False),
    ("民航局发布的航班公告：某航司发布的航班安排：北京至上海直飞航班已全部取消", False),
    ("机场公告：北京至上海直飞航班已全部取消，但官方否认了该消息", False),
    ("机场公告：北京至上海直飞航班已全部取消，但官方否认了机场关闭消息", True),
    ("民航局发布的航班公告：机场发布的航班安排：北京至上海直飞航班已全部取消", True),
    ("北京至上海所有航班因天气全部取消，消息不实", False),
    ("机场公告：某航司北京至上海所有航班全部取消", False),
    ("北京至上海航班全部取消，上海至北京航班全部取消，消息不实", True),
])
def test_flights_compare_only_aligned_sources(reverse, negative, other, conflict):
    claim = "北京至上海没有直飞航班" if negative else "北京至上海有直飞航班"
    forward = _result("北京至上海有直飞航班", "航班公告")
    second = replace(_result(other, "航班公告"), url="https://airport.example/other", result_id="e2")
    sources = [second, forward] if reverse else [forward, second]
    result = _evaluate_route(claim, sources)
    expected = "conflicting" if conflict else ("refuted" if negative else "supported")
    assert (result.verdict, result.confidence) == (expected, "medium" if conflict else "high")
    assert {item.url for item in result.evidence} == ({forward.url, second.url} if conflict else {forward.url})
    assert not result.evidence_gaps


@pytest.mark.parametrize("tier,confidence", [("S", "high"), ("A", "medium"), ("B", "low"), ("C", "low")])
@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("snippet", [
    "机场公告：北京至上海直飞航班已全部取消",
    "航空公司通报: “北京至上海直飞航班已全部取消”",
    "民航局：『北京至上海所有航班因天气全部取消』",
    '运行中心: "北京至上海航班全部取消"',
    "“北京至上海直飞航班已全部取消”",
    "某航司：北京至上海所有航班因天气全部取消",
    "机场公告：北京至上海直飞航班已全部取消，机场关闭消息不实",
    "北京至上海航班全部取消，上海至北京航班取消消息不实",
    "北京至上海航班全部取消。广州机场关闭的消息尚未核实",
    "北京至上海航班全部取消，上海至北京航班全部取消，消息不实",
    "上海至北京航班全部取消，消息不实。北京至上海航班全部取消",
    "北京至上海航班全部取消，消息不实。北京至上海直飞航班已全部取消",
])
def test_flight_announcement_preserves_local_cancellation(snippet, negative, tier, confidence):
    claim = "北京至上海没有直飞航班" if negative else "北京至上海有直飞航班"
    verdict = "supported" if negative else "refuted"
    _assert_route_verdict(claim, snippet, tier, verdict if confidence != "low" else "insufficient", confidence, True)


@pytest.mark.parametrize("claim", ["北京至上海有直飞航班", "北京至上海没有直飞航班"])
@pytest.mark.parametrize("snippet", [
    "北京至上海所有航班因天气全部取消，消息不实",
    "机场公告：“北京至上海所有航班因天气全部取消”，尚未核实",
    "北京至上海直飞航班已全部取消。该消息不实",
    "北京至上海航班全部取消, 未核实",
    "北京至上海航班全部取消，机场表示该消息不实",
    "北京至上海航班全部取消，传闻未经证实",
    "北京至上海航班全部取消，消息待核实",
    "北京至上海航班全部取消，消息不实，上海至北京有直飞航班",
    "“北京至上海所有航班因天气全部取消”消息不实",
    "机场辟谣：北京至上海航班全部取消",
    "网传：北京至上海航班全部取消",
    "机场公告：某航司北京至上海所有航班全部取消",
    "机场公告：北京至上海某航空公司所有航班全部取消",
    "机场公告：部分航司北京至上海直飞航班已全部取消",
    "机场公告：北京至上海所有航班。全部取消",
    "机场公告：上海至北京所有航班全部取消",
    "机场公告：北京至上海明天所有航班全部取消",
    "机场公告：北京至上海部分航班全部取消",
    "明日机场公告：北京至上海航班全部取消",
    "机场公告：仅某航司的航班：北京至上海航班全部取消",
    "北京至上海航班全部取消，消息不实。上海至北京航班全部取消",
    "机场公告：北京至上海航班全部取消，消息未经核实",
    "机场公告：北京至上海航班全部取消，机场回应称此消息并不属实",
    "北京至上海有直飞航班，消息不实",
    "北京至上海没有直飞航班，尚未核实",
    "机场通报：‘北京至上海所有航班全部取消’的消息不实",
    "“北京至上海有直飞航班”消息不实",
    "北京至上海有直飞航班的说法未经证实",
    "北京至上海没有直飞航班，机场回应：消息不实",
    "机场公告：北京至上海所有航班全部取消，消息尚未核实",
    "北京至上海直飞航班已全部取消，机场已辟谣",
    "机场公告：仅限部分航司：北京至上海航班全部取消",
    "某航司执飞航班：北京至上海航班全部取消",
    "北京至广州航班转接：北京至上海航班全部取消",
    "航班取消消息未经证实：北京至上海所有航班全部取消",
])
def test_flight_disputed_or_limited_event_is_not_evidence(claim, snippet):
    _assert_route_verdict(claim, snippet, "S", "insufficient", "low", False)


@pytest.mark.parametrize("claim", ["北京至上海有直飞航班", "北京至上海没有直飞航班"])
@pytest.mark.parametrize("header", ["机场公告：", "运行中心通报: ", "民航局：航班公告："])
@pytest.mark.parametrize("status", [
    "但消息不实", "该消息仍在核实", "但是上述说法尚在核实中", "不过这条消息仍待确认",
    "然而该传闻未经证实", "但机场回应：该消息正在核实", "但该消息并不属实",
    "但此事还在查证", "不过这一说法尚未确认", "但该消息正在进一步核实",
    "该说法仍需核实", "但是该消息有待进一步确认", "然而该消息核实中",
])
def test_flight_clarification_applies_to_preceding_event(claim, header, status):
    snippet = f"{header}北京至上海直飞航班已全部取消，{status}"
    _assert_route_verdict(claim, snippet, "S", "insufficient", "low", False)


@pytest.mark.parametrize("claim", ["北京至上海有直飞航班", "北京至上海没有直飞航班"])
@pytest.mark.parametrize("scope", ["某航司所有航班", "某航空公司全部直飞航班", "甲航的航班", "南方航空所有航线"])
@pytest.mark.parametrize("header", ["机场公告：", "运行中心通报: ", ""])
def test_flight_nested_operating_scope_survives_attribution(claim, header, scope):
    snippet = f"{header}{scope}：北京至上海直飞航班已全部取消"
    _assert_route_verdict(claim, snippet, "S", "insufficient", "low", False)


@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("tier,confidence", [("S", "high"), ("B", "low")])
@pytest.mark.parametrize("tail", [
    "但机场关闭已辟谣", "但机场关闭消息不实", "但上海至北京航班取消消息不实",
    "但上海至北京航班全部取消，该消息仍在核实", "但明天北京至上海航班取消消息不实",
    "不过广州机场关闭的传闻仍在核实", "但该消息已经核实", "但上海至北京有直飞航班",
])
def test_flight_unrelated_clarification_keeps_valid_event(negative, tier, confidence, tail):
    claim = "北京至上海没有直飞航班" if negative else "北京至上海有直飞航班"
    snippet = f"机场公告：北京至上海直飞航班已全部取消，{tail}"
    verdict = "insufficient" if tier == "B" else ("supported" if negative else "refuted")
    _assert_route_verdict(claim, snippet, tier, verdict, confidence, True)


@pytest.mark.parametrize("tier", ["S", "A", "B", "C"])
@pytest.mark.parametrize("claim", ["北京至上海有直飞航班", "北京至上海没有直飞航班"])
@pytest.mark.parametrize("snippet", [
    "机场公告：北京至上海直飞航班已全部取消，但该消息已辟谣",
    "民航局发布的航班公告：某航司发布的航班安排：北京至上海直飞航班已全部取消",
    "某航司发布的航班安排：北京至上海航班全部取消",
    "机场公告：甲航空公司公布的航班时刻表：北京至上海航班全部取消",
    "运行中心：南方航空发布的航线运营计划：北京至上海没有直飞航班",
    "民航局：某航司发布的航班安排：机场通报：北京至上海直飞航班已全部取消",
    "航空公司发布的航班公告：航班安排：北京至上海直飞航班已全部取消",
    "民航局公布的航班公告：某航司发布的所有航班安排：北京至上海直飞航班已全部取消",
    "机场公告：北京至上海直飞航班已全部取消，但官方否认了该消息",
    "机场公告：北京至上海直飞航班已全部取消，但官方已否认了上述说法",
    "北京至上海航班全部取消，机场已经否认了这条消息",
    "北京至上海航班全部取消，民航局回应：已否认了该消息",
    "北京至上海航班全部取消，但官方否认过该说法",
    "北京至上海航班全部取消，但官方否认了北京至上海航班全部取消的消息",
    "北京至上海有直飞航班，机场否认了该消息",
    "北京至上海没有直飞航班，航司否认了这一说法",
    "北京至上海航班全部取消，官方辟谣了该消息",
    "北京至上海航班全部取消，但官方否认了该消息，上海至北京有直飞航班",
    "机场公告：北京至上海直飞航班已全部取消，但北京至上海直飞航班全部取消的消息已被官方辟谣",
    "机场公告：北京至上海直飞航班已全部取消，但官方已辟谣北京至上海航班全部取消的消息",
    "机场公告：北京至上海直飞航班已全部取消，但官方否认北京至上海直飞航班已全部取消",
    "机场公告：北京至上海没有直飞航班，但官方否认北京至上海没有直飞航班的消息",
    "机场公告：北京至上海有直飞航班，但北京至上海有直飞航班的消息已被官方辟谣",
    "民航局公布的航班公告：北京至上海直飞航班已全部取消，但该消息已被官方辟谣",
    "民航局发布的航班公告：某航司所有航班安排：北京至上海直飞航班已全部取消",
    "民航局发布的某航司航班公告：北京至上海直飞航班已全部取消",
    "机场发布的某航空公司航线调整通知：北京至上海所有航班全部取消",
    "民航局发布的航班公告：某航司：航班安排：北京至上海航班全部取消",
    "某航司的航班公告：北京至上海直飞航班已全部取消",
    "航空公司通报: 北京至上海航班全部取消, 不过上述说法已被否认",
    "机场回应：‘北京至上海直飞航班已全部取消’；然而此消息已被官方辟谣",
    "北京至上海直飞航班已全部取消。机场回应：此消息已辟谣",
    "北京至上海直飞航班已全部取消，但官方已否认该消息",
    "北京至上海直飞航班已全部取消，然而这条消息已经辟谣",
    "北京至上海直飞航班已全部取消，民航局澄清：上述传闻已被辟谣",
    "北京至上海直飞航班已全部取消，但该消息已被机场否认",
    "北京至上海直飞航班已全部取消，机场已辟谣",
    "北京至上海直飞航班已全部取消，不过已辟谣",
    "北京至上海直飞航班已全部取消，但该消息已辟谣，上海至北京有直飞航班",
    "北京至上海有直飞航班，但该消息已辟谣",
    "北京至上海没有直飞航班，不过该说法已被否认",
    "机场公告：某航司所有航班安排：北京至上海直飞航班已全部取消",
    "运行中心：某航空公司全部直飞航班调整通知: 北京至上海所有航班因天气全部取消",
    "民航局：某航司：所有航班安排：北京至上海直飞航班已全部取消",
    "某航空公司航班动态：北京至上海直飞航班已全部取消",
    "航班公告：南方航空航线运营计划：北京至上海所有航班全部取消",
    "机场公告：甲航的航班时刻表：北京至上海没有直飞航班",
    "机场公告：某航司航班安排：北京至上海有直飞航班",
    "机场公告：某航司：航班安排：北京至上海直飞航班已全部取消",
    "民航局：甲航空公司：运营计划：北京至上海直飞航班已全部取消",
    "机场公告：某航司：航班通知：北京至上海没有直飞航班",
    "机场公告：北京至上海直飞航班已全部取消，但该消息已由机场辟谣",
    "机场公告：北京至上海直飞航班已全部取消，相关传闻已被民航局否认",
    "机场公告：北京至上海航班全部取消，然而这则消息已被运营中心辟谣",
])
def test_flight_retracted_or_scoped_event_has_no_citation(tier, claim, snippet):
    _assert_route_verdict(claim, snippet, tier, "insufficient", "low", False)


@pytest.mark.parametrize("tier,confidence", [("S", "high"), ("A", "medium"), ("B", "low"), ("C", "low")])
@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("snippet", [
    "机场公告：北京至上海直飞航班已全部取消，但机场关闭消息已辟谣",
    "机场公告：北京至上海直飞航班已全部取消，但机场关闭消息已被官方辟谣",
    "机场公告：北京至上海直飞航班已全部取消，但机场关闭的消息已被官方辟谣",
    "机场公告：北京至上海直飞航班已全部取消，但机场关闭已被官方辟谣",
    "机场公告：北京至上海直飞航班已全部取消，但上海至北京航班取消消息已被官方辟谣",
    "机场公告：北京至上海直飞航班已全部取消，但官方已辟谣上海至北京航班全部取消的消息",
    "机场公告：北京至上海直飞航班已全部取消，但北京至上海航班延误消息已被官方辟谣",
    "机场公告：北京至上海直飞航班已全部取消，但官方否认机场关闭消息",
    "机场公告：北京至上海直飞航班已全部取消，但官方否认北京至上海航班延误",
    "机场公告：北京至上海直飞航班已全部取消，但官方否认明天北京至上海航班全部取消",
    "机场公告：北京至上海直飞航班已全部取消，但官方否认某航司北京至上海航班全部取消",
    "机场公告：北京至上海直飞航班已全部取消，但官方否认北京至上海部分航班取消",
    "机场公告：北京至上海直飞航班已全部取消，但官方否认北京至上海有直飞航班",
    "机场公告：北京至上海直飞航班已全部取消，但官方否认上海至北京航班全部取消",
    "机场公告：北京至上海直飞航班已全部取消，但机场关闭消息已被官方辟谣，上海至北京有直飞航班",
    "民航局公布的航班公告：北京至上海直飞航班已全部取消",
    "民航局发布的航班公告：北京至上海直飞航班已全部取消",
    "机场发布的航班公告：北京至上海直飞航班已全部取消",
    "航空公司发布的航班公告：北京至上海直飞航班已全部取消",
    "民航局：机场发布的航班公告：北京至上海直飞航班已全部取消",
    "机场公告：某航司发布的航班公告：北京至上海直飞航班已全部取消",
    "民航局发布的航班公告：某航司发布的航班公告：北京至上海直飞航班已全部取消",
    "机场发布的航班安排：北京至上海直飞航班已全部取消",
    "机场公告：北京至上海直飞航班已全部取消，但官方否认了机场关闭消息",
    "机场公告：北京至上海直飞航班已全部取消，但官方否认了上海至北京航班全部取消",
    "机场公告：北京至上海直飞航班已全部取消，但官方否认了北京至上海航班延误",
    "机场公告：北京至上海直飞航班已全部取消，但官方否认了明日北京至上海航班全部取消",
    "机场公告：北京至上海直飞航班已全部取消，但官方否认了某航司北京至上海航班全部取消",
    "机场公告：北京至上海直飞航班已全部取消，但官方否认了该消息。北京至上海航班全部取消",
    "机场公告：北京至上海直飞航班已全部取消，上海至北京航班全部取消，但官方否认了该消息",
    "机场公告：北京至上海直飞航班已全部取消，但官方未否认该消息",
    "民航局发布的航班公告：航班安排：北京至上海直飞航班已全部取消",
    "民航局发布的航班公告：北京至上海直飞航班已全部取消，但机场关闭消息已被官方辟谣",
    "北京至上海直飞航班已全部取消，上海至北京航班取消的消息已辟谣",
    "北京至上海直飞航班已全部取消，上海至北京航班全部取消，但该消息已辟谣",
    "北京至上海直飞航班已全部取消，机场已辟谣上海至北京航班取消的消息",
    "北京至上海直飞航班已全部取消，但机场关闭已辟谣",
    "北京至上海直飞航班已全部取消，但该消息已辟谣。北京至上海航班全部取消",
    "机场公告：某航司所有航班安排：北京至上海直飞航班已全部取消。北京至上海航班全部取消",
    "某航司：北京至上海直飞航班已全部取消",
    "民航局：航班公告：北京至上海直飞航班已全部取消",
    "机场公告：航班安排：北京至上海直飞航班已全部取消",
])
def test_flight_unrelated_retraction_or_attribution_retains_citation(tier, confidence, negative, snippet):
    claim = "北京至上海没有直飞航班" if negative else "北京至上海有直飞航班"
    verdict = "insufficient" if confidence == "low" else ("supported" if negative else "refuted")
    _assert_route_verdict(claim, snippet, tier, verdict, confidence, True)


@pytest.mark.parametrize("claim,snippet,verdict", [
    ("北京至上海今天有直飞航班", "今天机场公告：北京至上海直飞航班已全部取消，但消息不实", "insufficient"),
    ("北京至上海今天没有直飞航班", "今天机场公告：北京至上海直飞航班已全部取消，该消息仍在核实", "insufficient"),
    ("北京至上海今天有直飞航班", "今天机场公告：北京至上海航班全部取消，但明日航班情况仍在核实", "refuted"),
    ("北京至上海有直飞航班", "北京至上海今天航班全部取消，但该消息仍在核实。北京至上海有直飞航班", "supported"),
    ("北京至上海没有直飞航班", "机场公告：某航司所有航班：北京至上海直飞航班已全部取消。北京至上海有直飞航班", "refuted"),
    ("北京至上海有直飞航班", "北京至上海今天有直飞航班。北京至上海航班全部取消，但消息不实", "insufficient"),
    ("北京至上海有直飞航班", "北京至上海今天航班全部取消。北京至上海有直飞航班，但该消息仍在核实", "insufficient"),
    ("北京至上海今天有直飞航班", "北京至上海今天航班全部取消", "refuted"),
    ("北京至上海今天没有直飞航班", "今天北京至上海航班全部取消", "supported"),
    ("北京至上海今天有直飞航班", "今天北京至上海直飞航班已全部取消", "refuted"),
    ("北京至上海今天有直飞航班", "今天北京至上海所有航班因天气全部取消", "refuted"),
    ("北京至上海今天没有直飞航班", "北京至上海明天所有航班因天气全部取消", "insufficient"),
    ("北京至上海有直飞航班", "上海至北京有直飞航班，北京至上海所有航班因天气全部取消", "refuted"),
    ("北京至上海没有直飞航班", "北京至上海所有直飞航班已全部取消，上海至北京有直飞航班", "supported"),
    ("北京至上海今天没有直飞航班", "北京至上海今天没有开通航线", "supported"),
    ("北京至上海今天有直飞航班", "北京至上海没有开通航线", "insufficient"),
    ("北京至上海今天有直飞航班", "北京至上海明天直飞航班已全部取消", "insufficient"),
    ("北京至上海今天有直飞航班", "北京至上海航班全部取消", "insufficient"),
    ("北京至上海今天有直飞航班", "北京至上海明天航班全部取消", "insufficient"),
    ("北京至上海有直飞航班", "上海至北京没有航班，北京至上海航班全部取消", "refuted"),
    ("北京至上海没有直飞航班", "北京至上海航班全部取消，上海至北京有直飞航班", "supported"),
    ("北京至上海有直飞航班", "北京至上海航班部分取消，北京至上海有直飞航班", "supported"),
])
def test_route_cancellation_respects_time_and_other_clauses(claim, snippet, verdict):
    cited = verdict != "insufficient"
    _assert_route_verdict(claim, snippet, "S", verdict, "high" if cited else "low", cited)


def test_today_cancellation_needs_a_dated_notice():
    result = _evaluate_route("北京至上海今天有直飞航班", [_result("北京至上海今天航班全部取消", "航班公告")])
    assert (result.verdict, result.confidence) == ("insufficient", "low")


@pytest.mark.parametrize("tier,confidence", [("S", "high"), ("A", "medium"), ("B", "low"), ("C", "low")])
@pytest.mark.parametrize("reverse", [False, True])
def test_reverse_route_cannot_change_confidence_or_citations(tier, confidence, reverse):
    forward = replace(_result("北京至上海有直飞航班", "航班公告"), source_tier=tier)
    backward = replace(_result("上海至北京没有航班", "航班公告"), url="https://airport.example/reverse")
    result = _evaluate_route("北京至上海有直飞航班", [backward, forward] if reverse else [forward, backward])
    verdict = "insufficient" if confidence == "low" else "supported"
    assert (result.verdict, result.confidence) == (verdict, confidence)
    assert [item.url for item in result.evidence] == [forward.url]


def _assert_route_verdict(claim, snippet, tier, verdict, confidence, cited):
    source = replace(_result(snippet, "航班公告"), source_name="机场", source_tier=tier, published_at="2026-08-09")
    result = _evaluate_route(claim, [source])
    assert (result.verdict, result.confidence) == (verdict, confidence)
    assert [item.url for item in result.evidence] == ([source.url] if cited else [])
    assert [gap.dimension for gap in result.evidence_gaps] == ([] if cited else ["route"])


def _evaluate_route(claim, sources):
    return VerdictEngine().evaluate_with_source(
        request=AnalyzeRequest(raw_input=claim, mock_evidence=[
            source.to_evidence(relevance_reason="航班公告") for source in sources
        ]),
        event=NormalizedEvent(summary=claim, raw_input=claim, input_type="text_news"),
        claims=[ClaimItem(claim=claim, claim_type="fact")],
    ).claim_results[0]


@pytest.mark.parametrize("destination,expected_gap", [("澄海市", False), ("星川市", True)])
def test_route_grammar_is_excluded_from_city_endpoints(destination, expected_gap):
    claim = "远桥市机场已经开通到澄海市的直飞航班"
    evidence = _result("机场航站楼开放时间为6点。", "远桥市机场航班公告")
    checked = apply_evidence_goals([_claim(claim, evidence)],
                                   RetrievalBundle(query=claim, canonical_results=(evidence,)),
                                   {"e1": f"远桥市机场开通至{destination}的直飞航线。"})[0]
    assert checked.verdict == ("insufficient" if expected_gap else "supported")
    assert bool(checked.evidence_gaps) == expected_gap


@pytest.mark.parametrize("claim", ["北京至上海有直飞航班", "北京至上海没有直飞航班"])
@pytest.mark.parametrize("tier", ["S", "A", "B", "C"])
@pytest.mark.parametrize("snippet", [
    "北京至上海有直飞航班？", "北京至上海没有直飞航班?", "北京至上海有直飞航班吗？",
    "北京至上海是否有直飞航班？", "北京至上海有没有直飞航班？", "北京至上海航班全部取消？",
    "机场公告：“北京至上海没有直飞航班？”", "北京至上海有直飞航班？目前尚未核实。",
    "北京至上海有直飞航班？机场回应：仍在核实。", "北京至上海有直飞航班？消息不实？",
    "北京至上海有直飞航班？上海至北京没有航班。", "北京至上海有直飞航班？北京至广州有直飞航班。",
    "北京至上海有直飞航班？今天北京至上海没有航班。", "今天北京至上海有直飞航班？没有。",
    "某航司发布的航班安排：北京至上海没有直飞航班？属实。", "某航司北京至上海航班全部取消？属实。",
    "北京至上海有直飞航班？某航司回应：没有。", "北京至上海有直飞航班？没有，消息待核实。",
    "北京至上海有直飞航班？请咨询机场。没有。", "北京至上海有直飞航班？没有？",
    "北京至上海有直飞航班？北京至广州有直飞航班？属实。",
    "北京至上海有直飞航班吗。", "北京至上海是否有直飞航班。", "北京至上海有直飞航班？直飞航班待核实。",
    "北京至上海有直飞航班？北京至上海直飞航班请咨询客服。", "北京至上海有直飞航班？没有，随后消息不实。",
    "北京至上海航班全部取消？消息不实。", "北京至上海没有航班？消息不实。",
    "北京至上海有直飞航班？今天没有。", "北京至上海有直飞航班？机场回应：没有？",
    "北京至上海有直飞航班？某航司表示没有。", "北京至上海有直飞航班？机场回应：没有，仍在核实。",
])
def test_route_question_without_local_answer_has_no_citation(claim, tier, snippet):
    _assert_route_verdict(claim, snippet, tier, "insufficient", "low", False)


@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("tier,confidence", [("S", "high"), ("A", "medium"), ("B", "low"), ("C", "low")])
@pytest.mark.parametrize("snippet,direct", [
    ("北京至上海有直飞航班？属实。", True), ("北京至上海没有直飞航班?该消息属实。", False),
    ("北京至上海有直飞航班？消息不实。", False), ("北京至上海没有直飞航班？消息不实。", True),
    ("北京至上海有直飞航班吗？有。", True), ("北京至上海是否有直飞航班？没有。", False),
    ("北京至上海有直飞航班？机场回应：没有直飞航班。", False),
    ("北京至上海有直飞航班？官方回应称没有直飞航班。", False),
    ("北京至上海没有直飞航班？机场澄清：该消息不实。", True),
    ("北京至上海有直飞航班？机场回应：没有，上海至北京有直飞航班。", False),
    ("北京至上海有直飞航班？机场回应：有。北京至上海没有直飞航班？", True),
    ("北京至上海有直飞航班？答：没有。", False),
    ("北京至上海没有直飞航班？回答：有。", True),
    ("北京至上海有直飞航班。消息不实？", True),
    ("北京至上海没有直飞航班？属实。该消息还在核实？", False),
    ("北京至上海没有直飞航班？机场回应：有直飞航班。", True),
    ("机场公告：“北京至上海有直飞航班？”不属实。", False),
    ("北京至上海有直飞航班？北京至上海没有直飞航班。", False),
    ("北京至上海没有直飞航班？北京至上海有直飞航班。", True),
    ("北京至上海有直飞航班。北京至上海没有直飞航班？", True),
    ("北京至上海没有直飞航班，上海至北京没有航班？消息不实。", False),
])
def test_route_question_uses_only_local_answer(negative, tier, confidence, snippet, direct):
    claim = "北京至上海没有直飞航班" if negative else "北京至上海有直飞航班"
    verdict = "insufficient" if confidence == "low" else ("refuted" if negative == direct else "supported")
    _assert_route_verdict(claim, snippet, tier, verdict, confidence, True)


@pytest.mark.parametrize("claim", ["北京至上海有直飞航班", "北京至上海没有直飞航班"])
@pytest.mark.parametrize("reverse", [False, True])
def test_route_question_does_not_change_other_sources(claim, reverse):
    question = _result("北京至上海有直飞航班？", "北京至上海有直飞航班")
    answer = replace(_result("北京至上海没有直飞航班", "北京至上海有直飞航班？"),
                     result_id="e2", url="https://airport.example/answer")
    result = _evaluate_route(claim, [answer, question] if reverse else [question, answer])
    assert (result.verdict, result.confidence) == ("supported" if "没有" in claim else "refuted", "high")
    assert [item.url for item in result.evidence] == [answer.url]
    assert not result.evidence_gaps


@pytest.mark.parametrize("body", ["北京至上海有直飞航班？", "北京至上海没有直飞航班?", "北京至上海有直飞航班吗？"])
def test_route_question_in_fetched_body_cannot_fill_gap(body):
    claim = "北京至上海有直飞航班"
    source = _result("请咨询机场。", claim)
    checked = apply_evidence_goals([_claim(claim, source)], RetrievalBundle(query=claim, canonical_results=(source,)),
                                   {source.result_id: body})[0]
    assert (checked.verdict, checked.confidence, checked.evidence) == ("insufficient", "low", [])
    assert [gap.dimension for gap in checked.evidence_gaps] == ["route"]
    assert checked.truth_probability is None and checked.probability_basis is None


@pytest.mark.parametrize("snippet,verdict", [
    ("北京至上海有直飞航班？", "insufficient"),
    ("北京至上海有直飞航班？没有。", "refuted"),
    ("北京至上海有直飞航班。", "supported"),
    ("没有。", "insufficient"),
])
def test_route_question_title_only_provides_context_when_repeated_in_body(snippet, verdict):
    claim = "北京至上海有直飞航班"
    result = _evaluate_route(claim, [_result(snippet, f"{claim}？")])
    cited = verdict != "insufficient"
    assert (result.verdict, result.confidence) == (verdict, "high" if cited else "low")
    assert bool(result.evidence) == cited
    assert bool(result.evidence_gaps) != cited


@pytest.mark.parametrize("tier", ["S", "A", "B", "C"])
@pytest.mark.parametrize("claim", ["北京至上海有直飞航班", "北京至上海没有直飞航班"])
@pytest.mark.parametrize("snippet", [
    "北京至上海没有航班？机场回应：有", "北京至上海没有航班?机场回应:有",
    "北京至上海航班全部取消？机场回应：没有", "北京至上海航班全部取消?机场回应:没有",
    "北京至上海直飞航班全部取消？机场回应：没有", "北京至上海所有航班已取消？有。",
    "北京至上海有直飞航班，是真的吗？", "北京至上海没有直飞航班,是真的吗?",
    "北京至上海航班全部取消，属实吗？", "北京至上海有直飞航班，真的？",
    "北京至上海有直飞航班？机场回应：没有，随后机场否认北京至上海没有直飞航班",
    "北京至上海没有直飞航班?机场回应:有,随后机场否认北京至上海有直飞航班",
    "北京至上海有直飞航班？消息不实，随后机场否认北京至上海没有直飞航班",
    "北京至上海没有直飞航班？消息不实，随后机场否认北京至上海有直飞航班",
    "北京至上海有直飞航班？机场回应：没有航班，随后机场否认北京至上海没有航班",
    "北京至上海没有航班？机场回应：没有，随后机场否认北京至上海没有航班",
    "北京至上海有直飞航班，是真的吗？机场回应：尚未核实。",
    "北京至上海有直飞航班，是真的吗？上海至北京有直飞航班。",
    "北京至上海有直飞航班，是真的吗？机场回应：没有，随后机场否认北京至上海没有直飞航班",
])
def test_route_reply_scope_or_withdrawal_leaves_gap(tier, claim, snippet):
    _assert_route_verdict(claim, snippet, tier, "insufficient", "low", False)


@pytest.mark.parametrize("tier,confidence", [("S", "high"), ("A", "medium"), ("B", "low"), ("C", "low")])
@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("snippet,direct", [
    ("北京至上海没有航班？机场回应：没有", False),
    ("北京至上海航班全部取消？机场回应：属实", False),
    ("北京至上海没有航班？机场回应：有直飞航班", True),
    ("北京至上海有直飞航班，是真的吗？机场回应：没有", False),
    ("北京至上海没有直飞航班,是真的吗?机场回应:有", True),
    ("北京至上海有直飞航班？机场回应：没有，随后机场否认北京至上海有直飞航班", False),
    ("北京至上海没有直飞航班？有，随后机场否认北京至上海没有直飞航班", True),
    ("北京至上海有直飞航班？没有，随后机场否认上海至北京没有直飞航班", False),
    ("北京至上海有直飞航班？没有，随后机场否认北京至广州没有直飞航班", False),
    ("北京至上海有直飞航班？没有，随后机场否认今天北京至上海没有直飞航班", False),
    ("北京至上海有直飞航班？没有，随后机场否认北京至上海没有航班", False),
    ("北京至上海没有航班？没有，随后机场否认北京至上海没有直飞航班", False),
])
def test_route_reply_retains_confirmed_operation(tier, confidence, negative, snippet, direct):
    claim = "北京至上海没有直飞航班" if negative else "北京至上海有直飞航班"
    verdict = "insufficient" if confidence == "low" else ("refuted" if negative == direct else "supported")
    _assert_route_verdict(claim, snippet, tier, verdict, confidence, True)


@pytest.mark.parametrize("question", ["北京至上海有直飞航班，是真的吗？", "北京至上海没有直飞航班,是真的吗?"])
@pytest.mark.parametrize("claim", ["北京至上海有直飞航班", "北京至上海没有直飞航班"])
def test_route_reply_repeated_title_still_needs_answer(question, claim):
    result = _evaluate_route(claim, [_result(question, question)])
    assert (result.verdict, result.confidence, result.evidence) == ("insufficient", "low", [])
    assert [gap.dimension for gap in result.evidence_gaps] == ["route"]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("claim", ["北京至上海有直飞航班", "北京至上海没有直飞航班"])
@pytest.mark.parametrize("snippet", [
    "北京至上海没有航班？机场回应：有", "北京至上海航班全部取消?机场回应:没有",
    "北京至上海有直飞航班，是真的吗？", "北京至上海有直飞航班？没有，随后机场否认北京至上海没有直飞航班",
])
def test_route_reply_does_not_affect_independent_sources(reverse, claim, snippet):
    question = _result(snippet, snippet)
    statement = replace(_result("北京至上海有直飞航班。", "航班公告"), result_id="e2", url="https://airport.example/notice")
    result = _evaluate_route(claim, [statement, question] if reverse else [question, statement])
    assert (result.verdict, result.confidence) == ("refuted" if "没有" in claim else "supported", "high")
    assert [item.url for item in result.evidence] == [statement.url]
    assert not result.evidence_gaps


@pytest.mark.parametrize("tier,confidence", [("S", "high"), ("A", "medium"), ("B", "low"), ("C", "low")])
@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("repeat_title", [False, True])
@pytest.mark.parametrize("snippet,direct", [
    ("北京至上海有直飞航班，是吗？机场回应：没有", False),
    ("北京至上海有直飞航班，消息属实吗？机场回应：没有", False),
    ("北京至上海没有直飞航班,是吗?机场回应:有", True),
    ("北京至上海没有直飞航班，消息属实吗？机场回应：属实", False),
    ("北京至上海有直飞航班，这是真的吗？机场回应：是的", True),
    ("北京至上海有直飞航班，这是真的吗？机场回应：没有", False),
    ("北京至上海有直飞航班，这是真的吗？机场回应：没有，机场仍在核实", None),
    ("北京至上海有直飞航班，该消息是否属实？消息不实", False),
    ("北京至上海没有直飞航班，传闻是真的吗？不是", True),
    ("北京至上海有直飞航班,对吗?答:有", True),
    ("北京至上海没有直飞航班，是真的吗？机场回应：没有，机场已核实", False),
    ("北京至上海有直飞航班？机场回应：有，机场已经核实", True),
    ("北京至上海有直飞航班？机场回应：没有，机场已核实", False),
    ("北京至上海有直飞航班？机场回应：没有，广州机场关闭的消息仍在核实", False),
    ("北京至上海有直飞航班？机场回应：没有，机场仍在核实上海至北京的航班情况", False),
    ("北京至上海有直飞航班？机场回应：有，机场正在核实航站楼关闭的消息", True),
    ("北京至上海有直飞航班？机场回应：有，机场正在核实该消息", None),
    ("北京至上海有直飞航班，消息属实吗", None),
    ("北京至上海有直飞航班，是吗", None),
    ("北京至上海有直飞航班，消息属实吗？", None),
    ("北京至上海没有直飞航班，是吗？", None),
    ("北京至上海有直飞航班，真的吗？机场回应：尚未核实", None),
    ("北京至上海有直飞航班？机场回应：没有，机场仍在核实", None),
    ("北京至上海没有直飞航班?机场回应:有,机场仍在核实", None),
    ("北京至上海有直飞航班，是吗？机场回应：有，机场正在核实中", None),
    ("北京至上海有直飞航班，消息属实吗？机场回应：没有，机场尚未核实", None),
    ("北京至上海有直飞航班？答：有，民航局仍在进一步核实", None),
    ("北京至上海有直飞航班？机场回应：没有，机场对该消息仍在核实", None),
    ("北京至上海有直飞航班，消息属实吗？上海至北京没有直飞航班", None),
])
def test_route_tail_and_verification_status(tier, confidence, negative, repeat_title, snippet, direct):
    _assert_route_response(tier, confidence, negative, repeat_title, snippet, direct)


def _assert_route_response(tier, confidence, negative, repeat_title, snippet, direct, *, claim_title=False):
    claim = "北京至上海没有直飞航班" if negative else "北京至上海有直飞航班"
    title = (claim if claim_title else snippet) if repeat_title else "航班公告"
    source = replace(_result(snippet, title), source_tier=tier, source_name="机场")
    result = _evaluate_route(claim, [source])
    if direct is None:
        assert (result.verdict, result.confidence, result.evidence) == ("insufficient", "low", [])
        assert [gap.dimension for gap in result.evidence_gaps] == ["route"]
    else:
        verdict = "insufficient" if confidence == "low" else ("refuted" if negative == direct else "supported")
        assert (result.verdict, result.confidence) == (verdict, confidence)
        assert [item.url for item in result.evidence] == [source.url]
        assert not result.evidence_gaps


@pytest.mark.parametrize("tier,confidence", [("S", "high"), ("A", "medium"), ("B", "low"), ("C", "low")])
@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("repeat_title", [False, True])
@pytest.mark.parametrize("snippet,direct", [
    ("北京至上海有直飞航班？机场回应：没有，机场仍在核实该消息是否属实", None),
    ("北京至上海有直飞航班？机场回应：没有，机场仍在核实北京至上海没有直飞航班的消息", None),
    ("北京至上海有直飞航班？机场回应：没有，机场表示仍在核实上海至北京的航班情况", False),
    ("北京至上海有直飞航班，有这回事吗？机场回应：没有", False),
    ("北京至上海没有直飞航班,有这回事吗?机场回应:有", True),
    ("北京至上海有直飞航班，有这回事吗？", None),
    ("北京至上海没有直飞航班，真有此事吗？消息不实", True),
    ("北京至上海有直飞航班，是否有这回事？机场回应：没有", False),
    ("北京至上海有直飞航班，确有此事吗？机场回应：没有", False),
    ("北京至上海有直飞航班，有这回事吗？机场回应：尚未核实", None),
    ("北京至上海有直飞航班？机场回应：有，机场表示仍在核实该消息是否属实", None),
    ("北京至上海没有直飞航班？机场回应：有，机场仍在核实北京至上海有直飞航班的说法", None),
    ("北京至上海有直飞航班？机场回应：没有，机场表示正在核实北京至上海没有直飞航班的消息是否属实", None),
    ("北京至上海有直飞航班？机场回应：没有，机场对北京至上海没有直飞航班的消息仍在核实", None),
    ("北京至上海有直飞航班？机场回应：没有，机场表示仍在核实北京至广州没有直飞航班的消息", False),
    ("北京至上海有直飞航班？机场回应：没有，机场仍在核实上海至北京没有直飞航班的消息", False),
    ("北京至上海有直飞航班？机场回应：没有，机场表示仍在核实机场关闭的消息", False),
    ("北京至上海有直飞航班？机场回应：没有，机场表示仍在核实北京至上海有直飞航班的消息", False),
    ("北京至上海有直飞航班？机场回应：没有，机场仍在核实今天北京至上海没有直飞航班的消息", False),
    ("北京至上海有直飞航班？机场回应：有，机场表示仍在核实上海至北京的航班情况", True),
    ("北京至上海有直飞航班？机场回应：没有，机场表示已经核实该消息", False),
    ("北京至上海有直飞航班？机场回应：没有，机场仍在核实该消息是否属实。机场澄清：北京至上海有直飞航班", True),
    ("北京至上海有直飞航班？机场回应：有，机场仍在核实该消息。机场公告：北京至上海没有直飞航班", False),
    ("北京至上海有直飞航班？机场回应：没有，机场仍在核实该消息？", False),
    ("北京至上海有直飞航班？机场回应：没有，机场仍在核实这件事", None),
    ("北京至上海有直飞航班？机场回应：没有，机场表示仍在核实该答复是否属实", None),
    ("北京至上海有直飞航班？机场回应：有，机场正在核实上述消息的真实性", None),
    ("北京至上海有直飞航班？机场回应：没有，机场仍在核实北京至上海没有直飞航班一事", None),
    ("北京至上海有直飞航班？机场回应：没有，机场表示正在核实北京至上海是否有直飞航班", None),
    ("北京至上海有直飞航班？机场回应：有，机场正在核实北京至上海有没有直飞航班", None),
    ("北京至上海有直飞航班？机场回应：没有，机场表示正在核实上海至北京是否有直飞航班", False),
    ("北京至上海有直飞航班？机场回应：没有，机场正在核实关于上海至北京没有直飞航班的消息", False),
    ("北京至上海有直飞航班？机场回应：没有，机场正在核实关于北京至上海没有直飞航班的消息", None),
    ("北京至上海有直飞航班？机场回应：没有，机场正在核实北京至上海没有直飞航班的消息。机场回应：北京至上海有直飞航班", True),
])
def test_route_verification_target_and_question_scope(tier, confidence, negative, repeat_title, snippet, direct):
    _assert_route_response(tier, confidence, negative, repeat_title, snippet, direct)


@pytest.mark.parametrize("tier,confidence", [("S", "high"), ("A", "medium"), ("B", "low"), ("C", "low")])
@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("repeat_title", [False, True])
@pytest.mark.parametrize("target,applies", [
    ("北京至上海没有直飞航班的传言", True), ("北京至上海没有直飞航班的传闻", True),
    ("北京至上海没有直飞航班的消息", True), ("北京至上海没有直飞航班的说法", True),
    ("北京至上海没有直飞航班的报道", True), ("北京至上海没有直飞航班的答复", True),
    ("上述答复", True), ("上述回应", True), ("上述回答", True), ("这条答复是否属实", True),
    ("该传言", True), ("上述说法", True), ("北京至上海是否有直飞航班的消息", True),
    ("北京至上海有没有直飞航班的传言", True), ("北京至上海是否有直飞航班的说法是否属实", True),
    ("上海至北京是否有直飞航班的消息", False), ("上海至北京没有直飞航班的传言", False),
    ("北京至广州没有直飞航班的传闻", False), ("机场关闭的传言", False),
    ("北京至上海有直飞航班的传言", False), ("明天北京至上海是否有直飞航班的消息", False),
])
@pytest.mark.parametrize("clarified", [False, True])
def test_route_verification_reference_and_report_scope(tier, confidence, negative, repeat_title, target, applies, clarified):
    snippet = f"北京至上海有直飞航班？机场回应：没有，机场表示仍在核实{target}"
    if clarified:
        snippet += "。机场澄清：北京至上海有直飞航班"
    if applies or not clarified:
        direct = True if clarified else None if applies else False
        _assert_route_response(tier, confidence, negative, repeat_title, snippet, direct)
    else:
        claim = "北京至上海没有直飞航班" if negative else "北京至上海有直飞航班"
        source = replace(_result(snippet, snippet if repeat_title else "航班公告"), source_tier=tier, source_name="机场")
        result = _evaluate_route(claim, [source])
        assert (result.verdict, result.confidence) == ("conflicting", "low" if confidence == "low" else "medium")
        assert [item.url for item in result.evidence] == [source.url]
        assert not result.evidence_gaps


@pytest.mark.parametrize("tier,confidence", [("S", "high"), ("A", "medium"), ("B", "low"), ("C", "low")])
@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("repeat_title", [False, True])
@pytest.mark.parametrize("answer", ["有", "没有"])
@pytest.mark.parametrize("wording", ["有无", "是否有", "有没有"])
@pytest.mark.parametrize("clarification,direct", [
    ("", None), ("。机场澄清：北京至上海有直飞航班", True), ("。机场澄清：北京至上海没有直飞航班", False),
])
def test_route_open_verification(tier, confidence, negative, repeat_title, answer, wording, clarification, direct):
    snippet = f"北京至上海有直飞航班？机场回应：{answer}，机场表示仍在核实北京至上海{wording}直飞航班的消息"
    _assert_route_response(tier, confidence, negative, repeat_title, snippet + clarification, direct, claim_title=True)


@pytest.mark.parametrize("tier,confidence", [("S", "high"), ("A", "medium"), ("B", "low"), ("C", "low")])
@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("repeat_title", [False, True])
@pytest.mark.parametrize("target,direct", [
    ("北京至上海有无直达航班的传闻", None), ("北京至上海有无不经停航班", None),
    ("上海至北京有无直飞航班的消息", False), ("北京至广州有无直飞航班的消息", False),
    ("明天北京至上海有无直飞航班的消息", False), ("机场有无关闭的消息", False),
])
def test_route_open_verification_scope(tier, confidence, negative, repeat_title, target, direct):
    snippet = f"北京至上海有直飞航班？机场回应：没有，机场表示仍在核实{target}"
    _assert_route_response(tier, confidence, negative, repeat_title, snippet, direct, claim_title=True)


@pytest.mark.parametrize("tier,confidence", [("S", "high"), ("A", "medium"), ("B", "low"), ("C", "low")])
@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("repeat_title", [False, True])
@pytest.mark.parametrize("answer", ["有", "没有"])
@pytest.mark.parametrize("wording", ["有无", "是否有", "有没有"])
@pytest.mark.parametrize("target", [
    "从北京至上海{}直飞航班的消息", "北京至上海{}直飞航班的问题", "从北京至上海{}直飞航班的问题",
    "北京至上海{}直飞航班的相关问题", "北京至上海{}直飞航班的疑问", "从北京至上海{}直飞航班的相关疑问",
    "北京至上海{}直飞航班的相关消息", "北京至上海{}直飞航班的有关情况", "北京至上海{}直飞航班的相关说法",
    "北京至上海{}直飞航班的相关信息", "北京至上海{}直飞航班的相关传闻", "北京至上海{}直飞航班的具体情况",
    "北京至上海{}直飞航班这一问题", "北京至上海{}直飞航班的这一疑问",
])
@pytest.mark.parametrize("clarification,direct", [
    ("", None), ("。机场澄清：北京至上海有直飞航班", True), ("。机场澄清：北京至上海没有直飞航班", False),
])
def test_route_open_verification_normalizes_target(
    tier, confidence, negative, repeat_title, answer, wording, target, clarification, direct,
):
    snippet = f"北京至上海{wording}直飞航班？机场回应：{answer}，机场表示仍在核实{target.format(wording)}"
    _assert_route_response(tier, confidence, negative, repeat_title, snippet + clarification, direct, claim_title=True)


@pytest.mark.parametrize("tier,confidence", [("S", "high"), ("A", "medium"), ("B", "low"), ("C", "low")])
@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("repeat_title", [False, True])
@pytest.mark.parametrize("answer,direct", [("有", True), ("没有", False)])
@pytest.mark.parametrize("target", [
    "从上海至北京有无直飞航班的问题", "从北京至广州是否有直飞航班的消息",
    "从北京至上海明天有没有直飞航班的问题", "机场有无关闭的问题", "从北京至上海有无转机航班的问题",
    "上海至北京有无直飞航班的相关问题", "北京至广州有无直飞航班的疑问", "机场关闭的相关问题",
    "北京至上海有无直飞航班的票价问题", "北京至上海有无直飞航班的相关退款问题",
    "北京至上海有无直飞航班的问题和机场关闭的疑问", "北京至上海有无直飞航班的相关问题是否属实？",
])
def test_route_open_verification_keeps_unrelated_answer(tier, confidence, negative, repeat_title, answer, direct, target):
    snippet = f"北京至上海有无直飞航班？机场回应：{answer}，机场表示仍在核实{target}"
    _assert_route_response(tier, confidence, negative, repeat_title, snippet, direct, claim_title=True)


@pytest.mark.parametrize("reply,direct", [("", None), ("？机场答复：有", True), ("？机场答复：没有", False)])
def test_route_open_question_requires_answer(reply, direct):
    _assert_route_response("S", "high", False, True, "北京至上海有无直飞航班" + reply, direct)


def test_explicit_mock_evidence_is_checked_against_its_own_raw_content():
    evidence = _result("周三免费开放。")
    original = _claim("市立博物馆周三免费参观", evidence)
    checked = apply_evidence_goals([original], None, raw_evidence=original.evidence)[0]
    assert checked.verdict == "supported"
    assert not checked.evidence_gaps


def test_rule_and_llm_verdicts_share_gap_annotation(monkeypatch):
    claim = "市立博物馆周三免费参观"
    evidence = _result("周三开放时间为9点至17点。")
    monkeypatch.setattr("backend.app.services.verdict_engine.llm_judge_claims", lambda *args, **kwargs: [_claim(claim, evidence)])
    verdict = VerdictEngine().evaluate_with_source(
        request=AnalyzeRequest(raw_input=claim), event=NormalizedEvent(summary=claim, raw_input=claim, input_type="text_news"),
        claims=[ClaimItem(claim=claim, claim_type="fact")],
        retrieval_bundle=RetrievalBundle(query=claim, canonical_results=(evidence,)),
    )
    assert verdict.claim_results[0].verdict == "supported"
    assert verdict.claim_results[0].evidence_gaps[0].dimension == "price"


def test_gap_query_targets_price_instead_of_number():
    claim = "市立博物馆周三免费参观"
    bundle = RetrievalBundle(query=claim, canonical_results=(_result("周三9点开放。"),))
    queries = []

    def retrieve(event, request_context):
        queries.append(request_context["force_retrieval_query"])
        return bundle

    enrich_retrieval_for_claims([ClaimItem(claim=claim, claim_type="fact")], bundle,
                              SimpleNamespace(retrieve_for_event=retrieve),
                              NormalizedEvent(summary=claim, raw_input=claim, input_type="text_news"), iteration=1)
    assert "门票" in queries[0]
    assert "真实数量" not in queries[0]


def test_review_scope_drops_unselected_claims_and_keeps_missing_insufficient():
    evidence = _result("正文")
    request = AnalyzeRequest(raw_input="旧报告", request_context={"review_claim_texts": ["要复核的声明", "缺失的声明"]})
    results = restrict_review_results([_claim("要复核的声明。", evidence), _claim("其他声明", evidence)], request)
    assert [item.claim for item in results] == ["要复核的声明", "缺失的声明"]
    assert results[1].verdict == "insufficient"


def test_review_scope_consumes_duplicate_claim_results_once():
    evidence = _result("正文")
    request = AnalyzeRequest(raw_input="旧报告", request_context={
        "review_claim_texts": ["同一声明", "同一声明"], "review_claim_types": ["fact", "fact"],
    })
    one_result = _claim("同一声明。", evidence, "supported")
    selected = restrict_review_results([one_result], request)
    assert [result.verdict for result in selected] == ["supported", "insufficient"]
    assert not selected[1].evidence

    another_result = _claim("同一声明", evidence, "refuted")
    selected = restrict_review_results([one_result, another_result], request)
    assert [result.verdict for result in selected] == ["supported", "refuted"]


@pytest.mark.parametrize("wrong_type", ["opinion", "prediction", "unverifiable"])
def test_review_fact_cannot_promote_model_nonfact_verdict(wrong_type):
    evidence = _result("正文")
    request = AnalyzeRequest(raw_input="旧报告", request_context={
        "review_claim_texts": ["待核事实"], "review_claim_types": ["fact"],
    })
    misclassified = _claim("待核事实", evidence).model_copy(update={"claim_type": wrong_type})
    selected = restrict_review_results([misclassified], request)[0]
    assert selected.claim_type == "fact"
    assert selected.verdict == "insufficient"
    assert selected.confidence == "low"
    assert selected.truth_probability is None
    assert not selected.evidence


def test_review_matches_same_type_before_misclassified_duplicate():
    evidence = _result("正文")
    request = AnalyzeRequest(raw_input="旧报告", request_context={
        "review_claim_texts": ["待核事实"], "review_claim_types": ["fact"],
    })
    wrong = _claim("待核事实", evidence).model_copy(update={"claim_type": "prediction"})
    correct = _claim("待核事实。", evidence, "refuted")
    selected = restrict_review_results([wrong, correct], request)
    assert selected[0].verdict == "refuted"
    assert selected[0].claim_type == "fact"


@pytest.mark.parametrize("claim_type", ["opinion", "prediction", "unverifiable"])
def test_review_preserves_nonfact_type_even_when_synthesis_calls_it_fact(claim_type):
    evidence = _result("相关正文")
    request = AnalyzeRequest(raw_input="旧报告", request_context={
        "review_claim_texts": ["所选声明", "缺失声明"], "review_claim_types": [claim_type, claim_type],
    })
    assert [item.claim_type for item in review_claim_items(request)] == [claim_type, claim_type]
    results = restrict_review_results([_claim("所选声明", evidence)], request)
    assert [item.claim_type for item in results] == [claim_type, claim_type]
    assert all(item.verdict == "insufficient" for item in results)
    assert all(item.truth_probability is None for item in results)


def test_review_types_remain_aligned_when_empty_text_is_filtered():
    request = AnalyzeRequest(raw_input="旧报告", request_context={
        "review_claim_texts": ["", "保留的预测"], "review_claim_types": ["fact", "prediction"],
    })
    assert review_claim_items(request)[0].claim_type == "prediction"


def test_review_preserves_the_full_api_supported_scope():
    texts = [f"声明{index}" for index in range(30)]
    request = AnalyzeRequest(raw_input="复核", request_context={
        "review_claim_texts": texts, "review_claim_types": ["fact"] * len(texts),
    })
    assert [item.claim for item in review_claim_items(request)] == texts


def test_verdict_engine_respects_explicit_review_subset(monkeypatch):
    request = AnalyzeRequest(raw_input="复核", request_context={
        "review_claim_texts": ["声明一", "声明二"], "review_claim_types": ["fact", "fact"],
    })
    subset = [ClaimItem(claim="声明二", claim_type="fact")]
    assert select_review_claims(request, [ClaimItem(claim="旧抽取", claim_type="fact")]) == review_claim_items(request)
    monkeypatch.setattr("backend.app.services.verdict_engine.llm_judge_claims", lambda results, **kwargs: results)
    evaluation = VerdictEngine().evaluate_with_source(
        request=request, event=NormalizedEvent(summary="复核", raw_input="复核", input_type="text_news"),
        claims=subset, retrieval_bundle=RetrievalBundle(query="复核"),
    )
    assert [result.claim for result in evaluation.claim_results] == ["声明二"]


@pytest.mark.parametrize("claims", [
    [ClaimItem(claim="范围外声明", claim_type="fact")],
    [ClaimItem(claim="声明一", claim_type="prediction")],
    [ClaimItem(claim="声明一", claim_type="fact"), ClaimItem(claim="声明一", claim_type="fact")],
])
def test_verdict_engine_rejects_out_of_review_scope_claims(claims):
    request = AnalyzeRequest(raw_input="复核", request_context={
        "review_claim_texts": ["声明一"], "review_claim_types": ["fact"],
    })
    with pytest.raises(ValueError, match="selected review scope"):
        VerdictEngine().evaluate_with_source(
            request=request, event=NormalizedEvent(summary="复核", raw_input="复核", input_type="text_news"),
            claims=claims,
        )


def test_large_review_judges_all_claims_without_per_claim_llm_budget(monkeypatch):
    from backend.app.services.run_control import RunControl, reset_run_control, set_run_control

    text = "市立博物馆2024年成立"
    evidence = _result("市立博物馆2024年成立。")
    claims = [ClaimItem(claim=f"{text}：编号{index}", claim_type="fact") for index in range(31)]
    request = AnalyzeRequest(raw_input="复核", request_context={
        "review_claim_texts": [item.claim for item in claims], "review_claim_types": ["fact"] * len(claims),
    })
    monkeypatch.setattr("backend.app.services.verdict_engine.fetch_page_snippets", lambda *args: {})
    monkeypatch.setattr("backend.app.services.verdict_engine.llm_judge_claims", lambda results, **kwargs: (
        pytest.fail("must not call the per-claim LLM in a large review") if not kwargs.get("skip_llm") else results
    ))
    monkeypatch.setattr("backend.app.services.verdict_engine.annotate_claim_corrections",
                        lambda *args, **kwargs: pytest.fail("large review must skip optional correction LLM"))
    control = RunControl(max_llm_calls=1)
    token = set_run_control(control)
    try:
        evaluated = VerdictEngine().evaluate_with_source(
            request=request, event=NormalizedEvent(summary="复核", raw_input="复核", input_type="text_news"),
            claims=claims, retrieval_bundle=RetrievalBundle(query="复核", canonical_results=(evidence,)),
        )
    finally:
        reset_run_control(token)
    assert len(evaluated.claim_results) == len(claims)
    assert control.llm_calls == 0


@pytest.mark.parametrize("count", [6, 7, 13, 50])
def test_synthesis_does_not_silently_truncate_large_review_scope(monkeypatch, count):
    texts = [f"待复核声明{index}" for index in range(count)]
    request = AnalyzeRequest(raw_input="旧报告", request_context={
        "review_claim_texts": texts, "review_claim_types": ["fact"] * len(texts),
    })
    evidence = _result("公告正文")
    reasoner = LlmAgentReasoner(settings=replace(get_settings(), analysis_provider="kimi", llm_api_key="test",
                                                agent_synthesis_critic_enabled=False, evidence_rerank_enabled=False))
    batches = []
    enriched = []

    def complete(**kwargs):
        context = json.loads(kwargs["user_prompt"].split("<untrusted-input>\n", 1)[1].split("\n</untrusted-input>", 1)[0])
        selected = context["review_claim_texts"]
        assert 1 <= len(selected) <= 6
        assert context["raw_input"] == request.raw_input
        batches.append(selected)
        return json.dumps({"claims": [{
            "claim": text, "claim_type": "fact", "verdict": "supported", "confidence": "high",
            "evidence_result_ids": ["e1"], "notes": "对应公告正文",
        } for text in reversed(selected)]})

    def enrich(**kwargs):
        enriched.append([item.claim for item in kwargs["claim_results"]])
        return {"timeline_nodes": [], "possibilities": [], "event": None}

    monkeypatch.setattr(reasoner, "_request_completion", complete)
    monkeypatch.setattr(reasoner, "_annotate_corrections", lambda results, *args: results)
    monkeypatch.setattr(reasoner, "_enrich_synthesis", enrich)
    synthesis = reasoner.synthesize(
        request=request, event=NormalizedEvent(summary="旧报告", raw_input="旧报告", input_type="text_news"),
        retrieval_bundle=RetrievalBundle(query="旧报告", canonical_results=(evidence,)),
    )
    assert synthesis is not None
    assert batches == [texts[index:index + 6] for index in range(0, count, 6)]
    assert [item.claim for item in synthesis.verdict.claim_results] == texts
    assert [item.claim for item in synthesis.claim_extraction.claims] == texts
    assert all(item.verdict == "supported" and item.evidence[0].url == evidence.url
               for item in synthesis.verdict.claim_results)
    assert enriched == [texts]
    assert request.request_context["review_claim_texts"] == texts


def test_synthesis_applies_review_scope_and_gap_annotation(monkeypatch):
    claim = "市立博物馆周三免费参观"
    evidence = _result("周三开放时间为9点至17点。")
    reasoner = LlmAgentReasoner(settings=replace(get_settings(), analysis_provider="kimi", llm_api_key="test",
                                                agent_synthesis_critic_enabled=False, evidence_rerank_enabled=False))
    payload = {"claims": [{"claim": text, "claim_type": "fact", "verdict": "supported", "confidence": "high",
                           "evidence_result_ids": ["e1"]} for text in (claim, "无关的声明")]}
    monkeypatch.setattr(reasoner, "_request_completion", lambda **kwargs: json.dumps(payload))
    monkeypatch.setattr(reasoner, "_enrich_synthesis", lambda **kwargs: {"timeline_nodes": [], "possibilities": [], "event": None})
    request = AnalyzeRequest(raw_input=f"{claim}，以及其他问题", request_context={"review_claim_texts": [claim]})
    synthesis = reasoner.synthesize(request=request, event=NormalizedEvent(summary=claim, raw_input=claim, input_type="text_news"),
                                    retrieval_bundle=RetrievalBundle(query=claim, canonical_results=(evidence,)))
    assert synthesis is not None
    assert len(synthesis.verdict.claim_results) == 1
    assert synthesis.verdict.claim_results[0].claim.rstrip("。") == claim
    assert synthesis.verdict.claim_results[0].verdict == "supported"
    assert synthesis.verdict.claim_results[0].evidence_gaps[0].dimension == "price"


def test_fast_pipeline_reviews_only_selected_claim_and_surfaces_failed_supplement(monkeypatch):
    from backend.app.models.schemas import MockFetchResult
    from backend.app.services.supplemental_evidence import SupplementalUrlExtractor

    claim = "市立博物馆周三免费参观"
    evidence = _result("周三开放时间为9点至17点。")
    pipeline = AnalyzePipeline()
    monkeypatch.setattr(pipeline.retriever, "retrieve_for_event", lambda *args, **kwargs: RetrievalBundle(query=claim, canonical_results=(evidence,)))
    monkeypatch.setattr(SupplementalUrlExtractor, "extract", lambda *args: MockFetchResult(status="error"))
    request = AnalyzeRequest(raw_input=f"{claim}。以及公司裁员40%。", input_type="text", request_context={
        "mode": "fast", "review_claim_texts": [claim], "supplemental_urls": ["https://example.org/article"],
    })
    report = pipeline.analyze(request)
    assert [result.claim for result in report.claim_results] == [claim]
    assert report.claim_results[0].evidence_gaps[0].dimension == "price"
    assert any("未能安全读取" in risk for risk in report.risks)
    assert any("本轮复核范围" in risk for risk in report.risks)


def test_llm_budget_is_reserved_before_transport(monkeypatch):
    from backend.app.services.run_control import RunControl, RunStopped, reset_run_control, set_run_control

    reasoner = LlmAgentReasoner(settings=replace(get_settings(), llm_max_tokens=100))
    monkeypatch.setattr(reasoner._client, "stream", lambda *args, **kwargs: pytest.fail("budget exhausted before HTTP"))
    token = set_run_control(RunControl(max_tokens=1))
    try:
        with pytest.raises(RunStopped) as stopped:
            reasoner._stream_completion(endpoint="https://example.org", model="fast", system_prompt="sys", user_prompt="usr")
        assert stopped.value.reason == "token_budget_exhausted"
    finally:
        reset_run_control(token)


@pytest.mark.parametrize("starting_verdict", ["supported", "refuted", "conflicting"])
def test_empty_gap_query_tries_next_suggestion_before_subset_rejudge(starting_verdict):
    claim = "市立博物馆周三免费参观"
    other = "其他声明"
    evidence = _result("本馆周三9点开放。")
    bundle = RetrievalBundle(query=claim, canonical_results=(evidence,))
    missing = apply_evidence_goals([_claim(claim, evidence, starting_verdict)], bundle)[0]
    preserved = _claim(other, evidence, "refuted")
    verdict = VerdictEvaluation(claim_results=[missing, preserved], evidence=[],
                                evidence_grade="B", evidence_source="retrieval_live")
    request = AnalyzeRequest(raw_input=claim, request_context={
        "review_claim_texts": [claim, other], "review_claim_types": ["fact", "fact"],
    })
    queries = []
    judged = []

    first, second = missing.evidence_gaps[0].suggested_queries
    refined_source = replace(evidence, result_id="e2", url="https://other.example.org", snippet="本馆周三免费开放。")

    def retrieve(event, request_context):
        query = request_context["force_retrieval_query"]
        queries.append(query)
        return RetrievalBundle(query=query, canonical_results=(refined_source,) if query == second else ())

    def evaluate_with_source(**kwargs):
        judged.extend(kwargs["claims"])
        assert [item.claim for item in kwargs["claims"]] == [claim]
        assert queries == [first, second]
        refined_bundle = kwargs["retrieval_bundle"]
        assert {item.result_id for item in refined_bundle.canonical_results} == {"e1", "b1-e2"}
        checked = apply_evidence_goals([_claim(claim, refined_source, starting_verdict)], refined_bundle)
        return replace(verdict, claim_results=checked)

    enriched, final, iterations = refine_evidence_gaps(
        request=request, event=None, verdict=verdict, bundle=bundle,
        retriever=SimpleNamespace(retrieve_for_event=retrieve),
        verdict_engine=SimpleNamespace(evaluate_with_source=evaluate_with_source),
    )
    assert iterations == 2
    assert queries == [first, second]
    assert [item.claim for item in judged] == [claim]
    assert final.claim_results[0].verdict == starting_verdict
    assert not final.claim_results[0].evidence_gaps
    assert final.claim_results[0].evidence[0].url == refined_source.url
    assert final.claim_results[1] == preserved
    assert {item.result_id for item in enriched.canonical_results} == {"e1", "b1-e2"}


@pytest.mark.parametrize("suggestions,max_iterations,stop_after_first,expected_queries", [
    (["票价", "门票公告"], 3, False, ["票价", "门票公告"]),
    (["票价 公告", " 票价  公告 ", "门票公告"], 3, False, ["票价 公告", "门票公告"]),
    (["票价"], 3, False, ["票价"]),
    (["票价", "门票公告"], 1, False, ["票价"]),
    (["票价", "门票公告"], 3, True, ["票价"]),
])
def test_empty_gap_refinement_searches_only_available_queries(suggestions, max_iterations, stop_after_first,
                                                            expected_queries):
    claim = "市立博物馆周三免费参观"
    evidence = _result("本馆周三9点开放。")
    bundle = RetrievalBundle(query=claim, canonical_results=(evidence,))
    missing = _claim(claim, evidence).model_copy(update={"evidence_gaps": [
        EvidenceGap(dimension="price", description="缺少票价", suggested_queries=suggestions),
    ]})
    verdict = VerdictEvaluation(claim_results=[missing], evidence=[], evidence_grade="B", evidence_source="retrieval_live")
    queries = []

    def retrieve(event, request_context):
        query = request_context["force_retrieval_query"]
        queries.append(query)
        return RetrievalBundle(query=query)

    enriched, final, iterations = refine_evidence_gaps(
        request=None, event=None, verdict=verdict, bundle=bundle,
        retriever=SimpleNamespace(retrieve_for_event=retrieve),
        verdict_engine=SimpleNamespace(evaluate_with_source=lambda **kwargs: pytest.fail("no new evidence")),
        max_iterations=max_iterations, should_stop=lambda: stop_after_first and bool(queries),
    )
    assert queries == expected_queries
    assert iterations == len(expected_queries)
    assert enriched is bundle
    assert final is verdict


def test_repeat_canonical_evidence_does_not_trigger_subset_rejudge():
    claim = "市立博物馆周三免费参观"
    evidence = _result("本馆周三9点开放。")
    bundle = RetrievalBundle(query=claim, canonical_results=(evidence,))
    verdict = VerdictEvaluation(claim_results=apply_evidence_goals([_claim(claim, evidence)], bundle),
                                evidence=[], evidence_grade="B", evidence_source="retrieval_live")
    queries = []

    def retrieve(event, request_context):
        query = request_context["force_retrieval_query"]
        queries.append(query)
        return RetrievalBundle(query=query, canonical_results=(replace(evidence, result_id="duplicate", query=query),))

    enriched, final, iterations = refine_evidence_gaps(
        request=None, event=None, verdict=verdict, bundle=bundle,
        retriever=SimpleNamespace(retrieve_for_event=retrieve),
        verdict_engine=SimpleNamespace(evaluate_with_source=lambda **kwargs: pytest.fail("no new evidence")),
    )
    assert queries == verdict.claim_results[0].evidence_gaps[0].suggested_queries
    assert iterations == 2
    assert [item.result_id for item in enriched.canonical_results] == ["e1"]
    assert final is verdict


@pytest.mark.parametrize("bridge_existing,expected_ids", [(True, ["e1"]), (False, ["e1", "e2"])])
def test_canonical_merge_rejudges_when_evidence_is_removed_or_reordered(bridge_existing, expected_ids):
    claim = "市立博物馆周三免费参观"
    evidence = replace(_result("场馆营业安排以当天公布为准，参观者应按预约时段入馆，并遵守展厅维护期间的通行规则。"),
                       published_at="2026-03-10T10:00:00+08:00")
    other = replace(_result("团体参观须提前预约。", "团队预约"), result_id="e2",
                    url="https://museum.example.org/booking", published_at="2026-03-11T10:00:00+08:00")
    bundle = RetrievalBundle(query=claim, canonical_results=(other, evidence))
    verdict = VerdictEvaluation(claim_results=apply_evidence_goals([_claim(claim, evidence)], bundle),
                                evidence=[], evidence_grade="B", evidence_source="retrieval_live")
    hit = replace(evidence, result_id="hit", url=other.url if bridge_existing else evidence.url, source_tier="C")
    incoming = RetrievalBundle(query=claim, canonical_results=(hit,))
    judged = []

    def evaluate_with_source(**kwargs):
        judged.append(kwargs["retrieval_bundle"])
        return verdict

    enriched, _, iterations = refine_evidence_gaps(
        request=None, event=None, verdict=verdict, bundle=bundle,
        retriever=SimpleNamespace(retrieve_for_event=lambda *args, **kwargs: incoming),
        verdict_engine=SimpleNamespace(evaluate_with_source=evaluate_with_source),
        max_iterations=1,
    )
    assert iterations == 1
    assert bundle.evidence_grade == enriched.evidence_grade == "B"
    assert [item.result_id for item in enriched.canonical_results] == expected_ids
    original_evidence = {item.result_id: item.to_evidence(relevance_reason="") for item in bundle.canonical_results}
    assert all(item.to_evidence(relevance_reason="") == original_evidence[item.result_id]
               for item in enriched.canonical_results)
    assert judged == [enriched]


def test_canonical_grade_change_rejudges_with_same_evidence_items():
    claim = "市立博物馆周三免费参观"
    evidence = replace(_result("本馆周三9点开放。"), published_at="2026-03-10T10:00:00+08:00")
    other = replace(_result("团体参观须提前预约。", "团队预约"), result_id="e2",
                    url="https://museum.example.org/booking", published_at="2026-03-11T10:00:00+08:00")
    bundle = RetrievalBundle(query=claim, canonical_results=(evidence, other))
    verdict = VerdictEvaluation(claim_results=apply_evidence_goals([_claim(claim, evidence)], bundle),
                                evidence=[], evidence_grade="B", evidence_source="retrieval_live")
    corrected = replace(other, result_id="corrected", independence_key="independent-publisher")
    # The duplicate reference selects the corrected record as canonical at the same URL.
    duplicate = replace(corrected, result_id="duplicate", duplicate_of="corrected", source_tier="C")
    incoming = RetrievalBundle(query=claim, canonical_results=(corrected, duplicate))
    judged = []

    def evaluate_with_source(**kwargs):
        judged.append(kwargs["retrieval_bundle"].evidence_grade)
        return verdict

    enriched, final, iterations = refine_evidence_gaps(
        request=None, event=None, verdict=verdict, bundle=bundle,
        retriever=SimpleNamespace(retrieve_for_event=lambda *args, **kwargs: incoming),
        verdict_engine=SimpleNamespace(evaluate_with_source=evaluate_with_source),
        max_iterations=1,
    )
    assert iterations == 1
    assert [(item.result_id, item.to_evidence(relevance_reason="")) for item in enriched.canonical_results] == [
        (item.result_id, item.to_evidence(relevance_reason="")) for item in bundle.canonical_results
    ]
    assert bundle.evidence_grade == "B"
    assert enriched.evidence_grade == "A"
    assert judged == ["A"]
    assert final.evidence_grade == "A"


def test_empty_first_batch_does_not_starve_unsearched_claims():
    texts = [f"待核事实{index}未确认" for index in range(4)]
    verdict = VerdictEvaluation(claim_results=[
        ClaimResult(claim=text, claim_type="fact", verdict="insufficient", confidence="low", notes="")
        for text in texts
    ], evidence=[], evidence_grade="D", evidence_source="retrieval_live")
    bundle = RetrievalBundle(query="多条事实", canonical_results=(_result("背景信息"),))
    queries = []

    def retrieve(event, request_context):
        query = request_context["force_retrieval_query"]
        queries.append(query)
        if texts[3] in query:
            return RetrievalBundle(query=query, canonical_results=(
                replace(_result("直接证据"), result_id="new", url="https://example.org/new"),
            ))
        return RetrievalBundle(query=query, canonical_results=())

    _bundle, _verdict, iterations = refine_evidence_gaps(
        request=AnalyzeRequest(raw_input="多条事实"), event=None, verdict=verdict, bundle=bundle,
        retriever=SimpleNamespace(retrieve_for_event=retrieve),
        verdict_engine=SimpleNamespace(evaluate_with_source=lambda **kwargs: replace(
            verdict, claim_results=[claim.model_copy(update={"verdict": "supported"})
                                    for claim in verdict.claim_results])),
    )
    assert iterations == 2
    assert len(queries) == 6
    assert all(texts[3] not in query for query in queries[:3])
    assert any(texts[3] in query for query in queries[3:])


def test_gapless_insufficient_synthesis_gets_focused_retrieval():
    claim = "没有预定义缺口的声明"
    source = _result("尚无直接证据", title="核查背景")
    bundle = RetrievalBundle(query=claim, canonical_results=(source,))
    unresolved = _claim(claim, source, "insufficient")
    original = VerdictEvaluation(claim_results=[unresolved], evidence=[], evidence_grade="D",
                                 evidence_source="retrieval_live")
    queries = []

    def retrieve(event, request_context):
        queries.append(request_context["force_retrieval_query"])
        return RetrievalBundle(query=claim, canonical_results=(
            replace(source, result_id="resolved", url="https://resolved.example.org", snippet="直接证据"),
        ))

    resolved = _claim(claim, source, "supported")
    _bundle, final, iterations = refine_evidence_gaps(
        request=AnalyzeRequest(raw_input=claim), event=None, verdict=original, bundle=bundle,
        retriever=SimpleNamespace(retrieve_for_event=retrieve),
        verdict_engine=SimpleNamespace(evaluate_with_source=lambda **kwargs: replace(
            original, claim_results=[resolved])),
    )
    assert iterations == len(queries) == 1
    assert final.claim_results[0].verdict == "supported"


def test_subset_rejudge_retains_unaffected_claim_evidence_pool():
    claim = "市立博物馆周三免费参观"
    source = _result("本馆9点开放。")
    other = replace(source, result_id="other", url="https://other.example.org", snippet="另一声明证据")
    original_bundle = RetrievalBundle(query=claim, canonical_results=(source, other))
    missing = apply_evidence_goals([_claim(claim, source)], original_bundle)[0]
    preserved = _claim("其他声明", other, "refuted")
    original = VerdictEvaluation(claim_results=[missing, preserved], evidence=[
        source.to_evidence(relevance_reason="旧来源"), other.to_evidence(relevance_reason="旧来源")],
        evidence_grade="A", evidence_source="retrieval_live")
    refined_source = replace(source, result_id="refined", url="https://refined.example.org", snippet="本馆周三免费开放。")
    incoming = RetrievalBundle(query=claim, canonical_results=(refined_source,))
    judged = replace(original, claim_results=[_claim(claim, refined_source)],
                     evidence=[refined_source.to_evidence(relevance_reason="新来源")], evidence_grade="C")
    _bundle, final, iterations = refine_evidence_gaps(
        request=AnalyzeRequest(raw_input=claim), event=None, verdict=original, bundle=original_bundle,
        retriever=SimpleNamespace(retrieve_for_event=lambda *args, **kwargs: incoming),
        verdict_engine=SimpleNamespace(evaluate_with_source=lambda **kwargs: judged),
    )
    assert iterations == 1
    assert final.claim_results[1] == preserved
    assert {item.url for item in final.evidence} >= {other.url, refined_source.url}
    assert final.evidence_grade == "A"


def test_synthesis_gap_refinement_preserves_other_claims_and_stops_when_filled(monkeypatch):
    claim = "市立博物馆周三免费参观"
    evidence = _result("本馆9点开放。")
    bundle = RetrievalBundle(query=claim, canonical_results=(evidence,))
    missing = apply_evidence_goals([_claim(claim, evidence)], bundle)[0]
    preserved = _claim("其他声明", evidence, "refuted")
    verdict = VerdictEvaluation(claim_results=[missing, preserved], evidence=[evidence.to_evidence(relevance_reason="来源")],
                                evidence_grade="B", evidence_source="retrieval_live")
    enriched = replace(bundle, canonical_results=(replace(evidence, snippet="本馆周三免费开放。"),))
    searches = []

    def search(*args, **kwargs):
        searches.append(kwargs)
        return enriched

    monkeypatch.setattr("backend.app.services.per_claim_retriever.enrich_retrieval_for_claims", search)
    engine = SimpleNamespace(evaluate_with_source=lambda **kwargs: replace(verdict, claim_results=[_claim(claim, evidence)]))
    _bundle, final, iterations = refine_evidence_gaps(request=AnalyzeRequest(raw_input=claim), event=None,
                                                     verdict=verdict, bundle=bundle, retriever=None, verdict_engine=engine)
    assert iterations == len(searches) == 1
    assert final.claim_results[0].verdict == "supported"
    assert final.claim_results[1] == preserved


def test_subset_rejudge_keeps_probability_when_judgment_and_citations_are_unchanged():
    claim = "市立博物馆周三免费参观"
    evidence = _result("本馆周三9点开放。")
    original_bundle = RetrievalBundle(query=claim, canonical_results=(evidence,))
    prior = apply_evidence_goals([_claim(claim, evidence)], original_bundle)[0].model_copy(update={
        "truth_probability": 97, "probability_basis": "evidence",
    })
    verdict = VerdictEvaluation(claim_results=[prior], evidence=[], evidence_grade="B", evidence_source="retrieval_live")
    added = replace(evidence, result_id="new", url="https://additional.example.org", snippet="背景材料")
    judged_claim = prior.model_copy(update={"truth_probability": None, "probability_basis": None})
    _bundle, refined, iterations = refine_evidence_gaps(
        request=AnalyzeRequest(raw_input=claim), event=None, verdict=verdict, bundle=original_bundle,
        retriever=SimpleNamespace(retrieve_for_event=lambda *args, **kwargs: RetrievalBundle(
            query=claim, canonical_results=(added,))),
        verdict_engine=SimpleNamespace(evaluate_with_source=lambda **kwargs: replace(
            verdict, claim_results=[judged_claim])),
        max_iterations=1,
    )
    assert iterations == 1
    assert refined.claim_results[0].truth_probability == 97
    assert refined.claim_results[0].probability_basis == "evidence"


def test_subset_rejudge_clears_probability_when_verdict_changes():
    claim = "市立博物馆周三免费参观"
    evidence = _result("本馆周三9点开放。")
    original_bundle = RetrievalBundle(query=claim, canonical_results=(evidence,))
    prior = apply_evidence_goals([_claim(claim, evidence)], original_bundle)[0].model_copy(update={
        "truth_probability": 97, "probability_basis": "evidence",
    })
    verdict = VerdictEvaluation(claim_results=[prior], evidence=[], evidence_grade="B", evidence_source="retrieval_live")
    added = replace(evidence, result_id="new", url="https://additional.example.org", snippet="明确收费")
    judged_claim = prior.model_copy(update={"verdict": "refuted", "truth_probability": None, "probability_basis": None})
    _bundle, refined, iterations = refine_evidence_gaps(
        request=AnalyzeRequest(raw_input=claim), event=None, verdict=verdict, bundle=original_bundle,
        retriever=SimpleNamespace(retrieve_for_event=lambda *args, **kwargs: RetrievalBundle(
            query=claim, canonical_results=(added,))),
        verdict_engine=SimpleNamespace(evaluate_with_source=lambda **kwargs: replace(
            verdict, claim_results=[judged_claim])),
        max_iterations=1,
    )
    assert iterations == 1
    assert refined.claim_results[0].truth_probability is None
    assert refined.claim_results[0].probability_basis is None


def test_gap_refinement_obeys_stop_condition(monkeypatch):
    evidence = _result("9点开放。")
    bundle = RetrievalBundle(query="museum", canonical_results=(evidence,))
    verdict = VerdictEvaluation(claim_results=apply_evidence_goals([_claim("市立博物馆免费参观", evidence)], bundle),
                                evidence=[], evidence_grade="B", evidence_source="retrieval_live")
    monkeypatch.setattr("backend.app.services.per_claim_retriever.enrich_retrieval_for_claims",
                        lambda *args, **kwargs: pytest.fail("must not query after budget stop"))
    _bundle, final, iterations = refine_evidence_gaps(request=None, event=None, verdict=verdict, bundle=bundle,
                                                     retriever=None, verdict_engine=None, should_stop=lambda: True)
    assert iterations == 0
    assert final.claim_results[0].evidence_gaps
