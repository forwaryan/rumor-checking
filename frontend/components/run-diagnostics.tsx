"use client";

import { useEffect, useState } from "react";
import { ApiClientError, getRunDiagnostics } from "@/lib/api-client";
import type { AnalysisRun, AnalysisRunDiagnostics, EvidenceHitObservation } from "@/types/report";

const issues = {
  retrieval_failed: "检索失败", retrieval_partial: "部分检索失败", retrieval_empty: "检索没有可用命中",
  fetch_failed: "Agent 正文抓取工具未取得正文", pack_over_budget: "装包超出上下文预算", id_rejected: "引用编号未通过校验",
  synthesis_warning: "综合判定发出警告", quote_unmatched: "引文与快照不符", quote_unavailable: "缺少可核对的快照",
  run_failed: "任务失败，具体环节未知", budget_exhausted: "模型预算耗尽",
  agent_timeout: "Agent 执行超时", deadline_exceeded: "整轮核查达到时间上限",
};
const packing = {
  not_run: "未执行综合装包", summary: "装入摘要", body: "装入正文片段", both: "装入摘要和正文片段",
  index_only: "只有索引，没有可引用摘录", over_budget: "预算不足，未装入摘录", mixed: "多批装包情况不同", unknown: "装包情况未知",
};
const fetchStatus = {
  not_run: "未观察到 Agent 正文抓取工具的结果", failed: "Agent 正文抓取工具未取得正文",
  completed: "Agent 正文抓取工具已取得正文", unknown: "Agent 工具抓取情况未知",
};
const citation = { cited: "核查点已引用", not_cited: "核查点未引用", unknown: "核查点引用归属未知" };
const retrieval = { not_run: "未执行", completed: "完成", failed: "失败", partial: "部分完成", empty: "没有可用命中", unknown: "未知" };

export function describeRunStop(reason: string | null) {
  switch (reason) {
    case "agent_timeout": return "本次核查因 Agent 执行超时停止。";
    case "deadline_exceeded": return "本次核查达到整轮时间上限，已停止。";
    case "user_cancelled": return "核查已按请求停止。";
    case "call_budget_exhausted": return "本次核查达到模型调用次数上限，已停止。";
    case "token_budget_exhausted": return "本次核查因模型文本处理额度不足而停止。";
    default: return null;
  }
}

export function describeDiagnosticOutcome(data: AnalysisRunDiagnostics) {
  const { status, stop_reason, observation } = data;
  const stop = status === "cancelled" || stop_reason !== null
    ? describeRunStop(stop_reason) ?? "核查已停止，原因未知。" : "";
  if (!observation) return `${stop}没有本次执行的完整诊断记录。`;
  const issue = observation.first_issue;
  if (issue && issue !== stop_reason) return `首次观察到的异常为${issues[issue]}。${stop}`;
  return stop || (status === "completed" ? "未观察到异常。" : "未记录到具体异常。");
}

export function describeHit(hit: EvidenceHitObservation) {
  const { accepted, rejected } = hit;
  const check = accepted === null || rejected === null ? "编号校验归属未知"
    : accepted + rejected === 0 ? "未观察到编号校验"
    : `编号校验 ${accepted + rejected} 次，通过 ${accepted} 次，拒绝 ${rejected} 次`;
  return [fetchStatus[hit.fetch], packing[hit.packing], check, citation[hit.citation]].join("。") + "。";
}

export function RunDiagnostics({ run, uncitedIndices }: { run: AnalysisRun; uncitedIndices: number[] }) {
  const [open, setOpen] = useState(false);
  const [data, setData] = useState<AnalysisRunDiagnostics | null>(null);
  const [error, setError] = useState("");
  const { run_id: id, status } = run;
  const pending = status === "running" || status === "queued";
  useEffect(() => {
    setData(null);
    setError("");
    if (!open || pending) return;
    const controller = new AbortController();
    getRunDiagnostics(id, controller.signal).then((value) => {
      if (!controller.signal.aborted) setData(value);
    }).catch((cause) => {
      if (!controller.signal.aborted) setError(cause instanceof ApiClientError && cause.status === 404
        ? "未找到本次诊断，记录可能已过期。" : "暂时无法读取诊断，收起后可重试。");
    });
    return () => controller.abort();
  }, [id, status, pending, open]);
  const current = data?.status === status ? data : null;
  const o = current?.observation;
  const outcome = current ? describeDiagnosticOutcome(current) : "没有本次执行的完整诊断记录。";
  return <details className="review-panel" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary>本次核查编号与证据诊断</summary>
    <p>选中即可复制。此编号可访问同一事项的私有报告，请勿公开。</p>
    <input aria-label="本次私有核查编号" readOnly value={id} onFocus={event => event.currentTarget.select()}
      style={{ width: "36ch", maxWidth: "100%", fontFamily: "monospace", userSelect: "all" }} />
    {open && <div aria-live="polite">
      {pending ? <p>核查结束后可查看诊断。</p> : error ? <p>{error}</p> : !data ? <p>正在读取诊断…</p> : !o ?
        <p>{outcome}</p> : <>
          <p>{outcome}检索{retrieval[o.retrieval]}，去重后累计 {o.canonical_results ?? "未知"} 条。Agent 正文抓取工具返回 {o.fetches} 次，失败 {o.fetch_failures} 次。装包 {o.packs} 次，整包超预算 {o.blocked_packs} 次。拒绝引用编号 {o.rejected_ids} 次。</p>
          <p>抓取统计只覆盖 Agent 正文抓取工具，含缓存命中。补证链接可能已单独读取正文。</p>
          <p>首轮检索 {o.initial_retrieval_ms ?? "—"} ms，Agent 抓取阶段 {o.fetch_ms ?? "—"} ms，综合判定 {o.synthesis_ms ?? "—"} ms。模型调用预留 {data.llm_calls} 次。</p>
          {o.matched_quotes !== null && <p>快照核对通过 {o.matched_quotes} 条，不匹配 {o.unmatched_quotes} 条，无法核对 {o.unavailable_quotes} 条。</p>}
          {o.hits?.map(hit => {
            const position = uncitedIndices.indexOf(hit.index - 1) + 1;
            return <p key={hit.index}><strong>命中 #{hit.index}{position > 0 && `（未采信列表第 ${position} 条）`}</strong>　{describeHit(hit)}</p>;
          })}
        </>}
    </div>}
  </details>;
}
