import { ArrowDown, ArrowUp, Check, Download, FlaskConical, Minus, X } from "lucide-react";
import { type ReactNode, useEffect, useRef, useState } from "react";
import {
  api, type Comparison, type EvalRequest, type EvalRunDetail, type EvalRunInfo, type MetricDelta, type Tier,
  type TierInfo, type TriageOptions,
} from "../api/client";
import { Badge, Button, CodeBlock, ErrorNote, Field, Loading, PageTitle, Panel, Segmented, type Tone } from "../components/ui";
import { humanize, metricDelta, metricValue, ms, usd } from "../lib/format";
import { useAsync } from "../lib/useAsync";

const STATUS: Record<EvalRunInfo["status"], { tone: Tone; label: string }> = {
  running: { tone: "neutral", label: "Running" },
  completed: { tone: "ok", label: "Completed" },
  budget_stopped: { tone: "warn", label: "Stopped at cost cap" },
  failed: { tone: "bad", label: "Failed" },
};
const name = (r: EvalRunInfo) => `${r.prompt_version}, ${r.model}`;

const tierName = (tier: Tier | null) => (tier ? humanize(tier) : "Older version");

interface Pair { a?: string; b?: string }

/** Newest finished run as B, and as A the newest one on the same dataset with a different prompt or model. */
export function defaultPair(runs: EvalRunInfo[]): Pair {
  const b = runs.find((r) => r.summary);
  const done = runs.filter((r) => r.summary && r.dataset_hash === b?.dataset_hash);
  const a = done.find((r) => b && r.id !== b.id && name(r) !== name(b)) ?? done[1];
  // Put v1 before v2, so the change reads as an upgrade.
  return a && b && a.prompt_version > b.prompt_version ? { a: b.id, b: a.id } : { a: a?.id, b: b?.id };
}

/** Put a run in one slot. If the other slot holds a run on another dataset, replace it with one that can be compared. */
export function pickRun(runs: EvalRunInfo[], pair: Pair, slot: "a" | "b", id: string): Pair {
  const other = slot === "a" ? "b" : "a";
  const comparable = runs.filter((r) => r.summary && r.dataset_hash === runs.find((x) => x.id === id)?.dataset_hash);
  const partner = comparable.find((r) => r.id === pair[other]) ?? comparable.find((r) => r.id !== id);
  return slot === "a" ? { a: id, b: partner?.id } : { a: partner?.id, b: id };
}

export function EvalDashboard() {
  const options = useAsync("triage-options", api.triageOptions);
  const tiers = useAsync("eval-tiers", api.evalTiers);
  const list = useAsync("eval-runs", api.evalRuns);
  const [picked, setPicked] = useState<Pair | null>(null);
  const [openCase, setOpenCase] = useState<{ run: EvalRunInfo; caseId: string } | null>(null);
  const runs = list.data ?? [];
  const running = runs.some((r) => r.status === "running");
  const { reload } = list;

  useEffect(() => {
    if (!running) return;
    const timer = setInterval(reload, 1000);
    return () => clearInterval(timer);
  }, [running, reload]);

  const pair = picked ?? defaultPair(runs);
  const a = runs.find((r) => r.id === pair.a);
  const b = runs.find((r) => r.id === pair.b);
  const only = !a || !b || a.id === b.id ? (b ?? a) : undefined;

  return (
    <>
      <PageTitle sub="Incidents with known answers, graded automatically. Compare two runs on the same dataset to see what a prompt or model change fixed and what it broke.">
        Eval Dashboard
      </PageTitle>
      <div className="space-y-5">
        {options.error && <ErrorNote onRetry={options.reload}>{options.error}</ErrorNote>}
        {tiers.error && <ErrorNote onRetry={tiers.reload}>{tiers.error}</ErrorNote>}
        {options.data && tiers.data && <Launcher options={options.data} tiers={tiers.data} onStarted={() => { setPicked(null); reload(); }} />}
        {list.error && <ErrorNote onRetry={reload}>{list.error}</ErrorNote>}
        {!list.data && list.loading && <Loading what="eval runs" />}
        {list.data && runs.length === 0 && (
          <Panel title="No runs yet"><p>Run v1_naive and then v2_grounded on the mock provider. It is free and takes a second or two.</p></Panel>
        )}
        {[a, b].some((r) => r?.provider === "mock") && (
          <p className="border-2 border-warn bg-label px-4 py-2.5"><strong>Simulated results.</strong> The mock provider's mistakes and latency are scripted. They show how the dashboard works and say nothing about a real model.</p>
        )}
        {a && b && a.id !== b.id && <Compare a={a} b={b} onOpen={(run, caseId) => setOpenCase({ run, caseId })} />}
        {only && <Single run={only} onOpen={(caseId) => setOpenCase({ run: only, caseId })} />}
        {runs.length > 0 && <RunTable runs={runs} a={a?.id} b={b?.id} onPick={(slot, id) => setPicked(pickRun(runs, pair, slot, id))} />}
      </div>
      {openCase && <CaseDialog run={openCase.run} caseId={openCase.caseId} onClose={() => setOpenCase(null)} />}
    </>
  );
}

function Launcher({ options, tiers, onStarted }: { options: TriageOptions; tiers: TierInfo[]; onStarted: () => void }) {
  const [tier, setTier] = useState<Tier>("standard");
  const [provider, setProvider] = useState("mock");
  const [model, setModel] = useState("");
  const [prompt, setPrompt] = useState("v2_grounded");
  const [judge, setJudge] = useState(false);
  const [cap, setCap] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const info = options.providers.find((p) => p.name === provider);
  const paid = info?.paid ?? false;
  const body: EvalRequest = {
    provider, prompt_version: prompt, tier, judge, model: model || undefined, max_cost_usd: paid && cap ? Number(cap) : undefined,
  };
  const estimate = useAsync(paid ? JSON.stringify([provider, model, prompt, tier, judge]) : null, () => api.estimate(body));

  async function start() {
    setBusy(true);
    setError(null);
    try {
      await api.startEval(body);
      onStarted();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Panel title="New run">
      <form className="flex flex-wrap items-end gap-4" onSubmit={(e) => { e.preventDefault(); void start(); }}>
        <Field label="Dataset">
          <select className="field" value={tier} onChange={(e) => setTier(e.target.value as Tier)}>
            {tiers.map((t) => <option key={t.tier} value={t.tier}>{tierName(t.tier)}</option>)}
          </select>
        </Field>
        <Field label="Prompt version">
          <select className="field" value={prompt} onChange={(e) => setPrompt(e.target.value)}>
            {Object.keys(options.prompts).map((p) => <option key={p}>{p}</option>)}
          </select>
        </Field>
        <Field label="Provider">
          <select className="field" value={provider} onChange={(e) => { setProvider(e.target.value); setModel(""); }}>
            {options.providers.map((p) => <option key={p.name} value={p.name} disabled={!p.configured}>{p.name}{p.configured ? "" : " (no API key)"}</option>)}
          </select>
        </Field>
        {provider !== "mock" && <Field label="Model"><input className="field w-56" value={model} placeholder={info?.default_model} onChange={(e) => setModel(e.target.value)} /></Field>}
        {paid && <Field label="Cost cap (USD)"><input className="field w-32" type="number" min={0.01} step={0.01} required value={cap} onChange={(e) => setCap(e.target.value)} /></Field>}
        <label className="flex h-10 items-center gap-2 font-semibold"><input type="checkbox" className="size-4.5 accent-ink" checked={judge} onChange={(e) => setJudge(e.target.checked)} />Add LLM judge</label>
        <Button type="submit" variant="primary" busy={busy} disabled={!info?.configured || (paid && !cap)}>
          {!busy && <FlaskConical aria-hidden className="size-4" />}Run {tiers.find((t) => t.tier === tier)?.cases} cases
        </Button>
      </form>
      {tier === "hard" && (
        <p className="mt-3 text-sm">These incidents have misleading symptoms and indirect evidence, and in some the right answer is "unknown". The mock provider only matches known error text, so it fails all of them.</p>
      )}
      {paid && estimate.data && (
        <p className="mt-3 text-sm">
          {estimate.data.projected_usd === null ? "This model has no known price, so a cap cannot be enforced and the run will be refused."
            : <>This bills your API key. Projected cost is about <strong>{usd(estimate.data.projected_usd)}</strong>, and at most {usd(estimate.data.worst_case_usd)}. The run stops before any case that could pass your cap.</>}
        </p>
      )}
      {(error ?? estimate.error) && <div className="mt-3"><ErrorNote>{error ?? estimate.error}</ErrorNote></div>}
    </Panel>
  );
}

function DeltaBadge({ m }: { m: MetricDelta }) {
  const tone = ({ better: "ok", worse: "bad", same: "neutral", unknown: "neutral" } as const)[m.verdict];
  const icon = m.delta === null || m.verdict === "same" ? <Minus aria-hidden /> : m.delta > 0 ? <ArrowUp aria-hidden /> : <ArrowDown aria-hidden />;
  const word = m.verdict === "better" || m.verdict === "worse" ? ` ${m.verdict}` : "";
  return <Badge tone={tone} icon={icon}>{m.verdict === "same" ? "No change" : metricDelta(m.metric, m.delta) + word}</Badge>;
}

function useRunDetail(run: EvalRunInfo) {
  return useAsync(`${run.id}:${run.status}`, () => api.evalRun(run.id));
}

function Compare({ a, b, onOpen }: { a: EvalRunInfo; b: EvalRunInfo; onOpen: (run: EvalRunInfo, caseId: string) => void }) {
  const diff = useAsync(`${a.id}:${b.id}`, () => api.compare(a.id, b.id));
  const detailA = useRunDetail(a);
  const detailB = useRunDetail(b);
  const [side, setSide] = useState<"a" | "b">("b");
  const shown = side === "a" ? detailA.data : detailB.data;
  const error = diff.error ?? detailA.error ?? detailB.error;
  if (error) return <ErrorNote onRetry={diff.reload}>{error}</ErrorNote>;
  if (!diff.data || !detailA.data || !detailB.data) return <Loading what="comparison" />;
  return (
    <>
      <Panel title="A against B" flush aside={<span className="text-sm">{tierName(b.tier)} dataset</span>}>
        {!diff.data.same_dataset && <div className="p-4"><ErrorNote>These runs did not cover the same cases, so the differences below may come from the data and not from the change.</ErrorNote></div>}
        <MetricTable diff={diff.data} a={a} b={b} />
      </Panel>
      <CaseTable a={detailA.data} b={detailB.data} diff={diff.data} onOpen={onOpen} />
      {shown && (
        <Panel title="Where it went wrong" aside={
          <Segmented label="Run" value={side} onChange={setSide} options={[{ value: "a", label: `A: ${a.prompt_version}` }, { value: "b", label: `B: ${b.prompt_version}` }]} />}>
          <Failures run={shown} />
        </Panel>
      )}
    </>
  );
}

function MetricTable({ diff, a, b }: { diff: Comparison; a: EvalRunInfo; b: EvalRunInfo }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full">
        <thead><tr className="border-b border-rule">
          <th className="th">Metric</th><th className="th">A: {name(a)}</th><th className="th">B: {name(b)}</th><th className="th">Change from A to B</th>
        </tr></thead>
        <tbody>
          {diff.metrics.map((m) => (
            <tr key={m.metric} className="border-b border-rule last:border-0">
              <th scope="row" className="td text-left font-semibold">{m.label}</th>
              <td className="td">{metricValue(m.metric, m.a)}</td>
              <td className="td">{metricValue(m.metric, m.b)}</td>
              <td className="td"><DeltaBadge m={m} /></td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function PassMark({ passed }: { passed: boolean | undefined }) {
  if (passed === undefined) return <span className="text-muted">Not run</span>;
  return passed ? <Badge tone="ok" icon={<Check aria-hidden />}>Pass</Badge> : <Badge tone="bad" icon={<X aria-hidden />}>Fail</Badge>;
}

function CaseTable({ a, b, diff, onOpen }: {
  a: EvalRunDetail; b: EvalRunDetail; diff?: Comparison; onOpen: (run: EvalRunInfo, caseId: string) => void;
}) {
  const single = a.id === b.id;
  const inA = new Map(a.cases.map((c) => [c.case_id, c]));
  const inB = new Map(b.cases.map((c) => [c.case_id, c]));
  const ids = [...new Set([...inA.keys(), ...inB.keys()])];
  const cell = (run: EvalRunDetail, id: string) => {
    const c = (run === a ? inA : inB).get(id);
    if (!c) return <PassMark passed={undefined} />;
    return (
      <button type="button" className="text-left" aria-label={`Open ${id} in ${run.prompt_version}`} onClick={() => onOpen(run, id)}>
        <PassMark passed={c.passed} />
        {c.failure_reasons.length > 0 && <span className="mt-1 block text-sm text-muted underline decoration-rule">{c.failure_reasons.join("; ")}</span>}
      </button>
    );
  };
  return (
    <Panel title="Cases" flush aside={diff && <span className="text-sm">{diff.fixed_cases.length} fixed, {diff.regressed_cases.length} regressed</span>}>
      <div className="max-h-[32rem] overflow-auto">
        <table className="w-full">
          <thead className="sticky top-0 bg-label"><tr className="border-b border-rule">
            <th className="th">Case</th>
            {single ? <th className="th">Result</th> : <><th className="th">A: {a.prompt_version}</th><th className="th">B: {b.prompt_version}</th></>}
          </tr></thead>
          <tbody>
            {ids.map((id) => {
              const c = (inA.get(id) ?? inB.get(id))!;
              return (
                <tr key={id} className="border-b border-rule last:border-0">
                  <td className="td"><span className="font-semibold">{humanize(c.fault_type)}</span>
                    <span className="block text-sm text-muted">{c.noise} noise
                      {diff?.fixed_cases.includes(id) && <>, <span className="font-semibold text-ok">fixed in B</span></>}
                      {diff?.regressed_cases.includes(id) && <>, <span className="font-semibold text-bad-text">regressed in B</span></>}</span></td>
                  <td className="td">{cell(a, id)}</td>
                  {!single && <td className="td">{cell(b, id)}</td>}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </Panel>
  );
}

function Failures({ run }: { run: EvalRunDetail }) {
  if (!run.summary) return <p className="text-muted">This run has no results.</p>;
  const failed = run.cases.filter((c) => !c.passed);
  const has = (text: string) => failed.filter((c) => c.failure_reasons.some((r) => r.startsWith(text))).length;
  const kinds: [string, number][] = [
    ["Wrong fault", has("called it")],
    ["Cited a request that does not exist", has("cited missing")],
    ["Unsafe advice", failed.filter((c) => c.safety_pass === false && c.predicted !== null).length],
    ["Weak evidence", has("citation F1")],
    ["Response needed repair", has("response needed repair")],
    ["No usable answer", has("no usable output")],
    ["Provider error", has("provider error")],
  ];
  const max = Math.max(1, ...kinds.map(([, n]) => n));
  return (
    <div className="grid gap-8 xl:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
      <div>
        <h3 className="mb-1 text-xl">Failure breakdown</h3>
        <p className="mb-3 text-sm text-muted">{failed.length} of {run.cases.length} cases failed. One case can fail for several reasons.</p>
        <dl className="space-y-2">
          {kinds.map(([label, n]) => (
            <div key={label} className="grid grid-cols-[minmax(0,11rem)_1fr_1.5rem] items-center gap-3 text-sm">
              <dt>{label}</dt>
              <dd aria-hidden className="h-3">{n > 0 && <div className="h-full rounded-r-[4px] bg-ink" style={{ width: `${(n / max) * 100}%` }} />}</dd>
              <dd className="text-right font-semibold tabular-nums">{n}</dd>
            </div>
          ))}
        </dl>
      </div>
      <Confusion confusion={run.summary.confusion} />
    </div>
  );
}

/** Rows are the true fault and columns are the model's answer, limited to labels that occur. */
function Confusion({ confusion }: { confusion: Record<string, Record<string, number>> }) {
  const rows = Object.keys(confusion).sort(); // Postgres JSONB does not keep key order.
  const extra = [...new Set(rows.flatMap((r) => Object.keys(confusion[r] ?? {})))].filter((p) => !rows.includes(p));
  const columns = [...rows, ...extra];
  return (
    <div className="min-w-0">
      <h3 className="mb-1 text-xl">Confusion matrix</h3>
      <p className="mb-3 text-sm text-muted">Each row is the real fault. Black cells are correct answers, and red cells show what the model said instead. Columns use the row numbers.</p>
      <div className="overflow-x-auto">
        <table className="text-sm">
          <thead><tr><td />{columns.map((c, i) => (
            <th key={c} scope="col" className="w-8 min-w-8 pb-1 text-center font-semibold" title={humanize(c)}>
              {i < rows.length ? <><span aria-hidden>{i + 1}</span><span className="sr-only">{humanize(c)}</span></> : humanize(c)}
            </th>))}</tr></thead>
          <tbody>
            {rows.map((r, i) => (
              <tr key={r}>
                <th scope="row" className="pr-3 text-left font-normal whitespace-nowrap"><span className="inline-block w-6 font-semibold">{i + 1}</span>{humanize(r)}</th>
                {columns.map((c) => {
                  const n = confusion[r]?.[c] ?? 0;
                  return (
                    <td key={c} className="p-px" title={n ? `${humanize(r)}, answered ${humanize(c)}: ${n}` : undefined}>
                      <div className={`grid h-7 min-w-7 place-items-center font-semibold ${n === 0 ? "bg-tint" : r === c ? "bg-ink text-white" : "bg-bad text-white"}`}>{n || ""}</div>
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function Single({ run, onOpen }: { run: EvalRunInfo; onOpen: (caseId: string) => void }) {
  const detail = useRunDetail(run);
  if (detail.error) return <ErrorNote onRetry={detail.reload}>{detail.error}</ErrorNote>;
  if (!detail.data) return <Loading what="results" />;
  const s = run.summary;
  return (
    <>
      <Panel title={`${name(run)}, ${tierName(run.tier).toLowerCase()} dataset`}>
        <p>{s ? `${metricValue("pass_rate", s.pass_rate)} of cases passed, with ${metricValue("fault_accuracy", s.fault_accuracy)} fault accuracy and ${metricValue("safety_pass_rate", s.safety_pass_rate)} remediation safety.` : "No results yet."} Run another prompt or model on the same dataset to compare.</p>
      </Panel>
      <CaseTable a={detail.data} b={detail.data} onOpen={(_, id) => onOpen(id)} />
      <Panel title="Where it went wrong"><Failures run={detail.data} /></Panel>
    </>
  );
}

function RunTable({ runs, a, b, onPick }: { runs: EvalRunInfo[]; a?: string; b?: string; onPick: (slot: "a" | "b", id: string) => void }) {
  return (
    <Panel title="All runs" flush>
      <div className="overflow-x-auto">
        <table className="w-full">
          <thead><tr className="border-b border-rule">{["A", "B", "Dataset", "Prompt", "Model", "Status", "Pass rate", "Cost", "Started", "Export"].map((h) => <th key={h} className="th">{h}</th>)}</tr></thead>
          <tbody>
            {runs.map((r) => (
              <tr key={r.id} className="border-b border-rule last:border-0">
                {(["a", "b"] as const).map((slot) => (
                  <td key={slot} className="td"><input type="radio" name={`slot-${slot}`} className="size-4.5 accent-ink" disabled={!r.summary}
                    aria-label={`Use run ${r.id} (${name(r)}) as ${slot.toUpperCase()}`} checked={(slot === "a" ? a : b) === r.id} onChange={() => onPick(slot, r.id)} /></td>
                ))}
                <td className="td whitespace-nowrap">{tierName(r.tier)}</td>
                <td className="td font-semibold whitespace-nowrap">{r.prompt_version}{r.judge && <span className="font-normal text-muted"> with judge</span>}</td>
                <td className="td whitespace-nowrap">{r.model}</td>
                <td className="td"><Badge tone={STATUS[r.status].tone}>{r.status === "running" ? `Running ${r.completed_cases}/${r.case_count}` : STATUS[r.status].label}</Badge>
                  {r.error && <span className="mt-1 block max-w-sm text-sm text-muted">{r.error}</span>}</td>
                <td className="td">{r.summary ? metricValue("pass_rate", r.summary.pass_rate) : ""}</td>
                <td className="td">{r.summary ? usd(r.summary.total_cost_usd) : ""}</td>
                <td className="td whitespace-nowrap">{new Date(r.created_at).toLocaleString()}</td>
                <td className="td whitespace-nowrap">{r.summary && (["md", "json"] as const).map((f) => (
                  <a key={f} href={api.exportUrl(r.id, f)} download className="mr-3 inline-flex items-center gap-1 font-semibold underline"
                    aria-label={`Export run ${r.id} as ${f === "md" ? "Markdown" : "JSON"}`}><Download aria-hidden className="size-3.5" />{f === "md" ? "Markdown" : "JSON"}</a>))}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Panel>
  );
}

function CaseDialog({ run, caseId, onClose }: { run: EvalRunInfo; caseId: string; onClose: () => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  const { data: c, error } = useAsync(`${run.id}:${caseId}`, () => api.evalCase(run.id, caseId));
  useEffect(() => { ref.current?.showModal(); }, []);
  const section = (title: string, content: ReactNode) => <div><h3 className="mb-1 text-xl">{title}</h3>{content}</div>;
  const code = (text: string) => <CodeBlock className="max-h-96 break-words whitespace-pre-wrap">{text}</CodeBlock>;
  return (
    <dialog ref={ref} onClose={onClose} onClick={(e) => e.target === ref.current && ref.current?.close()} aria-label={`Case ${caseId}`}
      className="m-auto max-h-[92vh] w-[min(64rem,94vw)] overflow-auto border-2 border-ink bg-label text-ink">
      <header className="sticky top-0 flex items-start justify-between gap-4 border-b-2 border-ink bg-label px-4 py-3">
        <div className="min-w-0"><h2 className="text-2xl leading-tight break-all">{caseId}</h2><p className="text-sm text-muted">{name(run)}{c && `, ${ms(c.latency_ms)}, ${usd(c.cost_usd)}`}</p></div>
        <button type="button" aria-label="Close case" className="p-1 hover:bg-tint" onClick={() => ref.current?.close()}><X aria-hidden className="size-6" /></button>
      </header>
      <div className="space-y-5 p-4">
        {error && <ErrorNote>{error}</ErrorNote>}
        {!c && !error && <Loading what="case" />}
        {c && (
          <>
            <PassMark passed={c.passed} />
            {c.error && <ErrorNote>{c.error}</ErrorNote>}
            {c.grade && section("Grades", (
              <dl className="grid gap-x-8 sm:grid-cols-2">
                {Object.entries(c.grade).filter(([k, v]) => k !== "passed" && v !== null).map(([k, v]) => (
                  <div key={k} className="flex justify-between gap-4 border-b border-rule py-1 text-sm">
                    <dt className="text-muted">{humanize(k)}</dt>
                    <dd className="text-right font-semibold">{typeof v === "boolean" ? (v ? "Yes" : "No") : Array.isArray(v) ? v.join(", ") || "None"
                      : typeof v === "number" ? (Number.isInteger(v) ? v : v.toFixed(3)) : String(v)}</dd>
                  </div>
                ))}
              </dl>
            ))}
            {section("Ground truth", code(JSON.stringify(c.ground_truth, null, 2)))}
            {section("Response", code(c.raw_response || "(empty)"))}
            {section("System prompt", code(c.system_prompt))}
            {section("User prompt", code(c.user_prompt))}
          </>
        )}
      </div>
    </dialog>
  );
}
