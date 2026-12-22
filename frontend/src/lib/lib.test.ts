import { describe, expect, it, vi } from "vitest";
import { ApiError, api, type EvalRunInfo, type EventRow } from "../api/client";
import { barWidth } from "../components/Barcode";
import { defaultPair, pickRun } from "../pages/EvalDashboard";
import { comparable, toFilter } from "../pages/TraceInspector";
import { diffJson } from "./diff";
import { humanize, metricDelta, metricValue, plural, statusTone, usd } from "./format";

const event = (request_id: string, over: Partial<EventRow> = {}): EventRow => ({
  request_id, at: "2026-10-01T00:00:00Z", kind: "api_request", source: "a", destination: "b", method: "GET",
  endpoint: "/v1/orders/ord_1", status_code: 200, latency_ms: 10, attempt: 1, event_type: null, event_id: null,
  entity_ids: [], ...over,
});

describe("diffJson", () => {
  it("finds the renamed field in a schema drift", () => {
    const rows = diffJson({ data: { id: 1, customer_id: "c" } }, { data: { id: 1, account_id: "c" } });
    expect(rows.map((r) => [r.path, r.kind])).toEqual([
      ["data.id", "same"], ["data.customer_id", "removed"], ["data.account_id", "added"],
    ]);
  });
  it("walks arrays and treats a type change as one change", () => {
    expect(diffJson([{ s: "ok" }], [{ s: "error" }, 2]).map((r) => [r.path, r.kind])).toEqual([["[0].s", "changed"], ["[1]", "added"]]);
    expect(diffJson({ a: [1] }, { a: { b: 1 } })).toMatchObject([{ path: "a", kind: "changed" }]);
  });
  it("ignores key order and handles empty and null values", () => {
    expect(diffJson({ a: 1, b: 2 }, { b: 2, a: 1 }).every((r) => r.kind === "same")).toBe(true);
    expect(diffJson({ a: {} }, { a: null })).toMatchObject([{ path: "a", kind: "changed" }]);
    expect(diffJson(null, null)).toMatchObject([{ path: "(root)", kind: "same" }]);
  });
});

describe("format", () => {
  it("never shows an unknown cost as free", () => {
    expect([usd(null), usd(0), usd(0.0042), usd(1.5)]).toEqual(["unknown", "$0.00", "$0.0042", "$1.50"]);
  });
  it("writes rate changes in points", () => {
    expect(metricDelta("pass_rate", 0.4167)).toBe("+41.7 pts");
    expect(metricDelta("citation_f1", -0.1)).toBe("−0.100");
    expect(metricDelta("latency_p50_ms", 766)).toBe("+766 ms");
    expect(metricValue("hallucinated_citation_rate", 0.075)).toBe("7.5%");
  });
  it("keeps acronyms and plurals readable", () => {
    expect(humanize("blind_replay_all_dlq")).toBe("Blind replay all DLQ");
    expect(humanize("oauth_token_expired")).toBe("OAuth token expired");
    expect([plural(1, "change"), plural(0, "change")]).toEqual(["1 change", "0 changes"]);
  });
  it("maps status codes to tones", () => {
    expect([200, 404, 504].map(statusTone)).toEqual(["ok", "warn", "bad"]);
  });
});

describe("trace search", () => {
  it("reads a three-digit number as a status code and anything else as text", () => {
    expect(toFilter(" 429 ", "all")).toEqual({ status: 429 });
    expect(toFilter("ord_1234", "5")).toEqual({ status_class: 5, q: "ord_1234" });
    expect(toFilter("", "all")).toEqual({});
  });
  it("offers successful calls of the same shape first", () => {
    const events = [
      event("r1", { status_code: 404 }), event("r2", { status_code: 500, endpoint: "/v1/orders/ord_2" }),
      event("r3", { endpoint: "/v1/orders/ord_3" }), event("r4", { endpoint: "/v1/invoices/inv_1" }),
    ];
    expect(comparable(events[0]!, events).map((e) => e.request_id)).toEqual(["r3", "r2"]);
  });
  it("makes slower requests wider, within limits", () => {
    expect(barWidth(3)).toBeLessThan(barWidth(300));
    expect(barWidth(30_000)).toBeLessThan(barWidth(148_000));
    expect(barWidth(1e12)).toBeLessThanOrEqual(5.5);
  });
});

describe("defaultPair", () => {
  const run = (id: string, prompt_version: string, done = true) =>
    ({ id, prompt_version, model: "m", summary: done ? {} : null }) as unknown as EvalRunInfo;
  it("compares v1 with v2 whichever ran last, and skips unfinished runs", () => {
    expect(defaultPair([run("3", "v2", false), run("2", "v2"), run("1", "v1")])).toEqual({ a: "1", b: "2" });
    expect(defaultPair([run("2", "v1"), run("1", "v2")])).toEqual({ a: "2", b: "1" });
    expect(defaultPair([run("1", "v1")])).toEqual({ a: undefined, b: "1" });
    expect(defaultPair([])).toEqual({ a: undefined, b: undefined });
  });

  const on = (id: string, dataset_hash: string, prompt_version = "v2") => ({ ...run(id, prompt_version), dataset_hash });
  it("never pairs runs on different datasets", () => {
    expect(defaultPair([on("3", "hard"), on("2", "std", "v1"), on("1", "std")])).toEqual({ a: undefined, b: "3" });
    expect(defaultPair([on("3", "hard"), on("2", "std"), on("1", "hard", "v1")])).toEqual({ a: "1", b: "3" });
  });
  it("replaces the other side when a run from another dataset is picked", () => {
    const runs = [on("4", "hard"), on("3", "hard", "v1"), on("2", "std"), on("1", "std", "v1")];
    expect(pickRun(runs, { a: "1", b: "2" }, "b", "1")).toEqual({ a: "1", b: "1" });
    expect(pickRun(runs, { a: "1", b: "2" }, "b", "4")).toEqual({ a: "3", b: "4" });
    expect(pickRun(runs.slice(1), { a: "1", b: "2" }, "a", "3")).toEqual({ a: "3", b: undefined });
  });
});

describe("api client", () => {
  const reply = (status: number, body: unknown) =>
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify(body), { status }));

  it("leaves empty filters out of the query string", async () => {
    const fetch = reply(200, []);
    await api.events("abc", { q: "", status: 429 });
    expect(fetch.mock.calls[0]?.[0]).toBe("/api/runs/abc/events?status=429");
  });
  it("surfaces server messages and validation errors", async () => {
    reply(422, { detail: "Set ANTHROPIC_API_KEY" });
    await expect(api.runs()).rejects.toThrow("Set ANTHROPIC_API_KEY");
    reply(422, { detail: [{ loc: ["body", "seed"], msg: "Input should be positive" }] });
    await expect(api.runs()).rejects.toThrow("seed: Input should be positive");
  });
  it("explains an unreachable API", async () => {
    vi.spyOn(globalThis, "fetch").mockRejectedValue(new TypeError("Failed to fetch"));
    await expect(api.runs()).rejects.toEqual(new ApiError(0, "Could not reach the API. Check that it is running."));
  });
});
