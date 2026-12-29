"""A denial of an announcement must address the same company and percentage."""
from __future__ import annotations

import pytest

from backend.app.models.schemas import AnalyzeRequest, ClaimItem, EvidenceItem, NormalizedEvent, ReportProvenance
from backend.app.services.report_builder import ReportBuilder
from backend.app.services.verdict_engine import VerdictEngine, _measurements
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
    report = ReportBuilder().build(
        event=event, claim_results=result.claim_results, timeline=[], evidence=result.evidence,
        evidence_grade=result.evidence_grade,
        provenance=ReportProvenance(source_type='backend_mock', event_source=event.event_source,
                                    claim_source='rule', evidence_source=result.evidence_source, timeline_source='none'),
    )
    original, = result.claim_results
    rendered, = report.claim_results
    assert (original.verdict, original.confidence, original.evidence) == (
        rendered.verdict, rendered.confidence, rendered.evidence,
    )
    assert report.sources == original.evidence
    if original.verdict == 'insufficient':
        assert report.mode == 'safe_mode'
        assert report.overall_credibility_score is None
        assert report.overall_credibility_label is None
    return report


@pytest.mark.parametrize(('sources', 'confidence', 'probability'), [
    ([OFFICIAL], 'high', 10),
    ([MEDIA], 'medium', 22),
    ([OFFICIAL, MEDIA], 'high', 10),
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


@pytest.mark.parametrize('source, affirmative, confidence, probability, score', [
    (OFFICIAL, MEDIA, 'medium', 75, 71.8), (MEDIA, OFFICIAL, 'high', 90, 77.9),
])
@pytest.mark.parametrize('qualifier', ['尚未核实', '尚未确认', '仍未核实'])
@pytest.mark.parametrize('separator', ['，', '，消息', '，相关截图不实，', '。', '，否认声明', '。否认声明'])
def test_qualified_plan_denial_is_not_direct_refutation(source, affirmative, confidence, probability, score,
                                                        qualifier, separator):
    plan = source.snippet.split('，')[0].rstrip('。')
    item = source.model_copy(update={'snippet': f'{plan}{separator}{qualifier}。'})
    report = evaluate(CLAIM, [item])
    result = report.claim_results[0]
    assert (result.verdict, result.confidence, result.truth_probability, result.probability_basis) == (
        'insufficient', 'low', 50, 'prior',
    )
    assert (report.overall_credibility_score, report.sources) == (None, [item])
    positive = affirmative.model_copy(update={'snippet': CLAIM})
    for sources in ([item, positive], [positive, item]):
        report = evaluate(CLAIM, sources)
        result = report.claim_results[0]
        assert (result.verdict, result.confidence, result.truth_probability, result.probability_basis) == (
            'supported', confidence, probability, 'evidence',
        )
        assert (report.overall_credibility_score, report.sources) == (score, [positive])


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


@pytest.mark.parametrize('company, percentage', [('晨星生物', 40), ('远航科技', 27)])
@pytest.mark.parametrize('suffix, verdict, confidence, probability, basis, score', [
    ('，公司已辟谣', 'refuted', 'high', 10, 'evidence', 40.4),
    ('，公司否认该说法', 'refuted', 'high', 10, 'evidence', 40.4),
    ('，公司称该消息不实', 'refuted', 'high', 10, 'evidence', 40.4),
    ('，更正为20%裁员比例', 'refuted', 'high', 10, 'evidence', 40.4),
    ('的消息未获核实', 'insufficient', 'low', 50, 'prior', None),
    ('的消息仍在核实', 'insufficient', 'low', 50, 'prior', None),
    ('，消息未获核实', 'insufficient', 'low', 50, 'prior', None),
    ('，消息仍在核实', 'insufficient', 'low', 50, 'prior', None),
])
def test_announcement_preserves_sentence_polarity(company, percentage, suffix, verdict, confidence,
                                                  probability, basis, score):
    claim = f'{company}已经宣布裁员{percentage}%。'
    item = OFFICIAL.model_copy(update={
        'title': f'{company}关于网络传言的声明', 'source_name': company,
        'snippet': f'{company}宣布裁员{percentage}%{suffix}',
    })
    report = evaluate(claim, [item])
    result = report.claim_results[0]
    assert (result.verdict, result.confidence) == (verdict, confidence)
    assert (result.truth_probability, result.probability_basis) == (probability, basis)
    assert report.overall_credibility_score == score
    assert report.sources == [item]


@pytest.mark.parametrize('company, percentage', [('晨星生物', 40), ('星桥科技', 35)])
@pytest.mark.parametrize('template, verdict, confidence, probability, label', [
    ('{name}宣布裁员{pct}%系谣言', 'refuted', 'high', 10, 'low_credibility'),
    ('网传{name}宣布裁员{pct}%系谣言', 'refuted', 'high', 10, 'low_credibility'),
    ('{name}宣布裁员{pct}%的传闻已被辟谣', 'refuted', 'high', 10, 'low_credibility'),
    ('{name}否认已宣布裁员{pct}%', 'refuted', 'high', 10, 'low_credibility'),
    ('{name}宣布裁员{pct}%，更正为20%', 'refuted', 'high', 10, 'low_credibility'),
    ('{name}宣布裁员{pct}%的消息仍未核实', 'insufficient', 'low', 50, None),
    ('{name}宣布裁员{pct}%，该说法系谣言', 'refuted', 'high', 10, 'low_credibility'),
    ('{name}宣布裁员{pct}%系伪造', 'refuted', 'high', 10, 'low_credibility'),
    ('{name}宣布裁员20%，更正为{pct}%', 'supported', 'high', 90, 'high_credibility'),
])
def test_announcement_qualifiers_survive_quantity_alignment(company, percentage, template, verdict, confidence,
                                                           probability, label):
    claim = f'{company}已经宣布裁员{percentage}%。'
    item = OFFICIAL.model_copy(update={
        'title': f'{company}关于网络传言的声明', 'source_name': company,
        'snippet': template.format(name=company, pct=percentage),
    })
    report = evaluate(claim, [item])
    result = report.claim_results[0]
    assert (result.verdict, result.confidence) == (verdict, confidence)
    assert (result.truth_probability, result.probability_basis) == (
        probability, 'prior' if verdict == 'insufficient' else 'evidence',
    )
    assert report.overall_credibility_label == label
    assert report.overall_credibility_score == {'supported': 77.9, 'refuted': 40.4, 'insufficient': None}[verdict]
    assert report.sources == [item]


@pytest.mark.parametrize('company, percentage', [('晨星生物', 40), ('远航科技', 27)])
@pytest.mark.parametrize('template', [
    '{name}宣布裁员{pct}%系谣言', '{name}否认已宣布裁员{pct}%', '{name}宣布裁员{pct}%，公司已辟谣',
])
@pytest.mark.parametrize('reverse', [True, False])
def test_debunking_and_affirmation_keep_both_sources(company, percentage, template, reverse):
    claim = f'{company}已经宣布裁员{percentage}%。'
    denial = OFFICIAL.model_copy(update={
        'title': f'{company}关于网络传言的声明', 'source_name': company,
        'snippet': template.format(name=company, pct=percentage),
    })
    positive = MEDIA.model_copy(update={'title': f'{company}回应裁员传闻', 'snippet': claim})
    report = evaluate(claim, [positive, denial] if reverse else [denial, positive])
    result = report.claim_results[0]
    assert (result.verdict, result.confidence, result.truth_probability) == ('conflicting', 'medium', 50)
    assert result.probability_basis == 'evidence'
    assert report.overall_credibility_label == 'mixed'
    assert report.overall_credibility_score == 50.1
    assert report.sources == [denial, positive]


@pytest.mark.parametrize('snippet, announcement, execution', [
    ('晨星生物已经宣布裁员40%。', 'supported', 'insufficient'),
    ('晨星生物已经裁员40%。', 'insufficient', 'supported'),
    ('晨星生物并未裁员40%。', 'insufficient', 'refuted'),
    ('晨星生物尚未执行40%裁员计划。', 'insufficient', 'refuted'),
    ('晨星生物否认裁员40%。', 'insufficient', 'refuted'),
    ('晨星生物已经裁员40%系谣言。', 'insufficient', 'refuted'),
    ('晨星生物宣布裁员40%但尚未执行。', 'supported', 'refuted'),
    ('晨星生物宣布裁员40%，并未实际裁员40%。', 'supported', 'refuted'),
    ('晨星生物宣布裁员40%，但尚未执行。', 'supported', 'refuted'),
    ('晨星生物宣布裁员40%，实际裁员20%。', 'supported', 'refuted'),
    ('晨星生物宣布裁员40%，但实际裁员20%。', 'supported', 'refuted'),
    ('晨星生物宣布裁员40%，但实际裁员40%。', 'supported', 'supported'),
    ('晨星生物宣布裁员40%，但并未实际裁员40%。', 'supported', 'refuted'),
    ('晨星生物宣布裁员40%，但尚未执行40%裁员计划。', 'supported', 'refuted'),
    ('晨星生物宣布裁员40%，公司已辟谣，但实际裁员20%。', 'refuted', 'refuted'),
    ('晨星生物宣布裁员40%的消息未获核实，但实际裁员20%。', 'insufficient', 'refuted'),
    ('晨星生物宣布裁员40%，但实际裁员20%的消息未获核实。', 'supported', 'insufficient'),
    ('晨星生物宣布裁员40%，但晨光生物实际裁员20%。', 'supported', 'insufficient'),
    ('晨星生物宣布裁员40%，更正为20%裁员比例。', 'refuted', 'insufficient'),
    ('晨星生物宣布裁员20%，更正为40%裁员比例。', 'supported', 'insufficient'),
    ('晨星生物宣布裁员40%，更正为20%工资比例。', 'supported', 'insufficient'),
    ('晨星生物未发布任何40%裁员计划，实际裁员40%。', 'refuted', 'supported'),
    ('晨星生物否认已宣布裁员40%，实际裁员40%。', 'refuted', 'supported'),
    ('晨星生物宣布裁员40%系谣言。', 'refuted', 'insufficient'),
    ('晨星生物宣布裁员40%，更正为20%。', 'refuted', 'insufficient'),
    ('晨星生物宣布裁员40%，工资更正为20%。', 'supported', 'insufficient'),
])
def test_announcement_and_execution_are_distinct(snippet, announcement, execution):
    item = OFFICIAL.model_copy(update={'snippet': snippet})
    for claim, verdict in [(CLAIM, announcement), ('晨星生物已经裁员40%。', execution)]:
        result = evaluate(claim, [item]).claim_results[0]
        assert result.verdict == verdict
        assert result.truth_probability == {'supported': 90, 'refuted': 10, 'insufficient': 50}[verdict]


@pytest.mark.parametrize('suffix', [
    '公司已辟谣，晨光生物未发布任何20%裁员计划',
    '公司已辟谣，晨光生物未发布任何40%裁员计划',
    '公司已辟谣，晨星生物未发布任何20%裁员计划',
    '公司已辟谣，但实际裁员20%的消息未经核实',
])
def test_rebuttal_stays_with_the_preceding_announcement(suffix):
    official = OFFICIAL.model_copy(update={'snippet': f'晨星生物宣布裁员40%，{suffix}。'})
    media = MEDIA.model_copy(update={'snippet': CLAIM})
    report = evaluate(CLAIM, [official])
    result = report.claim_results[0]
    assert (result.verdict, result.confidence, result.truth_probability) == ('refuted', 'high', 10)
    assert (report.overall_credibility_score, report.sources) == (40.4, [official])
    for sources in ([official, media], [media, official]):
        report = evaluate(CLAIM, sources)
        result = report.claim_results[0]
        assert (result.verdict, result.confidence, result.truth_probability) == ('conflicting', 'medium', 50)
        assert (report.overall_credibility_score, report.sources) == (50.1, [official, media])


@pytest.mark.parametrize('percentage', [20, 40])
@pytest.mark.parametrize('qualification', [
    '的消息未经核实', '的消息尚无定论', '尚无定论', '，消息未经核实', '，尚无定论', '，未经核实',
])
def test_uncertain_execution_cannot_correct_a_percentage(percentage, qualification):
    claim = '晨星生物已经裁员40%。'
    official = OFFICIAL.model_copy(update={
        'snippet': f'晨星生物宣布裁员40%，但实际裁员{percentage}%{qualification}。',
    })
    media = MEDIA.model_copy(update={'snippet': claim})
    report = evaluate(claim, [official])
    result = report.claim_results[0]
    assert (result.verdict, result.confidence, result.truth_probability, result.probability_basis) == (
        'insufficient', 'low', 50, 'prior',
    )
    assert (report.overall_credibility_score, report.sources) == (None, [official])
    for sources in ([official, media], [media, official]):
        report = evaluate(claim, sources)
        result = report.claim_results[0]
        assert (result.verdict, result.confidence, result.truth_probability) == ('supported', 'medium', 75)
        assert (report.overall_credibility_score, report.sources) == (71.8, [media])
    assert evaluate(CLAIM, [official]).claim_results[0].verdict == 'supported'


@pytest.mark.parametrize('suffix, announcement, execution', [
    ('公司否认已执行', 'supported', 'refuted'),
    ('公司否认已执行该计划', 'supported', 'refuted'),
    ('公司否认已执行40%裁员计划', 'supported', 'refuted'),
    ('晨光生物否认已执行', 'supported', 'insufficient'),
    ('晨星生物子公司实际裁员20%', 'supported', 'insufficient'),
    ('晨星生物子公司否认已执行40%裁员计划', 'supported', 'insufficient'),
    ('晨星生物实际裁员20%，公司否认该说法', 'supported', 'insufficient'),
    ('晨光生物未发布任何20%裁员计划', 'supported', 'insufficient'),
    ('更正为20%裁员计划', 'refuted', 'insufficient'),
    ('更正为20%裁员安排', 'refuted', 'insufficient'),
    ('更正为20%裁员计划的消息尚无定论', 'insufficient', 'insufficient'),
])
def test_followup_only_qualifies_the_related_action(suffix, announcement, execution):
    item = OFFICIAL.model_copy(update={'snippet': f'晨星生物宣布裁员40%，{suffix}。'})
    for claim, verdict in [(CLAIM, announcement), ('晨星生物已经裁员40%。', execution)]:
        report = evaluate(claim, [item])
        result = report.claim_results[0]
        assert (result.verdict, result.truth_probability, report.overall_credibility_score) == {
            'supported': ('supported', 90, 77.9), 'refuted': ('refuted', 10, 40.4),
            'insufficient': ('insufficient', 50, None),
        }[verdict]
        assert report.sources == [item]


@pytest.mark.parametrize('followup', ['，随后证实已经执行', '。随后证实已经执行', '，仍未核实'])
def test_nonterminal_execution_denial_does_not_settle_the_percentage(followup):
    claim = '晨星生物已经裁员40%。'
    official = OFFICIAL.model_copy(update={'snippet': f'晨星生物宣布裁员40%，公司否认已执行{followup}。'})
    media = MEDIA.model_copy(update={'snippet': claim})
    report = evaluate(claim, [official])
    result = report.claim_results[0]
    assert (result.verdict, result.confidence, result.truth_probability, result.probability_basis) == (
        'insufficient', 'low', 50, 'prior',
    )
    assert (report.overall_credibility_score, report.sources) == (None, [official])
    for sources in ([official, media], [media, official]):
        report = evaluate(claim, sources)
        result = report.claim_results[0]
        assert (result.verdict, result.confidence, result.truth_probability) == ('supported', 'medium', 75)
        assert (report.overall_credibility_score, report.sources) == (71.8, [media])
    assert evaluate(CLAIM, [official]).claim_results[0].verdict == 'supported'


@pytest.mark.parametrize('suffix', ['', '，公司办公地址不变', '。公司办公地址不变'])
def test_unrelated_followup_preserves_execution_denial(suffix):
    claim = '晨星生物已经裁员40%。'
    official = OFFICIAL.model_copy(update={'snippet': f'晨星生物宣布裁员40%，但尚未执行{suffix}。'})
    media = MEDIA.model_copy(update={'snippet': claim})
    report = evaluate(claim, [official])
    result = report.claim_results[0]
    assert (result.verdict, result.confidence, result.truth_probability) == ('refuted', 'high', 10)
    assert (report.overall_credibility_score, report.sources) == (40.4, [official])
    for sources in ([official, media], [media, official]):
        report = evaluate(claim, sources)
        result = report.claim_results[0]
        assert (result.verdict, result.confidence, result.truth_probability) == ('conflicting', 'medium', 50)
        assert (report.overall_credibility_score, report.sources) == (50.1, [official, media])


def test_execution_subject_after_relative_date():
    claim = '晨星生物已经裁员40%。'
    item = OFFICIAL.model_copy(update={'snippet': '次日晨星生物实际裁员20%。'})
    report = evaluate(claim, [item])
    result = report.claim_results[0]
    assert (result.verdict, result.confidence, result.truth_probability) == ('refuted', 'high', 10)
    assert (report.overall_credibility_score, report.sources) == (40.4, [item])


def test_implicit_execution_denial_does_not_add_a_second_quantity():
    # Other comparisons pair each numeric token with its parsed measurement.
    measurements = _measurements('晨星生物宣布裁员40%，但尚未执行。')
    assert [(m.attribute, m.value, m.unit) for m in measurements] == [('layoffs', 40, '%')]


def test_announcement_and_denial_keep_both_sources():
    positive = MEDIA.model_copy(update={'snippet': CLAIM})
    result = evaluate(CLAIM, [positive, OFFICIAL]).claim_results[0]
    assert (result.verdict, result.confidence) == ('conflicting', 'medium')
    assert result.evidence == [OFFICIAL, positive]


@pytest.mark.parametrize('separator', ['，', '。'])
@pytest.mark.parametrize('followup, denied', [
    ('随后证实已经执行该计划', False),
    ('随后证实已完成裁员', False),
    ('随后证实已落实该计划', False),
    ('随后证实已经执行该计划。公司办公地址不变', False),
    ('随后证实已经执行该计划。随后晨光生物否认已执行该计划', False),
    ('随后证实已经执行该计划。随后晨光生物表示，随后公司否认已执行该计划', False),
    ('随后证实已经执行该计划。随后晨星生物子公司表示，随后公司否认已执行该计划', False),
    ('随后证实已经执行该计划。随后公司宣布另一项裁员计划。随后公司否认已执行该计划', False),
    ('随后证实已经执行该计划。随后公司宣布另一项裁员计划。随后晨星生物否认已执行该计划', False),
    ('随后证实已经执行该计划。随后晨星生物宣布第二份裁员计划。随后晨星生物否认已执行该计划', False),
    ('随后证实已经执行该计划。随后晨星生物宣布第二份裁员计划。随后公司否认已执行该计划', False),
    ('随后证实已经执行该计划。随后公司否认已执行该计划，晨光生物实际裁员20%', True),
    ('随后证实已经执行该计划。随后公司否认已执行另一项计划', False),
    ('随后证实已经执行该计划。公司尚未执行该计划', False),
    ('随后证实已经执行该计划。随后公司否认已执行该计划', True),
    ('随后证实已经执行该计划。次日晨星生物尚未执行该计划', True),
    ('随后证实已经执行该计划。随后公司否认已执行该计划，但尚未核实', False),
    ('随后证实已经执行该计划。随后公司否认已执行该计划，但否认声明尚未核实', False),
    ('随后证实已经执行该计划。随后公司否认已执行该计划，但该否认声明尚未核实', False),
    ('随后证实已经执行该计划。随后公司否认已执行该计划，否认声明的真实性尚未核实', False),
    ('随后证实已经执行该计划。随后公司否认已执行该计划。随后公司核实该计划已执行', False),
    ('随后证实已执行该计划中的部分内容', False),
    ('随后证实已部分执行该计划', False),
    ('随后证实已执行该计划的第一阶段', False),
    ('随后证实已执行该计划的第二阶段', False),
    ('随后证实已执行该计划中的第三阶段', False),
    ('随后证实已执行该计划的第2阶段', False),
    ('随后证实已执行该计划的第二阶段的审批流程', True),
    ('晨光生物实际裁员20%', True),
    ('晨光生物实际裁员20%。随后实际裁员40%', False),
    ('晨光生物实际裁员20%。随后实际裁员20%', False),
    ('晨光生物实际裁员20%。随后公司实际裁员40%', False),
    ('晨光生物实际裁员20%。随后晨光生物实际裁员40%', True),
    ('晨光生物实际裁员20%。实际裁员40%', False),
    ('晨光生物实际裁员20%。实际裁员20%', False),
    ('晨光生物实际裁员20%。公司实际裁员40%', False),
    ('晨光生物实际裁员20%。次日实际裁员40%', False),
    ('晨光生物已执行。随后实际裁员40%', False),
    ('晨光生物宣布另一项裁员计划。实际裁员40%', False),
    ('随后证实已经执行该计划。晨星生物宣布第二份裁员计划。随后晨星生物否认已执行该计划', False),
    ('随后证实已经执行该计划。晨星生物宣布第二份裁员计划。随后公司否认已执行该计划', False),
    ('随后证实已经执行该计划。晨星生物宣布第二份裁员计划。随后晨星生物否认已执行原计划', True),
    ('随后证实已经执行该计划。晨星生物宣布第二份裁员计划。随后晨星生物否认已执行第一份裁员计划', True),
    ('晨光生物实际裁员20%。随后晨光生物表示，实际裁员40%', True),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%的是晨光生物', True),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%的是该公司', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%，但这一说法尚未核实', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%，但尚未核实', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%，但这一消息尚未确认', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%，但这一说法尚无定论', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%的是晨光生物，但办公地址尚未核实', True),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%的是晨光生物，但这一说法尚未核实', True),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%，但这一比例尚未核实', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%，但该消息未经核实', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%。这一说法尚未核实', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%。这条消息尚未核实', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%，但这一说法中的比例尚未核实', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%，但这一消息的具体比例尚未核实', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%，但这一说法的真伪尚未核实', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%，但这一说法中的裁员比例尚未核实', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%。这条消息中的具体裁员比例尚未确认', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%的是晨星生物而非晨光生物，但这一说法的真伪尚未核实', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员20%，但这一消息的具体比例尚未核实', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%的是晨星生物而非晨光生物，但这一说法尚未核实', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%的是晨星生物，而非晨光生物，但这一说法尚未核实', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%的是晨星生物，而非晨光生物。这条消息尚未核实', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%的不是晨光生物，而是晨星生物，但这一说法尚未核实', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%的是晨光生物，而非晨星生物，但这一说法尚未核实', True),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%的是晨星生物而非晨星生物', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%的是晨光生物而非晨星生物', True),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%的是晨光生物，而非晨星生物', True),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%的不是晨星生物而是晨光生物', True),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%的不是晨星生物，而是晨光生物', True),
    ('晨光生物实际裁员20%。随后晨星生物表示，实际裁员20%，但这一说法尚未核实', False),
    ('晨光生物实际裁员20%。随后晨光生物表示。实际裁员40%', False),
    ('晨光生物实际裁员20%。随后公司表示，实际裁员40%', False),
    ('晨光生物实际裁员20%。随后晨星生物表示，公司办公地址不变，实际裁员40%', False),
    ('随后证实该计划的第二阶段已执行', False),
    ('随后证实该计划的第二阶段的审批流程已执行', True),
    ('晨光生物实际裁员20%。随后晨星生物尚未执行该计划', True),
    ('晨光生物实际裁员20%。随后晨光生物实际裁员20%', True),
    ('晨光生物实际裁员40%', True),
    ('晨光生物未发布任何20%裁员计划', True),
    ('晨光生物已执行20%裁员计划', True),
    ('晨光生物已执行', True),
    ('晨光生物尚未执行', True),
    ('晨光生物已执行，随后晨星生物证实已经执行该计划', False),
    ('晨光生物宣布裁员40%，随后证实已经执行该计划', False),
    ('晨光生物宣布裁员20%。随后证实已执行该计划', False),
    ('晨光生物已执行该计划，尚未核实', False),
    ('随后证实已完成部分裁员', False),
    ('随后晨光生物已完成裁员', True),
    ('随后公司已执行另一项计划', True),
    ('如果公司已完成裁员', True),
    ('随后证实已执行该计划的审批流程', True),
    ('公司办公地址不变', True),
])
def test_execution_denial_tracks_only_the_original_plan(separator, followup, denied):
    assert_execution_denial(separator, followup, denied)


@pytest.mark.parametrize('qualification, denied', [
    ('，但这一说法中的比例不实', True),
    ('，但这一说法中的比例不属实', True),
    ('，但这一说法中的比例仍在核实中', False),
    ('，但这一说法中的比例尚未核实', False),
    ('，但这一说法中的比例待核实', False),
    ('，但这一消息的具体比例不实', True),
    ('，但这一说法的真伪仍在核实中', False),
    ('。这条消息中的裁员比例不实', True),
    ('的是晨星生物而非晨光生物，但这一说法中的具体裁员比例不属实', True),
])
def test_execution_qualification_by_object(qualification, denied):
    followup = '晨光生物实际裁员20%。随后晨星生物表示，实际裁员40%' + qualification
    assert_execution_denial('。', followup, denied)


def assert_execution_denial(separator, followup, denied):
    claim = '晨星生物已经裁员40%。'
    item = OFFICIAL.model_copy(update={'snippet': f'晨星生物宣布裁员40%，但尚未执行{separator}{followup}。'})
    positive = MEDIA.model_copy(update={'snippet': claim})
    assert evaluate(CLAIM, [item]).claim_results[0].verdict == 'supported'
    report = evaluate(claim, [item])
    result = report.claim_results[0]
    expected = ('refuted', 'high', 10, 40.4) if denied else ('insufficient', 'low', 50, None)
    assert (result.verdict, result.confidence, result.truth_probability, report.overall_credibility_score) == expected
    assert report.sources == [item]
    for sources in ([item, positive], [positive, item]):
        report = evaluate(claim, sources)
        result = report.claim_results[0]
        expected = ('conflicting', 'medium', 50, 50.1) if denied else ('supported', 'medium', 75, 71.8)
        assert (result.verdict, result.confidence, result.truth_probability, report.overall_credibility_score) == expected
        assert report.sources == ([item, positive] if denied else [positive])


@pytest.mark.parametrize('separator', ['，', '。'])
@pytest.mark.parametrize('update, denied', [
    ('原计划已执行', False),
    ('已执行原计划', False),
    ('原计划的第二阶段已执行', False),
    ('已执行原计划的第二阶段', False),
    ('第一份裁员计划已执行', False),
    ('已执行第一份裁员计划', False),
    ('第一份裁员计划的第二阶段已执行', False),
    ('已执行第一份裁员计划的首个阶段', False),
    ('已执行第一份裁员计划的首个阶段的部分内容', False),
    ('已执行第一份裁员计划的第一阶段的部分内容', False),
    ('已执行第一份裁员计划的首个阶段中的部分内容', False),
    ('已执行第一份裁员计划中的部分内容', False),
    ('第一份裁员计划的首个阶段的部分内容已执行', False),
    ('已执行第二份裁员计划的首个阶段的部分内容', True),
    ('已执行第一份裁员计划的首个阶段的部分审批流程', True),
    ('第一份裁员计划的首个阶段的部分审批流程已执行', True),
    ('已执行第一份裁员计划的第一阶段', False),
    ('已执行第一份裁员计划的首阶段', False),
    ('已执行第一份裁员计划的最后一个阶段', False),
    ('第一份裁员计划的首个阶段已执行', False),
    ('第一份裁员计划的首个阶段的审批流程已执行', True),
    ('已执行第一份裁员计划的首个阶段的审批流程', True),
    ('已执行第二份裁员计划的首个阶段', True),
    ('原计划的第二阶段的审批流程已执行', True),
    ('已执行原计划的第二阶段的审批流程', True),
    ('第二份裁员计划已执行', True),
    ('该计划已执行', True),
])
def test_original_plan_update_after_second_plan(separator, update, denied):
    followup = ('随后证实已经执行该计划。晨星生物宣布第二份裁员计划。'
                '随后晨星生物否认已执行第一份裁员计划。随后证实' + update)
    assert_execution_denial(separator, followup, denied)


@pytest.mark.parametrize('separator', ['，', '。'])
@pytest.mark.parametrize('statement, verdict, probability', [
    ('随后晨光生物表示，晨星生物实际裁员40%', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%的是晨星生物', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%的是晨星生物而非晨光生物', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%的是晨星生物，而非晨光生物', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%的是晨星生物,而非晨光生物', 'supported', 90),
    ('随后晨光生物表示，实际裁员40%的是晨星生物而不是晨光生物', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%的不是晨光生物而是晨星生物', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%的不是晨光生物，而是晨星生物', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%，但这一说法中的日期尚未核实', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%，但这一说法中的审批流程尚未核实', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%，但这一消息的具体比例已经核实', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%，但这一说法中的比例已经核实', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%，但这一说法中的日期不实', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%，但这一说法中的审批流程不属实', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%，但这一说法中的比例的核实日期不实', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%，但这一说法中的裁员比例的核实日期尚未核实', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%。这条消息中的裁员审批日期尚未核实', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%，但这一说法中提及的日期尚未核实', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%的是晨星生物，而非晨光生物，但这一说法中的日期尚未核实', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%，但这一说法的具体时间尚未核实', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%。这条消息中的日期尚未核实', 'supported', 90),
    ('随后晨光生物表示，实际裁员40%的是晨星生物', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%，但办公地址尚未核实', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%，但公司办公地址尚未核实', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%，但晨光生物的说法尚未核实', 'supported', 90),
    ('随后晨星生物表示，实际裁员40%，但这一说法已经核实', 'supported', 90),
    ('随后晨星生物表示，实际裁员20%', 'refuted', 10),
    ('次日晨星生物表示，实际裁员40%', 'supported', 90),
    ('随后晨星生物表示，否认已执行40%裁员计划', 'refuted', 10),
    ('随后晨星生物实际裁员40%', 'supported', 90),
    ('随后晨星生物实际裁员20%', 'refuted', 10),
    ('次日晨星生物实际裁员40%', 'supported', 90),
    ('随后晨星生物否认已执行40%裁员计划', 'refuted', 10),
])
def test_named_execution_after_another_company(separator, statement, verdict, probability):
    item = OFFICIAL.model_copy(update={
        'snippet': f'晨星生物宣布裁员40%，但尚未执行。晨光生物实际裁员20%{separator}{statement}。',
    })
    claim = '晨星生物已经裁员40%。'
    positive = MEDIA.model_copy(update={'snippet': claim})
    assert evaluate(CLAIM, [item]).claim_results[0].verdict == 'supported'
    for sources in ([item], [item, positive], [positive, item]):
        report = evaluate(claim, sources)
        result = report.claim_results[0]
        if len(sources) == 2 and '否认' in statement:
            assert (result.verdict, result.confidence, result.truth_probability) == ('conflicting', 'medium', 50)
            assert report.sources == [item, positive]
        else:
            assert (result.verdict, result.confidence, result.truth_probability) == (verdict, 'high', probability)
            assert report.sources == [item]


@pytest.mark.parametrize('statement, verdict', [
    ('实际裁员40%', 'insufficient'),
    ('公司已执行40%裁员计划', 'insufficient'),
    ('公司否认已执行40%裁员计划', 'insufficient'),
    ('晨星生物已执行40%裁员计划', 'supported'),
    ('晨星生物否认已执行40%裁员计划', 'refuted'),
])
def test_execution_needs_an_issuer_when_only_one_of_two_headline_companies_has_a_count(statement, verdict):
    item = OFFICIAL.model_copy(update={
        'title': '晨星生物宣布裁员40%，晨光生物发布公告',
        'snippet': statement + '。',
    })
    report = evaluate('晨星生物已经裁员40%。', [item])
    result = report.claim_results[0]
    assert (result.verdict, result.confidence) == (verdict, 'low' if verdict == 'insufficient' else 'high')
    assert report.sources == [item]


@pytest.mark.parametrize('snippet, verdict, confidence, probability, score', [
    ('晨星生物已经宣布裁员40%。', 'supported', 'high', 90, 79.4),
    ('晨星生物宣布裁员40%，公司否认已执行。随后晨光生物实际裁员40%。', 'conflicting', 'medium', 50, 50.1),
])
def test_bare_percentage_cites_distinct_sources_in_tier_order(snippet, verdict, confidence, probability, score):
    claim = '晨星生物裁员40%。'
    official = OFFICIAL.model_copy(update={'snippet': snippet})
    media = MEDIA.model_copy(update={'snippet': claim})
    for sources in ([official, media], [media, official]):
        report = evaluate(claim, sources)
        result = report.claim_results[0]
        assert (result.verdict, result.confidence, result.truth_probability) == (verdict, confidence, probability)
        assert report.overall_credibility_score == score
        assert report.sources == [official, media]


@pytest.mark.parametrize('separator', ['，', '。'])
@pytest.mark.parametrize('statement', ['实际裁员40%', '随后实际裁员40%', '公司实际裁员40%'])
def test_bare_percentage_after_multiple_issuers_is_ambiguous(separator, statement):
    item = OFFICIAL.model_copy(update={
        'snippet': f'晨星生物宣布裁员40%，但尚未执行。晨光生物实际裁员20%{separator}{statement}。',
    })
    report = evaluate('晨星生物裁员40%。', [item])
    assert (report.claim_results[0].verdict, report.claim_results[0].confidence) == ('insufficient', 'low')
