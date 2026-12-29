from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from backend.app.models.schemas import (
    AnalyzeRequest,
    ClaimItem,
    ClaimResult,
    EvidenceGap,
    EvidenceItem,
    EvidenceSourceType,
    NormalizedEvent,
)
from backend.app.services.claim_correction import annotate_claim_corrections
from backend.app.services.claim_extractor import ACTION_MARKERS, CONNECTOR_SPLIT_PATTERN, OFFICIAL_RESPONSE_MARKERS
from backend.app.services.entity_anchor import (
    ENTITY_PATTERN,
    ENTITY_SUFFIXES,
    candidate_matches_subject_anchors,
    extract_subject_anchors,
    text_contains_subject_mismatch,
)
from backend.app.services.evidence_goals import apply_evidence_goals, is_direct_flight_claim, route_evidence
from backend.app.services.llm_verdict import llm_judge_claims
from backend.app.services.page_fetcher import fetch_page_snippets
from backend.app.services.production_halt import evaluate_production_halt
from backend.app.services.question_intent import detect_trend_topic, is_broad_trend_claim
from backend.app.services.retrieval_models import RetrievalBundle, build_independence_key, looks_like_repost
from backend.app.services.review_scope import review_claim_items, validate_review_claim_scope
from backend.app.services.run_control import check_run_control
from backend.app.services.supplemental_evidence import merge_supplemental_evidence

_SHANGHAI_TZ = timezone(timedelta(hours=8))
# Undated evidence sorts AFTER any dated evidence in recency order — mirrors
# SearchResult.effective_published_dt so the two layers agree on "no date = oldest".
_DATELESS_SENTINEL = datetime(1970, 1, 1, tzinfo=_SHANGHAI_TZ)
_EXPLICIT_CURRENT_MARKERS = ("目前", "现在", "当前", "今天", "今日", "本周", "本月", "今年")
_CURRENT_SERVICE_STATE = re.compile(r"开放|闭馆|开馆|营业|停业|开业|停课|复课|停运|运营|收费|免票|门票|票价|购房资格|限购|预约")
_FREE_PRICE_CLAIM = re.compile(
    r"免票|(?:门票|入馆|入场|参观|入园|入内).{0,6}(?:免费|零元|0元|不收费)|"
    r"(?:免费|零元|0元|不收费)(?:开放|入馆|入场|参观|入园|入内|门票)|不收门票"
)
_FREE_PRICE_EVIDENCE = re.compile(
    r"免票|(?:门票|入馆|入场|参观|入园|入内).{0,6}(?:免费|零元|0元|不收费)|"
    r"(?:免费|零元|0元|不收费)(?:开放|入馆|入场|参观|入园|入内|门票)|"
    r"不收门票|无需购票|无须购票|门票.{0,6}(?:收费|\d+元)"
)
_PAID_ADMISSION_EVIDENCE = re.compile(
    r"不免票|并非免票|不免费|并非免费|非免费|取消免票|停止免票|"
    r"恢复收费|门票.{0,6}(?:收费|\d+元)"
)
_CALENDAR_DATE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?:年|[-/])(\d{1,2})(?:月|[-/])(\d{1,2})(?:日|号)?(?!\d)")


def _has_calendar_date(text: str) -> bool:
    for match in _CALENDAR_DATE.finditer(text):
        try:
            datetime(*(int(value) for value in match.groups()))
        except ValueError:
            continue
        return True
    return False


def _evidence_published_dt(item: EvidenceItem) -> datetime | None:
    """Parse EvidenceItem.published_at (ISO string) to a tz-aware datetime.

    Returns None when absent or unparseable. Mirrors SearchResult.published_dt so
    recency comparisons behave identically whether we hold a SearchResult or the
    EvidenceItem projected from it."""
    if not item.published_at:
        return None
    try:
        parsed = datetime.fromisoformat(item.published_at)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_SHANGHAI_TZ)
    return parsed


# Claim markers that make recency probative: a claim asserting something is the
# *current* state is weakened by evidence that is all stale, so for these we let
# publication time break ties in evidence selection (never the verdict itself).
TIME_SENSITIVE_CLAIM_MARKERS = (
    "最新",
    "近日",
    "近期",
    "刚刚",
    "日前",
    "今日",
    "今天",
    "本月",
    "本周",
    "今年",
    "目前",
    "现在",
    "当前",
    "已经",
    "正式",
    "宣布",
)

CLAIM_NEGATION_MARKERS = (
    "辟谣",
    "不实",
    "否认",
    "系谣言",
    "假消息",
    "并未",
    "未发现",
    "未发布",
    "未安排",
    "未有",
    "没有",
    "不存在",
    "仍在救治",
    "缺少正式来源",
    "无正式来源",
    "来源缺失",
    "来源不完整",
    "无完整正文",
)
EVIDENCE_REFUTING_MARKERS = CLAIM_NEGATION_MARKERS + (
    "只暂停",
    "一条产线",
    "正常运行",
    "其余产线正常",
    "不可能",
    "实为",
    "并非",
    "不再",
    "取消",
    "系伪造",
    "为伪造",
    "不属实",
    "恶意谣言",
    "暂无",
    "不能精确",
    "无法实现",
    "运行正常",
)
WEAK_REFUTING_MARKERS = ("仅", "只有", "部分")
WEAK_REFUTING_CONTEXT_MARKERS = (
    "号线",
    "线路",
    "检修",
    "停运",
    "停课",
    "暂停",
    "产线",
    "门店",
    "班次",
    "运行",
    "营业",
    "恢复",
)
SOURCE_GAP_CLAIM_MARKERS = (
    "缺少正式来源",
    "无正式来源",
    "来源缺失",
    "来源不完整",
    "无完整正文",
    "缺少完整正文",
)
SOURCE_GAP_EVIDENCE_MARKERS = SOURCE_GAP_CLAIM_MARKERS + ("截图", "转发", "聚合页", "无落款", "无来源")
HIGH_TRUST_SOURCE_TIERS = {"S", "A"}
DECISIVE_HIGH_CONFIDENCE_TIER = "S"


def _confidence_bucket(confidence: object) -> str:
    """Collapse a categorical or numeric confidence into high/medium/low."""
    if isinstance(confidence, (int, float)):
        if confidence >= 0.8:
            return "high"
        if confidence >= 0.5:
            return "medium"
        return "low"
    if confidence in {"high", "medium", "low"}:
        return str(confidence)
    return "low"


# Deterministic verdict+confidence -> P(true) mapping for the zero-LLM fast path.
# These are coarse, rule-derived numbers (no world knowledge), so they are always
# tagged basis="evidence" when a grounded verdict backs them, and basis="prior"
# for insufficient (no information -> 50/50 midpoint, not a knowledge claim).
_COARSE_PROBABILITY_TABLE = {
    "supported": {"high": 90.0, "medium": 75.0, "low": 62.0},
    "refuted": {"high": 10.0, "medium": 22.0, "low": 32.0},
}


def coarse_truth_probability(
    verdict: str, confidence: object, *, has_evidence: bool = True
) -> tuple[float, str]:
    """Map a rule verdict+confidence to a coarse P(true) and its basis.

    Used only by the fast path, which never invokes an LLM: it turns the existing
    verdict/confidence into a number without pretending to have common-sense
    judgement. ``conflicting`` and ``insufficient`` both center on 50 — the former
    because sources disagree (evidence-backed), the latter because we simply have
    no information (prior)."""
    bucket = _confidence_bucket(confidence)
    if verdict in _COARSE_PROBABILITY_TABLE:
        probability = _COARSE_PROBABILITY_TABLE[verdict][bucket]
        basis = "evidence" if has_evidence else "prior"
        return probability, basis
    if verdict == "conflicting":
        return 50.0, "evidence" if has_evidence else "prior"
    # insufficient / unknown: no information -> honest 50/50, prior basis.
    return 50.0, "prior"
QUANTITY_TOKEN_PATTERN = re.compile(
    r"\d+(?:\.\d+)?%|\d+(?:\.\d+)?(?:万|亿)?(?:元|人|名|例|起|条|线|艘|班|个|年|月|天|小时|分钟)"
)
QUANTITATIVE_CORRECTION_MARKERS = ("并非", "实际", "而是", "仅为", "最高", "不超过", "更正")
# Compare measurements, not bags of number strings. Attribute families are
# intentionally conservative: unrecognized quantities do not establish a
# contradiction by themselves. The ordinary evidence alignment still runs.
_MEASUREMENT = re.compile(
    r"(?P<value>\d+(?:\.\d+)?)\s*(?P<scale>百|千|万|亿)?\s*"
    r"(?P<unit>%|元|人|名|位|例|起|条线|条|艘|班|个|家|栋|天|小时|分钟)"
)
_MEASUREMENT_ATTRIBUTES = (
    ("recruitment", r"招聘|招收|招募|招了|招(?=\d)"),
    ("layoffs", r"裁员|裁减|解雇"),
    ("injuries", r"受伤|伤者|伤员"),
    ("deaths", r"死亡|遇难|死者"),
    ("cases", r"确诊|病例|感染"),
    ("staff", r"员工|职工|在职|共有"),
    ("salary", r"工资|薪资|薪酬|月薪|年薪|日薪|时薪"),
    ("price", r"票价|售价|价格|门票|收费"),
    ("revenue", r"营收|营业收入|销售额"),
    ("profit", r"净利润|利润"),
)
_MEASUREMENT_ACTION = re.compile("|".join(f"(?P<a{i}>{pattern})" for i, (_, pattern) in enumerate(_MEASUREMENT_ATTRIBUTES)))
_MEASUREMENT_SCOPE = re.compile(r"新增|累计|总人数|总数|合计|共有|全职|兼职")
_MEASUREMENT_TIME = re.compile(
    r"(?:19|20)\d{2}(?:年(?:\d{1,2}月(?:\d{1,2}[日号])?)?|[-/]\d{1,2}[-/]\d{1,2})"
    r"|\d{1,2}时(?:\d{1,2}分)?"
)
_MEASUREMENT_PERIOD = re.compile(r"月薪|年薪|日薪|时薪|每月|每年|每日|每小时")
_MEASUREMENT_BOUND = re.compile(r"最高|最多|不超过|至多|最低|至少|不少于|超过|多于|不足|少于")
_MEASUREMENT_NOISE = re.compile(
    r"招聘规模|招聘人数|招聘数量|规模|人数|数量|总人数|总数|实际|事实上|目前|本次|本轮|"
    r"新增|累计|合计|共有|截至|截止|已确认|确认|据称|网传|宣布|此前|传闻|消息|"
    r"今日|今天|现已|已经|正式|应为|仅为|更正为|而是|最高|最多|不超过|最低|至少|"
    r"明确表示|表示|没有|并未|尚未|并非|否认|"
    r"在|于|为|的|了|共|有|是|\s|[：:、]"
)


# A statement about publishing a plan has a different predicate from carrying it out.
# Match the action next to the percentage, within the same clause.
_LAYOFF_PLAN_DENIAL = re.compile(
    r"(?P<subject>.+?)(?:回复称|回应称|表示|称)?(?:尚未|并未|未曾|未|没有)"
    r"(?:发布|公布|宣布|有)(?:任何)?\s*$"
)
_LAYOFF_UNCONFIRMED = re.compile(
    r"(?:尚|仍)?(?:未|没有|无法|不能|待)(?:经|获(?:得)?)?(?:确认|核实|证实)|仍在核实|(?:尚|仍)?无定论"
)
_LAYOFF_ANNOUNCEMENT = re.compile(
    r"(?:否认|没有|并未|尚未|未曾|未)?(?:已经|已|正式)?(?:宣布|发布|公布)(?:了)?\s*$"
)
_LAYOFF_EXECUTION = re.compile(
    r"(?:(?:否认(?:已经|已)?|尚未|并未|未曾|未|没有|已经|已)(?:实际|执行|实施)?|实际|执行|实施)\s*$"
)
_LAYOFF_NOT_EXECUTED = re.compile(
    r"(?:但|但仍|却)?(?:否认(?:已经|已)?|尚未|并未|未曾|未|没有)(?:执行|实施)(?:该计划|该安排)?\s*$"
)
_LAYOFF_REFERENCE = re.compile(
    r"(?:但|不过|然而|却)?(?:该|这一|这条|此|上述|相关)?(?:说法|消息|传言|报道|传闻|比例|数字)"
)
_LAYOFF_FOLLOWUP = re.compile(r"(?:该|本)?公司(?:回应|表示|称)?(?:已|已经)?")
_LAYOFF_CONTRAST = ("而非", "而不是", "而是")


def _layoff_followup(clause: str, context: str) -> str:
    """Limit a qualification to the preceding percentage, before any new assertion."""
    clause = clause.strip()
    reference = _LAYOFF_REFERENCE.match(clause)
    if reference:
        detail = clause[reference.end():]
        # Match the object being verified before treating “裁员” as a new action.
        # A date or approval step within the report does not qualify the count.
        if detail.startswith(("中", "的")):
            target = re.match(r"中?的(?:真实性|真伪|(?:具体)?(?:裁员)?(?:比例|数字))", detail)
            if not target:
                return ""
            detail = detail[target.end():].lstrip()
            # A nested detail belongs to the percentage, but qualifies a different fact.
            if detail.startswith(("中", "的")):
                return ""
            clause = detail
    if _MEASUREMENT.search(clause) or _MEASUREMENT_ACTION.search(clause):
        return ""
    if context and clause.startswith(context):
        return clause[len(context):]
    if reference:
        return detail
    company = _LAYOFF_FOLLOWUP.match(clause)
    if company:
        return clause[company.end():]
    if _LAYOFF_UNCONFIRMED.match(clause.removeprefix("但")) or _LAYOFF_NOT_EXECUTED.fullmatch(clause):
        return clause
    return ""


def _postposed_layoff_actor(suffix: str, following: str) -> str | None:
    """Resolve the positive member of an explicit contrast before attributing a count."""
    actor = re.fullmatch(r"的?(是|不是|并非)(.*)", suffix.strip())
    if not actor:
        return None
    value = actor[2]
    if following.strip().startswith(_LAYOFF_CONTRAST):
        value += following.strip()
    if actor[1] == "是":
        positive, *excluded = re.split(r"而非|而不是", value)
    else:
        negative, separator, positive = value.partition("而是")
        if not separator:
            return ""
        excluded = [negative]
    if not ENTITY_PATTERN.fullmatch(positive) or len(excluded) > 1:
        return ""
    if excluded and (not ENTITY_PATTERN.fullmatch(excluded[0]) or positive == excluded[0]):
        return ""
    return positive


def _layoff_speaker(clause: str) -> str:
    """Only an explicitly named speaker can bind an omitted subject in the next clause."""
    frame = re.fullmatch(r"(?:随后|次日)?(.+?)(?:表示|通报|说明|回应|称)", clause.strip())
    return frame[1] if frame and ENTITY_PATTERN.fullmatch(frame[1]) else ""


def _execution_denial_still_applies(remainder: str, context: str, *, generic_issuer: bool) -> bool:
    """A later update can invalidate the denial without establishing the percentage."""
    denied = True
    same_issuer = True
    new_plan = False
    second_layoff_plan = False
    speaker = ""
    foreign_actor = False
    parts = re.split(r"[，,；;]|(?<=。)", remainder)
    for index, part in enumerate(parts):
        text = part.removesuffix("。").strip()
        previous_speaker = speaker
        speaker = "" if part.endswith("。") else _layoff_speaker(text)
        previous_foreign_actor, foreign_actor = foreign_actor, False
        if previous_foreign_actor and text.startswith(_LAYOFF_CONTRAST):
            foreign_actor = True
            continue
        if _LAYOFF_UNCONFIRMED.search(text):
            # An adjacent qualification of a named foreign count cannot qualify the original denial.
            if previous_foreign_actor and context not in text and not re.search(r"否认|原计划", text):
                continue
            return False
        if not text:
            continue
        frame = re.match(
            rf"(?:随后|次日)?(?:{re.escape(context)}的?|(?:该|本)?公司)?(?:随后|次日)?"
            r"(?:表示|称|证实|确认|核实)?(?:公司)?(?:随后|次日)?", text,
        )
        predicate = text[frame.end():]
        if context and context in text[:frame.end()]:
            same_issuer = True
        other_issuer = ENTITY_PATTERN.search(predicate) or re.search(r"(?:公司|企业)(?:表示|称|否认|证实|确认)", predicate)
        if previous_speaker and previous_speaker != context and context not in text[:frame.end()]:
            other_issuer = True
        if other_issuer:
            same_issuer = False
        # Only an explicitly different issuer in this clause can exclude its count.
        # A preceding foreign issuer cannot resolve a later omitted subject.
        if "裁员" in predicate and (count := _MEASUREMENT.search(predicate)):
            following = parts[index + 1].removesuffix("。") if index + 1 < len(parts) and not part.endswith("。") else ""
            actor = _postposed_layoff_actor(predicate[count.end():], following)
            if actor is not None:
                other_issuer = bool(actor and actor != context)
                foreign_actor = other_issuer
            if not other_issuer or generic_issuer:
                return False
        if other_issuer or text.startswith(("此前", "去年")):
            continue
        if re.fullmatch(r"(?:已|已经)?(?:宣布|公布|发布).+计划", predicate):
            new_plan = True
            second_layoff_plan = predicate.endswith("第二份裁员计划")
        if second_layoff_plan:
            predicate = predicate.replace("第一份裁员计划", "原计划")
        # Repeating the issuer does not identify which of its plans is meant.
        # Only an explicit reference to the original plan can restore that link.
        stage = r"(?:第[一二三四五六七八九十百零两\d]+|首个?|(?:最[初后]|[上下])(?:一个)?)阶段"
        portion = r"一?部分(?:内容)?"
        extent = rf"(?:中?的)?(?:{portion}|{stage}(?:中?的{portion})?)"
        if new_plan and not re.search(rf"^原计划|原计划(?:{extent})?$", predicate):
            continue
        plan = r"(?:该计划|该安排|本次裁员计划|该裁员计划|原计划)"
        if _LAYOFF_EXECUTION.search(predicate):
            # A terminal verb may describe an approval step, not the layoff.
            if re.fullmatch(rf"{plan}(?:的{stage})?的(?:部分)?审批流程(?:已|已经)?(?:执行|实施)", predicate):
                continue
            return False
        if re.match(plan, predicate):
            predicate = re.sub(rf"^{plan}(?:随后|次日)?", "", predicate) + "该计划"
        # Reports of execution also make the original denial unsafe to infer.
        update = re.sub(r"^有(?:消息|报道)称", "", predicate)
        if re.fullmatch(rf"(?:已|已经)?(?:部分)?(?:执行|实施|落实)(?:了)?{plan}"
                        rf"(?:了|{extent})?", update):
            denied = False
        elif re.fullmatch(r"(?:已|已经)完成(?:部分)?裁员", update):
            denied = False
        elif (same_issuer and re.search(r"随后|次日", text[:frame.end()])
              and re.fullmatch(rf"(?:否认(?:已|已经)?|(?:仍|尚)?未|并未)(?:执行|实施){plan}", predicate)):
            # A later denial must identify this plan and still belong to its issuer.
            denied = True
    return denied


def _measurement_context(text: str) -> str:
    return _MEASUREMENT_NOISE.sub("", _MEASUREMENT_TIME.sub("", text)).strip()


@dataclass(frozen=True)
class _Measurement:
    value: Decimal
    unit: str
    attribute: str
    scope: frozenset[str]
    context: str
    time: tuple[tuple[int, ...], ...]
    period: str
    bounded: bool
    corrected: bool
    denied: bool
    layoff_action: str = ""
    not_executed: bool = False
    separate_assertion: bool = False


def _measurements(
    text: str, *, default_context: str = "", title_issuers: tuple[str, ...] = (),
) -> list[_Measurement]:
    measurements = []
    pending_plan_denial = False
    layoff_issuers = set(title_issuers)
    if default_context:
        layoff_issuers.add(default_context)
    sentences = re.split(r"[。！？!?\n]", text.rstrip("。！？!?\n "))
    for sentence_index, sentence in enumerate(sentences):
        clauses = re.split(r"[，,；;]", sentence)
        sentence_start = len(measurements)
        inherited: _Measurement | None = None
        sentence_time: tuple[tuple[int, ...], ...] = ()
        statement_context = ""
        for index, clause in enumerate(clauses):
            matches = list(_MEASUREMENT.finditer(clause))
            if not matches:
                if layoff_issuers and re.search(r"裁员|执行|实施|落实", clause):
                    issuer = ENTITY_PATTERN.match(re.sub(r"^(?:随后|次日)", "", clause.strip()))
                    if issuer:
                        layoff_issuers.add(issuer.group())
                # An intervening screenshot disclaimer does not settle whether the
                # denial itself was verified. Stop at a new measured assertion.
                if pending_plan_denial:
                    previous = measurements[-1]
                    qualification = _layoff_followup(clause.strip().removeprefix("否认声明"), previous.context)
                    if _LAYOFF_UNCONFIRMED.search(qualification):
                        measurements[-1] = replace(previous, layoff_action="uncertain")
                        pending_plan_denial = False
                    elif _MEASUREMENT_ACTION.search(clause):
                        pending_plan_denial = False
                dates = tuple(tuple(map(int, re.findall(r"\d+", value)))
                              for value in _MEASUREMENT_TIME.findall(clause))
                if dates:
                    sentence_time = dates
                if re.search(r"(?:表示|通报|说明|宣布|回应)\s*$", clause):
                    statement_context = _measurement_context(re.sub(r"(?:通报|说明|回应)\s*$", "", clause))
                continue
            actions = list(_MEASUREMENT_ACTION.finditer(clause))
            for measurement_index, match in enumerate(matches):
                start = matches[measurement_index - 1].end() if measurement_index else 0
                end = matches[measurement_index + 1].start() if measurement_index + 1 < len(matches) else len(clause)
                local_actions = [action for action in actions if start <= action.start() < end]
                nearest = min(local_actions, key=lambda action: min(
                    abs(action.end() - match.start()), abs(action.start() - match.end())
                ), default=None)
                # Role nouns within a recruitment phrase are objects, whereas
                # "招聘结束后员工2000人" describes a different population.
                recruitment = next((action for action in local_actions if action.lastgroup == "a0"), None)
                if nearest and nearest.lastgroup == "a5" and recruitment and re.fullmatch(
                    r"新?", clause[recruitment.end():nearest.start()]
                ):
                    nearest = recruitment
                # Generic "共有5人受伤" takes the explicit following predicate.
                if nearest and nearest.group() == "共有":
                    following_action = next((action for action in local_actions
                                             if action.start() >= match.end()), None)
                    nearest = following_action or nearest
                attribute = _MEASUREMENT_ATTRIBUTES[int(nearest.lastgroup[1:])][0] if nearest else ""
                prefix_end = nearest.start() if nearest and nearest.start() < match.start() else match.start()
                if nearest and nearest.start() < match.start():
                    # Adjacent synonyms can form one predicate ("确诊病例").
                    # Do not turn the earlier synonym into a subject qualifier
                    # merely because the last synonym is closest to the number.
                    for action in reversed(local_actions):
                        if action.lastgroup == nearest.lastgroup and action.end() == prefix_end:
                            prefix_end = action.start()
                prefix = clause[start:prefix_end]
                follows_layoff = (attribute == "layoffs" and match.group("unit") == "%"
                                  and inherited is not None and inherited.attribute == "layoffs" and inherited.unit == "%")
                if follows_layoff:
                    # A conjunction does not introduce a new company. Preserve an
                    # explicit subject after it, if present.
                    prefix = re.sub(r"^\s*(?:但是|但|不过|然而|却)\s*", "", prefix)
                # Limit correction/polarity to this measurement's relation.
                next_action = min((action.start() for action in actions
                                   if action.start() >= match.end() and action != nearest), default=end)
                local_end = min(end, next_action)
                local = clause[start:local_end]
                correction = any(marker in local for marker in QUANTITATIVE_CORRECTION_MARKERS)
                context = _measurement_context(prefix)
                inherited_correction = not attribute and correction and not context and inherited is not None
                if follows_layoff and correction and re.fullmatch(r"(?:裁员比例)?更正(?:为|至)?\s*", prefix):
                    # A repeated unit label after the percentage still belongs to
                    # the preceding announcement, including its time and scope.
                    inherited_correction = bool(re.match(r"\s*裁员(?:比例|计划|安排)", clause[match.end():local_end]))
                if inherited_correction:
                    attribute = inherited.attribute
                # Unknown predicates retain their literal relation rather than
                # disappearing and permitting a later lexical-support shortcut.
                if not attribute:
                    attribute = "literal"
                    if statement_context and statement_context not in context:
                        context = statement_context + context
                dates = tuple(tuple(map(int, re.findall(r"\d+", value)))
                              for value in _MEASUREMENT_TIME.findall(local))
                time = dates or sentence_time
                scope = frozenset("total" if value in {"总人数", "总数", "合计", "共有"} else value
                                  for value in _MEASUREMENT_SCOPE.findall(local))
                periods = _MEASUREMENT_PERIOD.findall(local)
                period = {"月薪": "month", "每月": "month", "年薪": "year", "每年": "year",
                          "日薪": "day", "每日": "day", "时薪": "hour", "每小时": "hour"}.get(periods[-1], "") if periods else ""
                if context in {"公司", "该公司", "本公司", "该机构", "本机构"} and default_context:
                    context = default_context
                elif not context:
                    context = inherited.context if inherited else default_context
                if inherited_correction:
                    time = time or inherited.time
                    scope = scope or inherited.scope
                    period = period or inherited.period
                following = clauses[index + 1] if index + 1 < len(clauses) else ""
                if not _MEASUREMENT.search(following) and not _MEASUREMENT_ACTION.search(following):
                    correction |= bool(re.fullmatch(r"\s*(?:并非|不是|更正)[^，,。]{0,16}(?:传闻|数字|说法|数量)[^，,。]*", following))
                denied = bool(re.search(r"传言不实|报道有误|消息不实|并非|不属实|不是|没有|并未", local))
                if attribute == "recruitment" and len(matches) == 1:
                    # A report denial attaches to the adjacent count, even when
                    # a different employer is mentioned later in the same item.
                    report = following
                    if not report and sentence_index + 1 < len(sentences):
                        report = re.split(r"[，,；;]", sentences[sentence_index + 1], maxsplit=1)[0]
                    denied |= bool(_REPORT_DENIAL.fullmatch(report.strip()))
                    issuer = rf"(?:{re.escape(context)}|本公司|该公司|公司)"
                    company_denial = rf"(?:随后|后)?{issuer}(?:随后|明确)?否认(?:了)?(?:{_REPORT_REFERENCE.pattern})?"
                    denied |= bool(re.fullmatch(company_denial, report.strip()))
                    denied |= bool(re.fullmatch(company_denial, clause[match.end():local_end].strip()))
                    if prefix.endswith("否认"):
                        denied = True
                        if inherited and context in {"公司", "本公司", "该公司"}:
                            context = inherited.context
                scale = {None: 1, "百": 100, "千": 1000, "万": 10000, "亿": 100000000}[match.group("scale")]
                unit = match.group("unit")
                unit = "person" if unit in {"人", "名", "位"} else unit
                layoff_action = ""
                pending_plan_denial = False
                if attribute == "layoffs" and unit == "%":
                    plan = re.fullmatch(r"\s*裁员(?:计划|安排)\s*", clause[match.end():local_end])
                    denial = _LAYOFF_PLAN_DENIAL.fullmatch(prefix) if plan else None
                    announcement = _LAYOFF_ANNOUNCEMENT.search(prefix)
                    execution = _LAYOFF_EXECUTION.search(prefix)
                    if inherited_correction:
                        layoff_action = inherited.layoff_action
                    elif denial:
                        layoff_action = "announcement"
                        context = _measurement_context(denial.group("subject"))
                        denied = True
                    elif announcement:
                        layoff_action = "announcement"
                        context = _measurement_context(prefix[:announcement.start()]) or context
                        denied = announcement.group().startswith(("未", "尚未"))
                    elif plan and prefix.endswith("没有"):
                        layoff_action = "announcement"
                    elif execution:
                        layoff_action = "execution"
                        subject = _measurement_context(prefix[:execution.start()])
                        qualified_subject = subject.startswith(("次日", "随后"))
                        subject = re.sub(r"^(?:次日|随后)", "", subject)
                        # A postposed actor takes precedence over the speaker of the report.
                        actor = _postposed_layoff_actor(clause[match.end():local_end], following)
                        if actor is not None:
                            # Negation inside the contrast applies to the excluded company.
                            local = clause[start:match.end()]
                            denied = bool(re.search(r"没有|并未|并非|不是", local))
                            if following.strip().startswith(_LAYOFF_CONTRAST):
                                following = clauses[index + 2] if index + 2 < len(clauses) else ""
                            subject = actor
                            qualified_subject = not subject
                        elif not subject and index:
                            subject = _layoff_speaker(clauses[index - 1])
                        if not subject or subject in {"公司", "本公司", "该公司"}:
                            # A new sentence cannot borrow the headline issuer after a subject switch.
                            if len(layoff_issuers) > 1 or qualified_subject:
                                context = ""
                                layoff_action = "uncertain"
                            elif follows_layoff:
                                context = inherited.context
                            else:
                                context = default_context or subject
                        else:
                            context = subject
                        denied |= execution.group().startswith(("否认", "尚未", "未"))
                    if follows_layoff and context in {"公司", "本公司", "该公司"}:
                        context = inherited.context
                    if context and context not in {"公司", "本公司", "该公司"}:
                        layoff_issuers.add(context)
                    # Reuse the sentence-level rebuttal vocabulary within the measured
                    # assertion. A comment on implementation does not negate publication.
                    qualifier = _layoff_followup(following, context)
                    if layoff_action == "execution" and not following and sentence_index + 1 < len(sentences):
                        next_clause = re.split(r"[，,；;]", sentences[sentence_index + 1], maxsplit=1)[0].strip()
                        if _LAYOFF_REFERENCE.match(next_clause):
                            qualifier = _layoff_followup(next_clause, context)
                    assertion = local + qualifier
                    if layoff_action == "announcement":
                        assertion = _LAYOFF_NOT_EXECUTED.sub("", assertion)
                    denied |= any(marker in assertion for marker in EVIDENCE_REFUTING_MARKERS)
                    if _LAYOFF_UNCONFIRMED.search(assertion) or (
                        not denied and ("网传" in local or "据称" in local)
                    ):
                        layoff_action = "uncertain"
                    if inherited_correction and layoff_action == "uncertain":
                        measurements[-1] = replace(inherited, layoff_action="uncertain")
                    pending_plan_denial = denial is not None and layoff_action == "announcement"
                # Only a later statement about execution or verification can
                # qualify an unnumbered execution denial. Ignore unrelated text.
                not_executed = False
                if layoff_action == "announcement" and not denied:
                    following_denial = _LAYOFF_NOT_EXECUTED.fullmatch(qualifier)
                    if following_denial or _LAYOFF_NOT_EXECUTED.search(local):
                        start_followup = index + (2 if following_denial else 1)
                        remainder = "。".join(["，".join(clauses[start_followup:]), *sentences[sentence_index + 1:]])
                        not_executed = _execution_denial_still_applies(
                            remainder, context, generic_issuer=bool(following_denial and _LAYOFF_FOLLOWUP.match(following)),
                        )
                separate_assertion = layoff_action == "announcement" and bool(_LAYOFF_NOT_EXECUTED.search(following))
                current = _Measurement(Decimal(match.group("value")) * scale,
                                       unit, attribute, scope, context, time, period,
                                       bool(_MEASUREMENT_BOUND.search(local)), correction, denied,
                                       layoff_action, not_executed, separate_assertion)
                if (attribute == "recruitment" and prefix.endswith("否认") and inherited
                        and inherited.value == current.value and _same_measurement_relation(inherited, current)):
                    # A repeated count under an explicit denial retracts its adjacent mention.
                    measurements[-1] = replace(inherited, denied=True)
                if (inherited_correction and layoff_action == "announcement" and not denied
                        and current.value != inherited.value and _same_measurement_relation(inherited, current)):
                    # The earlier value is quoted for correction, not another live figure.
                    measurements[-1] = replace(inherited, denied=True)
                measurements.append(current)
                inherited = current
        # Only separate predicates within the same sentence. A denial elsewhere
        # in the item must not promote an otherwise unconfirmed match to support.
        layoffs = [i for i in range(sentence_start, len(measurements)) if measurements[i].layoff_action]
        if len(layoffs) > 1 and any(measurements[i].denied or measurements[i].layoff_action == "uncertain"
                                    for i in layoffs):
            for i in layoffs:
                measurements[i] = replace(measurements[i], separate_assertion=True)
    return measurements


def _item_measurements(item: EvidenceItem) -> list[_Measurement]:
    title_measurements = _measurements(item.title)
    contexts = {measurement.context for measurement in title_measurements}
    default_context = next(iter(contexts)) if len(contexts) == 1 else ""
    title_subjects = extract_subject_anchors(item.title)
    if not default_context and len(title_subjects) == 1:
        default_context = title_subjects[0]
    # A headline can name several companies even when only one has a percentage.
    # Strip the inquiry attribution and announcement verb before counting issuers.
    title = re.sub(r"^[^，。；：]{1,12}问询后", "", item.title)
    title = re.sub(r"(?:已经|已)?(?:宣布|公布|发布)裁员", "裁员", title)
    company_references = {"公司", "该公司", "本公司"}
    title_issuers = tuple(name for name in extract_subject_anchors(title) if name not in company_references)
    body = _measurements(item.snippet, default_context=default_context, title_issuers=title_issuers)
    if any(m.layoff_action and m.context in company_references for m in body):
        subjects = set(title_issuers).union(extract_subject_anchors(item.snippet)) - company_references
        if item.source_tier == "S" and item.source_name:
            subjects.add(item.source_name)
        if len(subjects) == 1:
            company = subjects.pop()
            body = [replace(m, context=company) if m.layoff_action and m.context in company_references else m
                    for m in body]

    # A headline can repeat the claim that the body denies or leaves unconfirmed.
    qualified = {(m.context, m.value, m.time, m.scope) for m in body
                 if m.layoff_action == "uncertain" or (m.layoff_action == "announcement" and m.denied)}
    measurements = [m for m in title_measurements if not (
        m.layoff_action == "announcement" and not m.denied and (m.context, m.value, m.time, m.scope) in qualified
    )] + body
    # Keep one parsed measurement per numeric token. Only evidence comparison
    # needs the implied execution denial alongside the announcement.
    return measurements + [replace(m, layoff_action="execution", denied=True, corrected=False, not_executed=False)
                           for m in measurements if m.not_executed]


def _layoff_percentage_signals(
    expected: _Measurement, item: EvidenceItem, supports: bool, refutes: bool, claim_is_negative: bool,
) -> tuple[bool, bool]:
    measurements = _item_measurements(item)
    if not expected.layoff_action and not any(m.layoff_action for m in measurements):
        return supports, refutes
    same = [m for m in measurements if _same_measurement_relation(expected, m)
            and not m.bounded and m.value == expected.value]
    if not same:
        return False, False
    if not expected.layoff_action:
        executions = [m for m in same if m.layoff_action == "execution"]
        if not executions:
            # A bare percentage must not borrow the announcement's polarity when
            # the execution figure has no identifiable issuer.
            if any(m.layoff_action == "uncertain" and not m.context for m in measurements):
                return False, False
            return supports, refutes
        same = executions
    # A bare match only establishes comparability. Recompute only for a direct
    # denial or an assertion separated from another predicate in its sentence.
    if not any(m.denied or m.not_executed or m.separate_assertion for m in same):
        return supports, refutes
    negative = any(m.denied for m in same)
    positive = any(not m.denied for m in same)
    return (negative, positive) if claim_is_negative or expected.denied else (positive, negative)


def _same_measurement_relation(expected: _Measurement, actual: _Measurement) -> bool:
    if expected.attribute == "layoffs" and expected.unit == "%":
        if actual.layoff_action == "uncertain" or expected.layoff_action == "uncertain":
            return False
        if expected.layoff_action:
            if expected.layoff_action != actual.layoff_action or expected.context != actual.context:
                return False
        elif actual.layoff_action == "announcement" and actual.denied:
            return False
    # Missing scope, date or period is uncertainty, not a wildcard. Named
    # contexts must align locally; a different entity elsewhere in the document
    # cannot borrow the claim subject from the first sentence.
    return (actual.unit == expected.unit and actual.attribute == expected.attribute
            and actual.scope == expected.scope and actual.time == expected.time
            and actual.period == expected.period
            and bool(expected.context) and expected.context in actual.context)


SUPERSESSION_MARKERS = (
    "不再",
    "现行",
    "最新规定",
    "正式实施",
    "开始施行",
    "截图来自",
    "旧闻",
    "运行正常",
)
SUPERSESSION_EFFECTIVE_DATE_PATTERN = re.compile(
    r"自.{0,24}(?:起|开始|施行|实施)"
)
RESOLUTION_CLAIM_MARKERS = (
    "已经解决",
    "彻底解决",
    "完全恢复",
    "恢复正常",
    "没有问题",
    "不存在问题",
    "问题不大",
    "消息不实",
    "传闻不实",
)
ONGOING_UNCERTAINTY_MARKERS = (
    "仍在核查",
    "正在核查",
    "已进场核查",
    "调查中",
    "仍在调查",
    "异味持续",
    "仍有投诉",
    "居民仍称",
    "生命体征平稳",
    "仍在救治",
    "尚未恢复",
)
CONTEXT_ONLY_MARKERS = ("回应", "传闻", "传言", "网传", "热议", "消息", "报道")
POSITIVE_ASSERTION_MARKERS = ("确认", "证实", "停业", "停产", "暂停", "整改", "发现", "受伤", "送医", "去世", "入院", "恢复")
FULL_SCOPE_CLAIM_MARKERS = ("完全", "全面", "全部", "整体")
UNRELIABLE_ANCHOR_MARKERS = ("确认", "存在", "已经", "标题", "摘要", "来源", "时间", "原始问题", "第一次检索后")
SUBJECT_DISCLAIMER_MARKERS = (
    "another patient",
    "another person",
    "another case",
    "another creator",
    "another influencer",
    "not the same",
    "does not confirm",
    "not confirm",
    "without verifying",
    "不是同一",
    "并非同一",
    "另一位",
    "另一起",
    "无法确认",
    "未能确认",
)
STRONG_OVERLAP_TERMS = {
    "停产",
    "停业",
    "停课",
    "停航",
    "裁员",
    "去世",
    "死亡",
    "脑出血",
    "中毒",
    "受伤",
    "暂停",
    "辟谣",
    "否认",
    "声明",
    "整改",
}
TIER_PRIORITY = {"S": 0, "A": 1, "B": 2, "C": 3}
_CONDITION = re.compile(r"若|如果|假如|倘若|一旦|假设|要是|只有.+才")
_EVENT_ALIASES = (("举办", "举行"), ("恢复", "重启"), ("开设", "设立"))
_STOP_CLASSES = re.compile(r"停课[了过]?|停止[了过]?上课")
_SCHOOL_NAME = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]{2,24}?(?:中学|小学|学校|大学|[一二三四五六七八九十0-9]+中)")
_SCHOOL_WEEK = re.compile(r"[上下本](?:周|星期)")
_SCHOOL_CLOSURE = re.compile(
    rf"(?P<school>{_SCHOOL_NAME.pattern})(?:将|会|计划|预计)?(?:从|自|于)?"
    rf"(?P<week>{_SCHOOL_WEEK.pattern})(?:起|开始)?(?:将|会)?(?:全面|全校)?{_STOP_CLASSES.pattern}"
)
_EVENT_OUTCOME = re.compile(
    r"(?:在(?:本|上|下|这|那)(?:周|月|年|季度|学期)内?)?"
    r"(?:正式|实际|真正|如期|最终|成功|顺利|完全|及时|按期)?(?:得到|得以)?"
    r"(?:发生|实现|成真|落实|举行|举办|开展|实施|执行|落地|兑现|达成)"
    r"(?:过(?:任何一次)?|到位)?"
)
_UNCONFIRMED = re.compile(
    r"(?:得到|获得|获|被)?(?:官方|校方|学校|院方|医院)?(?:正式|明确)?(?:证实|确认|核实)(?:过)?"
)
_OTHER_ACTION_WITH_OBJECT = re.compile(
    r"(?:正式|实际|真正|如期|最终|成功|顺利|及时)?"
    r"(?P<action>影响|要求|让|促成|增加|增设|扩建|安排|组织|举行|举办|取消|关闭|开设|恢复|提供|发布|调整"
    r"|(?:向[^，,]+?)?收取|改变|延长|占用|限制).+"
)
_REPORT_HEAD = r"(?:消息|报道|说法|传闻|传言|一事|此事)"
# An atomic connector prevents a failed predicate check from retrying only part of 并且.
_REPLY_JOIN = r"(?>(?:并且|并(?!购|非|不)|且)(?:同时)?|同时)"
_FACT_SUFFIX = rf"(?:的|这一)事实(?=$|[，,：:、\s]|{_REPLY_JOIN})"
_EVENT_NOUN_SUFFIX = rf"(?:的?{_REPORT_HEAD}|{_FACT_SUFFIX})"
_REPORT_QUALIFIER = re.compile(
    rf"(?:{_REPORT_HEAD})?(?:尚未|未|未经|尚待|有待|待)"
    r"(?:得到|获得|获|经|被)?(?:官方|校方|学校|院方|医院)?(?:正式|明确)?(?:证实|确认|核实)"
    rf"|{_REPORT_HEAD}是假的"
)
# Anchor the qualification to the report and its verification predicate.
# Modifiers and the verifying party may intervene between them.
_REPORT_CHECK = re.compile(rf"{_REPORT_HEAD}[^，,]*[未待无][^，,]*(?:证实|核实|确认)$")
_REPORT_REFERENCE = re.compile(rf"(?:这|此|该|上述|以上|相关)?{_REPORT_HEAD}")
_EVENT_REFERENCE = re.compile(rf"{_REPORT_REFERENCE.pattern}|{_FACT_SUFFIX}")
_DENIAL_SUFFIX = r"(?:并?不(?:属)?实|(?:系|为|是|纯属|属于|属)(?:恶意)?谣言|(?:系|为|是)假消息|是假的|有误)"
_REPORT_DENIAL = re.compile(rf"{_REPORT_REFERENCE.pattern}{_DENIAL_SUFFIX}")
# A bare reply can refer to the immediately preceding closure. A denial with
# its own object, school or week must be evaluated separately.
_SCHOOL_REPLY = re.compile(
    rf"(?:校方|该校)(?:(?:回应称|表示|称){_REPORT_REFERENCE.pattern}(?:不实|不属实)"
    r"|(?:已|明确|正式)?(?:否认|辟谣))(?=[，,]|$)"
)
# A relative clause can end in a complete verb-object pair before 的.
# In 参加了学校的学生代表大会, the possessive instead belongs to the object.
_FOLLOWUP_PREDICATE = re.compile(
    r"(?:(?:发放|分发)了?(?:资料|图书|讲义|手册|教材|宣传册|纪念品)"
    r"|(?:参加|参与|观摩)(?P<completed>了)?[^，,的]*(?:演练|座谈会|研讨会|培训))$"
)

_FOLLOWUP_DENIAL = re.compile(
    r"(?:校方|学校|院方|医院)?(?:表示|称|明确表示|确认)?也?(?:并未|未|没有|否认)(?:曾)?(.+)"
)
_FEE_OBJECT = r"(?:报名|材料|学|培训|讲座|额外)?费(?:用)?"
_COMPOUND_CLAIM = re.compile(r"[，,；;、]|和|与|及|" + CONNECTOR_SPLIT_PATTERN.pattern)
_SHARED_SUBJECT = re.compile(r"和|与|及|、|均|共同|都|分别")
# Only recognize 未 directly before the matched predicate, never inside a noun.
_EVENT_NEGATION = r"(?:(?:并|尚|仍|暂)?未(?!来|成年)(?:曾)?|没有)"
_EVENT_TIME = r"(?:目前|现在|当前|现)?(?:已经|已|确已|业已)?"
_EVENT_MODIFIERS = rf"{_EVENT_TIME}(?P<negative>{_EVENT_NEGATION})?(?:正式)?"
_QUOTATION_VERB = r"(?:转载|引用|转述|引述|转引|转发|援引)"
_EVENT_QUOTATION = re.compile(rf"{_QUOTATION_VERB}{_EVENT_MODIFIERS}$")
_EVENT_DENIAL = re.compile(rf"{_EVENT_NEGATION}$")
_EVENT_UNCERTAIN = re.compile(r"(?:未来|未(?:获|得到)?(?:证实|核实|确认)|未经证实)$")
_ORDERED_DENIAL = re.compile(rf"(前者|后者)的?{_REPORT_HEAD}?{_DENIAL_SUFFIX}")
_REPORT_CONFIRMATION = re.compile(rf"{_REPORT_REFERENCE.pattern}?(?:确实|属实|为真|是真的|已(?:获|经)?(?:证实|确认))")
_OPERATION_REFERENCE = re.compile(r"(前者|后者)的?")
_OPERATION_STATUS = re.compile(r"(?:正常运行|运行正常)")
_OPERATION_FAILURE = re.compile(
    rf"(?:(?:{_EVENT_NEGATION}|未能|无法|不能|不再|不|没能|没法)(?:继续|再|够|恢复)?"
    rf"{_OPERATION_STATUS.pattern}|运行(?:并?不正常|异常))"
)
_OPERATION_PREDICATE = re.compile(
    rf"{_OPERATION_FAILURE.pattern}|(?:无法|不能)(?:保证|确保)正常运行|{_OPERATION_STATUS.pattern}"
)
_COORDINATION = re.compile(r"以及|和|与|及|、")
_LOCAL_INSTITUTION_SUFFIX = r"(?:职校|中学|小学|诊所|门诊部|卫生院)"
_LOCAL_INSTITUTION = re.compile(rf"[\u4e00-\u9fffA-Za-z0-9]{{2,24}}?{_LOCAL_INSTITUTION_SUFFIX}")
_NAMED_LOCATION = re.compile(
    rf"(?:{ENTITY_PATTERN.pattern}|{_LOCAL_INSTITUTION.pattern})的?"
    r"(?:门口|附近|周边|大厅|院内|校内|楼下|周围|旁边)"
)
_OTHER_ACTOR = re.compile(
    rf"(?:{_LOCAL_INSTITUTION_SUFFIX}|校友|学生|教师|员工|个人|志愿者|家长|社团|协会|"
    r"分院|分校|子公司|分公司|附属医院|附属学校|下属机构|第三方)"
)
_PLANNED = re.compile(r"(?:未来|将|拟|打算|计划|预计|准备|筹备|起草|考虑|有望|即将|拟定|预定|尚待)")
_DRAFT_NOTICE = re.compile(r"^(?:的)?(?:通知|通告|公告|方案|文件|决定)(?:正在|仍在|尚在|还在|拟|已)?(?:起草|拟定|筹备|草拟|征求意见)")
_OBJECT_ACTION = re.compile(r"(暂停办理|停止办理|开通|暂停|增设|开放|关闭|取消|邀请|收购|投资).+$")
_SPEECH_ACTION = re.compile(r"(?:表示|称|回应|通报|宣布|发言|说明|透露|发文|确认|证实|否认|辟谣)")
_COMPLETION_CLAIM = re.compile(r"(?P<actor>.+?)(?:已经|已|业已|正式)?完成(?P<action>收购|并购|合并|转让|交割|交易|签约|接管)(?P<object>.+)")
_COMPLETION_REPORT = rf"(?:这一{_REPORT_HEAD}|{_REPORT_REFERENCE.pattern})"
_COMPLETION_WHEN = r"(?:随后|之后|此前|近日|截至目前|目前|至今|迄今|现阶段|暂时|当日|当天|今日|昨天|昨日|刚刚|随即)?(?:仍然|仍|依然|还)?"
_COMPLETION_TIME = rf"{_COMPLETION_WHEN}(?:现已|已|已经|曾|再次)?"
_COMPLETION_MODIFIER = r"(?:正式|明确|公开|郑重|坚决|直接|当即|严正|明确地|正式地)?(?:予以)?"
_COMPLETION_REPLY = rf"{_COMPLETION_TIME}{_COMPLETION_MODIFIER}"
_COMPLETION_NEGATIVE = r"(?:尚未|并未|未能|未|没有|否认(?:已|已经)?)完成"
_COMPLETION_POSITIVE = r"(?:确认|证实|宣布|目前|现|已|已经|业已|正式|顺利|成功)*完成"
_COMPLETION_STATE = rf"(?:{_COMPLETION_POSITIVE}|{_COMPLETION_REPLY}{_COMPLETION_NEGATIVE})"
_COMPLETION_VERB = r"(?:否认|辟谣|确认|证实)"
_COMPLETION_INTRO = rf"(?:进一步)?{_COMPLETION_REPLY}(?:回应称|表示|称|指出|强调|澄清|重申|(?:补充)?说明|解释)"
_COMPLETION_PASSIVE = rf"{_COMPLETION_TIME}(?:被|遭到?)"
_COMPLETION_UNVERIFIED = rf"{_COMPLETION_WHEN}(?:尚未|并未|未|并没有|没有|未经|尚待|有待|待)"
_COMPLETION_CHECK = r"(?:证实|确认|核实)"
_COMPLETION_FALSE = r"(?:并?不实|并?不属实|有误|系谣言)"
_COMPLETION_TRUE = r"(?:属实|(?:已|已经)?(?:获|得到)?(?:确认|证实))"
_GENERIC_OBJECTS = {"企业": "公司", "院系": "学院|学系"}


@dataclass(frozen=True)
class VerdictEvaluation:
    claim_results: list[ClaimResult]
    evidence: list[EvidenceItem]
    evidence_grade: str
    evidence_source: EvidenceSourceType


_INJURY_POPULATIONS = {
    "inclusive": r"(?:其中)?(?:统计(?:范围)?)?(?:包括|包含|含)(?:全部|所有)?轻微伤(?:人员|者)?",
    "excluded": r"(?:统计)?不(?:包括|包含|含)轻微伤(?:人员|者)?",
    "minor": r"(?:仅|只)(?:统计|包括|包含|含)轻微伤(?:人员|者)?",
    "severe": r"(?:仅|只)(?:统计|包括|包含|含)重伤(?:人员|者)?",
    "hospital": r"(?:仅|只)(?:统计|包括|包含|含)送医(?:人员|者)?",
}
_INJURY_DENIAL = re.compile(r"(?:的)?(?:消息|说法|数字|传言)(?:不实|有误|不属实)$")
_INJURY_NEGATED_COUNT = re.compile(r"(?:并非|不是|没有|并未)(?:为)?\s*$")
_INJURY_UNCERTAIN_COUNT = re.compile(r"(?:未达(?:到)?|没有达到|不等于|不及|不满|不为|不是只有|不是指|不可能是)\s*$")
_INJURY_UPPER_LIMIT = re.compile(r"受伤(?:总人数|总数)(?:没有达到|并未达到|未达(?:到)?)\s*$")
_INJURY_TOTAL_WITHDRAWAL = re.compile(
    r"(?:上述|上文|以上|该|此|这一)?(?:受伤)?总(?:人数|数)(?:不实|也?有误|不属实|已(?:经)?撤回|被撤回)(?=$|[，,；;])"
)
_INJURY_LIMIT_WITHDRAWAL = re.compile(
    r"(?:上述|上文|以上|该|此|这一|原|的)(?P<target>说法|消息|上限|数字)"
    r"(?:不实|有误|不属实|也?已撤回|被撤回)(?=$|[，,；;])"
)
_INJURY_FOLLOWUP = re.compile(
    r"(?:但|此次|本次|以上|该|上述|上文)?(?:受伤总人数|总人数|数字)?(?:统计(?:范围)?)?"
    r"(?:不含|不包括|不包含|排除|仅统计|只统计|仅含|只含|仅包括|只包括|只计算|仅限)"
)


def _school_closure_clauses(text: str, publisher: str, claim: re.Match[str]) -> list[tuple[str, str]]:
    # Keep a direct denial with its own assertion, but separate distinct closures.
    text = re.sub(rf"[，,。！!；;](?={_REPORT_REFERENCE.pattern})", "，", text)
    clauses = []
    previous_school = ""
    previous_notice = False
    for sentence in re.split(r"[。！？!?；;\n]", text):
        subject = previous_school if previous_notice else publisher
        for clause in re.split(rf"[：:]|[，,](?!{_REPORT_REFERENCE.pattern}|{_SCHOOL_REPLY.pattern})", sentence):
            closure = _STOP_CLASSES.search(clause)
            prefix = clause[:closure.start()] if closure else clause
            prefix = re.sub(r"^(?:网传|传言|据称|关于|针对|根据|据)", "", prefix)
            # Separate the announcement from what it says about the closure.
            notice, *event = re.split(r"(?:(?:发布|下发|发出|公布)了?)?(?:通知|公告)(?:称|表示)?", prefix)
            target = event[-1] if event else prefix
            names = _SCHOOL_NAME.findall(target) or _SCHOOL_NAME.findall(notice)
            if names:
                subject = names[0] if len(names) == 1 else ""
            elif "该校" in target:
                subject = previous_school
            previous_school = subject if names or "该校" in target else ""
            previous_notice = bool(event and previous_school and not closure)
            if not closure:
                continue
            weeks = _SCHOOL_WEEK.findall(target)
            aligned = subject == claim['school'] and len(weeks) == 1 and weeks[0][0] == claim['week'][0]
            clauses.append((clause, subject if aligned else ""))
    return clauses


def _injury_cutoff_attached(prefix: str) -> bool:
    # A timestamp in the count clause belongs to that count. Across a clause
    # boundary only a standalone cutoff can carry over, never a publication
    # or the closure of another incident.
    clauses = re.split(r"[，,；;]", prefix)
    if _MEASUREMENT_TIME.search(clauses[-1]):
        return not re.search(r"发布|刊发|发稿|播出|更新时间|发布时间|通报时间", clauses[-1])
    if len(clauses) < 2:
        return False
    previous = clauses[-2].strip()
    if len(clauses) >= 3 and previous.endswith(("通报", "通报称")) and "事故" not in previous:
        previous = clauses[-3].strip()
    if not _MEASUREMENT_TIME.search(previous):
        return False
    cutoff = _MEASUREMENT_TIME.sub("", previous).strip()
    if cutoff in {"", "在", "于"}:
        return True
    return "事故" not in cutoff and bool(re.fullmatch(r"(?:网传|.*通报)?(?:截至|截止[到至]?)(?:当日)?", cutoff))


def _injury_population(tail: str) -> str | None:
    # An unqualified total can support the same count. Comparing different
    # counts requires an explicit population on each side.
    parts = re.split(r"[，,；;]", _INJURY_DENIAL.sub("", tail).strip())
    if parts[0].strip() not in {"", "受伤"}:
        return None
    population = ""
    for part in parts[1:]:
        part = part.strip()
        if part == "均已送医":
            continue
        matched = next((name for name, pattern in _INJURY_POPULATIONS.items()
                        if re.fullmatch(pattern, part)), None)
        if not matched or population:
            return None
        population = matched
    return population


_INJURY_REFERENCE_TIME = re.compile(
    rf"{_MEASUREMENT_TIME.pattern}|(?:\d{{1,2}}月)?\d{{1,2}}[日号]|次日|翌日|前日"
)


def _injury_reference_scope_matches(report: str, population: str, upper_limit: bool) -> bool:
    # A subtotal or a restricted population can be withdrawn independently.
    if "上限" in report and not upper_limit:
        return False
    if re.search(r"(?:重伤|轻微伤|送医)分项", report):
        return False
    # A named count is the total only when the report itself is restricted
    # to that population. A separate, explicit restriction must also agree.
    for word, name in (("送医", "hospital"), ("重伤", "severe"), ("轻微伤", "minor")):
        if word + "人数" in report and population != name:
            return False
    return all(
        name == (population or "inclusive")
        for name, pattern in _INJURY_POPULATIONS.items()
        if re.search(pattern, report.replace("仅限", "仅统计"))
    )


def _injury_reference_matches_report(
    reference: str, expected: _Measurement, population: str = "", *, upper_limit: bool = False,
) -> bool | None:
    # Carry the incident and date forward until a report explicitly replaces
    # them. A series of bare clocks can share the final report's qualification.
    date = expected.time[:-1]
    same_incident = True
    pending = False
    specified = False
    for report in re.split(r"以及|和|与|、|及", reference):
        if "事故" in report:
            same_incident = expected.context in report
            specified = specified or not same_incident
        times = list(_INJURY_REFERENCE_TIME.finditer(report))
        if not times:
            continue
        specified = True
        clock = times[-1]
        for match in times:
            text = match.group()
            if "时" in text:
                continue
            value = tuple(map(int, re.findall(r"\d+", text)))
            if "年" in text or len(value) == 3:
                date = (value,)
            elif value and date and len(date[0]) == 3:
                date = (date[0][:-len(value)] + value,)
            else:
                date = ()
        if "时" not in clock.group() or (len(times) > 1 and "时" in times[-2].group()):
            # A range is a separate item. Its endpoints cannot identify an
            # hourly report, but the preceding standalone clock can.
            if pending:
                return True
            continue
        hour = tuple(map(int, re.findall(r"\d+", clock.group())))
        matches = same_incident and date + (hour,) == expected.time
        if not report[clock.end():].strip():
            pending = pending or matches
            continue
        if (pending or matches) and _injury_reference_scope_matches(report, population, upper_limit):
            return True
        pending = False
    return pending if specified else None


def _injury_withdrawal_reference(
    clause: str, reference: str, expected: _Measurement, population: str, *, upper_limit: bool,
) -> bool | None:
    """Return whether a withdrawal explicitly targets this report, if specified."""
    if not (_INJURY_TOTAL_WITHDRAWAL.match(clause) or _INJURY_LIMIT_WITHDRAWAL.match(clause)):
        return None
    if re.match(r"(?:仅指|指的是|撤回的是|具体为|截至|截止)", reference):
        included, *excluded = re.split(
            r"而非|而不是|(?:不包括|不涉及|非)(?=\d{1,2}时)", reference, maxsplit=1,
        )
        matches = _injury_reference_matches_report(included, expected, population, upper_limit=upper_limit)
        if excluded:
            return bool(matches) and not _injury_reference_matches_report(
                excluded[0], expected, population, upper_limit=upper_limit,
            )
        if matches is not None:
            return matches
    # An explicit reaffirmation of the original report excludes it from the
    # withdrawal, even if the earlier clause named the same incident.
    clock = _MEASUREMENT_TIME.match(reference)
    if clock and expected.time and tuple(map(int, re.findall(r"\d+", clock.group()))) == expected.time[-1]:
        statement = reference[clock.end():].removeprefix("的")
        if re.fullmatch(r"(?:通报|统计|上限|受伤总人数)(?:不变|仍然?有效|未撤回)", statement):
            return False
        count = _MEASUREMENT.search(statement)
        if count and _INJURY_UPPER_LIMIT.search(statement[:count.start()].replace("仍未", "未")):
            bound = _measurements(statement)[0]
            if bound.unit == expected.unit and bound.value == expected.value:
                return False
    return None


def _injury_followup_target(followup: str, expected: _Measurement) -> str:
    # Strip only an explicit reference to this incident and its own cutoff.
    # An unrelated report or a different cutoff must remain outside the scope.
    other_incident = re.search(r"(?:指的是|仅指|的是)([^，,；;]+事故)(?=$|[，,；;的])", followup)
    if other_incident and other_incident.group(1) != expected.context:
        # A later, explicitly named report can return to the original incident.
        remainder = followup[other_incident.end():].lstrip("，,；; ")
        if not remainder.startswith(expected.context):
            return ""
        followup = remainder
    if re.match(r"[^，,；;]+事故", followup) and not followup.startswith(expected.context):
        # A return to this incident is handled as its own clause.
        return ""
    target = followup.removeprefix(expected.context).strip()
    if not target.startswith(("截至", "截止")):
        return target
    cutoff = re.match(r"(?:截至|截止[到至]?)", target)
    end = cutoff.end()
    for part in expected.time:
        date = _MEASUREMENT_TIME.match(target, end)
        if not date or tuple(map(int, re.findall(r"\d+", date.group()))) != part:
            return ""
        end = date.end()
    rest = target[end:].lstrip("，, ")
    if re.match(r"[^，,；;]+事故", rest) and not rest.startswith(expected.context):
        return ""
    return rest.removeprefix(expected.context).strip()


def _injury_timed_withdrawal(detail: str, expected: _Measurement) -> str | None:
    # A second withdrawal can name its own report directly, e.g. 17时的上限已撤回.
    prefix = re.match(rf"(?:{_INJURY_REFERENCE_TIME.pattern}){{1,2}}的?", detail)
    if not prefix:
        return None
    statement = detail[prefix.end():]
    if re.fullmatch(r"(?:通报|统计|(?:受伤)?总人数)也?已撤回", statement):
        statement = "受伤总人数已撤回"
    elif statement.startswith("上限"):
        statement = "该" + statement
    if not (_INJURY_TOTAL_WITHDRAWAL.match(statement) or _INJURY_LIMIT_WITHDRAWAL.match(statement)):
        return None
    return statement if _injury_reference_matches_report(prefix.group(), expected) else ""


def _injury_followup_clauses(
    followup: str, expected: _Measurement, population: str, *, upper_limit: bool,
) -> list[str]:
    # Keep a standalone cutoff with the statement it qualifies, including
    # when the incident comes first. Never reinterpret it as undated.
    clauses = []
    for part in re.split(r"[，,；;]", followup):
        part = part.strip()
        if clauses and re.fullmatch(
            r"(?:[^，,；;]+事故)?(?:截至|截止[到至]?)", _MEASUREMENT_TIME.sub("", clauses[-1])
        ):
            clauses[-1] += "，" + part
        else:
            clauses.append(part)
    # A report owns its entire tail until a new incident, cutoff or explicit
    # withdrawal starts another statement. Descriptions and subtotals do not
    # reset the scope of an excluded report.
    targets = []
    outside_report = False
    for index, clause in enumerate(clauses):
        detail = clause.removeprefix(expected.context)
        dated = detail.startswith(("截至", "截止")) and bool(_MEASUREMENT_TIME.search(detail))
        foreign = bool(re.match(r"[^，,；;]+事故", detail)) and not dated
        named_withdrawal = clause != detail and _INJURY_TOTAL_WITHDRAWAL.match(detail)
        target = _injury_followup_target(clause, expected)
        timed = _injury_timed_withdrawal(detail, expected)
        if timed is not None:
            target = timed
        reference = clauses[index + 1] if index + 1 < len(clauses) else ""
        applies = _injury_withdrawal_reference(target, reference, expected, population, upper_limit=upper_limit)
        if timed is not None and applies is None:
            applies = bool(timed)
        if dated or foreign:
            outside_report = not target
        if applies is False or (outside_report and not (dated or foreign or named_withdrawal or applies)):
            continue
        # An explicit reference resolves a pronoun to this total even after
        # another report. Keep an upper-limit withdrawal specific to the limit.
        if applies and _INJURY_TOTAL_WITHDRAWAL.match(target):
            target = "受伤总人数已撤回"
        targets.append(target)
    return targets


def _invalidates_injury_limit(detail: str, expected: _Measurement) -> bool:
    # This is a local correction, not a new source of dated evidence. Use the
    # shared quantity parser for the value and unit, and check the relation
    # separately so that a repeated upper bound is never read as an exact count.
    if not detail.startswith(("总人数", "受伤总人数")):
        return False
    count = _MEASUREMENT.search(detail)
    if not count:
        return False
    prefix = detail[:count.start()]
    tail = detail[count.end():]
    replacement = _measurements(detail)[0]
    if replacement.unit != expected.unit:
        return False
    if _INJURY_UPPER_LIMIT.search(prefix) and _INJURY_DENIAL.fullmatch(tail):
        return replacement.value == expected.value
    if tail or not re.fullmatch(r"(?:受伤)?总人数(?:仍为|为|实际为|(?:已)?更正为|(?:已)?达(?:到)?|已超过)", prefix):
        return False
    return replacement.value >= expected.value


def _withdraws_injury_limit(
    followup: str, expected: _Measurement, *, has_subtotal: bool, scope: str = "",
) -> bool:
    withdrawal = _INJURY_LIMIT_WITHDRAWAL.match(followup)
    if withdrawal and (not has_subtotal or withdrawal.group("target") == "上限"):
        return True
    # A bare reference to the number after a subtotal belongs to that item.
    # Read subsequent clauses for an explicit withdrawal or a new total.
    remainder = followup[withdrawal.end() if withdrawal else 0:].lstrip("，,；; ")
    details = _injury_followup_clauses(remainder, expected, scope, upper_limit=True)
    if withdrawal and withdrawal.group("target") != "数字":
        item = details[0].strip()
        subtotal = re.fullmatch(r"仅指重伤(?:人数|分项)|仅撤回重伤人数|重伤人数已更正", item)
        correction = re.match(r"重伤人数(?:应为|改为|变更为)", item)
        if not subtotal and not (correction and _MEASUREMENT.fullmatch(item, correction.end())
                                 and _measurements(item)[0].unit == expected.unit):
            return True
    population_end = -1
    for index, detail in enumerate(details):
        if index <= population_end:
            continue
        if has_subtotal and re.fullmatch(r"(?:仅|只)统计送医的重伤(?:者|人员)", detail):
            continue
        limit = _INJURY_LIMIT_WITHDRAWAL.match(detail)
        if limit and limit.group("target") == "上限":
            return True
        if _INJURY_TOTAL_WITHDRAWAL.match(detail) or _INJURY_FOLLOWUP.match(detail):
            return True
        if has_subtotal and re.fullmatch(r"统计口径不(?:含|包括|包含)轻微伤(?:人员|者)?", detail):
            return True
        # Two separate reports can disagree. A plain count without a correction
        # or a subtotal link does not retract the first report by itself.
        if not withdrawal and not has_subtotal and re.match(r"(?:受伤)?总人数为", detail):
            continue
        if _invalidates_injury_limit(detail, expected):
            # An explicitly different population does not replace this total.
            if index + 1 < len(details):
                end = index + 1
                if details[end] == "均已送医" and end + 1 < len(details):
                    end += 1
                stated_scope = _injury_population("，" + details[end].removeprefix("统计范围"))
                if stated_scope and stated_scope != (scope or "inclusive"):
                    population_end = end
                    continue
            return True
    return False


def _restricts_injury_total(clauses: list[str], expected: _Measurement, *, upper_limit: bool) -> bool:
    for index, clause in enumerate(clauses):
        restriction = _injury_followup_target(clause.strip(), expected)
        if _INJURY_TOTAL_WITHDRAWAL.match(restriction):
            return True
        if upper_limit and _INJURY_LIMIT_WITHDRAWAL.match(restriction):
            followup = "，".join([restriction, *clauses[index + 1:]])
            if _withdraws_injury_limit(followup, expected, has_subtotal=True):
                return True
        if not _INJURY_FOLLOWUP.match(restriction):
            continue
        # An explicit restriction on severe cases belongs to that subtotal.
        if (index and re.search(r"重伤\s*\d+人$", clauses[index - 1].strip())
                and re.fullmatch(r"(?:仅|只)统计送医的重伤(?:者|人员)", restriction)):
            continue
        return True
    return False


def _resolve_injury_withdrawal(
    followup: str, expected: _Measurement, population: str, *, upper_limit: bool,
) -> str:
    parts = re.split(r"[，,；;]", followup, maxsplit=2)
    timed = _injury_timed_withdrawal(parts[0], expected)
    if timed is not None:
        parts[0] = timed
        followup = "，".join(parts)
    reference = parts[1].strip() if len(parts) > 1 else ""
    applies = _injury_withdrawal_reference(parts[0], reference, expected, population, upper_limit=upper_limit)
    if timed == "" or applies is False:
        # Keep the remaining statements, including a second withdrawal
        # that explicitly returns to the original time.
        rest = parts[2:] if timed != "" else parts[1:]
        remaining = _injury_followup_clauses("，".join(rest), expected, population, upper_limit=upper_limit)
        return "，".join(remaining)
    return followup


def _aligned_injury_totals(
    expected: _Measurement, snippet: str, population: str,
) -> tuple[list[tuple[_Measurement, str, bool]], bool]:
    # Match the qualifier to its own total, keeping later subtotals out of the
    # comparison. A linked denial can retract the immediately preceding count.
    totals = []
    contradictory_correction = False
    sentences = re.split(r"[。！？!?\n]", snippet)
    for position, sentence in enumerate(sentences):
        followup = sentences[position + 1].strip() if position + 1 < len(sentences) else ""
        # A separate severe subtotal can intervene between the report and its
        # withdrawal. Do not carry the reference over an unrelated sentence.
        separate_subtotal = bool(re.fullmatch(r"其中(?:重伤(?:者)?\d+[人名]|\d+人重伤)", followup))
        if separate_subtotal and position + 2 < len(sentences):
            followup = sentences[position + 2].strip()
        # A short explanation may intervene before the explicit reference,
        # including when the reference starts a separate sentence.
        next_position = position + 2 + int(separate_subtotal)
        if "撤回" in followup and next_position < len(sentences):
            reference = sentences[next_position].strip()
            if reference.startswith("撤回的是") or re.fullmatch(r"\d{1,2}时通报(?:不变|仍然?有效|未撤回)", reference):
                followup += "，" + reference
        followup = re.sub(r"(?<=撤回)[，,；;]因[^，,；;]+[，,；;](?=撤回的是|\d{1,2}时通报)", "，", followup)
        # Keep a trailing population restriction or an enumerated second
        # report with the withdrawal it qualifies before splitting clauses.
        followup = re.sub(r"(撤回的是[^，,；;]+)[，,]且(?=仅限)", r"\1", followup)
        followup = re.sub(r"(撤回的是[^，,；;]+)[，,](?=(?:不包括|不涉及)\d{1,2}时)", r"\1", followup)
        followup = re.sub(r"(撤回的是[^，,；;]+)[，,](?=\d{1,2}时两份通报)", r"\1、", followup)
        # Keep a rejected report intact for the clause scan. Its later
        # statements can explicitly return to this incident or cutoff.
        target = _injury_followup_target(followup, expected)
        starts_report = re.match(r"(?:[^，,；;]+事故)?(?:截至|截止)|[^，,；;]+事故受伤", followup)
        if target or not starts_report:
            followup = target
        raw_followup = followup
        counts = list(_MEASUREMENT.finditer(sentence))
        measurements = _measurements(sentence)
        for index, (count, actual) in enumerate(zip(counts, measurements, strict=True)):
            if (actual.bounded or actual.context != expected.context
                    or not _same_measurement_relation(expected, actual)):
                continue
            prefix = sentence[:count.start()]
            if not _injury_cutoff_attached(prefix):
                # An explicit correction can continue the preceding total in
                # the same sentence without restating its cutoff.
                if not (actual.corrected and index and totals and measurements[index - 1] is totals[-1][0]):
                    continue
            upper_limit = bool(_INJURY_UPPER_LIMIT.search(prefix))
            end = len(sentence)
            # A following sentence can refer back across subtotals, but not
            # across a new total or a different incident.
            owns_followup = True
            if index + 1 < len(counts):
                between = sentence[count.end():counts[index + 1].start()]
                separator = max(between.rfind(mark) for mark in "，,；;")
                if separator < 0:
                    continue
                end = count.end() + separator
                # Subtotals do not terminate the scope of the total. Check
                # later restrictions up to the next separately reported total.
                limit = next((counts[i].start() for i in range(index + 1, len(counts))
                              if measurements[i].attribute == "injuries" and measurements[i].scope == {"total"}),
                             len(sentence))
                later_clauses = re.split(r"[，,；;]", sentence[end:limit])
                # A new incident starts a separate report, including its own scope.
                boundary = next((i for i, part in enumerate(later_clauses)
                                 if "事故" in part and expected.context not in part), len(later_clauses))
                # A postposed subject completes the preceding withdrawal. Keep
                # it with that clause, without borrowing the next report.
                if boundary and boundary < len(later_clauses) and re.match(
                    r"(?:仅指|指的是)", later_clauses[boundary].strip()
                ):
                    later_clauses[boundary - 1] += "，" + later_clauses[boundary]
                if _restricts_injury_total(later_clauses[:boundary], expected, upper_limit=upper_limit):
                    continue
                owns_followup = limit == len(sentence) and boundary == len(later_clauses)
            tail = sentence[count.end():end]
            scope = _injury_population(tail)
            if scope is None or (population and scope != population) or (not population and scope not in {"", "inclusive"}):
                continue
            followup = _resolve_injury_withdrawal(raw_followup, expected, scope, upper_limit=upper_limit)
            restricted = _INJURY_FOLLOWUP.match(followup)
            has_subtotal = separate_subtotal or index + 1 < len(counts)
            if owns_followup and _INJURY_TOTAL_WITHDRAWAL.match(followup):
                continue
            if owns_followup and not upper_limit and any(
                _INJURY_TOTAL_WITHDRAWAL.match(part) or _INJURY_FOLLOWUP.match(part)
                for part in _injury_followup_clauses(followup, expected, scope, upper_limit=False)[1:]
                if part.startswith(("受伤总人数", "总人数"))
            ):
                continue
            if (owns_followup and has_subtotal
                    and re.fullmatch(r"统计口径不(?:含|包括|包含)轻微伤(?:人员|者)?", followup)):
                continue
            if owns_followup and restricted:
                # An aligned correction that both includes and excludes minor
                # injuries cannot settle the count or be silently discarded.
                if (actual.corrected and actual.value != expected.value and scope == "inclusive"
                        and re.fullmatch(r"统计(?:范围)?不(?:含|包括|包含)轻微伤(?:人员|者)?", followup)):
                    contradictory_correction = True
                continue
            trailing_denial = bool(_INJURY_DENIAL.search(tail))
            linked_denial = not has_subtotal and bool(re.fullmatch(
                r"(?:这一|上述|该|此)(?:数字|说法|消息)不实", followup
            ))
            if upper_limit:
                # A strict upper bound excludes equality at the stated threshold.
                # It supplies no replacement count and cannot be negated again.
                if actual.value != expected.value or trailing_denial or linked_denial:
                    continue
                if owns_followup and _withdraws_injury_limit(
                    followup, expected, has_subtotal=has_subtotal, scope=scope,
                ):
                    continue
                denied = True
            else:
                if _INJURY_UNCERTAIN_COUNT.search(prefix) or (trailing_denial and _INJURY_NEGATED_COUNT.search(prefix)):
                    continue
                denied = actual.denied or trailing_denial or bool(linked_denial)
            totals.append((actual, scope, denied))
    return totals, contradictory_correction


def _injury_cutoff(time: tuple[tuple[int, ...], ...]) -> datetime | None:
    if len(time) != 2 or len(time[0]) != 3 or len(time[1]) not in {1, 2}:
        return None
    try:
        return datetime(*time[0], *time[1])
    except ValueError:
        return None


def _undated_injury_total(
    claim_text: str, expected: _Measurement, evidence_pool: list[EvidenceItem],
) -> tuple[str, str, str, list[EvidenceItem]]:
    # A shared cutoff explains the reports' disagreement but cannot date the claim.
    missing = ("insufficient", "low", "声明缺少事故伤者统计的截止时间，无法确定应核对哪次统计。", [])
    count = _MEASUREMENT.search(claim_text)
    if (expected.denied or expected.bounded or _INJURY_DENIAL.search(claim_text)
            or _INJURY_UNCERTAIN_COUNT.search(claim_text[:count.start()])
            or _injury_population(claim_text[count.end():]) not in {"", "inclusive"}):
        return missing
    reports = []
    for item in evidence_pool:
        if item.source_tier not in HIGH_TRUST_SOURCE_TIERS:
            continue
        measurements = _measurements(item.snippet)
        if len(measurements) != 1:
            continue
        actual = measurements[0]
        cutoff = _injury_cutoff(actual.time)
        if cutoff is None or actual.corrected:
            continue
        aligned, contradictory = _aligned_injury_totals(replace(expected, time=actual.time), item.snippet, "inclusive")
        if not contradictory and aligned == [(actual, "inclusive", False)]:
            reports.append((actual, item, cutoff))
    if len(reports) != 2:
        return missing
    (first, a, stamp), (second, b, _) = reports
    if (first.time != second.time or first.value == second.value or expected.value not in {first.value, second.value}
            or not a.url or not b.url or a.url == b.url):
        return missing
    stamp = stamp.strftime("%Y年%m月%d日%H时" + ("%M分" if len(first.time[1]) == 2 else ""))
    return ("insufficient", "low", f"两份正文截至{stamp}的受伤总人数分别为{first.value}人和{second.value}人，"
            "均含轻微伤。声明未给出截止时间，需核实两份通报的原始出处。", [a, b])


_EVENT_PURPOSE = r"(?:以便|以方便|为方便|以利于|以满足)(?=.+)"
_PLAN_ARRANGEMENT = r"的安排(?:属实|确实存在)?(?=$|[，,：:、\s]|并|且)"


def _has_event_action(event: str) -> bool:
    return bool(_OBJECT_ACTION.match(event)) or any(
        event.startswith(verb) and len(event) > len(verb) for pair in _EVENT_ALIASES for verb in pair
    )


_LOCATION_SUBJECT = re.compile(
    r"(?:有|由|一名|一位|多名|几名|部分|当地|现场|该|的)*"
    r"(?:[\u4e00-\u9fff]{0,8}?(?:人员|员工|职员|负责人|代表|主管|主任|记者|医生|护士|"
    r"教师|学生|保安|门卫|警察|民警|家属|居民|群众|专家|部门|机构|公司|团队|中心|方|人|员|者|台|处|组|队))"
)
_LOCATION_MODIFIERS = re.compile(
    r"(?:昨天|昨日|今天|今日|当天|当日|昨晚|今早|上午|下午|中午|晚上|近日|此前|随后|"
    r"目前|现在|当前|现已|已经|确已|业已|已|曾|正在|正式|正|刚刚|刚|将|再次|明确|公开|"
    r"直接|郑重|当即|随即|及时|主动|现场|还|又|也|并|在)*"
)
_RECIPIENT = rf"(?:{_LOCATION_SUBJECT.pattern}|(?:新闻|当地)?媒体|公众|患者|市民|大家|外界|外)们?"
_LOCATION_RECIPIENT = re.compile(rf"(?:向|对|给|跟|同|通过){_RECIPIENT}(?:(?:和|及|与|、){_RECIPIENT})*")
_CONTEXT_SPEAKERS = re.compile(rf"{_LOCATION_SUBJECT.pattern}(?:(?:和|及|与|、){_LOCATION_SUBJECT.pattern})*(?:共同|联合|分别)?")
_SHORT_SPEECH_COMPLEMENT = re.compile(r"[真假是非对错有无可否行]")


# Match a compound verb with its aspect, result or linked action before
# interpreting its first character as a speech verb.
_COMPOUND_ACTION = re.compile(
    r"称(?:重|量|赞|颂|呼|职|霸|王)(?:完毕|结束|完成|完|毕|了|过|着)?"
    r"(?:$|随后|之后|以后|后|时|并且|并|又|再|才|就|接着|然后|随即|便|即|[，,])"
)


def _context_predicate(remainder: str) -> str:
    # A speaker may follow a location or start a separate clause. Check the
    # predicate after the speaker and recipient, outside noun modifiers.
    while True:
        predicate = _LOCATION_MODIFIERS.sub("", remainder, count=1)
        # With an omitted speaker, a role inside the reported content is an object.
        if not (_SPEECH_ACTION.match(predicate) or _LOCATION_RECIPIENT.match(predicate)):
            actor = _CONTEXT_SPEAKERS.match(predicate)
            if actor:
                predicate = _LOCATION_MODIFIERS.sub("", predicate[actor.end():], count=1)
        recipient = _LOCATION_RECIPIENT.match(predicate)
        if recipient:
            predicate = _LOCATION_MODIFIERS.sub("", predicate[recipient.end():], count=1)
        # A linked action can start with a new speaker and recipient. Each
        # compound consumes at least one complete verb before the next pass.
        compound = _COMPOUND_ACTION.match(predicate)
        if not compound:
            return predicate
        remainder = predicate[compound.end():]


def _context_action(remainder: str) -> bool:
    predicate = _context_predicate(remainder)
    # A short answer can be a complete judgment.
    speech = _SPEECH_ACTION.match(predicate)
    if speech:
        complement = predicate[speech.end():]
        return len(speech[0]) > 1 or len(complement) >= 2 or bool(_SHORT_SPEECH_COMPLEMENT.fullmatch(complement))
    action = _OBJECT_ACTION.match(predicate) or _OTHER_ACTION_WITH_OBJECT.match(predicate)
    if action:
        return not predicate[action.end(1):].startswith(("式", "型", "性", "的"))
    return bool(re.match(rf"{_QUOTATION_VERB}.+", predicate) or _has_event_action(predicate) or _plan_prefix(predicate))


def _location_description(clause: str) -> bool:
    location = _NAMED_LOCATION.match(clause)
    if not location:
        return False
    remainder = clause[location.end():]
    if _REPORT_REFERENCE.search(remainder):
        return False
    # A status modifying a noun (e.g. 正常运行的设备) is not a separate assertion.
    if any(not remainder.startswith("的", state.end()) for state in _OPERATION_PREDICATE.finditer(remainder)):
        return False
    return not _context_action(remainder)


def _event_predicate(text: str) -> str:
    # Strip completion modifiers only when they immediately precede an
    # action. In 已计划 or 已经开始筹备 they belong to the plan itself.
    predicate = re.match(rf"{_EVENT_MODIFIERS}(?P<event>.+)$", text)
    if predicate and _has_event_action(predicate['event']):
        return predicate['event']
    return re.sub(rf"^(?:{_EVENT_NEGATION}|否认|辟谣)", "", text)


def _previous_event_index(clauses: list[str], predicate: re.Pattern[str], end: int, start: int = 0) -> int | None:
    # A neutral intervening clause does not change the last proposition.
    for index in range(end - 1, start - 1, -1):
        clause = clauses[index]
        match = predicate.search(clause)
        if match and _has_event_object(clause, match[0]):
            return index
    return None


def _confirms_event(clause: str, confirmation: re.Pattern[str], predicate: re.Pattern[str]) -> bool:
    # The confirmation verb ends before the time qualifier. Parse the whole
    # predicate just as for the claim, including the actual alias and object.
    prefix = confirmation.match(clause)
    if not prefix:
        return False
    if _REPORT_QUALIFIER.search(clause) or _REPORT_CHECK.search(clause) or _REPORT_DENIAL.search(clause):
        return False
    confirmed = _event_predicate(clause[prefix.end():])
    match = predicate.match(confirmed)
    return bool(match and _has_event_object(confirmed, match[0]))


def _has_denied_action(target: str) -> bool:
    # The broader follow-up vocabulary also takes plan and preparation prefixes.
    if _has_event_action(target) or _OTHER_ACTION_WITH_OBJECT.fullmatch(re.sub(rf"^{_EVENT_MODIFIERS}", "", target)):
        return True
    return any(
        _has_event_action(target[marker.end():]) or _OTHER_ACTION_WITH_OBJECT.fullmatch(target[marker.end():])
        for marker in _PLANNED.finditer(target)
    )


def _plan_prefix(event: str) -> str:
    # A planning word in an object name does not make the action a plan.
    if _has_event_action(event):
        return ""
    for marker in _PLANNED.finditer(event):
        if _has_event_action(event[marker.end():]):
            return event[:marker.end()]
    return ""


def _object_boundary(planned: bool) -> str:
    # Purpose clauses and explicit confirmations can follow a complete object
    # without punctuation. A longer name such as 夜诊服务平台 must still fail.
    boundary = rf"$|[，,：:、\s]|并|和|或|{_REPLY_JOIN}|{_EVENT_NOUN_SUFFIX}|{_EVENT_PURPOSE}"
    if planned:
        boundary += rf"|{_PLAN_ARRANGEMENT}"
    return rf"(?:业务|服务)?(?={boundary})"


def _has_event_object(text: str, event: str) -> bool:
    return bool(re.search(re.escape(event) + _object_boundary(bool(_plan_prefix(event))), text))


def _is_followup_activity_name(action: str) -> bool:
    modifier, separator, name = action.partition("的")
    if not separator or not name.endswith(("班", "会", "赛", "仪式", "招募活动")):
        return False
    predicate = _FOLLOWUP_PREDICATE.search(modifier)
    if not predicate:
        return False
    # 参加了研讨会的开幕仪式 has a complete object. A longer name such as
    # 教师培训班开班仪式 can instead be modified by the whole preceding clause.
    return not (predicate["completed"] and name in ("开幕仪式", "闭幕仪式", "开班仪式", "结业仪式", "筹备会"))


class VerdictEngine:
    def evaluate(
        self,
        *,
        request: AnalyzeRequest,
        event: NormalizedEvent,
        claims: list[ClaimItem],
        retrieval_bundle: RetrievalBundle | None = None,
    ) -> tuple[list[ClaimResult], list[EvidenceItem], str]:
        result = self.evaluate_with_source(
            request=request,
            event=event,
            claims=claims,
            retrieval_bundle=retrieval_bundle,
        )
        return result.claim_results, result.evidence, result.evidence_grade

    def evaluate_with_source(
        self,
        *,
        request: AnalyzeRequest,
        event: NormalizedEvent,
        claims: list[ClaimItem],
        retrieval_bundle: RetrievalBundle | None = None,
        completion_fn=None,
    ) -> VerdictEvaluation:
        validate_review_claim_scope(request, claims)
        retrieval_bundle = merge_supplemental_evidence(request, retrieval_bundle)
        evidence_pool, evidence_grade, evidence_source = self._resolve_evidence_pool(
            request=request,
            event=event,
            retrieval_bundle=retrieval_bundle,
        )

        # Fetch page content for top results to enrich correction context
        page_bodies: dict[str, str] = {}
        if retrieval_bundle and retrieval_bundle.canonical_results:
            check_run_control()
            page_bodies = fetch_page_snippets(retrieval_bundle.canonical_results)

        results: list[ClaimResult] = []
        for claim in claims:
            if claim.claim_type in {"opinion", "prediction", "unverifiable"}:
                results.append(
                    ClaimResult(
                        claim=claim.claim,
                        claim_type=claim.claim_type,
                        verdict="insufficient",
                        confidence="low",
                        evidence=[],
                        notes=self._non_decidable_note(claim.claim_type),
                    )
                )
                continue

            if not evidence_pool:
                results.append(
                    ClaimResult(
                        claim=claim.claim,
                        claim_type=claim.claim_type,
                        verdict="insufficient",
                        confidence="low",
                        evidence=[],
                        notes=self._empty_evidence_note(retrieval_bundle),
                    )
                )
                continue

            subject_anchors = self._subject_anchors_for_claim(claim_text=claim.claim, event=event)
            verdict, confidence, notes, selected = self._evaluate_fact_claim(
                claim_text=claim.claim,
                evidence_pool=evidence_pool,
                subject_anchors=subject_anchors,
                retrieval_bundle=None if request.mock_evidence else retrieval_bundle,
            )
            results.append(
                ClaimResult(
                    claim=claim.claim,
                    claim_type=claim.claim_type,
                    verdict=verdict,
                    confidence=confidence,
                    evidence=selected,
                    notes=self._append_evidence_context(notes=notes, selected=selected),
                )
            )

        large_review = len(review_claim_items(request)) > 6
        results = llm_judge_claims(
            results, completion_fn=completion_fn,
            skip_llm=large_review,
        )

        # Large reviews must reserve the remaining run budget for finishing the
        # full selected scope, not spend another call on optional corrections.
        if not large_review:
            results = annotate_claim_corrections(
                results,
                page_bodies=page_bodies,
                all_evidence_titles=[
                    r.title for r in (retrieval_bundle.canonical_results if retrieval_bundle else [])
                    if r.title.strip()
                ],
                completion_fn=completion_fn,
            )

        results = apply_evidence_goals(results, retrieval_bundle, page_bodies,
                                       raw_evidence=evidence_pool if evidence_source == "request_mock" else None)
        results = self._guard_undated_current_claims(results, evidence_pool, retrieval_bundle, page_bodies)
        return VerdictEvaluation(
            claim_results=results,
            evidence=evidence_pool,
            evidence_grade=evidence_grade,
            evidence_source=evidence_source,
        )

    @staticmethod
    def _guard_undated_current_claims(
        results: list[ClaimResult], evidence_pool: list[EvidenceItem],
        bundle: RetrievalBundle | None, page_bodies: dict[str, str],
    ) -> list[ClaimResult]:
        # Run after every verdict/correction/property pass so a model cannot
        # silently reinstate certainty about an undated current arrangement.
        # This checks only the existence of a time anchor, not its freshness.
        raw_by_url: dict[str, list[EvidenceItem]] = {}
        for item in evidence_pool:
            raw_by_url.setdefault(item.url, []).append(item)
        bodies_by_url = dict(page_bodies)
        for item in bundle.canonical_results if bundle else ():
            if item.result_id in page_bodies:
                bodies_by_url[item.url] = page_bodies[item.result_id]
        guarded = []
        for result in results:
            if (result.claim_type != "fact"
                    or not any(marker in result.claim for marker in _EXPLICIT_CURRENT_MARKERS)
                    or not _CURRENT_SERVICE_STATE.search(result.claim)):
                guarded.append(result)
                continue
            cited = [raw for item in result.evidence for raw in raw_by_url.get(item.url, [])]
            if any(_evidence_published_dt(item) is not None
                   or _has_calendar_date(f"{item.snippet}\n{bodies_by_url.get(item.url, '')}") for item in cited):
                guarded.append(result)
                continue
            description = "当前状态的关联证据缺少可核验发布日期或正文年月日时间锚，无法确认其适用于当前。"
            gaps = list(result.evidence_gaps)
            if not any(gap.dimension == "time" for gap in gaps):
                gaps.append(EvidenceGap(dimension="time", description=description,
                                        suggested_queries=[f"{result.claim[:100]} 最新 官方 日期 适用时间"]))
            guarded.append(result.model_copy(update={
                "verdict": "insufficient", "confidence": "low", "correction": None,
                "truth_probability": None, "probability_basis": None, "evidence_gaps": gaps,
                "notes": f"{result.notes} 时间证据缺口：{description}",
            }))
        return guarded

    def _empty_evidence_note(self, retrieval_bundle: RetrievalBundle | None) -> str:
        # A live search that ran cleanly but came back with no on-topic hits is a
        # different signal from "we never searched" or "the search errored" — say so
        # plainly instead of implying the input itself was thin. The probability
        # layer still reports a 50/50 prior here (basis="prior"), so the note carries
        # the honesty about *why*. Only claim "已联网检索" when the provider actually
        # ran without failing or degrading to a fallback.
        searched_live = (
            retrieval_bundle is not None
            and retrieval_bundle.provider_name not in ("mock", "off")
            and not retrieval_bundle.fallback_used
            and not retrieval_bundle.failure_detail
        )
        if searched_live:
            return "已联网检索，但未找到与该说法相关的公开报道，无法核验真伪。"
        return "当前输入缺少可核验的证据链，先保持保守。"

    def _resolve_evidence_pool(
        self,
        *,
        request: AnalyzeRequest,
        event: NormalizedEvent,
        retrieval_bundle: RetrievalBundle | None = None,
    ) -> tuple[list[EvidenceItem], str, EvidenceSourceType]:
        if request.mock_evidence:
            items = list(request.mock_evidence)
            return items, self._grade_evidence_items(items), "request_mock"
        if retrieval_bundle and retrieval_bundle.canonical_results:
            source: EvidenceSourceType = "retrieval_mock" if retrieval_bundle.provider_name == "mock" else "retrieval_live"
            return retrieval_bundle.to_evidence_items(), retrieval_bundle.evidence_grade, source
        if event.input_type == "question_only":
            return [], "D", "none"
        if event.fallback_used and event.input_type in {"url_news", "url_unknown"}:
            return [], "D", "none"
        return [], "D", "none"

    def _grade_evidence_items(self, evidence_items: list[EvidenceItem]) -> str:
        high_trust_count = sum(1 for item in evidence_items if item.source_tier in {"S", "A"})
        if high_trust_count >= 2:
            return "A"
        if high_trust_count == 1:
            return "B"
        if evidence_items:
            return "C"
        return "D"

    def _non_decidable_note(self, claim_type: str) -> str:
        if claim_type == "opinion":
            return "这是评价性说法，当前不做真假强判。"
        if claim_type == "prediction":
            return "这是未来判断，当前证据不足。"
        return "这是公开资料难以直接核验的说法。"

    def _evaluate_fact_claim(
        self,
        *,
        claim_text: str,
        evidence_pool: list[EvidenceItem],
        subject_anchors: list[str],
        retrieval_bundle: RetrievalBundle | None = None,
    ) -> tuple[str, str, str, list[EvidenceItem]]:
        normalized_claim = self._normalize_claim(claim_text)
        trend_result = self._evaluate_broad_trend_claim(
            claim_text=claim_text,
            normalized_claim=normalized_claim,
            evidence_pool=evidence_pool,
            subject_anchors=subject_anchors,
        )
        if trend_result is not None:
            return trend_result
        if self._is_source_gap_claim(normalized_claim):
            source_gap_result = self._evaluate_source_gap_claim(evidence_pool)
            if source_gap_result is not None:
                return source_gap_result
        halt_result = evaluate_production_halt(
            claim_text, evidence_pool,
            high_trust_tiers=HIGH_TRUST_SOURCE_TIERS,
            confidence_for=self._confidence_from_high_trust_hits,
        )
        if halt_result is not None:
            return halt_result
        resolution_result = self._evaluate_resolution_claim(
            claim_text=claim_text,
            normalized_claim=normalized_claim,
            evidence_pool=evidence_pool,
            subject_anchors=subject_anchors,
        )
        if resolution_result is not None:
            return resolution_result

        operation = _OPERATION_PREDICATE.search(normalized_claim)
        operation_target = ""
        if operation and operation.end() == len(normalized_claim):
            operation_target = normalized_claim[:operation.start()]
            if _OPERATION_FAILURE.fullmatch(operation[0]):
                normalized_claim = operation_target + "未正常运行"
        claim_terms = self._extract_terms(normalized_claim)
        school_closure = _SCHOOL_CLOSURE.match(normalized_claim)
        free_price_claim = bool(_FREE_PRICE_CLAIM.search(normalized_claim))
        claim_measurements = _measurements(normalized_claim)
        measurement_attributes = frozenset(item.attribute for item in claim_measurements)
        generic_event = None
        event = ""
        event_pattern = None
        # Action-prefix extraction can also return the institution plus a
        # negation (e.g. 大学并未) as a second anchor for the same predicate.
        if len(subject_anchors) == 2 and subject_anchors[1] in (
            subject_anchors[0] + marker for marker in CLAIM_NEGATION_MARKERS
        ):
            subject_anchors = subject_anchors[:1]
        # An object ending in an institution-like noun can be returned as a
        # second anchor. A full action following the subject is its predicate.
        if len(subject_anchors) == 2 and normalized_claim == "".join(subject_anchors):
            candidate = _event_predicate(subject_anchors[1])
            predicate = candidate.removeprefix(_plan_prefix(candidate))
            action = _OBJECT_ACTION.match(predicate)
            generic = action and predicate.removeprefix(action[1]) in ENTITY_SUFFIXES
            if _has_event_action(predicate) and not generic:
                subject_anchors = subject_anchors[:1]
        completion = _COMPLETION_CLAIM.fullmatch(normalized_claim)
        if not subject_anchors and (institution := _LOCAL_INSTITUTION.match(normalized_claim)):
            subject_anchors = [institution[0]]
        if not completion and len(subject_anchors) == 1 and not measurement_attributes and not free_price_claim:
            anchor = subject_anchors[0].lower()
            if normalized_claim.startswith(anchor) and (
                ENTITY_PATTERN.fullmatch(anchor) or _LOCAL_INSTITUTION.fullmatch(anchor)
            ):
                rest = normalized_claim[len(anchor):].strip()
                rest = _event_predicate(rest)
                event_terms = self._extract_terms(rest)
                if event_terms and not _COMPOUND_CLAIM.search(rest) and not _CONDITION.search(rest):
                    event = rest
                    claim_terms = event_terms
                    event_pattern = self._equivalent_event(event)
                    category = _GENERIC_OBJECTS.get(event[-2:])
                    if category and len(event) >= 4:
                        generic_event = re.compile(
                            rf"{re.escape(event[:-2])}[\u4e00-\u9fffA-Za-z0-9]{{0,24}}?(?:{category})$"
                        )
        if not claim_terms:
            return "insufficient", "low", "当前 claim 过于模糊，无法与公开来源稳定对齐。", []

        claim_is_negative = self._contains_claim_negation(normalized_claim) or bool(
            _OPERATION_FAILURE.search(normalized_claim)
        )
        if event:
            claim_is_negative |= bool(_EVENT_DENIAL.search(normalized_claim[:-len(event)]))
        full_scope_claim = any(marker in claim_text or marker in normalized_claim for marker in FULL_SCOPE_CLAIM_MARKERS)
        supporting: list[EvidenceItem] = []
        refuting: list[EvidenceItem] = []
        relevant: list[EvidenceItem] = []
        direct_flight = is_direct_flight_claim(claim_text)
        for item in evidence_pool:
            item_text = f"{item.title} {item.snippet} {item.source_name}"
            if text_contains_subject_mismatch(
                item.title,
                item.snippet,
                item.source_name,
                item.relevance_reason,
            ):
                continue
            haystack = self._normalize_claim(item_text)
            if subject_anchors and not candidate_matches_subject_anchors(
                subject_anchors,
                item.title,
                item.snippet,
                item.source_name,
                item.relevance_reason,
            ):
                if not (item.source_tier in HIGH_TRUST_SOURCE_TIERS and self._contains_evidence_refutation(haystack)):
                    continue
            # Filter each source before aggregation so an unrelated route cannot create a conflict.
            route_signals = route_evidence(claim_text, item.snippet) if direct_flight else None
            if direct_flight and route_signals is None:
                continue
            title = item.title
            if not event and item.snippet and self._contains_evidence_refutation(item.snippet):
                # A headline naming the subject of a denial does not assert the
                # disputed predicate. Keep the full headline for the identity gate.
                overlap = self._overlap_terms(claim_terms, self._normalize_claim(title))
                names = [*self._anchor_cores(subject_anchors), item.source_name]
                if overlap and all(any(term in name for name in names) for term in overlap):
                    title = ""
            segment_text = f"{title}。{item.snippet}" if item.snippet else title or item_text
            if event and subject_anchors and item.source_tier in HIGH_TRUST_SOURCE_TIERS:
                segment_text = self._split_returned_denial(segment_text, subject_anchors[0].lower(), event)
            matched_segment, segment_supports, segment_refutes = self._segment_evidence_alignment(
                segment_text=segment_text,
                claim_terms=claim_terms,
                claim_is_negative=claim_is_negative,
                full_scope_claim=full_scope_claim,
                free_price_claim=free_price_claim,
                subject_anchors=subject_anchors,
                anchor_context=item.source_name,
                school_closure=school_closure,
                measurement_attributes=measurement_attributes,
                generic_event=generic_event,
                event=event,
                event_pattern=event_pattern,
                completion=completion,
                operation_target=operation_target,
            )
            if route_signals and any(route_signals):
                matched_segment = True
                segment_supports, segment_refutes = route_signals
            if matched_segment:
                if len(claim_measurements) == 1:
                    expected = claim_measurements[0]
                    if expected.attribute == "layoffs" and expected.unit == "%":
                        segment_supports, segment_refutes = _layoff_percentage_signals(
                            expected, item, segment_supports, segment_refutes, claim_is_negative,
                        )
                    elif expected.attribute == "recruitment":
                        # A denial of a different count cannot reverse the asserted count.
                        measurements = _item_measurements(item)
                        counts = [m for m in measurements if _same_measurement_relation(expected, m) and not m.bounded]
                        if any(m.denied for m in measurements if m.attribute == expected.attribute):
                            same = [m for m in counts if m.value == expected.value]
                            if not same and all(m.denied for m in counts):
                                continue
                            if same and all(m.denied or m.value == expected.value for m in counts):
                                segment_supports = any(m.denied == claim_is_negative for m in same)
                                segment_refutes = any(m.denied != claim_is_negative for m in same)
                relevant.append(item)
                if segment_supports:
                    supporting.append(item)
                if segment_refutes:
                    refuting.append(item)
                continue

        bare_layoff = (len(claim_measurements) == 1 and claim_measurements[0].attribute == "layoffs"
                       and claim_measurements[0].unit == "%" and not claim_measurements[0].layoff_action)
        # For claims asserting a *current* state ("最新/近日/已经宣布"…), recency is
        # a tiebreaker within the same source tier when choosing which evidence to
        # show. Source authority remains primary and verdict logic is unchanged.
        time_sensitive = self._is_time_sensitive_claim(claim_text, normalized_claim)
        if time_sensitive:
            def _recency_key(item: EvidenceItem) -> tuple[int, float]:
                dt = _evidence_published_dt(item) or _DATELESS_SENTINEL
                return (TIER_PRIORITY.get(item.source_tier, 99), -dt.timestamp())

            supporting.sort(key=_recency_key)
            refuting.sort(key=_recency_key)
            relevant.sort(key=_recency_key)

            superseding_result = self._evaluate_superseding_evidence(
                supporting=supporting,
                refuting=refuting,
            )
            if superseding_result is not None:
                return superseding_result

            aligned = supporting + refuting
            if aligned and all(_evidence_published_dt(item) is None for item in aligned):
                return (
                    "insufficient",
                    "low",
                    "该说法描述当前状态，但关联证据没有可核验日期，无法确认其仍然有效。",
                    aligned[:2],
                )

        elif bare_layoff:
            # Bare percentages have no recency cue, but still need a stable source order.
            supporting.sort(key=lambda item: TIER_PRIORITY.get(item.source_tier, 99))
            refuting.sort(key=lambda item: TIER_PRIORITY.get(item.source_tier, 99))

        # A repeated URL may have records with different tiers. Rank the
        # surviving records independently of the order of those duplicates.
        records = supporting + refuting
        supporting = self._unique_evidence(supporting)
        refuting = self._unique_evidence(refuting)
        if not time_sensitive:
            strongest = {item.url: TIER_PRIORITY[item.source_tier] for item in self._unique_evidence(records)}
            mixed_tiers = any(TIER_PRIORITY[item.source_tier] != strongest[item.url] for item in records)
            for side in (supporting, refuting):
                # Rank before truncation so two weaker records cannot hide a
                # stronger third citation. Preserve retrieval order for a pair.
                if mixed_tiers or len(side) > 2:
                    side.sort(key=lambda item: (strongest[item.url], item.url))
        # Only weigh a quantitative conflict against evidence we've already
        # deemed on-topic for this claim (subject-anchor + term overlap). Scanning
        # the raw pool let an unrelated source's number masquerade as a conflict —
        # e.g. a "美团裁员50%" claim flipped to 各方矛盾 by a "Meta 裁员20%" article
        # that the subject gate had already rejected.
        quantitative_conflict = self._detect_quantitative_conflict(
            claim_text=normalized_claim,
            evidence_pool=relevant,
            raw_evidence=evidence_pool,
            retrieval_bundle=retrieval_bundle,
        )
        if quantitative_conflict is not None:
            return quantitative_conflict

        if supporting and refuting:
            supporting_high_trust = [item for item in supporting if item.source_tier in HIGH_TRUST_SOURCE_TIERS]
            refuting_high_trust = [item for item in refuting if item.source_tier in HIGH_TRUST_SOURCE_TIERS]
            supporting_decisive = self._has_any_high_trust_hit(supporting_high_trust)
            refuting_decisive = self._has_any_high_trust_hit(refuting_high_trust)
            if supporting_decisive and not refuting_decisive:
                confidence = self._confidence_from_high_trust_hits(supporting_high_trust)
                selected = self._unique_evidence(supporting + refuting)
                return "supported", confidence, "高可信来源主要支持该说法，反向线索仍停留在低可信传播节点，当前先按支持处理。", selected[:2]
            if refuting_decisive and not supporting_decisive:
                confidence = self._confidence_from_high_trust_hits(refuting_high_trust)
                selected = self._unique_evidence(refuting + supporting)
                return "refuted", confidence, "高可信来源主要否定该说法，反向线索仍停留在低可信传播节点，当前先按否定处理。", selected[:2]
            confidence = "medium" if (supporting_high_trust or refuting_high_trust) else "low"
            selected = self._conflict_citations(refuting, supporting, prefer_recency=time_sensitive)
            return "conflicting", confidence, "公开来源中同时出现了支持和否定线索，当前应保持冲突态。", selected
        if refuting:
            high_trust_hits = [item for item in refuting if item.source_tier in HIGH_TRUST_SOURCE_TIERS]
            if self._has_any_high_trust_hit(high_trust_hits):
                confidence = self._confidence_from_high_trust_hits(high_trust_hits)
                return "refuted", confidence, "检索到与该说法高度相关的辟谣或否认来源，当前更倾向于判定为不成立。", refuting[:2]
            return "insufficient", "low", "相关证据存在否定信号，但可信度还不足以强判。", refuting[:2]
        if supporting:
            high_trust_hits = [item for item in supporting if item.source_tier in HIGH_TRUST_SOURCE_TIERS]
            if self._has_any_high_trust_hit(high_trust_hits):
                confidence = self._confidence_from_high_trust_hits(high_trust_hits)
                return "supported", confidence, "检索到与该说法高度相关的公开来源，当前更倾向于判定为成立。", supporting[:2]
            return "insufficient", "low", "找到了一些相关来源，但可信度还不足以强判。", supporting[:2]
        if relevant:
            return "insufficient", "low", "检索到了相关主体的公开报道，但其内容未直接涉及该具体说法，无法判定。", relevant[:2]
        if subject_anchors:
            return "insufficient", "low", f"已联网检索，未找到直接提及「{'、'.join(subject_anchors[:2])}」与该说法相关的公开报道。", []
        return "insufficient", "low", "检索结果与该说法的语义重合仍不足，先保持保守。", []

    def _subject_anchors_for_claim(self, *, claim_text: str, event: NormalizedEvent) -> list[str]:
        if is_broad_trend_claim(claim_text):
            return []
        claim_anchors = self._filter_subject_anchors(extract_subject_anchors(claim_text))
        if claim_anchors:
            return claim_anchors
        # The claim names no subject of its own. This is the split-sub-claim case:
        # "京东在今年…裁员" splits into "…裁员" + "主要针对的是中层", and the
        # predicate-only half loses 京东, so it floats with no anchor and the rule
        # engine can't align it to the obvious 京东砍层级 hits. Inherit the event's
        # subject so a split half still matches evidence about the same entity.
        # (Previously only question_only input fell back here, which missed the far
        # more common text_news split case.)
        return self._filter_subject_anchors(
            extract_subject_anchors(" ".join(filter(None, [event.title, event.summary, event.raw_input])))
        )

    def _filter_subject_anchors(self, anchors: list[str]) -> list[str]:
        return [anchor for anchor in anchors if not any(marker in anchor for marker in UNRELIABLE_ANCHOR_MARKERS)]

    def _evaluate_source_gap_claim(self, evidence_pool: list[EvidenceItem]) -> tuple[str, str, str, list[EvidenceItem]] | None:
        supporting = [item for item in evidence_pool if self._looks_like_source_gap_evidence(item)]
        if not supporting:
            return None
        high_trust_hits = sum(1 for item in supporting if item.source_tier in {"S", "A"})
        confidence = "medium" if high_trust_hits >= 1 else "low"
        return (
            "supported",
            confidence,
            "现有传播内容只有截图、聚合页或来源链不完整的材料，可支持“来源不足”的保守判断。",
            supporting[:2],
        )

    def _evaluate_broad_trend_claim(
        self,
        *,
        claim_text: str,
        normalized_claim: str,
        evidence_pool: list[EvidenceItem],
        subject_anchors: list[str],
    ) -> tuple[str, str, str, list[EvidenceItem]] | None:
        if subject_anchors or not is_broad_trend_claim(claim_text):
            return None

        topic = detect_trend_topic(normalized_claim) or detect_trend_topic(claim_text)
        if topic is None:
            return None

        supporting: list[EvidenceItem] = []
        for item in evidence_pool:
            haystack = self._normalize_claim(f"{item.title} {item.snippet} {item.source_name}")
            if topic not in haystack or self._contains_evidence_refutation(haystack):
                continue
            supporting.append(item)

        high_trust_hits = [item for item in supporting if item.source_tier in HIGH_TRUST_SOURCE_TIERS]
        if self._has_any_high_trust_hit(high_trust_hits):
            confidence = self._confidence_from_high_trust_hits(high_trust_hits)
            return (
                "supported",
                confidence,
                "检索结果里已经出现多条与该范围问题直接相关的公开报道，当前可以回答为“最近确实有相关消息”，但它不是单一事件。",
                high_trust_hits[:2],
            )
        if supporting:
            return "insufficient", "low", "检索里有一些相关报道，但高可信来源还不够，先保持保守。", supporting[:2]
        return None

    def _evaluate_resolution_claim(
        self,
        *,
        claim_text: str,
        normalized_claim: str,
        evidence_pool: list[EvidenceItem],
        subject_anchors: list[str],
    ) -> tuple[str, str, str, list[EvidenceItem]] | None:
        if not any(marker in claim_text or marker in normalized_claim for marker in RESOLUTION_CLAIM_MARKERS):
            return None

        unresolved_signals: list[EvidenceItem] = []
        for item in evidence_pool:
            if subject_anchors and not candidate_matches_subject_anchors(
                subject_anchors,
                item.title,
                item.snippet,
                item.source_name,
                item.relevance_reason,
            ):
                continue
            if self._looks_like_unresolved_evidence(item):
                unresolved_signals.append(item)

        if not unresolved_signals:
            return None

        high_trust_hits = [item for item in unresolved_signals if item.source_tier in HIGH_TRUST_SOURCE_TIERS]
        confidence = "medium" if high_trust_hits else "low"
        verdict = "conflicting" if high_trust_hits or len(unresolved_signals) >= 2 else "insufficient"
        return (
            verdict,
            confidence,
            "检索里仍有“正在核查 / 投诉持续 / 仅部分恢复”这类未收口信号，当前不能把事件直接说成已经完全解决或纯属误传。",
            unresolved_signals[:2],
        )

    def _normalize_claim(self, text: str) -> str:
        normalized = text.strip().lower()
        replacements = (
            ("是不是", ""),
            ("有没有", ""),
            ("最近", ""),
            ("有一个", ""),
            ("死掉了", "死亡"),
            ("死掉", "死亡"),
            ("死了", "死亡"),
            ("裁了", "裁员"),
            ("裁掉", "裁员"),
            ("停了", "停产"),
            ("关了", "停业"),
            ("倒了", "倒闭"),
            ("跑了", "跑路"),
            ("真的假的", ""),
            ("真的还是假的", ""),
            ("真假", ""),
            ("真的吗", ""),
            ("是否", ""),
            ("？", ""),
            ("?", ""),
            ("。", ""),
        )
        for old, new in replacements:
            normalized = normalized.replace(old, new)
        return normalized

    def _extract_terms(self, text: str) -> list[str]:
        ordered: list[str] = []
        seen = set()

        def push(term: str) -> None:
            if len(ordered) >= 48:
                return
            if term and term not in seen:
                seen.add(term)
                ordered.append(term)

        for term in re.findall(r"[a-z0-9]{2,}", text):
            push(term)

        for term in self._extract_quantity_tokens(text):
            push(term)

        # Strip high-frequency function chars before CJK chunking so they
        # don't pollute bigram windows (e.g. "\u7684\u4ea7\u54c1" \u2192 "\u4ea7\u54c1")
        cjk_text = re.sub(r"[\u7684\u4e86\u5728\u8fc7\u7740\u628a\u88ab\u8ba9\u7ed9\u8ddf]", "", text)
        for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", cjk_text):
            if len(chunk) <= 4:
                push(chunk)
                # Also emit 2-char bigrams so entities like "\u7f8e\u56e2" match
                if len(chunk) >= 3:
                    for idx in range(len(chunk) - 1):
                        push(chunk[idx : idx + 2])
                continue
            for window in (4, 3, 2):
                if len(chunk) < window:
                    continue
                for index in range(0, len(chunk) - window + 1):
                    push(chunk[index : index + window])
                    if len(ordered) >= 48:
                        return ordered

        return ordered

    @staticmethod
    def _equivalent_event(event: str) -> re.Pattern[str] | None:
        if _STOP_CLASSES.fullmatch(event):
            return _STOP_CLASSES
        # Keep the entire plan or preparation prefix. Only the action may
        # vary, and the object starts after the actual verb in the claim.
        prefix = _plan_prefix(event)
        for left, right in _EVENT_ALIASES:
            for action in (left, right):
                if not event.startswith(action, len(prefix)):
                    continue
                obj = re.sub(r"^[了过]", "", event[len(prefix) + len(action):])
                if not obj:
                    return None
                if prefix:
                    return re.compile(
                        rf"{re.escape(prefix)}(?:{left}|{right}){re.escape(obj)}" + _object_boundary(True)
                    )
                # Match the complete object before a sentence particle, a
                # coordinated predicate or a report about the event.
                modifier = "(?:正常|免费)?"
                if left == "举办":
                    modifier = r"(?:[一二两三四五六七八九十多几\d]+场)?(?:免费|公开|专题|正常)?"
                service = "(?:服务)?" if left == "恢复" else ""
                return re.compile(
                    rf"(?:{left}|{right})[了过]?{modifier}{re.escape(obj)}{service}"
                    r"(?=了?(?:$|[，,：:、\s]|并|而是|也未|未|没有|和|或|当天|的?(?:消息|报道|说法|传闻)"
                    rf"|{_EVENT_PURPOSE}|{_FACT_SUFFIX}"
                    r"|后(?=又|再|已|随即|公开|公布|发布|发放|分发|举行|举办"
                    # A participant and a second verb make the activity an
                    # independent predicate, even if it ends in 培训 or 演练.
                    r"|组织[^，,]+?(?:参加|参与|观摩|开展|进行|接受|出席|举办|举行)[^，,]"
                    r"|组织(?![^，,]*(?:培训|研讨会|调研会|演练|课程|会议))"
                    r"|向[^，,]+?(?:发放|分发|公布|发布)[^，,])"
                    r"|现场(?=座无虚席|已|有|出现|反响|气氛热烈|人头攒动|掌声)))"
                    r"(?!现场[^，,]*(?:培训|研讨会|调研会|演练|课程|会议))"
                )
        return None

    @staticmethod
    def _unverified_confirmation(remainder: str, obj: str) -> bool:
        # Scope qualifications before a named confirmation becomes a direct assertion.
        for clause in remainder.split("，"):
            reference = re.sub(r"^但(?:是)?\s*", "", clause.strip())
            reference = re.sub(r"^(这|该|此|上述|以上|相关)(?:条|则|篇)", r"\1", reference)
            report = _REPORT_REFERENCE.match(reference)
            if not report:
                continue
            qualifier = _REPORT_QUALIFIER.search(reference)
            if not qualifier and not _REPORT_CHECK.search(reference):
                continue
            if qualifier:
                detail = re.fullmatch(
                    r"(?:中提(?:及|到)的|所涉(?:及)?的?|称(?=另))(.+)",
                    reference[report.end():qualifier.start()],
                )
                if detail and obj not in detail[1] and not re.match(
                    r"(?:这|此|该|上述|以上|相关|全部|活动|事项|事件)", detail[1]
                ):
                    continue
            return True
        return False

    @staticmethod
    def _completion_speaker(actor: str) -> str:
        name = re.escape(actor)
        if actor.endswith("公司"):
            return rf"(?:{name}|(?:该|本)?公司)"
        return name

    @staticmethod
    def _completion_target(claim: re.Match[str]) -> str:
        # A complete report must name the same completed action and object.
        # Within a locally anchored reply the actor may be implicit or pronominal.
        actor, action, obj = claim.groups()
        return (
            rf"(?:{re.escape(actor)}|其)?(?:已|已经|业已|正式)?完成"
            rf"{re.escape(action)}了?{re.escape(obj)}(?:的?{_REPORT_HEAD})?"
        )

    @staticmethod
    def _completion_questions(segment: str, claim: re.Match[str]) -> list[str]:
        # Each question takes only the following reply. A named assertion in
        # the reply is independent evidence, even when separated by a comma.
        if "？" not in segment:
            return [segment]
        actor, action, obj = claim.groups()
        assertion = rf"{re.escape(actor)}{_COMPLETION_STATE}{re.escape(action)}了?{re.escape(obj)}(?=$|[，,])"
        parts = re.split(r"([^，,？]+？)", segment)
        result = [parts[0].rstrip("，,")]
        for index in range(1, len(parts), 2):
            answer = parts[index + 1].strip("，,")
            clauses = re.split(rf"[，,](?={assertion})", answer)
            result.append(parts[index] + clauses[0])
            result.extend(clauses[1:])
        return result

    @staticmethod
    def _completion_segment(segment: str, claim: re.Match[str]) -> str:
        # A plan identifies the transaction. Only a completion statement about
        # that transaction establishes its outcome, including for generic actors.
        actor, action, obj = claim.groups()
        speaker = VerdictEngine._completion_speaker(actor)
        # Consume the whole connector at a predicate boundary. The following
        # verb need not be a reporting verb to preserve the preceding reply.
        ending = (
            rf"(?:{re.escape(obj)}|完成|{_REPORT_HEAD}|{_COMPLETION_VERB}|{_COMPLETION_CHECK}"
            rf"|{_COMPLETION_FALSE}|{_COMPLETION_TRUE})"
        )
        # Keep negated verification intact until the report and its agent can
        # be checked together. Only a genuine conjunction starts a new clause.
        status = (
            rf"{_COMPLETION_UNVERIFIED}(?:得到|获得|获|经|被|由)?"
            rf"(?:(?:{speaker}|其|官方|校方|学校|院方|医院)的?)?{_COMPLETION_MODIFIER}{_COMPLETION_CHECK}"
        )
        segment = re.sub(
            rf"({ending})(?:[，,](?:{speaker})?)?"
            rf"(?!{_REPLY_JOIN}?{status}(?=$|[，,]|{_REPLY_JOIN}))"
            rf"{_REPLY_JOIN}(?:{_COMPLETION_INTRO})?\s*[，,：:]?\s*",
            r"\1，", segment,
        )
        # A question supplies an antecedent, but only its answer supplies a stance.
        question, mark, answer = segment.partition("？")
        negative = _COMPLETION_NEGATIVE
        predicate = rf"{re.escape(action)}了?{re.escape(obj)}"
        if mark:
            question = question.removesuffix("吗")
            question = re.sub(rf"^((?:网传|据传)?{re.escape(actor)})是否", r"\1", question)
            assertion = rf"{re.escape(actor)}{_COMPLETION_STATE}{predicate}"
            # A complete answer stands on its own, including after an unrelated question.
            if re.match(rf"{assertion}(?=$|[，,])", answer) or not re.fullmatch(
                rf"(?:网传|据传)?{assertion}", question,
            ):
                mark = ""
                segment = answer
            else:
                segment = question + "，" + answer
        match = re.search(
            rf"{re.escape(actor)}(?P<state>[^，,]*?){predicate}(?=$|[，,])", segment,
        )
        target = VerdictEngine._completion_target(claim)
        # A bare quoted proposition can also match the transaction search.
        # Parse the speaker's reply as a whole before interpreting its tense.
        if match and re.fullmatch(
            rf"{_COMPLETION_REPLY}{_COMPLETION_VERB}了?{target}",
            segment[match.start() + len(actor):match.end()],
        ):
            segment = segment[match.start():]
            match = None
        if match:
            state = match["state"]
            if ENTITY_PATTERN.search(state) or _OTHER_ACTOR.search(state):
                return ""
            tail = segment[match.end():].lstrip("，,")
        elif re.match(rf"(?:网传|据传)?{re.escape(actor)}", segment):
            # A standalone clarification needs a named actor and the full
            # proposition. A bare reference needs a preceding assertion.
            state = ""
            tail = re.sub(r"^(?:网传|据传)", "", segment)
        else:
            return ""
        # Match the whole completion predicate, then keep its adjacent
        # clarification in scope before choosing a stance.
        result = ""
        negative_question = bool(mark and re.fullmatch(rf"{_COMPLETION_REPLY}{negative}", state))
        if not mark and re.fullmatch(rf"{_COMPLETION_REPLY}{negative}", state):
            result = "并未" + claim[0]
        elif not mark and re.fullmatch(_COMPLETION_POSITIVE, state):
            if not re.search(r"网传|传闻|传言|据传", segment[:match.start()]):
                result = claim[0]
        reference = rf"(?:该笔|该项|该|这笔|此次)?(?:交易|{re.escape(action)})?"
        report_target = rf"(?:{_COMPLETION_REPORT}|{target})" if match else target
        # A reporting party before the transaction competes with its actor as
        # the antecedent. Require an explicit local speaker in that case.
        prefix = segment[:match.start()] if match else ""
        ambiguous = ENTITY_PATTERN.search(prefix) or _OTHER_ACTOR.search(prefix)
        if match and not ambiguous:
            speaker = rf"(?:{speaker}|其)"
        # Keep a reporting introduction attached to its quoted predicate.
        # A different speaker or an intervening topic still ends the scope.
        introduction = rf"({speaker}){_COMPLETION_INTRO}"
        tail = re.sub(rf"(^|[，,]){introduction}\s*[，,：:]?\s*", r"\1\2", tail)
        tail = re.sub(rf"(^|[，,])({speaker})?经核实\s*[，,：:]?\s*", r"\1\2", tail)
        for clause in re.split(r"[，,]", tail):
            # The reported text may repeat the speaker of the introduction.
            local = re.match(rf"(?:{speaker})+", clause)
            if local:
                ambiguous = False
                clause = clause[local.end():]
            elif ambiguous:
                break
            # An unverified report removes support but can be resolved by the
            # next in-scope clarification. A foreign agent ends this scope.
            if re.fullmatch(
                rf"{report_target}{_REPLY_JOIN}?{status}(?:{_REPLY_JOIN}{status})*"
                rf"|{_COMPLETION_UNVERIFIED}{_COMPLETION_MODIFIER}{_COMPLETION_CHECK}了?{report_target}",
                clause,
            ) or (match and re.fullmatch(status, clause)):
                result = ""
                continue
            # Active and passive replies share the same reference and polarity.
            # An explicit agent after 被 must be the actor of this transaction.
            reply = re.fullmatch(
                rf"(?:对(?:此|{report_target}))?{_COMPLETION_REPLY}(?P<active>{_COMPLETION_VERB})"
                rf"(?:了?{report_target})?"
                rf"|{report_target}{_COMPLETION_PASSIVE}(?:{speaker})?"
                rf"{_COMPLETION_MODIFIER}(?P<passive>{_COMPLETION_VERB})", clause
            )
            if not match and not re.search(target, clause):
                break
            # A short reply refers to the question as phrased. An explicit
            # completed proposition has its own polarity, even after a negative question.
            reverse = negative_question and not re.search(target, clause)
            if reply:
                verb = reply["active"] or reply["passive"]
                denied = verb in ("否认", "辟谣")
            elif re.fullmatch(rf"{report_target}{_COMPLETION_FALSE}", clause) or (
                mark and _REPORT_DENIAL.fullmatch(clause)
            ):
                denied = True
            elif re.fullmatch(rf"{report_target}{_COMPLETION_TRUE}", clause) or (
                mark and _REPORT_CONFIRMATION.fullmatch(clause)
            ):
                denied = False
            else:
                denied = None
            if denied is not None:
                if denied != reverse:
                    return "并未" + claim[0]
                result = claim[0]
                continue
            if re.fullmatch(rf"{reference}(?:目前|至今|仍|还)*{negative}", clause) or re.fullmatch(
                rf"{_COMPLETION_REPLY}{negative}{re.escape(action + obj)}", clause
            ):
                return "并未" + claim[0]
            if re.fullmatch(rf"{reference}(?:目前|现)?(?:已|已经|正式|顺利)+完成", clause):
                result = claim[0]
                continue
            if not re.fullmatch(rf"{reference}(?:仍|尚|还)?(?:需|待|须|有待)[^，,]*审批", clause):
                break
        return result

    @staticmethod
    def _split_returned_denial(text: str, subject: str, event: str) -> str:
        # An explicit return to the original actor after another institution
        # starts a separate assertion. Keep both sides for ordinary alignment.
        clauses = re.split(r"([，,。！？!?；;\n])", text)
        for index in range(4, len(clauses), 2):
            first, other, denial = clauses[index - 4:index + 1:2]
            if not first.strip().endswith(subject + event) or subject in other or not ENTITY_PATTERN.search(other):
                continue
            if clauses[index - 3] not in "，," or clauses[index - 1] not in "，,":
                continue
            if re.fullmatch(rf"{re.escape(subject)}(?:明确)?(?:否认|{_EVENT_NEGATION}){re.escape(event)}", denial.strip()):
                clauses[index - 1] = "；"
        return "".join(clauses)

    @staticmethod
    def _direct_event_segment(segment: str, subject: str, event: str, event_pattern: re.Pattern[str] | None) -> str:
        # Only the assertion outside the condition can supply a stance.
        condition = _CONDITION.search(segment)
        if condition and segment.startswith(subject) and condition.start() < len(subject):
            condition = _CONDITION.search(segment, len(subject))
        if condition:
            before = segment[:condition.start()]
            if event in before:
                segment = before
            else:
                tail = re.split(r"[，,]", segment[condition.end():])[-1].strip()
                if not tail.startswith(TIME_SENSITIVE_CLAIM_MARKERS):
                    return ""
                # A time reference alone does not turn a future consequence
                # into an assertion. Require a dated denial or a completed act.
                if not any(marker in tail for marker in CLAIM_NEGATION_MARKERS) and "已" not in tail:
                    return ""
                segment = before + tail

        # With 分别, each participant gets only its corresponding predicate.
        # Do this before term overlap, which would otherwise combine both objects.
        if "分别" in segment:
            names, _, predicates = segment.partition("分别")
            actors = _COORDINATION.split(re.split(r"[，,：:]", names)[-1])
            if len(actors) > 1 and subject in actors:
                distributed, separator, followup = predicates.replace(",", "，").partition("，")
                actions = _COORDINATION.split(distributed)
                if len(actors) != len(actions):
                    return ""
                selected = actions[actors.index(subject)]
                verb = _OBJECT_ACTION.match(event)
                shared_verb = verb[1] if verb else event[:2]
                for pair in _EVENT_ALIASES:
                    if shared_verb in pair and actions[0].startswith(pair):
                        shared_verb = actions[0][:2]
                        break
                if actions[0].startswith(shared_verb) and not selected.startswith(shared_verb):
                    selected = shared_verb + selected
                if event_pattern:
                    selected = event_pattern.sub(lambda _: event, selected)
                # Preserve the shared plan and any later independent assertion.
                # The selected predicate still needs normal tense and polarity checks.
                plan = _PLANNED.search(actions[0])
                if plan and not _PLANNED.search(selected):
                    selected = plan[0] + selected
                segment = subject + selected + separator + followup
                if event not in segment:
                    return ""

        before, direct, tail = segment.partition(event)
        if not direct or subject not in before:
            return segment
        # Check each mention independently so a plan or a different actor
        # cannot mask a later assertion by the named institution.
        while direct:
            prefix, _, between = before.rpartition(subject)
            local = re.split(r"[，,：:]", between)[-1]
            # A new actor resets the implicit subject across clauses. Sharing
            # requires coordination in the same subject phrase.
            other_actor = ENTITY_PATTERN.search(between) or _OTHER_ACTOR.search(between)
            # A possessive phrase changes the head of the subject, even in
            # a coordinated name such as "甲校与乙校的学生".
            shared = _SHARED_SUBJECT.match(between) and local == between and "的" not in between
            if not (
                (other_actor and not shared) or "分别" in between
                or _PLANNED.search(local) or _DRAFT_NOTICE.match(tail)
            ):
                break
            skipped, direct, tail = tail.partition(event)
            before += event + skipped
        if not direct:
            return ""
        if VerdictEngine._different_institution_role(subject, between):
            return ""
        # A completion modifier can intervene between a verification verb and
        # the event. A quoted report also supplies no stance of its own.
        if _EVENT_UNCERTAIN.search(between) or _REPORT_QUALIFIER.search(local):
            return ""
        if _EVENT_QUOTATION.fullmatch(local) and re.match(_EVENT_NOUN_SUFFIX, tail):
            return ""
        # A preceding status clause is not a modifier of the next predicate.
        if _OPERATION_PREDICATE.search(between) and re.search(r"[，,]", between):
            before = subject + re.split(r"[，,]", between)[-1]
        if local.endswith("还未"):
            before = subject + "并未"
        elif _EVENT_DENIAL.search(between):
            # A longer object following a negated opening is a different predicate.
            if event.startswith("开放") and re.match(r"[\u4e00-\u9fff]", tail) and not tail.startswith(
                ("了", "的消息", "的说法", "的报道", "的传闻", "并", "后", "也", "和", "或")
            ):
                return ""
            before = _EVENT_DENIAL.sub("并未", before)
        # Resolve the scope of the assertion before discarding another action.
        action, _, rest = tail.replace(",", "，").partition("，")
        if _REPORT_QUALIFIER.search(action) or _REPORT_CHECK.search(action):
            return ""
        if action.startswith("后"):
            if _is_followup_activity_name(action):
                if not event_pattern or not rest:
                    return ""
                clauses = rest.split("，")
                for index, clause in enumerate(clauses):
                    if subject not in clause.partition(event)[0] or not event_pattern.search(clause):
                        continue
                    # Keep adjacent qualifications for the usual report and polarity checks.
                    # A different institution or a new event ends this assertion's scope.
                    scope = [clause]
                    for adjacent in clauses[index + 1:]:
                        other = adjacent.strip().removeprefix(subject)
                        # In 该消息未获清江大学证实, the institution verifies the report.
                        # Ignore that role only for the actor boundary, keeping the full clause below.
                        if _REPORT_REFERENCE.match(other) and _REPORT_CHECK.search(other):
                            other = re.sub(rf"(?<=获){re.escape(subject)}(?=(?:证实|核实|确认)$)", "", other)
                        if ENTITY_PATTERN.search(other):
                            break
                        has_action = any(verb in other for pair in _EVENT_ALIASES for verb in pair)
                        if has_action and not event_pattern.search(other):
                            break
                        scope.append(adjacent)
                    assertion = VerdictEngine._direct_event_segment("，".join(scope), subject, event, event_pattern)
                    if assertion:
                        return assertion
                return ""
            if "的" in action and "了" not in action and not _REPORT_REFERENCE.search(action):
                return ""
            if re.search(r"(?:并未|未能|没有)落实$", action):
                return ""
        # Inspect each clause independently. Keep direct references and
        # event-specific polarity even after a separate denial or confirmation.
        retained = []
        separate_status = False
        for clause in rest.split("，"):
            clause = clause.strip()
            if not clause:
                continue
            if separate_status and _REPORT_REFERENCE.match(clause):
                continue
            separate_status = False
            if _REPORT_QUALIFIER.match(clause) or (
                _REPORT_REFERENCE.match(clause) and _REPORT_CHECK.search(clause)
            ):
                return ""
            separate = _FOLLOWUP_DENIAL.fullmatch(clause)
            # In 向学生宣布举办讲座后收取报名费 the event is embedded in
            # the timing of collection. Keep other explicit event denials.
            if separate and clause.count(event) == 1 and re.fullmatch(
                rf"向[^，,]+?宣布{re.escape(event)}后收取(?:{_FEE_OBJECT})?", separate[1]
            ):
                continue
            # Check each denial after collection independently. A literal event
            # substring can also name a longer object or modify a fee predicate.
            if separate and event[:2] in ("举办", "举行") and "收取" in separate[1]:
                denials = re.split(r"(?:并|且|也)否认(?:曾)?", separate[1].partition("收取")[2])[1:]
                if denials:
                    obj = re.escape(event[2:].lstrip("了过"))
                    equivalent = VerdictEngine._equivalent_event(event)
                    for denied in denials:
                        # A coordinated action ends the predicate. Time and
                        # location modifiers remain part of it for full matching.
                        predicate = re.split(r"(?:以及|及|和|与|或|并|且|、)", denied, maxsplit=1)[0]
                        predicate = re.sub(rf"(?:{_EVENT_NOUN_SUFFIX}|等活动)$", "", predicate)
                        if (
                            (equivalent and equivalent.fullmatch(predicate))
                            or re.fullmatch(rf"办[了过]?{obj}|{obj}(?:已|已经|确已|实际)?(?:举行|举办|发生)", predicate)
                            or _REPORT_REFERENCE.fullmatch(denied)
                        ):
                            retained.append(clause)
                            break
                    continue
            # An operating status for a different object does not negate the event.
            status = _OPERATION_PREDICATE.search(clause)
            if status and _location_description(clause):
                # A nominal status cannot supply polarity after a foreign reply is removed.
                continue
            if status and status.end() == len(clause):
                obj = clause[:status.start()].removeprefix(subject).removeprefix("原有")
                if obj and obj not in event and not any(marker in obj for marker in CLAIM_NEGATION_MARKERS):
                    separate_status = True
                    continue
            # A new actor or a longer object cannot reverse this assertion.
            actor = clause.partition(event)[0].removeprefix(subject)
            if event in clause and _OTHER_ACTOR.search(actor):
                continue
            # An independent action can still carry a negative marker after its
            # reply has been removed or placed in a different sentence.
            if (
                event not in clause and _LOCATION_SUBJECT.match(clause) and _context_action(clause)
                and not (_EVENT_REFERENCE.search(clause) or ENTITY_PATTERN.search(clause) or _LOCAL_INSTITUTION.search(clause))
            ):
                continue
            if ENTITY_PATTERN.search(actor) or re.search(r"(?:职校|中学|小学|企业|机构)(?:明确)?(?:否认|辟谣)", actor):
                break
            if event in clause and event_pattern and not event_pattern.search(clause):
                continue
            if event in clause or _REPORT_REFERENCE.match(clause):
                retained.append(clause)
                continue
            if separate and (
                re.fullmatch(r"(?:向[^，,]+?)?收取", separate[1])
                or _OTHER_ACTION_WITH_OBJECT.fullmatch(separate[1])
                or separate[1] == "收费"
                or re.fullmatch(r"提高.+费", separate[1])
            ):
                continue
            if _REPORT_CHECK.search(clause) or _REPORT_QUALIFIER.search(clause):
                continue
            if re.fullmatch(r"(?:另有|另一)[^，,]+被取消", clause):
                continue
            retained.append(clause)
        rest = "，".join(retained)
        segment = before + direct + action + ("，" + rest if rest else "")
        # A predicate with its own object can end in the same verb as an
        # event denial. Match the entire predicate before isolating it.
        denial = re.match(r"(?:也|并)?(?:未能?|没有)([^，,]+)", action)
        if denial and event not in tail:
            predicate = denial[1].strip()
            if _UNCONFIRMED.fullmatch(predicate):
                return ""
            if _EVENT_OUTCOME.fullmatch(predicate):
                # The shared polarity detector recognizes 并未, not bare 未.
                segment = before + direct + "并未" + predicate + ("，" + rest if rest else "")
            elif _OTHER_ACTION_WITH_OBJECT.fullmatch(predicate):
                segment = before + direct + ("，" + rest if rest else "")
            else:
                # An unknown denial cannot establish a positive fact.
                return ""
        if action.startswith("后") and any(word in action for word in CONTEXT_ONLY_MARKERS):
            if not any(marker in segment for marker in EVIDENCE_REFUTING_MARKERS):
                segment = before + direct
        if not action and rest:
            followup = rest.partition("，")[0].strip()
            followup = followup.removeprefix(subject)
            other_action = any(
                action in followup for action in ACTION_MARKERS
                if action not in OFFICIAL_RESPONSE_MARKERS and action not in CLAIM_NEGATION_MARKERS
            )
            # A bare denial can refer back to the event. A denial with a
            # different explicit object cannot reverse the preceding assertion.
            denied_object = followup.partition("否认")[2].removeprefix("了")
            refers_back = denied_object.startswith(("这", "此", "该", "上述", "相关")) or denied_object in (
                "消息", "报道", "说法", "传闻", "传言"
            )
            other_denial = (
                re.match(r"(?:并未|没有|未曾).+", followup)
                or (denied_object and not refers_back)
                or re.search(r".+的(?:消息|报道|说法|传闻)不实", followup)
            )
            if len(event) > 2 and event[2:] in followup:
                other_denial = False
            other_event = (other_action or event[:2] in followup or other_denial
                           or re.search(r"(?:其他|另[一有])(?:消息|公告|通知|报道)", followup))
            if ENTITY_PATTERN.search(followup) or (event not in followup and other_event):
                segment = before + direct
        if re.search(r"(?:并未|没有|未曾)[^，,]+[，,]\s*$", between):
            return subject + segment[len(before):]
        # A fully repeated institution can introduce a separate event. Keep a
        # denial immediately before its object and same-event contradictions.
        if subject in prefix and event not in tail and not prefix.rstrip("，, ").endswith(("否认", "辟谣")):
            return subject + segment.rpartition(subject)[2]
        return segment

    @staticmethod
    def _different_institution_role(subject: str, text: str) -> bool:
        return (subject.endswith(("大学", "学校")) and any(role in text for role in ("院方", "该院", "该医院"))
                or subject.endswith("医院") and any(role in text for role in ("校方", "该校", "该学校")))

    @staticmethod
    def _bind_event_report_denials(
        clauses: list[str], subject: str, event: str, predicate: re.Pattern[str],
        confirmation: re.Pattern[str], *, planned: bool,
    ) -> None:
        # Resolve the whole proposition before testing for independent stances.
        # In 并未开通夜诊的消息不实 the denial applies to the negative report.
        when = r"(?:随后|此后|之后|接着)?"
        actor = rf"(?:{ENTITY_PATTERN.pattern}|{_LOCAL_INSTITUTION.pattern})"
        reference = rf"(?:这一{_REPORT_HEAD}|{_REPORT_REFERENCE.pattern})"
        # A role can stand for the named speaker only when its institution
        # is unique among the preceding mentions of that kind.
        roles = (
            (("医院", "卫生院"), r"院方|[该本]院|[该本]医院"),
            (("大学", "学校", "中学", "小学", "职校"), r"校方|[该本]校|[该本]学校|[该本]大学"),
            (("诊所",), r"诊所方|[该本]诊所"),
        )
        endings, role = next(((names, label) for names, label in roles if subject.endswith(names)), ((), ""))
        speaker = re.escape(subject)
        if role:
            speaker = rf"(?:{speaker}|{role}|{actor})"
        reply = rf"{when}(?P<speaker>{speaker})?(?:明确|正式)?(?:否认|辟谣)了?{reference}"
        # A plan is itself the proposition. Keep its wording (including 已
        # in 已计划) and separate only the negation that applies to it.
        modifiers = rf"(?P<negative>{_EVENT_NEGATION})?" if planned else _EVENT_MODIFIERS
        content = rf"{modifiers}(?P<event>.+?)的?{_REPORT_HEAD}"
        quotation = re.compile(rf"{_QUOTATION_VERB}{modifiers}(?P<event>.+?)(?:{_EVENT_NOUN_SUFFIX})?")
        report = re.compile(
            rf"{when}(?P<actor>{actor}){content}"
            rf"(?P<denial>{_DENIAL_SUFFIX}|{_REPLY_JOIN}{reply})?"
        )
        # A complete action can itself end in an institution-like noun.
        target = rf"{_EVENT_TIME}(?:{_EVENT_NEGATION})?(?:正式)?{predicate.pattern}"
        explicit = re.compile(
            rf"{when}(?P<speaker>{speaker})?(?:明确|正式)?(?:否认|辟谣)了?"
            rf"(?:(?!{target})(?P<actor>{re.escape(subject)}|{actor}))?{content}"
        )
        followup = re.compile(rf"(?:{reply}|{when}{reference}{_DENIAL_SUFFIX})")
        # A named assertion can be the antecedent even without a report noun.
        assertion = re.compile(
            rf"{when}(?P<actor>{actor}){when}(?:(?:再次|重新|明确)?(?:确认|证实))?"
            rf"{modifiers}(?P<event>.+)"
        )
        # Parse the original clauses before removing resolved reports. A named
        # reply has its own boundary even when joined to a report by 并且.
        antecedents = set()
        original = clauses.copy()
        for index, clause in enumerate(original):
            clause = clause.strip()
            # Resolve the target before ordinary denial handling can treat
            # the denial and the negation inside its object as one negative.
            proposition = report.fullmatch(clause)
            joined = proposition and proposition['denial']
            response = None if joined else followup.fullmatch(clause)
            if response:
                proposition = None
            direct = None if response or joined else explicit.fullmatch(clause)
            if direct:
                proposition = response = direct
                name = direct['speaker']
                is_role = name and role and re.fullmatch(role, name)
                prior = _previous_event_index(original, predicate, index)
                # A named object determines whose event is denied. Otherwise
                # resolve the speaker against the original preceding clauses.
                owner = direct['actor'] or name
                if not direct['actor'] and (not name or is_role):
                    candidates = {n for n in antecedents if not is_role or n.endswith(endings)}
                    owner = next(iter(candidates)) if len(candidates) == 1 else None
                    # A confirmation establishes a local speaker until another
                    # institution intervenes. Ignore unrelated predicates.
                    if not name and prior is not None and _confirms_event(original[prior].strip(), confirmation, predicate):
                        intervening = original[prior + 1:index]
                        if not any(re.search(actor, item) for item in intervening):
                            owner = subject
                if owner:
                    antecedents.add(owner)
                if name and not is_role:
                    antecedents.add(name)
            else:
                if not proposition:
                    if response:
                        name = response['speaker']
                        is_role = name and role and re.fullmatch(role, name)
                        if name and not is_role:
                            antecedents.add(name)
                        if not clauses[index]:
                            continue
                        # Bind before filtering any different object. A neutral
                        # clause does not change the last reported proposition.
                        for prior in range(index - 1, -1, -1):
                            mention = original[prior].strip()
                            if _OPERATION_PREDICATE.search(mention) and not _location_description(mention):
                                break
                            # A quoted institution belongs to the content. Parse the
                            # reporting verb before matching an institutional speaker.
                            quote = quotation.fullmatch(_context_predicate(mention))
                            if quote:
                                # Denying a negative report agrees with the confirmation.
                                if predicate.fullmatch(quote['event']) and (name == subject or not name and antecedents == {subject}):
                                    source = _previous_event_index(original, predicate, prior)
                                    if source is not None and _confirms_event(original[source], confirmation, predicate):
                                        clauses[source] = subject + ("" if quote['negative'] else "并未") + event
                                clauses[prior] = clauses[index] = ""
                                break
                            reported = report.fullmatch(mention)
                            if reported:
                                # A separate report owns the reference even when
                                # its object will be removed by the next pass.
                                if not predicate.search(reported['event']):
                                    clauses[index] = ""
                                break
                            previous = assertion.fullmatch(mention)
                            if not previous:
                                # A denial by an incompatible role is a reply, not a new
                                # announcement for the target institution's own reply.
                                if (
                                    is_role and predicate.search(mention)
                                    and re.search(r"(?:否认|辟谣)", mention)
                                    and VerdictEngine._different_institution_role(subject, mention)
                                ):
                                    continue
                                # A separate announcement can have a role or an omitted
                                # speaker. Resolve it before looking for an older institution.
                                heading = re.search(rf"{_EVENT_NOUN_SUFFIX}$", mention) and not _REPORT_REFERENCE.fullmatch(mention)
                                if _context_action(mention) or heading:
                                    if not predicate.search(mention):
                                        clauses[prior] = ""
                                    clauses[index] = ""
                                    break
                                continue
                            content = previous['event']
                            if not _has_event_action(content) and not _plan_prefix(content):
                                # A place description names a location. A new
                                # announcement or speaker starts a new context.
                                if _location_description(mention):
                                    continue
                                if _NAMED_LOCATION.match(mention) or _context_action(content):
                                    # The reply belongs to this separate action. Keep its
                                    # polarity out of the earlier event's evidence span.
                                    if not predicate.search(mention):
                                        clauses[prior] = ""
                                    clauses[index] = ""
                                break
                            match = predicate.fullmatch(previous['event'])
                            if previous['actor'] != subject or not match:
                                if not predicate.search(previous['event']):
                                    clauses[index] = ""
                            elif not name or name == subject or is_role:
                                ambiguous = is_role and any(n.endswith(endings) and n != subject for n in antecedents)
                                polarity = "" if previous['negative'] else "并未"
                                clauses[prior] = "" if ambiguous else subject + polarity + event
                                clauses[index] = ""
                            break
                    else:
                        # An action object can end in an institution suffix. Only
                        # the speaker of a complete assertion supplies attribution.
                        named = assertion.fullmatch(clause)
                        if named and (_has_event_action(named['event']) or _plan_prefix(named['event'])):
                            antecedents.add(named['actor'])
                        else:
                            antecedents.update(m[1] for m in re.finditer(rf"{when}({actor})", clause))
                    continue
                owner = proposition['actor']
                antecedents.add(owner)
                response = proposition
                if not proposition['denial']:
                    if index + 1 == len(clauses):
                        continue
                    response = followup.fullmatch(clauses[index + 1].strip())
                    if not response:
                        continue
                name = response['speaker']
                is_role = name and role and re.fullmatch(role, name)
                if name and not is_role:
                    antecedents.add(name)
            # The report and its speaker are antecedents even for a different
            # action. Only the claimed action and object can supply a stance.
            reported = proposition['event'].replace("了", "")
            match = predicate.match(reported)
            relevant = (
                owner == subject
                and match is not None
                and _has_event_object(reported, match[0])
            )
            if response is direct:
                if not relevant:
                    # A short report heading can name an unrelated object without
                    # a verb. Preserve fronted objects and coordinated denials for
                    # the ordinary event matcher (e.g. 讲座已举行).
                    action = event[len(_plan_prefix(event)):]
                    verb = _OBJECT_ACTION.match(action)
                    obj = action[verb.end(1) if verb else 2:]
                    if proposition['negative'] or _has_denied_action(reported) or (obj and obj not in reported):
                        clauses[index] = ""
                        # An explicit denial can resolve a different proposition.
                        # Remove its quoted wording together with the reply so its
                        # polarity cannot leak into the earlier confirmation.
                        if index and not direct['actor']:
                            quote = quotation.fullmatch(_context_predicate(original[index - 1].strip()))
                            if quote and quote['event'] == reported and quote['negative'] == direct['negative']:
                                clauses[index - 1] = ""
                    continue
                # An unverified mention supplies no independent stance. Its
                # qualification must not suppress a later explicit denial.
                if prior is not None:
                    mention = original[prior]
                    prefix = mention[:predicate.search(mention).start()]
                    if _REPORT_QUALIFIER.search(mention) or _EVENT_QUOTATION.search(prefix):
                        clauses[prior] = ""
                if not proposition['negative']:
                    # Preserve direct retractions and independent confirmations.
                    clauses[index] = subject + "否认" + event + "的消息"
                else:
                    clauses[index] = subject + event
                continue
            ambiguous = is_role and any(n.endswith(endings) and n != subject for n in antecedents)
            if relevant and name and not is_role and name != subject:
                continue
            if response is not proposition:
                clauses[index + 1] = ""
            if not relevant or ambiguous:
                clauses[index] = ""
                continue
            clauses[index] = subject + ("" if proposition['negative'] else "并未") + event

    @staticmethod
    def _event_assertions(
        text: str, subject: str, event: str, event_pattern: re.Pattern[str] | None,
    ) -> list[str]:
        # A repeated explicit predicate can carry its own polarity. Keep
        # report references, conditions and bare denials with their antecedent.
        action = _OBJECT_ACTION.match(event)
        planned = bool(_plan_prefix(event))
        boundary = _object_boundary(planned) if action or planned else ""
        predicate = event_pattern or re.compile(re.escape(event) + boundary)
        clauses = re.split(r"[，,]", text)
        # Ordered references need both original clauses for the later resolver.
        if len(clauses) >= 3 and _ORDERED_DENIAL.fullmatch(clauses[-1].strip()):
            pair = []
            for clause in clauses[:-1]:
                mention = clause.strip()
                if _location_description(mention):
                    continue
                if (
                    predicate.search(mention) or _EVENT_REFERENCE.search(mention)
                    or _OPERATION_PREDICATE.search(mention) or _context_action(mention)
                    or ENTITY_PATTERN.search(mention) or _LOCAL_INSTITUTION.search(mention)
                ):
                    pair.append(clause)
            if len(pair) == 2:
                return ["，".join([*pair, clauses[-1]])]
            if len(pair) > 2 and any(
                _NAMED_LOCATION.match(clause.strip()) or _context_action(clause.strip()) for clause in pair
            ):
                # A speaker at a location can introduce a third proposition.
                # An ambiguous ordered reply cannot reverse a separate stance.
                clauses.pop()
        first = predicate.search(clauses[0])
        if _CONDITION.search(text) or (first and _is_followup_activity_name(clauses[0][first.end():])):
            return [text]

        def foreign_institution(name: str) -> bool:
            remainder = name.removeprefix(subject)
            return bool(
                remainder.startswith(("他校", "外校", "其他学校", "其他医院"))
                or ENTITY_PATTERN.search(remainder)
                or _OTHER_ACTOR.search(remainder)
                or VerdictEngine._different_institution_role(subject, remainder)
            )

        def reply_parts(prefix: str) -> tuple[str, str]:
            # In 校方否认某校停课, the school after 否认 is the object.
            actor, *objects = re.split(r"(?:否认|辟谣)了?", prefix, maxsplit=1)
            return actor, objects[0] if objects else ""

        parts = []
        start = 0
        confirmation = re.compile(
            rf"(?:随后|此后|之后|接着)?{re.escape(subject)}(?:随后|此后|之后|接着)?"
            r"(?:再次|重新|明确)?(?:确认|证实)"
        )
        plan = _plan_prefix(event)
        verb = event[len(plan):]
        family = next((pair for pair in _EVENT_ALIASES if verb.startswith(pair)), ())
        base_action = _OBJECT_ACTION.match(verb)
        actions = family or ((base_action[1],) if base_action else ())
        other_denial = re.compile(
            rf"{_EVENT_NEGATION}{re.escape(plan) if planned else _EVENT_TIME}(?:{'|'.join(actions)})"
        ) if actions else None
        if (planned or _has_event_action(event)) and _REPORT_REFERENCE.search(text):
            VerdictEngine._bind_event_report_denials(clauses, subject, event, predicate, confirmation, planned=planned)
        for index in range(1, len(clauses)):
            clause = clauses[index].strip()
            match = predicate.search(clause)
            # A denial of another object cannot qualify the preceding event,
            # even when it repeats the verb or names the notice publisher.
            if (action or planned or event_pattern) and (denied := re.search(r"(?:否认|辟谣)(.+)", clause)):
                obj = denied[1].replace("了", "")
                if action and action[1] in obj and not _has_event_object(obj, event):
                    clauses[index] = ""
                    continue
                # Match the whole denied predicate from its start. A shared
                # object or an action inside a plan cannot retract the prior event.
                actor = _LOCAL_INSTITUTION.match(obj) or ENTITY_PATTERN.match(obj)
                # A name ending in 平台 can also be the object of the action.
                if actor and not _has_denied_action(actor[0]):
                    obj = obj[actor.end():]
                target = _event_predicate(obj)
                if _has_denied_action(target) and (
                    not predicate.match(target) or (not event_pattern and not _has_event_object(target, event))
                ):
                    clauses[index] = ""
                    continue
            if not match:
                # An incomplete object must not split a stance or supply its
                # polarity. Keep the original clauses for speaker resolution.
                if ((action or planned) and event in clause) or (family and other_denial.search(clause)):
                    clauses[index] = ""
                    continue
                # A separate negative statement about another object cannot
                # reverse a preceding confirmation of this event.
                if action and _EVENT_REFERENCE.search(clauses[index - 1]) and re.search(
                    rf"{_EVENT_NEGATION}{action[1]}", clause
                ):
                    clauses[index] = ""
                continue
            previous = "，".join(clauses[start:index])
            prefix = re.sub(r"^(?:随后|此后|之后|接着)", "", clause[:match.start()])
            prior = _previous_event_index(clauses, predicate, index, start)
            if prior is None:
                # A new named event starts its own scope after a different
                # object or an unrelated report heading.
                if prefix.startswith(subject) and (
                    _EVENT_REFERENCE.search(previous) or event in previous
                    or (other_denial and other_denial.search(previous))
                ):
                    start = index
                continue
            # A named confirmation and a denial are independent statements,
            # even if the denial ends with a report noun.
            if re.search(r"否认|辟谣", previous) and _confirms_event(clause, confirmation, predicate):
                parts.append(previous)
                start = index
                continue
            # A confirmation has its own stance even without a report noun.
            # Only an explicit denial of this event can oppose that stance.
            if re.fullmatch(
                rf"{re.escape(subject)}(?:明确|正式)?(?:否认|辟谣)了?(?:{re.escape(subject)})?{_EVENT_TIME}", prefix
            ):
                if _confirms_event(clauses[prior].strip(), confirmation, predicate) or (
                    not clauses[index - 1] and foreign_institution(previous.rpartition(subject)[2])
                ):
                    parts.append(previous)
                    start = index
                    continue
                # A separate publisher's report cannot qualify the denial of
                # an earlier mention. Keep the original retraction semantics.
                if any(foreign_institution(item) for item in clauses[prior + 1:index]):
                    start = index
                    continue
            if _EVENT_REFERENCE.search(previous):
                # A reference binds a reply to its antecedent. A new named
                # assertion still has its own polarity, including after 随后.
                named_assertion = re.fullmatch(rf"{re.escape(subject)}(?:{_EVENT_NEGATION}|已|已经)?", prefix)
                if named_assertion:
                    parts.append(previous)
                    start = index
                continue
            actor, target = reply_parts(prefix)
            # A longer institution name may start with the original subject.
            foreign_actor = foreign_institution(actor)
            foreign_target = foreign_institution(target)
            report = _EVENT_REFERENCE.search(clause)
            # A named reply after a notice can address an explicit object
            # independently of the issuer and the speaker.
            if target == subject and foreign_actor and (
                _LOCAL_INSTITUTION.fullmatch(actor)
                or (ENTITY_PATTERN.fullmatch(actor) and (
                    _LOCAL_INSTITUTION.fullmatch(subject)
                    or re.search(r"(?:发布|发出)(?:通告|公告|通知|通报)$", previous)
                ))
            ):
                prefix = subject + prefix[len(actor):]
                foreign_actor = False
            # An independent assertion by another institution binds its own
            # omitted subjects until a named reply resumes the original event.
            foreign_assertion = (
                foreign_actor and not target and not report and not re.search(r"(?:否认|辟谣)了?$", prefix)
            )
            if (
                foreign_target or foreign_assertion
                or (foreign_actor and (report or actor.startswith(subject) or _OTHER_ACTOR.search(actor)))
                or VerdictEngine._different_institution_role(subject, actor)
            ):
                # Resolve ownership on the original clauses before filtering.
                # A new school announcement binds its own subsequent 校方 reply.
                end = index + 1
                other_publisher = False
                # An explicit message object takes precedence over the speaker.
                # Only an omitted object inherits the speaker's institution.
                foreign_report = bool(report and target != subject)
                while end < len(clauses):
                    following = re.sub(r"^(?:随后|此后|之后|接着)", "", clauses[end].strip())
                    repeated = predicate.search(following)
                    prefix = following[:repeated.start()] if repeated else following
                    actor, target = reply_parts(prefix)
                    named = actor.startswith(subject)
                    role = actor.startswith(("校方", "院方"))
                    foreign_actor = foreign_institution(actor)
                    foreign_target = foreign_institution(target)
                    # Resolve a bare report reference before a named speaker
                    # can resume the original assertion. An explicit object wins.
                    reference = _EVENT_REFERENCE.search(following)
                    if reference and repeated:
                        foreign_report = target != subject and (
                            foreign_target or foreign_actor or (role and other_publisher)
                        )
                    if target == subject and foreign_assertion:
                        # Keep the explicit object attached to the denial,
                        # even when the speaker is the intervening institution.
                        clauses[end] = subject + prefix[len(actor):] + following[repeated.start():]
                        break
                    if not (foreign_actor or foreign_target or (reference and foreign_report)):
                        if named or (role and not other_publisher):
                            clauses[end] = following
                            break
                    if not named and not role and ENTITY_PATTERN.search(actor):
                        other_publisher = True
                    end += 1
                # Keep the original assertion separate from the foreign replies.
                if end == len(clauses):
                    return parts + [previous]
                clauses[index:end] = [""] * (end - index)
                continue
            if target == subject and not foreign_actor:
                # The explicit object identifies the event even when the speaker
                # is omitted. Keep the denial with that object and avoid a second
                # subject lookup against the preceding publisher.
                denial = prefix.removeprefix(subject).removesuffix(target)
                clauses[index] = subject + denial + clause[match.start():]
                start = index
                continue
            if prefix.startswith(subject):
                # A temporal connector does not turn a named actor into an omission.
                clauses[index] = prefix + clause[match.start():]
            elif not clause.startswith(subject):
                if not re.fullmatch(
                    r"(?:校方|院方)?(?:随后|明确|表示|称|已|并未|没有|否认)+", clause[:match.start()]
                ):
                    continue
                # Inherit only the most recent institution. A foreign publisher
                # owns its omitted reply, including when it is a clinic.
                _, named, remainder = previous.rpartition(subject)
                if not named or foreign_institution(remainder):
                    clauses[index] = ""
                    continue
                clauses[index] = subject + clause
            # A direct denial by the same speaker retracts its adjacent
            # assertion. A separate status or an explicit return after an
            # intervening institution is handled by the scoped rules above.
            if clauses[index - 1] and not report and re.fullmatch(
                rf"(?:{re.escape(subject)}|校方|院方)否认", prefix
            ):
                if foreign_institution(previous.rpartition(subject)[2]):
                    start = index
                continue
            # An explicit denial of the report qualifies its original mention.
            if not (report and re.search(r"否认|辟谣", clause)):
                parts.append(previous)
            start = index
        return parts + ["，".join(clauses[start:])]

    @staticmethod
    def _bind_operation_replies(text: str) -> str:
        # Keep punctuation and original positions until each reply has an antecedent.
        parts = re.split(r"([，,。！!；;\n])", text)
        assertions = []
        replies: dict[int, set[bool | None]] = {}
        addressed = set()
        separate_reply = False
        for index in range(0, len(parts), 2):
            clause = parts[index].strip()
            if not clause:
                continue
            state = _OPERATION_PREDICATE.search(clause)
            if state:
                if separate_reply:
                    assertions.clear()
                    separate_reply = False
                assertions.append(index)
                # A report attached to the predicate belongs to this assertion,
                # just like a reply separated by a comma or a full stop.
                reply = clause[state.end():].strip().removeprefix("的").strip()
                if not _REPORT_REFERENCE.match(reply):
                    continue
                reference = None
            else:
                reference = _OPERATION_REFERENCE.match(clause)
                reply = clause[reference.end():] if reference else clause
            denied = _REPORT_DENIAL.fullmatch(reply) or (reference and _ORDERED_DENIAL.fullmatch(clause))
            report = _REPORT_REFERENCE.match(reply)
            qualification = reply[report.end():] if report else reply
            uncertain = not denied and (
                _REPORT_CHECK.fullmatch(reply) or _REPORT_QUALIFIER.fullmatch(qualification)
                or not reference and re.fullmatch(rf"{_REPORT_REFERENCE.pattern}疑似谣言", reply)
            )
            if not (denied or uncertain or _REPORT_CONFIRMATION.fullmatch(reply)):
                assertions.clear()
                continue
            # An embedded reply qualifies its own assertion without ending
            # the sequence of antecedents available to 前者 and 后者.
            separate_reply = state is None
            if state:
                antecedent = index
            elif reference and len(assertions) >= 2:
                position = -2 if reference[1] == "前者" else -1
                antecedent = assertions[position]
                addressed.add(antecedent)
            elif not reference and assertions and assertions[-1] not in addressed:
                # Consecutive bare replies share the latest assertion. A named
                # reply in a pair must not attract an unrelated bare follow-up.
                antecedent = assertions[-1]
            else:
                parts[index] = ""
                continue
            replies.setdefault(antecedent, set()).add(None if uncertain else bool(denied))
            parts[index] = clause[:state.end()] if state else ""
        for index, outcomes in replies.items():
            if None in outcomes or len(outcomes) > 1:
                # Preserve the actor for a following object with an omitted subject.
                parts[index] += "，消息尚未核实"
            elif outcomes == {True}:
                parts[index] += "，消息不实"
        return "".join(parts)

    @staticmethod
    def _operation_segment(segment: str, target: str, subject: str) -> str:
        retained = []
        actor = ""
        matched_status = False
        for clause in re.split(r"[，,]", segment):
            clause = clause.strip()
            state = _OPERATION_PREDICATE.search(clause)
            if not state:
                if matched_status and _REPORT_QUALIFIER.fullmatch(clause):
                    retained.pop()
                    matched_status = False
                elif matched_status and _REPORT_DENIAL.fullmatch(clause) and retained[-1] == target + "并未正常运行":
                    retained[-1] = target + "正常运行"
                elif matched_status:
                    retained.append(clause)
                continue
            matched_status = False
            obj = re.sub(r"(?:目前|现在|现已|已经|已|仍能|仍|继续|恢复|可以|能够)+$", "", clause[:state.start()])
            clarification = re.search(r"(?:明确|正式)?(否认|确认|证实|澄清)[：:]?$", obj)
            explicit_denial = bool(clarification and clarification[1] == "否认")
            if clarification:
                obj = obj[:clarification.start()]
            if subject and obj.startswith(subject):
                actor = subject
                obj = subject + obj[len(subject):].removeprefix("原有")
            elif ENTITY_PATTERN.search(obj):
                actor = ""
            if obj != target and actor + obj.removeprefix("原有") != target:
                continue
            if state[0].startswith(("无法保证", "无法确保", "不能保证", "不能确保")):
                continue
            matched_status = True
            if explicit_denial:
                retained.clear()
            polarity = "并未" if bool(_OPERATION_FAILURE.fullmatch(state[0])) != explicit_denial else ""
            retained.append(target + polarity + "正常运行" + clause[state.end():])
        return "，".join(retained)

    def _segment_evidence_alignment(
        self,
        *,
        segment_text: str,
        claim_terms: list[str],
        claim_is_negative: bool,
        full_scope_claim: bool,
        free_price_claim: bool = False,
        subject_anchors: list[str] | None = None,
        anchor_context: str | None = None,
        school_closure: re.Match[str] | None = None,
        measurement_attributes: frozenset[str] = frozenset(),
        generic_event: re.Pattern[str] | None = None,
        event: str = "",
        event_pattern: re.Pattern[str] | None = None,
        completion: re.Match[str] | None = None,
        operation_target: str = "",
    ) -> tuple[bool, bool, bool]:
        matched_segment = False
        segment_supports = False
        segment_refutes = False
        anchor_cores = self._anchor_cores(subject_anchors) if subject_anchors else None
        # The entity name can live only in a structured field (e.g. source_name =
        # "中国科学技术大学") while the body uses an abbreviation ("中科大"). Let the
        # anchor-core identity gate see that context WITHOUT feeding it into term
        # overlap or support/refute scoring — those must stay driven by the segment
        # text alone, or an authoritative source_name would inflate matches.
        anchor_context_norm = self._normalize_claim(anchor_context) if anchor_context else ""
        if event or operation_target:
            # Only a definite reply can turn a question into evidence.
            if event and not operation_target:
                segment_text = re.sub(
                    rf"{_EVENT_NEGATION}{re.escape(event)}[？?]。?\s*{_REPORT_DENIAL.pattern}",
                    lambda _: event, segment_text,
                )
            segment_text = re.sub(rf"([？?]。?\s*){_REPORT_DENIAL.pattern}", r"\1消息不实", segment_text)
            answer = rf"(?:{_REPORT_DENIAL.pattern}|{_REPORT_CONFIRMATION.pattern})"
            segment_text = re.sub(rf"[？?]。?\s*(?={answer}(?:[，,。！!；;\n]|$))", "，", segment_text)
            segment_text = re.sub(r"[^。！？!?；;\n]*[？?]", "", segment_text)
            if operation_target:
                segment_text = self._bind_operation_replies(segment_text)
            # Keep a directly adjacent report reference with the assertion.
            segment_text = re.sub(rf"[。！!；;](?={_REPORT_REFERENCE.pattern})", "，", segment_text)
        if completion:
            # Preserve the question boundary, including the title/body separator.
            segment_text = re.sub(r"[？?]。?\s*", "？", segment_text)
            # A verification follow-up questions the immediately preceding proposition.
            # Keep its polarity and answer on the same path as a direct question.
            segment_text = re.sub(
                rf"(?<={re.escape(completion['object'])})[，,。]\s*"
                rf"(?:这|此|{_COMPLETION_REPORT})?(?:是真的吗|属实吗|是否属实)？",
                "？", segment_text,
            )
            speaker = self._completion_speaker(completion["actor"])
            target = self._completion_target(completion)
            # Join only after the transaction, never after an unrelated title.
            segment_text = re.sub(
                rf"(?<={re.escape(completion['object'])})[。！!；;](?={_COMPLETION_REPORT}|"
                rf"{target}(?={_COMPLETION_PASSIVE}|{_COMPLETION_FALSE}|{_COMPLETION_TRUE}|"
                rf"{_COMPLETION_UNVERIFIED})|{speaker}(?:对(?:此|{_COMPLETION_REPORT}|{target})|"
                rf"{_COMPLETION_INTRO}|{_COMPLETION_REPLY}{_COMPLETION_VERB}|{_COMPLETION_UNVERIFIED}))",
                "，", segment_text
            )
        if school_closure:
            segments = _school_closure_clauses(segment_text, anchor_context_norm, school_closure)
        elif completion:
            segments = [
                (part, anchor_context_norm)
                for text in re.split(r"[。！!；;\n]", segment_text)
                for part in self._completion_questions(text, completion)
            ]
        else:
            segments = [(text, anchor_context_norm) for text in re.split(r"[。！？!?；;\n]", segment_text)]
        if event and subject_anchors:
            subject = subject_anchors[0].lower()
            segments = [(part, context) for text, context in segments
                        for part in self._event_assertions(text, subject, event, event_pattern)]
        previous_unconfirmed = False
        for segment, anchor_context_norm in segments:
            follows_unconfirmed = previous_unconfirmed
            previous_unconfirmed = False
            if measurement_attributes:
                # Do not borrow polarity from a separately quantified attribute:
                # "招聘2000人，工资并非8000元" still supports the hiring count.
                clauses = []
                for clause in re.split(r"[，,]", segment):
                    attributes = {item.attribute for item in _measurements(clause)}
                    if attributes and attributes.isdisjoint(measurement_attributes):
                        continue
                    clauses.append(clause)
                segment = "，".join(clauses)
            if completion:
                segment = self._completion_segment(segment, completion)
            elif operation_target and _OPERATION_PREDICATE.search(segment):
                segment = self._operation_segment(segment, operation_target, subject_anchors[0].lower() if subject_anchors else "")
                if not segment:
                    continue
            if event and subject_anchors:
                subject = subject_anchors[0].lower()
                if subject not in segment and ENTITY_PATTERN.search(segment):
                    continue
                if event_pattern:
                    # A later explicit confirmation can resolve an adjacent
                    # unverified report. Require the same object and action.
                    if follows_unconfirmed:
                        assertion, _, remainder = segment.replace(",", "，").partition("，")
                        for pair in _EVENT_ALIASES:
                            if event[:2] in pair and re.fullmatch(
                                rf"(?:{re.escape(subject)}|校方|院方)(?:随后)?(?:证实|确认){re.escape(event[2:])}"
                                rf"(?:确已|已经|已)(?:{'|'.join(pair)})",
                                assertion.strip(),
                            ):
                                if assertion.strip().startswith(subject) and self._unverified_confirmation(
                                    remainder, event[2:]
                                ):
                                    segment = ""
                                    break
                                segment = subject + event + ("，" + remainder if remainder else "")
                                break
                    segment, matches = event_pattern.subn(lambda _: event, segment)
                    if not matches and not generic_event and event_pattern is not _STOP_CLASSES:
                        # Keep the fallback for modified or fronted objects. A
                        # shared verb or a prefix of a longer object is insufficient.
                        obj = event[2:].lstrip("了过")
                        normalized = re.sub(r"[了过]", "", segment)
                        if any(
                            action in normalized and (obj not in normalized or action + obj in normalized)
                            for pair in _EVENT_ALIASES if event[:2] in pair for action in pair
                        ):
                            continue
                # 分别 assigns each object to one actor, unlike a shared 均未.
                if "分别" in segment and event.startswith("开放"):
                    names, _, predicates = segment.partition("分别")
                    actors = re.split(r"和|与|及|、", names)
                    opening = re.fullmatch(rf"(?P<neg>{_EVENT_NEGATION})?开放(?P<objects>[^，,]+)", predicates)
                    if opening and subject in actors and len(actors) > 1:
                        objects = opening["objects"].split("、")
                        if len(actors) != len(objects) or objects[actors.index(subject)] != event[2:]:
                            continue
                        segment = subject + (opening["neg"] or "") + event
                # Resolve an ordered reference before a change of actor ends the scope.
                parts = re.split(r"[，,]", segment)
                if len(parts) == 3 and (reference := _ORDERED_DENIAL.fullmatch(parts[2].strip())):
                    first, second = parts[:2]
                    first_actor = first.partition(event)[0]
                    second_actor = second.partition(event)[0]
                    first_match = subject in first_actor and _has_event_object(first, event)
                    omitted = not (ENTITY_PATTERN.search(second_actor) or _OTHER_ACTOR.search(second_actor))
                    second_match = _has_event_object(second, event) and (
                        subject in second_actor or (subject in first_actor and omitted)
                    )
                    if first_match != second_match:
                        # Only the matching proposition can supply polarity, even
                        # when the other institution made a negative statement.
                        selected = first if first_match else second
                        if first_match == (reference[1] == "前者"):
                            prefix, _, suffix = selected.partition(event)
                            if _EVENT_DENIAL.search(prefix):
                                selected = _EVENT_DENIAL.sub("", prefix) + event + suffix
                            else:
                                selected += "，消息不实"
                        segment = selected if subject in selected else subject + selected
                # A plan needs the full predicate even after the report and
                # its denial have been reduced to an independent assertion.
                strict_object = (_OBJECT_ACTION.match(event) or bool(_plan_prefix(event))) and not generic_event
                if strict_object:
                    segment = segment.replace("了", "")
                assertion = self._direct_event_segment(segment, subject, event, event_pattern)
                # A shared verb or a prefix of a different object cannot
                # establish the requested action, even with a denial.
                if strict_object and not _has_event_object(assertion, event):
                    continue
                if not assertion:
                    previous_unconfirmed = subject in segment and event in segment and bool(
                        _REPORT_CHECK.search(segment) or _REPORT_QUALIFIER.search(segment)
                    )
                    continue
                segment = assertion
            haystack = self._normalize_claim(segment)
            overlap = self._overlap_terms(claim_terms, haystack)
            if not haystack:
                continue
            if event_pattern and event in haystack:
                overlap = claim_terms
            if generic_event and generic_event.search(haystack):
                overlap = claim_terms
            if not self._has_sufficient_overlap(claim_terms, overlap):
                if event or not (full_scope_claim and self._contains_evidence_refutation(haystack)):
                    continue
            matched_segment = True
            if self._disclaims_subject(segment) or self._disclaims_subject(haystack):
                continue
            if anchor_cores and not any(
                core in segment or core in anchor_context_norm for core in anchor_cores
            ):
                continue
            if school_closure and not anchor_context_norm:
                continue
            polarity_text = haystack
            if _OPERATION_STATUS.search(haystack) and any(_OPERATION_STATUS.fullmatch(term) for term in claim_terms):
                polarity_text = _OPERATION_STATUS.sub("", haystack)
            if operation_target and _OPERATION_FAILURE.search(haystack):
                polarity_text += "并未"
            evidence_is_negative = self._contains_evidence_refutation(polarity_text)
            if free_price_claim:
                if not _FREE_PRICE_EVIDENCE.search(haystack):
                    continue
                evidence_is_negative = bool(_PAID_ADMISSION_EVIDENCE.search(haystack))
            if not evidence_is_negative and self._is_context_only_segment(haystack):
                continue
            if event and not evidence_is_negative and re.search(r"网传|据传|传言|传闻", haystack):
                # A verb such as 恢复 inside a rumor is not its confirmation.
                if not re.search(r"确认|证实", haystack):
                    continue
            if claim_is_negative and not evidence_is_negative:
                exact_event = event and (overlap == claim_terms or event in haystack.replace("了", ""))
                if not exact_event and not self._has_negative_claim_refutation_overlap(overlap):
                    continue
            if claim_is_negative == evidence_is_negative:
                segment_supports = True
            else:
                segment_refutes = True
        return matched_segment, segment_supports, segment_refutes

    @staticmethod
    def _anchor_cores(anchors: list[str]) -> list[str]:
        cores = []
        for anchor in anchors:
            core = anchor[:4] if len(anchor) > 4 else anchor
            if len(core) >= 2:
                cores.append(core)
        return cores

    def _overlap_terms(self, claim_terms: list[str], haystack: str) -> list[str]:
        return [term for term in claim_terms if term in haystack]

    def _has_sufficient_overlap(self, claim_terms: list[str], overlap: list[str]) -> bool:
        if any(len(term) >= 3 or term in STRONG_OVERLAP_TERMS or self._is_strong_numeric_term(term) for term in overlap):
            return True
        return len(overlap) >= 2 or (len(claim_terms) <= 2 and bool(overlap))

    def _is_strong_numeric_term(self, term: str) -> bool:
        if not any(ch.isdigit() for ch in term):
            return False
        if re.fullmatch(r"\d+", term):
            return False
        return True

    def _is_context_only_segment(self, haystack: str) -> bool:
        return any(marker in haystack for marker in CONTEXT_ONLY_MARKERS) and not any(
            marker in haystack for marker in POSITIVE_ASSERTION_MARKERS
        )

    def _disclaims_subject(self, text: str) -> bool:
        lowered = text.lower()
        return any(marker in lowered for marker in SUBJECT_DISCLAIMER_MARKERS)

    def _has_negative_claim_refutation_overlap(self, overlap: list[str]) -> bool:
        return any(len(term) >= 3 or self._is_strong_numeric_term(term) for term in overlap)

    @staticmethod
    def _unique_evidence(items: list[EvidenceItem]) -> list[EvidenceItem]:
        # Keep the first URL's position, but never let a weaker duplicate
        # mask a stronger record for the same stance.
        selected: dict[str | int, EvidenceItem] = {}
        for item in items:
            key = item.url or id(item)
            current = selected.get(key)
            if current is None or TIER_PRIORITY[item.source_tier] < TIER_PRIORITY[current.source_tier]:
                selected[key] = item
        return list(selected.values())

    @staticmethod
    def _conflict_citations(
        opposing: list[EvidenceItem], supporting: list[EvidenceItem], *, prefer_recency: bool = False,
    ) -> list[EvidenceItem]:
        # Choose the two stances together. Replacing either record by the
        # strongest record at its URL afterwards can erase the other stance.
        def rank(item: EvidenceItem) -> tuple[int, str]:
            return TIER_PRIORITY[item.source_tier], item.url

        if not prefer_recency:
            opposing = sorted(opposing, key=rank)
            supporting = sorted(supporting, key=rank)
        pairs = ((left, right) for left in opposing for right in supporting if left.url != right.url)
        pair = next(pairs, None) if prefer_recency else min(
            pairs, key=lambda pair: sorted(TIER_PRIORITY[item.source_tier] for item in pair), default=None,
        )
        if pair is None:
            return [min(opposing + supporting, key=rank)]
        left, right = pair
        # Preserve the lead URL when both sides initially point to it.
        if opposing[0].url == supporting[0].url == right.url:
            return [right, left]
        return [left, right]

    def _confidence_from_high_trust_hits(self, items: list[EvidenceItem]) -> str:
        if len(items) >= 2 or any(item.source_tier == DECISIVE_HIGH_CONFIDENCE_TIER for item in items):
            return "high"
        if items:
            return "medium"
        return "low"

    def _has_any_high_trust_hit(self, items: list[EvidenceItem]) -> bool:
        """Callers pass an already-tier-filtered list, so any hit here is a
        tier-S/A source. One such hit is sufficient to move a claim off the
        insufficient bucket — the finer decisiveness gradation (single vs.
        multiple, A vs. S) is done in ``_confidence_from_high_trust_hits``."""
        return bool(items)

    def _extract_quantity_tokens(self, text: str) -> list[str]:
        return [match.group(0) for match in QUANTITY_TOKEN_PATTERN.finditer(text)]

    @staticmethod
    def _injury_conflict_pair(
        opposing: list[EvidenceItem], supporting: list[EvidenceItem], bundle: RetrievalBundle | None,
        raw_evidence: list[EvidenceItem],
    ) -> list[EvidenceItem]:
        # Check every record at a selected URL, including those filtered out as irrelevant.
        records = bundle.canonical_results if bundle is not None else raw_evidence

        def origin(item: EvidenceItem, other: EvidenceItem) -> str | None:
            if not item.url.strip() or not item.source_name.strip():
                return None
            if looks_like_repost(item.title, item.source_name) or re.search(
                r"转载|转引|转发|转述|援引|转自|转报", item.title + "。" + item.snippet,
            ):
                return None
            rows = [row for row in records if row.url.strip() == item.url.strip()]
            # Ignore only an exact copy of the opposite report already selected
            # at its own URL. A third account makes the citation ambiguous.
            matches = [row for row in rows if row.source_name == item.source_name
                       and row.title == item.title and row.snippet == item.snippet]
            if len(matches) != 1:
                return None
            if any(row.source_name != other.source_name or row.title != other.title or row.snippet != other.snippet
                   for row in rows if row is not matches[0]):
                return None
            if bundle is None:
                return build_independence_key(item.url, item.source_name)
            if matches[0].is_repost_like:
                return None
            if bundle.provider_name == "replay" and not matches[0].independence_key:
                return None
            return matches[0].effective_independence_key

        for positive in supporting:
            for negative in opposing:
                if positive.url.strip() == negative.url.strip() or positive.source_name.strip() == negative.source_name.strip():
                    continue
                if (positive.source_name.strip() in negative.title + negative.snippet
                        or negative.source_name.strip() in positive.title + positive.snippet):
                    continue
                first = origin(positive, negative)
                second = origin(negative, positive)
                if first and second and first != second:
                    return [negative, positive]
        return []

    def _evaluate_dated_injury_total(
        self, claim_text: str, expected: _Measurement, evidence_pool: list[EvidenceItem],
        retrieval_bundle: RetrievalBundle | None, raw_evidence: list[EvidenceItem],
    ) -> tuple[str, str, str, list[EvidenceItem]]:
        count = _MEASUREMENT.search(claim_text)
        tail = claim_text[count.end():]
        trailing_denial = bool(_INJURY_DENIAL.search(tail))
        prefix = claim_text[:count.start()]
        if _INJURY_UNCERTAIN_COUNT.search(prefix) or (trailing_denial and _INJURY_NEGATED_COUNT.search(prefix)):
            return "insufficient", "low", "声明中的人数限制或多重否定无法与单一精确人数直接比较。", []
        negative_claim = expected.denied or trailing_denial
        population = _injury_population(tail)
        if population is None or expected.bounded:
            return "insufficient", "low", "声明中的伤者统计范围或人数尚不明确。", []

        supporting = []
        comparable = []
        differing = []
        denials = []
        corrections = []
        ambiguous = []
        # Both replay and direct evidence must select the same aligned sources.
        ranked = sorted(evidence_pool, key=lambda item: (TIER_PRIORITY.get(item.source_tier, 99), item.url))
        for item in ranked:
            totals, contradictory = _aligned_injury_totals(expected, item.snippet, population)
            if not totals:
                if contradictory and item.source_tier in HIGH_TRUST_SOURCE_TIERS:
                    ambiguous.append(item)
                continue
            # A replacement can supersede the old count only if it is comparable.
            replacements = [(m, scope, denied) for m, scope, denied in totals
                            if m.corrected and not denied and (scope or m.value == expected.value)]
            if replacements:
                totals = replacements
            # Denying the claim and reporting a different number agree in direction.
            # An unqualified replacement must not erase the explicit denial.
            if any(denied and m.value == expected.value for m, _, denied in totals):
                if not any(not denied and m.value == expected.value for m, _, denied in totals):
                    denials.append(item)
                continue
            if len({(m.value, scope, denied) for m, scope, denied in totals}) != 1:
                continue
            actual, scope, denied = totals[0]
            if denied:
                continue
            if actual.value == expected.value:
                supporting.append(item)
                if scope:
                    comparable.append(item)
            elif scope:
                differing.append(item)
                if actual.corrected and item.source_tier in HIGH_TRUST_SOURCE_TIERS:
                    corrections.append(item)

        # Evaluate the count first, then apply the claim's polarity to decisive results.
        confirmed = "refuted" if negative_claim else "supported"
        rejected = "supported" if negative_claim else "refuted"
        if corrections:
            return (rejected, self._confidence_from_high_trust_hits(corrections),
                    "高可信来源明确更正了同一时点、同一统计范围的受伤总人数。", corrections[:2])
        high_support = [item for item in supporting if item.source_tier in HIGH_TRUST_SOURCE_TIERS]
        high_denials = [item for item in denials if item.source_tier in HIGH_TRUST_SOURCE_TIERS]
        high_differing = [item for item in differing if item.source_tier in HIGH_TRUST_SOURCE_TIERS]
        high_comparable = [item for item in comparable if item.source_tier in HIGH_TRUST_SOURCE_TIERS]
        if (high_comparable and high_differing) or (high_support and high_denials):
            pair = self._injury_conflict_pair(high_differing, high_comparable, retrieval_bundle, raw_evidence)
            if not pair:
                pair = self._injury_conflict_pair(high_denials, high_support, retrieval_bundle, raw_evidence)
            if not pair:
                return "insufficient", "low", "报道存在分歧，但无法确认两侧来自独立来源。", []
            if _injury_cutoff(expected.time) is None:
                return "insufficient", "low", "缺少完整有效的事故统计截止日期或时刻。", []
            notes = "同一事故、同一时点和统计范围的受伤总人数存在差异。"
            if retrieval_bundle is None:
                notes += "仅能区分发布者和站点，原始信息来源仍待核实。"
            return "conflicting", "medium", notes, pair
        if high_denials:
            return rejected, self._confidence_from_high_trust_hits(high_denials), "高可信来源明确否认该受伤总人数。", high_denials[:2]
        if high_support and ambiguous:
            return "insufficient", "low", "更正材料对轻微伤的统计范围前后矛盾，无法确认总人数。", [high_support[0], ambiguous[0]]
        if high_support:
            return confirmed, self._confidence_from_high_trust_hits(high_support), "高可信来源确认该时点的受伤总人数。", high_support[:2]
        return "insufficient", "low", "缺少足以确认该时点和统计范围内受伤总人数的材料。", (supporting + denials + differing)[:2]

    @staticmethod
    def _direct_quantity_contradiction(
        expected: _Measurement, item: EvidenceItem, same: list[_Measurement], different: list[_Measurement],
    ) -> bool:
        if expected.denied or not different:
            return False
        if any(m.denied for m in same):
            return True
        if expected.attribute == "recruitment":
            # A count can be a component of a total, even if the additional
            # hires or the total lack an explicit company name.
            counts = [m for m in _measurements(item.snippet) if m.unit == expected.unit]
            if len(counts) != 1 or counts[0] != different[0]:
                return False
            return any(_measurements(clause) == counts for clause in re.split(r"[，,。；;]", item.snippet))
        if expected.attribute == "price" and re.search(
            rf"{re.escape(expected.context)}票价(?:仍|继续)?(?:维持|保持)", item.title,
        ):
            # A bare ceiling inherits the immediately preceding service only.
            # Another fare between the two clauses ends that attribution.
            sentences = re.split(r"[。！？!?；;]", item.snippet)
            for sentence_index, sentence in enumerate(sentences):
                clauses = re.split(r"[，,]", sentence)
                for index, clause in enumerate(clauses):
                    ceiling = clause.removeprefix(expected.context)
                    if not re.fullmatch(rf"全程(?:最高|最多|不超过){_MEASUREMENT.pattern}", ceiling):
                        continue
                    if clause == ceiling:
                        previous = clauses[index - 1] if index else ""
                        if not re.fullmatch(
                            rf"{re.escape(expected.context)}(?:执行|票价(?:维持|保持|为)?){_MEASUREMENT.pattern}(?:起步价?)?",
                            previous,
                        ):
                            continue
                    following = clauses[index + 1] if index + 1 < len(clauses) else ""
                    if not following and sentence_index + 1 < len(sentences):
                        following = re.split(r"[，,]", sentences[sentence_index + 1], maxsplit=1)[0]
                    # Only an adjacent reference to this ceiling can qualify it.
                    reference = re.sub(r"^(?:但是?|不过|然而)", "", following)
                    reference = re.sub(rf"^(?:{_REPORT_REFERENCE.pattern}|(?:该|上述|此)(?:上限|价格|票价))", "", reference)
                    reference = reference.removeprefix("仍")
                    if _REPORT_QUALIFIER.match(reference) or re.match(r"(?:不实|不属实|有误|待定)", reference):
                        continue
                    if any(m.unit == expected.unit and m.value < expected.value for m in _measurements(ceiling)):
                        return True
        return False

    def _detect_quantitative_conflict(
        self,
        *,
        claim_text: str,
        evidence_pool: list[EvidenceItem],
        retrieval_bundle: RetrievalBundle | None = None,
        raw_evidence: list[EvidenceItem] | None = None,
    ) -> tuple[str, str, str, list[EvidenceItem]] | None:
        claim_measurements = _measurements(claim_text)
        if not claim_measurements:
            return None

        first = claim_measurements[0]
        if (len(claim_measurements) == 1 and first.attribute == "injuries" and first.unit == "person"
                and first.scope == {"total"}):
            if first.context.endswith("事故中"):
                first = replace(first, context=first.context.removesuffix("中"))
            if first.time:
                return self._evaluate_dated_injury_total(
                    claim_text, first, evidence_pool, retrieval_bundle, raw_evidence or evidence_pool,
                )
            if first.context.endswith("事故"):
                return _undated_injury_total(claim_text, first, evidence_pool)

        matching: list[EvidenceItem] = []
        differing: list[EvidenceItem] = []
        corrections: list[EvidenceItem] = []
        contradictions: list[EvidenceItem] = []
        corrected_matches: list[EvidenceItem] = []
        aligned: set[int] = set()
        uncertain = False
        for item in evidence_pool:
            measurements = _item_measurements(item)
            for index, expected in enumerate(claim_measurements):
                comparable = [measurement for measurement in measurements
                              if _same_measurement_relation(expected, measurement)]
                precise = [measurement for measurement in comparable if not measurement.bounded]
                uncertain |= bool(comparable) and not precise
                if not precise:
                    continue
                aligned.add(index)
                same = [measurement for measurement in precise if measurement.value == expected.value]
                different = [measurement for measurement in precise
                             if measurement.value != expected.value and not measurement.denied]
                if (expected.attribute == "recruitment" and same and all(m.denied for m in same)
                        and len(claim_measurements) == 1 and different):
                    # A denied count supports the corresponding negative claim.
                    if expected.denied:
                        continue
                    corrections.append(item)
                    contradictions.append(item)
                    differing.append(item)
                    continue
                if any(not measurement.denied for measurement in same) and item not in matching:
                    matching.append(item)
                if different and item not in differing:
                    differing.append(item)
                if len(claim_measurements) == 1 and self._direct_quantity_contradiction(
                    expected, item, same, different,
                ):
                    contradictions.append(item)
                if any(measurement.corrected for measurement in different) and item not in corrections:
                    corrections.append(item)
                if any(measurement.corrected and not measurement.denied for measurement in same) and item not in corrected_matches:
                    corrected_matches.append(item)

        if len(aligned) != len(claim_measurements) or (uncertain and not matching and not differing):
            return (
                "insufficient", "low",
                "数量证据的主体、事项、时间、统计范围或单位尚未完整对齐，不能仅凭词语重合支持或否定该说法。",
                evidence_pool[:2],
            )
        if not differing:
            high_trust_matches = self._unique_evidence(
                [item for item in corrected_matches if item.source_tier in HIGH_TRUST_SOURCE_TIERS]
            )
            if high_trust_matches and not self._contains_claim_negation(claim_text):
                return ("supported", self._confidence_from_high_trust_hits(high_trust_matches),
                        "高可信来源明确更正为与该说法一致的数量，旧值不作为反向证据。", high_trust_matches[:2])
            return None
        high_trust_corrections = self._unique_evidence(
            [item for item in corrections if item.source_tier in HIGH_TRUST_SOURCE_TIERS]
        )
        # A directly scoped correction may quote the original number as well.
        # Preserve that useful case instead of suppressing all multi-number text.
        if high_trust_corrections:
            selected = sorted(high_trust_corrections, key=lambda item: TIER_PRIORITY.get(item.source_tier, 99))[:2]
            return (
                "refuted",
                self._confidence_from_high_trust_hits(high_trust_corrections),
                "高可信来源针对同一事项明确给出了不同数量并纠正原说法，当前按不成立处理。",
                selected,
            )
        if not matching and contradictions and not self._contains_claim_negation(claim_text):
            sources = self._unique_evidence(contradictions)
            trusted = [item for item in sources if item.source_tier in HIGH_TRUST_SOURCE_TIERS]
            if trusted:
                return ("refuted", self._confidence_from_high_trust_hits(trusted),
                        "高可信来源给出的同一事项数量与该说法不符。", trusted[:2])
            return "insufficient", "low", "数量存在差异，但来源可信度不足以判定。", sources[:2]
        # For unresolved disagreement show both values when both are available;
        # sorting all hits by tier first can hide one side behind duplicate hits.
        if matching:
            selected = self._conflict_citations(differing, matching)
        else:
            differing.sort(key=lambda item: TIER_PRIORITY[item.source_tier])
            selected = self._unique_evidence(differing)[:2]
        confidence = "medium" if any(item.source_tier in HIGH_TRUST_SOURCE_TIERS for item in selected) else "low"
        return (
            "conflicting",
            confidence,
            "关联来源对同一事项、可比较单位的具体数量存在差异，当前应保持冲突态。",
            selected,
        )

    def _evaluate_superseding_evidence(
        self,
        *,
        supporting: list[EvidenceItem],
        refuting: list[EvidenceItem],
    ) -> tuple[str, str, str, list[EvidenceItem]] | None:
        if not supporting or not refuting:
            return None

        def latest(items: list[EvidenceItem]) -> datetime | None:
            dates = [_evidence_published_dt(item) for item in items]
            return max((value for value in dates if value is not None), default=None)

        candidates = (
            ("refuted", refuting, supporting),
            ("supported", supporting, refuting),
        )
        for verdict, current_side, previous_side in candidates:
            explicit = [
                item
                for item in current_side
                if self._has_supersession_signal(item)
            ]
            current_date = latest(explicit)
            previous_date = latest(previous_side)
            if not explicit or current_date is None or previous_date is None:
                continue
            if current_date <= previous_date:
                continue
            high_trust = [item for item in explicit if item.source_tier in HIGH_TRUST_SOURCE_TIERS]
            if not high_trust:
                continue
            return (
                verdict,
                self._confidence_from_high_trust_hits(high_trust),
                "较新的高可信来源明确更新或取代了旧状态，当前按最新有效信息判断。",
                explicit[:2],
            )
        return None

    def _has_supersession_signal(self, item: EvidenceItem) -> bool:
        text = self._normalize_claim(f"{item.title} {item.snippet}")
        return any(marker in text for marker in SUPERSESSION_MARKERS) or bool(
            SUPERSESSION_EFFECTIVE_DATE_PATTERN.search(text)
        )

    def _contains_claim_negation(self, text: str) -> bool:
        return any(marker in text for marker in CLAIM_NEGATION_MARKERS)

    def _contains_evidence_refutation(self, text: str) -> bool:
        if any(marker in text for marker in EVIDENCE_REFUTING_MARKERS):
            return True
        if any(marker in text for marker in WEAK_REFUTING_MARKERS):
            return any(marker in text for marker in WEAK_REFUTING_CONTEXT_MARKERS)
        return False

    def _looks_like_unresolved_evidence(self, item: EvidenceItem) -> bool:
        haystack = self._normalize_claim(f"{item.title} {item.snippet} {item.source_name}")
        if any(marker in haystack for marker in ONGOING_UNCERTAINTY_MARKERS):
            return True
        if any(marker in haystack for marker in WEAK_REFUTING_MARKERS):
            return any(marker in haystack for marker in WEAK_REFUTING_CONTEXT_MARKERS)
        return False

    def _is_source_gap_claim(self, text: str) -> bool:
        return any(marker in text for marker in SOURCE_GAP_CLAIM_MARKERS)

    def _is_time_sensitive_claim(self, claim_text: str, normalized_claim: str) -> bool:
        return any(
            marker in claim_text or marker in normalized_claim
            for marker in TIME_SENSITIVE_CLAIM_MARKERS
        )

    def _looks_like_source_gap_evidence(self, item: EvidenceItem) -> bool:
        haystack = self._normalize_claim(f"{item.title} {item.snippet} {item.relevance_reason}")
        return any(marker in haystack for marker in SOURCE_GAP_EVIDENCE_MARKERS)

    def _append_evidence_context(self, *, notes: str, selected: list[EvidenceItem]) -> str:
        if not selected:
            return notes
        ranked_tiers = sorted({item.source_tier for item in selected}, key=lambda tier: TIER_PRIORITY.get(tier, 99))
        source_names: list[str] = []
        for item in selected:
            if item.source_name not in source_names:
                source_names.append(item.source_name)
            if len(source_names) >= 2:
                break
        return (
            f"{notes} 复核依据：共引用 {len(selected)} 条关联证据，"
            f"最高来源等级 {ranked_tiers[0]}，代表来源包括 {'、'.join(source_names)}。"
        )
