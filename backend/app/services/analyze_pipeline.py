from __future__ import annotations

import logging
import re
from contextlib import nullcontext
from dataclasses import replace

from backend.app.agent.trace import TraceExporter, get_current_trace
from backend.app.core.config import get_settings
from backend.app.models.schemas import AnalyzeRequest, Report, ReportProvenance, RetrievalDiagnostics
from backend.app.services.agent_reasoner import LlmAgentReasoner
from backend.app.services.cache_policy import evidence_cache_policy, requires_fresh_evidence, verdict_cache_fingerprint
from backend.app.services.claim_extractor import ClaimExtractor
from backend.app.services.content_check_builder import ContentCheckBuilder
from backend.app.services.evidence_snapshots import evidence_capture
from backend.app.services.input_normalizer import InputNormalizer
from backend.app.services.model_call_observer import model_observation_run
from backend.app.services.model_health import diff_snapshot, get_model_health_registry
from backend.app.services.page_fetcher import page_fetch_scope, set_page_fetch_cache
from backend.app.services.per_claim_retriever import (
    enrich_retrieval_for_claims,
    needs_focused_retrieval,
    refine_evidence_gaps,
)
from backend.app.services.pipeline_trace_builder import PipelineTraceBuilder
from backend.app.services.progress import (
    StageTimingCollector,
    emit_log,
    emit_stage,
    reset_stage_timing_collector,
    set_stage_timing_collector,
)
from backend.app.services.provider_enricher import ProviderEnricher
from backend.app.services.question_resolver import QuestionResolver
from backend.app.services.report_builder import ReportBuilder
from backend.app.services.retrieval_service import RetrievalService
from backend.app.services.review_scope import select_review_claims
from backend.app.services.run_control import check_run_control
from backend.app.services.supplemental_evidence import (
    annotate_review_report,
    load_supplemental_evidence,
    merge_supplemental_evidence,
    supplemental_evidence_scope,
)
from backend.app.services.supplementary_search import supplementary_search_scope
from backend.app.services.timeline_builder import TimelineBuilder
from backend.app.services.url_fetch_cache import UrlFetchCache
from backend.app.services.verdict_engine import VerdictEngine

logger = logging.getLogger(__name__)


class _SynthesisOutcome:
    """Why agent synthesis produced no result — a skip vs. a genuine failure.

    Carries a human summary + trace detail lines so the pipeline can render an
    honest stage status instead of the old blanket "Agent 没有稳定产出，退回规则
    兜底链路" that fired even in fast mode where the agent never ran.
    """

    __slots__ = ("skipped", "summary", "details")

    def __init__(self, *, skipped: bool, summary: str, details: list[str]) -> None:
        self.skipped = skipped
        self.summary = summary
        self.details = details

    @classmethod
    def skipped_fast_mode(cls) -> _SynthesisOutcome:
        return cls(
            skipped=True,
            summary="快速模式：走规则判定链路，未启用 Agent 综合。",
            details=["mode=fast", "agent_invoked=false"],
        )

    @classmethod
    def skipped_disabled(cls) -> _SynthesisOutcome:
        return cls(
            skipped=True,
            summary="Agent reasoner 未启用（无可用模型配置），走规则判定链路。",
            details=["agent_enabled=false", "agent_invoked=false"],
        )

    @classmethod
    def failed(cls, *, error_type: str | None = None) -> _SynthesisOutcome:
        details: list[str] = []
        if error_type:
            details.append(f"error_type={error_type}")
        # Name any models the health registry rated unhealthy this run — that's
        # the actionable "why" (timeout/empty exhausted a model's retry budget).
        try:
            snapshot = get_model_health_registry().snapshot()
            unhealthy = [m for m, s in snapshot.items() if not s.get("healthy", True)]
            if unhealthy:
                details.append(f"unhealthy_models={','.join(sorted(unhealthy))}")
        except Exception:  # pragma: no cover - observability must never break a run
            pass
        summary = (
            "Agent synthesis 抛错，退回规则判定链路。"
            if error_type
            else "Agent 重试与模型 failover 均未产出可用结论，退回规则判定链路。"
        )
        return cls(skipped=False, summary=summary, details=details)


class AnalyzePipeline:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.input_normalizer = InputNormalizer()
        self.url_fetch_cache = UrlFetchCache(
            cache_root=self.settings.url_fetch_cache_dir,
            ttl_seconds=self.settings.url_fetch_cache_ttl_seconds,
        )
        # Share the URL fetch cache with page_fetcher to avoid duplicate HTTP calls
        set_page_fetch_cache(self.url_fetch_cache)
        self.agent_reasoner = LlmAgentReasoner()
        self.provider_enricher = ProviderEnricher()
        self.retriever = RetrievalService(agent_reasoner=self.agent_reasoner)
        self.question_resolver = QuestionResolver()
        self.claim_extractor = ClaimExtractor()
        self.verdict_engine = VerdictEngine()
        self.timeline_builder = TimelineBuilder()
        self.report_builder = ReportBuilder()
        self.content_check_builder = ContentCheckBuilder()
        self.pipeline_trace_builder = PipelineTraceBuilder()
        self._verdict_cache = None
        self._verdict_cache_built = False

    def analyze(self, request: AnalyzeRequest) -> Report:
        """Keep one trace/run binding across fixed, agent, fallback and cache paths."""
        run_id = self._agent_run_id(request)
        request = request.model_copy(update={"request_context": {**request.request_context, "run_id": run_id}})
        exporter = TraceExporter(run_id, metadata={"path": "analysis"}) if self.settings.agent_trace_enabled else None
        with model_observation_run(run_id), exporter.activate() if exporter else nullcontext():
            try:
                return self._analyze_with_cache(request)
            finally:
                self._export_trace(exporter)

    def _analyze_with_cache(self, request: AnalyzeRequest) -> Report:
        """Cache-wrapped entrypoint. When the verdict cache is enabled and a
        fresh result exists for this input's fingerprint, return it without
        re-running the pipeline. Disabled by default: a rumor's truth status can
        change as news breaks, so live-checking must opt in with a short TTL."""
        cache = self._get_verdict_cache()
        if (cache is None or request.request_context.get("skip_verdict_cache")
                or request.mock_evidence or request.mock_fetch_result is not None
                or request.request_context.get("skip_retrieval_cache") or request.request_context.get("bypass_retrieval_cache")
                or request.request_context.get("supplemental_urls") or requires_fresh_evidence(request.request_context)):
            return self._run_with_failover_summary(request)

        fp = verdict_cache_fingerprint(request, self.settings)
        if fp is None:
            return self._run_with_failover_summary(request)
        cached = cache.get(fp)
        if cached is not None:
            restored = self._report_from_cache(cached)
            if restored is not None:
                emit_log(
                    stage_key="verdict_cache",
                    title="命中裁定缓存",
                    summary=f"相同传闻在 {cached.age_seconds/60:.0f} 分钟前已核查，直接复用结论。",
                    details=[f"fingerprint={fp}", f"verdict={cached.verdict}"],
                )
                return restored

        report = self._run_with_failover_summary(request)
        self._store_verdict(cache, fp, request, report)
        return report

    def _run_with_failover_summary(self, request: AnalyzeRequest) -> Report:
        """Wrap ``_analyze_uncached`` with an in/out registry snapshot diff so the
        trace surfaces the failover activity attributed to this single run —
        the registry itself is process-wide and never resets, so a raw snapshot
        would mix every earlier request's activity into the summary."""
        registry = get_model_health_registry()
        before = registry.snapshot()
        try:
            with (
                evidence_cache_policy(request.request_context),
                evidence_capture() as capture,
                page_fetch_scope(),
                supplemental_evidence_scope(),
                supplementary_search_scope(enabled=RetrievalService.allows_supplementary_reuse(request.request_context)),
            ):
                load_supplemental_evidence(request)
                report = annotate_review_report(request, self._analyze_uncached(request))
                return capture.bind_report(report)
        finally:
            # Observability must never mask the real failure — if snapshot/emit
            # raises (progress callbacks are supplied by the caller and aren't
            # trusted to behave), swallow it here so the original exception from
            # _analyze_uncached (if any) propagates untouched.
            try:
                diffs = diff_snapshot(before, registry.snapshot())
                self._emit_failover_summary(diffs)
            except Exception as exc:
                logger.warning("failover_summary_emit_failed error=%s", str(exc)[:120])

    def _emit_failover_summary(self, diffs: dict) -> None:
        if not diffs:
            return
        # Only surface a summary when something interesting happened this run:
        # a failure was recorded OR a model got evicted. All-success is the
        # steady state and would just be noise in the trace UI.
        interesting = any(d.get("failures", 0) or d.get("evictions", 0) for d in diffs.values())
        if not interesting:
            return
        total_failures = sum(d.get("failures", 0) for d in diffs.values())
        total_evictions = sum(d.get("evictions", 0) for d in diffs.values())
        details = [
            f"{name}: 失败{d.get('failures', 0)} 成功{d.get('successes', 0)} 驱逐{d.get('evictions', 0)}"
            for name, d in sorted(diffs.items())
        ]
        emit_log(
            stage_key="report_build",
            title="模型健康 (本次)",
            summary=(
                f"本次分析共记录 {total_failures} 次模型失败、{total_evictions} 次模型驱逐。"
                if total_evictions
                else f"本次分析共记录 {total_failures} 次模型失败，无模型被驱逐。"
            ),
            details=details,
            level="warning" if total_evictions else "info",
        )

    def _get_verdict_cache(self):
        if not self.settings.agent_verdict_cache_enabled:
            return None
        if not self._verdict_cache_built:
            from backend.app.agent.verdict_cache import DiskVerdictCache
            self._verdict_cache = DiskVerdictCache(
                self.settings.project_root / "data" / "cache" / "verdicts",
                ttl_seconds=self.settings.agent_verdict_cache_ttl_seconds,
            )
            self._verdict_cache_built = True
        return self._verdict_cache

    def _report_from_cache(self, cached) -> Report | None:
        raw = cached.metadata.get("report_json")
        if not raw:
            return None
        try:
            return Report.model_validate_json(raw)
        except Exception as exc:
            logger.warning("verdict_cache_restore_failed error=%s", str(exc)[:120])
            return None

    def _store_verdict(self, cache, fp: str, request: AnalyzeRequest, report: Report) -> None:
        """Persist only decisive results. Caching insufficient/safe-mode reports
        would pin a 'we don't know yet' answer for the whole TTL even as evidence
        arrives — exactly the case where a re-check is most valuable."""
        try:
            if report.mode == "safe_mode":
                return
            verdict = report.overall_credibility_label or report.mode
            import json as _json

            from backend.app.agent.verdict_cache import CachedVerdict
            cache.put(CachedVerdict(
                fingerprint=fp,
                raw_input=request.raw_input,
                verdict=str(verdict),
                confidence="",
                claim_results_json=_json.dumps(
                    [cr.model_dump(mode="json") for cr in report.claim_results],
                    ensure_ascii=False,
                ),
                cached_at=self._now_ts(),
                ttl_seconds=self.settings.agent_verdict_cache_ttl_seconds,
                metadata={"report_json": report.model_dump_json()},
            ))
        except Exception as exc:
            logger.warning("verdict_cache_store_failed error=%s", str(exc)[:120])

    def _now_ts(self) -> float:
        import time
        return time.time()

    def _analyze_uncached(self, request: AnalyzeRequest) -> Report:
        check_run_control()
        if request.request_context.get("force_error"):
            raise RuntimeError("forced_error_for_testing")

        # Install a per-run stage-timing collector so PipelineTraceBuilder can
        # attach started_at/ended_at/duration_ms/offset_ms to each step
        # afterwards. ContextVar isolation keeps concurrent requests separate;
        # emit_stage automatically records into the current collector.
        timing_token = set_stage_timing_collector(StageTimingCollector())
        try:
            return self._analyze_uncached_inner(request)
        finally:
            reset_stage_timing_collector(timing_token)

    def _analyze_uncached_inner(self, request: AnalyzeRequest) -> Report:
        deep_mode = self._is_deep_mode(request)
        self._apply_model_override(request)

        if deep_mode and self.settings.agent_orchestrator_enabled:
            multi_agent = getattr(self.settings, "multi_agent_enabled", False)
            if multi_agent:
                report = self._run_multi_agent(request)
            else:
                report = self._run_agent_orchestrator(request)
            if report is not None:
                return report

        check_run_control()

        emit_stage(
            stage_key="normalize_input",
            title="标准化输入",
            status="running",
            summary="正在识别输入类型并抽取基础事件线索。",
            details=[
                f"input_type={request.input_type or 'auto'}",
                f"input_chars={len(request.raw_input.strip())}",
            ],
        )
        normalized_event = self.input_normalizer.normalize(request)
        emit_stage(
            stage_key="normalize_input",
            title="标准化输入",
            status="completed",
            summary="已整理出初始事件草稿。",
            details=_event_details(normalized_event),
        )

        emit_stage(
            stage_key="retrieval_initial",
            title="首轮检索",
            status="running",
            summary="正在生成 query plan 并拉取第一批公开网页结果。",
            details=[f"provider={self.settings.retrieval_provider}"],
        )
        initial_retrieval_bundle = self.retriever.retrieve_for_event(normalized_event, request_context=request.request_context)
        initial_retrieval_bundle = merge_supplemental_evidence(request, initial_retrieval_bundle)
        retrieval_bundle = initial_retrieval_bundle
        emit_stage(
            stage_key="retrieval_initial",
            title="首轮检索",
            status="completed" if initial_retrieval_bundle.canonical_results else "warning",
            summary="首轮检索已返回结果集。" if initial_retrieval_bundle.canonical_results else "首轮检索没有找到与说法相关的可用证据。",
            details=_retrieval_bundle_details(initial_retrieval_bundle),
        )

        emit_stage(
            stage_key="question_resolution",
            title="问题消歧",
            status="running",
            summary="正在判断这次输入是否能稳定锚定到单一事件。",
            details=[f"question_only={normalized_event.input_type == 'question_only'}"],
        )
        question_resolution = self._resolve_question(event=normalized_event, retrieval_bundle=initial_retrieval_bundle, deep_mode=deep_mode)
        resolved_event = question_resolution.event
        resolution_status = "skipped" if normalized_event.input_type != "question_only" else "completed"
        resolution_summary = "输入不是纯问题，沿用当前事件草稿。" if resolution_status == "skipped" else "问题消歧已完成。"
        emit_stage(
            stage_key="question_resolution",
            title="问题消歧",
            status=resolution_status,
            summary=resolution_summary,
            details=_question_resolution_details(question_resolution),
        )

        follow_up_bundle = None
        follow_up_used = False
        if question_resolution.follow_up_query:
            emit_stage(
                stage_key="retrieval_follow_up",
                title="追加检索",
                status="running",
                summary="已根据候选事件生成 follow-up query，正在补抓更精准的结果。",
                details=[f"follow_up_query={question_resolution.follow_up_query}"],
            )
            follow_up_context = dict(request.request_context)
            follow_up_context["force_retrieval_query"] = question_resolution.follow_up_query
            follow_up_context["retrieval_stage_key"] = "retrieval_follow_up"
            follow_up_bundle = self.retriever.retrieve_for_event(resolved_event, request_context=follow_up_context)
            if follow_up_bundle.canonical_results or follow_up_bundle.matched_case_id:
                retrieval_bundle = follow_up_bundle
                follow_up_used = True
            emit_stage(
                stage_key="retrieval_follow_up",
                title="追加检索",
                status="completed",
                summary="follow-up 检索已结束。",
                details=_retrieval_bundle_details(follow_up_bundle),
            )
        else:
            emit_stage(
                stage_key="retrieval_follow_up",
                title="追加检索",
                status="skipped",
                summary="当前输入不需要 follow-up query。",
                details=[],
            )

        retrieval_bundle = self._run_investigation(
            request=request,
            event=resolved_event,
            retrieval_bundle=retrieval_bundle,
            deep_mode=deep_mode,
        )
        retrieval_bundle = merge_supplemental_evidence(request, retrieval_bundle)

        agent_possibilities = []
        emit_stage(
            stage_key="agent_synthesis",
            title="Agent 综合判断",
            status="running",
            summary="正在让 LLM 基于检索结果生成事件、claims、verdict 和 timeline。",
            details=[f"enabled={self.agent_reasoner.enabled}"],
        )
        agent_synthesis, synthesis_skip_reason = self._synthesize_with_agent(
            request=request,
            event=resolved_event,
            retrieval_bundle=retrieval_bundle,
            deep_mode=deep_mode,
        )
        if agent_synthesis is not None:
            event = agent_synthesis.event
            provider_claims = agent_synthesis.claim_extraction.claims
            claim_extraction = agent_synthesis.claim_extraction
            verdict = agent_synthesis.verdict
            retrieval_bundle, verdict, _gap_iterations = refine_evidence_gaps(
                request=request, event=event, verdict=verdict, bundle=retrieval_bundle,
                retriever=self.retriever, verdict_engine=self.verdict_engine,
            )
            timeline = agent_synthesis.timeline
            agent_possibilities = agent_synthesis.possibilities
            self._maybe_record_eval(request, retrieval_bundle, verdict)
            emit_stage(
                stage_key="agent_synthesis",
                title="Agent 综合判断",
                status="completed",
                summary="Agent 路径已产出结构化结论。",
                details=[
                    f"event_title={event.title or 'unknown'}",
                    f"claims={len(claim_extraction.claims)}",
                    f"timeline_nodes={len(timeline.nodes)}",
                    f"evidence_grade={verdict.evidence_grade}",
                ],
            )
        else:
            hits = len(retrieval_bundle.canonical_results) if retrieval_bundle else 0
            if synthesis_skip_reason is not None and synthesis_skip_reason.skipped:
                # The agent was never invoked (fast mode, or reasoner disabled) —
                # this is a deliberate skip, NOT a degrade. Labeling it 降级/warning
                # cried wolf on every fast-mode run and hid genuine failures.
                emit_stage(
                    stage_key="agent_synthesis",
                    title="Agent 综合判断",
                    status="skipped",
                    summary=synthesis_skip_reason.summary,
                    details=[*synthesis_skip_reason.details, f"retrieval_hits={hits}"],
                )
            else:
                # Genuine deep-mode failure: surface WHY (exception class, and the
                # model-health snapshot) instead of a bare hit count, so the trace
                # can distinguish timeout vs empty vs unparseable vs failover.
                reason = synthesis_skip_reason or _SynthesisOutcome.failed()
                emit_stage(
                    stage_key="agent_synthesis",
                    title="Agent 综合判断",
                    status="warning",
                    summary=reason.summary,
                    details=[*reason.details, f"retrieval_hits={hits}"],
                )
            emit_stage(
                stage_key="provider_enrichment",
                title="结构化补全",
                status="running",
                summary="正在调用 provider 对事件和 claims 做结构化补全。",
                details=[],
            )
            try:
                if deep_mode:
                    event, provider_claims = self.provider_enricher.enrich(resolved_event)
                    provider_status = "completed"
                    provider_summary = "Provider enrichment 已返回结构化事件草稿。"
                    provider_details = _event_details(event)
                else:
                    event, provider_claims = resolved_event, None
                    provider_status = "skipped"
                    provider_summary = "快速模式跳过 LLM 结构化补全，使用规则事件草稿。"
                    provider_details = _event_details(event)
            except Exception as exc:
                event, provider_claims = resolved_event, None
                provider_status = "warning"
                provider_summary = "Provider enrichment 失败，继续使用当前事件草稿。"
                provider_details = [f"error_type={exc.__class__.__name__}"]
            emit_stage(
                stage_key="provider_enrichment",
                title="结构化补全",
                status=provider_status,
                summary=provider_summary,
                details=provider_details,
            )

            emit_stage(
                stage_key="claim_extraction",
                title="Claim 拆解",
                status="running",
                summary="正在把事件表述拆成可核查的 atomic claims。",
                details=[],
            )
            claim_extraction = self.claim_extractor.extract_with_source(event, provider_claims=provider_claims)
            claim_extraction = replace(claim_extraction, claims=select_review_claims(request, claim_extraction.claims))
            emit_stage(
                stage_key="claim_extraction",
                title="Claim 拆解",
                status="completed",
                summary="Claim 拆解完成。",
                details=_claim_details(claim_extraction.claims),
            )

            emit_stage(
                stage_key="verdict_engine",
                title="Claim 判定",
                status="running",
                summary="正在结合 retrieval hits 为每条 claim 打 verdict。",
                details=[],
            )
            verdict = self.verdict_engine.evaluate_with_source(
                request=request,
                event=event,
                claims=claim_extraction.claims,
                retrieval_bundle=retrieval_bundle,
            )
            emit_stage(
                stage_key="verdict_engine",
                title="Claim 判定",
                status="completed",
                summary="Claim verdict 已生成。",
                details=[
                    f"claim_results={len(verdict.claim_results)}",
                    f"evidence_items={len(verdict.evidence)}",
                    f"evidence_grade={verdict.evidence_grade}",
                    f"evidence_source={verdict.evidence_source}",
                ],
            )

            # --- Per-claim focused retrieval for weak claims (deep_mode only) ---
            # Fires AFTER initial verdict so we know which specific claims lack evidence.
            # Iterates up to 3 times: search → re-judge → check if still weak → repeat.
            if deep_mode:
                searched_claims: set[str] = set()
                for _iteration in range(3):
                    has_weak = any(needs_focused_retrieval(cr) for cr in verdict.claim_results)
                    if not has_weak:
                        break
                    enriched_bundle = enrich_retrieval_for_claims(
                        claims=claim_extraction.claims,
                        retrieval_bundle=retrieval_bundle,
                        retrieval_service=self.retriever,
                        resolved_event=resolved_event,
                        iteration=_iteration,
                        claim_results=verdict.claim_results,
                        request_context=request.request_context,
                        searched_claims=searched_claims,
                    )
                    if enriched_bundle is retrieval_bundle:
                        break
                    retrieval_bundle = enriched_bundle
                    # Snapshot verdicts before the re-judge so we can report whether
                    # this extra round actually changed any conclusion — the signal
                    # that separates a genuine accuracy gain from pure added latency.
                    _verdicts_before = {cr.claim: cr.verdict for cr in verdict.claim_results}
                    verdict = self.verdict_engine.evaluate_with_source(
                        request=request,
                        event=event,
                        claims=claim_extraction.claims,
                        retrieval_bundle=retrieval_bundle,
                    )
                    _changed = [
                        cr.claim
                        for cr in verdict.claim_results
                        if _verdicts_before.get(cr.claim) != cr.verdict
                    ]
                    emit_stage(
                        stage_key="deep_rejudge",
                        title="深度重判",
                        status="completed",
                        summary=(
                            f"第 {_iteration + 1} 轮重判改变 {len(_changed)} 条 verdict。"
                            if _changed
                            else f"第 {_iteration + 1} 轮重判未改变任何 verdict（仅增加延迟）。"
                        ),
                        details=[
                            f"iteration={_iteration + 1}",
                            f"changed_count={len(_changed)}",
                            f"verdict_changed={bool(_changed)}",
                        ],
                    )

            # Skip timeline when all claims are insufficient with no evidence —
            # retrieval hits are unrelated noise, building a timeline from them
            # produces misleading nodes.
            all_insufficient_no_evidence = verdict.claim_results and all(
                cr.verdict == "insufficient" and not cr.evidence
                for cr in verdict.claim_results
            )
            if all_insufficient_no_evidence:
                from backend.app.services.timeline_builder import TimelineBuild
                timeline = TimelineBuild(nodes=[], source="none", completeness=0, confidence=0)
                emit_stage(
                    stage_key="timeline_builder",
                    title="时间线构建",
                    status="skipped",
                    summary="所有核查点均证据不足，跳过时间线构建以避免噪音。",
                    details=[],
                )
            else:
                emit_stage(
                    stage_key="timeline_builder",
                    title="时间线构建",
                    status="running",
                    summary="正在从检索结果里挑选传播与澄清节点。",
                    details=[],
                )
                timeline = self.timeline_builder.build_with_source(event, retrieval_bundle=retrieval_bundle)
                emit_stage(
                    stage_key="timeline_builder",
                    title="时间线构建",
                    status="completed",
                    summary="时间线节点已生成。",
                    details=_timeline_details(timeline.nodes, timeline.source, timeline.completeness, timeline.confidence),
                )

        provenance = self._build_provenance(
            request=request,
            event=event,
            retrieval_bundle=retrieval_bundle,
            claim_source=claim_extraction.source,
            evidence_source=verdict.evidence_source,
            timeline_source=timeline.source,
            provider_used=bool(provider_claims) or event.event_source == "provider_enriched",
        )
        retrieval_hits = retrieval_bundle.to_retrieval_hit_items() if retrieval_bundle is not None else []
        retrieval_diagnostics = self._build_retrieval_diagnostics(retrieval_bundle)

        emit_stage(
            stage_key="report_build",
            title="生成报告",
            status="running",
            summary="正在组装最终报告、内容核查视图和 pipeline trace。",
            details=[],
        )
        report = self.report_builder.build(
            event=event,
            claim_results=verdict.claim_results,
            timeline=timeline.nodes,
            evidence=verdict.evidence,
            retrieval_hits=retrieval_hits,
            retrieval_diagnostics=retrieval_diagnostics,
            evidence_grade=verdict.evidence_grade,
            provenance=provenance,
            original_input=request.raw_input,
            possibilities_override=agent_possibilities or None,
        )
        content_check = self.content_check_builder.build(
            report=report,
            original_input=request.raw_input,
        )
        pipeline_trace = self.pipeline_trace_builder.build(
            request=request,
            normalized_event=normalized_event,
            resolved_event=resolved_event,
            final_event=event,
            initial_retrieval_bundle=initial_retrieval_bundle,
            question_resolution=question_resolution,
            follow_up_bundle=follow_up_bundle,
            follow_up_used=follow_up_used,
            provider_claims=provider_claims,
            claim_extraction=claim_extraction,
            verdict=verdict,
            timeline=timeline,
            report=report,
        )
        final_report = report.model_copy(update={"content_check": content_check, "pipeline_trace": pipeline_trace})
        final_report = _apply_clarification_note(self.settings, final_report, question_resolution)
        emit_stage(
            stage_key="report_build",
            title="生成报告",
            status="completed",
            summary="最终报告已组装完成。",
            details=_report_details(final_report),
        )
        emit_log(
            stage_key="report_build",
            title="分析结束",
            summary="后端已返回最终 Report payload。",
            details=[
                f"mode={final_report.mode}",
                f"fallback_used={final_report.provenance.fallback_used}",
                f"retrieval_provider={final_report.provenance.retrieval_provider or 'unknown'}",
            ],
        )
        return final_report

    def _apply_model_override(self, request: AnalyzeRequest) -> None:
        """Pin the LLM model for this request ONLY when the user explicitly picked
        one via request_context['model'].

        Critical: when no model is picked we leave model_override as None rather
        than resolving the default into it. A concrete override is read downstream
        as "the user demanded this exact model — never fail over off it"
        (_candidate_models), so pinning the *default* here would collapse the
        health-aware failover candidate list to a single model and let one flaky
        model (e.g. GLM-5.2 returning empty 14× in a row) drag the whole run into
        safe_mode instead of switching to a healthy alternate. Unset = the default
        is merely the primary candidate, with LLM_MODELS as failover backups."""
        requested = request.request_context.get("model")
        requested = requested.strip() if isinstance(requested, str) else ""
        picked = requested if requested in self.settings.available_models else None
        self.agent_reasoner.model_override = picked
        self.provider_enricher.provider.model_override = picked

    def _is_deep_mode(self, request: AnalyzeRequest) -> bool:
        """Two-tier routing: 'fast' (default) forces the zero-LLM rule path so
        real users get a sub-second grounded answer; 'deep' opts into the slower
        LLM/agent path. Unknown values fall back to fast."""
        mode = request.request_context.get("mode")
        if isinstance(mode, str):
            return mode.strip().lower() == "deep"
        return False

    def _resolve_question(self, *, event, retrieval_bundle, deep_mode: bool):
        if deep_mode:
            try:
                agent_resolution = self.agent_reasoner.resolve_question(event=event, retrieval_bundle=retrieval_bundle)
            except Exception as exc:
                emit_log(
                    stage_key="question_resolution",
                    level="warning",
                    title="Agent 消歧失败",
                    summary="Agent question resolution 抛错，退回规则消歧。",
                    details=[f"error_type={exc.__class__.__name__}"],
                )
                agent_resolution = None
            if agent_resolution is not None:
                return agent_resolution
        return self.question_resolver.resolve(event=event, retrieval_bundle=retrieval_bundle)

    def _synthesize_with_agent(self, *, request, event, retrieval_bundle, deep_mode: bool):
        """Run agent synthesis, returning (result, outcome).

        outcome is None on success. On the no-result path it explains WHY: a
        deliberate skip (fast mode / reasoner disabled) vs. a genuine failure
        (exception, or the reasoner returned None after exhausting its retry +
        model-failover budget). The caller renders skip as 'skipped' and failure
        as 'warning' so the trace stops mislabeling fast mode as a degrade.
        """
        if not deep_mode:
            return None, _SynthesisOutcome.skipped_fast_mode()
        if not self.agent_reasoner.enabled:
            return None, _SynthesisOutcome.skipped_disabled()
        try:
            result = self.agent_reasoner.synthesize(
                request=request,
                event=event,
                retrieval_bundle=retrieval_bundle,
            )
        except Exception as exc:
            outcome = _SynthesisOutcome.failed(error_type=exc.__class__.__name__)
            emit_log(
                stage_key="agent_synthesis",
                level="warning",
                title="Agent 综合失败",
                summary="Agent synthesis 抛错，退回规则链。",
                details=outcome.details,
            )
            return None, outcome
        if result is None:
            # No exception, but the reasoner still gave nothing usable — it
            # exhausted retries + model failover and fell through. The health
            # snapshot names which models were rated unhealthy this run.
            return None, _SynthesisOutcome.failed()
        return result, None

    def _maybe_record_eval(self, request, retrieval_bundle, verdict) -> None:
        if not getattr(self.settings, "eval_record_enabled", False):
            return
        if retrieval_bundle is None or verdict is None:
            return
        try:
            import hashlib

            from backend.app.services.eval_recorder import record_snapshot
            case_id = hashlib.sha256(request.raw_input.encode()).hexdigest()[:12]
            retrieval_data = [
                {
                    "result_id": r.result_id,
                    "title": r.title,
                    "url": r.url,
                    "source_name": r.source_name,
                    "published_at": r.published_at,
                    "snippet": r.snippet,
                    "source_tier": r.source_tier,
                }
                for r in retrieval_bundle.canonical_results
            ]
            claim_data = [
                {
                    "claim": cr.claim,
                    "verdict": cr.verdict,
                    "confidence": cr.confidence,
                    "evidence": [{"url": e.url, "title": e.title} for e in cr.evidence],
                }
                for cr in verdict.claim_results
            ]
            record_snapshot(
                case_id=case_id,
                raw_input=request.raw_input,
                retrieval_results=retrieval_data,
                claim_results=claim_data,
                metadata={"provider": retrieval_bundle.provider_name},
            )
        except Exception:
            pass

    def _run_multi_agent(self, request: AnalyzeRequest):
        from backend.app.agent.multi.supervisor import Supervisor
        from backend.app.agent_tools.base import ToolContext

        ctx = ToolContext(
            settings=self.settings,
            input_normalizer=self.input_normalizer,
            retriever=self.retriever,
            url_content_extractor=self.input_normalizer.url_content_extractor,
            url_fetch_cache=self.url_fetch_cache,
            question_resolver=self.question_resolver,
            agent_reasoner=self.agent_reasoner,
            provider_enricher=self.provider_enricher,
            claim_extractor=self.claim_extractor,
            verdict_engine=self.verdict_engine,
            timeline_builder=self.timeline_builder,
            report_builder=self.report_builder,
            content_check_builder=self.content_check_builder,
            pipeline_trace_builder=self.pipeline_trace_builder,
        )

        emit_log(
            stage_key="multi_agent",
            title="多 Agent 编排启动",
            summary="Supervisor 多 Agent 模式接管本次分析。",
        )

        run_id = self._agent_run_id(request)
        trace_exporter = get_current_trace()
        if trace_exporter is None and self.settings.agent_trace_enabled:
            trace_exporter = TraceExporter(run_id=run_id, metadata={"path": "supervisor"})

        supervisor = Supervisor(
            ctx,
            max_parallel=int(getattr(self.settings, "multi_agent_max_parallel", 4) or 4),
            retrieval_mode=getattr(self.settings, "multi_agent_retrieval_mode", "parallel"),
            trace_exporter=trace_exporter,
        )
        try:
            return supervisor.run(request, run_id=run_id)
        except Exception as exc:
            emit_log(
                stage_key="multi_agent",
                level="warning",
                title="多 Agent 编排失败",
                summary="Supervisor 抛错，退回固定 pipeline。",
                details=[f"error_type={exc.__class__.__name__}", f"error={str(exc)[:100]}"],
            )
            return None
        finally:
            if get_current_trace() is not trace_exporter:
                self._export_trace(trace_exporter)

    def _run_agent_orchestrator(self, request: AnalyzeRequest):
        from backend.app.agent.planner import LlmPlanner, RulePlanner
        from backend.app.agent.runner import AgentRunner
        from backend.app.agent_tools.base import HookRegistry, ToolContext

        ctx = ToolContext(
            settings=self.settings,
            input_normalizer=self.input_normalizer,
            retriever=self.retriever,
            url_content_extractor=self.input_normalizer.url_content_extractor,
            url_fetch_cache=self.url_fetch_cache,
            question_resolver=self.question_resolver,
            agent_reasoner=self.agent_reasoner,
            provider_enricher=self.provider_enricher,
            claim_extractor=self.claim_extractor,
            verdict_engine=self.verdict_engine,
            timeline_builder=self.timeline_builder,
            report_builder=self.report_builder,
            content_check_builder=self.content_check_builder,
            pipeline_trace_builder=self.pipeline_trace_builder,
        )
        use_llm_planner = self.settings.llm_enabled and self.agent_reasoner.enabled
        planner = LlmPlanner(self.agent_reasoner) if use_llm_planner else RulePlanner()

        run_id = self._agent_run_id(request)
        checkpoint_store = self._build_checkpoint_store()
        hooks, trace_exporter = self._build_trace_hooks(run_id)

        emit_log(
            stage_key="agent_orchestrator",
            title="Agent 编排启动",
            summary="Agent orchestrator 接管本次分析。",
            details=[
                f"planner={'llm' if use_llm_planner else 'rule'}",
                f"checkpoint={'on' if checkpoint_store else 'off'}",
                f"trace={'on' if trace_exporter else 'off'}",
            ],
        )
        runner = AgentRunner(
            ctx,
            planner=planner,
            hooks=hooks or HookRegistry(),
            checkpoint_store=checkpoint_store,
        )
        try:
            report = self._run_or_resume_agent(runner, request, run_id, checkpoint_store)
            return report
        except Exception as exc:
            emit_log(
                stage_key="agent_orchestrator",
                level="warning",
                title="Agent 编排失败",
                summary="Agent orchestrator 抛错，退回固定 pipeline。",
                details=[f"error_type={exc.__class__.__name__}"],
            )
            return None
        finally:
            if get_current_trace() is not trace_exporter:
                self._export_trace(trace_exporter)

    def _agent_run_id(self, request: AnalyzeRequest) -> str:
        """The run_id used for checkpoint keying and trace export. Reuses the
        SSE run_id the API layer stamps into request_context so a resumed run
        keys on the same id; falls back to a fresh id for the non-stream path."""
        existing = request.request_context.get("run_id")
        if isinstance(existing, str) and re.fullmatch(r"[A-Za-z0-9_-]{4,128}", existing.strip()):
            return existing.strip()
        from uuid import uuid4
        return uuid4().hex

    def _build_checkpoint_store(self):
        if not self.settings.agent_checkpoint_enabled:
            return None
        from backend.app.agent.checkpoint import DiskCheckpointStore
        return DiskCheckpointStore(self.settings.agent_checkpoint_dir)

    def _build_trace_hooks(self, run_id: str):
        if not self.settings.agent_trace_enabled:
            return None, None
        from backend.app.agent_tools.base import HookRegistry
        exporter = get_current_trace() or TraceExporter(run_id=run_id, metadata={"path": "agent_orchestrator"})
        hooks = HookRegistry()
        hooks.add_pre(exporter.pre_hook)
        hooks.add_post(exporter.post_hook)
        return hooks, exporter

    def _run_or_resume_agent(self, runner, request: AnalyzeRequest, run_id: str, checkpoint_store):
        """Resume from the last checkpoint when one exists for this run_id;
        otherwise run fresh. Resume is what turns a mid-run timeout/crash into a
        continuation instead of a full re-run."""
        if checkpoint_store is not None and checkpoint_store.latest(run_id) is not None:
            try:
                return runner.resume(run_id)
            except Exception as exc:
                emit_log(
                    stage_key="agent_orchestrator",
                    level="warning",
                    title="检查点恢复失败",
                    summary="无法从检查点恢复，改为重新运行。",
                    details=[f"error_type={exc.__class__.__name__}", f"run_id={run_id}"],
                )
        return runner.run(request, run_id=run_id)

    def _export_trace(self, trace_exporter) -> None:
        if trace_exporter is None:
            return
        try:
            record = trace_exporter.finalize()
            path = self.settings.agent_trace_dir / f"{record.run_id}.json"
            trace_exporter.export_to_file(path)
            from backend.app.services.phoenix_exporter import export_trace_to_phoenix
            export_trace_to_phoenix(
                record,
                enabled=getattr(self.settings, "phoenix_enabled", False),
                endpoint=getattr(
                    self.settings,
                    "phoenix_otlp_endpoint",
                    "http://localhost:6006/v1/traces",
                ),
                project_name=getattr(self.settings, "phoenix_project_name", "rumor-checking"),
                api_key=getattr(self.settings, "phoenix_api_key", None),
                timeout_seconds=getattr(
                    self.settings,
                    "phoenix_export_timeout_seconds",
                    2.0,
                ),
            )
            emit_log(
                stage_key="agent_orchestrator",
                title="Agent trace 已导出",
                summary=f"编排耗时 {record.duration_ms:.0f}ms，共 {record.span_count if hasattr(record, 'span_count') else len(record.spans)} 步。",
                details=[
                    f"total_tokens={record.total_tokens}",
                    f"success={record.success_count}",
                    f"failure={record.failure_count}",
                ],
            )
        except Exception as exc:
            logger.warning("agent_trace_export_failed error=%s", str(exc)[:120])

    def _run_investigation(self, *, request, event, retrieval_bundle, deep_mode: bool):
        if not deep_mode:
            return retrieval_bundle
        if not self.settings.lightweight_agent_ready or not self.agent_reasoner.enabled:
            return retrieval_bundle
        if retrieval_bundle is None:
            return retrieval_bundle

        max_rounds = self.settings.agent_max_extra_rounds
        current_bundle = retrieval_bundle
        for round_index in range(1, max_rounds + 1):
            emit_stage(
                stage_key="investigation_plan",
                title="调查决策",
                status="running",
                summary=f"第 {round_index} 轮：正在评估当前证据是否足够，决定要不要再补一轮检索。",
                details=[
                    f"round={round_index}/{max_rounds}",
                    f"evidence_grade={current_bundle.evidence_grade}",
                    f"independent_high_trust={current_bundle.independent_high_trust_source_count}",
                ],
            )
            try:
                plan = self.agent_reasoner.plan_investigation(
                    event=event,
                    retrieval_bundle=current_bundle,
                    round_index=round_index,
                )
            except Exception as exc:
                emit_log(
                    stage_key="investigation_plan",
                    level="warning",
                    title="调查决策失败",
                    summary="investigation planner 抛错，停止补检索并沿用当前证据。",
                    details=[f"error_type={exc.__class__.__name__}"],
                )
                break

            if plan is None or not plan.should_continue or not plan.follow_up_query:
                emit_stage(
                    stage_key="investigation_plan",
                    title="调查决策",
                    status="completed",
                    summary="决策：当前证据已足够或无法收紧，停止补检索。",
                    details=[f"reason={plan.reason}" if plan is not None else "reason=planner_unavailable"],
                )
                break

            emit_stage(
                stage_key="investigation_plan",
                title="调查决策",
                status="completed",
                summary="决策：证据仍偏弱，追加一轮定向检索。",
                details=[f"reason={plan.reason}", f"follow_up_query={plan.follow_up_query}"],
            )

            follow_up_context = dict(request.request_context)
            follow_up_context["force_retrieval_query"] = plan.follow_up_query
            follow_up_context["retrieval_stage_key"] = "investigation_retrieval"
            emit_stage(
                stage_key="investigation_retrieval",
                title="调查补检索",
                status="running",
                summary="正在按调查决策补抓更权威的结果。",
                details=[f"follow_up_query={plan.follow_up_query}"],
            )
            candidate_bundle = self.retriever.retrieve_for_event(event, request_context=follow_up_context)
            adopted = _bundle_quality(candidate_bundle) > _bundle_quality(current_bundle)
            emit_stage(
                stage_key="investigation_retrieval",
                title="调查补检索",
                status="completed" if adopted else "warning",
                summary="补检索获得更强证据，已采用。" if adopted else "补检索未带来更强证据，沿用原结果。",
                details=[
                    f"adopted={adopted}",
                    f"grade={current_bundle.evidence_grade}->{candidate_bundle.evidence_grade}",
                    f"independent_high_trust={current_bundle.independent_high_trust_source_count}"
                    f"->{candidate_bundle.independent_high_trust_source_count}",
                    f"decisive_results={current_bundle.decisive_result_count}"
                    f"->{candidate_bundle.decisive_result_count}",
                ],
            )
            if adopted:
                current_bundle = candidate_bundle
        return current_bundle

    def _build_retrieval_diagnostics(self, retrieval_bundle) -> RetrievalDiagnostics | None:
        if retrieval_bundle is None:
            return None
        return retrieval_bundle.to_diagnostics()

    def _build_provenance(
        self,
        *,
        request: AnalyzeRequest,
        event,
        retrieval_bundle,
        claim_source: str,
        evidence_source: str,
        timeline_source: str,
        provider_used: bool,
    ) -> ReportProvenance:
        fallback_reasons: list[str] = []
        for reason in [event.fallback_reason, retrieval_bundle.fallback_reason if retrieval_bundle else None]:
            if reason and reason not in fallback_reasons:
                fallback_reasons.append(reason)

        source_type = "backend_live"

        retrieval_provider = None
        retrieval_cache_status = None
        if retrieval_bundle is not None:
            retrieval_provider = retrieval_bundle.provider_name or None
            retrieval_cache_status = retrieval_bundle.cache_status or None
            if retrieval_bundle.provider_name == "mock" or evidence_source == "retrieval_mock":
                source_type = "backend_mock"

        return ReportProvenance(
            source_type=source_type,
            event_source=event.event_source,
            claim_source=claim_source,
            evidence_source=evidence_source,
            timeline_source=timeline_source,
            retrieval_provider=retrieval_provider,
            retrieval_cache_status=retrieval_cache_status,
            provider_used=provider_used,
            fallback_used=event.fallback_used or bool(retrieval_bundle and retrieval_bundle.fallback_used) or bool(fallback_reasons),
            fallback_reasons=fallback_reasons,
        )


_GRADE_RANK = {"A": 3, "B": 2, "C": 1, "D": 0}


def _bundle_quality(bundle) -> tuple[int, int, int, int]:
    if bundle is None:
        return (-1, -1, -1, -1)
    return (
        _GRADE_RANK.get(bundle.evidence_grade, 0),
        bundle.independent_high_trust_source_count,
        bundle.decisive_result_count,
        len(bundle.canonical_results),
    )


def _event_details(event) -> list[str]:
    return [
        f"title={event.title or 'unknown'}",
        f"source_name={event.source_name or 'unknown'}",
        f"published_at={event.published_at or 'unknown'}",
        f"event_source={event.event_source}",
    ]


def _retrieval_bundle_details(bundle) -> list[str]:
    if bundle is None:
        return ["bundle=none"]
    details = [
        f"provider={bundle.provider_name}",
        f"query={bundle.query}",
        f"cache_status={bundle.cache_status}",
        f"canonical_results={len(bundle.canonical_results)}",
        f"raw_results={len(bundle.raw_results)}",
        f"evidence_grade={bundle.evidence_grade}",
    ]
    for result in bundle.canonical_results[:3]:
        details.append(f"hit={result.title} | {result.source_name} | {result.published_at}")
    if bundle.failure_detail:
        details.append(f"failure_detail={bundle.failure_detail}")
    return details


def _question_resolution_details(question_resolution) -> list[str]:
    details = [
        f"resolved_title={question_resolution.event.title or 'unknown'}",
        f"follow_up_query={question_resolution.follow_up_query or 'none'}",
    ]
    if question_resolution.selected_result is not None:
        details.append(f"selected_result={question_resolution.selected_result.title}")
    else:
        details.append("selected_result=none")
    # Only surface the ambiguity signal when the clarification feature is on, so
    # default-OFF stays a full no-op (no leak into the pipeline trace either).
    if getattr(question_resolution, "needs_clarification", False) and get_settings().agent_clarification_enabled:
        details.append(f"needs_clarification=true candidates={len(question_resolution.candidates)}")
    return details


def _apply_clarification_note(settings, report: Report, question_resolution) -> Report:
    """Prepend an ambiguity notice to the report's risks when the resolver mapped
    the question to several distinct events and had to guess. Gated by
    AGENT_CLARIFICATION_ENABLED (default OFF) so the guessing behaviour is
    unchanged unless the feature is switched on. No-op when there is no ambiguity."""
    if not getattr(settings, "agent_clarification_enabled", False):
        return report
    if question_resolution is None:
        return report
    note = question_resolution.clarification_note()
    if not note:
        return report
    return report.model_copy(update={"risks": [note, *report.risks]})


def _claim_details(claims) -> list[str]:
    details = [f"claims={len(claims)}"]
    for claim in claims[:4]:
        details.append(f"claim={claim.claim}")
    return details


def _timeline_details(nodes, source: str, completeness: int, confidence: int) -> list[str]:
    details = [
        f"source={source}",
        f"nodes={len(nodes)}",
        f"completeness={completeness}",
        f"confidence={confidence}",
    ]
    for node in nodes[:4]:
        details.append(f"node={node.node_type}:{node.title}")
    return details


def _report_details(report: Report) -> list[str]:
    details = [
        f"mode={report.mode}",
        f"claim_results={len(report.claim_results)}",
        f"timeline_nodes={len(report.timeline)}",
        f"sources={len(report.sources)}",
        f"retrieval_hits={len(report.retrieval_hits or [])}",
        f"fallback_used={report.provenance.fallback_used}",
    ]
    if report.overall_credibility_score is not None:
        details.append(f"overall_credibility_score={report.overall_credibility_score}")
    if report.overall_credibility_label:
        details.append(f"overall_credibility_label={report.overall_credibility_label}")
    return details
