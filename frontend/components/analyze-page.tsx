"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { getHealth, getModels, getSearchSources, getAnalysisRunHistory, getAnalysisRunChanges, recheckAnalysisRun } from "@/lib/api-client";
import type { SearchSource, RecheckRequest } from "@/lib/api-client";
import { buildAnalysisRequest, createRunSession, runLocation, selectRunTarget } from "@/lib/run-session";
import type { RunConnection, RunSession } from "@/lib/run-session";
import { getLocalDemoCaseSummaries } from "@/lib/demo-cases";
import { getStatusFromMode, validateInput, collectEvidence } from "@/lib/report-utils";
import { deriveTraceSteps, applyBackendTiming } from "@/lib/trace-steps";
import type { AnalysisLiveEvent, AnalysisRun, AnalysisRunHistory, AnalysisRunComparison, AnalysisStatus, Report, ReportProvenanceState } from "@/types/report";
import { SearchInput } from "@/components/search-input";
import { VerdictCard } from "@/components/verdict-card";
import { CredibilityHeader } from "@/components/credibility-header";
import { ClaimList, type ClaimFilter } from "@/components/claim-list";
import { EvidenceList, RetrievalHitsList } from "@/components/evidence-list";
import { PossibleAnswers, PossibilitiesDistribution } from "@/components/possibilities-section";
import { TimelineSection } from "@/components/timeline-section";
import { TraceTimeline } from "@/components/trace-timeline";
import { RunMetricsPanel } from "@/components/run-metrics-panel";
import { RunDiagnostics } from "@/components/run-diagnostics";
import { AgentSpanTree } from "@/components/agent-span-tree";
import { RecheckPanel, RunVersions } from "@/components/recheck-panel";

type BackendState = "checking" | "online" | "offline" | "degraded";

const progressMessages = {
  connecting: "正在连接核查进度。",
  connected: "进度连接正常。",
  reconnecting: "正在重新连接进度。",
  replaying: "正在补读历史进度。",
  confirming: "正在确认核查状态。",
  unavailable: "进度连接暂时中断，核查状态暂待确认。",
} satisfies Record<RunConnection, string>;

function buildReportProvenance(report: Report): ReportProvenanceState {
  return report.provenance ? { sourceKind: report.provenance.source_type, reportProvenance: report.provenance } : { sourceKind: "unknown", fallbackReason: "missing_provenance" };
}

export function getStoppedRunMessage(run: Pick<AnalysisRun, "status" | "stop_reason" | "report"> | null): string | null {
  if (run?.status !== "cancelled") return null;

  let reason = "核查已停止。";
  switch (run.stop_reason) {
    case "user_cancelled":
      reason = "核查已按请求停止。";
      break;
    case "call_budget_exhausted":
      reason = "本次核查达到模型调用次数上限，已停止。";
      break;
    case "token_budget_exhausted":
      reason = "本次核查因模型文本处理额度不足而停止。";
      break;
  }
  const availability = run.report ? "本次有可查看的核查报告。" : "本次没有可查看的核查报告。";
  return `${reason}${availability}传闻真假仍需依据证据判断。`;
}

export function withCurrentRunStatus(history: AnalysisRunHistory | null, run: Pick<AnalysisRun, "run_id" | "status">): AnalysisRunHistory | null {
  if (!history) return null;
  // Keep the picker mounted while refreshing, but prefer the task snapshot for its current option.
  return {
    ...history,
    revisions: history.revisions.map((revision) => revision.run_id === run.run_id
      ? { ...revision, status: run.status }
      : revision),
  };
}

// Compare the same fields as SearchResult.to_evidence. A snapshot may exist
// only on the citation, and one URL can represent several distinct hits.
export function retrievalOnlyIndices(report: Report): number[] {
  const used = [...report.sources, ...report.claim_results.flatMap(claim => claim.evidence)];
  return (report.retrieval_hits ?? []).flatMap((hit, index) => {
    const listed = used.some(item => item.url === hit.url && item.title === hit.title &&
      item.snippet === hit.snippet && item.published_at === hit.published_at &&
      item.source_name === hit.source_name && item.source_tier === hit.source_tier);
    return listed ? [] : [index];
  });
}

export function AnalyzePage() {
  const idleDemoCases = useMemo(() => getLocalDemoCaseSummaries(), []);
  const [inputValue, setInputValue] = useState("");
  const [demoInput, setDemoInput] = useState<string | null>(null);
  const [status, setStatus] = useState<AnalysisStatus>("idle");
  const [receivedReport, setReceivedReport] = useState<Report | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [backendState, setBackendState] = useState<BackendState>("checking");
  const [isStreaming, setIsStreaming] = useState(false);
  const [connection, setConnection] = useState<RunConnection | null>(null);
  const [lastStage, setLastStage] = useState<{ title: string; historical: boolean } | null>(null);
  const [liveEvents, setLiveEvents] = useState<AnalysisLiveEvent[]>([]);
  const [lastQuery, setLastQuery] = useState("");
  const [activeMode, setActiveMode] = useState<"fast" | "deep">("deep");
  const [models, setModels] = useState<string[]>([]);
  const [selectedModel, setSelectedModel] = useState<string>("");
  const [serverDefaultModel, setServerDefaultModel] = useState<string>("");
  const [searchSources, setSearchSources] = useState<SearchSource[]>([]);
  const [activeSources, setActiveSources] = useState<string[]>([]);
  const [claimsOpen, setClaimsOpen] = useState(true);
  const [claimFilter, setClaimFilter] = useState<ClaimFilter>("all");
  const [answersOpen, setAnswersOpen] = useState(true);
  const [possibilitiesOpen, setPossibilitiesOpen] = useState(true);
  const [evidenceOpen, setEvidenceOpen] = useState(false);
  const [retrievalHitsOpen, setRetrievalHitsOpen] = useState(false);
  const [timelineOpen, setTimelineOpen] = useState(false);
  const [traceOpen, setTraceOpen] = useState(false);
  const [metricsOpen, setMetricsOpen] = useState(false);
  const [runId, setRunId] = useState<string | null>(null);
  const [runState, setRunState] = useState<AnalysisRun | null>(null);
  const [runHistory, setRunHistory] = useState<AnalysisRunHistory | null>(null);
  const [comparison, setComparison] = useState<AnalysisRunComparison | null>(null);
  const [versionError, setVersionError] = useState<string | null>(null);
  const [stopping, setStopping] = useState(false);
  const [focusedStopRunId, setFocusedStopRunId] = useState<string | null>(null);
  const stoppingRef = useRef(false);
  const sessionRef = useRef<RunSession | null>(null);
  const subscriptionRef = useRef<AbortController | null>(null);
  const busyRef = useRef(false);
  const [agentSpanTreeOpen, setAgentSpanTreeOpen] = useState(false);

  useEffect(() => {
    setComparison(null); setVersionError(null);
    if (!runState) return;
    const controller = new AbortController();
    void getAnalysisRunHistory(runState.run_id, controller.signal).then((history) => {
      if (!controller.signal.aborted) setRunHistory(history);
    }).catch(() => { if (!controller.signal.aborted) setVersionError("版本列表暂时无法读取。"); });
    if (runState.parent_run_id && runState.status === "completed") {
      void getAnalysisRunChanges(runState.run_id, controller.signal).then((changes) => {
        if (!controller.signal.aborted) setComparison(changes);
      }).catch(() => { if (!controller.signal.aborted) setVersionError("版本比较暂时无法读取。"); });
    }
    return () => controller.abort();
  }, [runState?.run_id, runState?.status]);

  useEffect(() => {
    let active = true;
    void getHealth().catch(() => ({ status: "error" as const })).then((r) => {
      if (!active) return;
      setBackendState(r.status === "ok" ? "online" : r.status === "degraded" ? "degraded" : "offline");
    });
    return () => { active = false; };
  }, []);
  useEffect(() => {
    let active = true;
    void getModels().then((res) => {
      if (!active) return;
      setModels(res.models);
      setServerDefaultModel(res.default || res.models[0] || "");
      setSelectedModel((cur) => cur && res.models.includes(cur) ? cur : "");
    }).catch(() => {});
    return () => { active = false; };
  }, []);
  useEffect(() => {
    let active = true;
    void getSearchSources().then((res) => {
      if (!active) return;
      setSearchSources(res.sources);
      setActiveSources((cur) => cur.length > 0 ? cur : res.sources.filter((s) => s.enabled && s.default_on).map((s) => s.id));
    }).catch(() => {});
    return () => { active = false; };
  }, []);
  useEffect(() => {
    const cleanup = () => { subscriptionRef.current?.abort(); busyRef.current = false; };
    const target = selectRunTarget(window.location.search);
    if (target) {
      if ("runId" in target) setRunId(target.runId);
      if ("request" in target) {
        const validation = validateInput(target.request.raw_input, "auto");
        if (validation) { setStatus("error"); setErrorMessage(validation); return cleanup; }
        setInputValue(target.request.raw_input);
        setDemoInput(null);
        setLastQuery(target.request.raw_input);
        setActiveMode(target.request.request_context?.mode === "deep" ? "deep" : "fast");
      }
      sessionRef.current ??= createRunSession(target);
      void watchRun(sessionRef.current);
    }
    return cleanup;
  }, []);

  function handleStreamEvent(event: AnalysisLiveEvent, historical: boolean) {
    setLiveEvents((current) => [...current, event]);
    if (event.type === "stage") setLastStage({ title: event.title, historical });
    if (event.type === "report") setReceivedReport(event.report);
  }

  async function watchRun(session: RunSession, resume = false) {
    subscriptionRef.current?.abort();
    const controller = new AbortController();
    subscriptionRef.current = controller;
    busyRef.current = true;
    setIsStreaming(true); setStatus("submitting"); setErrorMessage(null);
    const isCurrent = () => !controller.signal.aborted && subscriptionRef.current === controller;
    try {
      const nextRun = await session.watch({
        onRun: (run) => {
          if (!isCurrent()) return;
          setRunId(run.run_id); setRunState(run); setActiveMode(run.mode);
          setInputValue(run.raw_input); setLastQuery(run.raw_input);
          setDemoInput((current) => current?.trim() === run.raw_input.trim() ? current : null);
          if (run.report) setReceivedReport(run.report);
          window.history.replaceState(null, "", runLocation(window.location.pathname, run.run_id));
        },
        onEvent: (event, historical) => { if (isCurrent()) handleStreamEvent(event, historical); },
        onConnection: (next) => {
          if (!isCurrent()) return;
          setConnection(next);
          if (next !== "connected") {
            setLastStage((stage) => stage && !stage.historical ? { ...stage, historical: true } : stage);
          }
        },
      }, controller.signal, resume);
      if (!isCurrent()) return;
      if (nextRun.status === "completed" && nextRun.report) {
        setReceivedReport(nextRun.report);
        setStatus(getStatusFromMode(nextRun.report.mode));
      } else if (nextRun.status === "cancelled") {
        setStatus(nextRun.report ? getStatusFromMode(nextRun.report.mode) : "idle");
      } else {
        setStatus("error");
        setErrorMessage(nextRun.status === "interrupted"
          ? "核查已中断。继续时将从可用检查点恢复；没有检查点时重新执行。"
          : "此次核查未能完成，请开始新查询。");
      }
    } catch (error) {
      if (!isCurrent()) return;
      setConnection("unavailable");
      setStatus("error");
      setErrorMessage(error instanceof Error && error.name === "ApiClientError" ? error.message : "暂时无法连接核查服务，请稍后重新连接。");
    } finally {
      if (isCurrent()) { busyRef.current = false; setIsStreaming(false); }
    }
  }

  function revealClaim(ordinal: number) {
    setClaimsOpen(true);
    if (claimFilter !== "all" && report?.claim_results[ordinal - 1]?.verdict !== claimFilter) {
      setClaimFilter("all");
    }
  }

  function selectVersion(nextRunId: string) {
    setReceivedReport(null); setLiveEvents([]); setLastStage(null); setRunState(null); setRunHistory(null);
    setClaimFilter("all");
    setDemoInput(null);
    setRunId(nextRunId); setStopping(false); setFocusedStopRunId(null); stoppingRef.current = false;
    sessionRef.current = createRunSession({ runId: nextRunId });
    void watchRun(sessionRef.current);
  }

  async function handleRecheck(request: RecheckRequest) {
    if (!runId || busyRef.current) return;
    const session = sessionRef.current;
    busyRef.current = true;
    try {
      const nextRun = await recheckAnalysisRun(runId, request);
      if (sessionRef.current === session) selectVersion(nextRun.run_id);
    } finally {
      if (sessionRef.current === session) busyRef.current = false;
    }
  }

  async function handleStop() {
    const session = sessionRef.current;
    if (!session || stoppingRef.current) return;
    stoppingRef.current = true; setStopping(true);
    try {
      const nextRun = await session.cancel();
      if (sessionRef.current !== session) return;
      subscriptionRef.current?.abort();
      setRunState(nextRun);
      if (nextRun.status === "cancelled") {
        busyRef.current = false;
        setIsStreaming(false);
        setStatus(nextRun.report ? getStatusFromMode(nextRun.report.mode) : "idle");
        setErrorMessage(null);
      } else {
        await watchRun(session);
      }
    } catch (failure) {
      if (sessionRef.current === session) setErrorMessage(failure instanceof Error ? failure.message : "停止请求失败，请重试。");
    } finally {
      if (sessionRef.current === session) { setStopping(false); stoppingRef.current = false; }
    }
  }

  async function handleSubmit(mode: "fast" | "deep" = "fast", queryOverride?: string, modelOverride?: string) {
    if (busyRef.current) return;
    const trimmed = (queryOverride ?? (inputValue.trim() || lastQuery.trim())).trim();
    if (!trimmed) return;
    const validation = validateInput(trimmed, "auto");
    if (validation) { setStatus("error"); setErrorMessage(validation); return; }
    const model = modelOverride ?? selectedModel;
    // An empty selection means automatic model routing with health-aware failover.
    // Any named model, including the server default, pins that model for the run.
    const explicitModel = model && models.includes(model) ? model : "";
    window.history.replaceState(null, "", runLocation(window.location.pathname));
    setDemoInput((current) => current === trimmed ? current : null);
    setLastQuery(trimmed); setActiveMode(mode); setIsStreaming(true);
    setStatus("submitting"); setErrorMessage(null); setReceivedReport(null);
    setLiveEvents([]); setLastStage(null); setClaimsOpen(true); setClaimFilter("all");
    setEvidenceOpen(false); setTimelineOpen(false); setTraceOpen(mode === "deep");
    setRunId(null); setRunState(null); setRunHistory(null); setAgentSpanTreeOpen(false);
    setStopping(false); setFocusedStopRunId(null); stoppingRef.current = false;
    const request = buildAnalysisRequest(trimmed, mode, { model: explicitModel, searchSources: activeSources });
    sessionRef.current = createRunSession({ request });
    await watchRun(sessionRef.current);
  }

  function handleReset() {
    subscriptionRef.current?.abort(); subscriptionRef.current = null;
    sessionRef.current = null; busyRef.current = false;
    setIsStreaming(false); setConnection(null); setLastStage(null); setRunId(null); setRunState(null); setRunHistory(null);
    setStopping(false); setFocusedStopRunId(null); stoppingRef.current = false;
    setInputValue(""); setDemoInput(null); setStatus("idle"); setReceivedReport(null);
    setErrorMessage(null); setLiveEvents([]); setLastQuery(""); setClaimFilter("all");
    if (typeof window !== "undefined") window.history.replaceState(null, "", window.location.pathname);
  }

  function handleToggleSource(sourceId: string) {
    setActiveSources((cur) => {
      if (cur.includes(sourceId)) {
        // Keep at least one source selected. An empty list would omit
        // search_sources from the request, which the backend reads as "run all"
        // — the opposite of what unchecking everything implies. Block the last
        // uncheck so the checkboxes always mean exactly what they show.
        if (cur.length <= 1) return cur;
        return cur.filter((id) => id !== sourceId);
      }
      return [...cur, sourceId];
    });
  }

  // Hooks must run every render regardless of the showResult branch below —
  // do NOT move this below the early return, or React will crash with
  // "Rendered more hooks than during the previous render" on the transition
  // from the idle SearchInput view to the result view.
  const runMetrics = useMemo(() => {
    for (let i = liveEvents.length - 1; i >= 0; i--) {
      const e = liveEvents[i];
      if (e.type === "metrics") return e.metrics;
    }
    return null;
  }, [liveEvents]);

  const stoppedMessage = getStoppedRunMessage(runState);
  const report = runState?.status === "cancelled" ? runState.report : receivedReport;
  const reportProvenance = report ? buildReportProvenance(report) : null;
  const showResult = report !== null || status === "submitting" || status === "error" || stoppedMessage !== null;

  const activeRun = runState?.status === "queued" || runState?.status === "running";
  const completed = runState?.status === "completed";
  const stopRequested = stopping || runState?.cancel_requested === true;
  const stopDisabled = stopRequested || !activeRun;
  const terminal = completed ? "核查已完成"
    : stoppedMessage ? "核查已停止"
    : runState?.status === "failed" ? "核查失败"
    : runState?.status === "interrupted" ? "核查已中断" : null;
  const currentStage = activeRun && connection === "connected" && lastStage?.historical === false;
  const stageText = lastStage && `${currentStage ? "当前阶段" : "上次收到的阶段"}：${lastStage.title}`;
  const progressText = completed ? "核查已完成，正在读取报告。" : progressMessages[connection ?? "connecting"];
  const errorTitle = terminal ?? (runId ? "进度连接暂时中断" : "无法开始核查");
  let announcement = "";
  if (stoppedMessage) announcement = stoppedMessage;
  else if (completed && !report) announcement = status === "error" ? "核查已完成，暂时无法读取报告。" : progressText;
  else if (terminal) announcement = `${terminal}。`;
  else if (status === "error") announcement = runId ? progressMessages.unavailable : `${errorTitle}。`;
  else if (isStreaming) announcement = `${progressText}${stopRequested ? "已请求停止核查。" : ""}${currentStage ? stageText : ""}`;

  const evidence = report ? collectEvidence(report) : [];
  const uncitedIndices = report ? retrievalOnlyIndices(report) : [];
  const retrievalOnlyHits = (report?.retrieval_hits ?? []).filter((_, index) => uncitedIndices.includes(index));
  // Live-derived timing is fine while the stream is in flight; once the
  // report arrives the backend's authoritative timing (started_at/duration_ms/
  // offset_ms baked into pipeline_trace steps) overwrites it so bar positions
  // match server-side reality instead of stream deltas.
  const traceSteps = applyBackendTiming(deriveTraceSteps(liveEvents), report?.pipeline_trace);

  const result = showResult && (
    <main className="app app--result">
      <div className="result-page">
        <header className="result-header">
          <button className="result-header__back" onClick={handleReset} aria-label="返回并开始新查询">
            <span aria-hidden="true">←</span> 新查询
          </button>
          <div className="result-header__brand" aria-label="较真核查">
            <span className="result-header__brand-dot" aria-hidden="true" />
            较真核查
          </div>
          <span className="result-header__query" title={lastQuery || runState?.input_preview}>{demoInput && lastQuery.trim() === demoInput.trim() ? "演示输入示例 · " : ""}{lastQuery || runState?.input_preview}</span>
        </header>

        {status === "submitting" && (!terminal || (completed && !report)) && (
          <div className="loading-card">
            {connection !== "connected" && <div className="loading-card__spinner" aria-hidden="true" />}
            <div className="loading-card__text">{progressText}</div>
            {stageText && <div className="loading-card__step">{stageText}</div>}
          </div>
        )}

        {runState && runState.run_id === runId && <RunDiagnostics key={`diagnostics:${runId}`} run={runState} uncitedIndices={uncitedIndices} />}
        {runState && <RunVersions run={runState} history={withCurrentRunStatus(runHistory, runState)} comparison={comparison} error={versionError} onSelect={selectVersion} />}
        {runId && (activeRun || stoppedMessage) && <div className="review-panel">
          <p>{stoppedMessage ?? (stopRequested ? "已请求停止核查。" : "版本区显示上次读取的任务状态，可通过此任务链接稍后查看。")}</p>
          {/* Preserve keyboard focus if the stop button was focused when the run stopped. */}
          {(activeRun || focusedStopRunId === runId) && <button
            type="button"
            aria-disabled={stopDisabled}
            style={stopDisabled ? { cursor: "default", opacity: 0.6 } : undefined}
            tabIndex={activeRun ? undefined : -1}
            onFocus={() => setFocusedStopRunId(runId)}
            onBlur={() => setFocusedStopRunId(null)}
            onClick={() => { if (!stopDisabled) void handleStop(); }}
          >停止核查</button>}
          {activeRun && errorMessage && status !== "error" && <p role="alert">{errorMessage}</p>}
        </div>}

        {status === "error" && (
          <div className="error-card">
            <div className="error-card__title">{errorTitle}</div>
            <div className="error-card__message">{runId && !terminal && "核查状态暂待确认。"}{errorMessage || "请稍后重试"}</div>
            {connection === "unavailable" && stageText && <div className="loading-card__step">{stageText}</div>}
            {runState?.status === "interrupted" && runState.resumable && (
              <button className="error-card__retry" onClick={() => { if (!busyRef.current && sessionRef.current) void watchRun(sessionRef.current, true); }}>继续核查</button>
            )}
            {runState?.status !== "failed" && runState?.status !== "interrupted" && runId && (
              <button className="error-card__retry" onClick={() => { if (!busyRef.current && sessionRef.current) void watchRun(sessionRef.current); }}>重新连接</button>
            )}
            <button className="error-card__retry" onClick={handleReset}>新查询</button>
          </div>
        )}

        {report && <VerdictCard report={report} reportProvenance={reportProvenance} />}
        {report && demoInput && lastQuery.trim() === demoInput.trim() && <div className="result-page__evidence-guide">演示输入示例，示例内容不代表真实事件；本次结果须按实际采信证据理解。</div>}
        {report && <div className="result-page__evidence-guide">{evidence.length === 0
          ? "本次没有可采信的判定证据，不能据此确认传闻；检索命中仅供查找线索，不代表已采信。"
          : report.claim_results.some((claim) => claim.evidence.length > 0)
            ? "展开下方逐条核查中的“判定依据”，查看本次采信的来源。"
            : "本次列有证据来源，但核查点未附判定依据；请勿将来源列表当作已证实结论。"}</div>}
        {report && lastQuery && activeMode === "fast" && !isStreaming && status !== "error" && (
          <div className="deep-cta">
            <div className="deep-cta__text">还不确定？可以深入核查：多轮检索、逐条判定、交叉比对来源。</div>
            <div className="deep-cta__actions">
              <select className="deep-cta__model" value={selectedModel} onChange={(e) => setSelectedModel(e.target.value)} aria-label="选择分析模型" disabled={models.length === 0}>
                <option value="">自动选择{serverDefaultModel ? `（首选 ${serverDefaultModel}，可切换）` : "（可切换）"}</option>
                {models.map((m) => <option key={m} value={m}>{m}（固定）</option>)}
              </select>
              <button className="deep-cta__button" onClick={() => void handleSubmit("deep")}>深度核查（较慢）</button>
            </div>
          </div>
        )}

        {report?.content_check && <PossibleAnswers answers={report.content_check.possible_answers} isOpen={answersOpen} onToggle={() => setAnswersOpen(!answersOpen)} />}
        {report?.investigation && <PossibilitiesDistribution possibilities={report.investigation.possibilities} isOpen={possibilitiesOpen} onToggle={() => setPossibilitiesOpen(!possibilitiesOpen)} />}
        {report && <ClaimList claims={report.claim_results} snapshots={report.evidence_snapshots} isOpen={claimsOpen} onToggle={() => setClaimsOpen(!claimsOpen)} filter={claimFilter} onFilterChange={setClaimFilter} />}
        {report && <details className="result-method"><summary>核查方法与评分细节</summary><CredibilityHeader report={report} reportProvenance={reportProvenance} />{report.risks.length > 1 && <ul className="result-method__risks">{report.risks.slice(1).map((risk, i) => <li key={`${risk}-${i}`}>{risk}</li>)}</ul>}</details>}
        {report && runState?.status === "completed" && <RecheckPanel key={runId} report={report} disabled={isStreaming} onSubmit={handleRecheck} />}
        {report && <EvidenceList evidence={evidence} isOpen={evidenceOpen} onToggle={() => setEvidenceOpen(!evidenceOpen)} report={report} onRevealClaim={revealClaim} />}
        {report && <RetrievalHitsList hits={retrievalOnlyHits} snapshots={report.evidence_snapshots} isOpen={retrievalHitsOpen} onToggle={() => setRetrievalHitsOpen(!retrievalHitsOpen)} />}
        {report && (
          <TimelineSection
            timeline={report.timeline}
            omission={report.pipeline_trace?.steps.find((step) =>
              step.stage_key === "timeline_building" && step.details?.includes("enrichment_budget_limited"),
            )?.summary}
            isOpen={timelineOpen}
            onToggle={() => setTimelineOpen(!timelineOpen)}
          />
        )}
        {runMetrics && <RunMetricsPanel metrics={runMetrics} isOpen={metricsOpen} onToggle={() => setMetricsOpen(!metricsOpen)} />}
        {runId && !isStreaming && (report || (runState && ["completed", "failed", "cancelled", "interrupted"].includes(runState.status))) && <AgentSpanTree key={`${runId}:${runState?.status ?? "report"}`} runId={runId} isOpen={agentSpanTreeOpen} onToggle={() => setAgentSpanTreeOpen(!agentSpanTreeOpen)} />}
        <TraceTimeline traceSteps={traceSteps} isStreaming={currentStage} traceOpen={traceOpen} onToggleTrace={() => setTraceOpen(!traceOpen)} />
      </div>
    </main>
  );

  return (
    <>
      <div role="status" aria-live="polite" aria-atomic="true" style={{ position: "absolute", width: 1, height: 1, overflow: "hidden", clipPath: "inset(50%)", whiteSpace: "nowrap" }}>{announcement}</div>
      {result || <SearchInput inputValue={inputValue} onInputChange={(value) => { setInputValue(value); setDemoInput(null); }}
        onSubmit={() => void handleSubmit(activeMode)} mode={activeMode} onModeChange={setActiveMode}
        models={models} selectedModel={selectedModel} defaultModel={serverDefaultModel} onModelChange={setSelectedModel} isStreaming={isStreaming}
        demoCases={idleDemoCases} isDemoInput={demoInput !== null && inputValue === demoInput}
        onSelectExample={(d) => { setInputValue(d.sample_input); setDemoInput(d.sample_input); }}
        backendState={backendState}
        searchSources={searchSources} activeSources={activeSources} onToggleSource={handleToggleSource} />}
    </>
  );
}
