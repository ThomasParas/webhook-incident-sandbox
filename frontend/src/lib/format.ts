export type StatusTone = "ok" | "warn" | "bad";

export function statusTone(code: number): StatusTone {
  if (code >= 500) return "bad";
  if (code >= 400) return "warn";
  return "ok";
}

/** Virtual clock time. Always UTC, because one scenario is about UTC midnight. */
export function clock(iso: string): string {
  return new Date(iso).toISOString().slice(11, 23);
}

export function ms(value: number): string {
  return value >= 1000 ? `${(value / 1000).toFixed(value >= 10_000 ? 0 : 1)} s` : `${Math.round(value)} ms`;
}

export function usd(value: number | null): string {
  if (value === null) return "unknown";
  if (value === 0) return "$0.00";
  return value < 0.01 ? `$${value.toFixed(4)}` : `$${value.toFixed(2)}`;
}

const ACRONYMS: Record<string, string> = { dlq: "DLQ", oauth: "OAuth", hmac: "HMAC", utc: "UTC", f1: "F1" };

/** blind_replay_all_dlq -> "Blind replay all DLQ" */
export function humanize(id: string): string {
  const text = id.split("_").map((word) => ACRONYMS[word] ?? word).join(" ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export function plural(n: number, noun: string): string {
  return `${n} ${noun}${n === 1 ? "" : "s"}`;
}

export function metricValue(metric: string, value: number | null): string {
  if (value === null) return "n/a";
  if (metric === "total_cost_usd") return usd(value);
  if (metric.startsWith("latency")) return ms(value);
  if (metric.endsWith("f1")) return value.toFixed(3);
  return `${(value * 100).toFixed(1)}%`;
}

/** Signed change. Rates are in percentage points, not percent. */
export function metricDelta(metric: string, delta: number | null): string {
  if (delta === null) return "n/a";
  const sign = delta > 0 ? "+" : delta < 0 ? "−" : "±";
  const size = Math.abs(delta);
  if (metric === "total_cost_usd") return `${sign}${usd(size)}`;
  if (metric.startsWith("latency")) return `${sign}${ms(size)}`;
  if (metric.endsWith("f1")) return `${sign}${size.toFixed(3)}`;
  return `${sign}${(size * 100).toFixed(1)} pts`;
}
