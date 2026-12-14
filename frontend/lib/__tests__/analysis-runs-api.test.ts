import { afterEach, describe, expect, it, vi } from "vitest";
import { retrievalOnlyIndices } from "@/components/analyze-page";
import { describeDiagnosticOutcome, describeHit } from "@/components/run-diagnostics";
import {
  createAnalysisRun,
  getAnalysisRun,
  getRunDiagnostics,
  parseAnalysisRun,
  parseAnalysisRunEvent,
  resumeAnalysisRun,
  streamAnalysisRunEvents,
  recheckAnalysisRun,
  cancelAnalysisRun,
  getAnalysisRunHistory,
  getAnalysisRunChanges,
  parseReport,
} from "@/lib/api-client";

const runId = "a".repeat(32);
const snapshot = {
  run_id: runId, status: "running", mode: "deep", last_event_id: 2,
  created_at: "2026-09-13T00:00:00Z", updated_at: "2026-09-13T00:00:00Z",
  input_preview: "待核查", raw_input: "待核查的问题", report: null, error: null, resumable: false,
};

afterEach(() => { vi.unstubAllGlobals(); });

describe("analysis run API", () => {
  it("reads private diagnostics on demand and distinguishes a rejected index from no observed citation", async () => {
    const hit = { index: 1, fetch: "not_run", packing: "index_only", accepted: 0, rejected: 1, citation: "not_cited" };
    const response = { status: "completed", llm_calls: 1, reserved_tokens: 5, stop_reason: null, observation: {
      first_issue: "id_rejected", retrieval: "completed", raw_results: 1, canonical_results: 1,
      initial_retrieval_ms: 3, fetch_ms: null, synthesis_ms: 6, fetches: 0, fetch_failures: 0, packs: 1,
      blocked_packs: 0, rejected_ids: 1, matched_quotes: 0, unmatched_quotes: 0, unavailable_quotes: 0,
      verdicts: ["insufficient"], hits: [hit],
    } };
    const fetch = vi.fn().mockResolvedValueOnce(Response.json({ ...response, raw_input: "private" }))
      .mockResolvedValueOnce(Response.json({ ...response, observation: null }))
      .mockResolvedValueOnce(Response.json({ ...response, observation: { ...response.observation, first_issue: "private" } }));
    vi.stubGlobal("fetch", fetch);
    await expect(getRunDiagnostics("invalid")).rejects.toThrow("编号无效");
    const diagnostic = await getRunDiagnostics(runId);
    expect(fetch.mock.calls[0]).toEqual([`/api/v1/analysis-runs/${runId}/diagnostics`, expect.objectContaining({ cache: "no-store" })]);
    expect(diagnostic).toEqual(response);
    const first = diagnostic.observation!.hits![0];
    expect(describeHit(first)).toContain("只有索引，没有可引用摘录。编号校验 1 次，通过 0 次，拒绝 1 次");
    expect(describeHit({ ...first, rejected: 0 })).toContain("未观察到编号校验");
    expect(describeHit(first)).toContain("未观察到 Agent 正文抓取工具的结果");
    expect(describeHit(first)).not.toContain("未执行正文抓取");
    expect((await getRunDiagnostics(runId)).observation).toBeNull();
    await expect(getRunDiagnostics(runId)).rejects.toThrow("诊断记录格式无效");
    const ambiguous = { index: 1, fetch: "unknown", packing: "unknown", accepted: null, rejected: null, citation: "unknown" };
    fetch.mockResolvedValueOnce(Response.json({ ...response, observation: { ...response.observation, hits: [ambiguous] } }));
    const unknown = (await getRunDiagnostics(runId)).observation!.hits![0];
    expect(unknown).toEqual(ambiguous);
    expect(describeHit(unknown)).toContain("编号校验归属未知。核查点引用归属未知");
    expect(describeHit(unknown)).not.toContain("未引用");
  });

  it.each([
    ["agent_timeout", "agent_timeout", "Agent 执行超时"],
    ["agent_timeout", "retrieval_empty", "Agent 执行超时"],
    ["agent_timeout", null, "Agent 执行超时"],
    ["deadline_exceeded", "deadline_exceeded", "整轮时间上限"],
    ["user_cancelled", null, "按请求停止"],
    ["call_budget_exhausted", "budget_exhausted", "调用次数上限"],
    ["token_budget_exhausted", "budget_exhausted", "文本处理额度不足"],
    ["private detail", null, "原因未知"],
    [null, null, "原因未知"],
  ])("describes stop %s independently of first issue %s", async (reason, issue, message) => {
    const response = { status: "cancelled", stop_reason: reason, llm_calls: 0, reserved_tokens: 0, observation: {
      first_issue: issue, retrieval: "not_run", raw_results: null, canonical_results: null,
      initial_retrieval_ms: null, fetch_ms: null, synthesis_ms: null, fetches: 0, fetch_failures: 0,
      packs: 0, blocked_packs: 0, rejected_ids: 0, matched_quotes: null, unmatched_quotes: null,
      unavailable_quotes: null, verdicts: null, hits: null,
    } };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json(response))
      .mockResolvedValueOnce(Response.json({ ...response, observation: null })));
    const data = await getRunDiagnostics(runId);
    expect(data.stop_reason).toBe(reason === "private detail" ? "unknown" : reason);
    expect(data.observation?.first_issue).toBe(issue);
    const summary = describeDiagnosticOutcome(data);
    if (issue === "retrieval_empty") expect(summary).toContain("检索没有可用命中");
    const legacy = describeDiagnosticOutcome(await getRunDiagnostics(runId));
    expect(legacy).toContain("没有本次执行的完整诊断记录");
    for (const text of [summary, legacy]) {
      expect(text).toContain(message);
      expect(text).not.toMatch(/未观察到异常|private/);
    }
  });

  it("keeps the real uncited positions for hits sharing a URL or summary", () => {
    const first = { url: "https://example.org/one", title: "甲", snippet: "摘要", published_at: "2026-09-04" };
    const hits = [first, { ...first, title: "乙" }, { ...first, snippet: "" }, { ...first, published_at: "2026-09-03" }];
    const report = parseReport({ retrieval_hits: hits, sources: [first], claim_results: [{ claim: "合成", evidence: [first] }] });
    expect(retrievalOnlyIndices(report)).toEqual([1, 2, 3]);
    expect(retrievalOnlyIndices({ ...report, sources: [], claim_results: [] })).toEqual([0, 1, 2, 3]);
    expect(retrievalOnlyIndices(parseReport({ retrieval_hits: [first, first], claim_results: [{ claim: "合成", evidence: [first] }] }))).toEqual([]);
  });

  it("preserves changed source URLs independently of verdict changes and defaults old comparisons", async () => {
    const comparison = { run_id: runId, parent_run_id: "b".repeat(32), changes: [], added_source_urls: [], removed_source_urls: [] };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json({ ...comparison, changed_source_urls: ["https://example.org/source", 123] }))
      .mockResolvedValueOnce(Response.json(comparison)));
    expect((await getAnalysisRunChanges(runId)).changed_source_urls).toEqual(["https://example.org/source"]);
    expect((await getAnalysisRunChanges(runId)).changed_source_urls).toEqual([]);
  });
  it("sends the selected scope and idempotency key then loads versions and changes by GET", async () => {
    const request = { claim_indices: [1], source_urls: ["https://example.org/source"], note: "补证", request_id: "12345678-1234-1234-1234-123456789abc" };
    const child = { ...snapshot, parent_run_id: "b".repeat(32), root_run_id: "b".repeat(32), revision: 2, review_claim_indices: [1], review_note: "补证" };
    const comparison = { run_id: runId, parent_run_id: child.parent_run_id, changes: [{ claim: "未选事项", kind: "not_rechecked", before_verdict: "supported", after_verdict: null, added_evidence_urls: [], removed_evidence_urls: [] }], added_source_urls: [], removed_source_urls: [] };
    const fetchMock = vi.fn().mockResolvedValueOnce(Response.json(child))
      .mockResolvedValueOnce(Response.json({ ...child, status: "cancelled", cancel_requested: true }))
      .mockResolvedValueOnce(Response.json({ root_run_id: child.root_run_id, revisions: [child] }))
      .mockResolvedValueOnce(Response.json(comparison));
    vi.stubGlobal("fetch", fetchMock);
    expect(await recheckAnalysisRun(runId, request)).toMatchObject({ revision: 2, review_claim_indices: [1] });
    expect(await cancelAnalysisRun(runId)).toMatchObject({ status: "cancelled", cancel_requested: true });
    expect((await getAnalysisRunHistory(runId)).revisions[0]).toMatchObject({ revision: 2 });
    expect(await getAnalysisRunChanges(runId)).toEqual({ ...comparison, changed_source_urls: [] });
    expect(fetchMock.mock.calls[0]).toEqual([`/api/v1/analysis-runs/${runId}/recheck`, expect.objectContaining({ method: "POST", body: JSON.stringify(request) })]);
    expect(fetchMock.mock.calls[1][0]).toContain("/cancel");
    expect(fetchMock.mock.calls.slice(2).map((call) => call[1].method)).toEqual([undefined, undefined]);
  });

  it("keeps structured evidence gaps and safely ignores unknown dimensions", () => {
    const report = parseReport({ claim_results: [{ claim: "免费", evidence_gaps: [{ dimension: "price", description: "缺票价公告", suggested_queries: ["门票价格"] }, { dimension: "unknown" }] }] });
    expect(report.claim_results[0].evidence_gaps).toEqual([{ dimension: "price", description: "缺票价公告", suggested_queries: ["门票价格"] }]);
  });
  it("uses the create, read and explicit resume routes", async () => {
    const fetchMock = vi.fn().mockImplementation(async () => Response.json(snapshot));
    vi.stubGlobal("fetch", fetchMock);
    const request = { raw_input: "private input", input_type: "auto" as const };
    await createAnalysisRun(request);
    const controller = new AbortController();
    await getAnalysisRun(runId, controller.signal);
    await resumeAnalysisRun(runId);
    expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/analysis-runs");
    expect(fetchMock.mock.calls[0][1]).toMatchObject({ method: "POST", body: JSON.stringify(request) });
    expect(fetchMock.mock.calls[1][0]).toBe(`/api/v1/analysis-runs/${runId}`);
    expect(fetchMock.mock.calls[1][1].signal).toBe(controller.signal);
    expect(fetchMock.mock.calls[2][0]).toBe(`/api/v1/analysis-runs/${runId}/resume`);
    expect(fetchMock.mock.calls[2][1].method).toBe("POST");
  });

  it("rejects malformed ids and hides raw server failures", async () => {
    expect(() => parseAnalysisRun({ ...snapshot, run_id: "../secret" })).toThrow("任务响应格式无效");
    expect(() => getAnalysisRun("../secret")).toThrow("任务编号无效");
    expect(() => resumeAnalysisRun("../secret")).toThrow("任务编号无效");
    expect(parseAnalysisRun({ ...snapshot, status: "failed", error: "secret credentials" }).error).not.toContain("secret");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("private traceback", { status: 500 })));
    await expect(getAnalysisRun(runId)).rejects.toThrow("暂时无法读取核查任务");
  });

  it("retains the full original input separately from the shortened preview", () => {
    const rawInput = "需要完整核查的原始问题。".repeat(30);
    const parsed = parseAnalysisRun({ ...snapshot, raw_input: rawInput, input_preview: rawInput.slice(0, 140) });
    expect(parsed.raw_input).toBe(rawInput);
    expect(parsed.raw_input.length).toBeGreaterThan(parsed.input_preview.length);
  });

  it("parses event envelopes and permits future event types without losing the cursor", () => {
    expect(parseAnalysisRunEvent({ type: "heartbeat" })).toBeNull();
    expect(parseAnalysisRunEvent({ event_id: 4, event: { type: "future" } })).toEqual({ event_id: 4, event: null });
    expect(parseAnalysisRunEvent({ event_id: 5, event: { type: "error", message: "private traceback", details: ["secret"] } })?.event).toMatchObject({
      message: "此次核查未能完成。", details: [],
    });
    expect(() => parseAnalysisRunEvent({ event_id: 0, event: { type: "complete" } })).toThrow("事件格式无效");
    expect(() => parseAnalysisRunEvent({ event_id: 1.5, event: {} })).toThrow("事件格式无效");
  });

  it("reads split UTF-8, heartbeat and trailing envelopes with a GET cursor", async () => {
    const text = [
      JSON.stringify({ type: "heartbeat" }),
      JSON.stringify({ type: "heartbeat", run_id: "b".repeat(32) }),
      JSON.stringify({ type: "heartbeat", run_id: runId }),
      JSON.stringify({ event_id: 3, event: { type: "stage", title: "核查中", status: "running" } }),
      JSON.stringify({ event_id: 4, event: { type: "complete", success: true } }),
    ].join("\n");
    const bytes = new TextEncoder().encode(text);
    const response = new Response(new ReadableStream({
      start(controller) {
        for (let index = 0; index < bytes.length; index += 5) controller.enqueue(bytes.slice(index, index + 5));
        controller.close();
      },
    }));
    const fetchMock = vi.fn().mockResolvedValue(response);
    vi.stubGlobal("fetch", fetchMock);
    const onEvent = vi.fn();
    const onHeartbeat = vi.fn();
    await streamAnalysisRunEvents(runId, 2, onEvent, new AbortController().signal, onHeartbeat);
    expect(onHeartbeat).toHaveBeenCalledTimes(1);
    expect(onEvent).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[0][0]).toBe(`/api/v1/analysis-runs/${runId}/events?after=2`);
    expect(fetchMock.mock.calls[0][1].method).toBeUndefined();
    expect(onEvent).toHaveBeenNthCalledWith(1, 3, expect.objectContaining({ title: "核查中" }));
    expect(onEvent).toHaveBeenNthCalledWith(2, 4, expect.objectContaining({ type: "complete", success: true }));
  });

  it("cancels a pending read when the subscription is aborted", async () => {
    const cancel = vi.fn();
    const fetchMock = vi.fn().mockResolvedValue(new Response(new ReadableStream({ cancel })));
    vi.stubGlobal("fetch", fetchMock);
    const onEvent = vi.fn();
    const controller = new AbortController();
    const stream = streamAnalysisRunEvents(runId, 0, onEvent, controller.signal);
    const aborted = expect(stream).rejects.toMatchObject({ name: "AbortError" });
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalled());
    controller.abort();
    await aborted;
    expect(cancel).toHaveBeenCalledTimes(1);
    expect(onEvent).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
