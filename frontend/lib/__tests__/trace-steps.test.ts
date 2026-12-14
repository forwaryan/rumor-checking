import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { TraceTimeline } from "@/components/trace-timeline";
import { parseAnalysisRun, parseAnalysisRunEvent, parseReport } from "@/lib/api-client";
import { buildAnalysisRequest, createRunSession } from "@/lib/run-session";
import {
  applyBackendTiming,
  deriveTraceSteps,
  elapsedSince,
  formatDuration,
  formatLlmText,
  humanizeLlmText,
  parallelWallClockMs,
  sumChildDurationsMs,
} from "@/lib/trace-steps";
import type { AnalysisLiveEvent, AnalysisLiveStatus, TraceStep } from "@/types/report";

function stage(
  stage_key: string,
  status: AnalysisLiveStatus,
  summary: string,
  details: string[] = [],
  emitted_at = "2026-03-20T00:00:00Z",
): AnalysisLiveEvent {
  return { type: "stage", stage_key, status, title: stage_key, summary, details, emitted_at } as AnalysisLiveEvent;
}

function retrieval(stage_key: string, query: string, summary: string, emitted_at = "2026-03-20T00:00:01Z"): AnalysisLiveEvent {
  return {
    type: "retrieval",
    stage_key,
    query_label: "q",
    query,
    provider_name: "playwright",
    summary,
    details: [],
    emitted_at,
  } as AnalysisLiveEvent;
}

function log(stage_key: string, level: "info" | "warning" | "error", summary: string): AnalysisLiveEvent {
  return { type: "log", stage_key, title: "log", summary, details: [], level, emitted_at: "2026-03-20T00:00:02Z" } as AnalysisLiveEvent;
}

function apiCall(
  stage_key: string,
  status: AnalysisLiveStatus,
  title: string,
  details: string[],
  emitted_at = "2026-03-20T00:00:03Z",
  call_type = "llm",
): AnalysisLiveEvent {
  return { type: "api_call", stage_key, call_type, status, title, summary: "", details, emitted_at } as AnalysisLiveEvent;
}

function complete(emitted_at = "2026-03-20T00:00:09Z"): AnalysisLiveEvent {
  return { type: "complete", run_id: "r", success: true, summary: "done", emitted_at } as AnalysisLiveEvent;
}

describe("deriveTraceSteps", () => {
  it("groups events by stage and preserves first-seen order", () => {
    const steps = deriveTraceSteps([
      stage("normalize_input", "completed", "整理出初始事件草稿"),
      stage("retrieval_initial", "running", "生成 query plan"),
      stage("retrieval_initial", "completed", "首轮检索已返回结果集"),
    ]);
    expect(steps.map((s) => s.stageKey)).toEqual(["normalize_input", "retrieval_initial"]);
    expect(steps[0].label).toBe("标准化输入");
    expect(steps[1].status).toBe("completed"); // terminal event wins
    expect(steps[1].did).toBe("首轮检索已返回结果集");
  });

  it("splits details into inputs and outputs by known keys", () => {
    const steps = deriveTraceSteps([
      stage("retrieval_initial", "completed", "检索完成", [
        "query=京东 造船",
        "rationale=围绕主体建立主检索",
        "canonical_results=4",
        "evidence_grade=B",
      ]),
    ]);
    const step = steps[0];
    expect(step.inputs.map((kv) => kv.key)).toContain("query");
    expect(step.inputs.map((kv) => kv.key)).toContain("rationale");
    expect(step.outputs.map((kv) => kv.key)).toContain("canonical_results");
    expect(step.outputs.find((kv) => kv.key === "canonical_results")?.value).toBe("4");
  });

  it("attaches retrieval and log sub-events, and surfaces warnings as the step note", () => {
    const steps = deriveTraceSteps([
      stage("retrieval_initial", "running", "执行检索"),
      retrieval("retrieval_initial", "京东 造船", "已返回 4 条去重结果"),
      log("retrieval_initial", "warning", "百度失败，改用 Bing"),
      stage("retrieval_initial", "completed", "检索完成"),
    ]);
    const step = steps[0];
    expect(step.subEvents).toHaveLength(2);
    expect(step.subEvents[0].title).toContain("京东 造船");
    expect(step.note).toBe("百度失败，改用 Bing");
  });

  it("keeps the last step running while the stream is still in flight", () => {
    const steps = deriveTraceSteps([
      stage("normalize_input", "completed", "done"),
      stage("agent_synthesis", "running", "正在综合判断"),
    ]);
    expect(steps[steps.length - 1].status).toBe("running");
    expect(steps[steps.length - 1].endedAt).toBeNull();
  });

  it("ignores events without a stage_key", () => {
    const steps = deriveTraceSteps([
      { type: "session", run_id: "r", trace_id: "t", input_type: "text", summary: "", preview: "", emitted_at: "x" } as AnalysisLiveEvent,
      { type: "complete", run_id: "r", success: true, summary: "done", emitted_at: "x" } as AnalysisLiveEvent,
    ]);
    expect(steps).toHaveLength(0);
  });

  it("pairs an LLM prompt (running) with its response (completed) into one call", () => {
    const steps = deriveTraceSteps([
      stage("agent_synthesis", "running", "正在综合判断"),
      apiCall("agent_synthesis", "running", "调用 Agent synthesis", ["model=DemoModel", "prompt=判断这条消息真假：京东造游轮"]),
      apiCall("agent_synthesis", "completed", "调用 Agent synthesis 返回", ["model=DemoModel", "content_chars=120", "response={\"verdict\":\"insufficient\"}"]),
      stage("agent_synthesis", "completed", "已产出结构化结论"),
    ]);
    const step = steps[0];
    expect(step.llmCalls).toHaveLength(1);
    expect(step.llmCalls[0].prompt).toContain("京东造游轮");
    expect(step.llmCalls[0].response).toContain("insufficient");
    expect(step.llmCalls[0].status).toBe("completed");
    // prompt/response must NOT leak into the generic kv rows
    expect(step.inputs.find((kv) => kv.key === "prompt")).toBeUndefined();
    expect(step.outputs.find((kv) => kv.key === "response")).toBeUndefined();
  });

  it("captures the system prompt on an LLM call", () => {
    const steps = deriveTraceSteps([
      stage("agent_synthesis", "running", "正在综合判断"),
      apiCall("agent_synthesis", "running", "调用 Agent synthesis", [
        "model=DemoModel",
        "system=你是核查后端的综合判定阶段。CLAIM DECOMPOSITION 规则...",
        "prompt=判断这条消息真假：京东造游轮",
      ]),
      apiCall("agent_synthesis", "completed", "调用 Agent synthesis 返回", ["response={\"claims\":[]}"]),
    ]);
    const step = steps[0];
    expect(step.llmCalls[0].system).toContain("CLAIM DECOMPOSITION");
    // system must NOT leak into the generic kv rows either
    expect(step.inputs.find((kv) => kv.key === "system")).toBeUndefined();
    expect(step.outputs.find((kv) => kv.key === "system")).toBeUndefined();
  });

  it("shows each retry attempt as its own call with its raw output", () => {
    // A truncated first attempt (warning) then an accepted retry (completed) must
    // surface as TWO llmCalls, so the trace shows what each attempt returned.
    const steps = deriveTraceSteps([
      stage("agent_synthesis", "running", "正在综合判断"),
      apiCall("agent_synthesis", "running", "调用 Agent synthesis", ["prompt=判断真假", "system=sys"]),
      apiCall("agent_synthesis", "warning", "调用 Agent synthesis 返回", ["outcome=unparseable", "response={ \"event\": { \"summary\": \"拼"]),
      apiCall("agent_synthesis", "running", "调用 Agent synthesis（重试 1）", ["prompt=判断真假", "system=sys"]),
      apiCall("agent_synthesis", "completed", "调用 Agent synthesis（重试 1） 返回", ["outcome=accepted", "response={\"claims\":[{\"claim\":\"c\"}]}"]),
    ]);
    const step = steps[0];
    expect(step.llmCalls).toHaveLength(2);
    expect(step.llmCalls[0].response).toContain("拼");
    expect(step.llmCalls[0].status).toBe("warning");
    expect(step.llmCalls[1].response).toContain("claims");
    expect(step.llmCalls[1].status).toBe("completed");
  });

  it("resolves a log-only step (agent_orchestrator) once the run completes", () => {
    // agent_orchestrator only emits a log, never a terminal stage event — it must
    // not hang at 进行中 after the run ends.
    const steps = deriveTraceSteps([
      log("agent_orchestrator", "info", "Agent orchestrator 接管本次分析。"),
      stage("agent_synthesis", "completed", "done"),
      complete(),
    ]);
    const orch = steps.find((s) => s.stageKey === "agent_orchestrator")!;
    expect(orch.status).toBe("completed");
    expect(orch.endedAt).not.toBeNull();
  });

  it("resolves a stuck step to its worst sub-event outcome", () => {
    const steps = deriveTraceSteps([
      apiCall("agent_planner", "running", "调用 planner", ["prompt=x"]),
      log("agent_planner", "warning", "planner 返回非法动作，退回规则 planner。"),
      complete(),
    ]);
    const planner = steps.find((s) => s.stageKey === "agent_planner")!;
    expect(planner.status).toBe("warning");
  });

  it("keeps a log-only step running while the stream is still in flight", () => {
    // No complete/error/report event yet -> do not force-resolve.
    const steps = deriveTraceSteps([log("agent_orchestrator", "info", "接管中")]);
    expect(steps[0].status).toBe("running");
    expect(steps[0].endedAt).toBeNull();
  });

  it("collapses a running+completed retrieval pair into one ordered sub-event", () => {
    // Concurrent retrieval emits each query as running (from a worker) then
    // completed, and threads interleave — the trace must show one entry per query,
    // in time order, in its final state.
    const steps = deriveTraceSteps([
      stage("retrieval_initial", "running", "执行检索"),
      retrieval("retrieval_initial", "query B", "B running", "2026-03-20T00:00:05Z"),
      retrieval("retrieval_initial", "query A", "A running", "2026-03-20T00:00:02Z"),
      stage("retrieval_initial", "completed", "检索完成"),
      complete(),
    ]);
    const step = steps[0];
    // retrieval sub-events already arrive as "completed"; distinct queries stay
    // distinct, and they are ordered by emit time (A before B).
    expect(step.subEvents).toHaveLength(2);
    expect(step.subEvents[0].title).toContain("query A");
    expect(step.subEvents[1].title).toContain("query B");
  });

  it("folds a running api_call sub-event into its terminal event", () => {
    const steps = deriveTraceSteps([
      stage("retrieval_initial", "running", "执行检索"),
      apiCall("retrieval_initial", "running", "百度检索（HTTP 抓取）", ["query=x"], "2026-03-20T00:00:02Z", "http"),
      apiCall("retrieval_initial", "completed", "百度检索（HTTP 抓取）", ["count=4"], "2026-03-20T00:00:04Z", "http"),
      stage("retrieval_initial", "completed", "检索完成"),
      complete(),
    ]);
    const step = steps[0];
    const httpSubs = step.subEvents.filter((s) => s.title.includes("HTTP 抓取"));
    expect(httpSubs).toHaveLength(1);
    expect(httpSubs[0].status).toBe("completed");
  });
});

describe("formatLlmText", () => {
  it("pretty-prints a compressed one-line JSON response", () => {
    const out = formatLlmText('{"next_action":"investigate","reason":"weak"}');
    expect(out).toContain('"next_action": "investigate"');
    expect(out.split("\n").length).toBeGreaterThan(1);
  });

  it("keeps leading instruction text and pretty-prints the embedded Context JSON", () => {
    const out = formatLlmText('Choose the best action. Context JSON: {"a":1,"b":{"c":2}}');
    expect(out.startsWith("Choose the best action. Context JSON:")).toBe(true);
    expect(out).toContain('"c": 2');
  });

  it("returns plain text unchanged when there is no JSON", () => {
    expect(formatLlmText("just some text")).toBe("just some text");
  });

  it("falls back to the raw string when the JSON is malformed", () => {
    const broken = "prefix {not valid json";
    expect(formatLlmText(broken)).toBe(broken);
  });
});

describe("humanizeLlmText", () => {
  it("summarizes a planner response into a decision + reason", () => {
    const out = humanizeLlmText("agent_planner", "response", '{"next_action":"investigate","reason":"证据太弱"}');
    expect(out).toContain("决定：再补一轮检索");
    expect(out).toContain("证据太弱");
  });

  it("summarizes an investigation response with follow-up query", () => {
    const out = humanizeLlmText(
      "investigation_plan",
      "response",
      '{"should_continue":true,"follow_up_query":"京东 游轮 官方","reason":"来源不权威"}',
    );
    expect(out).toContain("需要再查一轮");
    expect(out).toContain("京东 游轮 官方");
    expect(out).toContain("来源不权威");
  });

  it("summarizes a synthesis response into claims with Chinese verdicts", () => {
    const out = humanizeLlmText(
      "agent_synthesis",
      "response",
      '{"event":{"summary":"检索无相关信息"},"claims":[{"claim":"京东造游轮","verdict":"insufficient","notes":"未找到来源"}],"timeline":[{"node_type":"origin"}]}',
    );
    expect(out).toContain("事件小结：检索无相关信息");
    expect(out).toContain("京东造游轮 → 证据不足");
    expect(out).toContain("未找到来源");
    expect(out).toContain("时间线节点：1");
  });

  it("summarizes a prompt's evidence snapshot", () => {
    const out = humanizeLlmText(
      "agent_planner",
      "prompt",
      'Choose the best action. Context JSON: {"evidence_snapshot":{"evidence_grade":"C","canonical_result_count":5,"high_trust_result_count":0}}',
    );
    expect(out).toContain("证据等级 C");
    expect(out).toContain("候选结果 5 条");
  });

  it("falls back to formatted JSON for an unknown shape", () => {
    const out = humanizeLlmText("agent_synthesis", "response", '{"weird":"shape"}');
    expect(out).toContain('"weird": "shape"');
  });
});

describe("formatDuration", () => {
  it("returns dash for null / negative / non-finite", () => {
    expect(formatDuration(null)).toBe("—");
    expect(formatDuration(-5)).toBe("—");
    expect(formatDuration(Number.NaN)).toBe("—");
  });

  it("formats sub-second in milliseconds", () => {
    expect(formatDuration(0)).toBe("0ms");
    expect(formatDuration(482)).toBe("482ms");
    expect(formatDuration(999)).toBe("999ms");
  });

  it("formats seconds with two decimals under a minute", () => {
    expect(formatDuration(1000)).toBe("1.00s");
    expect(formatDuration(1235)).toBe("1.24s");
    expect(formatDuration(59_999)).toBe("60.00s");
  });

  it("formats minutes with zero-padded seconds beyond a minute", () => {
    expect(formatDuration(60_000)).toBe("1m 00s");
    expect(formatDuration(65_000)).toBe("1m 05s");
    expect(formatDuration(3_599_000)).toBe("59m 59s");
  });
});

describe("elapsedSince", () => {
  it("returns positive delta when now is after start", () => {
    const start = "2026-03-20T00:00:00Z";
    const now = new Date("2026-03-20T00:00:03.500Z").getTime();
    expect(elapsedSince(start, now)).toBe(3500);
  });

  it("clamps to zero when start is in the future", () => {
    const start = "2026-03-20T00:00:10Z";
    const now = new Date("2026-03-20T00:00:00Z").getTime();
    expect(elapsedSince(start, now)).toBe(0);
  });

  it("returns zero for an unparseable start", () => {
    expect(elapsedSince("not-a-date", Date.now())).toBe(0);
  });
});

function makeStep(overrides: Partial<TraceStep>): TraceStep {
  return {
    stageKey: "x",
    label: "x",
    status: "completed",
    did: "",
    inputs: [],
    outputs: [],
    note: null,
    llmCalls: [],
    subEvents: [],
    startedAt: "2026-03-20T00:00:00Z",
    endedAt: "2026-03-20T00:00:01Z",
    durationMs: 1000,
    offsetMs: 0,
    parentKey: null,
    children: [],
    isParallelGroup: false,
    ...overrides,
  };
}

describe("parallelWallClockMs", () => {
  it("computes max(end) - min(start) across children", () => {
    const children = [
      makeStep({
        stageKey: "a",
        startedAt: "2026-03-20T00:00:00.000Z",
        endedAt: "2026-03-20T00:00:01.500Z",
      }),
      makeStep({
        stageKey: "b",
        startedAt: "2026-03-20T00:00:00.200Z",
        endedAt: "2026-03-20T00:00:02.400Z",
      }),
      makeStep({
        stageKey: "c",
        startedAt: "2026-03-20T00:00:00.500Z",
        endedAt: "2026-03-20T00:00:01.000Z",
      }),
    ];
    expect(parallelWallClockMs(children)).toBe(2400);
  });

  it("returns null if a child has no endedAt", () => {
    const children = [
      makeStep({ startedAt: "2026-03-20T00:00:00.000Z", endedAt: "2026-03-20T00:00:01.000Z" }),
      makeStep({ startedAt: "2026-03-20T00:00:00.500Z", endedAt: null }),
    ];
    expect(parallelWallClockMs(children)).toBe(null);
  });

  it("returns null for an empty child list", () => {
    expect(parallelWallClockMs([])).toBe(null);
  });
});

describe("sumChildDurationsMs", () => {
  it("sums populated durations, treating null as zero", () => {
    const children = [
      makeStep({ durationMs: 1000 }),
      makeStep({ durationMs: 2500 }),
      makeStep({ durationMs: null }),
    ];
    expect(sumChildDurationsMs(children)).toBe(3500);
  });
});

describe("deriveTraceSteps · duration + offset", () => {
  it("computes durationMs from startedAt and endedAt on the terminal stage", () => {
    const events: AnalysisLiveEvent[] = [
      { type: "stage", stage_key: "normalize_input", status: "running", title: "n", summary: "", details: [], emitted_at: "2026-03-20T00:00:00.000Z" } as AnalysisLiveEvent,
      { type: "stage", stage_key: "normalize_input", status: "completed", title: "n", summary: "", details: [], emitted_at: "2026-03-20T00:00:00.480Z" } as AnalysisLiveEvent,
      { type: "complete", run_id: "r", success: true, summary: "", emitted_at: "2026-03-20T00:00:00.500Z" } as AnalysisLiveEvent,
    ];
    const steps = deriveTraceSteps(events);
    expect(steps).toHaveLength(1);
    expect(steps[0].durationMs).toBe(480);
    expect(steps[0].offsetMs).toBe(0);
  });

  it("computes offsetMs relative to the earliest step start (t=0)", () => {
    const events: AnalysisLiveEvent[] = [
      { type: "stage", stage_key: "normalize_input", status: "completed", title: "n", summary: "", details: [], emitted_at: "2026-03-20T00:00:01.000Z" } as AnalysisLiveEvent,
      { type: "stage", stage_key: "retrieval_initial", status: "running", title: "r", summary: "", details: [], emitted_at: "2026-03-20T00:00:01.700Z" } as AnalysisLiveEvent,
      { type: "stage", stage_key: "retrieval_initial", status: "completed", title: "r", summary: "", details: [], emitted_at: "2026-03-20T00:00:02.900Z" } as AnalysisLiveEvent,
      { type: "complete", run_id: "r", success: true, summary: "", emitted_at: "2026-03-20T00:00:03.000Z" } as AnalysisLiveEvent,
    ];
    const steps = deriveTraceSteps(events);
    expect(steps[0].offsetMs).toBe(0);
    expect(steps[1].offsetMs).toBe(700);
    expect(steps[1].durationMs).toBe(1200);
  });

  it("leaves durationMs null when the step is still running", () => {
    const events: AnalysisLiveEvent[] = [
      { type: "stage", stage_key: "agent_synthesis", status: "running", title: "s", summary: "", details: [], emitted_at: "2026-03-20T00:00:00.000Z" } as AnalysisLiveEvent,
    ];
    const steps = deriveTraceSteps(events);
    expect(steps[0].durationMs).toBe(null);
    expect(steps[0].endedAt).toBe(null);
  });
});

describe("deriveTraceSteps · parallel group synthesis", () => {
  it("groups the 4 source-agent children under a synthesized parent with wall-clock duration", () => {
    const evt = (stage: string, status: AnalysisLiveStatus, at: string): AnalysisLiveEvent =>
      ({ type: "stage", stage_key: stage, status, title: stage, summary: "", details: [], emitted_at: at } as AnalysisLiveEvent);
    const events: AnalysisLiveEvent[] = [
      evt("agent_retrieval_baidu", "running", "2026-03-20T00:00:00.100Z"),
      evt("agent_retrieval_xiaohongshu", "running", "2026-03-20T00:00:00.200Z"),
      evt("agent_retrieval_toutiao", "running", "2026-03-20T00:00:00.150Z"),
      evt("agent_retrieval_sogou_weixin", "running", "2026-03-20T00:00:00.180Z"),
      evt("agent_retrieval_baidu", "completed", "2026-03-20T00:00:01.700Z"),
      evt("agent_retrieval_xiaohongshu", "completed", "2026-03-20T00:00:01.900Z"),
      evt("agent_retrieval_toutiao", "completed", "2026-03-20T00:00:01.200Z"),
      evt("agent_retrieval_sogou_weixin", "completed", "2026-03-20T00:00:02.100Z"),
      { type: "complete", run_id: "r", success: true, summary: "", emitted_at: "2026-03-20T00:00:03Z" } as AnalysisLiveEvent,
    ];
    const steps = deriveTraceSteps(events);
    expect(steps).toHaveLength(1);
    const parent = steps[0];
    expect(parent.stageKey).toBe("agent_retrieval_orchestrator");
    expect(parent.isParallelGroup).toBe(true);
    expect(parent.children.map((c) => c.stageKey)).toEqual([
      "agent_retrieval_baidu",
      "agent_retrieval_xiaohongshu",
      "agent_retrieval_toutiao",
      "agent_retrieval_sogou_weixin",
    ]);
    // Wall clock = max(2.100) - min(0.100) = 2000ms
    expect(parent.durationMs).toBe(2000);
    // Sum-of-children (naive) is much larger
    expect(sumChildDurationsMs(parent.children)).toBeGreaterThan(2000);
  });

  it("propagates a still-running child up as parent status='running'", () => {
    const evt = (stage: string, status: AnalysisLiveStatus, at: string): AnalysisLiveEvent =>
      ({ type: "stage", stage_key: stage, status, title: stage, summary: "", details: [], emitted_at: at } as AnalysisLiveEvent);
    const events: AnalysisLiveEvent[] = [
      evt("agent_retrieval_baidu", "running", "2026-03-20T00:00:00Z"),
      evt("agent_retrieval_xiaohongshu", "running", "2026-03-20T00:00:00Z"),
      evt("agent_retrieval_baidu", "completed", "2026-03-20T00:00:01Z"),
      // xiaohongshu never completes
    ];
    const steps = deriveTraceSteps(events);
    expect(steps[0].status).toBe("running");
    expect(steps[0].durationMs).toBe(null);
  });
});

describe("initial retrieval timing", () => {
  const start = "2026-03-20T00:00:00.013Z";
  const end = "2026-03-20T00:00:00.053Z";
  const live = [
    stage("retrieval_initial", "running", "首轮", [], start),
    stage("retrieval_initial", "warning", "已检索", [], end),
    retrieval("retrieval_initial", "late log", "不计入耗时"),
    stage("retrieval_follow_up", "running", "追加", [], end),
    stage("retrieval_follow_up", "completed", "追加返回", [], "2026-03-20T00:00:01Z"),
    complete(),
  ];

  it.each(["retrieval_initial", "initial_retrieval"])("renders saved %s with or without a live subscription", (stage_key) => {
    for (const duration_ms of [0, 40]) {
      const pipelineTrace = parseReport({ pipeline_trace: { steps: [{
        stage_key, status: "warning", started_at: start, ended_at: duration_ms === 0 ? start : end, duration_ms, offset_ms: 13,
      }] } }).pipeline_trace;
      for (const events of [live, [], [live[3], live[4]]]) {
        const traceSteps = applyBackendTiming(deriveTraceSteps(events), pipelineTrace);
        const html = renderToStaticMarkup(createElement(TraceTimeline, {
          traceSteps, pipelineTrace, traceOpen: true, isStreaming: false, onToggleTrace: () => {},
        }));
        expect(html.match(/首轮检索/g)).toHaveLength(1);
        expect(html).toContain(`耗时 ${duration_ms}ms`);
        expect(html).toContain("开始 +13ms");
      }
    }
  });

  function render(events: AnalysisLiveEvent[], report?: ReturnType<typeof parseReport>) {
    const pipelineTrace = report?.pipeline_trace;
    const traceSteps = applyBackendTiming(deriveTraceSteps(events), pipelineTrace);
    return renderToStaticMarkup(createElement(TraceTimeline, {
      traceSteps, pipelineTrace, traceOpen: true, isStreaming: !report, onToggleTrace: () => {},
    }));
  }

  it.each([
    ["fast", "completed", 63], ["fast", "warning", 63], ["deep", "completed", 171], ["deep", "warning", 171],
  ] as const)("%s stops ticking on the final GET with %s", async (mode, status, duration_ms) => {
    const run_id = "a".repeat(32);
    const running = parseAnalysisRun({ run_id, mode, status: "running" });
    const done = parseAnalysisRun({ run_id, mode, status: "completed", last_event_id: 4, report: {
      pipeline_trace: { steps: [{ stage_key: "initial_retrieval", status, summary: "检索结束", started_at: start,
        ended_at: new Date(Date.parse(start) + duration_ms).toISOString(), offset_ms: 13, duration_ms }] },
    } });
    const events: AnalysisLiveEvent[] = [];
    const calls: string[] = [];
    const session = createRunSession({ request: buildAnalysisRequest("合成查询", mode) }, {
      create: async () => { calls.push("create"); return running; },
      get: async () => { calls.push("get"); return done; },
      stream: async (_, after, receive) => { calls.push(`stream:${after}`); receive(1, live[0]); },
      resume: async () => { throw Error("unexpected resume"); },
      wait: async () => { throw Error("unexpected retry"); },
    });
    const run = await session.watch({
      onRun() {}, onConnection() {}, onEvent(event) { events.push(event); },
    }, new AbortController().signal);
    expect(calls).toEqual(["create", "stream:0", "get"]);
    expect(render(events)).toContain("已运行");
    for (const input of [events, []]) {
      const html = render(input, run.report!);
      expect(html).not.toMatch(/进行中|已运行/);
      expect(html).toContain(status === "completed" ? "完成" : "降级");
      expect(html).toContain(`耗时 ${duration_ms}ms`);
    }
  });

  const session: AnalysisLiveEvent = { type: "session", run_id: "r", trace_id: "", input_type: "auto",
    preview: "", summary: "", emitted_at: start };
  const previous = [session, stage("normalize_input", "completed", ""),
    stage("retrieval_initial", "running", "", [], "2026-03-20T00:00:00.035Z"),
    stage("retrieval_initial", "completed", "", [], "2026-03-20T00:00:00.117Z")];
  const restarted = [...previous, session, stage("normalize_input", "running", "", [], "2026-03-20T00:00:01Z"),
    stage("normalize_input", "completed", "", [], "2026-03-20T00:00:01.060Z")];
  const newStart = "2026-03-20T00:00:01.091Z";
  const partial = [...restarted, stage("initial_retrieval", "running", "", [], newStart)];

  it.each([null, 0, 33, "absent"])("never borrows the previous search after resume with %s", (measurement) => {
    const measured = typeof measurement === "number";
    const absent = measurement === "absent";
    const report = parseReport({ pipeline_trace: { steps: [{ stage_key: "initial_retrieval",
      status: absent ? "skipped" : "completed", started_at: absent ? null : newStart,
      ended_at: measured ? new Date(Date.parse(newStart) + measurement).toISOString() : null,
      duration_ms: measured ? measurement : null, offset_ms: absent ? null : 91 }] } });
    for (const prefix of [previous, absent ? restarted : partial, []]) {
      const row = render(prefix, report).split("首轮检索")[1].split("</button>")[0];
      expect(row).not.toMatch(/耗时 82ms|开始 \+35ms|已运行/);
      expect(row).toContain(measured ? `耗时 ${measurement}ms` : "耗时 —");
      expect(row).toContain(absent ? "跳过" : "开始 +91ms");
      if (absent) expect(row).not.toContain("开始 +");
    }
  });

  it("retains a confirmed zero at the input anchor even if the previous clock was ahead", () => {
    const instant = "2026-03-20T00:00:00Z";
    const steps = ["input_received", "initial_retrieval"].map(stage_key => ({
      stage_key, status: "completed", started_at: instant, ended_at: instant, duration_ms: 0, offset_ms: 0,
    }));
    const report = parseReport({ pipeline_trace: { steps } });
    for (const prefix of [previous, []]) {
      const row = render(prefix, report).split("首轮检索")[1];
      expect(row).toContain("开始 +0ms");
      expect(row).toContain("耗时 0ms");
    }
  });

  it("uses only the latest session for a live offset", () => {
    expect(deriveTraceSteps(partial).find(s => s.stageKey === "retrieval_initial")?.offsetMs).toBe(91);
    expect(deriveTraceSteps(restarted).find(s => s.stageKey === "retrieval_initial")?.offsetMs ?? null).toBeNull();
  });

  it.each([live[1], live[2], log("retrieval_initial", "info", "迟到"),
    stage("retrieval_initial", "running", "", [], "bad"),
    stage("retrieval_initial", "running", "", [], "2026-03-20T00:00:00"),
    parseAnalysisRunEvent({ event_id: 1, event: { type: "stage", stage_key: "retrieval_initial", status: "running" } })!.event!,
  ])("does not infer a start from $type at $emitted_at", (event) => {
    const [step] = deriveTraceSteps([event, complete()]);
    expect(step.offsetMs).toBeNull();
    expect(step.durationMs).toBeNull();
    expect(render([event, complete()], parseReport({}))).not.toContain("开始 +");
  });

  it.each([
    ["completed", "00.011990", "00.047970", "00.111220", 63],
    ["warning", "00.963995", "00.999990", "01.000020", 0],
  ] as const)("truncates the %s span only after subtraction, including before the report", (status, base, from, to, duration_ms) => {
    const started_at = `2026-03-20T00:00:${from}Z`;
    const ended_at = `2026-03-20T00:00:${to}+00:00`;
    const events = [stage("normalize_input", "running", "", [], `2026-03-20T08:00:${base}+08:00`),
      stage("retrieval_initial", "running", "", [], started_at), stage("retrieval_initial", status, "", [], ended_at)];
    const later = [...events, stage("retrieval_follow_up", "running", "", [], "2026-03-20T00:00:01.250Z"),
      stage("retrieval_follow_up", "completed", "", [], "2026-03-20T00:00:01.750Z"), log("retrieval_initial", "info", "迟到")];
    const report = parseReport({ pipeline_trace: { steps: [{ stage_key: "initial_retrieval", status,
      started_at, ended_at, duration_ms, offset_ms: 35 }] } });
    expect(render(events.slice(0, 2))).toContain("已运行");
    for (const html of [render(events), render(later), render(later, report), render([], report)]) {
      const row = html.split("首轮检索")[1].split("</button>")[0];
      expect(row).toContain(`耗时 ${duration_ms}ms`);
      expect(row).toContain("开始 +35ms");
    }
  });

  it("rejects a reversed pair even within a single millisecond", () => {
    const steps = deriveTraceSteps([stage("retrieval_initial", "running", "", [], "2026-03-20T00:00:00.041091Z"),
      stage("retrieval_initial", "completed", "", [], "2026-03-20T00:00:00.041090Z")]);
    expect(steps[0].durationMs).toBeNull();
  });

  it("compares absolute instants and rejects a terminal without a time zone", () => {
    const anchor = stage("normalize_input", "running", "", [], "2026-03-20T08:00:00+08:00");
    const naiveEnd = stage("retrieval_initial", "warning", "", [], end.slice(0, -1));
    expect(deriveTraceSteps([anchor, live[0], naiveEnd])[1]).toMatchObject({ offsetMs: 13, durationMs: null });
    const skew = stage("retrieval_initial", "completed", "", [], "2026-03-20T00:00:00.002Z");
    expect(deriveTraceSteps([anchor, live[0], live[1], skew])[1].durationMs).toBe(40);
  });

  it("keeps real stage timing over an old anchor marker and ignores late provider events", () => {
    const steps = deriveTraceSteps(live);
    const marker = { started_at: start, ended_at: start, duration_ms: 0, offset_ms: 0 };
    expect(applyBackendTiming(steps, { steps: [
      { stage_key: "input_received", ...marker }, { stage_key: "initial_retrieval", ...marker },
    ] })[0].durationMs).toBe(40);
    expect(steps[1].durationMs).toBe(947);
    for (const event of live.slice(0, 3)) {
      expect(deriveTraceSteps([event, complete()])[0].durationMs).toBeNull();
    }
  });
});

describe("applyBackendTiming", () => {
  it("overwrites live-derived timing with backend values, matching by stageKey", () => {
    // Build a step tree the way deriveTraceSteps would produce it, then simulate
    // the final report arriving with authoritative timing.
    const step: TraceStep = {
      stageKey: "retrieval_initial",
      label: "首轮检索",
      status: "completed",
      did: "",
      inputs: [],
      outputs: [],
      note: null,
      llmCalls: [],
      subEvents: [],
      startedAt: "2026-03-20T00:00:00Z",
      endedAt: "2026-03-20T00:00:05Z",
      durationMs: 5000,
      offsetMs: 1234, // wrong: stream deltas said 1234ms, backend truth is 0
      parentKey: null,
      children: [],
      isParallelGroup: false,
    };
    const merged = applyBackendTiming([step], {
      steps: [{
        stage_key: "retrieval_initial",
        started_at: "2026-03-20T00:00:00Z",
        ended_at: "2026-03-20T00:00:03Z",
        duration_ms: 3000,
        offset_ms: 0,
      }],
    });
    expect(merged[0].durationMs).toBe(3000);
    expect(merged[0].offsetMs).toBe(0);
    expect(merged[0].endedAt).toBe("2026-03-20T00:00:03Z");
  });

  it("leaves timing untouched when no backend record matches the step", () => {
    // The stream may carry stages that the backend never wrote a
    // pipeline_trace row for (e.g. a supervisor sub-branch). Those must not
    // get their timing wiped just because we couldn't find a match.
    const step: TraceStep = {
      stageKey: "agent_sub_branch",
      label: "分支",
      status: "completed",
      did: "",
      inputs: [],
      outputs: [],
      note: null,
      llmCalls: [],
      subEvents: [],
      startedAt: "2026-03-20T00:00:00Z",
      endedAt: "2026-03-20T00:00:02Z",
      durationMs: 2000,
      offsetMs: 500,
      parentKey: null,
      children: [],
      isParallelGroup: false,
    };
    const merged = applyBackendTiming([step], {
      steps: [{ stage_key: "unrelated_stage", started_at: null, ended_at: null, duration_ms: null, offset_ms: null }],
    });
    expect(merged[0].durationMs).toBe(2000);
    expect(merged[0].offsetMs).toBe(500);
  });

  it("no-ops when the pipeline_trace argument is null or empty", () => {
    const step: TraceStep = {
      stageKey: "x",
      label: "x",
      status: "completed",
      did: "",
      inputs: [], outputs: [], note: null, llmCalls: [], subEvents: [],
      startedAt: "2026-03-20T00:00:00Z", endedAt: null,
      durationMs: 42, offsetMs: 42, parentKey: null, children: [], isParallelGroup: false,
    };
    expect(applyBackendTiming([step], null)[0].durationMs).toBe(42);
    expect(applyBackendTiming([step], { steps: [] })[0].durationMs).toBe(42);
  });
});
