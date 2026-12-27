"""Align full production stoppages by factory, scope and observation time."""

import re
from collections.abc import Callable
from datetime import datetime
from urllib.parse import urlsplit

from backend.app.models.schemas import EvidenceItem
from backend.app.services.entity_anchor import text_contains_subject_mismatch
from backend.app.services.retrieval_models import build_independence_key

_SCOPE = r"(?:完全|全面|全部|整体|全线|全厂)停产"
_RELATIVE_TIME = r"(?:今天|今日|昨天|昨日|前天|前日|次日|当日|明天|明日|今早|昨晚|上周|本周|上月|本月|近日|此前)"
_TIME_PHRASE = rf"(?:截至|截止|{_RELATIVE_TIME}|\d)[^，,。]*?"
_CLAIM = re.compile(
    rf"(?P<before>{_TIME_PHRASE})?[，,]?(?P<plant>\w{{1,24}}?厂)"
    rf"(?P<after>{_TIME_PHRASE})?[，,]?(?:已经|已|目前|现在|当前|正式)*{_SCOPE}了?[。！!]?"
)
_PLANT = re.compile(r"\w{1,24}厂")
_CUTOFF = re.compile(
    r"(?<!\d)(\d{4})[年/-](\d{1,2})[月/-](\d{1,2})[日号]?"
    r"(?:[ T]*(\d{1,2})[时点:：](?:(\d{1,2})分?)?)?(?!\d)"
)
_UNRESOLVED_TIME = re.compile(
    rf"{_RELATIVE_TIME}|截至|截止|\d{{1,2}}月\d{{1,2}}日|\d{{1,2}}[时点:：]|[上下]午|当天|随后|之后"
)
_UNCERTAIN = re.compile(r"计划|拟|将|预计|可能|尚未证实|未确认|没有确认|未核实|传言|具体范围不明")
_ALL_STOPPED = re.compile(
    rf"{_SCOPE}|"
    r"(?:全部|所有|各条|每条|全厂)(?:[一二三四五六七八九十\d]+条)?(?:生产线|产线)"
    r"(?:全部|都|均|已|已经)*(?:停产|停止生产)"
)
_NONE_RUNNING = re.compile(r"(?:没有|无|未有)(?:任何|一条|任何一条)?(?:生产线|产线)(?:仍在|继续|正常|在)?生产")
_DENIAL = re.compile(
    rf"(?:没有|并未|未|并非|不是|不曾|否认){_SCOPE}|"
    rf"{_SCOPE}(?:的?说法)?(?:不实|为假|系谣言)|"
    r"(?:没有|并非|不是|并未)(?:全部|所有)(?:生产线|产线)(?:均|都|已)*(?:停产|停止生产)"
)
_PARTIAL = re.compile(
    r"(?:仅有|仅|只|只有|部分)(?:一条|\d+条)?(?:生产线|产线)(?:已|暂)?(?:停产|停止生产)|"
    r"(?:其余|其他|剩余|还有|仍有|有|部分|一条|\d+条)(?:产线|生产线|[一二三四五六七八九十\d]+条)"
    r"(?:仍在|仍|继续|正常|在)(?:生产|运行)"
)


def _cutoff(text: str) -> tuple[int, ...] | None:
    # Do not bind a state to the first date in a timeline. Repeating the same
    # instant in a title and body is fine, but date-only and midnight differ.
    times = set()
    for match in _CUTOFF.finditer(text):
        year, month, day, hour, minute = match.groups()
        date = (int(year), int(month), int(day))
        cutoff = date if hour is None else (*date, int(hour), int(minute or 0))
        try:
            datetime(*cutoff)
        except ValueError:
            return None
        times.add(cutoff)
    remainder = _CUTOFF.sub("", text)
    if len(times) != 1 or _UNRESOLVED_TIME.search(remainder.replace("截至", "").replace("截止", "")):
        return None
    return times.pop()


def _has_publication_date(item: EvidenceItem) -> bool:
    try:
        datetime.fromisoformat(item.published_at)
    except ValueError:
        return False
    return True


def _stance(text: str) -> str | None:
    # The negated predicate is continued production. Remove the entire phrase
    # before testing the affirmative "有产线继续生产" counterexample.
    refutes = _DENIAL.search(text) or _PARTIAL.search(_NONE_RUNNING.sub("", text))
    supports = _NONE_RUNNING.search(text) or _ALL_STOPPED.search(_DENIAL.sub("", text))
    if refutes and supports:
        return "insufficient"
    if refutes:
        return "refuted"
    if supports:
        return "supported"
    return None


def _observation(item: EvidenceItem, plant: str) -> tuple[str, tuple[int, ...] | None] | None:
    if text_contains_subject_mismatch(item.title, item.snippet, item.source_name, item.relevance_reason):
        return None
    # A company response can name the factory only in source_name. An explicit
    # different factory in the report takes precedence over that attribution.
    text = re.sub(r"称|表示|报道|关于|指出", "。", f"{item.title}。{item.snippet}")
    names = set(_PLANT.findall(text)) - {"工厂", "化工厂"}
    if names - {plant} or not (names or item.source_name == plant):
        return None
    if _UNCERTAIN.search(item.snippet or item.title):
        return None
    body_stance = _stance(item.snippet)
    title_stance = _stance(item.title)
    if body_stance and title_stance and body_stance != title_stance:
        return None
    stance = body_stance or title_stance
    if stance not in {"supported", "refuted"}:
        return None
    # An unqualified halt in the body cannot confirm an absolute headline.
    if not body_stance and "停产" in item.snippet:
        return None
    cutoff = _cutoff(text)
    if cutoff is None and (_CUTOFF.search(text) or _UNRESOLVED_TIME.search(text)):
        return None
    return stance, cutoff


def _independent(first: EvidenceItem, second: EvidenceItem) -> bool:
    if not first.url or not second.url or first.url == second.url:
        return False
    if first.source_name.strip().casefold() == second.source_name.strip().casefold():
        return False
    # Even placeholder domains, which normally fall back to the publisher
    # label, cannot supply both sides from the same host.
    try:
        first_host = urlsplit(first.url).hostname
        second_host = urlsplit(second.url).hostname
    except ValueError:
        return False
    if not first_host or not second_host or first_host == second_host:
        return False
    return build_independence_key(first.url, first.source_name) != build_independence_key(
        second.url, second.source_name
    )


def evaluate_production_halt(
    claim_text: str,
    evidence_pool: list[EvidenceItem],
    *,
    high_trust_tiers: set[str],
    confidence_for: Callable[[list[EvidenceItem]], str],
) -> tuple[str, str, str, list[EvidenceItem]] | None:
    claim = _CLAIM.fullmatch(claim_text.strip())
    if not claim:
        return None
    time_text = (claim["before"] or "") + (claim["after"] or "")
    target = _cutoff(time_text)
    sides = {"supported": [], "refuted": []}
    for item in evidence_pool:
        observation = _observation(item, claim["plant"])
        if observation is None:
            continue
        stance, cutoff = observation
        if time_text and (target is None or target != cutoff):
            continue
        if stance in sides and item.source_tier in high_trust_tiers:
            sides[stance].append((item, cutoff))

    if sides["supported"] and sides["refuted"]:
        for support, time in sides["supported"]:
            for refute, other_time in sides["refuted"]:
                if time is not None and time == other_time and _independent(support, refute):
                    return "conflicting", "medium", "同一工厂在同一时点的产线状态存在相反报道。", [support, refute]
        return "insufficient", "low", "缺少同一时点的独立相反证据，无法确定全面停产状态。", []

    for side, entries in sides.items():
        if not entries:
            continue
        dated = [item for item, time in entries if time or _has_publication_date(item)]
        if not dated:
            return "insufficient", "low", "停产状态缺少可核验日期。", [entries[0][0]]
        dated.sort(key=lambda item: item.source_tier != "S")
        selected = [dated[0]]
        for item in dated[1:]:
            if _independent(dated[0], item):
                selected.append(item)
                break
        note = "全部产线已经停止生产。" if side == "supported" else "仍有产线生产或仅部分产线停产。"
        return side, confidence_for(selected), note, selected
    return "insufficient", "low", "缺少该工厂在相关时点的可靠产线状态证据。", []
