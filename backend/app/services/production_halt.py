"""Align full production stoppages by factory, scope and observation time."""

import re
from collections.abc import Callable
from datetime import datetime
from urllib.parse import urlsplit

from backend.app.models.schemas import EvidenceItem
from backend.app.services.entity_anchor import text_contains_subject_mismatch
from backend.app.services.retrieval_models import build_independence_key

_SCOPE = r"(?:完全|全面|全部|整体|全线|全厂)停产"
_RELATIVE_TIME = (
    r"(?:今天|今日|昨天|昨日|前天|前日|前一日|次日|当日|同日|当晚|明天|明日|今早|昨晚|昨夜|昨晨|昨日下午|"
    r"上周|本周|上星期|本星期|上月|本月|月底|近日|此前)"
)
_TIME_PHRASE = rf"(?:截至|截止|{_RELATIVE_TIME}|\d)[^，,。]*?"
_CLAIM = re.compile(
    rf"(?P<before>{_TIME_PHRASE})?[，,]?(?P<plant>\w{{1,24}}?厂)"
    rf"(?P<after>{_TIME_PHRASE})?[，,]?(?:已经|已|目前|现在|当前|正式)*{_SCOPE}了?[。！!]?"
)
_ENTITY = re.compile(r"\w{1,24}?(?:厂|公司|集团|企业)")
_SHARED_SUBJECT = re.compile(r"(?:厂|公司|集团|企业)(?:与|和|及|、)(?=\w{1,24}?(?:厂|公司|集团|企业)(?:均|都|皆))")
_CUTOFF = re.compile(
    r"(?<!\d)(\d{4})[年/-](\d{1,2})[月/-](\d{1,2})[日号]?"
    r"(?:[ T]*(\d{1,2})[时点:：](?:(\d{1,2})分?)?)?(?!\d)"
)
_UNRESOLVED_TIME = re.compile(
    rf"{_RELATIVE_TIME}|截至|截止|\d{{1,2}}月\d{{1,2}}日|\d{{1,2}}[时点:：]|[上下]午|当天|随后|之后|小时后"
)
_UNCERTAIN = re.compile(
    r"计划|拟|将|预计|可能|如果|是否|[？?]|(?:未(?:经|能|获)?|无法|没有)(?:确认|核实|证实)|"
    r"(?:尚待|仍待|尚在|还在|正在)(?:确认|核实|核查|求证|调查)|仍在调查|范围(?:尚不明确|仍待明确|不明)|"
    r"没有证据|缺乏证据|设备试运行"
)
_ALL_STOPPED = re.compile(
    rf"{_SCOPE}|"
    r"(?:全部|所有|各条|每条|全厂)(?:[一二三四五六七八九十\d]+条)?(?:生产线|产线)"
    r"(?:全部|都|均|已|已经)*(?:停产|停止生产|停止运行)"
)
_NO_LINE = r"(?:没有|无|未有)(?:任何)?(?:一条)?(?:生产线|产线)"
_NONE_RUNNING = rf"{_NO_LINE}(?:仍在|继续|正常|在)?(?:生产|运行)"
_NO_LINE_STATEMENT = re.compile(rf"{_NONE_RUNNING}(?=$|[，,。；;！!])")
_QUALIFIED_NO_LINE = re.compile(rf"{_NONE_RUNNING}(?!$|[，,。；;！!])|没有其他产线")
_DENIAL = re.compile(
    rf"(?:没有|并未|未|并非|不是|不曾|否认)(?:已经|已|实现)?{_SCOPE}|"
    rf"否认{_NONE_RUNNING}|"
    rf"(?:{_SCOPE}|{_NONE_RUNNING})(?:的?(?:说法|消息|传闻))?(?:不实|并?不属实|并非事实|为假|是假的|[系是]谣言)|"
    rf"{_NO_LINE}(?:停产|停止生产)|"
    r"(?:没有|并非|不是|并未)(?:全部|所有)(?:生产线|产线)(?:均|都|已)*(?:停产|停止生产)"
)
_PARTIAL = re.compile(
    r"(?:仅有|仅|只|只有|部分)(?:一条|\d+条)?(?:生产线|产线)(?:已|暂)?(?:停产|停止生产)|"
    r"(?:其余|其他|剩余|还有|仍有|有|部分|一条|\d+条)(?:产线|生产线|[一二三四五六七八九十\d]+条)"
    r"(?:仍在|仍|继续|正常|维持|在)(?:生产|运行|运转)"
)
_MENTION = re.compile(r"网传|传言|传闻|(?:的?消息|的?说法)(?:在网上流传|流传)|引述")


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
    # Consume denials before looking for affirmative predicates. In particular,
    # a denial of "没有产线继续生产" reverses the whole proposition.
    text = re.sub(r'[“”「」『』"\'‘’]', "", text)
    if _UNCERTAIN.search(text):
        return "insufficient"
    remaining = _DENIAL.sub("", text)
    if _MENTION.search(remaining) and remaining == text:
        return "insufficient"
    # A product name or an evidentiary qualifier after 生产 changes its scope.
    if _QUALIFIED_NO_LINE.search(remaining):
        return "insufficient"
    refutes = remaining != text or _PARTIAL.search(_NO_LINE_STATEMENT.sub("", remaining))
    supports = _NO_LINE_STATEMENT.search(remaining) or _ALL_STOPPED.search(remaining)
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
    text = re.sub(r"称|表示|报道|关于|指出|回应|网传|据悉|据|与|和|及|、", "。", f"{item.title}。{item.snippet}")
    names = set(_ENTITY.findall(text)) - {"工厂", "化工厂", "全厂", "公司"}
    if plant not in names and item.source_name != plant:
        return None
    if names - {plant} and not (len(names) == 2 and plant in names and _SHARED_SUBJECT.search(item.snippet)):
        return None
    # The body can explicitly debunk a claim repeated in its headline. A
    # headline alone cannot supply either a missing state or a missing time.
    body_stance = _stance(item.snippet)
    title_stance = _stance(item.title)
    if title_stance == "insufficient" or (title_stance == "refuted" and body_stance == "supported"):
        return None
    stance = body_stance if item.snippet else title_stance
    if stance not in {"supported", "refuted"}:
        return None
    cutoff = _cutoff(item.snippet or item.title)
    if _CUTOFF.search(item.title) and _cutoff(item.title) != cutoff:
        return None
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
        # An inconsistent publisher cannot become a reliable opposite side
        # simply because a third source repeats one of its accounts.
        supports, refutes = sides["supported"], sides["refuted"]
        if all(
            time is not None and time == other_time and _independent(support, refute)
            for support, time in supports for refute, other_time in refutes
        ):
            return "conflicting", "medium", "同一工厂在同一时点的产线状态存在相反报道。", [supports[0][0], refutes[0][0]]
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
