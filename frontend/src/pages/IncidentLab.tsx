import { ArrowRight, Zap } from "lucide-react";
import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, type EventRow, type Noise, type RunInfo, type Scenario } from "../api/client";
import { Barcode, BarcodeKey } from "../components/Barcode";
import {
  Badge, Button, ErrorNote, Field, Loading, PageTitle, Panel, Segmented, StatusCode, type Tone,
} from "../components/ui";
import { clock, statusTone } from "../lib/format";
import { useRun } from "../lib/run";
import { useAsync } from "../lib/useAsync";
import { usePlayback } from "../lib/usePlayback";

const NOISE: { value: Noise; label: string }[] = [
  { value: "low", label: "Low" }, { value: "medium", label: "Medium" }, { value: "high", label: "High" },
];
const SEVERITY: Record<Scenario["severity"], { tone: Tone; label: string }> = {
  critical: { tone: "bad", label: "Critical" },
  major: { tone: "warn", label: "Major" },
  minor: { tone: "neutral", label: "Minor" },
  none: { tone: "ok", label: "No incident" },
};

export function IncidentLab() {
  const scenarios = useAsync("scenarios", api.scenarios);
  const { run, runs, reload } = useRun();
  const navigate = useNavigate();
  const [fault, setFault] = useState<string | null>(null);
  const [noise, setNoise] = useState<Noise>("medium");
  const [seed, setSeed] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [justInjected, setJustInjected] = useState<string | null>(null);

  const chosen = fault ?? scenarios.data?.[0]?.fault_type;

  async function inject() {
    if (!chosen) return;
    setBusy(true);
    setError(null);
    try {
      const created = await api.inject(chosen, { noise, seed: seed === "" ? undefined : Number(seed) });
      setJustInjected(created.id);
      navigate(`/?run=${created.id}`);
      reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <PageTitle sub="Pick a failure, choose how much healthy traffic to bury it in, and inject it. Then find the cause.">
        Incident Lab
      </PageTitle>
      <div className="grid gap-5 xl:grid-cols-[minmax(0,5fr)_minmax(0,6fr)]">
        <Panel title="Scenarios" flush>
          {scenarios.error && <div className="p-4"><ErrorNote onRetry={scenarios.reload}>{scenarios.error}</ErrorNote></div>}
          {!scenarios.data && scenarios.loading && <Loading what="scenarios" />}
          <fieldset className="grid sm:grid-cols-2">
            <legend className="sr-only">Scenario</legend>
            {scenarios.data?.map((s) => (
              <label key={s.fault_type}
                className={`relative border-b border-rule p-3 sm:odd:border-r has-[:focus-visible]:z-10 has-[:focus-visible]:outline-3 has-[:focus-visible]:outline-focus ${
                  s.fault_type === chosen ? "bg-ink text-white" : "hover:bg-tint"}`}>
                <input type="radio" name="scenario" className="sr-only" checked={s.fault_type === chosen}
                  onChange={() => setFault(s.fault_type)} />
                <span className="flex items-center justify-between gap-2">
                  <span className="font-display text-xl leading-tight font-bold">{s.title}</span>
                  <Badge tone={SEVERITY[s.severity].tone}>{SEVERITY[s.severity].label}</Badge>
                </span>
                <span className={`mt-1 block text-sm ${s.fault_type === chosen ? "text-white/80" : "text-muted"}`}>
                  {s.description}
                </span>
              </label>
            ))}
          </fieldset>
          <form className="flex flex-wrap items-end gap-4 p-4" onSubmit={(e) => { e.preventDefault(); void inject(); }}>
            <Segmented label="Noise level" value={noise} options={NOISE} onChange={setNoise} />
            <Field label="Seed (optional)">
              <input className="field w-32" type="number" min={0} max={2147483647} step={1} placeholder="Random"
                value={seed} onChange={(e) => setSeed(e.target.value)} />
            </Field>
            <Button type="submit" variant="primary" busy={busy} disabled={!chosen} className="grow sm:grow-0">
              {!busy && <Zap aria-hidden className="size-4" />}Inject Incident
            </Button>
          </form>
          {error && <div className="px-4 pb-4"><ErrorNote>{error}</ErrorNote></div>}
        </Panel>

        {run ? <LiveRun key={run.id} run={run} animate={justInjected === run.id} /> : (
          <Panel title="Live traffic"><p className="text-muted">Inject an incident to see its traffic arrive here.</p></Panel>
        )}
      </div>

      {runs.length > 0 && (
        <Panel title="Recent incidents" className="mt-5" flush>
          <div className="overflow-x-auto">
            <table className="w-full">
              <thead><tr className="border-b border-rule">
                {["Incident", "Seed", "Noise", "Requests", "4xx", "5xx", "DLQ pending", "Injected"].map((h) => <th key={h} className="th">{h}</th>)}
              </tr></thead>
              <tbody>
                {runs.slice(0, 12).map((r) => (
                  <tr key={r.id} className={`border-b border-rule last:border-0 ${r.id === run?.id ? "bg-tint" : ""}`}>
                    <td className="td whitespace-nowrap"><Link className="font-semibold underline" to={`/?run=${r.id}`}>{r.title}</Link></td>
                    <td className="td font-mono text-[13px]">{r.seed}</td>
                    <td className="td">{r.noise}</td>
                    <td className="td">{r.counts.total}</td>
                    <td className="td">{r.counts.client_4xx}</td>
                    <td className="td">{r.counts.server_5xx}</td>
                    <td className="td whitespace-nowrap">{r.counts.dlq_pending} of {r.counts.dlq_total}</td>
                    <td className="td whitespace-nowrap">{new Date(r.created_at).toLocaleString()}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Panel>
      )}
    </>
  );
}

function LiveRun({ run, animate }: { run: RunInfo; animate: boolean }) {
  const events = useAsync(`events:${run.id}`, () => api.events(run.id));
  const dlq = useAsync(`dlq:${run.id}`, () => api.dlq(run.id));
  const navigate = useNavigate();
  const rows = events.data ?? [];
  const { shown, playing, skip } = usePlayback(rows.length, animate);
  const visible = rows.slice(0, shown);
  const count = (tone: string) => visible.filter((e) => statusTone(e.status_code) === tone).length;
  const now = visible.at(-1)?.at;
  // While traffic plays back, count only the dead letters that exist by that point on the virtual clock.
  const dead = (dlq.data ?? []).filter((d) => !playing || (now && d.enqueued_at <= now)).length;
  const open = (e: string) => navigate(`/traces?run=${run.id}&request=${e}`);

  const counters: { label: string; value: number; color: string }[] = [
    { label: "2xx", value: count("ok"), color: "text-ink" },
    { label: "4xx", value: count("warn"), color: "text-warn-text" },
    { label: "5xx", value: count("bad"), color: "text-bad-text" },
    { label: "Dead letters", value: dead, color: "text-ink" },
  ];

  return (
    <Panel title={run.title} flush aside={
      playing ? <Button className="h-8" onClick={skip}>Skip to end</Button>
        : <span className="flex h-8 items-center font-mono text-[13px] text-muted">{run.id}</span>}>
      <dl className="grid grid-cols-4 border-b-2 border-ink">
        {counters.map((c) => (
          <div key={c.label} className="border-ink px-3 py-2 not-first:border-l-2">
            <dt className="text-sm font-semibold text-muted">{c.label}</dt>
            <dd className={`font-display text-5xl leading-none font-bold tabular-nums ${c.color}`}>{c.value}</dd>
          </div>
        ))}
      </dl>
      {events.error && <div className="p-4"><ErrorNote onRetry={events.reload}>{events.error}</ErrorNote></div>}
      {!events.data && events.loading && <Loading what="traffic" />}
      {rows.length > 0 && (
        <>
          <div className="space-y-2 border-b-2 border-ink p-4">
            <Barcode events={rows} shown={shown} onSelect={open} />
            <BarcodeKey />
          </div>
          <Feed events={visible} runId={run.id} />
          <div className="flex flex-wrap gap-x-6 gap-y-2 border-t-2 border-ink px-4 py-3 font-semibold">
            {[["/traces", "Inspect traces"], ["/dlq", "Open the DLQ"], ["/triage", "Run AI triage"]].map(([to, label]) => (
              <Link key={to} to={`${to}?run=${run.id}`} className="inline-flex items-center gap-1 underline">
                {label}<ArrowRight aria-hidden className="size-4" />
              </Link>
            ))}
          </div>
        </>
      )}
    </Panel>
  );
}

function Feed({ events, runId }: { events: EventRow[]; runId: string }) {
  return (
    <div className="h-72 overflow-auto" tabIndex={0} role="region" aria-label="Event feed, newest first">
      <table className="w-full text-sm">
        <tbody>
          {events.toReversed().map((e) => (
            <tr key={e.request_id} className="feed-in border-b border-rule last:border-0">
              <td className="py-1.5 pl-4 font-mono text-[13px] text-muted">{clock(e.at).slice(0, 8)}</td>
              <td className="px-3 py-1.5"><StatusCode code={e.status_code} /></td>
              <td className="py-1.5 font-mono text-[13px]">
                <Link className="underline decoration-rule hover:decoration-ink" to={`/traces?run=${runId}&request=${e.request_id}`}>
                  {e.request_id}
                </Link>
              </td>
              <td className="w-full max-w-0 truncate py-1.5 pr-4 pl-3">
                <span className="font-mono text-[13px]">{e.method} {e.endpoint}</span>
                {e.event_type && <span className="text-muted"> {e.event_type}</span>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
