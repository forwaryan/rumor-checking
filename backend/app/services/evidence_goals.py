from __future__ import annotations

import re

from backend.app.models.schemas import ClaimResult, EvidenceGap, EvidenceItem
from backend.app.services.retrieval_models import RetrievalBundle, SearchResult

_PRICE_CLAIM = re.compile(r"免票|门票|票价|入场费|参观费|(?:博物馆|美术馆|科技馆|景区|公园).{0,30}免费|免费.{0,10}(?:参观|入场)")
_PRICE_CONTENT = re.compile(
    r"(?:门票|票价|入场|参观|开放).{0,24}(?:免费|免票|收费|\d+\s*元|不收取|无须付费)"
    r"|(?:免费|免票|收费).{0,12}(?:开放|参观|入场|门票)"
)
_TRANSIT_MODE = re.compile(r"有轨电车|地铁|轻轨|公交(?:车)?|巴士|出租车|网约车|高铁|动车|火车|飞机|航班|轮渡|客轮")
_FARE_AMOUNT = r"(?:\d+(?:\.\d+)?|[零一二三四五六七八九十百两]+)\s*元"
_FARE_CONTENT = re.compile(
    rf"(?:票价|起步价|起价|全程最高|最高票价|单程票价)[^，,。；;\n]{{0,12}}{_FARE_AMOUNT}"
    rf"|{_FARE_AMOUNT}\s*(?:起步价?|起价|封顶)"
    r"|(?:免费|免票)(?:乘坐|乘车)|(?:乘坐|乘车)(?:免费|免票)"
)
_ANCILLARY_PRICE = re.compile(r"停车|讲解|咨询|饮水|寄存|购物|游乐|餐饮|wifi", re.IGNORECASE)
_ROUTE_CLAIM = re.compile(r"直飞|直达航班|不经停航班")
_ROUTE_CONTENT = re.compile(r"直飞|直达航班|不经停|无经停|转机|经停")
_FLIGHT = r"(?:直飞|直达|不经停)?航班"
_NO_FLIGHTS = re.compile(
    r"(?:的|目前|现已|仍然|仍)?(?:没有|无|暂无|不存在|尚未|未)(?:开通|开设)?"
    r"(?:任何)?(?:直飞|直达|不经停)?(?:航班|航线)了?"
)
_DIRECT_FLIGHT = re.compile(
    r"(?:的|目前|现已|已经|已)?(?:每天|每日)?(?:都|均)?(?:有|开通|开设|提供)?(?:直飞|直达|不经停)航班了?"
)
_CANCELLATION_CAUSE = re.compile(r"(?:因为?|由于)(?:恶劣天气|天气|大雾|大风|暴雨|雷雨|台风|暴雪)(?:原因|影响)?")
_ALL_FLIGHTS_CANCELLED = re.compile(
    rf"的?(?:"
    rf"(?:全部|所有){_FLIGHT}(?:已|已经)?取消"
    rf"|(?:全部|所有)?{_FLIGHT}(?:已|已经)?(?:全部|全都|均|都)取消"
    rf"|(?:全部|所有)?{_FLIGHT}(?:全部|全都|均|都)(?:已|已经)取消"
    rf"|(?:已|已经)?取消(?:全部|所有){_FLIGHT}"
    r")了?"
)
_ROUTE_TIME = re.compile(r"今天|今日|昨天|昨日|明天|明日|本周|本月|(?:\d{4}年)?\d{1,2}月\d{1,2}日")
_ROUTE_REPORT = r"(?:消息|说法|传闻|信息|报道|传言|内容|情况|答复|回答|回应)"
_ROUTE_REFERENCE = rf"(?:该|此|上述|这条|这则|这一|相关|网传|这)?(?:{_ROUTE_REPORT}|此事|件事)?"
_ROUTE_REPORT_SUFFIX = re.compile(rf"的?(?:{_ROUTE_REPORT}|一事)$")
_ROUTE_QUESTION_PREFIX = r"(?:目前|当前|现在)?从?"
_ROUTE_OPEN_EXISTENCE = r"(?:是否有|有没有|有无)"
_ROUTE_OPEN_SUFFIX = rf"(?:的?(?:相关|有关|具体|这一)?(?:{_ROUTE_REPORT}|一事|问题|疑问))?"
_ROUTE_PENDING = (
    r"(?:尚|还|仍|暂)?(?:未经|未|待|有待|需)(?:进一步)?(?:核实|证实|确认|查证)|"
    r"(?:仍然|仍|尚|还|正|目前)?在(?:进一步)?(?:核实|查证|确认)中?|"
    r"(?:仍|尚|还|正)?(?:核实|查证|确认)中"
)
_ROUTE_DISPUTE = re.compile(
    r"(?:但是?|不过|然而|却|只是)?\s*"
    r"(?:[^，。；:：]{1,16}(?:表示|回应|澄清|指出|称)[:：]?\s*)?"
    rf"{_ROUTE_REFERENCE}(?:(?:系|为|是|并|目前)?(?:不实|不属实|并非事实|谣言|虚假)|{_ROUTE_PENDING})"
)
_ROUTE_RETRACTION = re.compile(
    r"(?:但是?|不过|然而|却|只是)?\s*"
    r"(?:[^，。；:：]{1,16}(?:表示|回应|澄清|指出|称)[:：]?\s*)?"
    r"(?P<subject>.*?)(?:已经|已|正式|明确)?(?:[被由][^，。；:：]{0,12})?"
    r"(?:辟谣|否认)[了过]?\s*(?P<object>.*)"
)
_ROUTE_AGENCY = re.compile(r"(?:[\w]{0,12}?(?:机场|公司|航司|部门|官方|管理局|民航局|中心))")
_ROUTE_CHECK = re.compile(
    r"(?:但是?|不过|然而|却|只是)?\s*"
    rf"(?:{_ROUTE_AGENCY.pattern}(?:表示|回应|澄清|指出|称)?[:：]?\s*)?"
    rf"(?:对|针对)?(?P<before>.*?)(?:{_ROUTE_PENDING})(?P<after>.*)"
)
_ROUTE_QUOTE = re.compile(r'“[^”]*”|「[^」]*」|『[^』]*』|"[^"]*"|‘[^’]*’')
_ROUTE_HEADER_LIMIT = re.compile(r"网传|传闻|疑似|辟谣|否认|假设|如果|仅|部分|执飞|转接|航班取消")
_ROUTE_HEADER_SCOPE = re.compile(r"(?:航班|航线)$|(?:航司|航空|的|所有|全部).*?(?:航班|航线)")
_ROUTE_PUBLICATION = re.compile(r"^(?P<publisher>(?:(?!航班|航线).){1,24}?)(?:发布|公布|发出|刊发)了?的?")
_CARRIER = re.compile(r"(?:航司|航空公司|航空|[\u4e00-\u9fff]航)$")
_OPERATING_PLAN = re.compile(r"(?:航班|航线|运营|执飞|班次).*(?:安排|计划|时刻|调整|动态|运行|运营|调度)")
_CLAIM_KEY = re.compile(r"[\s，。！？?!；;:：]")
_EXPLICIT_DATE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?:年(?:\d{1,2}月(?:\d{1,2}[日号])?)?|[-/]\d{1,2}[-/]\d{1,2})(?!\d)")
_ACTIONS = tuple(re.compile(pattern) for pattern in (
    r"成立|设立", r"生效|实施", r"开通|停运", r"开业|营业|停业|关停|关闭",
    r"开放|闭馆", r"招聘|招收|招募", r"裁员|裁减", r"停课|复课|上课", r"召回",
))
_COUNT = r"(?:\d+(?:\.\d+)?|[零一二三四五六七八九十百千两]+)\s*(?:万|亿)?\s*"
_MEASURES = tuple(re.compile(_COUNT + units) for units in (
    r"(?:人|名|位)", r"(?:家|间)(?:门店|店铺|分店)", r"(?:个)?岗位", r"(?:件|批次)产品",
))
_SCOPE_CLAIM = re.compile(r"所有|全部|全都|都是|全是|均为|仅招聘|只招聘|只招")
_SCOPE_COVERAGE = r"所有|全部|全都|都是|全是|均为|仅部分|只有部分|仅有部分|仅招聘|只招聘|只招"
_SCOPE_TOPICS = ("门店", "店铺", "分店", "岗位", "员工", "学校", "产品")
_NAMED_SUBJECT = re.compile(r"^(?:网传|据称)?([\u4e00-\u9fffA-Za-z]{2,18}?(?:公司|集团|大学|医院|博物馆))")


def _attribute_action(claim: str) -> re.Pattern | None:
    actions = [pattern for pattern in _ACTIONS if pattern.search(claim)]
    return actions[0] if len(actions) == 1 else None


def _scope_topic(claim: str) -> str | None:
    topics = [topic for topic in _SCOPE_TOPICS if topic in claim]
    return topics[0] if len(topics) == 1 else None


def _attribute_covered(claim: str, dimension: str, text: str) -> bool:
    action = _attribute_action(claim)
    if action is None:
        return False
    if dimension == "time":
        action = re.compile("|".join(dict.fromkeys(action.findall(claim))))
    subject_match = _NAMED_SUBJECT.search(claim)
    subject = subject_match.group(1) if subject_match else None
    if subject and subject.startswith(("某", "这", "该", "所有", "全部")):
        subject = None
    for sentence in re.split(r"[。！？!?\n]", text):
        if subject and subject not in sentence:
            continue
        for clause in re.split(r"[，,；;]", sentence):
            clause_subject = _NAMED_SUBJECT.search(clause.strip())
            if subject and clause_subject and clause_subject.group(1) != subject:
                continue
            if not action.search(clause):
                continue
            denial = re.search(rf"(?:没有|并未|尚未|未曾|未|不再).{{0,4}}(?:{action.pattern})", clause)
            if dimension == "time" and (_EXPLICIT_DATE.search(clause) or denial):
                return True
            if dimension == "quantity":
                measures = [pattern for pattern in _MEASURES if pattern.search(claim)]
                if denial or all(pattern.search(clause) for pattern in measures):
                    return True
            if dimension == "scope":
                topic = _scope_topic(claim)
                if re.search(r"仅招聘|只招聘|只招", claim) and re.search(r"(?:并非|不是|并不)(?:仅招聘|只招聘|只招)", clause):
                    return True
                if topic and topic in clause and re.search(
                    rf"(?:{_SCOPE_COVERAGE}).{{0,8}}{topic}|{topic}.{{0,8}}(?:{_SCOPE_COVERAGE})", clause,
                ):
                    return True
    return False


def _requirements(claim: str) -> list[tuple[str, str, tuple[str, ...]]]:
    requirements = []
    if _PRICE_CLAIM.search(claim):
        requirements.append(("price", "缺少与声明对应的票价或免费适用条件原文。", ("票价 收费标准 免费条件", "官方 门票公告")))
    if _ROUTE_CLAIM.search(claim):
        requirements.append(("route", "缺少对应起讫地点的直飞、经停或转机航线原文。", ("直飞 航班 航线 经停", "航空公司 航班时刻表")))
    if _attribute_action(claim):
        if _EXPLICIT_DATE.search(claim):
            requirements.append(("time", "缺少对应事件发生时间或尚未发生的原文。", ("发生时间 官方 日期", "时间 更正 公告")))
        if any(pattern.search(claim) for pattern in _MEASURES):
            requirements.append(("quantity", "缺少对应事项的数量、人数或明确否定原文。", ("实际数量 人数 官方数据", "数量 更正 公告")))
        if _SCOPE_CLAIM.search(claim) and _scope_topic(claim):
            requirements.append(("scope", "缺少对应对象的全称范围、部分适用或例外原文。", ("适用范围 全部 部分 例外", "范围 官方 完整说明")))
    return requirements


def _content_covers(claim: str, dimension: str, result: SearchResult, body: str) -> bool:
    snippet = result.snippet
    title = result.title.strip()
    # A repeated route question can supply the subject of an answer in the
    # snippet. It still needs a definite answer to count as evidence.
    if title and result.case_id != "supplemental" and not (dimension == "route" and re.search(r"[？?]", title)):
        title_key = _CLAIM_KEY.sub("", title)
        snippet = "".join(sentence for sentence in re.split(r"(?<=[。！？!?\n])", snippet)
                          if _CLAIM_KEY.sub("", sentence) != title_key
                          or (dimension == "route" and _ROUTE_QUESTION.search(sentence)))
    text = f"{snippet}\n{body}"
    if dimension in {"time", "quantity", "scope"}:
        return _attribute_covered(claim, dimension, text)
    if dimension == "price":
        subject = re.search(r"([\u4e00-\u9fffA-Za-z]{2,24}(?:博物馆|美术馆|科技馆|景区|公园))", claim)
        if subject and subject.group(1) not in f"{result.title} {text}":
            return False
        transit_modes = {mode.removesuffix("车") if mode.startswith("公交") else mode
                         for mode in _TRANSIT_MODE.findall(claim)}
        if transit_modes:
            # A fare may be expressed as a starting price or ceiling without
            # repeating "票价". Keep the mode and amount in related content;
            # station parking and another transport mode cannot fill this gap.
            # Only an explicit fare/boarding title can provide an omitted mode.
            # Carry subsequent mode/service changes across sentence boundaries:
            # a parking ceiling does not become a train fare after a full stop.
            modes = ({mode.removesuffix("车") if mode.startswith("公交") else mode
                      for mode in _TRANSIT_MODE.findall(title)}
                     if re.search(r"票价|票制|票务|乘车|乘坐", title) else set())
            ancillary_scope = False
            for clause in re.split(r"[，,。！？!?；;\n]", text):
                clause_modes = _TRANSIT_MODE.findall(clause)
                if clause_modes:
                    modes = {mode.removesuffix("车") if mode.startswith("公交") else mode
                             for mode in clause_modes}
                    ancillary_scope = False
                if _ANCILLARY_PRICE.search(clause):
                    ancillary_scope = True
                    continue
                if modes == transit_modes and not ancillary_scope and _FARE_CONTENT.search(clause):
                    return True
            return False
        text = re.sub(r"免费(?:停车|讲解|咨询|饮水|寄存|wifi|Wi-Fi)", "", text, flags=re.IGNORECASE)
        return bool(_PRICE_CONTENT.search(text))
    return route_evidence(claim, text) is not None


def is_direct_flight_claim(claim: str) -> bool:
    return bool(_ROUTE_CLAIM.search(claim))


def _route_operation(prefix: str, predicate: str) -> str | None:
    if _NO_FLIGHTS.fullmatch(predicate):
        return "absent"
    if _DIRECT_FLIGHT.fullmatch(predicate):
        return "direct"
    if not re.fullmatch(r"(?:目前|当前|现在)?从?", prefix) and not _CANCELLATION_CAUSE.fullmatch(prefix):
        return None
    cancellation = _CANCELLATION_CAUSE.sub("", predicate, count=1)
    return "cancelled" if _ALL_FLIGHTS_CANCELLED.fullmatch(cancellation) else None


def _disputes_previous_route(previous: str, clarification: str, pair: str) -> bool:
    # A verification report may name its object on either side of the status.
    # Match the object before considering a bare reference to the last answer.
    check = _ROUTE_CHECK.fullmatch(clarification)
    if check:
        before, after = (part.strip() for part in check.group("before", "after"))
        if before and after:
            return False
        target = re.sub(r"(?:是否属实|的(?:真实性|真伪))$", "", before or after).strip().removeprefix("关于")
        if re.fullmatch(_ROUTE_REFERENCE, target):
            return True
        return _same_route_operation(previous, target, pair, allow_open_question=True)
    if _ROUTE_QUESTION.search(clarification):
        return False
    if _ROUTE_DISPUTE.match(clarification):
        return True
    retraction = _ROUTE_RETRACTION.fullmatch(clarification)
    if not retraction:
        return False
    subject, target = retraction.group("subject", "object")
    # Only an agency or a bare reference can leave the target implicit.
    if re.fullmatch(_ROUTE_REFERENCE, subject) or _ROUTE_AGENCY.fullmatch(subject):
        if re.fullmatch(_ROUTE_REFERENCE, target):
            return True
    elif not target:
        target = subject
    else:
        return False
    return _same_route_operation(previous, target, pair)


def _same_route_operation(previous: str, target: str, pair: str, *, allow_open_question: bool = False) -> bool:
    if _ROUTE_TIME.findall(previous) != _ROUTE_TIME.findall(target):
        return False
    if allow_open_question:
        # Match the whole object so a question about fares or refunds keeps the flight answer.
        question = rf"{_ROUTE_QUESTION_PREFIX}{pair}{_ROUTE_OPEN_EXISTENCE}(?:直飞|直达|不经停)航班{_ROUTE_OPEN_SUFFIX}"
        if re.fullmatch(question, _ROUTE_TIME.sub("", target).strip()):
            return True
    target = _ROUTE_REPORT_SUFFIX.sub("", target).strip()
    operations = []
    for event in (previous, target):
        event = _ROUTE_TIME.sub("", event)
        match = re.search(pair, event)
        if not match:
            return False
        predicate = event[match.end():].strip()
        operation = _route_operation(event[:match.start()].strip(), predicate)
        if not operation:
            return False
        # A withdrawal of an all-flight cancellation also covers direct flights.
        # For existence, distinguish no flights from no direct flights.
        operations.append((operation, operation == "absent" and bool(_ROUTE_CLAIM.search(predicate))))
    return operations[0] == operations[1]


def _limited_route_headings(headings: list[str]) -> bool:
    # A carrier may publish a general notice. Its operating plan, including a
    # plan named in a later heading, describes only that carrier's services.
    carrier_publisher = False
    for index, heading in enumerate(headings):
        heading = heading.strip()
        if _ROUTE_HEADER_LIMIT.search(heading) or _ROUTE_DISPUTE.search(heading):
            return True
        publication = _ROUTE_PUBLICATION.match(heading)
        if publication:
            carrier_publisher |= bool(_CARRIER.search(publication.group("publisher")))
            heading = heading[publication.end():].strip()
        elif index < len(headings) - 1 and _CARRIER.search(heading):
            return True
        if _ROUTE_HEADER_SCOPE.search(heading) or (carrier_publisher and _OPERATING_PLAN.search(heading)):
            return True
    return False


_ROUTE_QUESTION = re.compile(rf"[？?]|是否|{_ROUTE_OPEN_EXISTENCE}|(?:吗|么|呢)(?=[，,。！!；;\n]|$)")
_ROUTE_REPLY_SOURCE = re.compile(
    r"^(?:回?答[:：]|(?:机场|民航局|官方|运行中心)(?:回应|表示|澄清|答复|确认)?(?:称|说)?[:：]?)"
)


def _route_answer(question: str, pair: str, reply: str) -> str | None:
    # Resolve the answer before checking a subsequent withdrawal. Only the
    # subject and date come from the question when the reply states a new fact.
    clause = _ROUTE_TIME.sub("", question)
    match = re.search(pair, clause)
    if not match or not re.fullmatch(_ROUTE_QUESTION_PREFIX, clause[:match.start()].strip()):
        return None
    subject = "".join(_ROUTE_TIME.findall(question)) + clause[:match.end()]
    predicate = re.sub(rf"^{_ROUTE_OPEN_EXISTENCE}", "有", clause[match.end():].strip())
    predicate = re.sub(r"^是否|(?:吗|么|呢)$", "", predicate)
    operation = _route_operation("", predicate)
    if not operation:
        return None
    if re.fullmatch(rf"{_ROUTE_REFERENCE}(?:属实|确实|为真|是真的|已(?:经|获)?(?:确认|证实))|是(?:的)?", reply):
        return subject + predicate
    if re.fullmatch(rf"{_ROUTE_REFERENCE}(?:并?不(?:属)?实|并非事实|是假的)|否|不是", reply):
        if operation == "direct":
            return subject + "没有直飞航班"
        if operation == "absent" and _ROUTE_CLAIM.search(predicate):
            return subject + "有直飞航班"
        return None
    if reply in {"有", "没有", "无"}:
        # A bare existence answer cannot establish a cancellation or turn
        # the existence of some flight into a direct service.
        if operation == "cancelled":
            return None
        if _ROUTE_CLAIM.search(predicate):
            return subject + ("有直飞航班" if reply == "有" else "没有直飞航班")
        return subject + predicate if reply != "有" else None
    return subject + reply if _route_operation("", reply) else None


def _route_events(text: str, pair: str) -> list[str]:
    # Retain the boundary so an unanswered question never becomes a statement.
    text = _ROUTE_QUOTE.sub(lambda match: match.group()[1:-1], text)
    # A trailing verification question qualifies the preceding proposition.
    text = re.sub(
        rf"[，,]\s*(?:(?:这|{_ROUTE_REFERENCE})(?:(?:是|对|属实|是真的|真的)(?:吗|么)|真的|是否属实)"
        r"|(?:真|确|是否)?有(?:这|那|此)(?:回事|件事|事)(?:吗|么|呢)?)\s*(?:[？?]|$)",
        "？", text,
    )
    parts = re.split(r"([，,。！？!?；;\n]+)", text)
    clauses = parts[::2]
    boundaries = parts[1::2] + [""]
    events = []
    for index, clause in enumerate(clauses):
        clause = clause.strip()
        # Inspect each heading before dropping attribution. A flight or route subject
        # in a nested heading limits the event to that subject's operations.
        *headings, body = re.split(r"[:：]", clause)
        if _limited_route_headings(headings):
            continue
        # A dated heading still limits when the announcement applies.
        times = [time for heading in headings for time in _ROUTE_TIME.findall(heading)]
        event = "".join(times) + body.strip()
        following = index + 1
        questioned = _ROUTE_QUESTION.search(event + boundaries[index])
        if questioned:
            if following >= len(clauses) or _ROUTE_QUESTION.search(clauses[following] + boundaries[following]):
                continue
            reply = _ROUTE_REPLY_SOURCE.sub("", clauses[following].strip(), count=1).strip()
            event = _route_answer(event, pair, reply)
            if not event:
                continue
            following += 1
        if following < len(clauses):
            clarification = clauses[following].strip()
            if questioned:
                clarification = clarification.removeprefix("随后").strip()
            # A question mark qualifies the entire report. An embedded question
            # can instead be the object of a declared verification in progress.
            if not re.search(r"[？?]", boundaries[following]) and _disputes_previous_route(event, clarification, pair):
                continue
        events.append(event)
    return events


def route_evidence(claim: str, text: str) -> tuple[bool, bool] | None:
    """Return support and refutation signals for the claimed direction, or None for a gap."""
    if not is_direct_flight_claim(claim):
        return None
    claim_times = _ROUTE_TIME.findall(claim)
    route_claim = _ROUTE_TIME.sub("", claim)
    route_claim = re.sub(r"(?:已经|现已|已|正式)?(?:开通|开设|新增)|已经|目前|(?:国际)?机场", "", route_claim)
    route = re.search(
        r"([\u4e00-\u9fffA-Za-z]{2,12})(?:至|到|飞往|[-—])([\u4e00-\u9fffA-Za-z]{2,12}?)"
        r"(?=的|没有|无|暂无|不存在|尚未|未|有|已|开|直飞|直达|不经停|航|每|$)", route_claim,
    )
    route = route or re.search(r"([\u4e00-\u9fffA-Za-z]{2,12}?)(?:有|可以)?直飞([\u4e00-\u9fffA-Za-z]{2,12}?)(?=的|航班|每|$)", route_claim)
    if not route:
        return (False, False) if _ROUTE_CONTENT.search(text) and not _ROUTE_QUESTION.search(text) else None
    claim_predicate = route_claim[route.end():].rstrip("。！？!?")
    negative_claim = bool(_NO_FLIGHTS.fullmatch(claim_predicate))
    origin, destination = (re.escape(endpoint.removeprefix("从")) for endpoint in route.groups())
    pair = rf"{origin}(?:国际)?(?:机场)?(?:已(?:经)?|正式)?(?:开通|开设|新增)?(?:至|到|飞往|[-—]|(?:有|可以)?直飞){destination}"
    covered = affirmed = denied = False
    for clause in _route_events(text, pair):
        if claim_times != _ROUTE_TIME.findall(clause):
            continue
        clause = _ROUTE_TIME.sub("", clause)
        match = re.search(pair, clause)
        if not match:
            continue
        predicate = clause[match.end():].strip()
        if _ROUTE_DISPUTE.search(predicate) or re.search(r"辟谣|否认", clause):
            continue
        operation = _route_operation(clause[:match.start()].strip(), predicate)
        if operation in {"cancelled", "absent"}:
            denied = True
        elif operation == "direct":
            affirmed = True
        elif "取消" in predicate or _CANCELLATION_CAUSE.search(predicate):
            continue
        elif re.search(r"(?:没有|无|未)(?:开通|开设)", predicate):
            # A qualified or unconfirmed denial cannot count as a positive route mention.
            continue
        elif re.fullmatch(rf"的?(?:全部|所有){_FLIGHT}", predicate):
            # An isolated subject cannot borrow a cancellation from the next sentence.
            continue
        elif _ROUTE_CONTENT.search(match.group() + predicate):
            covered = True
    if not (affirmed or denied) and (not covered or _ROUTE_QUESTION.search(text)):
        return None
    return (denied, affirmed) if negative_claim else (affirmed, denied)


def evidence_gaps_for_claim(claim: str, results: list[SearchResult], bodies: dict[str, str] | None = None) -> list[EvidenceGap]:
    bodies = bodies or {}
    return [EvidenceGap(
        dimension=dimension, description=description,
        suggested_queries=[f"{claim[:100]} {suffix}" for suffix in suffixes],
    ) for dimension, description, suffixes in _requirements(claim)
        if not any(_content_covers(claim, dimension, result, bodies.get(result.result_id, bodies.get(result.url, "")))
                   for result in results)]


def apply_evidence_goals(
    claims: list[ClaimResult], bundle: RetrievalBundle | None, bodies: dict[str, str] | None = None,
    raw_evidence: list[EvidenceItem] | None = None,
) -> list[ClaimResult]:
    """Flag missing attributes and require route evidence for direct-flight verdicts."""
    available = list(bundle.canonical_results) if bundle else []
    if raw_evidence is not None:
        available = [SearchResult(case_id="request_mock", query="", result_id=f"request-{index}",
                                  title=item.title, url=item.url, source_name=item.source_name,
                                  published_at=item.published_at, snippet=item.snippet, source_tier=item.source_tier)
                     for index, item in enumerate(raw_evidence)]
    guarded = []
    for claim in claims:
        if claim.claim_type != "fact":
            guarded.append(claim)
            continue
        cited_urls = {item.url for item in claim.evidence}
        selected = [item for item in available if item.url in cited_urls]
        gaps = evidence_gaps_for_claim(claim.claim, selected, bodies)
        updates: dict = {"evidence_gaps": gaps}
        if gaps:
            notes = claim.notes
            if any(gap.dimension == "route" for gap in gaps):
                # A terminal notice can match the airport without establishing the route.
                # Discard the original rationale along with its unsupported citations.
                updates.update(verdict="insufficient", confidence="low", evidence=[], correction=None,
                               truth_probability=None, probability_basis=None)
                notes = "现有材料不足以核实该航线。"
            updates["notes"] = f"{notes} 证据缺口：{' '.join(gap.description for gap in gaps)}"
        guarded.append(claim.model_copy(update=updates))
    return guarded
