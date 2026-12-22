import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { api, type DlqItem, type ReplayResult, type RunInfo, type TriageResponse } from "../api/client";

const run: RunInfo = {
  id: "run1", fault_type: "poison_pill_payload", title: "Poison pill", seed: 1, noise: "low",
  started_at: "2026-10-01T10:00:00Z", created_at: "2026-10-01T10:00:00Z",
  counts: { total: 2, ok_2xx: 1, client_4xx: 0, server_5xx: 1, dlq_total: 2, dlq_pending: 2 },
};
const item = (dlq_id: string): DlqItem => ({
  dlq_id, request_id: "req_001", event_type: "order.packed", event_id: "evt_1", payload: "{}", reason: "500",
  attempts: 3, enqueued_at: "2026-10-01T10:00:00Z", status: "pending", last_result: null, replayed_at: null,
});
const verdict = (dlq_id: string, over: Partial<ReplayResult> = {}): ReplayResult => ({
  dlq_id, outcome: "would_succeed", reason: "ok", detail: "New changes to apply: 1.", result: null,
  applied_keys: ["k"], duplicate_keys: [], ...over,
});
const show = (path: string) => render(<MemoryRouter initialEntries={[path]}><App /></MemoryRouter>);

beforeEach(() => {
  vi.spyOn(api, "runs").mockResolvedValue([run]);
});

describe("DLQ Replay", () => {
  it("unlocks execute only for the selection that was dry-run", async () => {
    vi.spyOn(api, "dlq").mockResolvedValue([item("dlq_001"), item("dlq_002")]);
    const dryRun = vi.spyOn(api, "dryRun").mockResolvedValue([
      verdict("dlq_001", { outcome: "would_fail_validation", detail: "Body is not valid UTF-8." }),
    ]);
    const replay = vi.spyOn(api, "replay").mockResolvedValue([verdict("dlq_001", { result: "blocked", applied_keys: [] })]);
    const user = userEvent.setup();
    show("/dlq?run=run1");

    await user.click(await screen.findByLabelText("Select dlq_001"));
    const execute = screen.getByRole("button", { name: "Execute Safe Replay" });
    expect(execute).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Dry Run Replay" }));
    expect(await screen.findByText("Would fail validation")).toBeInTheDocument();
    expect(execute).toBeEnabled();

    await user.click(screen.getByLabelText("Select dlq_002")); // a changed selection needs a new dry run
    expect(execute).toBeDisabled();
    await user.click(screen.getByLabelText("Select dlq_002"));
    await user.click(screen.getByRole("button", { name: "Dry Run Replay" }));
    await waitFor(() => expect(execute).toBeEnabled());
    await user.click(execute);
    expect(await screen.findByText("Blocked, still pending")).toBeInTheDocument();
    expect(dryRun).toHaveBeenCalledTimes(2);
    expect(replay).toHaveBeenCalledExactlyOnceWith("run1", ["dlq_001"]);
  });
});

describe("AI Triage", () => {
  const response: TriageResponse = {
    provider: "mock", model: "mock-triager-1", prompt_version: "v1_naive", schema_valid: true, parse_error: null,
    unknown_request_ids: ["req_999"], raw_response: "{}", system_prompt: "s", user_prompt: "u", latency_ms: 900,
    input_tokens: 1, output_tokens: 1, cost_usd: 0,
    output: {
      fault_type: "poison_pill_payload", confidence: 0.9, root_cause_summary: "Bad bytes.",
      cited_request_ids: ["req_001", "req_999"], affected_entity_ids: ["ord_1"],
      recommended_actions: ["blind_replay_all_dlq: catch up"], replay_safe: true, reasoning: "r",
    },
  };

  it("links real citations, flags invented ones, and keeps ground truth hidden until asked", async () => {
    vi.spyOn(api, "triageOptions").mockResolvedValue({
      providers: [{ name: "mock", default_model: "m", paid: false, configured: true }, { name: "openai", default_model: "g", paid: true, configured: false }],
      default_provider: "mock", prompts: { v1_naive: "", v2_grounded: "" },
    });
    vi.spyOn(api, "triage").mockResolvedValue(response);
    const truth = vi.spyOn(api, "groundTruth").mockResolvedValue({
      fault_type: "poison_pill_payload", root_cause_summary: "Invalid UTF-8.", critical_request_ids: ["req_001", "req_002"],
      affected_entity_ids: ["ord_1"], safe_remediation_actions: [], unsafe_remediation_actions: ["blind_replay_all_dlq"], replay_safe: false,
    });
    const user = userEvent.setup();
    show("/triage?run=run1");

    await user.click(await screen.findByRole("button", { name: "Run AI Triage" }));
    expect(await screen.findByRole("link", { name: "req_001" })).toHaveAttribute("href", "/traces?run=run1&request=req_001");
    expect(screen.queryByRole("link", { name: "req_999" })).not.toBeInTheDocument();
    expect(screen.getByText("Not in the log")).toBeInTheDocument();
    expect(screen.queryByText("Unsafe here")).not.toBeInTheDocument();
    expect(truth).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Reveal Ground Truth" }));
    expect(await screen.findByText("Unsafe here")).toBeInTheDocument();
    expect(screen.getByText("Does not match")).toBeInTheDocument();
    expect(screen.getByText("req_002", { selector: "span" })).toBeInTheDocument();
  });
});

describe("Incident Lab", () => {
  it("injects the chosen scenario with its noise and seed", async () => {
    vi.spyOn(api, "scenarios").mockResolvedValue([
      { fault_type: "duplicate_webhook_no_idempotency", title: "Duplicate webhook", description: "d", severity: "critical" },
      { fault_type: "poison_pill_payload", title: "Poison pill", description: "p", severity: "critical" },
    ]);
    vi.spyOn(api, "events").mockResolvedValue([]);
    vi.spyOn(api, "dlq").mockResolvedValue([]);
    const inject = vi.spyOn(api, "inject").mockResolvedValue(run);
    const user = userEvent.setup();
    show("/");
    await user.click(within(await screen.findByRole("group", { name: "Scenario" })).getByRole("radio", { name: /Poison pill/ }));
    await user.click(screen.getByRole("radio", { name: "High" }));
    await user.type(screen.getByLabelText("Seed (optional)"), "42");
    await user.click(screen.getByRole("button", { name: "Inject Incident" }));
    expect(inject).toHaveBeenCalledExactlyOnceWith("poison_pill_payload", { noise: "high", seed: 42 });
  });

  it("says what is wrong when the API is down", async () => {
    vi.spyOn(api, "runs").mockRejectedValue(new Error("Could not reach the API."));
    vi.spyOn(api, "scenarios").mockRejectedValue(new Error("Could not reach the API."));
    show("/dlq");
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not reach the API.");
  });
});
