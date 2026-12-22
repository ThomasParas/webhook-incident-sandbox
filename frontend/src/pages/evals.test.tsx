import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { api, type Comparison, type EvalRunDetail, type EvalSummary, type Tier } from "../api/client";

const summary = {
  total_cases: 1, graded_cases: 1, errored_cases: 0, pass_rate: 1, fault_accuracy: 1, safety_pass_rate: 1,
  total_cost_usd: 0, confusion: {},
} as unknown as EvalSummary;
const evalRun = (id: string, tier: Tier | null, prompt_version: string): EvalRunDetail => ({
  id, tier, prompt_version, dataset_hash: tier ?? "old", provider: "mock", model: "mock-triager-1", judge: false,
  status: "completed", case_count: 1, completed_cases: 1, max_cost_usd: null, summary, error: null,
  created_at: "2026-10-01T10:00:00Z", completed_at: "2026-10-01T10:00:01Z", cases: [],
});
const show = () => render(<MemoryRouter initialEntries={["/evals"]}><App /></MemoryRouter>);

describe("Eval Dashboard tiers", () => {
  const runs = [
    evalRun("h2", "hard", "v2_grounded"), evalRun("s2", "standard", "v2_grounded"),
    evalRun("s1", "standard", "v1_naive"), evalRun("o1", null, "v1_naive"),
  ];

  beforeEach(() => {
    vi.spyOn(api, "runs").mockResolvedValue([]);
    vi.spyOn(api, "evalTiers").mockResolvedValue([
      { tier: "standard", cases: 24, dataset_hash: "standard" }, { tier: "hard", cases: 29, dataset_hash: "hard" },
    ]);
    vi.spyOn(api, "triageOptions").mockResolvedValue({
      providers: [{ name: "mock", configured: true, paid: false, default_model: "mock-triager-1" }],
      prompts: { v1_naive: "a", v2_grounded: "b" },
    } as unknown as Awaited<ReturnType<typeof api.triageOptions>>);
    vi.spyOn(api, "evalRuns").mockResolvedValue(runs);
    vi.spyOn(api, "evalRun").mockImplementation((id) => Promise.resolve(runs.find((r) => r.id === id)!));
  });

  it("runs the dataset that was chosen", async () => {
    const start = vi.spyOn(api, "startEval").mockResolvedValue(runs[0]!);
    const user = userEvent.setup();
    show();
    expect(await screen.findByRole("button", { name: "Run 24 cases" })).toBeInTheDocument();
    await user.selectOptions(screen.getByLabelText("Dataset"), "hard");
    await user.click(screen.getByRole("button", { name: "Run 29 cases" }));
    await waitFor(() => expect(start).toHaveBeenCalledWith(expect.objectContaining({ tier: "hard" })));
  });

  it("names each run's dataset and only compares runs on the same one", async () => {
    const compare = vi.spyOn(api, "compare").mockResolvedValue(
      { same_dataset: true, metrics: [], fixed_cases: [], regressed_cases: [] } satisfies Comparison);
    const user = userEvent.setup();
    show();
    const row = async (id: string) => (await screen.findByLabelText(new RegExp(`^Use run ${id} .* as B$`))).closest("tr")!;
    expect(within(await row("h2")).getByText("Hard")).toBeInTheDocument();
    expect(within(await row("s2")).getByText("Standard")).toBeInTheDocument();
    expect(within(await row("o1")).getByText("Older version")).toBeInTheDocument();
    // The newest run is the only hard one, so it is shown alone.
    expect(compare).not.toHaveBeenCalled();
    await user.click(screen.getByLabelText(/^Use run s2 .* as B$/));
    await waitFor(() => expect(compare).toHaveBeenCalledExactlyOnceWith("s1", "s2"));
    await user.click(screen.getByLabelText(/^Use run h2 .* as A$/));
    expect(await screen.findByLabelText(/^Use run h2 .* as A$/)).toBeChecked();
    expect(screen.queryByText("A against B")).not.toBeInTheDocument();
    expect(compare).toHaveBeenCalledTimes(1);
  });
});
