"""Align full production stoppages by factory, scope and observation time."""

import re
from collections.abc import Callable
from datetime import UTC, date, datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
_ENTITY = re.compile(r"\w{1,24}?(?:厂|公司|集团|企业|车间|分支)")
_SHARED_SUBJECT = re.compile(r"(?P<first>\w{1,24}?厂)(?:与|和|及|、)(?P<second>\w{1,24}?厂)(?:均|都|皆)")
_SUBJECT_BOUNDARY = re.compile(r"称|表示|报道|关于|指出|回应|网传|据悉|据|与|和|及|、|随后|(?:确认|证实)(?=全厂)|是否(?=全厂停产)")
_CLAUSES = re.compile(r"[^，,。；;！？!?\n]+[，,。；;！？!?\n]?")
_BARE_TIME = re.compile(r"(?:截至|截止|至|在|于|公司称|报道明确称|记者称|报道称|报道|[，,\s])*")
_OTHER_SUBJECT = re.compile(r"后者|前者|另一家|其他厂|其余工厂|车间|分厂|分支|供应商|同行|其他生产商|另一生产商")
_SUPPLY_REASON = re.compile(r"(?:因|由于|虽有)供应商(?:断货|断供|缺货)")
_CUTOFF = re.compile(
    r"(?<!\d)(\d{4})[年/-](\d{1,2})[月/-](\d{1,2})[日号]?"
    r"(?:[ T]*(\d{1,2})[时点:：](?:(\d{1,2})分?)?)?(?!\d)"
)
_TIME_ZONES = {"北京时间": "Asia/Shanghai", "纽约时间": "America/New_York", "伦敦时间": "Europe/London", "UTC": "UTC"}
_ZONE = re.compile(r"北京时间|纽约时间|伦敦时间|UTC|当地时间|GMT|[东西]部时间|(?:东京|巴黎|香港|上海|洛杉矶)时间")
_UNRESOLVED_TIME = re.compile(
    rf"{_RELATIVE_TIME}|截至|截止|\d{{1,2}}月\d{{1,2}}日|\d{{1,2}}[时点:：]|[上下]午|当天|随后|之后|小时后|钟头后|傍晚"
)
_CONDITION = r"如果|假如|假设|若|如(?!实)|除非|即便|一旦"
_UNVERIFIED = r"(?:未(?:经|能|获|得到)?|无法|没有|[尚仍还][待在]|正在|暂无)(?:确认|核实|证实|核查|求证)"
_QUALIFICATION = re.compile(
    rf"{_UNVERIFIED}|(?:没有|缺乏|尚无|暂无)(?:确凿|充分)?证据|尚无定论|仅涉及|设备试运行"
)
_OTHER_TOPIC = r"原因|出处|传闻来源|(?:工伤|受伤|伤亡)人数|人员伤亡|(?:损失|欠款)金额"
_OTHER_QUESTION = re.compile(rf"(?:{_OTHER_TOPIC})(?:尚|仍)?{_UNVERIFIED}|{_UNVERIFIED}(?:{_OTHER_TOPIC})")
_LINE_DIGITS = "一二三四五六七八九"
_LINE_NUMBER = rf"(?:[{_LINE_DIGITS}两]?十[{_LINE_DIGITS}]?|[{_LINE_DIGITS}两]|[1-9]\d{{0,8}})"
_LINE_COUNT = rf"{_LINE_NUMBER}条(?:生产线|产线)"
_COUNTED_LINES = re.compile(rf"({_LINE_NUMBER})条(?:生产线|产线)")
_LINE_RESTRICTION = rf"(?:停产范围仅限{_LINE_COUNT}|(?:仅有|只有|仅|只){_LINE_COUNT}(?:暂停|停产|停止生产))"
_LINE_LIMIT = re.compile(rf"(?:^|表示|称|确认|澄清|其实|实际(?:上)?){_LINE_RESTRICTION}了?$")
_LINE_WITHDRAWAL = re.compile(
    rf"否认了?{_LINE_RESTRICTION}(?:(?:和|或|及|、){_LINE_RESTRICTION})*(?:的?(?:消息|说法|报道))?|"
    rf"{_LINE_RESTRICTION}的?(?:消息|说法|报道)也?(?:不实|并?不属实|被否认|有误|尚不确定)"
)
_SCOPE_UNCERTAIN = re.compile(
    r"(?:^|停产|表示|称|具体)范围(?:[尚仍]不明确|[尚仍]不确定|[尚仍]未明确|仍待明确|有待核实|不明)|"
    r"(?:是否(?:全厂|全面|完全|全部)?停产|停产范围|几条产线|^(?:厂方(?:表示|称)?)?)(?:尚待|仍待|尚在|还在|正在|仍在)调查|"
    r"(?:正在|仍在)调查停产范围|(?:拒绝|尚不能|仍不能)确认|(?:^|全面停产|表示|称|上述说法)尚不确定|"
    r"(?:^|表示|称)(?:只是传闻|说法不实|上述消息不实|相关报道有误)|"
    rf"(?:可能|预计|据称){_LINE_RESTRICTION}"
)
_UNCERTAIN = re.compile(
    rf"计划|拟|将|预计|可能|{_CONDITION}|是否|[？?]|"
    r"(?:尚待|仍待|尚在|还在|正在|仍在)调查|范围(?:尚不明确|仍待明确|不明)|转述"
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
    rf"(?:没有|并未|未|并非|不是|不曾|否认了?)(?:已经|已|实现)?{_SCOPE}|"
    rf"否认了?{_NONE_RUNNING}|"
    rf"(?:{_SCOPE}|{_NONE_RUNNING})(?:的?(?:说法|消息|传闻|报道))?(?:不实|已?被否认|并?不属实|并非事实|为假|是假的|[系是](?:谣言|假消息))|"
    rf"{_NO_LINE}(?:停产|停止生产)|"
    r"(?:没有|并非|不是|并未)(?:全部|所有)(?:生产线|产线)(?:均|都|已)*(?:停产|停止生产)"
)
_PARTIAL = re.compile(
    r"(?:仅有|仅|只|只有|部分)(?:一条|\d+条)?(?:生产线|产线)(?:已|暂)?(?:停产|停止生产)|"
    r"(?:其余|其他|剩余|还有|仍有|有|部分|一条|\d+条)(?:产线|生产线|[一二三四五六七八九十\d]+条)"
    r"(?:仍在|仍|继续|正常|维持|在)(?:生产|运行|运转)"
)
_MENTION = re.compile(r"网传|传言|传闻|(?:的?消息|的?说法)(?:在网上流传|流传)|引述|曾被指|有人说|据称")
_DENIED_RUNNING = re.compile(r"否认了?(?:仍)?有(?:任何)?(?:产线|生产线)(?:继续|正常|仍在|在)?(?:生产|运行)")
_DENIAL_MODIFIER = r"(?:明确|正式|再次)?"
_REPORT_REFERENCE = r"(?:该|这条|此|这一)?(?:消息|说法)"
_OTHER_DENIAL = re.compile(rf"(?:公司|厂|企业|集团){_DENIAL_MODIFIER}否认了?{_REPORT_REFERENCE}$")
_RESTART_PREFIX = r"(?:已(?:经)?|现有|又|随后|随即|重新|[一二两三四五六七八九十\d]+条)"
_RESTART_PREDICATE = (
    r"(?:有?[一二两三四五六七八九十\d]+条)?(?:生产线|产线)?(?:已(?:经)?)?(?:部分|全部|全面|复工)?"
    r"(?:复产|恢复(?:正常)?生产|恢复运行)"
)
_RESTART = re.compile(rf"{_RESTART_PREFIX}{_RESTART_PREDICATE}[了。！!，,；;]*$")
_RESTART_OBJECT = re.compile(rf"{_RESTART_PREFIX}?{_RESTART_PREDICATE}")
_RESTART_PENDING = re.compile(r"未|没有|待|拟|计划|考虑|准备|希望|争取|能否|无法|不再|否认")
_RESTART_IN_PROGRESS = re.compile(r"正在(?:逐步|分批|部分)?(?:复产|恢复生产)")
_PRIOR_STATE = re.compile(rf"(?:此前|一度|先是|曾经)(?:(?:否认)?(?:已经|已)?{_SCOPE}|(?:否认)?{_RESTART.pattern})")
_CURRENT_STATE = re.compile(r"^(?:目前|现在|现已|如今|随后|随即|继而|现有)")
_FOLLOWUP = re.compile(
    rf"(?:厂方|公司)?(?:澄清)?(?:{_DENIAL_MODIFIER}否认了?(?:{_REPORT_REFERENCE})?|已?辟谣|这是谣言|(?:此|该|这条)?消息不实)"
)
_SUPPLIER_DISPUTE = re.compile(
    rf"供应商(?:称|表示)?[“‘\"']?(?:{_DENIAL_MODIFIER}否认了?{_REPORT_REFERENCE}|"
    rf"{_REPORT_REFERENCE}(?:不实|(?:尚|仍)?{_UNVERIFIED})|{_UNVERIFIED}{_REPORT_REFERENCE})"
)
_QUOTES = re.compile(r'[“”「」『』"\'‘’]')
_REFERENCE_TIME = re.compile(rf"(?:截至|截止|在|于)?{_CUTOFF.pattern}(?:{_ZONE.pattern})?")
_REFERENCE_FACTORY = r"\w{1,24}?厂"
_REFERENCE_OBJECT = (
    rf"(?P<target>[“‘「『\"']?"
    rf"(?:(?:{_REFERENCE_TIME.pattern}[，,](?:{_REFERENCE_FACTORY}[，,])?)|"
    rf"(?:{_REFERENCE_FACTORY}[，,]?(?:{_REFERENCE_TIME.pattern}[，,])?))?"
    r"[^，,。；;！？!?\n]+[？?]?)"
)
_EXPLICIT_REFERENCE = re.compile(rf"(?:所指为|指的是){_REFERENCE_OBJECT}")
_QUOTED_DENIAL = re.compile(
    rf"(?P<speaker>厂方|公司|供应商){_DENIAL_MODIFIER}否认了?(?=[“‘「『\"']){_REFERENCE_OBJECT}"
)
_DIRECT_HALT = re.compile(rf"(?:{_ALL_STOPPED.pattern}|{_NONE_RUNNING})[”’」』\"']?[，,。；;！!]?$")
_NON_STATE_ACTION = re.compile(
    r"发布(?:新(?:的)?情况通报|公告|新闻|通告|通知|报告)|召开(?:新闻)?发布会|召开会议|记者询问|公布事故原因"
)
_CONDITIONAL_PREFIX = re.compile(rf"(?:{_CONDITION})[^。；;！？!?\n]*[，,]$")


def _cutoff(text: str) -> date | None:
    # Keep calendar dates, local wall times and explicitly zoned instants distinct.
    times = set()
    zones = set(_ZONE.findall(text))
    if len(zones) > 1 or zones and not zones.issubset(_TIME_ZONES):
        return None
    for match in _CUTOFF.finditer(text):
        year, month, day, hour, minute = match.groups()
        calendar = (int(year), int(month), int(day))
        try:
            if hour is None:
                if zones:
                    return None
                times.add(date(*calendar))
                continue
            instant = datetime(*calendar, int(hour), int(minute or 0))
            if zones:
                zone = ZoneInfo(_TIME_ZONES[next(iter(zones))])
                instant = instant.replace(tzinfo=zone)
                if instant.utcoffset() != instant.replace(fold=1).utcoffset():
                    return None
                instant = instant.astimezone(UTC)
            times.add(instant)
        except (ValueError, OverflowError, ZoneInfoNotFoundError):
            return None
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
    text = _QUOTES.sub("", text)
    if _UNCERTAIN.search(text):
        return "insufficient"
    denied = _DENIED_RUNNING.search(text)
    if denied:
        suffix = text[denied.end():].rstrip("，,。；;！!")
        if not re.fullmatch(r"(?:的?(?:消息|说法|报道|传闻))?", suffix):
            return "insufficient"
        text = text[:denied.start()]
    if re.search(rf"否认了?没有{_SCOPE}", text):
        return "supported"
    if re.search(rf"{_SCOPE}(?:的?消息|的?说法)不实(?:这一|这种)说法(?:是|系)谣言", text):
        return "supported"
    text = re.sub(r"(?:并未|并非|不是)(?:仅有|只有)一条(?:产线|生产线)停产", "", text)
    remaining = _DENIAL.sub("", text)
    if _MENTION.search(remaining) and remaining == text and not re.search(r"证实|确认|属实", text):
        return "insufficient"
    # A product name or an evidentiary qualifier after 生产 changes its scope.
    if _QUALIFIED_NO_LINE.search(remaining):
        return "insufficient"
    refutes = remaining != text or _PARTIAL.search(_NO_LINE_STATEMENT.sub("", remaining))
    if _RESTART.search(remaining) and not _RESTART_PENDING.search(remaining):
        if re.search(r"(?:停产|停止生产)后", remaining):
            return "refuted"
        refutes = True
    supports = denied or _NO_LINE_STATEMENT.search(remaining) or _ALL_STOPPED.search(remaining)
    if refutes and supports:
        return "insufficient"
    if refutes:
        return "refuted"
    if supports:
        return "supported"
    return None


def _subjects(text: str) -> set[str]:
    names = set(_ENTITY.findall(_SUBJECT_BOUNDARY.sub("。", text)))
    return names - {"工厂", "化工厂", "全厂", "本厂", "公司", "该公司"}


def _line_count(text: str) -> int | None:
    match = _COUNTED_LINES.search(text)
    if not match:
        return None
    return _line_number(match[1])


def _line_number(number: str) -> int:
    number = number.replace("两", "二")
    if number.isdecimal():
        return int(number)
    if "十" not in number:
        return _LINE_DIGITS.index(number) + 1
    tens, units = number.split("十")
    return 10 * (_LINE_DIGITS.index(tens or "一") + 1) + (_LINE_DIGITS.index(units) + 1 if units else 0)


def _reference_stance(target: str, plant: str, cutoff: date | None, line_count: int | None) -> str | None:
    # Consume only the named factory and its observation time. A different
    # subject or a qualifier left in the object must fail the full match.
    subject = rf"^(?:{re.escape(plant)}|该厂|本厂)"
    predicate, named_first = re.subn(subject, "", target)
    predicate = predicate.lstrip("，,")
    if _CUTOFF.search(predicate):
        time = _REFERENCE_TIME.match(predicate)
        if not time or cutoff is None or _cutoff(predicate) != cutoff:
            return None
        predicate = predicate[time.end():].lstrip("，,")
        if not named_first:
            predicate = re.sub(subject, "", predicate).lstrip("，,")
    predicate = re.sub(r"的?(?:消息|说法|报道|传闻)$", "", predicate).removesuffix("了")
    if line_count is not None and (_LINE_LIMIT.fullmatch(predicate) or _PARTIAL.fullmatch(predicate)):
        if _line_count(predicate) != line_count:
            return None
    if _RESTART_OBJECT.fullmatch(predicate) or _LINE_LIMIT.fullmatch(predicate):
        return "refuted"
    predicate = re.sub(r"^(?:已经|已)", "", predicate)
    if predicate == "全厂停工":
        return "supported"
    if any(pattern.fullmatch(predicate) for pattern in (_ALL_STOPPED, _DENIAL, _NO_LINE_STATEMENT, _PARTIAL)):
        return _stance(predicate)
    return None


def _body_state(text: str, plant: str, inherited: bool) -> tuple[str, date | None] | None:
    # A bare cutoff can introduce the next clause. An announcement, a question
    # or a different subject cannot lend its time or predicate to that clause.
    active = inherited
    cutoff = None
    states = set()
    pending_mention = False
    historical_state = False
    line_count = None
    previous_direct = None
    previous_restart = False
    shared = None
    leading_time = ""
    clauses = _CLAUSES.finditer(text)
    for match in clauses:
        clause = match.group()
        follows_direct = previous_direct
        follows_restart = previous_restart
        previous_direct = None
        previous_restart = False
        # A factory named inside a quotation is the denial object, not the speaker.
        quoted = _QUOTED_DENIAL.match(text, match.start()) if states and active else None
        names = set() if quoted else _subjects(clause)
        both_factories = shared and plant in shared.groups() and clause.startswith("两厂均")
        shared = _SHARED_SUBJECT.search(clause)
        if names:
            active = names == {plant} or bool(shared and names == set(shared.groups()) and plant in names)
        if both_factories:
            active = True
        statement = clause.rstrip("，,。；;！!")
        followup = _FOLLOWUP.fullmatch(statement)
        dispute = _SUPPLIER_DISPUTE.search(clause)
        other_denial = not active and states and _OTHER_DENIAL.search(statement)
        if other_denial or (active and (followup or dispute or quoted)):
            # A quoted denial starts in this clause. A separate reference starts at the next one.
            reference = quoted
            if quoted:
                dispute = quoted["speaker"] == "供应商"
                followup = not dispute
            elif clause.endswith(("，", ",")):
                reference = _EXPLICIT_REFERENCE.match(text, match.end())
            if reference:
                # Consume only the clauses spanned by the complete object, even
                # when its factory or time differs from the original report.
                target = reference["target"]
                for _ in range(target.count("，") + target.count(",") + int(not quoted)):
                    next(clauses)
                # Another factory cannot withdraw the target's report, even when
                # its denial explicitly names the target. Keep the object out of the body.
                if other_denial:
                    continue
                follows_direct = _reference_stance(_QUOTES.sub("", target), plant, cutoff, line_count)
                if follows_direct is None:
                    continue
            if other_denial and follows_direct:
                return None
            if followup and follows_direct == "refuted":
                # A bare “消息不实” can refer to the original halt rumor. A
                # withdrawal of the counter-report does not establish a halt.
                if states == {"refuted"} and statement != "消息不实":
                    return None
                continue
            if dispute and states and (reference or follows_direct):
                return None
            if quoted:
                # The quoted time belongs to the denied proposition alone.
                clause = statement = quoted["speaker"] + "否认"
        if _OTHER_SUBJECT.search(_SUPPLY_REASON.sub("", clause)):
            if states and "另一家" in clause and not cutoff:
                return None
            active = False
            leading_time = ""
            continue
        if not active:
            if names:
                leading_time = ""
            elif _CUTOFF.search(clause) or _UNRESOLVED_TIME.search(clause):
                if leading_time or not _BARE_TIME.fullmatch(_CUTOFF.sub("", clause)):
                    return None
                leading_time = clause
            elif leading_time:
                return None
            continue
        state_text = _OTHER_QUESTION.sub("", clause)
        if _QUALIFICATION.search(state_text) or _RESTART_IN_PROGRESS.search(state_text):
            return None
        if (states == {"supported"} or line_count is not None) and _SCOPE_UNCERTAIN.search(state_text):
            return None
        # Check each denied object, including coordinated limits under one denial.
        # A different count leaves the correction in force and the next assertion readable.
        unquoted = _QUOTES.sub("", clause)
        for withdrawal in _LINE_WITHDRAWAL.finditer(unquoted):
            if line_count is None or any(
                _line_number(count[1]) == line_count for count in _COUNTED_LINES.finditer(withdrawal.group())
            ):
                return None
        remaining = _LINE_WITHDRAWAL.sub("", unquoted)
        if remaining != unquoted:
            clause = remaining
            statement = clause.rstrip("，,。；;！!")
            state_text = _OTHER_QUESTION.sub("", clause)
        if not names and not states and re.search(r"协会|新闻发布会", clause):
            return None
        stance = _stance(state_text)
        # A confirmed limit on the stoppage corrects the earlier full-halt report.
        line_limit = stance != "insufficient" and _LINE_LIMIT.search(statement)
        if line_limit:
            states.discard("supported")
            stance = "refuted"
        if stance != "insufficient" and _PRIOR_STATE.search(clause):
            if cutoff or _CUTOFF.search(leading_time + clause):
                return None
            historical_state = True
            continue
        if historical_state:
            if not _CURRENT_STATE.match(clause) or stance not in ("supported", "refuted"):
                return None
            historical_state = False
            clause = clause.removeprefix("随后")
        if shared or both_factories:
            # 均、都、皆 bind the current predicate only. An omitted subject
            # after a shared activity is ambiguous until a factory is named.
            active = False
        if stance in ("supported", "refuted") and _CONDITIONAL_PREFIX.search(text, 0, match.start()):
            return None
        timed = leading_time + clause
        leading_time = ""
        if stance == "insufficient" and states and not re.search(r"停产|产线|生产线", clause):
            continue
        # Only an explicit transition can supersede an undated observation.
        current = _CURRENT_STATE.match(clause.removeprefix(plant))
        resumed = stance == "refuted" and states == {"supported"}
        stopped_again = stance == "supported" and follows_restart
        after_halt = text.endswith(("停产后，", "停产后,"), 0, match.start())
        if not cutoff and ((current and (resumed or stopped_again)) or (after_halt and resumed)):
            states.clear()
            timed = timed.removeprefix("随后")
        if stance == "refuted" and _RESTART.search(clause) and cutoff and not _CUTOFF.search(timed):
            return None
        if _CUTOFF.search(timed) or _UNRESOLVED_TIME.search(timed):
            if stance is None and "接受采访" in clause:
                continue
            if stance is None and _NON_STATE_ACTION.search(clause):
                if states and cutoff:
                    continue
                return None
            current = _cutoff(timed)
            if current is None or (cutoff and cutoff != current):
                return None
            if stance is None and states:
                continue
            cutoff = current
        retracts_support = follows_direct == "supported" and states == {"supported"}
        if (pending_mention or retracts_support) and followup:
            if retracts_support:
                states.discard("supported")
            stance = "refuted"
        if stance == "insufficient":
            if _MENTION.search(clause) and not _UNCERTAIN.search(clause):
                pending_mention = states != {"refuted"}
            continue
        if stance:
            # Only the immediately preceding direct assertion can be retracted.
            previous_restart = stance == "refuted" and bool(_RESTART.search(clause))
            if line_limit:
                line_count = _line_count(line_limit.group())
            elif stance == "supported":
                line_count = None
            if (_DIRECT_HALT.search(clause) or _PARTIAL.search(clause) or line_limit
                    or _DENIAL.search(_QUOTES.sub("", clause)) or previous_restart):
                previous_direct = stance
            states.add(stance)
            pending_mention = False
    if len(states) != 1 or pending_mention:
        return None
    return states.pop(), cutoff


def _observation(item: EvidenceItem, plant: str) -> tuple[str, date | None] | None:
    if text_contains_subject_mismatch(item.title, item.snippet, item.source_name, item.relevance_reason):
        return None
    title_names = _subjects(item.title)
    if title_names and plant not in title_names:
        return None
    inherited = item.source_name == plant or title_names == {plant}
    state = _body_state(item.snippet or item.title, plant, inherited)
    if state is None:
        return None
    stance, cutoff = state
    if item.snippet:
        title = _OTHER_QUESTION.sub("", item.title)
        if _QUALIFICATION.search(title):
            return None
        if stance == "supported" and (_SCOPE_UNCERTAIN.search(title) or _stance(title) == "refuted"):
            return None
        if _CUTOFF.search(item.title) and _cutoff(item.title) != cutoff:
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
