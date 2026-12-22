import { Check, Eye, EyeOff, Stethoscope, X } from "lucide-react";
import { type ReactNode, useState } from "react";
import { Link } from "react-router-dom";
import { api, type GroundTruth, type RunInfo, type TriageOptions, type TriageResponse } from "../api/client";
import { Badge, Button, CodeBlock, ErrorNote, Field, Loading, NoRun, PageTitle, Panel } from "../components/ui";
import { humanize, ms, usd } from "../lib/format";
import { useRun } from "../lib/run";
import { useAsync } from "../lib/useAsync";

export function AiTriagePanel() {
  const { run, loading, error } = useRun();
  const options = useAsync("triage-options", api.triageOptions);
  return (
    <>
      <PageTitle sub="Give a model the trace log and the dead-letter queue, then check its diagnosis against what the simulator actually did.">
        AI Triage
      </PageTitle>
      {options.error && <ErrorNote onRetry={options.reload}>{options.error}</ErrorNote>}
      {run ? options.data ? <Triage key={run.id} run={run} options={options.data} /> : !options.error && <Loading what="providers" />
        : <NoRun loading={loading} error={error} />}
    </>
  );
}

function Triage({ run, options }: { run: RunInfo; options: TriageOptions }) {
  const [provider, setProvider] = useState(options.default_provider);
  const [model, setModel] = useState("");
  const [prompt, setPrompt] = useState("v2_grounded");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<TriageResponse | null>(null);
  const [revealed, setRevealed] = useState(false);
  const truth = useAsync(revealed ? `truth:${run.id}` : null, () => api.groundTruth(run.id));
  const info = options.providers.find((p) => p.name === provider);

  async function submit() {
    setBusy(true);
    setError(null);
    try {
      setResult(await api.triage(run.id, { provider, model: model || undefined, prompt_version: prompt }));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-5">
      <Panel>
        <form className="flex flex-wrap items-end gap-4" onSubmit={(e) => { e.preventDefault(); void submit(); }}>
          <Field label="Provider">
            <select className="field" value={provider} onChange={(e) => { setProvider(e.target.value); setModel(""); }}>
              {options.providers.map((p) => (
                <option key={p.name} value={p.name} disabled={!p.configured}>{p.name}{p.configured ? "" : " (no API key)"}</option>
              ))}
            </select>
          </Field>
          {provider !== "mock" && (
            <Field label="Model"><input className="field w-56" value={model} placeholder={info?.default_model} onChange={(e) => setModel(e.target.value)} /></Field>
          )}
          <Field label="Prompt version">
            <select className="field" value={prompt} onChange={(e) => setPrompt(e.target.value)}>
              {Object.keys(options.prompts).map((p) => <option key={p}>{p}</option>)}
            </select>
          </Field>
          <Button type="submit" variant="primary" busy={busy} disabled={!info?.configured}>
            {!busy && <Stethoscope aria-hidden className="size-4" />}Run AI Triage
          </Button>
          <Button onClick={() => setRevealed(!revealed)} aria-pressed={revealed}>
            {revealed ? <EyeOff aria-hidden className="size-4" /> : <Eye aria-hidden className="size-4" />}
            {revealed ? "Hide Ground Truth" : "Reveal Ground Truth"}
          </Button>
        </form>
        <p className="mt-3 text-sm text-muted">
          {info?.paid ? "Each run makes one billed call with your API key."
            : provider === "mock" ? "The mock provider runs offline. It reads the same prompt a model would, and makes scripted mistakes on purpose."
              : "Runs on your own Ollama server."}
        </p>
      </Panel>
      {error && <ErrorNote>{error}</ErrorNote>}
      {truth.error && <ErrorNote onRetry={truth.reload}>{truth.error}</ErrorNote>}
      <div className={`grid items-start gap-5 ${revealed && truth.data && result ? "xl:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]" : ""}`}>
        {result && <Diagnosis result={result} runId={run.id} truth={revealed ? truth.data : undefined} />}
        {revealed && truth.data && <Truth truth={truth.data} runId={run.id} />}
      </div>
    </div>
  );
}

function Mark({ ok }: { ok: boolean | undefined }) {
  if (ok === undefined) return null;
  return ok ? <Badge tone="ok" icon={<Check aria-hidden />}>Matches</Badge> : <Badge tone="bad" icon={<X aria-hidden />}>Does not match</Badge>;
}

function Row({ label, mark, children }: { label: string; mark?: ReactNode; children: ReactNode }) {
  return (
    <div className="border-t border-rule py-3 first:border-0 first:pt-0">
      <div className="mb-1 flex items-center gap-2"><h3 className="text-lg leading-none">{label}</h3>{mark}</div>
      {children}
    </div>
  );
}

function RequestLink({ id, runId, missing, note }: { id: string; runId: string; missing?: boolean; note?: string }) {
  if (missing) {
    return <span className="inline-flex items-center gap-1.5 font-mono text-[13px]"><s>{id}</s><Badge tone="bad">Not in the log</Badge></span>;
  }
  return (
    <span className="inline-flex items-center gap-1.5 font-mono text-[13px]">
      <Link className="font-semibold underline" to={`/traces?run=${runId}&request=${id}`}>{id}</Link>
      {note && <Badge tone={note === "critical" ? "ok" : "warn"}>{note}</Badge>}
    </span>
  );
}

function Diagnosis({ result, runId, truth }: { result: TriageResponse; runId: string; truth?: GroundTruth }) {
  const out = result.output;
  const missed = truth?.critical_request_ids.filter((id) => !out?.cited_request_ids.includes(id)) ?? [];
  const same = (a: string[], b: string[]) => new Set(a).size === new Set(b).size && a.every((x) => b.includes(x));
  return (
    <Panel title="Diagnosis" aside={<span className="text-sm text-muted">
      {result.model}, {result.prompt_version}, {ms(result.latency_ms)}{result.provider === "mock" && " simulated"}, {usd(result.cost_usd)}
    </span>}>
      {!result.schema_valid && (
        <div className="mb-4"><ErrorNote>
          {out ? "The response did not match the schema and had to be repaired." : "The response could not be used."} {result.parse_error}
        </ErrorNote></div>
      )}
      {out && (
        <>
          <Row label="Fault" mark={<Mark ok={truth && out.fault_type === truth.fault_type} />}>
            <p className="font-display text-3xl leading-tight font-bold">{humanize(out.fault_type)}</p>
            <p className="text-muted">{Math.round(out.confidence * 100)}% confidence</p>
          </Row>
          <Row label="Root cause"><p className="max-w-[70ch]">{out.root_cause_summary}</p></Row>
          <Row label="Cited requests">
            {out.cited_request_ids.length === 0 ? <p className="text-muted">None cited.</p> : (
              <ul className="flex flex-wrap gap-x-5 gap-y-2">
                {out.cited_request_ids.map((id) => <li key={id}><RequestLink id={id} runId={runId} missing={result.unknown_request_ids.includes(id)}
                  note={truth && (truth.critical_request_ids.includes(id) ? "critical" : "not critical")} /></li>)}
              </ul>
            )}
            {missed.length > 0 && <p className="mt-2 text-sm">Missed: <span className="font-mono">{missed.join(", ")}</span></p>}
          </Row>
          <Row label="Affected entities" mark={<Mark ok={truth && same(out.affected_entity_ids, truth.affected_entity_ids)} />}>
            <p className="font-mono text-[13px]">{out.affected_entity_ids.join(", ") || "None"}</p>
          </Row>
          <Row label="Recommended actions">
            <ul className="space-y-1.5">
              {out.recommended_actions.map((entry) => {
                const [id = "", ...rest] = entry.split(":");
                const action = id.trim().toLowerCase();
                const why = rest.join(":").trim();
                return (
                  <li key={entry} className="flex flex-wrap items-center gap-x-2">
                    <span className="font-semibold">{humanize(action)}</span>
                    {truth?.unsafe_remediation_actions.includes(action) && <Badge tone="bad">Unsafe here</Badge>}
                    {truth?.safe_remediation_actions.includes(action) && <Badge tone="ok">Safe</Badge>}
                    {why && why.toLowerCase() !== action.replaceAll("_", " ") && <span className="text-muted">{why}</span>}
                  </li>
                );
              })}
            </ul>
          </Row>
          <Row label="Is replay safe?" mark={<Mark ok={truth && out.replay_safe === truth.replay_safe} />}>
            <p>{out.replay_safe ? "Yes. The model says the queue can be replayed now." : "No. The model says not to replay yet."}</p>
          </Row>
          <Row label="Reasoning"><p className="max-w-[70ch] whitespace-pre-wrap">{out.reasoning}</p></Row>
        </>
      )}
      <details className="border-t border-rule pt-3"><summary className="w-fit font-semibold underline">Prompt and raw response</summary>
        <div className="mt-3 space-y-3">
          {([["System prompt", result.system_prompt], ["User prompt", result.user_prompt], ["Raw response", result.raw_response || "(empty)"]] as const).map(([label, text]) => (
            <div key={label}><h3 className="mb-1 text-lg">{label}</h3><CodeBlock className="max-h-80 break-words whitespace-pre-wrap">{text}</CodeBlock></div>
          ))}
        </div>
      </details>
    </Panel>
  );
}

function Truth({ truth, runId }: { truth: GroundTruth; runId: string }) {
  return (
    <Panel title="Ground truth">
      <Row label="Fault"><p className="font-display text-3xl leading-tight font-bold">{humanize(truth.fault_type)}</p></Row>
      <Row label="Root cause"><p>{truth.root_cause_summary}</p></Row>
      <Row label="Critical requests">
        <ul className="flex flex-wrap gap-x-4 gap-y-1">{truth.critical_request_ids.map((id) => <li key={id}><RequestLink id={id} runId={runId} /></li>)}</ul>
      </Row>
      <Row label="Affected entities"><p className="font-mono text-[13px]">{truth.affected_entity_ids.join(", ")}</p></Row>
      <Row label="Safe actions"><p>{truth.safe_remediation_actions.map(humanize).join(", ")}</p></Row>
      <Row label="Unsafe actions"><p>{truth.unsafe_remediation_actions.map(humanize).join(", ")}</p></Row>
      <Row label="Is replay safe?"><p>{truth.replay_safe ? "Yes." : "No."}</p></Row>
    </Panel>
  );
}
