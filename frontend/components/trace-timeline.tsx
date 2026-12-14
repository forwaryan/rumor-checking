"use client";

import React, { useEffect, useState } from "react";
import type { PipelineTrace, TraceStep } from "@/types/report";
import {
  elapsedSince,
  formatDuration,
  formatLlmText,
  humanizeLlmText,
  initialRetrievalTiming,
  parallelWallClockMs,
  sumChildDurationsMs,
} from "@/lib/trace-steps";
import { extractModelFromTitle, estimateTokens, getLlmStatusLabel, tryParseClaims, type ParsedClaim } from "@/lib/trace-utils";

/** Header row showing model, status, and token estimate for an LLM call */
function LlmCallMeta({ title, status, response }: { title: string; status: string; response: string | null }) {
  const model = extractModelFromTitle(title);
  const tokens = estimateTokens(response);
  const statusLabel = getLlmStatusLabel(status);
  return (
    <div className="exec-llm__meta">
      {model && <span className="exec-llm__meta-model">{model}</span>}
      <span className={`exec-llm__meta-badge exec-llm__meta-badge--${statusLabel}`}>
        {statusLabel === "completed" ? "completed" : statusLabel === "warning" ? "warning" : statusLabel === "error" ? "error" : "running"}
      </span>
      {tokens !== null && <span className="exec-llm__meta-tokens">~{tokens} tokens</span>}
    </div>
  );
}

/** Compact summary when response is a claims JSON array */
function LlmClaimsSummary({ claims }: { claims: ParsedClaim[] }) {
  return (
    <div className="exec-llm__claims-summary">
      <span className="exec-llm__claims-summary-count">产出 {claims.length} 条 claims:</span>
      <span className="exec-llm__claims-summary-list">
        {claims.map((c, i) => (
          <span key={i} className="exec-llm__claims-summary-item">
            <span className={`exec-llm__verdict-badge exec-llm__verdict-badge--${c.verdict}`}>
              {c.verdict === "supported" ? "属实" : c.verdict === "refuted" ? "不实" : c.verdict === "conflicting" ? "矛盾" : "不足"}
            </span>
            <span className="exec-llm__claims-summary-text">{c.claim}</span>
          </span>
        ))}
      </span>
    </div>
  );
}

// One prompt-or-response block with 人类可读 / 原始 JSON tabs.
function LlmTextBlock({ stageKey, role, text }: { stageKey: string; role: "prompt" | "response" | "system"; text: string }) {
  const [view, setView] = useState<"human" | "json">("human");
  const [systemOpen, setSystemOpen] = useState(false);
  if (role === "system") {
    return (
      <div className="exec-llm__block exec-llm__block--system">
        <button type="button" className="exec-llm__head" onClick={() => setSystemOpen(!systemOpen)} aria-expanded={systemOpen}>
          <span className="exec-llm__label exec-llm__label--s">系统指令</span>
          <span className={`section-card__arrow${systemOpen ? " section-card__arrow--open" : ""}`} aria-hidden="true">&#9660;</span>
        </button>
        {systemOpen && <pre className="exec-llm__text">{text}</pre>}
      </div>
    );
  }
  const label = role === "prompt" ? "提问模型" : "模型回答";
  const body = view === "human" ? humanizeLlmText(stageKey, role, text) : formatLlmText(text);
  return (
    <div className={`exec-llm__block exec-llm__block--${role}`}>
      <div className="exec-llm__head">
        <span className={`exec-llm__label exec-llm__label--${role === "prompt" ? "q" : "a"}`}>{label}</span>
        <div className="exec-llm__tabs">
          <button
            type="button"
            className={`exec-llm__tab${view === "human" ? " exec-llm__tab--active" : ""}`}
            onClick={() => setView("human")}
          >
            人类可读
          </button>
          <button
            type="button"
            className={`exec-llm__tab${view === "json" ? " exec-llm__tab--active" : ""}`}
            onClick={() => setView("json")}
          >
            原始 JSON
          </button>
        </div>
      </div>
      <pre className="exec-llm__text">{body}</pre>
    </div>
  );
}

/** Compute the total wall-clock duration of the run. */
function computeTotalMs(steps: TraceStep[]): number | null {
  let earliestStart = Infinity;
  let latestEnd = -Infinity;
  let anyRunning = false;
  const walk = (s: TraceStep) => {
    const start = Date.parse(s.startedAt ?? "");
    if (Number.isFinite(start)) earliestStart = Math.min(earliestStart, start);
    if (s.endedAt) {
      const end = new Date(s.endedAt).getTime();
      if (Number.isFinite(end)) latestEnd = Math.max(latestEnd, end);
    } else {
      anyRunning = true;
    }
    s.children.forEach(walk);
  };
  steps.forEach(walk);
  const total = anyRunning || earliestStart === Infinity || latestEnd === -Infinity ? null : latestEnd - earliestStart;
  return total;
}

const statusLabels = { running: "进行中", completed: "完成", warning: "降级", skipped: "跳过", error: "出错" };

/** Render a step with its start offset, duration, and expandable details. */
function GanttRow({
  step,
  isChild,
  fastestSiblingKey,
  slowestSiblingKey,
  nowMs,
  expanded,
  onToggle,
}: {
  step: TraceStep;
  isChild: boolean;
  fastestSiblingKey?: string;
  slowestSiblingKey?: string;
  nowMs: number;
  expanded: boolean;
  onToggle: () => void;
}) {
  // Duration for display. If the step hasn't ended yet, either count from
  // startedAt to now (live tick) or show "—".
  const liveMs = step.durationMs ?? (step.status === "running" && step.startedAt ? elapsedSince(step.startedAt, nowMs) : null);
  const durationLabel = formatDuration(liveMs);

  const isParallelParent = step.isParallelGroup && step.children.length > 0;
  const wallClock = isParallelParent ? parallelWallClockMs(step.children) : null;
  const sumChildren = isParallelParent ? sumChildDurationsMs(step.children) : 0;
  const savedMs = isParallelParent && wallClock !== null && sumChildren > wallClock ? sumChildren - wallClock : 0;

  const speedMark =
    isChild && step.stageKey === fastestSiblingKey
      ? { label: "最快", cls: "gantt-mark--fast" }
      : isChild && step.stageKey === slowestSiblingKey
        ? { label: "最慢", cls: "gantt-mark--slow" }
        : null;

  return (
    <div className={`gantt-row gantt-row--${step.status}${isChild ? " gantt-row--child" : " gantt-row--parent"}${isParallelParent ? " gantt-row--group" : ""}`}>
      <button type="button" className="gantt-row__head" onClick={onToggle} aria-expanded={expanded}>
        <span className="gantt-row__label-block">
          <span className={`gantt-row__caret${expanded ? " gantt-row__caret--open" : ""}`} aria-hidden="true">▸</span>
          <span className="gantt-row__label">{step.label}</span>
          <span className={`gantt-row__status gantt-row__status--${step.status}`}>
            {statusLabels[step.status]}
          </span>
          {speedMark && <span className={`gantt-mark ${speedMark.cls}`}>{speedMark.label}</span>}
        </span>
        <span className="gantt-row__timing">
          {step.offsetMs != null && <span className="gantt-row__offset">开始 +{formatDuration(step.offsetMs)}</span>}
          <span className="gantt-row__duration">{step.status === "running" ? "已运行 " : "耗时 "}{durationLabel}</span>
        </span>
      </button>

      {expanded && (
        <div className="gantt-row__body">
          {isParallelParent && wallClock !== null && (
            <div className="gantt-row__parallel-hint">
              并行 {step.children.length} 路 · 合计 {formatDuration(sumChildren)} · 实际 {formatDuration(wallClock)}
              {savedMs > 0 && <span className="gantt-row__saved"> · 并行节省 {formatDuration(savedMs)}</span>}
            </div>
          )}
          {step.did && <div className="exec-step__did">{step.did}</div>}
          {step.inputs.length > 0 && (
            <div className="exec-step__kvs">
              {step.inputs.map((kv) => (
                <div key={`in-${kv.key}`} className="exec-kv exec-kv--in">
                  <span className="exec-kv__label">{kv.label}</span>
                  <span className="exec-kv__value">{kv.value}</span>
                </div>
              ))}
            </div>
          )}
          {step.outputs.length > 0 && (
            <div className="exec-step__kvs">
              {step.outputs.map((kv) => (
                <div key={`out-${kv.key}`} className="exec-kv exec-kv--out">
                  <span className="exec-kv__label">{kv.label}</span>
                  <span className="exec-kv__value">{kv.value}</span>
                </div>
              ))}
            </div>
          )}
          {step.note && <div className="exec-step__note">{step.note}</div>}
          {step.llmCalls.length > 0 && (
            <div className="exec-step__llm">
              {step.llmCalls.map((call, k) => {
                const parsedClaims = tryParseClaims(call.response);
                return (
                  <div key={`llm-${k}`} className="exec-llm">
                    <LlmCallMeta title={call.title} status={call.status} response={call.response} />
                    {call.system && <LlmTextBlock stageKey={step.stageKey} role="system" text={call.system} />}
                    {call.prompt && <LlmTextBlock stageKey={step.stageKey} role="prompt" text={call.prompt} />}
                    {call.response && <LlmTextBlock stageKey={step.stageKey} role="response" text={call.response} />}
                    {parsedClaims && parsedClaims.length > 0 && <LlmClaimsSummary claims={parsedClaims} />}
                  </div>
                );
              })}
            </div>
          )}
          {step.subEvents.length > 0 && (
            <div className="exec-step__subs">
              {step.subEvents.map((sub, j) => (
                <div key={`sub-${j}`} className={`exec-sub exec-sub--${sub.level ?? sub.status}`}>
                  <span className="exec-sub__title">{sub.title}</span>
                  {sub.summary && <span className="exec-sub__summary">{sub.summary}</span>}
                  {sub.details && sub.details.length > 0 && (
                    <div className="exec-sub__details">
                      {sub.details.map((d, di) => (
                        <span key={di} className="exec-sub__detail">{d}</span>
                      ))}
                    </div>
                  )}
                  {sub.results && sub.results.length > 0 && (
                    <div className="exec-hits">
                      {sub.results.map((hit, h) => (
                        <div key={`hit-${h}`} className="exec-hit">
                          <div className="exec-hit__meta">
                            <span className={`exec-hit__tier exec-hit__tier--${hit.source_tier}`}>{hit.source_tier}</span>
                            <span className="exec-hit__source">{hit.source_name}</span>
                            {hit.published_at && <span className="exec-hit__date">{hit.published_at.slice(0, 10)}</span>}
                          </div>
                          <div className="exec-hit__title">
                            {hit.url ? <a href={hit.url} target="_blank" rel="noreferrer">{hit.title}</a> : hit.title}
                          </div>
                          {hit.snippet && <div className="exec-hit__snippet">{hit.snippet}</div>}
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export interface TraceTimelineProps {
  traceSteps: TraceStep[];
  pipelineTrace?: PipelineTrace | null;
  isStreaming: boolean;
  traceOpen: boolean;
  onToggleTrace: () => void;
}

export function TraceTimeline({ traceSteps, pipelineTrace, isStreaming, traceOpen, onToggleTrace }: TraceTimelineProps) {
  // Refresh elapsed time while the run is streaming.
  const [nowMs, setNowMs] = useState<number>(() => Date.now());
  useEffect(() => {
    if (!isStreaming) return;
    const id = window.setInterval(() => setNowMs(Date.now()), 250);
    return () => window.clearInterval(id);
  }, [isStreaming]);

  // Per-row expand state, keyed by stageKey. Parents default expanded, leaves
  // default collapsed (so the timeline reads as an overview at a glance).
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const isRowExpanded = (step: TraceStep): boolean => {
    if (step.stageKey in expanded) return expanded[step.stageKey];
    return step.children.length > 0 || step.status === "error" || step.status === "warning";
  };
  const toggleRow = (step: TraceStep) => {
    setExpanded((prev) => ({
      ...prev,
      [step.stageKey]: !(step.stageKey in prev ? prev[step.stageKey] : step.children.length > 0 || step.status === "error" || step.status === "warning"),
    }));
  };

  // Opening a completed run returns the report without subscribing to events.
  const initial = initialRetrievalTiming(pipelineTrace?.steps ?? []);
  const savedTiming = initial && !traceSteps.some(step => step.stageKey === "retrieval_initial") ? (
    <div className="trace-section">
      首轮检索{initial.status && ` · ${statusLabels[initial.status]}`}
      {initial.offset_ms != null && ` · 开始 +${formatDuration(initial.offset_ms)}`} · 耗时 {formatDuration(initial.duration_ms ?? null)}
    </div>
  ) : null;
  if (traceSteps.length === 0) return savedTiming;

  const totalMs = computeTotalMs(traceSteps);
  let effectiveTotal = totalMs;
  if (effectiveTotal === null && isStreaming) {
    const earliestStart = Math.min(
      ...traceSteps.map((s) => Date.parse(s.startedAt ?? "")).filter(Number.isFinite),
    );
    if (Number.isFinite(earliestStart)) {
      effectiveTotal = Math.max(1, nowMs - earliestStart);
    } else {
      effectiveTotal = 1;
    }
  }

  // Count leaves for the header badge.
  const leafCount = traceSteps.reduce((n, s) => n + (s.children.length > 0 ? s.children.length : 1), 0);

  return (
    <div className="trace-section">
      {savedTiming}
      <button type="button" className="trace-toggle" onClick={onToggleTrace} aria-expanded={traceOpen}>
        <span aria-hidden="true">{traceOpen ? "▼" : "▶"}</span>
        <span>
          执行过程 ({leafCount} 步{isStreaming ? " · 进行中" : ""} · 总耗时 {formatDuration(effectiveTotal)})
        </span>
      </button>
      {traceOpen && (
        <div className="gantt-timeline">
          <p className="gantt-hint">按开始顺序显示；并行步骤可展开查看。时间均从本次核查开始计算。</p>
          {traceSteps.map((step, i) => {
            // For parallel groups, pre-compute fastest/slowest child by duration
            // (skip in-progress children so an unfinished branch isn't ranked).
            let fastKey: string | undefined;
            let slowKey: string | undefined;
            if (step.isParallelGroup && step.children.length > 1) {
              const withDur = step.children.filter((c) => c.durationMs !== null);
              if (withDur.length > 1) {
                const sorted = [...withDur].sort((a, b) => (a.durationMs! - b.durationMs!));
                fastKey = sorted[0].stageKey;
                slowKey = sorted[sorted.length - 1].stageKey;
              }
            }
            const parentExpanded = isRowExpanded(step);
            return (
              <div key={`${step.stageKey}-${i}`} className="gantt-group">
                <GanttRow
                  step={step}
                  isChild={false}
                  nowMs={nowMs}
                  expanded={parentExpanded}
                  onToggle={() => toggleRow(step)}
                />
                {parentExpanded && step.children.length > 0 && (
                  <div className="gantt-children">
                    {step.children.map((child, j) => (
                      <GanttRow
                        key={`${child.stageKey}-${j}`}
                        step={child}
                        isChild
                        fastestSiblingKey={fastKey}
                        slowestSiblingKey={slowKey}
                        nowMs={nowMs}
                        expanded={isRowExpanded(child)}
                        onToggle={() => toggleRow(child)}
                      />
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
