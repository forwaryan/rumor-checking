"""Replay test: run seed snapshots through the rule verdict engine and score.

Loads every JSON snapshot under evals/live_replay/seed/, injects the recorded
retrieval bundle deterministically (no live search), runs the verdict engine
against the expected claim text, then scores labels plus complete URL groups.

The threshold is intentionally lenient — the rule engine is not the primary
verdict path, so this guards regressions rather than tracking absolute accuracy.
When the LLM verdict path is available in CI, a companion test can raise the bar.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import datetime
from itertools import permutations
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.app.core.config import get_settings
from backend.app.models.schemas import AnalyzeRequest, ClaimItem, NormalizedEvent
from backend.app.services.eval_recorder import (
    bundle_from_snapshot,
    evaluate_batch,
    fever_score_claim,
    iter_snapshots,
)
from backend.app.services.verdict_engine import VerdictEngine
from backend.scripts.convert_cfever import to_simplified

REPLAY_ROOT = Path(__file__).resolve().parents[2] / "evals" / "live_replay"
SEED_DIR = REPLAY_ROOT / "seed"
CFEVER_CURATED_DIR = REPLAY_ROOT / "cfever_curated"
COVID19_HEALTH_RUMOR_CURATED_DIR = REPLAY_ROOT / "covid19_health_rumor_curated"
HARD_DIR = REPLAY_ROOT / "hard"
CONTEXT_CHALLENGE_DIR = REPLAY_ROOT / "context_challenge"


def _replay_one(snapshot) -> list[dict]:
    """Run one snapshot through the verdict engine with the recorded bundle."""
    engine = VerdictEngine()
    request = AnalyzeRequest(raw_input=snapshot.raw_input)
    event = NormalizedEvent(
        title=snapshot.raw_input,
        summary=snapshot.raw_input,
        source_name="replay",
        source_url="",
        published_at="",
        input_type="text_news",
        event_source="input_normalized",
        raw_input=snapshot.raw_input,
    )
    claims = [ClaimItem(claim=c["claim"], claim_type=c.get("claim_type", "fact"))
              for c in snapshot.expected_claims]

    bundle = bundle_from_snapshot(snapshot)
    claim_results, _evidence, _grade = engine.evaluate(
        request=request, event=event, claims=claims, retrieval_bundle=bundle,
    )
    return [
        {
            "claim": cr.claim,
            "claim_type": cr.claim_type,
            "verdict": cr.verdict,
            "confidence": cr.confidence,
            "notes": cr.notes,
            "evidence": [e.model_dump() for e in cr.evidence],
        }
        for cr in claim_results
    ]


@pytest.mark.parametrize(('sources', 'verdict', 'confidence', 'cited'), [
    ([(1, 'B', True), (1, 'A', True)], 'supported', 'medium', [(1, 'A')]),
    ([(1, 'B', False), (1, 'A', False)], 'refuted', 'medium', [(1, 'A')]),
    ([(1, 'A', True), (1, 'S', True)], 'supported', 'high', [(1, 'S')]),
    ([(1, 'A', False), (1, 'S', False)], 'refuted', 'high', [(1, 'S')]),
    ([(1, 'B', True), (1, 'A', True), (1, 'S', True)], 'supported', 'high', [(1, 'S')]),
    ([(1, 'B', False), (1, 'A', False), (2, 'A', False)], 'refuted', 'high', [(1, 'A'), (2, 'A')]),
    ([(1, 'B', False), (1, 'A', False), (1, 'S', False)], 'refuted', 'high', [(1, 'S')]),
    ([(1, 'B', True), (1, 'C', True)], 'insufficient', 'low', [(1, 'B')]),
    ([(1, 'A', True), (1, 'B', False)], 'supported', 'medium', [(1, 'A')]),
    ([(1, 'B', True), (1, 'A', False)], 'refuted', 'medium', [(1, 'A')]),
    ([(1, 'A', True), (1, 'S', False)], 'conflicting', 'medium', [(1, 'S')]),
    ([(1, 'S', True), (1, 'A', False)], 'conflicting', 'medium', [(1, 'S')]),
    ([(1, 'B', True), (1, 'B', False)], 'conflicting', 'low', [(1, 'B')]),
    ([(1, 'B', True), (1, 'A', True), (2, 'A', True)], 'supported', 'high', [(1, 'A'), (2, 'A')]),
    ([(1, 'S', True), (1, 'A', False), (2, 'A', False)], 'conflicting', 'medium', [(1, 'S'), (2, 'A')]),
    ([(1, 'B', True), (2, 'A', False)], 'refuted', 'medium', [(2, 'A'), (1, 'B')]),
    ([(1, 'S', True), (1, 'A', False), (2, 'A', True)], 'conflicting', 'medium', [(1, 'A'), (2, 'A')]),
    ([(1, 'S', False), (1, 'A', True), (2, 'A', False)], 'conflicting', 'medium', [(1, 'A'), (2, 'A')]),
    ([(1, 'B', True), (1, 'B', False), (2, 'C', True)], 'conflicting', 'low', [(1, 'B'), (2, 'C')]),
])
def test_url_tier_selection_matches_replay(sources, verdict, confidence, cited):
    _check_citations(sources, verdict, confidence, cited, '青松大学停课', '青松大学并未停课')


@pytest.mark.parametrize(('sources', 'confidence', 'cited'), [
    ([(1, 'B', True), (2, 'B', False), (3, 'A', True)], 'medium', [(2, 'B'), (3, 'A')]),
    ([(1, 'B', True), (2, 'B', False), (3, 'A', False)], 'medium', [(3, 'A'), (1, 'B')]),
    ([(1, 'B', True), (2, 'B', False), (3, 'C', True)], 'low', [(2, 'B'), (1, 'B')]),
    ([(1, 'S', True), (1, 'A', False), (2, 'A', True)], 'medium', [(1, 'A'), (2, 'A')]),
    ([(1, 'S', False), (1, 'A', True), (2, 'A', False)], 'medium', [(1, 'A'), (2, 'A')]),
])
def test_quantity_selection_matches_replay(sources, confidence, cited):
    _check_citations(sources, 'conflicting', confidence, cited, '青松公司招聘400人', '青松公司招聘100人')


@pytest.mark.parametrize(('tiers', 'cited'), [
    ('ABA', [(1, 'A'), (3, 'A')]),
    ('BAA', [(2, 'A'), (3, 'A')]),
    ('BAS', [(3, 'S'), (2, 'A')]),
    ('BBA', [(3, 'A'), (1, 'B')]),
    ('BCA', [(3, 'A'), (1, 'B')]),
])
@pytest.mark.parametrize('positive', [True, False])
def test_same_stance_selection_matches_replay(tiers, cited, positive):
    sources = [(number, tier, positive) for number, tier in enumerate(tiers, 1)]
    confidence = 'high' if tiers.count('A') >= 2 or 'S' in tiers else 'medium'
    _check_citations(sources, 'supported' if positive else 'refuted', confidence, cited,
                     '青松大学停课', '青松大学并未停课')
    if positive:
        _check_citations(sources, 'supported', confidence, cited, '青松公司招聘400人', '青松公司招聘100人')


@pytest.mark.parametrize(('target', 'expected'), [
    ('白石大学', 'supported'),
    ('他校', 'supported'),
    ('外校', 'supported'),
    ('青松大学附属医院', 'supported'),
    ('该院', 'supported'),
    ('青松大学', 'refuted'),
    ('该校', 'refuted'),
    ('本校', 'refuted'),
])
@pytest.mark.parametrize('speaker', ['校方', '青松大学'])
def test_report_object_survives_speaker_change(target, expected, speaker):
    prefix = f'青松大学停课，青松大学附属医院否认停课，{speaker}否认{target}停课的消息'
    for suffix in ('', '，随后青松大学也否认该消息', f'，随后青松大学也否认{target}停课的消息'):
        _check_institution_reply(prefix + suffix + '。', expected)


@pytest.mark.parametrize('speaker', ['青松大学', '白石大学', '青松大学附属医院', '院方'])
@pytest.mark.parametrize('target', ['青松大学', '白石大学', '青松大学附属医院'])
@pytest.mark.parametrize('intervening', ['', '青松大学附属医院否认停课，'])
def test_named_reply_preserves_report_target(speaker, target, intervening):
    prefix = f'青松大学停课，{intervening}{speaker}否认{target}停课的消息，随后青松大学也否认'
    expected = 'refuted' if target == '青松大学' else 'supported'
    for reference in ('该消息', f'{target}停课的消息'):
        _check_institution_reply(prefix + reference + '。', expected)
    if target == '青松大学':
        _check_institution_reply(prefix + '该校停课的消息。', expected)


@pytest.mark.parametrize(('snippet', 'expected'), [
    ('青松大学停课，校方否认青松大学停课的消息。', 'refuted'),
    ('青松大学停课，青松大学否认青松大学停课的消息。', 'refuted'),
    ('青松大学停课，院方否认青松大学停课的消息。', 'supported'),
    ('青松大学停课，院方否认停课，随后青松大学也否认该消息。', 'refuted'),
    ('青松大学停课，院方否认停课的消息，随后青松大学也否认该消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，白石大学否认停课的消息，随后青松大学也否认该消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，白石大学否认本校停课的消息，随后青松大学也否认该消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，院方否认青松大学停课的消息，随后青松大学否认白石大学停课的消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，白石大学否认白石大学停课的消息，随后青松大学否认青松大学停课的消息。', 'refuted'),
    ('青松大学停课，白石大学否认青松大学停课的消息。', 'supported'),
    ('青松大学停课，校方否认白石大学停课的消息，随后青松大学也否认该消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课的消息，随后青松大学也否认该消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，校方否认白石大学停课的消息，随后青松大学并未停课。', 'conflicting'),
    ('青松大学停课，青松大学附属医院否认停课，校方否认白石大学停课的消息，随后青松大学否认青松大学停课的消息。', 'refuted'),
    ('青松大学停课，青松大学附属医院否认停课，白石大学发布公告，校方否认停课的消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，随后青松大学并未停课。', 'conflicting'),
    ('青松大学停课，青松大学附属医院否认停课，校方否认该院停课的消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，校方否认该校停课的消息。', 'refuted'),
    ('青松大学停课，青松大学附属医院否认停课，校方否认该医院停课的消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，校方否认白石大学停课的消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，校方否认青松大学附属医院停课的消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，白石大学发布公告，校方否认该消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，白石大学发布公告，青松大学否认该消息。', 'refuted'),
    ('青松大学停课，青松大学附属医院否认停课，白石大学发布公告，随后青松大学明确否认停课。', 'conflicting'),
    ('青松大学停课，青松大学附属医院否认停课，随后青松大学明确否认停课的消息。', 'refuted'),
    ('青松大学停课，青松大学附属医院否认停课，随后校方明确否认停课的消息。', 'refuted'),
    ('青松大学停课，随后青松大学附属医院否认停课，校方否认该消息。', 'refuted'),
    ('青松大学停课，青松大学附属医院否认停课，校方否认该院停课的消息，校方否认该消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，白石大学发布公告，校方否认该校停课的消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，白石大学发布公告，校方否认停课，随后青松大学并未停课。', 'conflicting'),
    ('青松大学停课，青松大学附属医院否认停课，随后青松大学否认该院停课的消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，白石大学发布公告，青松大学发布公告，校方否认停课的消息。', 'refuted'),
    ('青松大学停课，青松大学附属医院否认停课，青松大学附属医院发布公告，院方否认该消息。', 'supported'),
    ('青松医院开设夜诊，校方否认开设夜诊，院方否认该校开设夜诊的消息。', 'supported'),
    ('青松医院开设夜诊，校方否认开设夜诊，校方否认该消息。', 'supported'),
    ('青松医院开设夜诊，校方否认开设夜诊，院方否认该消息。', 'refuted'),
    ('青松大学停课，青松大学附属医院否认停课，院方否认该消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，院方明确否认停课的消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，否认该消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，校方否认该消息。', 'refuted'),
    ('青松大学停课，青松大学附属医院否认停课，校方明确否认停课的消息。', 'refuted'),
    ('青松大学停课，青松大学附属医院否认停课，青松大学否认该消息。', 'refuted'),
    ('青松大学停课，青松大学附属医院否认停课，青松大学附属医院否认该消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，白石大学否认该消息。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课，校方否认收费。', 'supported'),
    ('青松大学停课，青松大学附属医院否认停课。院方否认该消息。', 'supported'),
    ('青松大学停课。青松大学附属医院否认停课，院方否认该消息。', 'supported'),
    ('青松大学停课。青松大学附属医院否认停课。青松大学明确否认停课。', 'conflicting'),
    ('青松大学停课，青松大学附属医院否认停课，院方否认该消息，校方否认停课。', 'conflicting'),
    ('青松大学停课，青松大学附属医院否认停课，院方否认该消息，校方否认停课的消息。', 'refuted'),
    ('青松大学停课，院方否认停课，院方否认该消息。', 'supported'),
    ('青松大学停课，院方否认停课，校方否认该消息。', 'refuted'),
    ('青松大学停课，白石医院否认停课，院方否认该消息。', 'supported'),
])
def test_institution_reply_matches_replay(snippet, expected):
    _check_institution_reply(snippet, expected)


@pytest.mark.parametrize('subject, other', [('清河医院', '南山诊所'), ('南山诊所', '清河医院')])
@pytest.mark.parametrize('intervening', ['', '并未开通夜诊'])
def test_named_denial_without_other_positive_assertion(subject, other, intervening):
    fact = f'{other}{intervening}，' if intervening else ''
    _check_institution_reply(f'{subject}开通夜诊，{fact}随后{other}否认{subject}开通夜诊的消息。', 'refuted')
    _check_institution_reply(f'{subject}开通夜诊，{fact}随后{subject}否认{other}开通夜诊的消息。', 'supported')


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, other', [('清河医院', '南山诊所'), ('南山诊所', '清河医院')])
@pytest.mark.parametrize('negative', [False, True])
@pytest.mark.parametrize('speaker_is_subject, target_is_subject', [
    (True, True), (True, False), (False, True), (False, False),
])
@pytest.mark.parametrize('suffix', ['的消息', '的说法', '的传闻', ''])
def test_named_denial_after_other_institution(
    tier, subject, other, negative, speaker_is_subject, target_is_subject, suffix,
):
    speaker = subject if speaker_is_subject else other
    target = subject if target_is_subject else other
    claim = subject + ('并未' if negative else '') + '开通夜诊'
    snippet = f'{subject}开通夜诊，{other}开通夜诊，随后{speaker}否认{target}开通夜诊{suffix}'
    expected = 'refuted' if negative != target_is_subject else 'supported'
    _check_institution_claim(claim, snippet, tier, expected)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, other', [('清河医院', '南山诊所'), ('南山诊所', '清河医院')])
@pytest.mark.parametrize('negative', [False, True])
@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('reference', ['前者', '后者'])
@pytest.mark.parametrize('first_negative, second_negative', [(False, False), (False, True), (True, False), (True, True)])
def test_ordered_institution_reference(
    tier, subject, other, negative, reverse, reference, first_negative, second_negative,
):
    claim = subject + ('并未' if negative else '') + '开通夜诊'
    first, second = (other, subject) if reverse else (subject, other)
    first += ('并未' if first_negative else '') + '开通夜诊'
    second += ('并未' if second_negative else '') + '开通夜诊'
    snippet = f'{first}，{second}，{reference}消息不实'
    stated_negative = second_negative if reverse else first_negative
    denied = (reference == '后者') if reverse else (reference == '前者')
    expected = 'refuted' if negative != (stated_negative != denied) else 'supported'
    _check_institution_claim(claim, snippet, tier, expected)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, other', [('清河医院', '南山诊所'), ('南山诊所', '清河医院')])
@pytest.mark.parametrize('negative', [False, True])
@pytest.mark.parametrize('publisher_is_subject', [False, True])
@pytest.mark.parametrize('speaker', ['omitted', 'subject', 'other'])
def test_notice_speaker_scope(tier, subject, other, negative, publisher_is_subject, speaker):
    claim = subject + ('并未' if negative else '') + '开通夜诊'
    publisher = subject if publisher_is_subject else other
    actor = {'omitted': '', 'subject': subject, 'other': other}[speaker]
    snippet = f'{subject}开通夜诊，{publisher}发布通告，随后{actor}并未开通夜诊'
    expected = 'conflicting' if (actor or publisher) == subject else ('refuted' if negative else 'supported')
    _check_institution_claim(claim, snippet, tier, expected)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, other', [('清河医院', '南山诊所'), ('南山诊所', '清河医院')])
@pytest.mark.parametrize('negative', [False, True])
@pytest.mark.parametrize('publisher_is_subject', [False, True])
@pytest.mark.parametrize('speaker_is_subject', [True, False, None])
@pytest.mark.parametrize('target_is_subject', [True, False, None])
@pytest.mark.parametrize('suffix', ['的消息', '的说法', '的传闻', ''])
def test_notice_with_explicit_object(
    tier, subject, other, negative, publisher_is_subject, speaker_is_subject, target_is_subject, suffix,
):
    claim = subject + ('并未' if negative else '') + '开通夜诊'
    publisher = subject if publisher_is_subject else other
    speaker = '' if speaker_is_subject is None else (subject if speaker_is_subject else other)
    target = '' if target_is_subject is None else (subject if target_is_subject else other)
    snippet = f'{subject}开通夜诊，{publisher}发布通告，随后{speaker}否认{target}开通夜诊{suffix}'
    owner = target or speaker or publisher
    expected = 'refuted' if negative != (owner == subject) else 'supported'
    if not speaker and not target and not suffix and publisher == subject:
        # An independent bare denial after an announcement can conflict with the first fact.
        expected = 'conflicting'
    _check_institution_claim(claim, snippet, tier, expected)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, other', [('清河医院', '南山诊所'), ('南山诊所', '清河医院')])
@pytest.mark.parametrize('negative', [False, True])
@pytest.mark.parametrize('speaker', ['omitted', 'subject', 'other'])
@pytest.mark.parametrize('target', ['omitted', 'subject', 'other'])
@pytest.mark.parametrize('visit', ['夜诊', '午诊'])
@pytest.mark.parametrize('suffix', ['的消息', '的说法', '的传闻', '', '的事实', '这一事实'])
@pytest.mark.parametrize('confirmation', ['none', 'before', 'after'])
def test_notice_denial_and_confirmation(
    tier, subject, other, negative, speaker, target, visit, suffix, confirmation,
):
    claim = subject + ('并未' if negative else '') + '开通夜诊'
    names = {'omitted': '', 'subject': subject, 'other': other}
    actor, obj = names[speaker], names[target]
    clauses = [f'{subject}开通夜诊', f'{other}发布通告', f'随后{actor}否认{obj}开通{visit}{suffix}']
    if confirmation != 'none':
        clauses.insert(2 if confirmation == 'before' else 3, f'{subject}再次确认开通夜诊')
    # An omitted actor follows the most recent named institution.
    owner = obj or actor or (subject if confirmation == 'before' else other)
    denied = owner == subject and visit == '夜诊'
    expected = 'refuted' if negative != denied else 'supported'
    if denied and confirmation != 'none':
        expected = 'conflicting'
    _check_institution_claim(claim, '，'.join(clauses), tier, expected)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, other', [('清河医院', '南山诊所'), ('南山诊所', '清河医院')])
@pytest.mark.parametrize('negative', [False, True])
@pytest.mark.parametrize('reply, expected', [
    ('{subject}随后再次确认开通夜诊', 'conflicting'),
    ('随后{subject}明确证实已开通夜诊', 'conflicting'),
    ('{subject}再次确认开通午诊', 'refuted'),
    ('{other}再次确认开通夜诊', 'refuted'),
    ('{subject}再次确认开通夜诊服务平台', 'refuted'),
])
def test_confirmation_after_denial_needs_same_event(tier, subject, other, negative, reply, expected):
    claim = subject + ('并未' if negative else '') + '开通夜诊'
    snippet = f'{subject}开通夜诊，{other}发布通告，随后否认{subject}开通夜诊的消息，'
    if negative and expected == 'refuted':
        expected = 'supported'
    _check_institution_claim(claim, snippet + reply.format(subject=subject, other=other), tier, expected)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, event, other, longer', [
    ('清河医院', '开通夜诊', '开通午诊', '开通夜诊服务平台'),
    ('清河大学', '开放琴房', '开放教室', '开放琴房预约平台'),
    ('清河医院', '暂停挂号', '暂停缴费', '暂停挂号服务平台'),
    ('清河大学', '关闭食堂', '关闭图书馆', '关闭食堂外卖窗口'),
])
@pytest.mark.parametrize('negative', [False, True])
@pytest.mark.parametrize('named_object', [False, True])
@pytest.mark.parametrize('suffix', [
    '的事实', '这一事实', '的消息', '的报道', '的说法', '的传闻', '的传言', '一事', '此事', '',
])
def test_denial_noun_suffix_needs_complete_event(
    tier, subject, event, other, longer, negative, named_object, suffix,
):
    claim = subject + ('并未' if negative else '') + event
    target = subject if named_object else ''
    for denied in (event, other, longer):
        snippet = f'{subject}{event}，随后{subject}否认{target}{denied}{suffix}'
        expected = 'refuted' if negative != (denied == event) else 'supported'
        _check_institution_claim(claim, snippet, tier, expected)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('suffix', ['的事实', '这一事实'])
@pytest.mark.parametrize('negative', [False, True])
def test_fact_denial_with_omitted_speaker(tier, suffix, negative):
    claim = '清河医院' + ('并未' if negative else '') + '开通夜诊'
    snippet = f'清河医院开通夜诊，随后否认开通夜诊{suffix}'
    _check_institution_claim(claim, snippet, tier, 'supported' if negative else 'refuted')


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, event, other', [
    ('清河医院', '开通夜诊', '开通午诊'),
    ('南山诊所', '开通夜诊', '开通午诊'),
    ('清河大学', '开放琴房', '开放教室'),
    ('清河医院', '暂停挂号', '暂停缴费'),
    ('清河大学', '关闭食堂', '关闭图书馆'),
])
@pytest.mark.parametrize('negative', [False, True])
@pytest.mark.parametrize('suffix', ['的事实', '这一事实', '的消息', '的说法', '的传闻', '的报道', '一事', ''])
def test_event_reference_and_independent_statements(tier, subject, event, other, negative, suffix):
    claim = subject + ('并未' if negative else '') + event
    positive = f'{subject}{event}，随后{subject}确认{event}{suffix}'
    denial = f'{subject}{event}，随后{subject}否认{event}{suffix}'
    for separator in ('，随后', '，', '。', '，此后'):
        for first, reply in ((positive, '并未'), (positive, '否认'), (denial, '再次确认')):
            snippet = f'{first}{separator}{subject}{reply}{event}'
            _check_institution_claim(claim, snippet, tier, 'conflicting')
        snippet = f'{positive}{separator}{subject}并未{other}'
        _check_institution_claim(claim, snippet, tier, 'refuted' if negative else 'supported')

    for connector in ('并表示', '并且表示', '并称', '并说明', '且表示', '，并表示', '，表示', '同时表示'):
        for target in (event, other):
            snippet = f'{subject}{event}，随后{subject}否认{target}{suffix}{connector}仍在筹备'
            expected = 'refuted' if negative != (target == event) else 'supported'
            _check_institution_claim(claim, snippet, tier, expected)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, other', [('清河医院', '南山诊所'), ('南山诊所', '清河医院')])
@pytest.mark.parametrize('negative', [False, True])
@pytest.mark.parametrize('negated_report', [False, True])
@pytest.mark.parametrize('suffix', ['的消息', '的说法', '的传闻', '的报道'])
def test_denied_report_preserves_proposition_polarity(tier, subject, other, negative, negated_report, suffix):
    claim = subject + ('并未' if negative else '') + '开通夜诊'
    confirmed = f'{subject}开通夜诊，随后{subject}确认开通夜诊的事实'
    negation = '并未' if negated_report else ''
    for target, visit in ((subject, '夜诊'), (other, '夜诊'), (subject, '午诊')):
        proposition = f'{target}{negation}开通{visit}{suffix}'
        expected = 'refuted' if negative else 'supported'
        if target == subject and visit == '夜诊' and not negated_report:
            expected = 'conflicting'
        for separator in ('，随后', '，', '。'):
            for ending in ('不实', '不属实', '，随后明确否认该消息', '并明确否认该消息', '，消息不实'):
                snippet = confirmed + separator + proposition + ending
                _check_institution_claim(claim, snippet, tier, expected)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('negative', [False, True])
@pytest.mark.parametrize('ending', ['的消息不实', '的说法不属实', '的传闻，随后否认这一传闻'])
def test_denied_report_without_prior_confirmation(tier, negative, ending):
    claim = '清河医院' + ('并未' if negative else '') + '开通夜诊'
    for negated in (False, True):
        snippet = '清河医院' + ('并未' if negated else '') + '开通夜诊' + ending
        expected = 'supported' if negative != negated else 'refuted'
        _check_institution_claim(claim, snippet, tier, expected)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, other, event, alternative, roles', [
    ('清河医院', '南山医院', '开通夜诊', '开通午诊', ('院方', '该院', '该医院')),
    ('清河大学', '南山大学', '开放琴房', '开放教室', ('校方', '该校', '该学校')),
    ('清河诊所', '南山诊所', '开通夜诊', '开通午诊', ('诊所方', '该诊所', '本诊所')),
])
@pytest.mark.parametrize('negative', [False, True])
@pytest.mark.parametrize('negated_report', [False, True])
@pytest.mark.parametrize('suffix', ['的消息', '的说法', '的传闻'])
def test_institution_role_denies_adjacent_report(
    tier, subject, other, event, alternative, roles, negative, negated_report, suffix,
):
    claim = subject + ('并未' if negative else '') + event
    confirmed = f'{subject}{event}，随后{subject}确认{event}的事实，'
    report = subject + ('并未' if negated_report else '')
    initial = 'refuted' if negative else 'supported'
    reversed_report = 'supported' if negative != negated_report else 'refuted'
    for speaker in (subject, '', *roles):
        for separator in ('，随后', '并且'):
            reply = f'{suffix}{separator}{speaker}否认该消息'
            snippet = report + event + reply
            _check_institution_claim(claim, snippet, tier, reversed_report)
            _check_institution_claim(claim, confirmed + snippet, tier, initial if negated_report else 'conflicting')
            _check_institution_claim(claim, confirmed + report + alternative + reply, tier, initial)
            # A second institution of the same kind makes the role ambiguous.
            notice = f'{other}发布通告，随后'
            if speaker in roles:
                _check_institution_claim(claim, notice + snippet, tier, 'insufficient', cited=False)
                _check_institution_claim(claim, confirmed + notice + snippet, tier, initial)
            else:
                _check_institution_claim(claim, notice + snippet, tier, reversed_report)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, other, foreign, event, alternative, other_action, role, alias', [
    ('清河医院', '南山医院', '南山诊所', '开通夜诊', '开通午诊', '暂停办理挂号', '院方', '该医院'),
    ('清河大学', '南山大学', '南山医院', '开放琴房', '开放教室', '关闭食堂', '校方', '该学校'),
    ('清河诊所', '南山诊所', '南山医院', '开通夜诊', '开通午诊', '暂停办理挂号', '该诊所', '本诊所'),
])
@pytest.mark.parametrize('negative', [False, True])
@pytest.mark.parametrize('negated_report', [False, True])
def test_resolved_reports_preserve_institution_antecedents(
    tier, subject, other, foreign, event, alternative, other_action, role, alias, negative, negated_report,
):
    claim = subject + ('并未' if negative else '') + event
    confirmed = f'{subject}{event}，随后{subject}确认{event}的事实，'
    report = subject + ('并未' if negated_report else '') + event + '的消息，随后'
    initial = 'refuted' if negative else 'supported'
    reversed_report = 'supported' if negative != negated_report else 'refuted'
    for prior in (
        f'{other}{alternative}的消息不实',
        f'{other}{alternative}的说法，随后否认该说法',
        f'{other}{alternative}的传闻不实，随后{subject}{alternative}的消息不实',
    ):
        for speaker in (role, subject, ''):
            snippet = f'{prior}，随后{report}{speaker}否认该消息'
            if speaker == role:
                _check_institution_claim(claim, snippet, tier, 'insufficient', cited=False)
                _check_institution_claim(claim, confirmed + snippet, tier, initial)
            else:
                _check_institution_claim(claim, snippet, tier, reversed_report)

    for earlier_event in (alternative, other_action):
        for join in ('，随后', '并且', '并', '且', '同时', '并且同时'):
            for earlier_speaker in (subject, other):
                prior = f'{subject}{earlier_event}的消息{join}{earlier_speaker}否认该消息'
                snippet = f'{prior}，随后{report}{role}否认该消息'
                if earlier_speaker == other:
                    _check_institution_claim(claim, snippet, tier, 'insufficient', cited=False)
                    _check_institution_claim(claim, confirmed + snippet, tier, initial)
                else:
                    _check_institution_claim(claim, snippet, tier, reversed_report)
                    _check_institution_claim(claim, confirmed + snippet, tier, initial if negated_report else 'conflicting')

    for prior in (
        f'{foreign}{alternative}的消息不实',
        f'{subject}{alternative}的消息不实',
        f'{subject}{alternative}的消息，随后{alias}否认该消息',
        f'{subject}{alternative}的消息并且{alias}否认该消息',
        f'{subject}{alternative}的消息，随后{role}否认该消息',
        f'{subject}{alternative}的消息并且{role}否认该消息',
    ):
        snippet = f'{prior}，随后{report}{role}否认该消息'
        _check_institution_claim(claim, snippet, tier, reversed_report)
        _check_institution_claim(claim, confirmed + snippet, tier, initial if negated_report else 'conflicting')


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, event, role', [
    ('清河医院', '开通夜诊', '院方'),
    ('清河大学', '开放琴房', '校方'),
    ('清河诊所', '开通夜诊', '诊所方'),
])
@pytest.mark.parametrize('negative', [False, True])
def test_denied_report_distinguishes_completed_events_from_plans(tier, subject, event, role, negative):
    claim = subject + ('并未' if negative else '') + event
    confirmed = f'{subject}{event}，随后{subject}确认{event}的事实，'
    for ending in ('不实', f'并且{subject}否认该消息', f'，随后{role}否认该消息'):
        for prefix in ('已', '已经', '现已', '确已', '业已', '正式', '已正式', '目前已'):
            snippet = f'{subject}{prefix}{event}的消息{ending}'
            _check_institution_claim(claim, snippet, tier, 'supported' if negative else 'refuted')
            _check_institution_claim(claim, confirmed + snippet, tier, 'conflicting')
        for prefix in ('计划', '未来将', '正在筹备', '已计划', '已经开始筹备'):
            snippet = f'{subject}{prefix}{event}的消息{ending}'
            _check_institution_claim(claim, snippet, tier, 'insufficient', cited=False)
            _check_institution_claim(claim, confirmed + snippet, tier, 'refuted' if negative else 'supported')


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, event, role', [
    ('清河医院', '开通夜诊', '院方'),
    ('清河大学', '开放琴房', '校方'),
    ('清河诊所', '开通夜诊', '诊所方'),
])
def test_claim_and_denied_report_share_event_modifiers(tier, subject, event, role):
    confirmed = f'{subject}{event}，随后{subject}确认{event}的事实，'
    for prefix in ('已', '已经', '现已', '确已', '业已', '正式', '已正式', '目前已', '目前尚未'):
        claim = subject + prefix + event
        negative = prefix == '目前尚未'
        for ending in ('不实', f'，随后{role}否认该消息'):
            for marker in ('并未', '已经'):
                snippet = f'{subject}{marker}{event}的消息{ending}'
                expected = 'supported' if negative != (marker == '并未') else 'refuted'
                _check_institution_claim(claim, snippet, tier, expected)
                _check_institution_claim(claim, confirmed + snippet, tier, expected if marker == '并未' else 'conflicting')
            for marker in ('计划', '正在筹备', '已计划'):
                snippet = f'{subject}{marker}{event}的消息{ending}'
                _check_institution_claim(claim, snippet, tier, 'insufficient', cited=False)
                _check_institution_claim(claim, confirmed + snippet, tier, 'refuted' if negative else 'supported')


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
def test_denied_completed_event_does_not_refute_a_plan(tier):
    for marker in ('计划', '正在筹备', '已计划'):
        claim = f'清河医院{marker}开通夜诊'
        for reported in ('已开通夜诊', '并未开通夜诊'):
            _check_institution_claim(claim, f'清河医院{reported}的消息不实', tier, 'insufficient', cited=False)
        _check_institution_claim(claim, f'{claim}的消息不实', tier, 'refuted')


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, event, role', [
    ('清河医院', '开通夜诊', '院方'),
    ('清河大学', '开放琴房', '校方'),
    ('清河诊所', '开通夜诊', '诊所方'),
])
@pytest.mark.parametrize('negative', [False, True])
def test_denied_plan_preserves_proposition_polarity(tier, subject, event, role, negative):
    for plan in ('计划', '正在筹备', '已计划'):
        predicate = plan + event
        claim = subject + ('没有' if negative else '') + predicate
        confirmed = f'{subject}{predicate}，随后{subject}确认{predicate}的事实，'
        for marker in ('', '没有', '并未'):
            expected = 'supported' if negative != bool(marker) else 'refuted'
            for ending in ('不实', f'并且{subject}否认该消息', f'，随后{role}否认该消息', '，随后否认该消息'):
                snippet = f'{subject}{marker}{predicate}的消息{ending}'
                _check_institution_claim(claim, snippet, tier, expected)
                _check_institution_claim(claim, confirmed + snippet, tier, expected if marker else 'conflicting')


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, event, role', [
    ('清河医院', '开通夜诊', '院方'),
    ('清河医院', '恢复门诊', '院方'),
    ('清河大学', '开放琴房', '校方'),
    ('清河诊所', '恢复门诊', '诊所方'),
])
@pytest.mark.parametrize('negative', [False, True])
def test_plan_object_boundaries_and_independent_confirmation(tier, subject, event, role, negative):
    for plan in ('计划', '正在筹备'):
        predicate = plan + event
        claim = subject + ('没有' if negative else '') + predicate
        statement = subject + predicate
        positive = 'refuted' if negative else 'supported'
        for purpose in ('以方便患者就医', '以便群众使用', '，以方便患者就医'):
            _check_institution_claim(claim, statement + purpose, tier, positive)
        for tail in ('服务平台', '以外的服务', '服务平台以方便患者就医'):
            _check_institution_claim(claim, statement + tail, tier, 'insufficient', cited=False)
        for ending in ('不实', f'并且{subject}否认该消息', f'，随后{role}否认该消息'):
            report = f'{statement}的消息{ending}'
            negative_report = f'{subject}没有{predicate}的消息{ending}'
            _check_institution_claim(claim, negative_report, tier, positive)
            for suffix in ('的事实', '的安排属实'):
                confirmation = f'，随后{subject}确认{predicate}{suffix}'
                _check_institution_claim(claim, report + confirmation, tier, 'conflicting')
                _check_institution_claim(claim, negative_report + confirmation, tier, positive)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, other, verbs, obj', [
    ('清河医院', '南山医院', ('恢复', '重启'), '门诊'),
    ('清河大学', '南山大学', ('举办', '举行'), '讲座'),
    ('清河诊所', '南山诊所', ('开设', '设立'), '门诊'),
])
@pytest.mark.parametrize('negative', [False, True])
def test_aliases_preserve_plan_and_report_scope(tier, subject, other, verbs, obj, negative):
    positive, denial = ('refuted', 'supported') if negative else ('supported', 'refuted')
    for left, right in (verbs, verbs[::-1]):
        for plan in ('计划', '正在筹备', ''):
            claim = subject + ('没有' if negative else '') + plan + left + obj
            predicate = plan + right + obj
            statement = subject + predicate
            _check_institution_claim(claim, statement, tier, positive)
            _check_institution_claim(claim, statement + '以方便群众使用', tier, positive)
            targets = [
                plan + '关闭' + obj, plan + '暂停' + obj, '计划关闭' + obj,
                '正在筹备调整' + obj, '已安排' + obj,
                subject + '暂停' + obj, other + '暂停' + obj, other + predicate,
            ]
            targets.extend(prefix + right + obj for prefix in ('计划', '正在筹备', '') if prefix != plan)
            for target in targets:
                _check_institution_claim(claim, statement + f'，随后{subject}否认{target}的消息', tier, positive)
            for target in (predicate, subject + predicate):
                _check_institution_claim(claim, statement + f'，随后{subject}否认{target}的消息', tier, denial)
            for unrelated in (other + predicate, statement + '服务平台', subject + plan + '关闭' + obj):
                _check_institution_claim(claim, unrelated, tier, 'insufficient', cited=False)
            for ending in ('不实', f'，随后{subject}否认该消息'):
                report = statement + '的消息' + ending
                _check_institution_claim(claim, report, tier, denial)
                _check_institution_claim(claim, subject + '没有' + predicate + '的消息' + ending, tier, positive)
                _check_institution_claim(claim, report + f'，随后{subject}确认{predicate}的事实', tier, 'conflicting')
                if plan:
                    _check_institution_claim(claim, report + f'，随后{subject}确认{predicate}的安排属实', tier, 'conflicting')


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, action, equivalent', [
    ('清河医院', '开通夜诊', '开通夜诊'),
    ('清河医院', '恢复门诊', '重启门诊'),
    ('清河大学', '举办讲座', '举行讲座'),
    ('清河诊所', '开设门诊', '设立门诊'),
])
@pytest.mark.parametrize('negative', [False, True])
def test_explicit_denial_preserves_qualified_plan(tier, subject, action, equivalent, negative):
    positive, denial = ('refuted', 'supported') if negative else ('supported', 'refuted')
    for prefix in ('计划', '已计划', '已经计划', '已经开始筹备', '已', '已经'):
        predicate = prefix + equivalent
        claim = subject + ('没有' if negative else '') + prefix + action
        if negative and prefix in ('已', '已经'):
            claim = subject + '并未' + action
        statement = subject + predicate
        confirmation = f'，随后{subject}确认{predicate}的事实'
        for target in (predicate, subject + predicate):
            report = statement + f'，随后{subject}否认{target}的消息'
            _check_institution_claim(claim, report, tier, denial)
            _check_institution_claim(claim, report + confirmation, tier, 'conflicting')
        _check_institution_claim(claim, statement + f'的消息，随后{subject}否认该消息', tier, denial)
        _check_institution_claim(claim, statement + f'，随后{subject}否认{predicate}服务平台的消息', tier, positive)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, action, equivalent', [
    ('清河医院', '开通夜诊', '开通夜诊'),
    ('清河医院', '恢复门诊', '重启门诊'),
    ('清河大学', '举办讲座', '举行讲座'),
    ('清河诊所', '开设门诊', '设立门诊'),
])
@pytest.mark.parametrize('negative', [False, True])
def test_explicit_denial_of_negative_report(tier, subject, action, equivalent, negative):
    expected = 'refuted' if negative else 'supported'
    for prefix in ('计划', '已计划', '已经开始筹备', '已', ''):
        predicate = prefix + equivalent
        negation = '并未' if prefix in ('已', '') else '没有'
        target = negation + ('' if prefix == '已' else prefix) + equivalent
        claim = subject + (negation + ('' if prefix == '已' else prefix) if negative else prefix) + action
        statement = subject + predicate
        confirmation = f'{subject}确认{predicate}的事实'
        reference = f'{subject}{target}的消息，随后{subject}否认该消息'
        _check_institution_claim(claim, reference, tier, expected)
        for obj in (target, subject + target):
            denial = f'{subject}否认{obj}的消息'
            _check_institution_claim(claim, denial, tier, expected)
            _check_institution_claim(claim, f'{statement}，随后{denial}，随后{confirmation}', tier, expected)
            _check_institution_claim(claim, f'{confirmation}，随后{denial}', tier, expected)
            _check_institution_claim(claim, f'{denial}，随后{subject}{target}', tier, 'conflicting')
            _check_institution_claim(claim, f'{statement}，随后{denial.replace("的消息", "服务平台的消息")}', tier, expected)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, other, role, foreign, action', [
    ('清河医院', '南山医院', '院方', '南山大学', '开通夜诊'),
    ('清河大学', '南山大学', '校方', '南山诊所', '举办讲座'),
    ('清河诊所', '南山诊所', '诊所方', '南山医院', '恢复门诊'),
])
@pytest.mark.parametrize('negative', [False, True])
def test_explicit_denial_requires_unique_omitted_owner(tier, subject, other, role, foreign, action, negative):
    for prefix in ('计划', '正在筹备', ''):
        event = prefix + action
        claim = subject + ('没有' if negative else '') + event
        confirmed = 'refuted' if negative else 'supported'
        for target in (event, '没有' + event):
            expected = confirmed if target != event else ('supported' if negative else 'refuted')
            denial = f'否认{target}的消息'
            for first, second in ((subject, other), (other, subject), (subject, foreign), (foreign, subject)):
                context = f'{first}发布通告，随后{second}发布通告，随后'
                _check_institution_claim(claim, context + denial, tier, 'insufficient', cited=False)
                _check_institution_claim(claim, context + subject + denial, tier, expected)
                _check_institution_claim(claim, context + other + denial, tier, 'insufficient', cited=False)
                _check_institution_claim(claim, context + f'否认{subject}{target}的消息', tier, expected)
                _check_institution_claim(claim, context + f'{role}否认{subject}{target}的消息', tier, expected)
                _check_institution_claim(claim, context + f'否认{other}{target}的消息', tier, 'insufficient', cited=False)
                if foreign in (first, second):
                    _check_institution_claim(claim, context + role + denial, tier, expected)
                else:
                    _check_institution_claim(claim, context + role + denial, tier, 'insufficient', cited=False)
                _check_institution_claim(claim, context + denial + f'，随后{subject}确认{event}的事实', tier, confirmed)
            for context in (
                f'{subject}发布通告，随后',
                f'{subject}发布通告，随后{subject}发布通告，随后',
                f'{subject}发布通告，随后天气转晴，随后',
            ):
                _check_institution_claim(claim, context + denial, tier, expected)
                _check_institution_claim(claim, context + role + denial, tier, expected)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, other, action, equivalent', [
    ('清河医院', '南山医院', '开通夜诊', '开通夜诊'),
    ('清河大学', '南山大学', '举办讲座', '举行讲座'),
    ('清河诊所', '南山诊所', '恢复门诊', '重启门诊'),
])
@pytest.mark.parametrize('negative', [False, True])
def test_omitted_denial_after_qualified_confirmation(tier, subject, other, action, equivalent, negative):
    for prefix in ('计划', '已计划', '已经计划', '已经开始筹备', '正在筹备', '已', '已经', ''):
        event = prefix + equivalent
        completed = prefix in ('已', '已经', '')
        claim = subject + ('并未' if negative and completed else ('没有' if negative else '') + prefix) + action
        positive = 'refuted' if negative else 'supported'
        opposite = '并未' + equivalent if completed else '没有' + event
        context = f'{subject}{event}，{other}发布通告，'
        confirmation = f'{subject}再次确认{event}的事实'
        for speaker in ('', subject):
            _check_institution_claim(claim, context + confirmation + f'，随后{speaker}否认{event}的消息',
                                     tier, 'conflicting')
            _check_institution_claim(claim, context + confirmation + f'，随后{speaker}否认{opposite}的消息',
                                     tier, positive)
        for unrelated in (event + '服务平台', prefix + '关闭食堂', ('计划' if completed else '已') + equivalent):
            snippet = context + f'{subject}再次确认{unrelated}的事实，随后否认{event}的消息'
            _check_institution_claim(claim, snippet, tier, positive)
        _check_institution_claim(claim, context + f'{other}再次确认{event}的事实，随后否认{event}的消息',
                                 tier, positive)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, other, action, equivalent', [
    ('清河医院', '南山医院', '开通夜诊', '开通夜诊'),
    ('清河大学', '南山大学', '举办讲座', '举行讲座'),
    ('清河诊所', '南山诊所', '恢复门诊', '重启门诊'),
])
@pytest.mark.parametrize('negative', [False, True])
def test_independent_confirmation_before_denial(tier, subject, other, action, equivalent, negative):
    for prefix in ('已计划', '计划', '已经开始筹备', '已经', ''):
        event = prefix + equivalent
        planned = prefix not in ('已经', '')
        claim = subject + ('并未' if negative and not planned else ('没有' if negative else '') + prefix) + action
        positive, denied = ('refuted', 'supported') if negative else ('supported', 'refuted')
        for context in ('', f'{subject}发布通告，', f'{subject}发布通告，{other}发布通告，',
                        f'{subject}发布通告，{other}发布消息，'):
            for suffix in ('', '的事实', '的安排属实') if planned else ('', '的事实'):
                confirmation = f'{subject}再次确认{event}{suffix}'
                for speaker in ('', subject):
                    denial = f'{speaker}否认{event}的消息'
                    _check_institution_claim(claim, context + confirmation + '，随后' + denial, tier, 'conflicting')
                _check_institution_claim(claim, context + denial + '，随后' + confirmation, tier, 'conflicting')
                _check_institution_claim(claim, context + confirmation + f'，随后{other}否认{event}的消息',
                                         tier, positive)
            for verb in ('转载', '引用', '未确认', '尚未证实', ''):
                _check_institution_claim(claim, context + f'{subject}{verb}{event}的消息，随后' + denial, tier, denied)
            _check_institution_claim(claim, context + f'{subject}{event}，随后' + denial, tier, denied)
            _check_institution_claim(claim, context + f'{subject}再次确认{event}？随后' + denial, tier, denied)
            _check_institution_claim(claim, context + f'{subject}再次确认{event}的消息尚未证实，随后' + denial,
                                     tier, denied)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, other, action, equivalent', [
    ('清河医院', '南山医院', '开通夜诊', '开通夜诊'),
    ('清河大学', '南山大学', '举办讲座', '举行讲座'),
    ('清河诊所', '南山诊所', '恢复门诊', '重启门诊'),
])
@pytest.mark.parametrize('negative', [False, True])
def test_independent_stance_across_unrelated_clauses(tier, subject, other, action, equivalent, negative):
    for prefix in ('已计划', '计划', '已经开始筹备', '已经', ''):
        event = prefix + equivalent
        completed = prefix in ('已经', '')
        claim = subject + ('并未' if negative and completed else ('没有' if negative else '') + prefix) + action
        positive, denied = ('refuted', 'supported') if negative else ('supported', 'refuted')
        confirm = f'{subject}再次确认{event}'
        denial = f'{subject}否认{event}的消息'
        for gap in ('，', '，天气转晴，', '，交通畅通，气温回升，', '。天气转晴。', f'，{subject}关闭食堂，'):
            _check_institution_claim(claim, confirm + gap + '随后' + denial, tier, 'conflicting')
            _check_institution_claim(claim, denial + gap + '随后' + confirm, tier, 'conflicting')
            if '。' not in gap:
                _check_institution_claim(claim, confirm + gap + f'随后否认{event}的消息', tier, 'conflicting')
                _check_institution_claim(claim, subject + event + gap + '随后' + denial, tier, denied)
        for reporting in ('未确认', '尚未证实', '引用', '转载'):
            report = f'{subject}{reporting}{event}的消息'
            _check_institution_claim(claim, report + '。交通畅通。随后' + denial, tier, denied)
            _check_institution_claim(claim, report + '，随后' + denial, tier, denied)
        _check_institution_claim(claim, subject + event + f'，{other}发布消息，随后' + denial, tier, denied)
        for connector in ('', '随后', '此后', '之后', '接着'):
            context = f'{other}发布消息，{connector}'
            _check_institution_claim(claim, context + subject + event, tier, positive)
            _check_institution_claim(claim, context + subject + ('并未' + equivalent if completed else '没有' + event),
                                     tier, denied)
            _check_institution_claim(claim, f'{subject}发布通告，{context}否认{event}的消息', tier,
                                     'insufficient', cited=False)
        _check_institution_claim(claim, confirm + f'，{other}发布通告，随后否认{event}的消息', tier, positive)
        _check_institution_claim(claim, confirm + f'，{other}发布通告，随后' + denial, tier, 'conflicting')


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, other, action, equivalent, short, long', [
    ('清河医院', '南山医院', '开通', '开通', '夜诊', '夜诊服务平台'),
    ('清河大学', '南山大学', '举办', '举行', '讲座', '讲座培训班'),
    ('清河诊所', '南山诊所', '恢复', '重启', '门诊', '门诊预约系统'),
])
@pytest.mark.parametrize('negative', [False, True])
def test_independent_event_object_boundaries(tier, subject, other, action, equivalent, short, long, negative):
    for prefix in ('计划', '已计划', '已经开始筹备', '已', '已经', ''):
        planned = prefix not in ('已', '已经', '')
        for target, alternative in ((short, long), (long, short)):
            event = prefix + equivalent + target
            claim = subject + prefix + action + target
            if negative:
                claim = subject + ('没有' + prefix if planned else '并未') + action + target
            confirm = subject + '再次确认' + event
            denial = subject + ('没有' + event if planned else '并未' + equivalent + target)
            report = subject + '否认' + event + '的消息'
            for actor in (subject, other):
                middle = actor + '确认' + prefix + equivalent + alternative
                other_denial = actor + ('没有' + prefix if planned else '并未') + equivalent + alternative
                _check_institution_claim(claim, other_denial + '，随后' + confirm, tier,
                                         'refuted' if negative else 'supported')
                _check_institution_claim(claim, confirm + '，' + other_denial + '，随后' + denial, tier,
                                         'conflicting')
                _check_institution_claim(claim, middle, tier, 'insufficient', cited=False)
                for join in ('，随后', '，', '。此后'):
                    _check_institution_claim(claim, confirm + '，' + middle + join + denial, tier, 'conflicting')
                    _check_institution_claim(claim, denial + '，' + middle + join + confirm, tier, 'conflicting')
                    _check_institution_claim(claim, confirm + '，' + middle + join + report, tier, 'conflicting')
                    _check_institution_claim(claim, middle + join + denial, tier, 'supported' if negative else 'refuted')


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, other, action, equivalent, short, long', [
    ('清河医院', '南山医院', '开通', '开通', '夜诊', '夜诊服务平台'),
    ('清河大学', '南山大学', '举办', '举行', '讲座', '讲座培训班'),
    ('清河诊所', '南山诊所', '恢复', '重启', '门诊', '门诊预约系统'),
])
@pytest.mark.parametrize('negative', [False, True])
def test_report_reference_before_object_filter(tier, subject, other, action, equivalent, short, long, negative):
    for prefix in ('计划', '已计划', '已经开始筹备', '已', '已经', ''):
        for target, alternative in ((short, long), (long, short)):
            event = prefix + equivalent + target
            claim = subject + prefix + action + target
            if negative:
                negation = '没有' + prefix if prefix not in ('已', '已经', '') else '并未'
                claim = subject + negation + action + target
            positive, denied = ('refuted', 'supported') if negative else ('supported', 'refuted')
            confirm = subject + '再次确认' + event
            role = {'医院': '院方', '大学': '校方', '诊所': '诊所方'}[subject[-2:]]
            reply = '，随后' + role + '否认该消息'
            _check_institution_claim(claim, confirm + reply, tier, denied)
            _check_institution_claim(claim, other + '发布通告，' + confirm + reply, tier, 'insufficient', cited=False)
            for actor in (subject, other):
                middle = actor + '确认' + prefix + equivalent + alternative
                for suffix in ('', '的消息', '的说法', '的传闻'):
                    for speaker in ('', actor):
                        reply = '，随后' + speaker + '否认该消息'
                        _check_institution_claim(claim, confirm + '，' + middle + suffix + reply, tier, positive)
                        _check_institution_claim(claim, middle + suffix + reply, tier, 'insufficient', cited=False)
                _check_institution_claim(claim, confirm + '，' + middle + '，后者消息不实', tier, positive)
                _check_institution_claim(claim, confirm + '，' + middle + '，前者消息不实', tier, denied)
                _check_institution_claim(claim, middle + '，' + confirm + '，后者消息不实', tier, denied)
                _check_institution_claim(claim, middle + '，' + confirm + '，前者消息不实', tier, positive)
                _check_institution_claim(claim, confirm + '，' + middle + '，随后' + subject + '否认' + event + '的消息',
                                         tier, 'conflicting')


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('subject, other, verb, short, long', [
    ('清河医院', '南山医院', '开通', '夜诊', '夜诊服务平台'),
    ('清河大学', '南山大学', '举行', '讲座', '讲座培训班'),
    ('清河诊所', '南山诊所', '重启', '门诊', '门诊预约系统'),
])
@pytest.mark.parametrize('negative', [False, True])
def test_report_reference_across_named_descriptions(tier, subject, other, verb, short, long, negative):
    for prefix in ('计划', '已计划', '已经开始筹备', '已', '已经', ''):
        for obj, alternative in ((short, long), (long, short)):
            event = prefix + verb + obj
            claim = subject + event
            if negative:
                claim = subject + ('没有' + prefix if prefix not in ('已', '已经', '') else '并未') + verb + obj
            confirm = subject + '再次确认' + event
            middle = subject + '确认' + prefix + verb + alternative
            if subject.endswith('医院') and obj == long:
                story = subject + '再次确认' + prefix + verb + short + '，' + subject + '确认' + event
                _check_institution_claim(claim, story + f'，{subject}门口下雨了，随后否认该消息',
                                         tier, 'insufficient', cited=False)
            for gap in (f'{subject}门口下雨了，', f'{other}门口人多，{subject}附近有车，'):
                story = confirm + '，' + middle + '，' + gap
                _check_institution_claim(claim, story + '前者消息不实', tier, 'supported' if negative else 'refuted')
                _check_institution_claim(claim, story + '后者消息不实', tier, 'refuted' if negative else 'supported')
            for suffix in ('的消息', '的说法'):
                story = confirm + '，' + middle + suffix + f'，{subject}门口下雨了，随后否认该消息'
                _check_institution_claim(claim, story, tier, 'refuted' if negative else 'supported')
            for publisher in (subject, other):
                story = confirm + '，' + middle + f'，{publisher}发布通告，随后否认该消息'
                _check_institution_claim(claim, story, tier, 'refuted' if negative else 'supported')
                story = confirm + f'，{publisher}门口发布通告，随后否认该消息'
                _check_institution_claim(claim, story, tier, 'refuted' if negative else 'supported')
            for gap in ('', '天气转晴，', f'{subject}门口下雨了，', f'{other}门口人多，',
                        f'{subject}附近有车，{other}门口人多，'):
                for speaker in ('', subject):
                    reply = gap + '随后' + speaker + '否认该消息'
                    _check_institution_claim(claim, confirm + '，' + middle + '，' + reply, tier,
                                             'refuted' if negative else 'supported')
                    _check_institution_claim(claim, middle + '，' + reply, tier, 'insufficient', cited=False)
                _check_institution_claim(claim, confirm + '，' + middle + '，' + gap + '随后' + subject
                                         + '否认' + event + '的消息', tier, 'conflicting')


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('negative', [False, True])
def test_location_with_speaker_action(tier, negative):
    subject = '清河医院'
    other = '南山医院'
    for prefix in ('计划', '已计划', '已经开始筹备', '已', '已经', ''):
        for obj in ('夜诊', '夜诊服务平台'):
            event = prefix + '开通' + obj
            denial = ('没有' + prefix if prefix in ('计划', '已计划', '已经开始筹备') else '并未') + '开通' + obj
            claim = subject + (denial if negative else event)
            confirm = subject + '再次确认' + event
            expected = 'refuted' if negative else 'supported'
            if obj == '夜诊服务平台':
                first = subject + '再次确认' + prefix + '开通夜诊，' + subject + '确认' + event
                for speaker in ('', subject, '院方'):
                    reply = '，随后' + speaker + '否认' + event + '的消息'
                    story = first + '，' + subject + '门口下雨了' + reply
                    _check_institution_claim(claim, story, tier, 'supported' if negative else 'refuted')
                    story = subject + '发布通告，' + other + '发布通告' + reply
                    if speaker == subject:
                        _check_institution_claim(claim, story, tier, 'supported' if negative else 'refuted')
                    else:
                        _check_institution_claim(claim, story, tier, 'insufficient', cited=False)
            for actor in (subject, other):
                for action in ('门口工作人员发布停诊通告', '大厅值班人员宣布停诊', '附近志愿者通报停诊',
                               '周边负责人表示停诊', '院内医生正式发布通知', '门口工作人员发布停诊消息'):
                    for speaker in ('', subject):
                        story = confirm + '，' + actor + action + '，随后' + speaker + '否认该消息'
                        _check_institution_claim(claim, story, tier, expected)
                alternative = '夜诊服务平台' if obj == '夜诊' else '夜诊'
                middle = subject + '确认' + prefix + '开通' + alternative
                for reference in ('前者', '后者'):
                    story = confirm + '，' + middle + '，' + actor + '门口工作人员发布停诊通告，' + reference + '消息不实'
                    _check_institution_claim(claim, story, tier, expected)
                story = confirm + '，' + actor + '门口工作人员正在等车，随后否认该消息'
                _check_institution_claim(claim, story, tier, 'supported' if negative else 'refuted')
                story = confirm + '，' + actor + '门口工作人员发布停诊通告。随后否认该消息'
                _check_institution_claim(claim, story, tier, expected)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('negative', [False, True])
def test_location_predicate_boundaries(tier, negative):
    subject = '清河医院'
    for prefix in ('计划', '已计划', '已经开始筹备', '已', '已经', ''):
        event = prefix + '开通夜诊'
        denial = ('没有' + prefix if prefix in ('计划', '已计划', '已经开始筹备') else '并未') + '开通夜诊'
        claim = subject + (denial if negative else event)
        confirm = subject + '再次确认' + event
        positive, denied = ('refuted', 'supported') if negative else ('supported', 'refuted')
        for gap in ('', '门口有一座开放式停车场', '大厅摆着开放式书架', '门口工作人员称重',
                    '附近有新设立的站点', '门口有发布会海报', '院内有一张确认单', '门口有个重启按钮'):
            middle = subject + gap + '，' if gap else ''
            for reply in ('随后否认该消息', '随后清河医院否认该消息', '随后院方否认该消息', '该消息不实'):
                _check_institution_claim(claim, confirm + '，' + middle + reply, tier, denied)
            pair = confirm + '，' + subject + '确认' + event + '服务平台，' + middle
            _check_institution_claim(claim, pair + '前者消息不实', tier, denied)
            _check_institution_claim(claim, pair + '后者消息不实', tier, positive)
        for action in ('工作人员称停诊', '有工作人员发布通告', '记者正式宣布停诊', '工作人员开放停车场',
                       '人员关闭入口', '工作人员正在通报停诊', '工作人员发布开放式停车场的通知',
                       '服务台发布通知', '读者宣布停诊', '工作人员正式发布通告',
                       '工作人员取消午诊', '工作人员辟谣停诊', '工作人员宣布不再开放停车场'):
            _check_institution_claim(claim, confirm + '，' + subject + '门口' + action + '，随后否认该消息',
                                     tier, positive)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('negative', [False, True])
def test_location_speech_modifiers(tier, negative):
    positive, denied = ('refuted', 'supported') if negative else ('supported', 'refuted')
    for prefix in ('计划', '已计划', '已经开始筹备', '已', '已经', ''):
        negation = '没有' + prefix if '计划' in prefix or '筹备' in prefix else '并未'
        claim = '清河医院' + (negation if negative else prefix) + '开通夜诊'
        confirm = '清河医院再次确认' + prefix + '开通夜诊'
        for actor in ('南山医院', '清河医院'):
            location = confirm + '，' + actor + '门口工作人员'
            for modifier in ('', '昨天', '今天', '昨日', '刚刚', '昨天已正式', '今天向记者',
                             '昨日向患者公开', '刚刚向媒体正式', '向记者', '对家属明确',
                             '今天向记者们', '昨天向患者和家属', '昨晚通过新闻媒体'):
                for action in ('发布停诊通告', '宣布停诊', '称假', '称重'):
                    expected = denied if action == '称重' else positive
                    for reply in ('随后否认该消息', '随后清河医院否认该消息', '该消息不实'):
                        _check_institution_claim(claim, location + modifier + action + '，' + reply, tier, expected)
            for action in ('昨天发布停诊消息', '昨天正式发布开放式停车场的通知', '向记者称真',
                           '今天对患者通报停诊', '昨日向媒体宣布取消午诊'):
                _check_institution_claim(claim, location + action + '，随后否认该消息', tier, positive)
            for description in ('今天称重', '昨天有一座开放式停车场', '昨日摆放了发布会海报'):
                _check_institution_claim(claim, location + description + '，随后否认该消息', tier, denied)
            _check_institution_claim(claim, location + '昨天发布停诊通告。随后否认该消息', tier, positive)
            pair = confirm + '，清河医院确认' + prefix + '开通夜诊服务平台，' + actor + '门口工作人员'
            for reply, expected in (('前者消息不实', denied), ('后者消息不实', positive)):
                _check_institution_claim(claim, pair + '昨天称重，' + reply, tier, expected)
                _check_institution_claim(claim, pair + '昨天向记者宣布停诊，' + reply, tier, positive)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('negative', [False, True])
def test_foreign_denial_after_location_status(tier, negative):
    positive, denied = ('refuted', 'supported') if negative else ('supported', 'refuted')
    for prefix in ('计划', '已计划', '已经开始筹备', '已', '已经', ''):
        negation = '没有' + prefix if '计划' in prefix or '筹备' in prefix else '并未'
        for obj in ('门诊', '门诊预约系统'):
            claim = '清河诊所' + (negation if negative else prefix) + '恢复' + obj
            event = prefix + '重启' + obj
            confirm = '清河诊所再次确认' + event
            for gap in ('', '，南山诊所门口有正常运行的设备', '，南山诊所门口有开放式停车场'):
                for reply in ('随后否认该消息', '随后清河诊所否认该消息'):
                    _check_institution_claim(claim, confirm + gap + '，' + reply, tier, denied)
                for target in ('', '南山诊所', '自身'):
                    for suffix in ('', '的消息', '的事实'):
                        reply = '随后南山诊所否认' + target + event + suffix
                        _check_institution_claim(claim, confirm + gap + '，' + reply, tier, positive)
                for speaker in ('清河诊所', '南山诊所'):
                    reply = '随后' + speaker + '否认清河诊所' + event + '的消息'
                    _check_institution_claim(claim, confirm + gap + '，' + reply, tier, 'conflicting')


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('negative', [False, True])
def test_standalone_announcement_before_report_denial(tier, negative):
    positive, denied = ('refuted', 'supported') if negative else ('supported', 'refuted')
    for prefix in ('计划', '已计划', '已经开始筹备', '已', '已经', ''):
        negation = '没有' + prefix if '计划' in prefix or '筹备' in prefix else '并未'
        event = prefix + '开通夜诊'
        claim = '清河医院' + (negation if negative else prefix) + '开通夜诊'
        confirm = '清河医院再次确认' + event
        for actor in ('清河医院', '南山医院'):
            status = actor + '门口有正常运行的设备'
            for action in ('工作人员发布停诊通告', '工作人员宣布停诊', '工作人员发布停诊消息',
                           '工作人员昨天向记者宣布停诊', '发布停诊通告', '记者转述停诊通知',
                           '工作人员取消午诊', '工作人员称假', '记者引述停诊通知', '停诊消息',
                           '工作人员宣布计划开通午诊', actor + '工作人员发布停诊通告'):
                for middle in (action, status + '，' + action, action + '，' + status,
                               status + '，天气转晴，' + action + '，工作人员称重'):
                    for reply in ('随后否认该消息', '随后清河医院否认该消息', '该消息不实', '随后否认停诊消息'):
                        _check_institution_claim(claim, confirm + '，' + middle + '，' + reply, tier, positive)
                _check_institution_claim(claim, confirm + '，' + status + '，' + action + '。随后否认该消息',
                                         tier, positive)
            for gap in ('工作人员称重', '天气转晴', '大厅摆着开放式书架', '有一张发布会海报'):
                _check_institution_claim(claim, confirm + '，' + status + '，' + gap + '，随后否认该消息', tier, denied)
            pair = confirm + '，清河医院确认' + event + '服务平台，' + status + '，'
            for reply, expected in (('前者消息不实', denied), ('后者消息不实', positive)):
                for gap in ('工作人员称重', '天气转晴', '门口有一张发布会海报'):
                    _check_institution_claim(claim, pair + gap + '，' + reply, tier, expected)
                _check_institution_claim(claim, pair + '工作人员发布停诊通告，' + reply, tier, positive)
            for target in ('清河医院' + event, event):
                reply = '随后清河医院否认' + target + '的消息'
                _check_institution_claim(claim, confirm + '，' + status + '，工作人员宣布停诊，' + reply,
                                         tier, 'conflicting')


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('negative', [False, True])
def test_direct_denial_preserves_confirmed_fact(tier, negative):
    for prefix in ('计划', '已计划', '已经开始筹备', '已', '已经', ''):
        negation = '没有' + prefix if '计划' in prefix or '筹备' in prefix else '并未'
        claim = '清河诊所' + (negation if negative else prefix) + '恢复门诊'
        event = prefix + '重启门诊'
        for gap in ('', '，南山诊所门口有正常运行的设备'):
            for suffix in ('', '的消息', '的事实', '这一事实'):
                text = '清河诊所再次确认' + event + gap + '，随后清河诊所否认' + event + suffix
                _check_institution_claim(claim, text, tier, 'conflicting')


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('negative', [False, True])
def test_compound_predicates_before_report_denial(tier, negative):
    positive, denied = ('refuted', 'supported') if negative else ('supported', 'refuted')
    for prefix in ('计划', '已计划', '已经开始筹备', '已', '已经', ''):
        negation = '没有' + prefix if '计划' in prefix or '筹备' in prefix else '并未'
        event = prefix + '开通夜诊'
        claim = '清河医院' + (negation if negative else prefix) + '开通夜诊'
        confirm = '清河医院再次确认' + event
        pair = confirm + '，清河医院确认' + event + '服务平台'
        for actor in ('', '工作人员', '记者昨天', '南山医院门口工作人员', '清河医院大厅医生今天'):
            descriptions = ('称重', '称重后离开', '称重完毕', '称重后收起电子秤', '称量结束', '称赞后离开',
                            '称重并登记', '称重完成后离开')
            announcements = ('称假', '称停诊', '称重启午诊', '称重症患者已出院', '称重后发布通知',
                             '称重完毕后宣布停诊', '称量后向记者通报停诊', '称重并称假')
            for action in descriptions + announcements:
                speech = action in announcements
                middle = '，' + actor + action
                for reply in ('随后否认该消息', '随后清河医院否认该消息', '该消息不实'):
                    _check_institution_claim(claim, confirm + middle + '，' + reply, tier, positive if speech else denied)
                _check_institution_claim(claim, pair + middle + '，前者消息不实', tier, positive if speech else denied)
                _check_institution_claim(claim, pair + middle + '，后者消息不实', tier, positive)
                _check_institution_claim(claim, confirm + middle + '。随后否认该消息', tier, positive)
                _check_institution_claim(claim, confirm + middle + '，随后清河医院否认' + event + '的消息',
                                         tier, 'conflicting')


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('negative', [False, True])
def test_quoted_event_before_named_denial(tier, negative):
    positive, denied = ('refuted', 'supported') if negative else ('supported', 'refuted')
    for prefix in ('计划', '已计划', '已经开始筹备', '已', '已经', ''):
        negation = '没有' + prefix if '计划' in prefix or '筹备' in prefix else '并未'
        event = prefix + '开通夜诊'
        claim = '清河医院' + (negation if negative else prefix) + '开通夜诊'
        confirm = '清河医院再次确认' + event
        for quote in ('工作人员转述', '记者引述', '工作人员昨天向记者引用', '转发'):
            for suffix in ('', '的消息', '的报道'):
                for target, expected in ((event, denied), (event + '服务平台', positive),
                                         ('南山医院' + event, positive), ('清河医院' + event, positive)):
                    text = confirm + '，' + quote + target + suffix
                    _check_institution_claim(claim, text + '，随后清河医院否认该消息', tier, expected)
                    _check_institution_claim(claim, text + '，随后南山医院否认该消息', tier, positive)
                    _check_institution_claim(claim, text + '，随后清河医院否认' + event + '的消息', tier, 'conflicting')


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('negative', [False, True])
def test_quoted_proposition_polarity_before_denial(tier, negative):
    positive, denied = ('refuted', 'supported') if negative else ('supported', 'refuted')
    for prefix in ('计划', '已计划', '已经开始筹备', '已', '已经', ''):
        planned = '计划' in prefix or '筹备' in prefix
        event = prefix + '开通夜诊'
        claim = '清河医院' + (('没有' + prefix if planned else '并未') if negative else prefix) + '开通夜诊'
        confirm = '清河医院再次确认' + event
        for quote in ('工作人员转述', '记者昨天向媒体引用', '引述', '工作人员称重后记者转述'):
            for suffix in ('', '的消息', '的报道', '的说法', '的事实'):
                for marker in ('', '未', '并未', '没有'):
                    target = marker + (event if planned or not marker else '开通夜诊')
                    text = confirm + '，' + quote + target + suffix
                    _check_institution_claim(claim, text + '，随后清河医院否认该消息', tier, positive if marker else denied)
                    _check_institution_claim(claim, text + '，随后南山医院否认该消息', tier, positive)
                    if suffix in ('的消息', '的报道'):
                        _check_institution_claim(claim, text + '，随后清河医院否认' + target + suffix,
                                                 tier, positive if marker else 'conflicting')
                for target in ('南山医院' + event, event + '服务平台'):
                    _check_institution_claim(claim, confirm + '，' + quote + target + suffix + '，随后清河医院否认该消息',
                                             tier, positive)
            if planned:
                for target in ('未开通夜诊', '并未开通夜诊', '没有开通夜诊'):
                    text = confirm + '，' + quote + target + '的消息，随后清河医院否认' + target + '的消息'
                    _check_institution_claim(claim, text, tier, positive)


@pytest.mark.parametrize('tier', ['S', 'A', 'B', 'C'])
@pytest.mark.parametrize('negative', [False, True])
def test_speaker_switch_after_compound_action(tier, negative):
    positive, denied = ('refuted', 'supported') if negative else ('supported', 'refuted')
    for prefix in ('计划', '已计划', '已经开始筹备', '已', '已经', ''):
        negation = '没有' + prefix if '计划' in prefix or '筹备' in prefix else '并未'
        event = prefix + '开通夜诊'
        claim = '清河医院' + (negation if negative else prefix) + '开通夜诊'
        confirm = '清河医院再次确认' + event
        pair = confirm + '，清河医院确认' + event + '服务平台'
        for actor in ('工作人员', '', '南山医院门口工作人员', '清河医院大厅医生昨天'):
            for action in ('称重后记者宣布停诊', '称重后宣布停诊', '称重后记者离开', '称重后记者称假',
                           '称重完毕后医生昨天向患者宣布停诊', '称量后员工向记者通报停诊',
                           '称重后记者称重后医生宣布停诊', '称重后记者称重后离开', '称重后记者称重完毕',
                           '称重后记者向媒体发布通知', '称重后记者称重症患者已出院', '称重后记者称重启午诊',
                           '称重后记者昨日向患者和媒体通报停诊', '称重后记者和医生共同宣布停诊'):
                expected = denied if action.endswith(('离开', '完毕')) else positive
                middle = '，' + actor + action
                for reply in ('随后否认该消息', '随后清河医院否认该消息', '该消息不实'):
                    _check_institution_claim(claim, confirm + middle + '，' + reply, tier, expected)
                _check_institution_claim(claim, pair + middle + '，前者消息不实', tier, expected)
                _check_institution_claim(claim, pair + middle + '，后者消息不实', tier, positive)
                _check_institution_claim(claim, confirm + middle + '。随后否认该消息', tier, positive)
                _check_institution_claim(claim, confirm + middle + '，随后清河医院否认' + event + '的消息',
                                         tier, 'conflicting')


def _check_institution_claim(claim, snippet, tier, expected, *, cited=True):
    row = dict(url='https://example.org/1', source_tier=tier, title='公告', source_name='公开报道',
               published_at='2026-01-02', result_id='r1', snippet=snippet)
    snapshot = SimpleNamespace(raw_input=claim, expected_claims=[dict(claim=claim)], retrieval_results=[row])
    if tier in ('B', 'C') or expected == 'insufficient':
        expected = 'conflicting' if expected == 'conflicting' else 'insufficient'
        confidence = 'low'
    else:
        confidence = 'high' if tier == 'S' and expected != 'conflicting' else 'medium'
    citations = [(row['url'], tier, snippet)] if cited else []
    for actual in _direct_and_replay(snapshot):
        assert (actual['verdict'], actual['confidence']) == (expected, confidence)
        assert [(e['url'], e['source_tier'], e['snippet']) for e in actual['evidence']] == citations


def _check_institution_reply(snippet, expected):
    claim = snippet.split('，', 1)[0].split('。', 1)[0]
    row = dict(url='https://example.org/1', source_tier='A', title='公告', source_name='公开报道',
               published_at='2026-01-02', result_id='r1', snippet=snippet)
    snapshot = SimpleNamespace(raw_input=claim, expected_claims=[dict(claim=claim)], retrieval_results=[row])
    for actual in _direct_and_replay(snapshot):
        assert (actual['verdict'], actual['confidence']) == (expected, 'medium')
        assert [item['snippet'] for item in actual['evidence']] == [snippet]


def _direct_and_replay(snapshot):
    claim = snapshot.raw_input
    bundle = bundle_from_snapshot(snapshot)
    items = [item.to_evidence(relevance_reason='原文') for item in bundle.canonical_results]
    result = VerdictEngine().evaluate(
        request=AnalyzeRequest(raw_input=claim, mock_evidence=items),
        event=NormalizedEvent(raw_input=claim, summary=claim, input_type='text_news'),
        claims=[ClaimItem(claim=claim, claim_type='fact')],
    )[0][0]
    return result.model_dump(), _replay_one(snapshot)[0]


def _check_citations(sources, verdict, confidence, cited, claim, denial):
    rows = [dict(url=f'https://example.org/{number}', source_tier=tier, title='公告',
                 source_name='公开报道', published_at='2026-01-02', result_id=f'r{index}',
                 snippet=claim if positive else denial)
            for index, (number, tier, positive) in enumerate(sources)]
    for order in permutations(rows):
        snapshot = SimpleNamespace(raw_input=claim, expected_claims=[dict(claim=claim)], retrieval_results=order)
        for actual in _direct_and_replay(snapshot):
            assert (actual['verdict'], actual['confidence']) == (verdict, confidence)
            assert [(e['url'], e['source_tier']) for e in actual['evidence']] == [
                (f'https://example.org/{number}', tier) for number, tier in cited
            ]
            for entry in actual['evidence']:
                assert any(all(entry[key] == row[key] for key in ('url', 'source_tier', 'snippet')) for row in rows)
            if verdict == 'conflicting' and len(cited) == 2:
                assert {e['snippet'] for e in actual['evidence']} == {denial, claim}


@pytest.fixture(scope="module")
def snapshots():
    if not SEED_DIR.exists():
        pytest.skip(f"seed dir missing: {SEED_DIR}")
    loaded = iter_snapshots(SEED_DIR)
    if not loaded:
        pytest.skip("no snapshots found in seed dir")
    return loaded


@pytest.fixture(scope="module")
def cfever_snapshots():
    loaded = iter_snapshots(CFEVER_CURATED_DIR)
    if not loaded:
        pytest.skip("no curated CFEVER snapshots found")
    return loaded


@pytest.fixture(scope="module")
def covid19_health_rumor_snapshots():
    loaded = iter_snapshots(COVID19_HEALTH_RUMOR_CURATED_DIR)
    if not loaded:
        pytest.skip("no curated COVID-19 health-rumor snapshots found")
    return loaded


def test_seed_snapshots_load(snapshots):
    """Sanity: the corpus loads and covers multiple verdict types."""
    assert len(snapshots) >= 8
    assert all(snapshot.metadata.get("provenance") == "synthetic" for snapshot in snapshots)
    verdicts = {c["verdict"] for s in snapshots for c in s.expected_claims}
    assert {"supported", "refuted", "conflicting", "insufficient"} <= verdicts
    categories = {
        category
        for snapshot in snapshots
        for category in snapshot.metadata.get("categories", [])
    }
    assert {
        "time_sensitive",
        "stale_news",
        "subject_mismatch",
        "conflicting_sources",
        "dateless_evidence",
        "source_independence",
        "insufficient_evidence",
    } <= categories


def test_curated_cfever_snapshots_are_traceable_and_balanced(cfever_snapshots):
    assert len(cfever_snapshots) == 24
    verdicts = [snapshot.expected_claims[0]["verdict"] for snapshot in cfever_snapshots]
    assert {verdict: verdicts.count(verdict) for verdict in set(verdicts)} == {
        "supported": 8,
        "refuted": 8,
        "insufficient": 8,
    }
    for snapshot in cfever_snapshots:
        assert snapshot.metadata["provenance"] == "public_dataset"
        assert snapshot.metadata["source_revision"]
        assert snapshot.metadata["dataset_license"] == "Apache-2.0"
        assert snapshot.metadata["text_variant"] == "zh-Hans"
        assert snapshot.metadata["annotation_source"] == "upstream_label"
        assert snapshot.metadata["source_verified"] is True
        assert snapshot.metadata["original_claim"]
        assert len(snapshot.metadata["source_file_sha256"]) == 64
        assert snapshot.metadata["source_record_line"] > 0
        assert snapshot.expected_claims[0]["evaluation"]["score_confidence"] is False
        assert all(".example" not in result["url"] for result in snapshot.retrieval_results)
        texts = [snapshot.raw_input]
        for result in snapshot.retrieval_results:
            texts.extend([result["title"], result["source_name"], result["snippet"]])
        for claim in snapshot.expected_claims:
            texts.append(claim["claim"])
            texts.extend(evidence["title"] for evidence in claim["evidence"])
        assert all(to_simplified(text) == text for text in texts)


def test_curated_cfever_replay_meets_initial_baseline(cfever_snapshots):
    development = [snapshot for snapshot in cfever_snapshots if snapshot.metadata["evaluation_split"] == "development"]
    actuals = [_replay_one(snapshot) for snapshot in development]
    report = evaluate_batch(development, actuals)

    assert report.total_claims == 12
    assert report.evidence_accuracy == 1.0
    assert report.fever_score >= 1 / 3


def test_curated_covid19_health_rumors_are_traceable_simplified_chinese(
    covid19_health_rumor_snapshots,
):
    assert len(covid19_health_rumor_snapshots) == 8
    assert {
        snapshot.expected_claims[0]["verdict"]
        for snapshot in covid19_health_rumor_snapshots
    } == {"refuted", "insufficient"}
    for snapshot in covid19_health_rumor_snapshots:
        assert snapshot.metadata["provenance"] == "public_dataset"
        assert snapshot.metadata["source_revision"]
        assert snapshot.metadata["dataset_license"] == "MIT"
        assert snapshot.metadata["evidence_license"].startswith("third-party source terms")
        assert snapshot.metadata["annotation_source"] == "project_review"
        assert snapshot.metadata["original_label_field"] == "rumor_type"
        assert snapshot.metadata["original_label"] == snapshot.metadata["original_source_record"]["rumor_type"]
        assert snapshot.metadata["original_claim"] == snapshot.metadata["original_source_record"]["article_title"]
        assert snapshot.metadata["annotation_rationale"]
        assert snapshot.metadata["claim_transformation"]
        assert snapshot.metadata["evidence_transformation"]
        assert len(snapshot.metadata["source_file_sha256"]) == 64
        assert snapshot.expected_claims[0]["evaluation"]["score_confidence"] is False
        assert snapshot.metadata["text_variant"] == "zh-Hans"
        assert len(snapshot.expected_claims) == 1
        assert len(snapshot.retrieval_results) == 1
        result = snapshot.retrieval_results[0]
        assert result["url"].startswith("https://")
        texts = [
            snapshot.raw_input,
            result["title"],
            result["source_name"],
            result["snippet"],
            snapshot.expected_claims[0]["claim"],
        ]
        assert all(to_simplified(text) == text for text in texts)


def test_curated_covid19_health_rumor_replay_meets_initial_baseline(
    covid19_health_rumor_snapshots,
):
    actuals = [_replay_one(snapshot) for snapshot in covid19_health_rumor_snapshots]
    report = evaluate_batch(covid19_health_rumor_snapshots, actuals)

    assert report.total_claims == 8
    assert report.evidence_accuracy == 1.0
    assert report.fever_score >= 0.125


def test_source_tier_diagnostics_match_curated_claims_and_exclude_other_failures(
    snapshots, cfever_snapshots, covid19_health_rumor_snapshots,
):
    cases = [
        *snapshots, *iter_snapshots(HARD_DIR), *iter_snapshots(CONTEXT_CHALLENGE_DIR),
        *cfever_snapshots, *covid19_health_rumor_snapshots,
    ]
    report = evaluate_batch(cases, [_replay_one(case) for case in cases])
    diagnostic = "source_tier_limited_insufficient"
    marked = {case["case_id"] for case in report.per_case if diagnostic in case["diagnostics"]}
    for corpus, count in [(cfever_snapshots, 16), (covid19_health_rumor_snapshots, 7)]:
        expected = {case.case_id for case in corpus if case.expected_claims[0]["verdict"] != "insufficient"}
        assert len(expected) == count
        assert marked.intersection(case.case_id for case in corpus) == expected
    assert len(marked) == report.source_tier_limited_insufficient_count == 23
    for case in report.per_case:
        assert diagnostic not in case["failure_reasons"]
        assert diagnostic not in case["scoring_failure_reasons"]
        if case["case_id"] in marked:
            assert "wrong_label" in case["scoring_failure_reasons"]
    assert report.total_claims == 56
    assert report.label_accuracy == report.fever_score == 33 / 56
    assert report.evidence_accuracy == 1.0
    assert report.confidence_scored_claims == 24
    assert report.confidence_accuracy == 24 / 24


def test_behavior_fixtures_are_explicitly_marked_synthetic(snapshots):
    hard_snapshots = iter_snapshots(HARD_DIR)
    assert len(hard_snapshots) == 8
    for snapshot in [*snapshots, *hard_snapshots]:
        assert snapshot.metadata["provenance"] == "synthetic"
        assert snapshot.metadata["fixture_purpose"].endswith("regression")


def test_public_development_and_holdout_use_disjoint_topics(cfever_snapshots):
    groups = {}
    for partition in ("development", "holdout"):
        selected = [snapshot for snapshot in cfever_snapshots if snapshot.metadata["evaluation_split"] == partition]
        assert len(selected) == 12
        assert Counter(snapshot.expected_claims[0]["verdict"] for snapshot in selected) == {
            "supported": 4, "refuted": 4, "insufficient": 4,
        }
        groups[partition] = {snapshot.metadata["topic_group"] for snapshot in selected}
        assert len(groups[partition]) == 4
    assert groups["development"].isdisjoint(groups["holdout"])


def test_health_source_repairs_preserve_scope_and_historical_uncertainty(covid19_health_rumor_snapshots):
    by_id = {str(snapshot.metadata["source_case_id"]): snapshot for snapshot in covid19_health_rumor_snapshots}
    assert by_id["80840"].metadata["original_label"] == "dread"
    assert by_id["81017"].metadata["original_label"] == "wish"
    pending = by_id["80840"].expected_claims[0]
    assert pending["verdict"] == "insufficient"
    assert pending["evidence"][0]["url"] == by_id["80840"].retrieval_results[0]["url"]
    alcohol = by_id["80401"]
    assert "对细菌消毒时" in alcohol.raw_input
    assert "效果不如75%" in alcohol.retrieval_results[0]["snippet"]
    assert "……" not in alcohol.retrieval_results[0]["snippet"]
    assert alcohol.metadata["snapshot_kind"] == "live_page_with_declared_historical_dates"
    assert datetime.fromisoformat(alcohol.recorded_at.replace("Z", "+00:00")) >= datetime.fromisoformat(
        alcohol.metadata["source_updated_at"].replace("Z", "+00:00"),
    )


def test_conflict_fixture_requires_both_sources_and_reposts_share_one_origin():
    quantity = next(snapshot for snapshot in iter_snapshots(HARD_DIR) if snapshot.case_id.startswith("hard_005"))
    expected = quantity.expected_claims[0]
    urls = {evidence["url"] for evidence in expected["evidence"]}
    assert len(urls) == 2
    for url in urls:
        assert not fever_score_claim(
            expected_verdict="conflicting", actual_verdict="conflicting",
            expected_evidence_urls=urls, actual_evidence_urls={url},
        ).fever_pass
    reposts = next(snapshot for snapshot in iter_snapshots(SEED_DIR) if snapshot.case_id.startswith("seed_016"))
    official = {result["origin_id"] for result in reposts.retrieval_results if result["source_tier"] in {"A", "S"}}
    assert len(official) == 1
    assert reposts.expected_claims[0]["evaluation"]["min_independent_sources"] == len(official)


@pytest.fixture
def injury_totals():
    return next(snapshot for snapshot in iter_snapshots(CONTEXT_CHALLENGE_DIR)
                if snapshot.case_id == "context_007_same_scope_quantity")


def assert_injury_verdict(snapshot, rows, verdict, confidence, cited, *, claim=None):
    claim = claim or snapshot.raw_input
    expected = dict(snapshot.expected_claims[0], claim=claim)
    event = NormalizedEvent(title=claim, summary=claim, raw_input=claim, input_type="text_news")
    for items in (rows, rows[::-1]) if len(rows) > 1 else (rows,):
        replay = _replay_one(replace(snapshot, raw_input=claim, expected_claims=[expected], retrieval_results=items))[0]
        request = AnalyzeRequest(raw_input=claim, input_type="text_news",
                                 mock_evidence=[dict(row, relevance_reason="事故通报") for row in items])
        mock = VerdictEngine().evaluate(request=request, event=event, claims=[ClaimItem(claim=claim, claim_type="fact")])[0][0]
        for result in (replay, mock.model_dump()):
            assert (result["verdict"], result["confidence"]) == (verdict, confidence)
            assert sorted(item["url"] for item in result["evidence"]) == sorted(row["url"] for row in cited)


def test_dated_injury_totals_keep_both_sources(injury_totals):
    rows = injury_totals.retrieval_results
    assert_injury_verdict(injury_totals, rows, "conflicting", "medium", rows)


@pytest.mark.parametrize("denial", [False, True])
@pytest.mark.parametrize("relation", ["origin", "url", "publisher", "repost", "weak"])
def test_injury_conflict_needs_two_independent_high_trust_reports(injury_totals, denial, relation):
    first, second = injury_totals.retrieval_results
    if denial:
        second = dict(second, snippet=first["snippet"].replace("为5人", "并非5人"))
    if relation == "origin":
        second = dict(second, origin_id=first["origin_id"])
    elif relation == "url":
        second = dict(second, url=first["url"])
    elif relation == "publisher":
        first = dict(first, origin_id="")
        second = dict(second, origin_id="", source_name=first["source_name"])
    elif relation == "repost":
        second = dict(second, snippet="转引清港应急部门通报。" + second["snippet"])
    else:
        second = dict(second, source_tier="C")
        assert_injury_verdict(injury_totals, [first, second], "supported", "high", [first])
        return
    for rows in ([first, second], [second, first]):
        result = _replay_one(replace(injury_totals, retrieval_results=rows))[0]
        assert (result["verdict"], result["confidence"]) == ("insufficient", "low")
        assert not result["evidence"]


@pytest.mark.parametrize("incident", ["事故截至", "事故中截至"])
@pytest.mark.parametrize("denial", [False, True])
def test_injury_conflict_checks_every_summary_at_selected_urls(injury_totals, incident, denial):
    first, second = injury_totals.retrieval_results
    claim = injury_totals.raw_input.replace("事故截至", incident)
    if denial:
        second = dict(second, snippet=first["snippet"].replace("为5人", "并非5人"))
    collision = dict(first, result_id="collision", snippet=first["snippet"].replace("5人", "4人"))
    unrelated = dict(collision, title="白港天气", snippet="白港明天晴。", source_name="气象台", source_tier="C")
    for third in (collision, unrelated):
        assert_injury_verdict(injury_totals, [first, second, third], "insufficient", "low", [], claim=claim)
    copy = dict(second, result_id="copy", url=first["url"])
    assert_injury_verdict(injury_totals, [first, second, copy], "conflicting", "medium", [first, second], claim=claim)
    withdrawn = dict(second, snippet=second["snippet"] + "上述总人数已撤回。")
    assert_injury_verdict(injury_totals, [first, withdrawn], "supported", "high", [first], claim=claim)
    assert_injury_verdict(injury_totals, [first], "supported", "high", [first], claim=claim)
    verdict, confidence = ("refuted", "high") if denial else ("insufficient", "low")
    assert_injury_verdict(injury_totals, [second], verdict, confidence, [second], claim=claim)


def test_injury_conflict_rejects_unverified_replay_origins(injury_totals):
    first, second = injury_totals.retrieval_results
    for rows in ([first, dict(second, origin_id="")], [dict(first, origin_id=""), dict(second, origin_id="")]):
        for items in (rows, rows[::-1]):
            result = _replay_one(replace(injury_totals, retrieval_results=items))[0]
            assert (result["verdict"], result["confidence"]) == ("insufficient", "low")
            assert not result["evidence"]


def test_injury_conflict_checks_selected_origins_not_bundle_count(injury_totals):
    first, second = injury_totals.retrieval_results
    repeated = dict(second, origin_id=first["origin_id"], result_id="repeat", url="https://another.example/count")
    unrelated = dict(second, result_id="other", snippet=second["snippet"].replace("18时", "17时"))
    snapshot = replace(injury_totals, retrieval_results=[first, repeated, unrelated])
    bundle = bundle_from_snapshot(snapshot)
    assert bundle.independent_high_trust_source_count == 2
    assert _replay_one(snapshot)[0]["verdict"] == "insufficient"
    for rows in ([first, repeated, second], [second, repeated, first]):
        result = _replay_one(replace(snapshot, retrieval_results=rows))[0]
        assert result["verdict"] == "conflicting"
        assert {item["url"] for item in result["evidence"]} == {first["url"], second["url"]}


@pytest.mark.parametrize("cutoff", ["", "2026年8月5日", "18时"])
def test_injury_conflict_needs_complete_cutoff(injury_totals, cutoff):
    stamp = "2026年8月5日18时"
    claim = injury_totals.raw_input.replace("截至" + stamp, "截至" + cutoff if cutoff else "中")
    rows = [dict(row, snippet=row["snippet"].replace(stamp, cutoff)) for row in injury_totals.retrieval_results]
    for items in (rows, rows[::-1]):
        result = _replay_one(replace(injury_totals, retrieval_results=items,
                                     expected_claims=[dict(injury_totals.expected_claims[0], claim=claim)]))[0]
        assert (result["verdict"], result["confidence"]) == ("insufficient", "low")


def test_undated_injury_claim_explains_only_aligned_reports(injury_totals):
    first, second = injury_totals.retrieval_results
    claim = "清港码头事故中共有5人受伤"
    assert_injury_verdict(injury_totals, [first, second], "insufficient", "low", [first, second], claim=claim)
    snapshot = replace(injury_totals, expected_claims=[dict(injury_totals.expected_claims[0], claim=claim)])
    notes = _replay_one(snapshot)[0]["notes"]
    assert "2026年08月05日18时" in notes and "声明未给出截止时间" in notes
    for changed in ("17时", "", "18时，白港事故已结案", "18时，清港码头事故受伤总人数已撤回"):
        report = dict(second, snippet=second["snippet"].replace("18时", changed))
        assert_injury_verdict(injury_totals, [first, report], "insufficient", "low", [], claim=claim)
    withdrawn = dict(second, snippet=second["snippet"] + "上述总人数已撤回。")
    assert_injury_verdict(injury_totals, [first, withdrawn], "insufficient", "low", [], claim=claim)


def test_injury_total_incident_suffix_and_publication_time(injury_totals):
    first, second = injury_totals.retrieval_results
    claim = injury_totals.raw_input.replace("事故截至", "事故中截至")
    assert_injury_verdict(injury_totals, [first, second], "conflicting", "medium", [first, second], claim=claim)
    published = dict(second, snippet="清港码头事故通报发布于2026年8月5日18时受伤总人数为3人，包括全部轻微伤人员。")
    assert_injury_verdict(injury_totals, [first, published], "supported", "high", [first])


@pytest.mark.parametrize("count_title", [True, False])
@pytest.mark.parametrize("scope", [
    "不含轻微伤", "仅统计重伤者", "仅统计送医人员", "统计范围未说明", "包含轻微伤，但不含轻微伤",
])
def test_dated_injury_totals_require_same_population(injury_totals, count_title, scope):
    first, second = injury_totals.retrieval_results
    changed = dict(second, snippet=second["snippet"].replace("包括全部轻微伤人员", scope))
    if not count_title:
        changed["title"] = "事故通报"
    assert_injury_verdict(injury_totals, [first, changed], "supported", "high", [first])


@pytest.mark.parametrize("tail", [
    "", "。包括全部轻微伤人员", "，另一事故包括全部轻微伤人员",
    "，另有2人留观，包括全部轻微伤人员", "，包含轻微伤，但仅统计送医人员",
])
def test_injury_scope_must_belong_to_the_count(injury_totals, tail):
    first, second = injury_totals.retrieval_results
    changed = dict(second, title=injury_totals.raw_input.replace("5人", "3人") + "，包含轻微伤",
                   snippet=second["snippet"].split("，包括")[0] + tail + "。")
    assert_injury_verdict(injury_totals, [first, changed], "supported", "high", [first])


@pytest.mark.parametrize("cutoff", ["截至2026年8月5日17时，", "截至2026年8月6日18时，", ""])
def test_injury_totals_require_same_cutoff(injury_totals, cutoff):
    first, second = injury_totals.retrieval_results
    changed = dict(second, snippet=cutoff + second["snippet"].split("，", 1)[1])
    assert_injury_verdict(injury_totals, [first, changed], "supported", "high", [first])


def test_injury_claim_excluding_minor_injuries_cannot_use_inclusive_totals(injury_totals):
    claim = injury_totals.raw_input + "，不含轻微伤"
    expected = dict(injury_totals.expected_claims[0], claim=claim)
    result = _replay_one(replace(injury_totals, raw_input=claim, expected_claims=[expected]))[0]
    assert result["verdict"] == "insufficient"


def test_injury_totals_need_a_matching_side(injury_totals):
    first, second = injury_totals.retrieval_results
    changed = dict(first, snippet=first["snippet"].replace("包括全部轻微伤人员", "仅统计送医人员"))
    result = _replay_one(replace(injury_totals, retrieval_results=[changed, second]))[0]
    assert result["verdict"] == "insufficient"


def test_injury_totals_distinguish_treatment_outcome_from_population(injury_totals):
    rows = [dict(row, snippet=row["snippet"].replace("包括全部轻微伤人员", "均已送医，统计包含轻微伤"))
            for row in injury_totals.retrieval_results]
    result = _replay_one(replace(injury_totals, retrieval_results=rows))[0]
    assert result["verdict"] == "conflicting"


@pytest.mark.parametrize("suffix", ["其中重伤2人。", "其中轻微伤2人。", "3人已经出院。"])
def test_injury_subtotals_preserve_corrections(injury_totals, suffix):
    first, second = injury_totals.retrieval_results
    correction = dict(second, snippet=second["snippet"].replace("为3人", "实际为3人") + suffix)
    assert_injury_verdict(injury_totals, [first, correction], "refuted", "high", [correction])
    assert_injury_verdict(injury_totals, [correction], "refuted", "high", [correction])


@pytest.mark.parametrize("original", ["，包括全部轻微伤人员。", "的说法不实，"])
def test_injury_correction_supersedes_quoted_total(injury_totals, original):
    first, second = injury_totals.retrieval_results
    old = first["snippet"].split("，包括")[0] + original
    correction = dict(second, snippet=old + second["snippet"].replace("为3人", "更正为3人"))
    assert_injury_verdict(injury_totals, [first, correction], "refuted", "high", [correction])
    assert_injury_verdict(injury_totals, [correction], "refuted", "high", [correction])


@pytest.mark.parametrize("tail", ["。", "，包括全部轻微伤人员。其中轻微伤2人。", "，包含轻微伤，均已送医。"])
def test_single_injury_total_supports_claim(injury_totals, tail):
    first = injury_totals.retrieval_results[0]
    support = dict(first, snippet=first["snippet"].split("，包括")[0] + tail)
    assert_injury_verdict(injury_totals, [support], "supported", "high", [support])


@pytest.mark.parametrize("text", ["并非5人，统计包含轻微伤人员", "不是5人，包含轻微伤", "为5人的消息不实", "为5人的说法不实"])
def test_injury_total_explicit_denials(injury_totals, text):
    first, second = injury_totals.retrieval_results
    denial = dict(second, title=injury_totals.raw_input + "的说法不实",
                  snippet=first["snippet"].split("为5人")[0] + text + "。")
    assert_injury_verdict(injury_totals, [denial], "refuted", "high", [denial])
    assert_injury_verdict(injury_totals, [first, denial], "conflicting", "medium", [first, denial])


@pytest.mark.parametrize("scope", ["不含轻微伤", "仅统计轻微伤人员", "仅统计重伤者", "仅统计送医人员"])
def test_explicitly_restricted_injury_totals(injury_totals, scope):
    claim = injury_totals.raw_input + "，" + scope
    rows = [dict(row, snippet=row["snippet"].replace("包括全部轻微伤人员", scope))
            for row in injury_totals.retrieval_results]
    assert_injury_verdict(injury_totals, rows[:1], "supported", "high", rows[:1], claim=claim)
    assert_injury_verdict(injury_totals, rows, "conflicting", "medium", rows, claim=claim)


def test_unaligned_injury_sources_cannot_raise_confidence_or_displace_support(injury_totals):
    first, second = injury_totals.retrieval_results
    hospital = dict(second, snippet=second["snippet"].replace("包括全部轻微伤人员", "仅统计送医人员"))
    earlier = dict(second, url="https://earlier.example/notice", result_id="earlier",
                   snippet=second["snippet"].replace("18时", "17时"))
    low = dict(first, source_tier="C")
    for noise in (hospital, earlier):
        assert_injury_verdict(injury_totals, [noise, low], "insufficient", "low", [low])
    assert_injury_verdict(injury_totals, [hospital, earlier, first], "supported", "high", [first])


@pytest.mark.parametrize("tail", ["上述数字不实。", "但仅统计送医人员。", "此次统计不含轻微伤。"])
def test_injury_total_does_not_ignore_immediate_qualification(injury_totals, tail):
    first, second = injury_totals.retrieval_results
    changed = dict(second, snippet=second["snippet"] + tail)
    assert_injury_verdict(injury_totals, [first, changed], "supported", "high", [first])


def test_injury_total_does_not_borrow_another_incidents_cutoff(injury_totals):
    first, second = injury_totals.retrieval_results
    changed = dict(second, snippet=second["snippet"].replace("18时，", "18时，白港事故已结案，"))
    assert_injury_verdict(injury_totals, [first, changed], "supported", "high", [first])


def test_injury_total_denial_in_next_sentence(injury_totals):
    first = injury_totals.retrieval_results[0]
    denial = dict(first, snippet=first["snippet"] + "这一数字不实。")
    assert_injury_verdict(injury_totals, [denial], "refuted", "high", [denial])


@pytest.mark.parametrize("suffix", ["的说法不实", "的消息不实", "，包括全部轻微伤人员的说法不实"])
def test_injury_denial_claim_preserves_polarity(injury_totals, suffix):
    first, second = injury_totals.retrieval_results
    claim = injury_totals.raw_input + suffix
    denial = dict(second, snippet=first["snippet"].split("，包括")[0] + suffix + "。")
    assert_injury_verdict(injury_totals, [first], "refuted", "high", [first], claim=claim)
    assert_injury_verdict(injury_totals, [denial], "supported", "high", [denial], claim=claim)
    assert_injury_verdict(injury_totals, [first, denial], "conflicting", "medium", [first, denial], claim=claim)
    correction = dict(second, snippet=second["snippet"].replace("为3人", "更正为3人"))
    assert_injury_verdict(injury_totals, [first, correction], "supported", "high", [correction], claim=claim)


@pytest.mark.parametrize(("body", "append_total"), [
    ("并非5人，包含轻微伤。", True),
    ("为5人的说法不实。", True),
    ("为5人的说法不实，实际受伤总人数为3人。", False),
])
def test_injury_denial_survives_another_count_in_same_source(injury_totals, body, append_total):
    first, second = injury_totals.retrieval_results
    text = first["snippet"].split("为5人")[0] + body
    if append_total:
        text += second["snippet"]
    denial = dict(second, snippet=text)
    assert_injury_verdict(injury_totals, [denial], "refuted", "high", [denial])
    assert_injury_verdict(injury_totals, [first, denial], "conflicting", "medium", [first, denial])


@pytest.mark.parametrize("separator", ["；", ";"])
def test_injury_scope_before_semicolon_survives_subtotal(injury_totals, separator):
    first, second = injury_totals.retrieval_results
    changed = dict(first, snippet=first["snippet"].rstrip("。") + separator + "其中重伤2人。")
    assert_injury_verdict(injury_totals, [changed, second], "conflicting", "medium", [changed, second])


def test_injury_cutoff_after_another_incident_binds_to_current_total(injury_totals):
    first, second = injury_totals.retrieval_results
    changed = dict(first, snippet="白港事故已结案，" + first["snippet"])
    assert_injury_verdict(injury_totals, [changed], "supported", "high", [changed])
    assert_injury_verdict(injury_totals, [changed, second], "conflicting", "medium", [changed, second])


def test_injury_conflict_prefers_stronger_aligned_source_in_both_orders(injury_totals):
    first, second = injury_totals.retrieval_results
    weak = dict(second, source_tier="C", result_id="weak", url="https://weak.example/notice")
    assert_injury_verdict(injury_totals, [first, weak, second], "conflicting", "medium", [first, second])


@pytest.mark.parametrize("prefix", [
    "白港事故已于2026年8月5日18时结案，", "白港事故截至2026年8月5日18时已结案，",
    "白港事故通报发布于2026年8月5日18时，", "发布时间为2026年8月5日18时，",
])
def test_injury_total_cannot_borrow_closure_or_publication_time(injury_totals, prefix):
    first, second = injury_totals.retrieval_results
    changed = dict(first, snippet=prefix + first["snippet"].split("，", 1)[1])
    assert_injury_verdict(injury_totals, [changed], "insufficient", "low", [])
    assert_injury_verdict(injury_totals, [changed, second], "insufficient", "low", [second])
    dated = dict(first, snippet=prefix + first["snippet"])
    assert_injury_verdict(injury_totals, [dated, second], "conflicting", "medium", [dated, second])


@pytest.mark.parametrize("tier", ["S", "A"])
@pytest.mark.parametrize("denial", [True, False])
def test_injury_conflict_uses_distinct_urls_when_available(injury_totals, tier, denial):
    first, second = injury_totals.retrieval_results
    opposite = dict(second, source_tier=tier)
    if denial:
        opposite["snippet"] = first["snippet"].replace("为5人", "并非5人")
    duplicate = dict(opposite, result_id="duplicate", url=first["url"])
    assert_injury_verdict(injury_totals, [first, opposite, duplicate], "conflicting", "medium", [first, opposite])


@pytest.mark.parametrize("negation", ["并非", "不是"])
@pytest.mark.parametrize("suffix", ["的说法不实", "，包括全部轻微伤人员的消息不实"])
def test_double_negation_of_injury_total_is_uncertain(injury_totals, negation, suffix):
    first, second = injury_totals.retrieval_results
    claim = injury_totals.raw_input.replace("共有5人受伤", "受伤总人数" + negation + "5人") + suffix
    denial = dict(second, snippet=first["snippet"].replace("为5人", "并非5人"))
    correction = dict(second, snippet=second["snippet"].replace("为3人", "更正为3人"))
    for row in (first, denial, correction):
        assert_injury_verdict(injury_totals, [row], "insufficient", "low", [], claim=claim)


@pytest.mark.parametrize("restriction", ["统计不含轻微伤", "受伤总人数仅统计送医人员", "但受伤总人数不包括轻微伤"])
def test_injury_subtotal_cannot_hide_a_conflicting_scope(injury_totals, restriction):
    first, second = injury_totals.retrieval_results
    changed = dict(first, snippet=first["snippet"].rstrip("。") + "；其中重伤2人；" + restriction + "。")
    assert_injury_verdict(injury_totals, [changed], "insufficient", "low", [])
    assert_injury_verdict(injury_totals, [changed, second], "insufficient", "low", [second])


def test_injury_scope_ends_at_next_incident(injury_totals):
    first, second = injury_totals.retrieval_results
    changed = dict(first, snippet=first["snippet"].rstrip("。") + "；白港事故另有3人受伤，统计不含轻微伤。")
    assert_injury_verdict(injury_totals, [changed, second], "conflicting", "medium", [changed, second])


@pytest.mark.parametrize("prefix", ["截至当日", "应急部门通报截至"])
def test_injury_cutoff_can_include_report_attribution(injury_totals, prefix):
    first, second = injury_totals.retrieval_results
    changed = dict(first, snippet=first["snippet"].replace("截至", prefix))
    assert_injury_verdict(injury_totals, [changed, second], "conflicting", "medium", [changed, second])
    attributed = dict(first, snippet=first["snippet"].replace("18时，", "18时，应急部门通报，"))
    assert_injury_verdict(injury_totals, [attributed, second], "conflicting", "medium", [attributed, second])


@pytest.mark.parametrize("modifier", ["尚未达到", "不等于", "不是只有", "并非为"])
def test_injury_total_with_uncertain_negation_is_conservative(injury_totals, modifier):
    first = injury_totals.retrieval_results[0]
    claim = injury_totals.raw_input.replace("共有5人受伤", "受伤总人数" + modifier + "5人")
    if modifier == "并非为":
        claim += "的说法不实"
    assert_injury_verdict(injury_totals, [first], "insufficient", "low", [], claim=claim)


@pytest.mark.parametrize("prefix", ["截止至2026年8月5日18时，", "截至2026年8月5日18时，据应急部门通报称，"])
@pytest.mark.parametrize("corrected", [False, True])
def test_injury_cutoff_preserves_opposing_total(injury_totals, prefix, corrected):
    first, second = injury_totals.retrieval_results
    body = prefix + second["snippet"].split("，", 1)[1]
    if corrected:
        body = body.replace("为3人", "实际为3人")
    report = dict(second, snippet=body)
    if corrected:
        assert_injury_verdict(injury_totals, [report], "refuted", "high", [report])
        assert_injury_verdict(injury_totals, [first, report], "refuted", "high", [report])
        claim = injury_totals.raw_input + "的说法不实"
        assert_injury_verdict(injury_totals, [first, report], "supported", "high", [report], claim=claim)
    else:
        assert_injury_verdict(injury_totals, [first, report], "conflicting", "medium", [report, first])


@pytest.mark.parametrize("limit", ["没有达到", "并未达到", "未达到", "未达"])
@pytest.mark.parametrize("scope", ["", "，包括全部轻微伤人员"])
def test_injury_upper_limit_excludes_exact_total(injury_totals, limit, scope):
    first, second = injury_totals.retrieval_results
    body = first["snippet"].split("为5人")[0] + limit + "5人" + scope + "。"
    report = dict(second, snippet=body)
    assert_injury_verdict(injury_totals, [report], "refuted", "high", [report])
    assert_injury_verdict(injury_totals, [first, report], "conflicting", "medium", [report, first])
    claim = injury_totals.raw_input + "的说法不实"
    assert_injury_verdict(injury_totals, [report], "supported", "high", [report], claim=claim)


@pytest.mark.parametrize("limit", ["没有达到6人", "没有达到5人的说法不实", "尚未达到5人"])
def test_injury_upper_limit_does_not_supply_an_exact_count(injury_totals, limit):
    first, second = injury_totals.retrieval_results
    report = dict(second, snippet=first["snippet"].replace("为5人", limit))
    assert_injury_verdict(injury_totals, [report], "insufficient", "low", [])


@pytest.mark.parametrize("original, replacement", [
    ("截至", "通报发布时间为"), ("截至", "白港事故结案于"),
    ("18时，", "18时，白港事故通报称，"), ("18时，", "19时，据应急部门通报称，"),
    ("包括全部轻微伤人员", "不含轻微伤"),
])
def test_injury_upper_limit_requires_aligned_time_and_scope(injury_totals, original, replacement):
    first, second = injury_totals.retrieval_results
    body = first["snippet"].replace("为5人", "没有达到5人").replace(original, replacement)
    report = dict(second, snippet=body)
    assert_injury_verdict(injury_totals, [first, report], "supported", "high", [first])


@pytest.mark.parametrize("suffix", [
    "；仅统计送医的重伤者。", "；仅统计送医的重伤者，轻伤另计。",
    "。统计范围仅限送医人员的是林城隧道事故。",
])
def test_injury_subtotal_restriction_keeps_opposing_total(injury_totals, suffix):
    first, second = injury_totals.retrieval_results
    report = dict(second, snippet=second["snippet"].rstrip("。") + "；其中重伤2人" + suffix)
    assert_injury_verdict(injury_totals, [report], "insufficient", "low", [report])
    assert_injury_verdict(injury_totals, [first, report], "conflicting", "medium", [report, first])


@pytest.mark.parametrize("restriction", ["统计范围不含轻微伤", "统计不含轻微伤"])
def test_injury_contradictory_correction_prevents_one_sided_confidence(injury_totals, restriction):
    first, second = injury_totals.retrieval_results
    body = second["snippet"].replace("为3人", "实际为3人") + restriction + "。"
    report = dict(second, snippet=body)
    assert_injury_verdict(injury_totals, [report], "insufficient", "low", [])
    assert_injury_verdict(injury_totals, [first, report], "insufficient", "low", [first, report])
    denial = first["snippet"].replace("为5人", "并非5人")
    report = dict(second, snippet=denial + body)
    assert_injury_verdict(injury_totals, [first, report], "conflicting", "medium", [first, report])


@pytest.mark.parametrize("suffix", [
    "。上述说法有误。", "。上述说法不属实。", "。这一说法不实，实际情况仍在核实。",
    "；其中重伤2人。上述说法不实。", "；其中重伤2人。上述受伤总人数有误。",
    "。上述说法不实，实际人数为5人。", "。上述总人数仅统计送医人员。",
    "；其中重伤2人；上述说法有误。", "。上述上限已撤回。", "。上述数字有误。",
    "。其中重伤2人。上述总人数不实。", "。其中重伤2人。上述说法不属实。",
    "。上述数字不实，仍在核实。", "。上述数字已撤回。",
    "。清港码头事故截至2026年8月5日18时受伤总人数有误。",
    "。截至2026年8月5日18时,清港码头事故受伤总人数有误。",
    "。上述说法有误，受伤总人数仅统计送医人员。",
    "；其中重伤2人。上述说法有误，重伤人数应为3人，受伤总人数仅统计送医人员。",
    "；其中重伤2人。上述说法有误，仅撤回重伤人数，受伤总人数有误。",
    "；其中重伤2人。上述说法有误，重伤人数应为3人，受伤总人数仍为5人。",
    "；其中重伤2人；上述说法有误，重伤人数应为3人，受伤总人数仅统计送医人员。",
    "；其中重伤2人。上述说法有误，重伤人数应为3人，受伤总人数仅统计送医人员，仍在核实。",
    "。其中2人重伤。上述总人数已撤回。", "。其中重伤2名。上述总人数已撤回。",
    "。清港码头事故截至2026年8月5日19时，受伤总人数已达5人，清港码头事故受伤总人数已撤回。",
    "。截至2026年8月5日19时，清港码头事故受伤总人数已达5人，仅统计送医人员，清港码头事故受伤总人数已撤回。",
    "。清港码头事故截至2026年8月5日19时，受伤总人数已达5人，截至2026年8月5日18时，上述上限已撤回。",
    "。白港事故受伤总人数有误,清港码头事故受伤总人数已撤回。",
    "。白港事故受伤总人数有误；清港码头事故受伤总人数已撤回。",
    "。白港事故截至2026年8月5日19时，受伤总人数有误，清港码头事故受伤总人数已撤回。",
    "。清港码头事故截至2026年8月5日19时，受伤总人数为6人，清港码头事故受伤总人数已撤回，指的是截至2026年8月5日18时的统计。",
    "。清港码头事故截至2026年8月5日19时，受伤总人数为6人，清港码头事故受伤总人数已撤回，撤回的是18时通报。",
    "。白港事故受伤总人数有误，清港码头事故截至2026年8月5日18时，受伤总人数已撤回。",
    "。清港码头事故截至2026年8月5日19时，受伤总人数为6人，统计包括全部轻微伤人员，清港码头事故受伤总人数已撤回。",
    "。清港码头事故截至2026年8月5日19时，受伤总人数未达到6人，上述上限已撤回，指的是截至2026年8月5日18时的统计。",
    "。清港码头事故截至2026年8月5日19时，受伤总人数为6人，上述总人数已撤回，撤回的是18时通报。",
])
def test_injury_withdrawn_upper_limit_is_not_evidence(injury_totals, suffix):
    first, second = injury_totals.retrieval_results
    body = first["snippet"].replace("为5人", "未达到5人").rstrip("。") + suffix
    report = dict(second, snippet=body)
    assert_injury_verdict(injury_totals, [report], "insufficient", "low", [])
    assert_injury_verdict(injury_totals, [first, report], "supported", "high", [first])


@pytest.mark.parametrize("suffix", [
    "。上述受伤总人数不实。", "。上述总人数不实。", "。该总人数有误。",
    "。上述受伤总人数仅统计送医人员。", "；上文受伤总人数不实。",
    "；上述受伤总人数仅统计送医人员。", "。上述总人数不属实，仍在核实。",
    "。清港码头事故受伤总人数已撤回。", "。截至2026年8月5日18时，清港码头事故受伤总人数有误。",
])
def test_injury_withdrawn_total_after_subtotal_is_not_evidence(injury_totals, suffix):
    first, second = injury_totals.retrieval_results
    body = second["snippet"].rstrip("。") + "；其中重伤2人；仅统计送医的重伤者" + suffix
    report = dict(second, snippet=body)
    assert_injury_verdict(injury_totals, [report], "insufficient", "low", [])
    assert_injury_verdict(injury_totals, [first, report], "supported", "high", [first])


@pytest.mark.parametrize("suffix", [
    "。上述重伤人数不实。", "。该分项有误。", "。上述数字不实。", "。该分项仅统计送医人员。",
    "。白港事故受伤总人数有误。", "。上述事故发生在东桥。", "。上述说法与事故起因无关。",
    "；重伤人数有误。", "。白港事故通报称，受伤总人数不实。",
    "。上述总人数有误，仅指白港事故。", "。上述受伤总人数仅统计送医人员的是白港事故。",
])
def test_injury_subtotal_or_unrelated_denial_keeps_total(injury_totals, suffix):
    first, second = injury_totals.retrieval_results
    body = second["snippet"].rstrip("。") + "；其中重伤2人；仅统计送医的重伤者" + suffix
    report = dict(second, snippet=body)
    assert_injury_verdict(injury_totals, [report], "insufficient", "low", [report])
    assert_injury_verdict(injury_totals, [first, report], "conflicting", "medium", [first, report])


@pytest.mark.parametrize("suffix", [
    "；白港事故受伤总人数为7人。上述总人数不实。",
    "；白港事故受伤总人数为7人。上述受伤总人数仅统计送医人员。",
    "；白港事故受伤总人数为7人。上述说法有误。",
    "。截至2026年8月5日19时，清港码头事故受伤总人数有误。",
    "。其中重伤2人。该分项有误。",
    "。上述说法有误，指的是白港事故。", "。上述说法与救援时间无关。",
    "。清港码头事故截至2026年8月5日19时受伤总人数有误。",
    "；其中重伤2人。上述说法有误，仅撤回重伤人数，受伤总人数不变。",
    "；其中重伤2人。上述说法有误，重伤人数应为3人，受伤总人数仍未达到5人。",
    "；其中重伤2人。上述说法有误，重伤人数已更正，总人数不变。",
    "；其中重伤2人；上述说法有误，仅指重伤分项。",
    "；其中重伤2人；上述说法有误，重伤人数应为3人，受伤总人数仍未达到5人。",
    "。上述说法有误，仅指白港事故，仍在核实。",
    "；其中重伤2人；上述说法有误，指的是白港事故。",
    "。其中重伤2人。上述说法有误，仅指重伤人数。",
    "；其中重伤2人。上述说法有误，重伤人数改为3人。",
    "；其中重伤2人。上述说法有误，重伤人数应为3人，受伤总人数仍为4人。",
    "；其中重伤2人。上述说法有误，重伤人数应为3名，受伤总人数不变。",
    "；其中重伤2人。上述说法有误，重伤人数变更为3名，受伤总人数仍未达到5人。",
    "；其中重伤2人。上述说法有误，重伤人数应为3人，受伤总人数未达到6人的说法不实。",
])
def test_injury_withdrawal_is_local_to_its_report(injury_totals, suffix):
    first, second = injury_totals.retrieval_results
    body = first["snippet"].replace("为5人", "未达到5人").rstrip("。") + suffix
    report = dict(second, snippet=body)
    assert_injury_verdict(injury_totals, [report], "refuted", "high", [report])
    assert_injury_verdict(injury_totals, [first, report], "conflicting", "medium", [first, report])


@pytest.mark.parametrize("detail", [
    "上述上限已撤回", "上述上限有误", "原上限已撤回", "受伤总人数仍为5名",
    "受伤总人数已达到5人", "受伤总人数达到5人", "受伤总人数已达6人",
    "受伤总人数已更正为5人", "受伤总人数实际为5名", "受伤总人数已超过5人",
    "受伤总人数未达到5人的说法不实", "受伤总人数未达到5人的说法有误",
    "清港码头事故受伤总人数已达到5人", "统计口径不含轻微伤", "上述上限已撤回，事故原因仍在调查",
    "受伤总人数仍为5人，仍在核实", "受伤总人数为5人，统计包括全部轻微伤人员",
    "清港码头事故截至2026年8月5日18时，受伤总人数已达到5人",
    "清港码头事故截至2026年8月5日18时，上述上限已撤回",
    "清港码头事故截至2026年8月5日19时，受伤总人数已达5人，清港码头事故受伤总人数已撤回",
    "清港码头事故截至2026年8月5日19时，受伤总人数已达5人，仅统计送医人员，清港码头事故受伤总人数已撤回",
    "清港码头事故截至2026年8月5日19时，受伤总人数已达5人，仅统计重伤人员，截至2026年8月5日18时，上述上限已撤回",
])
def test_injury_later_correction_invalidates_upper_limit_only(injury_totals, detail):
    first, second = injury_totals.retrieval_results
    body = first["snippet"].replace("为5人", "未达到5人").rstrip("。")
    report = dict(second, snippet=body + "；其中重伤2人。上述说法有误，重伤人数应为3人，" + detail + "。")
    assert_injury_verdict(injury_totals, [report], "insufficient", "low", [])
    assert_injury_verdict(injury_totals, [first, report], "supported", "high", [first])


@pytest.mark.parametrize("scope, expected_verdict", [
    ("仅统计送医人员", "insufficient"), ("包括全部轻微伤人员", "refuted"),
])
def test_injury_replacement_respects_restricted_population(injury_totals, scope, expected_verdict):
    first = injury_totals.retrieval_results[0]
    claim = injury_totals.raw_input + "，仅统计送医人员"
    upper = first["snippet"].replace("为5人", "未达到5人").replace("包括全部轻微伤人员", "仅统计送医人员")
    report = dict(first, snippet=upper + "受伤总人数已达到5名，" + scope + "。")
    if expected_verdict == "insufficient":
        assert_injury_verdict(injury_totals, [report], "insufficient", "low", [], claim=claim)
    else:
        assert_injury_verdict(injury_totals, [report], "refuted", "high", [report], claim=claim)


def test_injury_plain_total_does_not_retract_earlier_upper_limit(injury_totals):
    first, second = injury_totals.retrieval_results
    upper = first["snippet"].replace("为5人", "未达到5人")
    report = dict(second, snippet=upper + first["snippet"])
    assert_injury_verdict(injury_totals, [report], "insufficient", "low", [])
    assert_injury_verdict(injury_totals, [first, report], "supported", "high", [first])


@pytest.mark.parametrize("detail, verdict, confidence, cites", [
    ("清港码头事故受伤总人数已撤回", "insufficient", "low", False),
    ("清港码头事故受伤总人数已达到5人", "refuted", "high", True),
])
def test_injury_followup_after_another_incident(injury_totals, detail, verdict, confidence, cites):
    first, second = injury_totals.retrieval_results
    upper = first["snippet"].replace("为5人", "未达到5人")
    report = dict(second, snippet=upper + "白港事故受伤总人数有误，" + detail + "。")
    assert_injury_verdict(injury_totals, [report], verdict, confidence, [report] if cites else [])


@pytest.mark.parametrize("detail", [
    "清港码头事故截至2026年8月5日19时，受伤总人数未达到6人，上述上限已撤回",
    "截至2026年8月5日19时，清港码头事故受伤总人数未达到6人，因重复登记，上述上限已撤回",
    "清港码头事故截至2026年8月5日19时，受伤总人数为6人，统计包括全部轻微伤人员，上述总人数已撤回",
    "清港码头事故截至2026年8月5日19时，受伤总人数为6人，所有伤员均已送医，仅统计送医人员",
    "清港码头事故截至2026年8月5日19时，受伤总人数为6人，其中2人重伤，统计范围不含轻微伤人员",
    "清港码头事故截至2026年8月5日19时，受伤总人数为6人，清港码头事故受伤总人数已撤回，指的是截至2026年8月5日19时的统计",
    "清港码头事故截至2026年8月5日19时，受伤总人数为6人，清港码头事故受伤总人数已撤回，撤回的是19时通报",
    "清港码头事故截至2026年8月5日19时，受伤总人数为6人，清港码头事故受伤总人数已撤回，18时通报不变",
    "清港码头事故截至2026年8月5日19时，受伤总人数为6人，清港码头事故受伤总人数已撤回，18时的受伤总人数仍未达到5人",
    "清港码头事故截至2026年8月5日19时，受伤总人数为6人，清港码头事故受伤总人数已撤回，指的是白港事故",
    "清港码头事故截至2026年8月5日19时，受伤总人数为6人，清港码头事故受伤总人数已撤回，指的是清港码头事故截至2026年8月5日19时的通报",
    "清港码头事故截至2026年8月5日19时，受伤总人数为6人，统计包括全部轻微伤人员，其中重伤2人，上述总人数已撤回",
    "白港事故截至2026年8月5日19时，受伤总人数为6人，仅统计送医人员，上述总人数已撤回",
    "截至2026年8月5日18时，白港事故受伤总人数为6人，仅统计送医人员，上述总人数已撤回",
    "清港码头事故截至2026年8月5日19时，受伤总人数为6人，截至2026年8月5日18时，白港事故受伤总人数已撤回",
    "白港事故受伤总人数有误，清港码头事故受伤总人数已撤回，指的是截至2026年8月5日19时的统计",
])
def test_injury_later_report_keeps_own_scope_and_withdrawal(injury_totals, detail):
    first, second = injury_totals.retrieval_results
    upper = first["snippet"].replace("为5人", "未达到5人")
    report = dict(second, snippet=upper + detail + "。")
    assert_injury_verdict(injury_totals, [report], "refuted", "high", [report])
    assert_injury_verdict(injury_totals, [first, report], "conflicting", "medium", [first, report])


@pytest.mark.parametrize("count", ["未达到5人", "为3人"])
@pytest.mark.parametrize("reference", [
    "撤回的是18时和19时两份通报",
    "撤回的是19时和18时两份通报",
    "撤回的是2026年8月5日18时和19时的统计",
    "撤回的是2026年8月5日19时、2026年8月5日18时的通报",
    "撤回的是2026年8月6日19时和2026年8月5日18时的通报",
    "撤回的是18时的通报和19时的通报",
    "撤回的是8月5日18时和19时的通报",
    "撤回的是8月6日19时和8月5日18时的通报",
    "撤回的是清港码头事故18时的通报和白港事故19时的通报",
    "撤回的是白港事故19时的通报和清港码头事故18时的通报",
    "撤回的是18时的总人数和19时的重伤分项",
    "撤回的是19时至20时的统计和18时的通报",
    "撤回的是19时的通报，18时的受伤总人数也已撤回",
    "撤回的是19时通报，18时的受伤总人数已撤回",
    "撤回的是19时通报，清港码头事故受伤总人数已撤回，撤回的是18时通报",
    "撤回的是19时通报，清港码头事故截至2026年8月5日18时，受伤总人数已撤回",
])
def test_injury_withdrawal_covers_each_referenced_report(injury_totals, count, reference):
    first, second = injury_totals.retrieval_results
    original = first["snippet"].replace("为5人", count)
    report = dict(second, snippet=original + "清港码头事故受伤总人数已撤回，" + reference + "。")
    assert_injury_verdict(injury_totals, [report], "insufficient", "low", [])
    assert_injury_verdict(injury_totals, [first, report], "supported", "high", [first])


@pytest.mark.parametrize("reference", [
    "撤回的是2026年8月5日19时和2026年8月6日18时的通报",
    "撤回的是2026年8月6日18时和2026年8月5日19时的通报",
    "撤回的是2026年8月6日19时和18时的通报",
    "撤回的是18时30分和19时的通报",
    "撤回的是19时通报，2026年8月6日18时的上限已撤回",
    "因登记重复，撤回的是19时通报",
    "因登记重复。撤回的是19时通报",
    "撤回的是19时通报，19时的上限已撤回",
    "撤回的是18时至19时的通报",
    "因重复登记，18时通报仍有效",
    "18时通报不变",
])
def test_injury_withdrawal_keeps_date_and_clock_together(injury_totals, reference):
    first, second = injury_totals.retrieval_results
    upper = first["snippet"].replace("为5人", "未达到5人")
    report = dict(second, snippet=upper + "清港码头事故受伤总人数已撤回，" + reference + "。")
    assert_injury_verdict(injury_totals, [report], "refuted", "high", [report])
    assert_injury_verdict(injury_totals, [first, report], "conflicting", "medium", [first, report])


@pytest.mark.parametrize("count", ["未达到5人", "为3人"])
@pytest.mark.parametrize("reference", [
    "8月6日18时和19时的通报",
    "8月6日19时和18时的通报",
    "8月6日18时的通报",
    "6日18时的通报",
    "次日18时和19时的通报",
    "2026年8月5日19时和8月6日18时的通报",
    "白港事故18时的通报和清港码头事故19时的通报",
    "清港码头事故19时的通报和白港事故18时的通报",
    "白港事故截至2026年8月5日18时的通报和清港码头事故截至2026年8月5日19时的通报",
    "19时的通报而非18时的通报",
    "19时的通报而不是18时的通报",
    "非18时的通报",
    "19时的通报，不包括18时的通报",
    "18时和19时的通报，不包括18时的通报",
    "18时和19时的通报，不涉及18时通报",
    "19时的通报，8月6日18时的通报也已撤回",
    "18时的重伤分项和19时的总人数",
    "18时的重伤人数统计",
    "18时仅统计送医人员的通报和19时的通报",
    "18时和19时仅统计送医人员的通报",
    "18时的通报，且仅限送医人员",
    "18时仅统计送医人员的通报",
    "18时 至 19时的统计",
    "19时通报，白港事故18时的通报也已撤回",
])
def test_injury_withdrawal_excludes_unrelated_reports(injury_totals, count, reference):
    first, second = injury_totals.retrieval_results
    original = first["snippet"].replace("为5人", count)
    report = dict(second, snippet=original + "清港码头事故受伤总人数已撤回，撤回的是" + reference + "。")
    verdict, confidence = ("refuted", "high") if count == "未达到5人" else ("insufficient", "low")
    assert_injury_verdict(injury_totals, [report], verdict, confidence, [report])
    assert_injury_verdict(injury_totals, [first, report], "conflicting", "medium", [first, report])


def test_injury_withdrawal_matches_restricted_population(injury_totals):
    scope = "仅统计送医人员"
    claim = injury_totals.raw_input + "，" + scope
    first, second = [dict(row, snippet=row["snippet"].replace("包括全部轻微伤人员", scope))
                     for row in injury_totals.retrieval_results]
    withdrawal = "清港码头事故受伤总人数已撤回，撤回的是18时仅统计送医人员的通报。"
    report = dict(second, snippet=second["snippet"] + withdrawal)
    assert_injury_verdict(injury_totals, [first, report], "supported", "high", [first], claim=claim)


@pytest.mark.parametrize("word", ["送医", "重伤", "轻微伤"])
@pytest.mark.parametrize("count", ["为3人", "未达到5人"])
@pytest.mark.parametrize("reference", [
    "18时的{word}人数统计",
    "18时的{word}人数统计（即上述受伤总人数）",
    "18时的{word}人数统计（该通报仅统计{word}人员）",
    "18时仅统计{word}人员的通报中的{word}人数",
    "清港码头事故2026年8月5日18时的{word}人数统计",
])
def test_injury_withdrawal_of_matching_count(injury_totals, word, count, reference):
    scope = f"仅统计{word}人员"
    claim = injury_totals.raw_input + "，" + scope
    first, second = [dict(row, snippet=row["snippet"].replace("包括全部轻微伤人员", scope))
                     for row in injury_totals.retrieval_results]
    withdrawal = "清港码头事故受伤总人数已撤回，撤回的是" + reference.format(word=word) + "。"
    report = dict(second, snippet=second["snippet"].replace("为3人", count) + withdrawal)
    assert_injury_verdict(injury_totals, [report], "insufficient", "low", [], claim=claim)
    assert_injury_verdict(injury_totals, [first, report], "supported", "high", [first], claim=claim)


@pytest.mark.parametrize("scope, reference", [
    ("包括全部轻微伤人员", "送医人数"),
    ("包括全部轻微伤人员", "重伤人数"),
    ("仅统计送医人员", "重伤人数"),
    ("仅统计重伤人员", "送医人数"),
    ("仅统计重伤人员", "重伤分项"),
    ("仅统计送医人员", "送医分项"),
    ("仅统计送医人员", "送医人数统计（该通报仅统计重伤人员）"),
])
@pytest.mark.parametrize("count", ["为3人", "未达到5人"])
def test_injury_withdrawal_of_separate_subtotal(injury_totals, scope, reference, count):
    claim = injury_totals.raw_input + "，" + scope
    first, second = [dict(row, snippet=row["snippet"].replace("包括全部轻微伤人员", scope))
                     for row in injury_totals.retrieval_results]
    withdrawal = f"清港码头事故受伤总人数已撤回，撤回的是18时的{reference}。"
    report = dict(second, snippet=second["snippet"].replace("为3人", count) + withdrawal)
    verdict, confidence = ("refuted", "high") if count == "未达到5人" else ("insufficient", "low")
    assert_injury_verdict(injury_totals, [report], verdict, confidence, [report], claim=claim)
    assert_injury_verdict(injury_totals, [first, report], "conflicting", "medium", [first, report], claim=claim)


@pytest.mark.parametrize("word", ["送医", "重伤"])
@pytest.mark.parametrize("count", ["为3人", "未达到5人"])
def test_injury_withdrawal_does_not_infer_unstated_population(injury_totals, word, count):
    first, second = injury_totals.retrieval_results
    original = second["snippet"].replace("为3人", count).replace("，包括全部轻微伤人员", "")
    report = dict(second, snippet=original + f"清港码头事故受伤总人数已撤回，撤回的是18时的{word}人数。")
    if count == "为3人":
        assert_injury_verdict(injury_totals, [report], "insufficient", "low", [])
        assert_injury_verdict(injury_totals, [first, report], "supported", "high", [first])
    else:
        assert_injury_verdict(injury_totals, [report], "refuted", "high", [report])
        assert_injury_verdict(injury_totals, [first, report], "conflicting", "medium", [first, report])
    claim = injury_totals.raw_input + f"，仅统计{word}人员"
    assert_injury_verdict(injury_totals, [report], "insufficient", "low", [], claim=claim)


def test_injury_reference_to_limit_excludes_only_limit(injury_totals):
    first, second = injury_totals.retrieval_results
    withdrawal = "清港码头事故受伤总人数已撤回，撤回的是18时的上限和19时的总人数。"
    exact = dict(second, snippet=second["snippet"] + withdrawal)
    upper = dict(second, snippet=first["snippet"].replace("为5人", "未达到5人") + withdrawal)
    assert_injury_verdict(injury_totals, [first, exact], "conflicting", "medium", [first, exact])
    assert_injury_verdict(injury_totals, [first, upper], "supported", "high", [first])


@pytest.mark.parametrize("target", ["总人数", "上限"])
def test_injury_explicit_withdrawal_distinguishes_total_from_limit(injury_totals, target):
    first, second = injury_totals.retrieval_results
    later = "清港码头事故截至2026年8月5日19时，受伤总人数为6人，"
    report = dict(second, snippet=second["snippet"] + later + f"上述{target}已撤回，撤回的是19时和18时的通报。")
    if target == "总人数":
        assert_injury_verdict(injury_totals, [report], "insufficient", "low", [])
        assert_injury_verdict(injury_totals, [first, report], "supported", "high", [first])
    else:
        assert_injury_verdict(injury_totals, [first, report], "conflicting", "medium", [first, report])


@pytest.mark.parametrize("withdrawal", [
    "上述总人数已撤回，撤回的是19时和18时的两份通报",
    "上述上限已撤回，撤回的是18时和19时的统计",
    "清港码头事故受伤总人数已撤回，撤回的是19时通报，18时的上限已撤回",
    "清港码头事故受伤总人数已撤回，撤回的是19时通报，18时的通报也已撤回",
])
def test_injury_withdrawal_after_later_count(injury_totals, withdrawal):
    first, second = injury_totals.retrieval_results
    upper = first["snippet"].replace("为5人", "未达到5人")
    later = "清港码头事故截至2026年8月5日19时，受伤总人数为6人，"
    report = dict(second, snippet=upper + later + withdrawal + "。")
    assert_injury_verdict(injury_totals, [report], "insufficient", "low", [])
    assert_injury_verdict(injury_totals, [first, report], "supported", "high", [first])


def test_injury_new_total_with_own_cutoff_can_support(injury_totals):
    first, second = injury_totals.retrieval_results
    upper = first["snippet"].replace("为5人", "未达到5人")
    updated = first["snippet"].replace("为5人", "已达5人")
    report = dict(second, snippet=upper + updated)
    assert_injury_verdict(injury_totals, [report], "supported", "high", [report])


@pytest.mark.parametrize("detail", [
    "仅统计送医的重伤者，受伤总人数不变", "仅统计送医的重伤者", "受伤总人数仍为4名",
    "受伤总人数已更正为4人", "受伤总人数仍未达到5人", "受伤总人数为5人，仅指白港事故",
    "白港事故受伤总人数已达到5人", "截至2026年8月5日19时，清港码头事故受伤总人数已达5人",
    "受伤总人数已达5人，统计不含轻微伤", "受伤总人数不超过5人",
    "清港码头事故截至2026年8月5日19时，受伤总人数已达到5人",
    "清港码头事故截至2026年8月5日19时，上述上限已撤回",
    "清港码头事故截止至2026年8月5日19时，受伤总人数有误",
    "白港事故截至2026年8月5日18时，受伤总人数已达到5人",
    "截至2026年8月5日19时，上述上限已撤回",
    "受伤总人数已达5人，统计范围不含轻微伤人员",
    "受伤总人数已达5人，均已送医，仅统计送医人员",
    "清港码头事故截至2026年8月5日19时，受伤总人数已达到5人，仅统计送医人员",
    "清港码头事故截至2026年8月5日19时，受伤总人数已达到5人，仅统计重伤人员",
    "清港码头事故截至2026年8月5日19时，受伤总人数已达5人，均已送医，仅统计送医人员",
    "清港码头事故截至2026年8月5日19时，受伤总人数已达5人，清港码头事故受伤总人数仅统计送医人员",
    "截至2026年8月5日19时，清港码头事故受伤总人数已达5人，统计范围不含轻微伤人员",
    "清港码头事故截至2026年8月5日19时受伤总人数已达5人，仅统计送医人员",
    "清港码头事故截至2026年8月5日19时，受伤总人数已达5人，上述总人数已撤回",
    "清港码头事故截至2026年8月5日18时，受伤总人数已达5人，仅统计送医人员",
])
def test_injury_later_subtotal_or_unaligned_count_keeps_upper_limit(injury_totals, detail):
    first, second = injury_totals.retrieval_results
    body = first["snippet"].replace("为5人", "未达到5人").rstrip("。")
    report = dict(second, snippet=body + "；其中重伤2人。上述说法有误，重伤人数应为3人，" + detail + "。")
    assert_injury_verdict(injury_totals, [report], "refuted", "high", [report])
    assert_injury_verdict(injury_totals, [first, report], "conflicting", "medium", [first, report])


@pytest.mark.parametrize("detail", [
    "上述重伤人数有误，清港码头事故受伤总人数已撤回",
    "上述数字有误，受伤总人数不实", "上述说法有误，受伤总人数已经撤回",
    "上述说法有误，受伤总人数已撤回", "上述说法有误，受伤总人数仅统计送医人员",
    "上述重伤人数已撤回，受伤总人数已撤回", "上述重伤人数已撤回，受伤总人数仅统计送医人员",
])
def test_injury_followup_can_withdraw_total_after_subtotal(injury_totals, detail):
    first, second = injury_totals.retrieval_results
    report = dict(second, snippet=second["snippet"] + "其中2人重伤。" + detail + "。")
    assert_injury_verdict(injury_totals, [report], "insufficient", "low", [])
    assert_injury_verdict(injury_totals, [first, report], "supported", "high", [first])


def test_injury_withdrawal_does_not_remove_separate_report(injury_totals):
    first, second = injury_totals.retrieval_results
    body = second["snippet"] + "上述总人数不实。" + first["snippet"].replace("为5人", "并非5人")
    report = dict(second, snippet=body)
    assert_injury_verdict(injury_totals, [report], "refuted", "high", [report])
    assert_injury_verdict(injury_totals, [first, report], "conflicting", "medium", [first, report])


def test_context_challenges_cover_all_labels_and_nonempty_uncertainty():
    snapshots = iter_snapshots(CONTEXT_CHALLENGE_DIR)
    assert len(snapshots) == 8
    for partition in ("development", "holdout"):
        selected = [snapshot for snapshot in snapshots if snapshot.metadata["evaluation_split"] == partition]
        assert Counter(snapshot.expected_claims[0]["verdict"] for snapshot in selected) == {
            "supported": 1, "refuted": 1, "conflicting": 1, "insufficient": 1,
        }
    unknown = [snapshot for snapshot in snapshots if snapshot.expected_claims[0]["verdict"] == "insufficient"]
    assert len(unknown) == 2
    assert all(snapshot.retrieval_results for snapshot in unknown)
    assert all(snapshot.metadata["provenance"] == "synthetic" for snapshot in snapshots)
    assert all(snapshot.metadata["annotation_rationale"] for snapshot in snapshots)


def test_terminal_opening_cannot_establish_a_direct_flight():
    snapshot = next(s for s in iter_snapshots(CONTEXT_CHALLENGE_DIR)
                    if s.case_id == "context_006_nonempty_unknown_route")
    result, = _replay_one(snapshot)
    assert (result["verdict"], result["confidence"], result["evidence"]) == ("insufficient", "low", [])
    assert "缺少对应起讫地点" in result["notes"]
    assert "判定为成立" not in result["notes"]


def test_context_challenge_development_baseline():
    selected = [snapshot for snapshot in iter_snapshots(CONTEXT_CHALLENGE_DIR) if snapshot.metadata["evaluation_split"] == "development"]
    report = evaluate_batch(selected, [_replay_one(snapshot) for snapshot in selected])
    assert report.total_claims == 4
    assert report.fever_score >= 0.75


def test_replay_produces_deterministic_metrics(snapshots):
    """Two replays of the same corpus should produce identical FEVER metrics."""
    actuals_a = [_replay_one(s) for s in snapshots]
    actuals_b = [_replay_one(s) for s in snapshots]
    report_a = evaluate_batch(snapshots, actuals_a)
    report_b = evaluate_batch(snapshots, actuals_b)
    assert report_a.label_accuracy == report_b.label_accuracy
    assert report_a.fever_score == report_b.fever_score


def test_fever_score_meets_baseline(snapshots):
    """Overall FEVER score meets the rule-engine baseline.

    The threshold leaves room for future corpus expansion because:
    - The rule engine relies on keyword/subject overlap, not semantic understanding
    - Some seed cases test LLM-only strengths (conflicting verdicts)
    The deterministic seed baseline is locked at 0.75 to prevent silent collapse.
    """
    actuals = [_replay_one(s) for s in snapshots]
    report = evaluate_batch(snapshots, actuals)
    settings = get_settings()
    # Emit a summary line for CI logs
    print(
        f"\nREPLAY FEVER label={report.label_accuracy:.2%} "
        f"evidence={report.evidence_accuracy:.2%} fever={report.fever_score:.2%} "
        f"total_claims={report.total_claims}"
    )
    # Sanity floor — no negative or NaN
    assert 0.0 <= report.fever_score <= 1.0
    assert report.fever_score >= 0.75
    assert report.total_claims == sum(len(s.expected_claims) for s in snapshots)
    assert settings is not None  # unused but keeps get_settings warm for CI


def test_replay_bundle_preserves_urls(snapshots):
    """bundle_from_snapshot must faithfully reproduce the recorded URLs so
    FEVER evidence scoring compares apples to apples."""
    for s in snapshots:
        bundle = bundle_from_snapshot(s)
        recorded_urls = {r["url"] for r in s.retrieval_results if r.get("url")}
        bundle_urls = {r.url for r in bundle.canonical_results if r.url}
        assert recorded_urls == bundle_urls, f"URL drift in {s.case_id}"
