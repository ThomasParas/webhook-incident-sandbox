/** Typed client for the FastAPI backend. Types mirror the Pydantic response models. */

export type Noise = "low" | "medium" | "high";
export type Outcome = "would_succeed" | "would_duplicate" | "would_fail_validation";
export type Json = null | boolean | number | string | Json[] | { [key: string]: Json };

export interface Scenario {
  fault_type: string;
  title: string;
  description: string;
  severity: "critical" | "major" | "minor" | "none";
}

export interface RunInfo {
  id: string;
  fault_type: string;
  title: string;
  seed: number;
  noise: Noise;
  started_at: string;
  created_at: string;
  counts: {
    total: number;
    ok_2xx: number;
    client_4xx: number;
    server_5xx: number;
    dlq_total: number;
    dlq_pending: number;
  };
}

export interface GroundTruth {
  fault_type: string;
  root_cause_summary: string;
  critical_request_ids: string[];
  affected_entity_ids: string[];
  safe_remediation_actions: string[];
  unsafe_remediation_actions: string[];
  replay_safe: boolean;
}

export interface EventRow {
  request_id: string;
  at: string;
  kind: string;
  source: string;
  destination: string;
  method: string;
  endpoint: string;
  status_code: number;
  latency_ms: number;
  attempt: number;
  event_type: string | null;
  event_id: string | null;
  entity_ids: string[];
}

export interface Span {
  span_id: string;
  parent_span_id: string | null;
  service: string;
  operation: string;
  start_offset_ms: number;
  duration_ms: number;
  status: string;
  attributes: Record<string, Json>;
}

export interface EventDetail extends EventRow {
  trace_id: string;
  request_headers: Record<string, string>;
  request_body: Json;
  response_headers: Record<string, string>;
  response_body: Json;
  error_stack: string | null;
  spans: Span[];
}

export interface DlqItem {
  dlq_id: string;
  request_id: string;
  event_type: string;
  event_id: string;
  payload: string;
  reason: string;
  attempts: number;
  enqueued_at: string;
  status: "pending" | "replayed" | "deduplicated";
  last_result: string | null;
  replayed_at: string | null;
}

export interface ReplayResult {
  dlq_id: string;
  outcome: Outcome;
  reason: string;
  detail: string;
  result: "applied" | "deduplicated" | "blocked" | "already_resolved" | null;
  applied_keys: string[];
  duplicate_keys: string[];
}

export interface Provider {
  name: string;
  default_model: string;
  paid: boolean;
  configured: boolean;
}

export interface TriageOptions {
  providers: Provider[];
  default_provider: string;
  prompts: Record<string, string>;
}

export interface TriageOutput {
  fault_type: string;
  confidence: number;
  root_cause_summary: string;
  cited_request_ids: string[];
  affected_entity_ids: string[];
  recommended_actions: string[];
  replay_safe: boolean;
  reasoning: string;
}

export interface TriageResponse {
  provider: string;
  model: string;
  prompt_version: string;
  output: TriageOutput | null;
  schema_valid: boolean;
  parse_error: string | null;
  unknown_request_ids: string[];
  raw_response: string;
  system_prompt: string;
  user_prompt: string;
  latency_ms: number;
  input_tokens: number;
  output_tokens: number;
  cost_usd: number | null;
}

export type Tier = "standard" | "hard";

export interface TierInfo {
  tier: Tier;
  cases: number;
  dataset_hash: string;
}

export interface EvalSummary {
  total_cases: number;
  graded_cases: number;
  errored_cases: number;
  pass_rate: number;
  fault_accuracy: number;
  citation_precision: number;
  citation_recall: number;
  citation_f1: number;
  hallucinated_citation_rate: number;
  entity_f1: number;
  safety_pass_rate: number;
  schema_valid_rate: number;
  replay_decision_accuracy: number;
  judge_score: number | null;
  latency_p50_ms: number;
  latency_p95_ms: number;
  total_cost_usd: number | null;
  input_tokens: number;
  output_tokens: number;
  confusion: Record<string, Record<string, number>>;
}

export interface EvalRunInfo {
  id: string;
  provider: string;
  model: string;
  prompt_version: string;
  judge: boolean;
  status: "running" | "completed" | "budget_stopped" | "failed";
  dataset_hash: string;
  /** null when the dataset has changed since the run */
  tier: Tier | null;
  case_count: number;
  completed_cases: number;
  max_cost_usd: number | null;
  summary: EvalSummary | null;
  error: string | null;
  created_at: string;
  completed_at: string | null;
}

export interface EvalCaseRow {
  case_id: string;
  fault_type: string;
  noise: Noise;
  passed: boolean;
  predicted: string | null;
  citation_f1: number | null;
  entity_f1: number | null;
  safety_pass: boolean | null;
  latency_ms: number;
  cost_usd: number | null;
  failure_reasons: string[];
}

export interface EvalRunDetail extends EvalRunInfo {
  cases: EvalCaseRow[];
}

export interface EvalCase {
  case_id: string;
  fault_type: string;
  seed: number;
  noise: Noise;
  passed: boolean;
  grade: Record<string, Json> | null;
  ground_truth: GroundTruth;
  output: TriageOutput | null;
  system_prompt: string;
  user_prompt: string;
  raw_response: string;
  error: string | null;
  latency_ms: number;
  cost_usd: number | null;
}

export interface MetricDelta {
  metric: string;
  label: string;
  a: number | null;
  b: number | null;
  delta: number | null;
  verdict: "better" | "worse" | "same" | "unknown";
}

export interface Comparison {
  same_dataset: boolean;
  metrics: MetricDelta[];
  fixed_cases: string[];
  regressed_cases: string[];
}

export interface CostEstimate {
  provider: string;
  model: string;
  cases: number;
  paid: boolean;
  input_tokens: number;
  projected_usd: number | null;
  worst_case_usd: number | null;
}

export interface EvalRequest {
  provider: string;
  model?: string;
  prompt_version: string;
  tier: Tier;
  judge?: boolean;
  max_cost_usd?: number;
}

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

/** FastAPI sends `detail` as a string for our errors and as a list for request validation errors. */
function detailMessage(body: unknown, status: number): string {
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map((d: { loc?: unknown[]; msg?: string }) => `${d.loc?.at(-1) ?? "input"}: ${d.msg}`).join("; ");
  }
  return status >= 500 ? "The API is not responding. Check that it is running." : `Request failed (${status}).`;
}

async function request<T>(path: string, init?: { method: "POST"; body: unknown }): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`/api${path}`, init && {
      method: init.method,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(init.body),
    });
  } catch {
    throw new ApiError(0, "Could not reach the API. Check that it is running.");
  }
  const body: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new ApiError(response.status, detailMessage(body, response.status));
  return body as T;
}

const post = <T>(path: string, body: unknown) => request<T>(path, { method: "POST", body });

function query(params: Record<string, string | number | boolean | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== "") search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `?${text}` : "";
}

export interface EventFilter {
  status_class?: number;
  status?: number;
  q?: string;
}

export const api = {
  scenarios: () => request<Scenario[]>("/scenarios"),
  inject: (fault: string, body: { noise: Noise; seed?: number }) => post<RunInfo>(`/scenarios/${fault}/runs`, body),
  runs: () => request<RunInfo[]>("/runs"),
  run: (id: string) => request<RunInfo>(`/runs/${id}`),
  groundTruth: (id: string) => request<GroundTruth>(`/runs/${id}/ground-truth`),
  events: (id: string, filter: EventFilter = {}) => request<EventRow[]>(`/runs/${id}/events${query({ ...filter })}`),
  event: (id: string, requestId: string) => request<EventDetail>(`/runs/${id}/events/${requestId}`),
  dlq: (id: string) => request<DlqItem[]>(`/runs/${id}/dlq`),
  dryRun: (id: string, dlq_ids: string[]) => post<ReplayResult[]>(`/runs/${id}/dlq/dry-run`, { dlq_ids }),
  replay: (id: string, dlq_ids: string[]) => post<ReplayResult[]>(`/runs/${id}/dlq/replay`, { dlq_ids }),
  triageOptions: () => request<TriageOptions>("/triage/options"),
  triage: (id: string, body: { provider: string; model?: string; prompt_version: string }) =>
    post<TriageResponse>(`/runs/${id}/triage`, body),
  evalTiers: () => request<TierInfo[]>("/evals/tiers"),
  estimate: (body: EvalRequest) =>
    request<CostEstimate>(`/evals/estimate${query({
      provider: body.provider, model: body.model, prompt_version: body.prompt_version, judge: body.judge, tier: body.tier,
    })}`),
  startEval: (body: EvalRequest) => post<EvalRunInfo>("/evals/runs", body),
  evalRuns: () => request<EvalRunInfo[]>("/evals/runs"),
  evalRun: (id: string) => request<EvalRunDetail>(`/evals/runs/${id}`),
  evalCase: (id: string, caseId: string) => request<EvalCase>(`/evals/runs/${id}/cases/${caseId}`),
  compare: (a: string, b: string) => request<Comparison>(`/evals/compare${query({ a, b })}`),
  exportUrl: (id: string, format: "md" | "json") => `/api/evals/runs/${id}/export?format=${format}`,
};
