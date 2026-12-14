export type OutputMode = "complete_mode" | "partial_mode" | "safe_mode";

export type InputType = "auto" | "text" | "url" | "question";

export type AnalysisStatus =
  | "idle"
  | "submitting"
  | "complete"
  | "partial"
  | "safe_mode"
  | "error";

export type EventSourceType = "input_normalized" | "url_extract" | "provider_enriched" | "retrieval_resolved";

export type ClaimSourceType = "rule" | "provider" | "provider_plus_rule";

export type EvidenceSourceType = "retrieval_live" | "retrieval_mock" | "request_mock" | "none";

export type TimelineSourceType = "retrieval" | "input_seed" | "none";

export type ReportSourceType =
  | "backend_live"
  | "backend_mock";

export type ReportSourceKind = ReportSourceType | "unknown";

export type ReportFallbackReason = "missing_provenance";

export type PipelineStepStatus = "completed" | "warning" | "skipped" | "error";

export type AnalysisLiveEventType =
  | "session"
  | "stage"
  | "api_call"
  | "retrieval"
  | "log"
  | "report"
  | "error"
  | "complete"
  | "metrics";

export type AnalysisLiveStatus = "running" | "completed" | "warning" | "skipped" | "error";

// Stage keys emitted by the agent orchestrator path (all arrive as `stage`/`log`
// events). The AgentRunPanel derives its investigation view from these.
export type AgentStageKey =
  | "agent_orchestrator"
  | "agent_planner"
  | "investigation_plan"
  | "investigation_retrieval"
  | "agent_synthesis";

export type AgentActionKind = "plan" | "tool_call" | "observation" | "decision" | "finalize";

export interface AgentRunAction {
  kind: AgentActionKind;
  stageKey: string;
  title: string;
  status: AnalysisLiveStatus;
  summary: string;
  details: string[];
  emittedAt: string;
}

export interface AgentRunView {
  usedAgentOrchestrator: boolean;
  planner: "llm" | "rule" | null;
  actions: AgentRunAction[];
  investigationRounds: number;
  fetchedPages: number;
}

// --- Observable execution trace (deep-mode step view) ---

export interface TraceKeyValue {
  key: string;
  label: string;
  value: string;
}

export interface RetrievalResultItem {
  title: string;
  url: string;
  snippet: string;
  source_name: string;
  source_tier: SourceTier;
  published_at: string;
  category: string;
}

export interface TraceSubEvent {
  kind: "api_call" | "retrieval" | "log";
  title: string;
  summary: string;
  status: AnalysisLiveStatus;
  level?: "info" | "warning" | "error";
  emittedAt: string;
  query?: string;
  results?: RetrievalResultItem[];
  details?: string[];
}

export interface TraceLlmCall {
  title: string;
  system: string | null;
  prompt: string | null;
  response: string | null;
  status: AnalysisLiveStatus;
}

export interface TraceStep {
  stageKey: string;
  label: string;
  status: AnalysisLiveStatus;
  did: string;
  inputs: TraceKeyValue[];
  outputs: TraceKeyValue[];
  note: string | null;
  llmCalls: TraceLlmCall[];
  subEvents: TraceSubEvent[];
  startedAt: string | null;
  endedAt: string | null;
  durationMs: number | null;
  offsetMs: number | null;
  parentKey: string | null;
  children: TraceStep[];
  isParallelGroup: boolean;
}

export interface ReportProvenance {
  source_type: ReportSourceType;
  event_source: EventSourceType;
  claim_source: ClaimSourceType;
  evidence_source: EvidenceSourceType;
  timeline_source: TimelineSourceType;
  retrieval_provider: string | null;
  retrieval_cache_status: string | null;
  provider_used: boolean;
  fallback_used: boolean;
  fallback_reasons: string[];
}

export type CredibilityLabel =
  | "high_credibility"
  | "medium_credibility"
  | "low_credibility"
  | "mixed"
  | "insufficient_evidence";

export interface ScoreBreakdown {
  claim_score: number;
  source_quality_score: number;
  cross_source_agreement_score: number;
  timeline_score: number;
  weights: {
    claim: number;
    source_quality: number;
    cross_source_agreement: number;
    timeline: number;
  };
  summary: string;
  limiting_factors: string[];
}

export interface ReportProvenanceState {
  sourceKind: ReportSourceKind;
  reportProvenance?: ReportProvenance | null;
  fallbackReason?: ReportFallbackReason;
}

export interface RetrievalDiagnostics {
  query: string;
  provider_name: string | null;
  cache_status: string | null;
  retrieved_at: string | null;
  raw_result_count: number;
  canonical_result_count: number;
  failure_detail: string | null;
}

export type TimelineNodeType =
  | "origin"
  | "amplification"
  | "peak"
  | "turn"
  | "clarification";

export type ClaimType = "fact" | "opinion" | "prediction" | "unverifiable";

export type Verdict = "supported" | "refuted" | "insufficient" | "conflicting";

export type ConfidenceLevel = "high" | "medium" | "low";

export type ConfidenceValue = ConfidenceLevel | number;

export type ProbabilityBasis = "evidence" | "prior";

export type SourceTier = "S" | "A" | "B" | "C";

export interface Event {
  title: string;
  summary: string;
  source_url: string;
  source_name: string;
  published_at: string;
  keywords: string[];
  mode: OutputMode;
}

export interface TimelineNode {
  node_type: TimelineNodeType;
  title: string;
  url: string;
  source_name: string;
  published_at: string;
  summary: string;
  why_selected: string;
}

export interface Evidence {
  title: string;
  url: string;
  source_name: string;
  published_at: string;
  snippet: string;
  relevance_reason: string;
  source_tier: SourceTier;
  stance?: "supports" | "refutes" | "irrelevant" | "ambiguous" | null;
  stance_quote?: string | null;
  snapshot_id?: string | null;
  quote_status?: "matched" | "unmatched" | "unavailable" | "not_provided";
  quote_start?: number | null;
  quote_end?: number | null;
}

export interface EvidenceSnapshot {
  snapshot_id: string;
  url: string;
  final_url?: string | null;
  kind: "page_text" | "search_snippet";
  text: string;
  text_sha256: string;
  captured_at: string;
  acquisition: "fetched" | "cached" | "retrieved" | "restored";
  extractor: "article-v1" | "tag-strip-v1" | "search-snippet-v1" | "browser-text-v1" | "checkpoint-text-v1";
  truncated: boolean;
}

export interface ClaimCorrection {
  original: string;
  actual: string;
  source: string;
}

export interface ClaimResult {
  claim: string;
  claim_type: ClaimType;
  verdict: Verdict;
  confidence: ConfidenceValue;
  truth_probability?: number | null;
  probability_basis?: ProbabilityBasis | null;
  evidence: Evidence[];
  notes: string;
  correction?: ClaimCorrection | null;
  evidence_gaps?: EvidenceGap[];
}

export interface EvidenceGap {
  dimension: "price" | "route" | "time" | "quantity" | "scope" | "source" | "general";
  description: string;
  suggested_queries: string[];
}

export interface ClaimContribution {
  claim: string;
  claim_type: ClaimType;
  verdict: Verdict;
  contribution_label: "supports" | "weakens" | "mixed" | "neutral";
  contribution_score: number;
  reason: string;
}

export interface InvestigationStep {
  title: string;
  detail: string;
}

export interface PossibilityItem {
  scenario: string;
  likelihood: ConfidenceLevel;
  probability?: number | null;
  basis?: ProbabilityBasis | null;
  summary: string;
}

export interface Investigation {
  question: string;
  reframed_question: string;
  thinking_process: InvestigationStep[];
  possibilities: PossibilityItem[];
  final_conclusion: string;
}

export interface ContentCheckItem {
  claim: string;
  claim_type: ClaimType;
  verdict: Verdict;
  confidence: ConfidenceValue;
  truth_probability?: number | null;
  probability_basis?: ProbabilityBasis | null;
  reason: string;
}

export interface AnswerSuggestion {
  angle: string;
  answer: string;
}

export interface ContentCheck {
  likely_true: ContentCheckItem[];
  likely_false: ContentCheckItem[];
  controversial: ContentCheckItem[];
  opinions: ContentCheckItem[];
  uncertain: ContentCheckItem[];
  possible_answers: AnswerSuggestion[];
}

export interface PipelineTraceStep {
  stage_key: string;
  title: string;
  status: PipelineStepStatus;
  summary: string;
  details: string[];
  // Timing fields populated by the backend so the frontend can render bars
  // straight from the report record. Optional because replay corpora and
  // older reports may not carry them.
  started_at?: string | null;
  ended_at?: string | null;
  duration_ms?: number | null;
  offset_ms?: number | null;
  is_parallel_group?: boolean;
  parent_stage_key?: string | null;
}

export interface PipelineTrace {
  steps: PipelineTraceStep[];
}

export interface AnalysisLiveEventBase {
  type: AnalysisLiveEventType;
  emitted_at: string;
}

export interface AnalysisLiveSessionEvent extends AnalysisLiveEventBase {
  type: "session";
  run_id: string;
  trace_id: string;
  input_type: string;
  summary: string;
  preview: string;
}

export interface AnalysisLiveStageEvent extends AnalysisLiveEventBase {
  type: "stage";
  stage_key: string;
  title: string;
  status: AnalysisLiveStatus;
  summary: string;
  details: string[];
}

export interface AnalysisLiveApiCallEvent extends AnalysisLiveEventBase {
  type: "api_call";
  call_type: string;
  status: AnalysisLiveStatus;
  title: string;
  summary: string;
  details: string[];
  stage_key?: string | null;
}

export interface AnalysisLiveRetrievalEvent extends AnalysisLiveEventBase {
  type: "retrieval";
  stage_key: string;
  query_label: string;
  query: string;
  provider_name: string;
  summary: string;
  details: string[];
  results?: RetrievalResultItem[];
}

export interface AnalysisLiveLogEvent extends AnalysisLiveEventBase {
  type: "log";
  title: string;
  summary: string;
  details: string[];
  level: "info" | "warning" | "error";
  stage_key?: string | null;
}

export interface AnalysisLiveReportEvent extends AnalysisLiveEventBase {
  type: "report";
  run_id: string;
  summary: string;
  report: Report;
}

export interface AnalysisLiveErrorEvent extends AnalysisLiveEventBase {
  type: "error";
  run_id: string;
  code: string;
  message: string;
  status_code: number;
  details: string[];
}

export interface AnalysisLiveCompleteEvent extends AnalysisLiveEventBase {
  type: "complete";
  run_id: string;
  success: boolean;
  summary: string;
}

export interface RunMetricsAgent {
  role: string;
  status: string;
  elapsed_ms: number;
  actions: string[];
  model?: string | null;
  error?: string | null;
}

export interface RunMetrics {
  mode: string;
  total_ms: number;
  time_exhausted: boolean;
  looped_back: boolean;
  completed: string[];
  failed: string[];
  agents: RunMetricsAgent[];
  source_hits: Record<string, number>;
  tokens: {
    prompt: number;
    completion: number;
    total: number;
    llm_calls: number;
  };
}

export interface AnalysisLiveMetricsEvent extends AnalysisLiveEventBase {
  type: "metrics";
  stage_key?: string | null;
  metrics: RunMetrics;
}

export type AnalysisLiveEvent =
  | AnalysisLiveSessionEvent
  | AnalysisLiveStageEvent
  | AnalysisLiveApiCallEvent
  | AnalysisLiveRetrievalEvent
  | AnalysisLiveLogEvent
  | AnalysisLiveReportEvent
  | AnalysisLiveErrorEvent
  | AnalysisLiveCompleteEvent
  | AnalysisLiveMetricsEvent;

export interface Report {
  mode: OutputMode;
  event: Event;
  timeline: TimelineNode[];
  claim_results: ClaimResult[];
  final_summary: string;
  risks: string[];
  sources: Evidence[];
  evidence_snapshots?: EvidenceSnapshot[];
  retrieval_hits?: Evidence[];
  retrieval_diagnostics?: RetrievalDiagnostics | null;
  investigation?: Investigation | null;
  content_check?: ContentCheck | null;
  pipeline_trace?: PipelineTrace | null;
  provenance?: ReportProvenance | null;
  overall_credibility_score?: number | null;
  overall_credibility_label?: CredibilityLabel | null;
  score_breakdown?: ScoreBreakdown | null;
  claim_contributions?: ClaimContribution[] | null;
  timeline_confidence?: number | null;
  independent_source_count?: number | null;
}

export interface AnalyzeRequest {
  raw_input: string;
  input_type: InputType;
  request_context?: Record<string, unknown>;
  mock_fetch_result?: MockFetchResult | null;
  mock_evidence?: Evidence[];
}

export interface MockFetchResult {
  status?: "ok" | "partial" | "empty" | "timeout" | "error" | "unsupported";
  title?: string | null;
  body?: string | null;
  snippet?: string | null;
  source_name?: string | null;
  published_at?: string | null;
  final_url?: string | null;
  content_type?: string | null;
  fallback_reason?: string | null;
  error_message?: string | null;
}

export interface AnalysisRun {
  run_id: string;
  status: "queued" | "running" | "completed" | "failed" | "interrupted" | "cancelled";
  created_at: string;
  updated_at: string;
  last_event_id: number;
  mode: "fast" | "deep";
  input_preview: string;
  raw_input: string;
  report: Report | null;
  error: string | null;
  resumable: boolean;
  parent_run_id: string | null;
  root_run_id: string;
  revision: number;
  cancel_requested: boolean;
  review_note: string;
  review_claim_indices: number[];
  stop_reason: string | null;
}

export interface EvidenceHitObservation {
  index: number;
  fetch: "not_run" | "completed" | "failed" | "unknown";
  packing: "not_run" | "summary" | "body" | "both" | "index_only" | "over_budget" | "mixed" | "unknown";
  accepted: number | null;
  rejected: number | null;
  citation: "cited" | "not_cited" | "unknown";
}

export interface EvidenceObservation {
  first_issue: "retrieval_failed" | "retrieval_partial" | "retrieval_empty" | "fetch_failed" | "pack_over_budget" | "id_rejected" | "synthesis_warning" | "quote_unmatched" | "quote_unavailable" | "run_failed" | "budget_exhausted" | "agent_timeout" | "deadline_exceeded" | null;
  retrieval: "not_run" | "completed" | "empty" | "failed" | "partial" | "unknown";
  raw_results: number | null;
  canonical_results: number | null;
  initial_retrieval_ms: number | null;
  fetch_ms: number | null;
  synthesis_ms: number | null;
  fetches: number;
  fetch_failures: number;
  packs: number;
  blocked_packs: number;
  rejected_ids: number;
  matched_quotes: number | null;
  unmatched_quotes: number | null;
  unavailable_quotes: number | null;
  verdicts: Verdict[] | null;
  hits: EvidenceHitObservation[] | null;
}

export interface AnalysisRunDiagnostics {
  status: AnalysisRun["status"];
  stop_reason: "user_cancelled" | "call_budget_exhausted" | "token_budget_exhausted" | "deadline_exceeded" | "agent_timeout" | "unknown" | null;
  llm_calls: number;
  reserved_tokens: number;
  observation: EvidenceObservation | null;
}

export interface AnalysisRecheckRequest {
  claim_indices: number[];
  source_urls: string[];
  note: string;
  request_id: string;
}

export interface AnalysisRunSummary {
  run_id: string;
  parent_run_id: string | null;
  revision: number;
  status: AnalysisRun["status"];
  mode: "fast" | "deep";
  created_at: string;
  updated_at: string;
}

export interface AnalysisRunHistory {
  root_run_id: string;
  revisions: AnalysisRunSummary[];
}

export interface ClaimChange {
  claim: string;
  kind: "changed" | "added" | "removed" | "not_rechecked";
  before_verdict: Verdict | null;
  after_verdict: Verdict | null;
  added_evidence_urls: string[];
  removed_evidence_urls: string[];
}

export interface AnalysisRunComparison {
  run_id: string;
  parent_run_id: string | null;
  changes: ClaimChange[];
  added_source_urls: string[];
  removed_source_urls: string[];
  changed_source_urls?: string[];
}

export interface AnalysisRunEvent {
  event_id: number;
  event: Record<string, unknown>;
}

export interface HealthResponse {
  status: "ok" | "degraded" | "error";
  detail?: string;
}

export interface DemoCaseSummary {
  id: string;
  title: string;
  description: string;
  input_type: InputType;
  sample_input: string;
  mode: OutputMode;
}

/** One recorded span from the supervisor's parent/child trace. */
export interface AgentTraceSpan {
  span_id: string;
  parent_span_id: string | null;
  action: string;
  start_time: number;
  end_time: number;
  duration_ms: number;
  success: boolean;
  error_type: string | null;
  error_message: string | null;
  token_usage: Record<string, number>;
  metadata: Record<string, unknown>;
}

export interface AgentTraceRecord {
  run_id: string;
  start_time: number;
  end_time: number;
  duration_ms: number;
  total_tokens: number;
  span_count: number;
  success_count: number;
  failure_count: number;
  spans: AgentTraceSpan[];
  metadata: Record<string, unknown>;
}

