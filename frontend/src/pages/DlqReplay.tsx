import { Ban, Check, CopyX, FlaskConical, Play } from "lucide-react";
import { Fragment, type ReactNode, useState } from "react";
import { Link } from "react-router-dom";
import { api, type DlqItem, type Outcome, type ReplayResult, type RunInfo } from "../api/client";
import { Badge, Button, CodeBlock, ErrorNote, Loading, NoRun, PageTitle, Panel, type Tone } from "../components/ui";
import { plural } from "../lib/format";
import { useRun } from "../lib/run";
import { useAsync } from "../lib/useAsync";

const OUTCOME: Record<Outcome, { tone: Tone; label: string; icon: ReactNode }> = {
  would_succeed: { tone: "ok", label: "Would succeed", icon: <Check aria-hidden /> },
  would_duplicate: { tone: "warn", label: "Would duplicate", icon: <CopyX aria-hidden /> },
  would_fail_validation: { tone: "bad", label: "Would fail validation", icon: <Ban aria-hidden /> },
};
const RESULT: Record<NonNullable<ReplayResult["result"]>, { tone: Tone; label: string }> = {
  applied: { tone: "ok", label: "Applied" },
  deduplicated: { tone: "warn", label: "Skipped, already applied" },
  blocked: { tone: "bad", label: "Blocked, still pending" },
  already_resolved: { tone: "neutral", label: "Already resolved" },
};
const STATUS: Record<DlqItem["status"], { tone: Tone; label: string }> = {
  pending: { tone: "neutral", label: "Pending" },
  replayed: { tone: "ok", label: "Replayed" },
  deduplicated: { tone: "warn", label: "Deduplicated" },
};

export function DlqReplay() {
  const { run, loading, error, reload } = useRun();
  return (
    <>
      <PageTitle sub="Deliveries that ran out of retries. A dry run asks the receiver what it would do with each one. A replay uses the same check and applies each change at most once.">
        DLQ Replay
      </PageTitle>
      {run ? <Queue key={run.id} run={run} onReplayed={reload} /> : <NoRun loading={loading} error={error} />}
    </>
  );
}

function Queue({ run, onReplayed }: { run: RunInfo; onReplayed: () => void }) {
  const queue = useAsync(`dlq:${run.id}`, () => api.dlq(run.id));
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [results, setResults] = useState<ReplayResult[] | null>(null);
  const [busy, setBusy] = useState<"dry" | "replay" | null>(null);
  const [error, setError] = useState<string | null>(null);

  const items = queue.data ?? [];
  const pending = items.filter((i) => i.status === "pending").map((i) => i.dlq_id);
  const chosen = [...selected];
  const wasReplay = results?.some((r) => r.result !== null) ?? false;
  // Execute unlocks only for the exact selection that was dry-run.
  const previewed = results !== null && !wasReplay && results.length === chosen.length
    && results.every((r) => selected.has(r.dlq_id));
  const byId = new Map(results?.map((r) => [r.dlq_id, r]));

  function toggle(ids: string[], on: boolean) {
    const next = new Set(selected);
    for (const id of ids) on ? next.add(id) : next.delete(id);
    setSelected(next);
    setResults(null);
  }

  async function act(kind: "dry" | "replay") {
    setBusy(kind);
    setError(null);
    try {
      setResults(await (kind === "dry" ? api.dryRun : api.replay)(run.id, chosen));
      if (kind === "replay") {
        setSelected(new Set());
        queue.reload();
        onReplayed();
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(null);
    }
  }

  if (queue.error) return <ErrorNote onRetry={queue.reload}>{queue.error}</ErrorNote>;
  if (!queue.data) return <Loading what="dead letters" />;
  if (items.length === 0) {
    return <Panel title="Queue is empty"><p>Nothing was dead-lettered in this incident, so there is nothing to replay.</p></Panel>;
  }
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <Button onClick={() => act("dry")} busy={busy === "dry"} disabled={chosen.length === 0 || busy !== null}>
          {busy !== "dry" && <FlaskConical aria-hidden className="size-4" />}Dry Run Replay
        </Button>
        <Button variant="primary" onClick={() => act("replay")} busy={busy === "replay"} disabled={!previewed || busy !== null}>
          {busy !== "replay" && <Play aria-hidden className="size-4" />}Execute Safe Replay
        </Button>
        <p className="text-muted">
          {chosen.length === 0 ? (pending.length ? "Select items to begin." : "Every item is resolved.")
            : previewed ? `Dry run done for ${chosen.length} selected.` : `${chosen.length} selected. Dry run them first.`}
        </p>
      </div>
      {error && <ErrorNote>{error}</ErrorNote>}
      <div aria-live="polite">{results && <ResultSummary results={results} replayed={wasReplay} />}</div>
      <Panel title={`${pending.length} pending of ${items.length}`} flush>
        <div className="overflow-x-auto">
          <table className="w-full">
            <thead><tr className="border-b border-rule">
              <th className="th">
                <input type="checkbox" className="size-4.5 accent-ink" aria-label="Select all pending items" disabled={pending.length === 0}
                  checked={pending.length > 0 && pending.every((id) => selected.has(id))}
                  onChange={(e) => toggle(pending, e.target.checked)} />
              </th>
              {["Item", "Event", "Last request", "Why it failed", "Attempts", "Status", wasReplay ? "Replay result" : "Dry run"].map((h) => <th key={h} className="th">{h}</th>)}
            </tr></thead>
            <tbody>
              {items.map((item) => {
                const result = byId.get(item.dlq_id);
                return (
                  <Fragment key={item.dlq_id}>
                    <tr className={`border-t border-rule ${selected.has(item.dlq_id) ? "bg-tint" : ""}`}>
                      <td className="td"><input type="checkbox" className="size-4.5 accent-ink" aria-label={`Select ${item.dlq_id}`}
                        disabled={item.status !== "pending"} checked={selected.has(item.dlq_id)}
                        onChange={(e) => toggle([item.dlq_id], e.target.checked)} /></td>
                      <td className="td font-mono text-[13px]">{item.dlq_id}</td>
                      <td className="td">{item.event_type}</td>
                      <td className="td font-mono text-[13px]"><Link className="underline" to={`/traces?run=${run.id}&request=${item.request_id}`}>{item.request_id}</Link></td>
                      <td className="td min-w-48">{item.reason}</td>
                      <td className="td">{item.attempts}</td>
                      <td className="td"><Badge tone={STATUS[item.status].tone}>{STATUS[item.status].label}</Badge></td>
                      <td className="td min-w-60">{result ? <Verdict result={result} /> : <span className="text-muted">Not run</span>}</td>
                    </tr>
                    <tr className={selected.has(item.dlq_id) ? "bg-tint" : ""}><td /><td colSpan={7} className="px-3 pb-2">
                      <details><summary className="w-fit text-sm text-muted underline">Payload</summary>
                        <CodeBlock className="mt-1 break-all whitespace-pre-wrap">{item.payload}</CodeBlock></details>
                    </td></tr>
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      </Panel>
    </div>
  );
}

/** The server's detail text describes what would happen, so an executed item gets its own wording. */
function describe({ result, detail, applied_keys, duplicate_keys }: ReplayResult): string {
  if (result !== "applied" && result !== "deduplicated") return detail;
  const applied = plural(applied_keys.length, "change") + " applied";
  return duplicate_keys.length ? `${applied}, ${plural(duplicate_keys.length, "duplicate")} skipped.` : `${applied}.`;
}

function Verdict({ result }: { result: ReplayResult }) {
  const outcome = OUTCOME[result.outcome];
  return (
    <>
      {result.result ? <Badge tone={RESULT[result.result].tone}>{RESULT[result.result].label}</Badge>
        : <Badge tone={outcome.tone} icon={outcome.icon}>{outcome.label}</Badge>}
      <span className="mt-1 block text-sm text-muted">{describe(result)}</span>
    </>
  );
}

function ResultSummary({ results, replayed }: { results: ReplayResult[]; replayed: boolean }) {
  const n = (test: (r: ReplayResult) => boolean) => results.filter(test).length;
  const applied = results.reduce((sum, r) => sum + r.applied_keys.length, 0);
  const skipped = results.reduce((sum, r) => sum + r.duplicate_keys.length, 0);
  return (
    <p className="border-2 border-ink bg-label px-4 py-3">
      {replayed ? (
        <><strong>Replay finished.</strong> {plural(applied, "change")} applied, {plural(skipped, "duplicate")} prevented,{" "}
          {plural(n((r) => r.result === "blocked"), "item")} blocked and still pending.</>
      ) : (
        <><strong>Dry run only, nothing changed.</strong> {n((r) => r.outcome === "would_succeed")} would succeed,{" "}
          {n((r) => r.outcome === "would_duplicate")} would duplicate, {n((r) => r.outcome === "would_fail_validation")} would fail validation.</>
      )}
    </p>
  );
}
