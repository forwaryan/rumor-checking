"""A denial of an announcement must address the same company and percentage."""
from __future__ import annotations

import pytest

from backend.app.models.schemas import AnalyzeRequest, ClaimItem, EvidenceItem, NormalizedEvent, ReportProvenance
from backend.app.services.report_builder import ReportBuilder
from backend.app.services.verdict_engine import VerdictEngine
from backend.eval_regression_tests.conftest import load_eval_fixture

V03 = next(case for case in load_eval_fixture('verdict_cases.json') if case['case_id'] == 'V03')
CLAIM = V03['claim']
OFFICIAL, MEDIA = (EvidenceItem(**item) for item in V03['evidence'])


def evaluate(claim, evidence):
    event = NormalizedEvent(title=claim, summary=claim, raw_input=claim, input_type='text_news')
    result = VerdictEngine().evaluate_with_source(
        request=AnalyzeRequest(raw_input=claim, input_type='text_news', mock_evidence=evidence),
        event=event, claims=[ClaimItem(claim=claim, claim_type='fact')],
    )
    return ReportBuilder().build(
        event=event, claim_results=result.claim_results, timeline=[], evidence=result.evidence,
        evidence_grade=result.evidence_grade,
        provenance=ReportProvenance(source_type='backend_mock', event_source=event.event_source,
                                    claim_source='rule', evidence_source=result.evidence_source, timeline_source='none'),
    )


@pytest.mark.parametrize(('sources', 'confidence', 'probability'), [
    ([OFFICIAL], 'high', 10),
    ([MEDIA], 'medium', 22),
    ([MEDIA, OFFICIAL], 'high', 10),
])
def test_original_v03_denial_is_cited_in_report(sources, confidence, probability):
    report = evaluate(CLAIM, sources)
    result = report.claim_results[0]
    assert (result.verdict, result.confidence) == ('refuted', confidence)
    assert (result.truth_probability, result.probability_basis) == (probability, 'evidence')
    assert report.overall_credibility_label == 'low_credibility'
    assert result.evidence == report.sources == sorted(sources, key=lambda item: item.source_tier, reverse=True)


@pytest.mark.parametrize('snippet', [
    '公司未发布任何40%裁员计划。',
    '晨星生物未发布任何40%裁员计划。',
    '晨星生物回复称未有40%裁员安排。',
])
def test_denial_does_not_require_a_screenshot_disclaimer(snippet):
    item = OFFICIAL.model_copy(update={'snippet': snippet})
    result = evaluate(CLAIM, [item]).claim_results[0]
    assert (result.verdict, result.confidence) == ('refuted', 'high')
    assert result.evidence == [item]


@pytest.mark.parametrize(('claim', 'snippet'), [
    (CLAIM, '晨光生物未发布任何40%裁员计划，相关截图不实。'),
    (CLAIM, '晨星生物未发布任何20%裁员计划。'),
    (CLAIM, '公司未发布任何20%裁员计划，相关截图不实。'),
    (CLAIM, '晨星生物未发布任何40%涨薪计划。'),
    (CLAIM, '晨星生物尚未确认40%裁员计划。'),
    (CLAIM, '公司尚未确认40%裁员计划。'),
    (CLAIM, '晨星生物尚未确认已宣布裁员40%。'),
    (CLAIM, '网传晨星生物宣布裁员40%。'),
    (CLAIM, '晨星生物宣布裁员40%的消息尚未确认。'),
    (CLAIM, '公司未发布任何40%裁员计划，晨光生物正在裁员。'),
    (CLAIM, '晨星生物2025年未发布任何40%裁员计划。'),
    (CLAIM, '晨星生物未发布任何40%裁员计划的消息不实。'),
    (CLAIM, '晨星生物并未裁员40%。'),
    (CLAIM, '晨星生物尚未执行40%裁员计划。'),
    ('晨星生物已经裁员40%。', '晨星生物未发布任何40%裁员计划。'),
    ('晨星生物已经裁员40%。', OFFICIAL.snippet),
    ('晨星生物已经裁员40%。', MEDIA.snippet),
])
def test_unaligned_announcement_or_execution_is_insufficient(claim, snippet):
    result = evaluate(claim, [OFFICIAL.model_copy(update={'snippet': snippet})]).claim_results[0]
    assert (result.verdict, result.confidence) == ('insufficient', 'low')
    assert (result.truth_probability, result.probability_basis) == (50, 'prior')


@pytest.mark.parametrize('title', ['晨光生物回应裁员传闻', '晨星生物与晨光生物回应裁员传闻', '关于裁员的声明'])
def test_generic_company_needs_unambiguous_attribution(title):
    item = MEDIA.model_copy(update={'title': title})
    assert evaluate(CLAIM, [item]).claim_results[0].verdict == 'insufficient'


def test_only_directly_aligned_denials_are_cited():
    other = MEDIA.model_copy(update={'snippet': '晨星生物未发布任何20%裁员计划。'})
    result = evaluate(CLAIM, [other, OFFICIAL]).claim_results[0]
    assert (result.verdict, result.confidence, result.evidence) == ('refuted', 'high', [OFFICIAL])


def test_official_issuer_binds_company_without_a_named_title():
    item = OFFICIAL.model_copy(update={'title': '关于网络传言的声明'})
    result = evaluate(CLAIM, [item]).claim_results[0]
    assert (result.verdict, result.confidence, result.evidence) == ('refuted', 'high', [item])


def test_low_trust_denial_alone_is_insufficient():
    item = MEDIA.model_copy(update={'source_tier': 'B'})
    assert evaluate(CLAIM, [item]).claim_results[0].verdict == 'insufficient'


def test_undated_denial_does_not_bypass_time_guard():
    item = OFFICIAL.model_copy(update={'published_at': ''})
    assert evaluate(CLAIM, [item]).claim_results[0].verdict == 'insufficient'


def test_direct_denial_of_announcement_is_not_support():
    item = OFFICIAL.model_copy(update={'snippet': '晨星生物否认宣布裁员40%。'})
    result = evaluate(CLAIM, [item]).claim_results[0]
    assert (result.verdict, result.confidence, result.evidence) == ('refuted', 'high', [item])


@pytest.mark.parametrize('snippet', [CLAIM, '晨星生物已发布40%裁员计划。'])
def test_confirmed_announcement_still_supports_claim(snippet):
    item = OFFICIAL.model_copy(update={'snippet': snippet})
    result = evaluate(CLAIM, [item]).claim_results[0]
    assert (result.verdict, result.confidence, result.evidence) == ('supported', 'high', [item])


@pytest.mark.parametrize(('snippet', 'verdict'), [
    ('公司尚未确认40%裁员计划。', 'insufficient'),
    ('公司未发布任何40%裁员计划。', 'refuted'),
])
def test_body_qualifies_same_percentage_repeated_in_headline(snippet, verdict):
    item = OFFICIAL.model_copy(update={'title': CLAIM, 'snippet': snippet})
    assert evaluate(CLAIM, [item]).claim_results[0].verdict == verdict


def test_announcement_and_denial_keep_both_sources():
    positive = MEDIA.model_copy(update={'snippet': CLAIM})
    result = evaluate(CLAIM, [positive, OFFICIAL]).claim_results[0]
    assert (result.verdict, result.confidence) == ('conflicting', 'medium')
    assert result.evidence == [OFFICIAL, positive]
