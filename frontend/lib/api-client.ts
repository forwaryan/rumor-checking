import type {
  AnalyzeRequest,
  AnalysisRun,
  AnalysisRunDiagnostics,
  AnalysisRunHistory,
  AnalysisRunComparison,
  AnalysisRecheckRequest,
  AnalysisLiveApiCallEvent,
  AnalysisLiveCompleteEvent,
  AnalysisLiveErrorEvent,
  AnalysisLiveEvent,
  AnalysisLiveLogEvent,
  AnalysisLiveMetricsEvent,
  AnalysisLiveReportEvent,
  AnalysisLiveRetrievalEvent,
  AnalysisLiveSessionEvent,
  AnalysisLiveStageEvent,
  AnalysisLiveStatus,
  ClaimResult,
  ClaimSourceType,
  ConfidenceValue,
  ContentCheck,
  Evidence,
  EvidenceSnapshot,
  EvidenceSourceType,
  Event,
  EventSourceType,
  HealthResponse,
  Investigation,
  OutputMode,
  PipelineTrace,
  PipelineStepStatus,
  ProbabilityBasis,
  Report,
  ReportProvenance,
  RetrievalDiagnostics,
  RetrievalResultItem,
  ReportSourceType,
  RunMetrics,
  RunMetricsAgent,
  TimelineNode,
  TimelineSourceType,
  Verdict,
  AgentTraceRecord,
  AgentTraceSpan,
} from "@/types/report";
import { getEvidenceSnapshotView } from "@/lib/evidence-snapshot";

import { analysisInputError } from "@/lib/request-limits";

const DEFAULT_API_BASE = "";
const reportSourceTypes = [
  "backend_live",
  "backend_mock",
] as const satisfies readonly ReportSourceType[];
const eventSourceTypes = ["input_normalized", "url_extract", "provider_enriched", "retrieval_resolved"] as const satisfies readonly EventSourceType[];
const claimSourceTypes = ["rule", "provider", "provider_plus_rule"] as const satisfies readonly ClaimSourceType[];
const evidenceSourceTypes = ["retrieval_live", "retrieval_mock", "request_mock", "none"] as const satisfies readonly EvidenceSourceType[];
const timelineSourceTypes = ["retrieval", "input_seed", "none"] as const satisfies readonly TimelineSourceType[];
const pipelineStepStatuses = ["completed", "warning", "skipped", "error"] as const satisfies readonly PipelineStepStatus[];
const liveStatuses = ["running", "completed", "warning", "skipped", "error"] as const satisfies readonly AnalysisLiveStatus[];

function getApiBase() {
  const configuredBase = process.env.NEXT_PUBLIC_API_BASE_URL?.trim();
  return configuredBase ? configuredBase.replace(/\/$/, "") : DEFAULT_API_BASE;
}

export class ApiClientError extends Error {
  status?: number;

  constructor(message: string, status?: number) {
    super(message);
    this.name = "ApiClientError";
    this.status = status;
  }
}

function isObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function ensureString(value: unknown, fallback = "") {
  return typeof value === "string" ? value : fallback;
}

function ensureStringArray(value: unknown) {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
}

function ensureOptionalString(value: unknown) {
  return typeof value === "string" ? value : null;
}

function ensureNumber(value: unknown, fallback = 0) {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

function ensureMode(value: unknown, fallback: OutputMode = "safe_mode"): OutputMode {
  return value === "complete_mode" || value === "partial_mode" || value === "safe_mode"
    ? value
    : fallback;
}

function ensureVerdict(value: unknown): Verdict {
  return value === "supported" ||
    value === "refuted" ||
    value === "insufficient" ||
    value === "conflicting"
    ? value
    : "insufficient";
}

function ensureConfidence(value: unknown): ConfidenceValue {
  if (typeof value === "number" && value >= 0 && value <= 1) {
    return value;
  }

  return value === "high" || value === "medium" || value === "low" ? value : "low";
}

function ensureLiteral<T extends string>(value: unknown, allowed: readonly T[]): T | null {
  return typeof value === "string" && allowed.includes(value as T) ? (value as T) : null;
}

function ensureProbability(value: unknown): number | null {
  if (typeof value !== "number" || Number.isNaN(value)) {
    return null;
  }
  return Math.max(0, Math.min(100, value));
}

function ensureProbabilityBasis(value: unknown): ProbabilityBasis | null {
  return ensureLiteral(value, ["evidence", "prior"] as const);
}

function ensureTimestamp(value: unknown) {
  return ensureString(value, new Date().toISOString());
}

function isSnapshotUrl(value: unknown): value is string {
  if (typeof value !== "string") return false;
  try {
    const parsed = new URL(value);
    return ["http:", "https:"].includes(parsed.protocol) && !parsed.username && !parsed.password;
  } catch { return false; }
}

function parseEvidenceSnapshots(value: unknown): EvidenceSnapshot[] {
  if (value == null) return [];
  if (!Array.isArray(value) || value.length > 24) throw new ApiClientError("报告留存文本数量或格式无效。");
  const ids = new Set<string>();
  let totalCharacters = 0;
  return value.map((item) => {
    if (!isObject(item)) throw new ApiClientError("报告留存文本格式无效。");
    const id = ensureOptionalString(item.snapshot_id);
    const hash = ensureOptionalString(item.text_sha256);
    const kind = ensureLiteral(item.kind, ["page_text", "search_snippet"] as const);
    const acquisition = ensureLiteral(item.acquisition, ["fetched", "cached", "retrieved", "restored"] as const);
    const extractor = ensureLiteral(item.extractor, ["article-v1", "tag-strip-v1", "search-snippet-v1", "browser-text-v1", "checkpoint-text-v1"] as const);
    if (!id || !/^[0-9a-f]{64}$/.test(id) || ids.has(id) || !hash || !/^[0-9a-f]{64}$/.test(hash) ||
      !isSnapshotUrl(item.url) || (item.final_url != null && !isSnapshotUrl(item.final_url)) ||
      typeof item.text !== "string" || !item.text || item.text.length > 48000 ||
      !kind || !acquisition || !extractor || typeof item.truncated !== "boolean" ||
      typeof item.captured_at !== "string" || !Number.isFinite(Date.parse(item.captured_at))) {
      throw new ApiClientError("报告留存文本格式无效。");
    }
    const characters = Array.from(item.text).length;
    totalCharacters += characters;
    if (characters > 24000 || totalCharacters > 120000) throw new ApiClientError("报告留存文本超过大小限制。");
    ids.add(id);
    return { snapshot_id: id, url: item.url, final_url: ensureOptionalString(item.final_url), kind,
      text: item.text, text_sha256: hash, captured_at: item.captured_at, acquisition, extractor, truncated: item.truncated };
  });
}

function parseQuoteOffset(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : null;
}

function parseEvidence(value: unknown, snapshots: EvidenceSnapshot[] = []): Evidence[] {
  if (!Array.isArray(value)) {
    return [];
  }

  return value
    .filter(isObject)
    .map((item) => {
      const parsed: Evidence = {
        title: ensureString(item.title, "未命名证据"),
        url: ensureString(item.url, "https://example.org/demo/missing-source"),
        source_name: ensureString(item.source_name, "来源待补充"),
        published_at: ensureString(item.published_at),
        snippet: ensureString(item.snippet, "暂无摘要"),
        relevance_reason: ensureString(item.relevance_reason, "未提供相关性说明"),
        source_tier:
          item.source_tier === "S" ||
          item.source_tier === "A" ||
          item.source_tier === "B" ||
          item.source_tier === "C"
            ? item.source_tier
            : "C",
        stance: ensureLiteral(item.stance, ["supports", "refutes", "irrelevant", "ambiguous"] as const),
        stance_quote: ensureOptionalString(item.stance_quote),
        snapshot_id: ensureOptionalString(item.snapshot_id),
        quote_status: ensureLiteral(item.quote_status, ["matched", "unmatched", "unavailable", "not_provided"] as const) ?? "not_provided",
        quote_start: parseQuoteOffset(item.quote_start),
        quote_end: parseQuoteOffset(item.quote_end),
      };
      const view = getEvidenceSnapshotView(parsed, snapshots);
      if (!view.snapshot) {
        parsed.snapshot_id = null;
        parsed.quote_status = parsed.stance_quote || parsed.quote_status === "matched" ? "unavailable" : "not_provided";
      } else if (parsed.quote_status === "matched" && !view.highlight) {
        parsed.quote_status = "unavailable";
      }
      if (parsed.quote_status !== "matched") {
        parsed.quote_start = null;
        parsed.quote_end = null;
      }
      return parsed;
    });
}

function parseRetrievalResults(value: unknown): RetrievalResultItem[] {
  if (!Array.isArray(value)) {
    return [];
  }
  return value
    .filter(isObject)
    .map((item) => ({
      title: ensureString(item.title, "未命名结果"),
      url: ensureString(item.url),
      snippet: ensureString(item.snippet),
      source_name: ensureString(item.source_name, "来源待补充"),
      source_tier:
        item.source_tier === "S" ||
        item.source_tier === "A" ||
        item.source_tier === "B" ||
        item.source_tier === "C"
          ? item.source_tier
          : "C",
      published_at: ensureString(item.published_at),
      category: ensureString(item.category),
    }));
}

function parseEvent(value: unknown, mode: OutputMode): Event {
  const event = isObject(value) ? value : {};

  return {
    title: ensureString(event.title, "未命名事件"),
    summary: ensureString(event.summary, "当前没有足够上下文来生成事件摘要。"),
    source_url: ensureString(event.source_url, "https://example.org/demo/missing-source"),
    source_name: ensureString(event.source_name, "来源待补充"),
    published_at: ensureString(event.published_at),
    keywords: ensureStringArray(event.keywords),
    mode: ensureMode(event.mode, mode),
  };
}

function parseTimeline(value: unknown): TimelineNode[] {
  if (!Array.isArray(value)) {
    return [];
  }

  return value.filter(isObject).map((item) => ({
    node_type:
      item.node_type === "origin" ||
      item.node_type === "amplification" ||
      item.node_type === "peak" ||
      item.node_type === "turn" ||
      item.node_type === "clarification"
        ? item.node_type
        : "origin",
    title: ensureString(item.title, "未命名节点"),
    url: ensureString(item.url, "https://example.org/demo/missing-node"),
    source_name: ensureString(item.source_name, "来源待补充"),
    published_at: ensureString(item.published_at),
    summary: ensureString(item.summary, "暂无节点摘要"),
    why_selected: ensureString(item.why_selected, "未提供入选原因"),
  }));
}

function parseClaimResults(value: unknown, snapshots: EvidenceSnapshot[] = []): ClaimResult[] {
  if (!Array.isArray(value)) {
    return [];
  }

  return value.filter(isObject).map((item) => ({
    claim: ensureString(item.claim, "未命名 claim"),
    claim_type:
      item.claim_type === "fact" ||
      item.claim_type === "opinion" ||
      item.claim_type === "prediction" ||
      item.claim_type === "unverifiable"
        ? item.claim_type
        : "unverifiable",
    verdict: ensureVerdict(item.verdict),
    confidence: ensureConfidence(item.confidence),
    truth_probability: ensureProbability(item.truth_probability),
    probability_basis: ensureProbabilityBasis(item.probability_basis),
    evidence: parseEvidence(item.evidence, snapshots),
    evidence_gaps: Array.isArray(item.evidence_gaps) ? item.evidence_gaps.filter(isObject).flatMap((gap) => {
      const dimension = ensureLiteral(gap.dimension, ["price", "route", "time", "quantity", "scope", "source", "general"] as const);
      return dimension ? [{ dimension, description: ensureString(gap.description), suggested_queries: ensureStringArray(gap.suggested_queries) }] : [];
    }) : [],
    notes: ensureString(item.notes, "未提供补充说明"),
  }));
}

function parseReportProvenance(value: unknown): ReportProvenance | null {
  if (!isObject(value)) {
    return null;
  }

  const sourceType = ensureLiteral(value.source_type, reportSourceTypes);
  const eventSource = ensureLiteral(value.event_source, eventSourceTypes);
  const claimSource = ensureLiteral(value.claim_source, claimSourceTypes);
  const evidenceSource = ensureLiteral(value.evidence_source, evidenceSourceTypes);
  const timelineSource = ensureLiteral(value.timeline_source, timelineSourceTypes);

  if (!sourceType || !eventSource || !claimSource || !evidenceSource || !timelineSource) {
    return null;
  }

  return {
    source_type: sourceType,
    event_source: eventSource,
    claim_source: claimSource,
    evidence_source: evidenceSource,
    timeline_source: timelineSource,
    retrieval_provider: ensureOptionalString(value.retrieval_provider),
    retrieval_cache_status: ensureOptionalString(value.retrieval_cache_status),
    provider_used: value.provider_used === true,
    fallback_used: value.fallback_used === true,
    fallback_reasons: ensureStringArray(value.fallback_reasons),
  };
}

function parseRetrievalDiagnostics(value: unknown): RetrievalDiagnostics | null {
  if (!isObject(value)) {
    return null;
  }

  return {
    query: ensureString(value.query),
    provider_name: ensureOptionalString(value.provider_name),
    cache_status: ensureOptionalString(value.cache_status),
    retrieved_at: ensureOptionalString(value.retrieved_at),
    raw_result_count: typeof value.raw_result_count === "number" ? value.raw_result_count : 0,
    canonical_result_count: typeof value.canonical_result_count === "number" ? value.canonical_result_count : 0,
    failure_detail: ensureOptionalString(value.failure_detail),
  };
}

function parseInvestigation(value: unknown): Investigation | null {
  if (!isObject(value)) {
    return null;
  }

  const thinkingProcess = Array.isArray(value.thinking_process)
    ? value.thinking_process
        .filter(isObject)
        .map((item) => ({
          title: ensureString(item.title, "核查步骤"),
          detail: ensureString(item.detail, "暂无步骤详情"),
        }))
    : [];

  const possibilities = Array.isArray(value.possibilities)
    ? value.possibilities
        .filter(isObject)
        .map((item) => {
          const likelihood: "high" | "medium" | "low" =
            item.likelihood === "high" || item.likelihood === "medium" || item.likelihood === "low"
              ? item.likelihood
              : "low";

          return {
            scenario: ensureString(item.scenario, "待核查可能性"),
            likelihood,
            probability: ensureProbability(item.probability),
            basis: ensureProbabilityBasis(item.basis),
            summary: ensureString(item.summary, "暂无可能性说明"),
          };
        })
    : [];

  return {
    question: ensureString(value.question, "待核查问题"),
    reframed_question: ensureString(value.reframed_question, "待核查命题"),
    thinking_process: thinkingProcess,
    possibilities,
    final_conclusion: ensureString(value.final_conclusion, "暂无最终结论"),
  };
}

function parseContentCheckItems(value: unknown): ContentCheck["likely_true"] {
  if (!Array.isArray(value)) {
    return [];
  }

  return value.filter(isObject).map((item) => ({
    claim: ensureString(item.claim, "待核查 claim"),
    claim_type:
      item.claim_type === "fact" ||
      item.claim_type === "opinion" ||
      item.claim_type === "prediction" ||
      item.claim_type === "unverifiable"
        ? item.claim_type
        : "unverifiable",
    verdict: ensureVerdict(item.verdict),
    confidence: ensureConfidence(item.confidence),
    truth_probability: ensureProbability(item.truth_probability),
    probability_basis: ensureProbabilityBasis(item.probability_basis),
    reason: ensureString(item.reason, "当前没有返回补充说明。"),
  }));
}

function parseContentCheck(value: unknown): ContentCheck | null {
  if (!isObject(value)) {
    return null;
  }

  const possibleAnswers = Array.isArray(value.possible_answers)
    ? value.possible_answers.filter(isObject).map((item) => ({
        angle: ensureString(item.angle, "回答建议"),
        answer: ensureString(item.answer, "当前没有返回建议话术。"),
      }))
    : [];

  return {
    likely_true: parseContentCheckItems(value.likely_true),
    likely_false: parseContentCheckItems(value.likely_false),
    controversial: parseContentCheckItems(value.controversial),
    opinions: parseContentCheckItems(value.opinions),
    uncertain: parseContentCheckItems(value.uncertain),
    possible_answers: possibleAnswers,
  };
}

function parsePipelineTrace(value: unknown): PipelineTrace | null {
  if (!isObject(value) || !Array.isArray(value.steps)) {
    return null;
  }

  return {
    steps: value.steps.filter(isObject).map((item) => ({
      stage_key: ensureString(item.stage_key, "unknown_stage"),
      title: ensureString(item.title, "链路步骤"),
      status: ensureLiteral(item.status, pipelineStepStatuses) ?? "warning",
      summary: ensureString(item.summary, "当前步骤没有返回摘要。"),
      details: ensureStringArray(item.details),
      started_at: typeof item.started_at === "string" ? item.started_at : null,
      ended_at: typeof item.ended_at === "string" ? item.ended_at : null,
      duration_ms: typeof item.duration_ms === "number" && Number.isFinite(item.duration_ms) ? item.duration_ms : null,
      offset_ms: typeof item.offset_ms === "number" && Number.isFinite(item.offset_ms) ? item.offset_ms : null,
      is_parallel_group: item.is_parallel_group === true,
      parent_stage_key: typeof item.parent_stage_key === "string" ? item.parent_stage_key : null,
    })),
  };
}

export function parseReport(value: unknown): Report {
  if (!isObject(value)) {
    throw new ApiClientError("\u65e0\u6cd5\u89e3\u6790\u540e\u7aef\u8fd4\u56de\u7684 Report\u3002");
  }

  const mode = ensureMode(value.mode);
  const snapshots = parseEvidenceSnapshots(value.evidence_snapshots);

  const report: Report = {
    mode,
    event: parseEvent(value.event, mode),
    timeline: parseTimeline(value.timeline),
    claim_results: parseClaimResults(value.claim_results, snapshots),
    final_summary: ensureString(value.final_summary, "\u7f3a\u5c11\u6700\u7ec8\u603b\u7ed3\u5b57\u6bb5"),
    risks: ensureStringArray(value.risks),
    sources: parseEvidence(value.sources, snapshots),
    evidence_snapshots: snapshots,
    retrieval_hits: parseEvidence(value.retrieval_hits, snapshots),
    retrieval_diagnostics: parseRetrievalDiagnostics(value.retrieval_diagnostics),
    investigation: parseInvestigation(value.investigation),
    content_check: parseContentCheck(value.content_check),
    pipeline_trace: parsePipelineTrace(value.pipeline_trace),
    provenance: parseReportProvenance(value.provenance),
  };

  return Object.assign(report, {
    overall_credibility_score: value.overall_credibility_score,
    overall_credibility_label: value.overall_credibility_label,
    score_breakdown: value.score_breakdown,
    claim_contributions: value.claim_contributions,
    timeline_confidence: value.timeline_confidence,
    independent_source_count: value.independent_source_count,
  }) as Report;
}

async function parseJson<T>(response: Response) {
  if (!response.ok) {
    const detail = await response.text();
    let parsedMessage: string | null = null;
    try {
      const payload = JSON.parse(detail) as { error?: { message?: string } };
      parsedMessage = payload.error?.message?.trim() || null;
    } catch {}
    throw new ApiClientError(parsedMessage || detail || "请求失败", response.status);
  }

  return (await response.json()) as T;
}

function parseLiveEvent(value: unknown): AnalysisLiveEvent | null {
  if (!isObject(value)) {
    return null;
  }

  const type = ensureString(value.type);
  // A stage needs the recorded timestamp. Receipt time cannot establish its duration.
  const emittedAt = type === "stage" ? ensureString(value.emitted_at) : ensureTimestamp(value.emitted_at);

  if (type === "session") {
    const event: AnalysisLiveSessionEvent = {
      type,
      emitted_at: emittedAt,
      run_id: ensureString(value.run_id),
      trace_id: ensureString(value.trace_id),
      input_type: ensureString(value.input_type, "auto"),
      summary: ensureString(value.summary),
      preview: ensureString(value.preview),
    };
    return event;
  }

  if (type === "stage") {
    const event: AnalysisLiveStageEvent = {
      type,
      emitted_at: emittedAt,
      stage_key: ensureString(value.stage_key),
      title: ensureString(value.title, "处理阶段"),
      status: ensureLiteral(value.status, liveStatuses) ?? "running",
      summary: ensureString(value.summary),
      details: ensureStringArray(value.details),
    };
    return event;
  }

  if (type === "api_call") {
    const event: AnalysisLiveApiCallEvent = {
      type,
      emitted_at: emittedAt,
      call_type: ensureString(value.call_type, "http"),
      status: ensureLiteral(value.status, liveStatuses) ?? "running",
      title: ensureString(value.title, "外部调用"),
      summary: ensureString(value.summary),
      details: ensureStringArray(value.details),
      stage_key: ensureOptionalString(value.stage_key),
    };
    return event;
  }

  if (type === "retrieval") {
    const event: AnalysisLiveRetrievalEvent = {
      type,
      emitted_at: emittedAt,
      stage_key: ensureString(value.stage_key),
      query_label: ensureString(value.query_label),
      query: ensureString(value.query),
      provider_name: ensureString(value.provider_name, "unknown"),
      summary: ensureString(value.summary),
      details: ensureStringArray(value.details),
      results: parseRetrievalResults(value.results),
    };
    return event;
  }

  if (type === "log") {
    const rawLevel = ensureString(value.level, "info");
    const event: AnalysisLiveLogEvent = {
      type,
      emitted_at: emittedAt,
      title: ensureString(value.title, "运行日志"),
      summary: ensureString(value.summary),
      details: ensureStringArray(value.details),
      level: rawLevel === "warning" || rawLevel === "error" ? rawLevel : "info",
      stage_key: ensureOptionalString(value.stage_key),
    };
    return event;
  }

  if (type === "report") {
    const event: AnalysisLiveReportEvent = {
      type,
      emitted_at: emittedAt,
      run_id: ensureString(value.run_id),
      summary: ensureString(value.summary),
      report: parseReport(value.report),
    };
    return event;
  }

  if (type === "error") {
    const event: AnalysisLiveErrorEvent = {
      type,
      emitted_at: emittedAt,
      run_id: ensureString(value.run_id),
      code: ensureString(value.code, "internal_server_error"),
      message: ensureString(value.message, "分析失败。"),
      status_code: typeof value.status_code === "number" ? value.status_code : 500,
      details: ensureStringArray(value.details),
    };
    return event;
  }

  if (type === "complete") {
    const event: AnalysisLiveCompleteEvent = {
      type,
      emitted_at: emittedAt,
      run_id: ensureString(value.run_id),
      success: value.success === true,
      summary: ensureString(value.summary),
    };
    return event;
  }

  if (type === "metrics") {
    const event: AnalysisLiveMetricsEvent = {
      type,
      emitted_at: emittedAt,
      stage_key: ensureOptionalString(value.stage_key),
      metrics: parseRunMetrics(value.metrics),
    };
    return event;
  }

  // Unknown event type — skip gracefully rather than aborting the whole stream.
  // New backend event types must never break an existing client mid-analysis.
  return null;
}

function parseRunMetrics(value: unknown): RunMetrics {
  const obj = isObject(value) ? value : {};
  const tokens = isObject(obj.tokens) ? obj.tokens : {};
  const sourceHits: Record<string, number> = {};
  if (isObject(obj.source_hits)) {
    for (const [key, v] of Object.entries(obj.source_hits)) {
      sourceHits[key] = ensureNumber(v);
    }
  }
  const agents: RunMetricsAgent[] = Array.isArray(obj.agents)
    ? obj.agents.filter(isObject).map((a) => ({
        role: ensureString(a.role),
        status: ensureString(a.status),
        elapsed_ms: ensureNumber(a.elapsed_ms),
        actions: ensureStringArray(a.actions),
        model: ensureOptionalString(a.model),
        error: ensureOptionalString(a.error),
      }))
    : [];
  return {
    mode: ensureString(obj.mode),
    total_ms: ensureNumber(obj.total_ms),
    time_exhausted: obj.time_exhausted === true,
    looped_back: obj.looped_back === true,
    completed: ensureStringArray(obj.completed),
    failed: ensureStringArray(obj.failed),
    agents,
    source_hits: sourceHits,
    tokens: {
      prompt: ensureNumber(tokens.prompt),
      completion: ensureNumber(tokens.completion),
      total: ensureNumber(tokens.total),
      llm_calls: ensureNumber(tokens.llm_calls),
    },
  };
}

export async function analyzeReportStream(
  request: AnalyzeRequest,
  onEvent: (event: AnalysisLiveEvent) => void,
): Promise<Report> {
  const inputError = analysisInputError(request.raw_input);
  if (inputError) throw new ApiClientError(inputError, 422);
  const response = await fetch(`${getApiBase()}/api/v1/analyze/stream`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
    },
    body: JSON.stringify(request),
    cache: "no-store",
  });

  if (!response.ok) {
    const detail = await response.text();
    let parsedMessage: string | null = null;
    try {
      const payload = JSON.parse(detail) as { error?: { message?: string } };
      parsedMessage = payload.error?.message?.trim() || null;
    } catch {}
    throw new ApiClientError(parsedMessage || detail || "请求失败", response.status);
  }

  if (!response.body) {
    throw new ApiClientError("浏览器没有返回可读取的流式响应。");
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let finalReport: Report | null = null;
  let streamError: ApiClientError | null = null;

  const handleLine = (line: string) => {
    if (!line) {
      return;
    }
    let rawEvent: unknown;
    try {
      rawEvent = JSON.parse(line) as unknown;
    } catch {
      // A single malformed line (truncated chunk, stray keepalive) must not
      // abort the whole analysis stream. Skip it and keep reading.
      return;
    }
    // Transport-level keepalive emitted during slow backend work; not an
    // analysis event, so skip it before strict parsing.
    if (rawEvent && typeof rawEvent === "object" && (rawEvent as { type?: unknown }).type === "heartbeat") {
      return;
    }
    const event = parseLiveEvent(rawEvent);
    if (event === null) {
      // Unknown or unparseable event type — forward-compatible skip.
      return;
    }
    onEvent(event);
    if (event.type === "report") {
      finalReport = event.report;
    }
    if (event.type === "error") {
      const message = [event.message, ...event.details].filter(Boolean).join(" ");
      streamError = new ApiClientError(message || event.code, event.status_code);
    }
  };

  while (true) {
    const { value, done } = await reader.read();
    buffer += decoder.decode(value || new Uint8Array(), { stream: !done });

    let newlineIndex = buffer.indexOf("\n");
    while (newlineIndex !== -1) {
      const line = buffer.slice(0, newlineIndex).trim();
      buffer = buffer.slice(newlineIndex + 1);
      handleLine(line);
      newlineIndex = buffer.indexOf("\n");
    }

    if (done) {
      handleLine(buffer.trim());
      break;
    }
  }

  if (streamError) {
    throw streamError;
  }
  if (!finalReport) {
    throw new ApiClientError("流式分析结束了，但没有拿到最终 Report。");
  }
  return finalReport;
}

export function parseAnalysisRun(value: unknown): AnalysisRun {
  if (!isObject(value)) throw new ApiClientError("任务响应格式无效。");
  const status = ensureLiteral(value.status, ["queued", "running", "completed", "failed", "interrupted", "cancelled"] as const);
  if (!status || !/^[a-f0-9]{32}$/.test(ensureString(value.run_id))) throw new ApiClientError("任务响应格式无效。");
  return {
    run_id: ensureString(value.run_id),
    parent_run_id: ensureOptionalString(value.parent_run_id) ?? null,
    root_run_id: ensureString(value.root_run_id, ensureString(value.run_id)),
    revision: Math.max(1, Math.floor(ensureNumber(value.revision, 1))),
    cancel_requested: value.cancel_requested === true,
    review_note: ensureString(value.review_note),
    review_claim_indices: Array.isArray(value.review_claim_indices) ? value.review_claim_indices.filter((index): index is number => Number.isSafeInteger(index) && index >= 0) : [],
    stop_reason: ensureOptionalString(value.stop_reason) ?? null,
    status,
    created_at: ensureString(value.created_at),
    updated_at: ensureString(value.updated_at),
    last_event_id: Math.max(0, Math.floor(ensureNumber(value.last_event_id))),
    mode: value.mode === "deep" ? "deep" : "fast",
    input_preview: ensureString(value.input_preview),
    raw_input: ensureString(value.raw_input),
    report: isObject(value.report) ? parseReport(value.report) : null,
    error: status === "failed" ? "此次核查未能完成，请开始新查询。" : null,
    resumable: value.resumable === true,
  };
}

async function requestAnalysisRun(path: string, options: RequestInit): Promise<AnalysisRun> {
  const response = await fetch(`${getApiBase()}/api/v1/analysis-runs${path}`, { ...options, cache: "no-store" });
  if (!response.ok) {
    throw new ApiClientError(response.status === 404 ? "未找到此核查任务，可能已过期。" : "暂时无法读取核查任务，请稍后重新连接。", response.status);
  }
  return parseAnalysisRun(await response.json());
}

export function createAnalysisRun(request: AnalyzeRequest): Promise<AnalysisRun> {
  const inputError = analysisInputError(request.raw_input);
  if (inputError) return Promise.reject(new ApiClientError(inputError, 422));
  return requestAnalysisRun("", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
  });
}

export function getAnalysisRun(runId: string, signal?: AbortSignal): Promise<AnalysisRun> {
  if (!/^[a-f0-9]{32}$/.test(runId)) throw new ApiClientError("核查任务编号无效。");
  return requestAnalysisRun(`/${encodeURIComponent(runId)}`, { signal });
}

export function resumeAnalysisRun(runId: string): Promise<AnalysisRun> {
  if (!/^[a-f0-9]{32}$/.test(runId)) throw new ApiClientError("核查任务编号无效。");
  return requestAnalysisRun(`/${encodeURIComponent(runId)}/resume`, { method: "POST" });
}

export type RecheckRequest = AnalysisRecheckRequest;

export function recheckAnalysisRun(runId: string, request: RecheckRequest): Promise<AnalysisRun> {
  if (!/^[a-f0-9]{32}$/.test(runId)) throw new ApiClientError("核查任务编号无效。");
  return requestAnalysisRun(`/${encodeURIComponent(runId)}/recheck`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(request),
  });
}

export function cancelAnalysisRun(runId: string): Promise<AnalysisRun> {
  if (!/^[a-f0-9]{32}$/.test(runId)) throw new ApiClientError("核查任务编号无效。");
  return requestAnalysisRun(`/${encodeURIComponent(runId)}/cancel`, { method: "POST" });
}

async function requestRunDetails(runId: string, resource: string, signal?: AbortSignal): Promise<unknown> {
  if (!/^[a-f0-9]{32}$/.test(runId)) throw new ApiClientError("核查任务编号无效。");
  const response = await fetch(`${getApiBase()}/api/v1/analysis-runs/${encodeURIComponent(runId)}/${resource}`, { cache: "no-store", signal });
  if (!response.ok) throw new ApiClientError("暂时无法读取核查版本，请稍后重试。", response.status);
  return response.json();
}

export async function getRunDiagnostics(runId: string, signal?: AbortSignal): Promise<AnalysisRunDiagnostics> {
  const value = await requestRunDetails(runId, "diagnostics", signal);
  const invalid = () => new ApiClientError("诊断记录格式无效。");
  const count = (v: unknown) => {
    if (typeof v !== "number" || !Number.isSafeInteger(v) || v < 0) throw invalid();
    return v;
  };
  const optional = (v: unknown) => v === null ? null : count(v);
  if (!isObject(value)) throw invalid();
  const status = ensureLiteral(value.status, ["queued", "running", "completed", "failed", "interrupted", "cancelled"] as const);
  if (!status) throw invalid();
  const result: AnalysisRunDiagnostics = {
    status, llm_calls: count(value.llm_calls), reserved_tokens: count(value.reserved_tokens), observation: null,
    stop_reason: value.stop_reason === null ? null : ensureLiteral(value.stop_reason, ["user_cancelled", "call_budget_exhausted", "token_budget_exhausted", "deadline_exceeded", "agent_timeout"] as const) ?? "unknown",
  };
  const o = value.observation;
  if (o === null) return result;
  if (!isObject(o) || !(o.hits === null || (Array.isArray(o.hits) && o.hits.length <= 8)) || !(o.verdicts === null || Array.isArray(o.verdicts))) throw invalid();
  const issue = ensureLiteral(o.first_issue, ["retrieval_failed", "retrieval_partial", "retrieval_empty", "fetch_failed", "pack_over_budget", "id_rejected", "synthesis_warning", "quote_unmatched", "quote_unavailable", "run_failed", "budget_exhausted", "agent_timeout", "deadline_exceeded"] as const);
  if (o.first_issue !== null && !issue) throw invalid();
  result.observation = {
    first_issue: issue,
    retrieval: ensureLiteral(o.retrieval, ["not_run", "completed", "empty", "failed", "partial"] as const) ?? "unknown",
    raw_results: optional(o.raw_results), canonical_results: optional(o.canonical_results),
    initial_retrieval_ms: optional(o.initial_retrieval_ms), fetch_ms: optional(o.fetch_ms), synthesis_ms: optional(o.synthesis_ms),
    fetches: count(o.fetches), fetch_failures: count(o.fetch_failures), packs: count(o.packs), blocked_packs: count(o.blocked_packs),
    rejected_ids: count(o.rejected_ids), matched_quotes: optional(o.matched_quotes), unmatched_quotes: optional(o.unmatched_quotes),
    unavailable_quotes: optional(o.unavailable_quotes),
    verdicts: o.verdicts?.map(v => {
      const verdict = ensureLiteral(v, ["supported", "refuted", "insufficient", "conflicting"] as const);
      if (!verdict) throw invalid();
      return verdict;
    }) ?? null,
    hits: o.hits?.map((hit, i) => {
      if (!isObject(hit) || hit.index !== i + 1) throw invalid();
      const citation = ensureLiteral(hit.citation, ["cited", "not_cited", "unknown"] as const);
      if (!citation) throw invalid();
      return {
        index: i + 1, citation, accepted: optional(hit.accepted), rejected: optional(hit.rejected),
        fetch: ensureLiteral(hit.fetch, ["not_run", "completed", "failed"] as const) ?? "unknown",
        packing: ensureLiteral(hit.packing, ["not_run", "summary", "body", "both", "index_only", "over_budget", "mixed"] as const) ?? "unknown",
      };
    }) ?? null,
  };
  return result;
}

export async function getAnalysisRunHistory(runId: string, signal?: AbortSignal): Promise<AnalysisRunHistory> {
  const value = await requestRunDetails(runId, "versions", signal);
  if (!isObject(value) || !Array.isArray(value.revisions) || !/^[a-f0-9]{32}$/.test(ensureString(value.root_run_id))) throw new ApiClientError("核查版本格式无效。");
  return {
    root_run_id: ensureString(value.root_run_id),
    revisions: value.revisions.map((item) => {
      const run = parseAnalysisRun(item);
      return { run_id: run.run_id, parent_run_id: run.parent_run_id, revision: run.revision, status: run.status, mode: run.mode, created_at: run.created_at, updated_at: run.updated_at };
    }),
  };
}

export async function getAnalysisRunChanges(runId: string, signal?: AbortSignal): Promise<AnalysisRunComparison> {
  const value = await requestRunDetails(runId, "changes", signal);
  if (!isObject(value) || !Array.isArray(value.changes) || value.run_id !== runId) throw new ApiClientError("版本比较格式无效。");
  return {
    run_id: runId,
    parent_run_id: ensureOptionalString(value.parent_run_id) ?? null,
    added_source_urls: ensureStringArray(value.added_source_urls),
    removed_source_urls: ensureStringArray(value.removed_source_urls),
    changed_source_urls: ensureStringArray(value.changed_source_urls),
    changes: value.changes.filter(isObject).map((item) => {
      const kind = ensureLiteral(item.kind, ["changed", "added", "removed", "not_rechecked"] as const);
      if (!kind) throw new ApiClientError("版本比较格式无效。");
      const beforeVerdict = item.before_verdict == null ? null : ensureLiteral(item.before_verdict, ["supported", "refuted", "insufficient", "conflicting"] as const);
      const afterVerdict = item.after_verdict == null ? null : ensureLiteral(item.after_verdict, ["supported", "refuted", "insufficient", "conflicting"] as const);
      if ((item.before_verdict != null && !beforeVerdict) || (item.after_verdict != null && !afterVerdict)) throw new ApiClientError("版本比较格式无效。");
      return { claim: ensureString(item.claim), kind, before_verdict: beforeVerdict, after_verdict: afterVerdict, added_evidence_urls: ensureStringArray(item.added_evidence_urls), removed_evidence_urls: ensureStringArray(item.removed_evidence_urls) };
    }),
  };
}

export function parseAnalysisRunEvent(value: unknown): { event_id: number; event: AnalysisLiveEvent | null } | null {
  if (!isObject(value) || value.type === "heartbeat") return null;
  if (!Number.isSafeInteger(value.event_id) || (value.event_id as number) < 1 || !isObject(value.event)) {
    throw new ApiClientError("核查事件格式无效，请重新连接。");
  }
  const event = parseLiveEvent(value.event);
  return {
    event_id: value.event_id as number,
    event: event?.type === "error" ? { ...event, message: "此次核查未能完成。", details: [] } : event,
  };
}

export async function streamAnalysisRunEvents(
  runId: string,
  after: number,
  onEvent: (eventId: number, event: AnalysisLiveEvent | null) => void,
  signal: AbortSignal,
  onHeartbeat?: () => void,
): Promise<void> {
  signal.throwIfAborted();
  if (!/^[a-f0-9]{32}$/.test(runId)) throw new ApiClientError("核查任务编号无效。");
  const response = await fetch(`${getApiBase()}/api/v1/analysis-runs/${encodeURIComponent(runId)}/events?after=${after}`, {
    cache: "no-store",
    signal,
  });
  if (!response.ok || !response.body) throw new ApiClientError("核查连接中断，请重新连接。", response.status);
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  const cancel = () => { void reader.cancel().catch(() => {}); };
  signal.addEventListener("abort", cancel, { once: true });
  const handleLine = (line: string) => {
    if (!line.trim()) return;
    signal.throwIfAborted();
    const value: unknown = JSON.parse(line);
    const envelope = parseAnalysisRunEvent(value);
    if (envelope) onEvent(envelope.event_id, envelope.event);
    else if (isObject(value) && value.type === "heartbeat" && value.run_id === runId) onHeartbeat?.();
  };
  try {
    while (true) {
      signal.throwIfAborted();
      const { value, done } = await reader.read();
      signal.throwIfAborted();
      buffer += decoder.decode(value, { stream: !done });
      let newlineIndex = buffer.indexOf("\n");
      while (newlineIndex !== -1) {
        handleLine(buffer.slice(0, newlineIndex));
        buffer = buffer.slice(newlineIndex + 1);
        newlineIndex = buffer.indexOf("\n");
      }
      if (done) {
        handleLine(buffer);
        return;
      }
    }
  } finally {
    signal.removeEventListener("abort", cancel);
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export async function getHealth(): Promise<HealthResponse> {
  const response = await fetch(`${getApiBase()}/api/v1/health`, {
    cache: "no-store",
  });

  const payload = await parseJson<unknown>(response);

  if (isObject(payload) && typeof payload.status === "string") {
    return {
      status:
        payload.status === "ok" || payload.status === "degraded" || payload.status === "error"
          ? payload.status
          : "error",
      detail: typeof payload.detail === "string" ? payload.detail : undefined,
    };
  }

  return { status: "ok" };
}

export interface ModelsResponse {
  models: string[];
  default: string;
}

export interface SearchSource {
  id: string;
  label: string;
  description: string;
  kind: "primary" | "supplementary" | "derived";
  configured: boolean;
  available: boolean;
  enabled: boolean;
  default_on: boolean;
  selectable: boolean;
  requires_auth: boolean;
  capabilities: string[];
  fallback_to: string[];
  unavailable_reason: string | null;
}

export interface SearchSourcesResponse {
  sources: SearchSource[];
}

export async function getModels(): Promise<ModelsResponse> {
  const response = await fetch(`${getApiBase()}/api/v1/models`, { cache: "no-store" });
  const payload = await parseJson<unknown>(response);
  if (isObject(payload) && Array.isArray(payload.models)) {
    const models = payload.models.filter((m): m is string => typeof m === "string");
    return {
      models,
      default: typeof payload.default === "string" ? payload.default : models[0] ?? "",
    };
  }
  return { models: [], default: "" };
}

export async function getSearchSources(): Promise<SearchSourcesResponse> {
  const response = await fetch(`${getApiBase()}/api/v1/search-sources`, { cache: "no-store" });
  const payload = await parseJson<unknown>(response);
  if (isObject(payload) && Array.isArray(payload.sources)) {
    const sources = payload.sources
      .filter(isObject)
      .map((s): SearchSource => {
        const kind: SearchSource["kind"] =
          s.kind === "primary" || s.kind === "supplementary" || s.kind === "derived"
            ? s.kind
            : "supplementary";
        return {
          id: ensureString(s.id),
          label: ensureString(s.label),
          description: ensureString(s.description),
          kind,
          configured: s.configured === true,
          available: s.available === true,
          enabled: s.enabled === true,
          default_on: s.default_on === true,
          selectable: s.selectable !== false,
          requires_auth: s.requires_auth === true,
          capabilities: Array.isArray(s.capabilities)
            ? s.capabilities.filter((item): item is string => typeof item === "string")
            : [],
          fallback_to: Array.isArray(s.fallback_to)
            ? s.fallback_to.filter((item): item is string => typeof item === "string")
            : [],
          unavailable_reason: typeof s.unavailable_reason === "string" ? s.unavailable_reason : null,
        };
      });
    return { sources };
  }
  return { sources: [] };
}

function coerceSpan(value: unknown): AgentTraceSpan | null {
  if (!isObject(value)) return null;
  return {
    span_id: ensureString(value.span_id),
    parent_span_id: typeof value.parent_span_id === "string" ? value.parent_span_id : null,
    action: ensureString(value.action),
    start_time: typeof value.start_time === "number" ? value.start_time : 0,
    end_time: typeof value.end_time === "number" ? value.end_time : 0,
    duration_ms: typeof value.duration_ms === "number" ? value.duration_ms : 0,
    success: value.success === true,
    error_type: typeof value.error_type === "string" ? value.error_type : null,
    error_message: typeof value.error_message === "string" ? value.error_message : null,
    token_usage: isObject(value.token_usage)
      ? Object.fromEntries(
          Object.entries(value.token_usage).filter((entry): entry is [string, number] => typeof entry[1] === "number"),
        )
      : {},
    metadata: isObject(value.metadata) ? (value.metadata as Record<string, unknown>) : {},
  };
}

/** Fetch the supervisor's parent/child span trace for one run.
 *
 * Returns null when tracing is off (404 from the backend) or the trace file
 * hasn't been written yet — callers should treat that as "trace unavailable"
 * and offer a retry. Throws for real HTTP errors
 * (500, network) so the caller sees them. */
export async function getAgentTrace(runId: string, signal?: AbortSignal): Promise<AgentTraceRecord | null> {
  if (!runId) return null;
  const response = await fetch(`${getApiBase()}/api/v1/agent-trace/${encodeURIComponent(runId)}`, {
    cache: "no-store",
    signal,
  });
  if (response.status === 404) return null;
  const payload = await parseJson<unknown>(response);
  if (!isObject(payload) || !Array.isArray(payload.spans)) return null;
  return {
    run_id: ensureString(payload.run_id),
    start_time: typeof payload.start_time === "number" ? payload.start_time : 0,
    end_time: typeof payload.end_time === "number" ? payload.end_time : 0,
    duration_ms: typeof payload.duration_ms === "number" ? payload.duration_ms : 0,
    total_tokens: typeof payload.total_tokens === "number" ? payload.total_tokens : 0,
    span_count: typeof payload.span_count === "number" ? payload.span_count : payload.spans.length,
    success_count: typeof payload.success_count === "number" ? payload.success_count : 0,
    failure_count: typeof payload.failure_count === "number" ? payload.failure_count : 0,
    spans: payload.spans.map(coerceSpan).filter((s): s is AgentTraceSpan => s !== null),
    metadata: isObject(payload.metadata) ? (payload.metadata as Record<string, unknown>) : {},
  };
}
