from __future__ import annotations

from dataclasses import dataclass

from backend.app.models.schemas import (
    ClaimContribution,
    ClaimResult,
    Event,
    EvidenceItem,
    Investigation,
    InvestigationStep,
    NormalizedEvent,
    PossibilityItem,
    Report,
    ReportProvenance,
    RetrievalDiagnostics,
    ScoreBreakdown,
    TimelineNode,
)
from backend.app.services.claim_timeliness import apply_timeliness_downgrade
from backend.app.services.contract_utils import default_source_name, default_source_url, ensure_datetime_string
from backend.app.services.primary_claim import primary_fact_claim
from backend.app.services.question_intent import (
    is_broad_trend_question,
    rewrite_broad_trend_question_as_claim,
    safe_trend_summary,
    supported_trend_summary,
    trend_follow_up_hint,
)
from backend.app.services.retrieval_models import build_independence_key
from backend.app.services.verdict_engine import coarse_truth_probability

URL_FALLBACK_RISK_MAP = {
    "url_content_incomplete": "\u9875\u9762\u53ea\u62ff\u5230\u90e8\u5206\u6b63\u6587\u6216\u7247\u6bb5\uff0c\u5f53\u524d\u53ea\u80fd\u6309\u4fdd\u5b88\u8f93\u51fa\u7406\u89e3\u3002",
    "url_content_missing": "\u9875\u9762\u672a\u63d0\u53d6\u5230\u53ef\u7528\u6b63\u6587\uff0c\u5f53\u524d\u53ea\u80fd\u5148\u4fdd\u5b88\u8f93\u51fa\u3002",
    "url_fetch_timeout": "\u9875\u9762\u6293\u53d6\u8d85\u65f6\uff0c\u5f53\u524d\u672a\u62ff\u5230\u6b63\u6587\uff0c\u53ea\u80fd\u5148\u4fdd\u5b88\u8f93\u51fa\uff1b\u53ef\u7a0d\u540e\u91cd\u8bd5\u6216\u76f4\u63a5\u7c98\u8d34\u6b63\u6587\u3002",
    "url_fetch_failed": "\u9875\u9762\u6293\u53d6\u5931\u8d25\uff0c\u5f53\u524d\u672a\u62ff\u5230\u6b63\u6587\uff0c\u53ea\u80fd\u5148\u6839\u636e\u8f93\u5165\u8fb9\u754c\u5316\u5c55\u793a\u3002",
    "url_content_unsupported": "\u5f53\u524d\u4ec5\u652f\u6301\u516c\u5f00 HTML \u9875\u9762\uff0c\u6682\u4e0d\u652f\u6301\u767b\u5f55\u9875\u3001\u5f3a\u811a\u672c\u6e32\u67d3\u9875\u6216\u4e0d\u53ef\u76f4\u63a5\u6293\u53d6\u9875\u9762\u3002",
    "url_invalid": "\u5f53\u524d\u8f93\u5165\u7684 URL \u65e0\u6548\u6216\u4e0d\u53ef\u8bbf\u95ee\uff0c\u8bf7\u786e\u8ba4\u94fe\u63a5\u683c\u5f0f\u540e\u91cd\u8bd5\u3002",
}
RETRIEVAL_FALLBACK_REASONS = {
    "real_retrieval_failed",
    "real_retrieval_empty",
    "retrieval_provider_unavailable",
    "retrieval_cache_only_miss",
}
SERIOUS_HARM_MARKERS = ("脑出血", "脑溢血", "去世", "死亡", "病危", "抢救", "住院", "昏迷")
HIGH_TRUST_TIERS = {"S", "A"}
DECISIVE_VERDICTS = {"supported", "refuted", "conflicting"}
SOURCE_TIER_SCORES = {"S": 95.0, "A": 82.0, "B": 58.0, "C": 30.0}
TIMELINE_COMPLETENESS_WEIGHTS = {
    "origin": 30,
    "amplification": 15,
    "peak": 15,
    "turn": 20,
    "clarification": 20,
}
OFFICIAL_SOURCE_MARKERS = ("政府", "监管局", "教育局", "交通局", "公安", "医院", "学校", "官方", "company", "official")
MAINSTREAM_SOURCE_MARKERS = ("日报", "晚报", "电视台", "新闻", "news", "时报", "finance")
RESPONSE_MARKERS = ("回应", "否认", "辟谣", "澄清", "说明", "通报", "核查", "调查")
# A claim whose PREDICATE denies/debunks the rumor. When such a claim is
# `supported`, it is evidence the rumor is FALSE — so it must count as
# anti-rumor, never toward confirming the rumor's core (the bug that made a
# supported 「…辟谣」 claim read as 基本属实). Rumor-signal words (网传/传闻/爆料)
# are deliberately excluded: they mark the rumor itself, not a denial of it.
# Kept to unambiguous denial verbs so a neutral 官方回应/调查 claim doesn't flip.
DEBUNK_MARKERS = ("辟谣", "否认", "不实", "不属实", "系谣言", "实为谣言", "造谣", "假消息", "假新闻", "谣言不实")


def _claim_is_debunking(claim_text: str) -> bool:
    return any(marker in (claim_text or "") for marker in DEBUNK_MARKERS)


@dataclass(frozen=True)
class ScoreComputation:
    overall_score: float | None
    label: str | None
    breakdown: ScoreBreakdown | None
    claim_contributions: list[ClaimContribution] | None
    timeline_confidence: float | None
    independent_source_count: int


class ReportBuilder:
    def build(
        self,
        *,
        event: NormalizedEvent,
        claim_results: list[ClaimResult],
        timeline: list[TimelineNode],
        evidence: list[EvidenceItem],
        evidence_grade: str,
        provenance: ReportProvenance,
        retrieval_hits: list[EvidenceItem] | None = None,
        retrieval_diagnostics: RetrievalDiagnostics | None = None,
        original_input: str | None = None,
        possibilities_override: list[PossibilityItem] | None = None,
    ) -> Report:
        retrieval_hits = list(retrieval_hits or [])
        claim_results = self._backfill_claim_probabilities(claim_results)
        # Both verdict paths (rule + deep synthesis) funnel through here, so this
        # is where a time-scoped claim gets its confidence trimmed when the
        # evidence predates the window it asserts. Only ever lowers confidence.
        # Pass the original input so a split sub-claim that dropped the timeframe
        # still inherits the window the whole rumor asserted.
        claim_results = apply_timeliness_downgrade(
            claim_results, original_input=original_input or event.raw_input
        )
        mode = self._select_mode(
            event=event,
            claim_results=claim_results,
            timeline=timeline,
            evidence_grade=evidence_grade,
            provenance=provenance,
        )
        final_summary, risks = self._compose_sections(
            mode=mode,
            event=event,
            original_input=original_input or event.raw_input,
            claim_results=claim_results,
            timeline=timeline,
            evidence=evidence,
            provenance=provenance,
        )

        public_event = Event(
            title=event.title or "\u5f85\u6838\u4e8b\u4ef6",
            summary=event.summary,
            source_url=event.source_url or default_source_url(event.input_type, event.raw_input),
            source_name=event.source_name or default_source_name(event.input_type),
            published_at=ensure_datetime_string(event.published_at),
            keywords=event.keywords or ["\u5f85\u6838\u67e5"],
            mode=mode,
        )
        investigation = self._build_investigation(
            mode=mode,
            event=event,
            public_event=public_event,
            original_input=original_input or event.raw_input,
            claim_results=claim_results,
            timeline=timeline,
            evidence=evidence,
            retrieval_hits=retrieval_hits,
            final_summary=final_summary,
            provenance=provenance,
            possibilities_override=possibilities_override,
        )
        score_computation = self._build_score_computation(
            mode=mode,
            input_type=event.input_type,
            original_input=original_input or event.raw_input,
            claim_results=claim_results,
            timeline=timeline,
            evidence=evidence,
            retrieval_hits=retrieval_hits,
        )

        return Report(
            mode=mode,
            event=public_event,
            claim_results=claim_results,
            timeline=timeline,
            sources=self._cited_sources(claim_results, fallback=evidence, mode=mode),
            retrieval_hits=retrieval_hits,
            retrieval_diagnostics=retrieval_diagnostics,
            overall_credibility_score=score_computation.overall_score,
            overall_credibility_label=score_computation.label,
            score_breakdown=score_computation.breakdown,
            claim_contributions=score_computation.claim_contributions,
            timeline_confidence=score_computation.timeline_confidence,
            independent_source_count=score_computation.independent_source_count,
            final_summary=final_summary,
            risks=risks,
            investigation=investigation,
            provenance=provenance,
        )

    def _cited_sources(
        self,
        claim_results: list[ClaimResult],
        *,
        fallback: list[EvidenceItem],
        mode: str,
    ) -> list[EvidenceItem]:
        """Sources actually cited by at least one claim, de-duplicated by url.

        `report.sources` drives the user-facing "证据 N 条" count and the "证据来源"
        card, so it must reflect evidence the verdict actually leaned on — not the
        whole retrieved pool. Uncited retrieval hits still live in
        `report.retrieval_hits`. When claims cite nothing we return empty in
        safe_mode (nothing was grounded, so "0 条证据" is the honest answer) but
        keep the full pool in decisive modes, where an empty card would hide the
        evidence a supported/refuted verdict must be standing on."""
        cited: list[EvidenceItem] = []
        seen: set[str] = set()
        for claim in claim_results:
            for item in claim.evidence:
                if item.url in seen:
                    continue
                seen.add(item.url)
                cited.append(item)
        if cited:
            return cited
        if mode == "safe_mode":
            return []
        return fallback

    def _backfill_claim_probabilities(self, claim_results: list[ClaimResult]) -> list[ClaimResult]:
        """Ensure every claim carries a truth_probability + basis.

        The fast (zero-LLM) path never sets these, so we derive a coarse number
        from the existing verdict/confidence. The deep path's LLM already fills
        them; we only backfill the ones it left empty. Runs in both modes, so the
        off+mock parity (legacy vs agent orchestrator) stays byte-identical."""
        updated: list[ClaimResult] = []
        for claim in claim_results:
            if claim.truth_probability is not None:
                updated.append(claim)
                continue
            probability, basis = coarse_truth_probability(
                claim.verdict,
                claim.confidence,
                has_evidence=bool(claim.evidence),
            )
            updated.append(
                claim.model_copy(update={"truth_probability": probability, "probability_basis": basis})
            )
        return updated

    def _select_mode(
        self,
        *,
        event: NormalizedEvent,
        claim_results: list[ClaimResult],
        timeline: list[TimelineNode],
        evidence_grade: str,
        provenance: ReportProvenance,
    ) -> str:
        decisive_count = sum(1 for item in claim_results if item.verdict in {"supported", "refuted", "conflicting"})
        if event.input_type == "question_only" and decisive_count == 0:
            return "safe_mode"
        if decisive_count == 0 and (event.fallback_used or provenance.evidence_source == "none"):
            return "safe_mode"
        if (
            event.input_type != "question_only"
            and
            evidence_grade in {"A", "S"}
            and decisive_count >= 2
            and len(timeline) >= 2
            and provenance.timeline_source == "retrieval"
            and not event.fallback_used
        ):
            return "complete_mode"
        if decisive_count == 0:
            return "safe_mode"
        return "partial_mode"

    def _compose_sections(
        self,
        *,
        mode: str,
        event: NormalizedEvent,
        original_input: str,
        claim_results: list[ClaimResult],
        timeline: list[TimelineNode],
        evidence: list[EvidenceItem],
        provenance: ReportProvenance,
    ) -> tuple[str, list[str]]:
        strong_claims = [item for item in claim_results if item.verdict in {"supported", "refuted", "conflicting"}]
        supported_claims = [item for item in claim_results if item.verdict == "supported"]
        refuted_claims = [item for item in claim_results if item.verdict == "refuted"]
        insufficient_claims = [item for item in claim_results if item.verdict == "insufficient"]
        conflicting_claims = [item for item in claim_results if item.verdict == "conflicting"]
        # A supported claim whose predicate DENIES the rumor ("…辟谣/否认/不实")
        # is evidence the rumor is false, so it must never count as confirming the
        # rumor's core. Split it out and weigh it against the rumor, like a
        # refutation — otherwise a lone supported 「…辟谣」 reads as 基本属实.
        debunk_claims = [item for item in supported_claims if _claim_is_debunking(item.claim)]
        supported_core_claims = [item for item in supported_claims if item not in debunk_claims]
        against_rumor_claims = refuted_claims + debunk_claims
        trend_question = is_broad_trend_question(original_input)
        primary = primary_fact_claim(original_input, claim_results)

        if primary and primary.verdict == "insufficient" and not trend_question and (event.input_type == "question_only" or len(original_input.strip()) <= 60):
            summary = f"关于“{primary.claim.rstrip('。')}”，当前缺少直接证据，尚未核实；其他已核实的背景事实不能代替这条主张。"
            if debunk_claims:
                summary += " 相关传闻已有辟谣或否认报道，仍需核对回应针对的具体说法。"
        elif trend_question and supported_core_claims:
            summary = supported_trend_summary(original_input) or "当前公开来源更倾向于：最近确实有相关消息，但它不是单一事件。"
        elif trend_question and mode == "safe_mode":
            summary = safe_trend_summary(original_input) or "这更像一个范围问题，当前还不能直接下确定性结论。"
        elif supported_core_claims and against_rumor_claims:
            if len(against_rumor_claims) >= len(supported_core_claims):
                summary = "这句话的核心断言被公开来源否定，但其中部分背景事实确有依据，整体属于夸大失实。"
            else:
                summary = "这句话里同时有能被公开来源支持和被反驳的部分，当前更应按“真假混杂、部分被加料”来理解。"
        elif debunk_claims and not supported_core_claims and not refuted_claims:
            summary = "公开来源显示，相关说法已被官方辟谣或否认，当前更可能不属实。"
        elif supported_core_claims and insufficient_claims and mode != "complete_mode":
            summary = "核心事件大体能对上，但句子里的部分追加细节仍缺公开证据，不能整句一起判真。"
        elif refuted_claims and insufficient_claims and mode != "complete_mode":
            summary = "主说法里有站不住的部分，但也可能混入了相近真实信息或二次加工细节，不能简单整句判假。"
        elif mode == "complete_mode":
            headline = (strong_claims[0].claim if strong_claims else event.summary).rstrip("。")
            summary = "已形成相对完整的公开证据链，当前更倾向于：" + headline + "。"
        elif mode == "partial_mode":
            summary = "已拿到部分公开证据，但链路仍不完整；当前不能给出完整定论，只给出边界化结论。"
        else:
            summary = "当前证据仍不足，系统保持 safe mode，只展示核查边界与原始检索命中。"

        risks: list[str] = []
        if conflicting_claims:
            risks.append("\u516c\u5f00\u6765\u6e90\u4e4b\u95f4\u4ecd\u6709\u51b2\u7a81\uff0c\u4e0d\u80fd\u76f4\u63a5\u4e0b\u5355\u4e00\u7ed3\u8bba\u3002")
        if provenance.source_type == "backend_mock":
            risks.append("\u5f53\u524d\u7ed3\u679c\u6765\u81ea mock \u6570\u636e\u6216 mock \u56de\u9000\u8def\u5f84\uff0c\u4e0d\u80fd\u5f53\u4f5c\u771f\u5b9e\u8054\u7f51\u6838\u67e5\u7ed3\u8bba\u3002")
        if event.fallback_used:
            risks.append(self._fallback_risk_message(event))
        if any(reason in RETRIEVAL_FALLBACK_REASONS for reason in provenance.fallback_reasons):
            risks.append("\u771f\u5b9e\u68c0\u7d22\u94fe\u8def\u672c\u6b21\u672a\u7a33\u5b9a\u547d\u4e2d\uff0c\u9875\u9762\u4f1a\u4fdd\u7559\u539f\u59cb\u68c0\u7d22\u547d\u4e2d\u4f9b\u4eba\u5de5\u590d\u6838\u3002")
        if provenance.timeline_source == "input_seed":
            risks.append("\u65f6\u95f4\u7ebf\u4ecd\u542b\u8f93\u5165\u4fa7\u79cd\u5b50\u4fe1\u606f\uff0c\u5c1a\u672a\u5b8c\u5168\u7531\u68c0\u7d22\u8bc1\u636e\u95ed\u73af\u652f\u6491\u3002")
        if not evidence:
            risks.append("\u5f53\u524d\u8fd8\u6ca1\u6709\u8fdb\u5165\u8bc1\u636e\u94fe\u7684\u7a33\u5b9a\u6765\u6e90\u3002")
        if mode == "safe_mode":
            risks.append("\u5f53\u524d\u9875\u9762\u53ea\u9002\u5408\u63d0\u793a\u6838\u67e5\u70b9\uff0c\u4e0d\u5e94\u88ab\u5f53\u4f5c\u786e\u5b9a\u6027\u7ed3\u8bba\u3002")
            risks.append(trend_follow_up_hint(original_input) or "\u5efa\u8bae\u8865\u5145\u59d3\u540d\u3001\u94fe\u63a5\u3001\u539f\u6587\u6216\u65f6\u95f4\u70b9\u540e\u518d\u8bd5\u3002")
        if not timeline:
            risks.append("\u65f6\u95f4\u7ebf\u672a\u5efa\u7acb\u6210\u529f\uff0c\u5f53\u524d\u7ed3\u679c\u4e0d\u4ee3\u8868\u5b8c\u6574\u4f20\u64ad\u94fe\u3002")

        return summary, list(dict.fromkeys(risks))

    def _build_investigation(
        self,
        *,
        mode: str,
        event: NormalizedEvent,
        public_event: Event,
        original_input: str,
        claim_results: list[ClaimResult],
        timeline: list[TimelineNode],
        evidence: list[EvidenceItem],
        retrieval_hits: list[EvidenceItem],
        final_summary: str,
        provenance: ReportProvenance,
        possibilities_override: list[PossibilityItem] | None = None,
    ) -> Investigation:
        reframed_question = self._derive_reframed_question(
            original_input=original_input,
            public_event=public_event,
            claim_results=claim_results,
        )
        thinking_process = self._build_thinking_process(
            original_input=original_input,
            reframed_question=reframed_question,
            claim_results=claim_results,
            timeline=timeline,
            evidence=evidence,
            retrieval_hits=retrieval_hits,
            provenance=provenance,
        )
        primary = primary_fact_claim(original_input, claim_results)
        unproven_rumor = (
            primary is not None and primary.verdict == "insufficient"
            and not is_broad_trend_question(original_input)
            and len(original_input.strip()) <= 60
        )
        possibilities = (
            self._build_possibilities(
                mode=mode,
                original_input=original_input,
                public_event=public_event,
                claim_results=claim_results,
                evidence=evidence,
                retrieval_hits=retrieval_hits,
                provenance=provenance,
            )
            if unproven_rumor or not possibilities_override else possibilities_override
        )
        final_conclusion = self._build_investigation_conclusion(
            mode=mode,
            original_input=original_input,
            public_event=public_event,
            claim_results=claim_results,
            timeline=timeline,
            evidence=evidence,
            retrieval_hits=retrieval_hits,
            provenance=provenance,
            final_summary=final_summary,
        )
        return Investigation(
            question=original_input.strip() or public_event.summary,
            reframed_question=reframed_question,
            thinking_process=thinking_process,
            possibilities=possibilities,
            final_conclusion=final_conclusion,
        )

    def _derive_reframed_question(
        self,
        *,
        original_input: str,
        public_event: Event,
        claim_results: list[ClaimResult],
    ) -> str:
        trend_claim = rewrite_broad_trend_question_as_claim(original_input)
        if trend_claim:
            return trend_claim.rstrip("。")
        primary = primary_fact_claim(original_input, claim_results)
        if primary and primary.verdict == "insufficient" and len(original_input.strip()) <= 60 and any(item.verdict == "supported" for item in claim_results):
            return primary.claim.rstrip("。")
        decisive = next((item.claim.rstrip("。") for item in claim_results if item.verdict in {"supported", "refuted", "conflicting"}), None)
        if decisive:
            return decisive
        if public_event.summary:
            return public_event.summary.rstrip("。")
        if public_event.title:
            return public_event.title.rstrip("。")
        return original_input.strip().rstrip("？?")

    def _build_thinking_process(
        self,
        *,
        original_input: str,
        reframed_question: str,
        claim_results: list[ClaimResult],
        timeline: list[TimelineNode],
        evidence: list[EvidenceItem],
        retrieval_hits: list[EvidenceItem],
        provenance: ReportProvenance,
    ) -> list[InvestigationStep]:
        fact_count = sum(1 for item in claim_results if item.claim_type == "fact")
        opinion_count = sum(1 for item in claim_results if item.claim_type == "opinion")
        prediction_count = sum(1 for item in claim_results if item.claim_type == "prediction")
        unverifiable_count = sum(1 for item in claim_results if item.claim_type == "unverifiable")
        supported_count = sum(1 for item in claim_results if item.verdict == "supported")
        refuted_count = sum(1 for item in claim_results if item.verdict == "refuted")
        conflicting_count = sum(1 for item in claim_results if item.verdict == "conflicting")
        insufficient_count = sum(1 for item in claim_results if item.verdict == "insufficient")
        high_trust_hit_count = sum(1 for item in retrieval_hits if item.source_tier in {"S", "A"})
        trend_question = is_broad_trend_question(original_input)

        if trend_question:
            event_lock_detail = "这类提问更像范围型问题，不适合强行锁成单一事件；系统会保留多条检索命中，判断“最近是否真的出现了这类消息”。"
        elif provenance.event_source == "retrieval_resolved":
            event_lock_detail = "第一轮检索已经锁定到较匹配的候选事件，后续 claim 和证据判断会围绕这个更具体的对象继续展开。"
        elif retrieval_hits:
            event_lock_detail = (
                f"当前检索命中了 {len(retrieval_hits)} 条相关结果，其中 {high_trust_hit_count} 条来自高可信来源；"
                "但原句里的锚点还不够强，系统不会直接把这些结果视为同一事件。"
            )
        else:
            event_lock_detail = "当前还没有拿到稳定的相关结果，系统只能先把它当成一条待核查传闻，而不是既成事实。"

        if timeline:
            timeline_detail = (
                f"传播链目前还原出 {len(timeline)} 个关键节点，"
                f"最早节点是“{timeline[0].title}”，最新节点是“{timeline[-1].title}”。"
            )
        else:
            timeline_detail = "传播链还没能形成稳定时间线，这意味着系统还不能回答它是从哪开始发酵、又在什么时候被回应或纠偏。"

        return [
            InvestigationStep(
                title="先把口语问题收束成可核查对象",
                detail=(
                    f"原始输入是“{original_input.strip()}”，系统先把它收束成更适合核查的命题：{reframed_question}。"
                    if not trend_question
                    else f"原始输入是“{original_input.strip()}”，系统先识别出这不是单一事件问句，而是范围型提问；因此会改成“{reframed_question}”这类更适合检索的判断。"
                ),
            ),
            InvestigationStep(
                title="再判断能不能锁定到具体事件",
                detail=event_lock_detail,
            ),
            InvestigationStep(
                title="把内容拆成事实、观点和待核查点",
                detail=(
                    f"当前共拆出 {len(claim_results)} 条 claim，其中事实 {fact_count} 条、观点 {opinion_count} 条、"
                    f"预测 {prediction_count} 条、公开资料难直接核验 {unverifiable_count} 条；"
                    f"对应 verdict 为支持 {supported_count} 条、反驳 {refuted_count} 条、冲突 {conflicting_count} 条、"
                    f"待定 {insufficient_count} 条。"
                ),
            ),
            InvestigationStep(
                title="最后看传播链有没有闭环",
                detail=timeline_detail if evidence else f"{timeline_detail} 当前进入证据链的稳定来源仍然不足，不能把一句话直接判成真或假。",
            ),
        ]

    def _build_possibilities(
        self,
        *,
        mode: str,
        original_input: str,
        public_event: Event,
        claim_results: list[ClaimResult],
        evidence: list[EvidenceItem],
        retrieval_hits: list[EvidenceItem],
        provenance: ReportProvenance,
    ) -> list[PossibilityItem]:
        possibilities: list[PossibilityItem] = []
        seen: set[str] = set()
        refuted = next((item for item in claim_results if item.verdict == "refuted"), None)
        supported = next((item for item in claim_results if item.verdict == "supported"), None)
        conflicting = next((item for item in claim_results if item.verdict == "conflicting"), None)
        high_trust_hit_count = sum(1 for item in retrieval_hits if item.source_tier in {"S", "A"})
        trend_question = is_broad_trend_question(original_input)
        primary = primary_fact_claim(original_input, claim_results)

        def push(scenario: str, likelihood: str, summary: str) -> None:
            if scenario in seen or len(possibilities) >= 4:
                return
            seen.add(scenario)
            possibilities.append(
                PossibilityItem(
                    scenario=scenario,
                    likelihood=self._normalize_confidence(likelihood),
                    summary=summary,
                )
            )

        if trend_question and supported is not None:
            push(
                "最近确实有多起相关消息，但不是同一家公司同一事件",
                supported.confidence,
                "当前检索命中里已经能看到多条相关公开报道，因此可以回答“最近确实有”，但不能把它讲成单一事件。",
            )
        if refuted is not None:
            push(
                "这句话对应的主说法不成立，或已经被回应/辟谣",
                refuted.confidence,
                f"当前最强的反向线索是“{refuted.claim}”，备注为：{refuted.notes}",
            )
        if supported is not None and not trend_question and (
            primary is None or primary.verdict != "insufficient" or len(original_input.strip()) > 60
        ):
            push(
                "相关事件大体存在，但原话可能把细节说满了",
                supported.confidence,
                f"当前能被公开来源支撑的是“{supported.claim}”，但仍需要核对人物、时间点和上下文。",
            )
        if conflicting is not None:
            push(
                "公开来源仍在打架，不能只信单一版本",
                conflicting.confidence,
                f"系统已经识别到冲突 claim：“{conflicting.claim}”；当前更适合保留争议，而不是强判真假。",
            )
        if trend_question and not retrieval_hits:
            push(
                "这更像一个范围问题，当前还缺公司名、行业或时间锚点",
                "medium",
                "像“最近是不是有裁员”这类问题不是单一事件；如果检索没有稳定命中，就需要先把范围收窄。",
            )
        elif retrieval_hits and provenance.event_source != "retrieval_resolved" and not trend_question:
            push(
                "可能存在多个相似事件，原问题还没给出足够锚点来锁定同一人同一事",
                "medium" if high_trust_hit_count else "low",
                f"当前能看到的相似命中里，最新一条是“{retrieval_hits[0].title}”，但系统还不能证明原句说的就是它。",
            )
        if any(marker in original_input for marker in SERIOUS_HARM_MARKERS):
            push(
                "可能确有生病或送医事件，但传播里把病情夸大成了死亡",
                "medium" if retrieval_hits else "low",
                "涉及伤病、抢救和死亡的传闻，最常见的失真就是把“住院/病危/脑出血”直接改写成“已经去世”。",
            )
        if mode == "safe_mode" or not evidence:
            push(
                "也可能是旧闻回流、张冠李戴，或经过二次加工后的传闻",
                "medium" if retrieval_hits else "low",
                "在缺姓名、链接、原帖和明确时间点时，旧新闻、评论截图和转述很容易被重新拼成一条新传闻。",
            )
        if not retrieval_hits:
            push(
                "目前公开检索还对不上稳定事实锚点，这句话暂时只能当线索不能当结论",
                "medium",
                "当前输入过于泛化，缺少姓名、平台账号、原始链接或精确时间，系统还不能稳定定位到具体事件。",
            )

        return possibilities

    def _build_investigation_conclusion(
        self,
        *,
        mode: str,
        original_input: str,
        public_event: Event,
        claim_results: list[ClaimResult],
        timeline: list[TimelineNode],
        evidence: list[EvidenceItem],
        retrieval_hits: list[EvidenceItem],
        provenance: ReportProvenance,
        final_summary: str,
    ) -> str:
        refuted = next((item for item in claim_results if item.verdict == "refuted"), None)
        supported = next((item for item in claim_results if item.verdict == "supported"), None)
        conflicting = next((item for item in claim_results if item.verdict == "conflicting"), None)
        trend_question = is_broad_trend_question(original_input)
        primary = primary_fact_claim(original_input, claim_results)

        if (
            primary and primary.verdict == "insufficient" and not trend_question
            and len(original_input.strip()) <= 60 and supported is not None
        ):
            conclusion = f"关于“{primary.claim.rstrip('。')}”，目前仍缺少直接证据，不能根据其他背景事实认定它属实。"
        elif trend_question and supported is not None:
            conclusion = supported_trend_summary(original_input) or "当前更倾向于：最近确实有相关消息，但它不是单一事件。"
        elif trend_question and mode == "safe_mode":
            conclusion = safe_trend_summary(original_input) or "当前还不能直接下结论，这更像一个范围型问题。"
        elif refuted is not None:
            conclusion = "当前更倾向于：这句话对应的核心说法不成立，或至少已经被公开回应明显削弱。"
        elif supported is not None:
            conclusion = "当前更倾向于：相关事件大体存在，但原句仍可能省略了限定条件或夸大了细节。"
        elif conflicting is not None:
            conclusion = "当前结论只能停在冲突态：公开来源没有收敛到单一版本，不能直接判真或判假。"
        elif retrieval_hits and provenance.event_source != "retrieval_resolved":
            conclusion = "当前更合理的结论是：系统找到了相似事件，但还不能证明原句说的就是其中哪一个。"
        else:
            conclusion = "当前不能判定真假。这更像一条缺关键锚点的传闻线索，现阶段只能列出可能情况，不能下确定性结论。"

        if not timeline:
            conclusion += " 传播链也还没有完全还原。"
        if not evidence:
            follow_up_hint = trend_follow_up_hint(original_input)
            conclusion += (
                f" 公开证据链仍然偏弱，{follow_up_hint}"
                if follow_up_hint
                else " 公开证据链仍然偏弱，最好补充姓名、原帖链接、原文或明确时间点。"
            )
        elif mode != "complete_mode":
            conclusion += " 虽然已经有部分证据，但还不足以把边界完全抹掉。"
        if public_event.title and public_event.title != "待核事件":
            conclusion += f" 当前最接近的事件锚点是“{public_event.title}”。"
        return conclusion

    def _build_score_computation(
        self,
        *,
        mode: str,
        input_type: str,
        original_input: str,
        claim_results: list[ClaimResult],
        timeline: list[TimelineNode],
        evidence: list[EvidenceItem],
        retrieval_hits: list[EvidenceItem],
    ) -> ScoreComputation:
        cited_evidence = self._cited_sources(claim_results, fallback=evidence, mode=mode)
        independent_source_count = self._estimate_independent_source_count(cited_evidence)
        timeline_confidence = self._estimate_timeline_confidence(
            timeline=timeline,
            retrieval_hits=retrieval_hits,
            independent_source_count=independent_source_count,
        )
        if mode == "safe_mode" or not evidence:
            return ScoreComputation(
                overall_score=None if mode == "safe_mode" else 30.0,
                label=None if mode == "safe_mode" else "insufficient_evidence",
                breakdown=None,
                claim_contributions=None,
                timeline_confidence=timeline_confidence,
                independent_source_count=independent_source_count,
            )

        claim_contributions = self._build_claim_contributions(claim_results)
        claim_score = self._compute_claim_score(claim_results, claim_contributions)
        source_quality_score = self._compute_source_quality_score(
            evidence=cited_evidence,
            retrieval_hits=[],
            independent_source_count=independent_source_count,
        )
        cross_source_agreement_score = self._compute_cross_source_agreement_score(
            claim_results=claim_results,
            evidence=cited_evidence,
            independent_source_count=independent_source_count,
        )
        timeline_score = float(timeline_confidence or 0.0)
        overall_score = round(
            claim_score * 0.5
            + source_quality_score * 0.2
            + cross_source_agreement_score * 0.2
            + timeline_score * 0.1,
            1,
        )
        label = self._derive_credibility_label(
            overall_score=overall_score,
            claim_results=claim_results,
            evidence=cited_evidence,
        )
        primary = primary_fact_claim(original_input, claim_results)
        if (
            primary and primary.verdict == "insufficient"
            and (input_type == "question_only" or len(original_input.strip()) <= 60)
            and not is_broad_trend_question(original_input)
        ):
            label = "insufficient_evidence"
        overall_score = self._cap_score_for_label(overall_score, label)
        limiting_factors = self._build_limiting_factors(
            claim_results=claim_results,
            evidence=cited_evidence,
            independent_source_count=independent_source_count,
            timeline_confidence=timeline_confidence,
        )
        breakdown = ScoreBreakdown(
            claim_score=claim_score,
            source_quality_score=source_quality_score,
            cross_source_agreement_score=cross_source_agreement_score,
            timeline_score=timeline_score,
            summary=self._build_score_summary(
                label=label,
                claim_results=claim_results,
                independent_source_count=independent_source_count,
                timeline_confidence=timeline_confidence,
                limiting_factors=limiting_factors,
            ),
            limiting_factors=limiting_factors,
        )
        return ScoreComputation(
            overall_score=overall_score,
            label=label,
            breakdown=breakdown,
            claim_contributions=claim_contributions,
            timeline_confidence=timeline_confidence,
            independent_source_count=independent_source_count,
        )

    def _build_claim_contributions(self, claim_results: list[ClaimResult]) -> list[ClaimContribution]:
        contributions: list[ClaimContribution] = []
        for item in claim_results:
            contribution_label = self._contribution_label_for_result(item)
            contribution_score = self._contribution_score_for_result(item)
            contributions.append(
                ClaimContribution(
                    claim=item.claim,
                    claim_type=item.claim_type,
                    verdict=item.verdict,
                    contribution_label=contribution_label,
                    contribution_score=contribution_score,
                    reason=self._claim_contribution_reason(
                        claim_result=item,
                        contribution_label=contribution_label,
                        contribution_score=contribution_score,
                    ),
                )
            )
        return contributions

    def _compute_claim_score(
        self,
        claim_results: list[ClaimResult],
        claim_contributions: list[ClaimContribution],
    ) -> float:
        fact_results = [item for item in claim_results if item.claim_type == "fact"]
        if not fact_results:
            return 35.0
        per_claim_scores = [
            max(0.0, min(100.0, 50.0 + contribution.contribution_score))
            for contribution in claim_contributions
            if contribution.claim_type == "fact"
        ]
        if not per_claim_scores:
            return 35.0
        insufficient_ratio = sum(1 for item in fact_results if item.verdict == "insufficient") / len(fact_results)
        claim_score = sum(per_claim_scores) / len(per_claim_scores)
        claim_score -= insufficient_ratio * 12.0
        return round(max(0.0, min(100.0, claim_score)), 1)

    def _compute_source_quality_score(
        self,
        *,
        evidence: list[EvidenceItem],
        retrieval_hits: list[EvidenceItem],
        independent_source_count: int,
    ) -> float:
        source_pool = retrieval_hits or evidence
        if not source_pool:
            return 0.0
        tier_scores = [SOURCE_TIER_SCORES.get(item.source_tier, 30.0) for item in source_pool[:4]]
        score = sum(tier_scores) / len(tier_scores)
        score += min(12.0, independent_source_count * 4.0)
        if any(self._is_official_like_source(item.source_name) for item in source_pool):
            score += 6.0
        if not any(item.source_tier in HIGH_TRUST_TIERS for item in source_pool):
            score -= 10.0
        return round(max(0.0, min(100.0, score)), 1)

    def _compute_cross_source_agreement_score(
        self,
        *,
        claim_results: list[ClaimResult],
        evidence: list[EvidenceItem],
        independent_source_count: int,
    ) -> float:
        fact_results = [item for item in claim_results if item.claim_type == "fact"]
        if not fact_results:
            return 30.0
        supported_count = sum(1 for item in fact_results if item.verdict == "supported")
        refuted_count = sum(1 for item in fact_results if item.verdict == "refuted")
        conflicting_count = sum(1 for item in fact_results if item.verdict == "conflicting")
        insufficient_count = sum(1 for item in fact_results if item.verdict == "insufficient")
        score = 55.0
        if supported_count and not refuted_count and not conflicting_count:
            score += 15.0
        if refuted_count and not supported_count and not conflicting_count:
            score += 15.0
        if supported_count and refuted_count:
            score -= 18.0
        if conflicting_count:
            score -= 20.0
        if insufficient_count >= max(1, len(fact_results) // 2):
            score -= 12.0
        if independent_source_count >= 2:
            score += 10.0
        if any(item.source_tier in HIGH_TRUST_TIERS for item in evidence):
            score += 8.0
        if independent_source_count <= 1 and len(evidence) >= 2:
            score -= 8.0
        return round(max(0.0, min(100.0, score)), 1)

    def _estimate_timeline_confidence(
        self,
        *,
        timeline: list[TimelineNode],
        retrieval_hits: list[EvidenceItem],
        independent_source_count: int,
    ) -> float | None:
        if not timeline and not retrieval_hits:
            return None
        completeness = self._timeline_completeness(timeline)
        high_trust_hit_count = sum(1 for item in retrieval_hits if item.source_tier in HIGH_TRUST_TIERS)
        score = completeness * 0.45
        score += min(25.0, independent_source_count * 7.0)
        score += min(20.0, high_trust_hit_count * 6.0)
        score += min(10.0, len(timeline) * 2.0)
        if any(self._is_official_like_source(item.source_name) for item in retrieval_hits):
            score += 8.0
        if any(self._timeline_has_response_signal(node) for node in timeline):
            score += 6.0
        if any(node.node_type == "peak" for node in timeline):
            score += 4.0
        if independent_source_count <= 1 and len(retrieval_hits) >= 3:
            score -= 18.0
        if high_trust_hit_count == 0 and not any(
            self._is_official_like_source(item.source_name) or self._looks_like_mainstream_source(item.source_name)
            for item in retrieval_hits
        ):
            score -= 12.0
        if not timeline:
            score = min(score, 35.0)
        return round(max(0.0, min(100.0, score)), 1)

    def _timeline_completeness(self, timeline: list[TimelineNode]) -> float:
        score = 0.0
        seen_node_types = set()
        for node in timeline:
            if node.node_type in seen_node_types:
                continue
            seen_node_types.add(node.node_type)
            score += TIMELINE_COMPLETENESS_WEIGHTS.get(node.node_type, 0)
        return min(score, 100.0)

    def _estimate_independent_source_count(self, source_pool: list[EvidenceItem]) -> int:
        keys = {self._source_key(item) for item in source_pool if self._source_key(item)}
        return len(keys)

    def _source_key(self, item: EvidenceItem) -> str:
        # Use the same registered-domain normalizer as RetrievalBundle so
        # m.163.com / news.163.com / www.163.com collapse into one source.
        # Falling back to www.-stripping alone (the previous behavior) inflated
        # cross-source consistency because subdomain-only duplicates of a
        # single outlet were counted as independent.
        return build_independence_key(item.url, item.source_name)

    def _derive_credibility_label(
        self,
        *,
        overall_score: float,
        claim_results: list[ClaimResult],
        evidence: list[EvidenceItem],
    ) -> str:
        fact_results = [item for item in claim_results if item.claim_type == "fact"]
        # A supported debunking claim ("…辟谣/否认/不实") denies the rumor, so it
        # counts AGAINST the rumor — not as a supporting fact. Otherwise a lone
        # supported 「…辟谣」 yields supported_count=1, refuted_count=0 and the
        # rumor scores as credible when the evidence in fact debunks it.
        supported_count = sum(
            1 for item in fact_results if item.verdict == "supported" and not _claim_is_debunking(item.claim)
        )
        debunk_count = sum(
            1 for item in fact_results if item.verdict == "supported" and _claim_is_debunking(item.claim)
        )
        refuted_count = sum(1 for item in fact_results if item.verdict == "refuted") + debunk_count
        conflicting_count = sum(1 for item in fact_results if item.verdict == "conflicting")
        decisive_count = sum(1 for item in fact_results if item.verdict in DECISIVE_VERDICTS)
        high_trust_count = sum(1 for item in evidence if item.source_tier in HIGH_TRUST_TIERS)
        if supported_count and refuted_count:
            return "mixed"
        if conflicting_count:
            return "mixed"
        if decisive_count == 0 or high_trust_count == 0:
            return "insufficient_evidence"
        # Only debunking evidence is decisive (no confirming support): the rumor
        # is contradicted, not confirmed — surface it as low credibility.
        if refuted_count and not supported_count:
            return "low_credibility"
        if overall_score >= 75.0:
            return "high_credibility"
        if overall_score >= 55.0:
            return "medium_credibility"
        return "low_credibility"

    def _cap_score_for_label(self, overall_score: float, label: str) -> float:
        if label == "insufficient_evidence":
            return round(min(overall_score, 49.0), 1)
        if label == "mixed":
            return round(min(max(overall_score, 45.0), 69.0), 1)
        if label == "low_credibility":
            return round(min(overall_score, 54.0), 1)
        if label == "medium_credibility":
            return round(min(max(overall_score, 55.0), 74.0), 1)
        if label == "high_credibility":
            return round(max(overall_score, 75.0), 1)
        return round(overall_score, 1)

    def _build_limiting_factors(
        self,
        *,
        claim_results: list[ClaimResult],
        evidence: list[EvidenceItem],
        independent_source_count: int,
        timeline_confidence: float | None,
    ) -> list[str]:
        fact_results = [item for item in claim_results if item.claim_type == "fact"]
        supported_count = sum(1 for item in fact_results if item.verdict == "supported")
        refuted_count = sum(1 for item in fact_results if item.verdict == "refuted")
        conflicting_count = sum(1 for item in fact_results if item.verdict == "conflicting")
        insufficient_count = sum(1 for item in fact_results if item.verdict == "insufficient")
        limiting_factors: list[str] = []
        if not any(item.source_tier in HIGH_TRUST_TIERS for item in evidence):
            limiting_factors.append("当前缺少 S/A 级来源，公开证据仍偏弱。")
        if supported_count and refuted_count:
            limiting_factors.append("同一输入中同时存在被支持和被反驳的 claim，整条新闻呈现真假混杂。")
        if conflicting_count:
            limiting_factors.append("至少一条 claim 仍处于冲突态，来源版本没有完全收敛。")
        if fact_results and insufficient_count >= max(1, len(fact_results) // 2):
            limiting_factors.append("多数 fact claim 仍停留在 insufficient，结论边界不能收得太满。")
        if independent_source_count <= 1:
            limiting_factors.append("独立来源数量仍偏少，容易受单一转述链影响。")
        if timeline_confidence is None or timeline_confidence < 60.0:
            limiting_factors.append("传播链闭环度仍不够高，时间线分项需要保守解释。")
        return limiting_factors

    def _build_score_summary(
        self,
        *,
        label: str,
        claim_results: list[ClaimResult],
        independent_source_count: int,
        timeline_confidence: float | None,
        limiting_factors: list[str],
    ) -> str:
        supported_count = sum(1 for item in claim_results if item.verdict == "supported")
        refuted_count = sum(1 for item in claim_results if item.verdict == "refuted")
        conflicting_count = sum(1 for item in claim_results if item.verdict == "conflicting")
        if label == "high_credibility":
            lead = "claim 层与公开来源整体收敛，当前更接近高可信结果"
        elif label == "medium_credibility":
            lead = "claim 层已有较稳定主判断，但仍保留部分边界"
        elif label == "low_credibility":
            lead = "主说法被高可信来源削弱，整条新闻可信度偏低"
        elif label == "mixed":
            lead = "claim 层同时出现可支持和可反驳的部分，整体按真假混杂处理"
        else:
            lead = "当前证据仍不足以把总分解释成确定性结论"
        detail = (
            f"支持 {supported_count} 条、反驳 {refuted_count} 条、冲突 {conflicting_count} 条；"
            f"独立来源 {independent_source_count} 个"
        )
        if timeline_confidence is not None:
            detail += f"，时间线置信度 {timeline_confidence:.0f}"
        else:
            detail += "，时间线仍未形成稳定闭环"
        if limiting_factors:
            detail += "；主要不确定性：" + "；".join(factor.rstrip("。") for factor in limiting_factors[:2])
        return lead + "；" + detail + "。"

    def _contribution_label_for_result(self, claim_result: ClaimResult) -> str:
        if claim_result.verdict == "supported":
            return "supports"
        if claim_result.verdict == "refuted":
            return "weakens"
        if claim_result.verdict == "conflicting":
            return "mixed"
        return "neutral"

    def _contribution_score_for_result(self, claim_result: ClaimResult) -> float:
        confidence_scalar = self._confidence_scalar(claim_result.confidence)
        if claim_result.verdict == "supported":
            return round(12.0 + confidence_scalar * 23.0, 1)
        if claim_result.verdict == "refuted":
            return round(-(12.0 + confidence_scalar * 28.0), 1)
        if claim_result.verdict == "conflicting":
            return round(-(4.0 + confidence_scalar * 8.0), 1)
        return 0.0

    def _claim_contribution_reason(
        self,
        *,
        claim_result: ClaimResult,
        contribution_label: str,
        contribution_score: float,
    ) -> str:
        evidence_count = len(claim_result.evidence)
        highest_tier = self._highest_tier(claim_result.evidence)
        evidence_detail = (
            f"当前关联 {evidence_count} 条证据，最高来源等级 {highest_tier}。"
            if evidence_count
            else "当前没有附着到稳定证据。"
        )
        if contribution_label == "supports":
            return f"{claim_result.notes} {evidence_detail} 这条 claim 会抬高整条新闻可信度。"
        if contribution_label == "weakens":
            return f"{claim_result.notes} {evidence_detail} 这条 claim 会明显拉低整条新闻可信度。"
        if contribution_label == "mixed":
            return f"{claim_result.notes} {evidence_detail} 这条 claim 仍处于冲突态，说明整条新闻存在真假混杂。"
        if contribution_score == 0:
            return f"{claim_result.notes} {evidence_detail} 当前先不把它当作总分主贡献。"
        return f"{claim_result.notes} {evidence_detail}"

    def _highest_tier(self, evidence: list[EvidenceItem]) -> str:
        if not evidence:
            return "none"
        for tier in ("S", "A", "B", "C"):
            if any(item.source_tier == tier for item in evidence):
                return tier
        return "C"

    def _confidence_scalar(self, value: str | float) -> float:
        if isinstance(value, str):
            if value == "high":
                return 1.0
            if value == "medium":
                return 0.7
            return 0.4
        numeric_value = float(value)
        if numeric_value > 1.0:
            numeric_value = numeric_value / 100.0
        return max(0.0, min(1.0, numeric_value))

    def _timeline_has_response_signal(self, node: TimelineNode) -> bool:
        haystack = f"{node.title} {node.summary} {node.why_selected}".lower()
        return any(marker in haystack for marker in RESPONSE_MARKERS)

    def _is_official_like_source(self, source_name: str) -> bool:
        normalized = source_name.lower()
        return any(marker in normalized for marker in OFFICIAL_SOURCE_MARKERS)

    def _looks_like_mainstream_source(self, source_name: str) -> bool:
        normalized = source_name.lower()
        return any(marker in normalized for marker in MAINSTREAM_SOURCE_MARKERS)

    def _normalize_confidence(self, value: str | float) -> str:
        if isinstance(value, str) and value in {"high", "medium", "low"}:
            return value
        if isinstance(value, (int, float)):
            if value >= 0.75:
                return "high"
            if value >= 0.4:
                return "medium"
        return "low"

    def _fallback_risk_message(self, event: NormalizedEvent) -> str:
        if event.input_type == "url" or event.input_type.startswith("url_"):
            return URL_FALLBACK_RISK_MAP.get(
                event.fallback_reason or "",
                "\u9875\u9762\u6293\u53d6\u94fe\u8def\u53d1\u751f\u56de\u9000\uff0c\u672c\u6b21\u53ea\u80fd\u4fdd\u5b88\u8f93\u51fa\u4e0e\u8fb9\u754c\u5316\u5c55\u793a\u3002",
            )
        return "\u5f53\u524d\u94fe\u8def\u53d1\u751f\u964d\u7ea7\u6216\u56de\u9000\uff0c\u672c\u6b21\u8f93\u51fa\u53ea\u4fdd\u7559\u8fb9\u754c\u5316\u4fe1\u606f\u3002"
