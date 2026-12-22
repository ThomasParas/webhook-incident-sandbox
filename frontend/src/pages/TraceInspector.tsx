import { Search, X } from "lucide-react";
import { Fragment, useDeferredValue, useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api, type EventDetail, type EventFilter, type EventRow, type RunInfo } from "../api/client";
import { Barcode, BarcodeKey } from "../components/Barcode";
import { JsonDiff } from "../components/JsonDiff";
import {
  Badge, CodeBlock, ErrorNote, Field, Loading, NoRun, PageTitle, Panel, Segmented, StatusCode,
} from "../components/ui";
import { clock, ms } from "../lib/format";
import { useRun } from "../lib/run";
import { useAsync } from "../lib/useAsync";

type ClassFilter = "all" | "2" | "4" | "5";

/** A bare three-digit number is a status code. Anything else is free text. */
export function toFilter(text: string, statusClass: ClassFilter): EventFilter {
  const q = text.trim();
  const filter: EventFilter = statusClass === "all" ? {} : { status_class: Number(statusClass) };
  if (/^[1-5]\d\d$/.test(q)) filter.status = Number(q);
  else if (q) filter.q = q;
  return filter;
}

export function TraceInspector() {
  const { run, loading, error } = useRun();
  return (
    <>
      <PageTitle sub="Every request in the incident, in order. All times are UTC on the simulated clock.">Trace Inspector</PageTitle>
      {run ? <Inspector key={run.id} run={run} /> : <NoRun loading={loading} error={error} />}
    </>
  );
}

function Inspector({ run }: { run: RunInfo }) {
  const [params, setParams] = useSearchParams();
  const selected = params.get("request");
  const [text, setText] = useState("");
  const [statusClass, setStatusClass] = useState<ClassFilter>("all");
  const filter = toFilter(useDeferredValue(text), statusClass);
  const filtering = Object.keys(filter).length > 0;
  const all = useAsync(`all:${run.id}`, () => api.events(run.id));
  const matches = useAsync(filtering ? `events:${run.id}:${JSON.stringify(filter)}` : null, () => api.events(run.id, filter));
  const rows = filtering ? matches.data ?? [] : all.data ?? [];
  const visible = new Set(rows.map((r) => r.request_id));

  function select(requestId: string | null) {
    setParams((p) => {
      p.set("run", run.id);
      if (requestId) p.set("request", requestId);
      else p.delete("request");
      return p;
    });
  }

  return (
    <div className="space-y-5">
      <Panel>
        <div className="mb-4 flex flex-wrap items-end gap-4">
          <div className="min-w-56 grow">
            <Field label="Search">
              <span className="relative block">
                <Search aria-hidden className="absolute top-3 left-3 size-4" />
                <input type="search" className="field w-full pl-9" value={text} onChange={(e) => setText(e.target.value)}
                  placeholder="429, /v1/orders, ord_1234 or req_019" />
              </span>
            </Field>
          </div>
          <Segmented label="Status" value={statusClass} onChange={setStatusClass}
            options={[{ value: "all", label: "All" }, { value: "2", label: "2xx" }, { value: "4", label: "4xx" }, { value: "5", label: "5xx" }]} />
        </div>
        {all.data && (
          <div className="space-y-2">
            <Barcode events={all.data} selected={selected} onSelect={select}
              dimmed={filtering ? (id) => !visible.has(id) : undefined} />
            <BarcodeKey />
          </div>
        )}
        {(all.error ?? matches.error) && <ErrorNote onRetry={all.reload}>{all.error ?? matches.error}</ErrorNote>}
      </Panel>

      <div className={`grid items-start gap-5 ${selected ? "xl:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]" : ""}`}>
        {/* On narrow screens the detail comes first, so opening a request never looks like nothing happened. */}
        {selected && (
          <div className="min-w-0 xl:order-2 xl:sticky xl:top-4">
            <Detail key={selected} runId={run.id} requestId={selected} events={all.data ?? []}
              onClose={() => select(null)} onSelect={select} />
          </div>
        )}
        <Panel title={filtering ? `${rows.length} of ${all.data?.length ?? 0} requests` : `${rows.length} requests`} flush>
          {!all.data && all.loading ? <Loading what="requests" /> : (
            <EventTable rows={rows} selected={selected} onSelect={select} empty={!matches.loading} />
          )}
        </Panel>
      </div>
    </div>
  );
}

/** A URL path that wraps at its slashes. */
function Path({ value }: { value: string }) {
  return value.split(/(?=[/?&])/).map((part, i) => <Fragment key={i}>{i > 0 && <wbr />}{part}</Fragment>);
}

function EventTable({ rows, selected, onSelect, empty }: {
  rows: EventRow[]; selected: string | null; onSelect: (id: string) => void; empty: boolean;
}) {
  const box = useRef<HTMLDivElement>(null);
  // Scroll the table and not the page, so arriving from a citation shows the row in context.
  useEffect(() => {
    const row = box.current?.querySelector<HTMLElement>("[data-selected]");
    if (!box.current || !row) return;
    const top = row.offsetTop - box.current.clientHeight / 3;
    if (row.offsetTop < box.current.scrollTop + 40 || row.offsetTop + row.offsetHeight > box.current.scrollTop + box.current.clientHeight) {
      box.current.scrollTop = top;
    }
  }, [selected, rows.length]);
  const columns = ["Request", "Time", "Status", "Call", ...(selected ? [] : ["Route"]), "Latency"];
  if (rows.length === 0) return empty ? <p className="p-4 text-muted">No requests match. Try a shorter search or another status.</p> : <Loading what="matches" />;
  return (
    <div ref={box} className="relative max-h-[75vh] overflow-auto">
      <table className="w-full text-sm">
        <thead className="sticky top-0 z-10 bg-label"><tr className="border-b border-rule">
          {columns.map((h) => <th key={h} className="th">{h}</th>)}
        </tr></thead>
        <tbody>
          {rows.map((e) => (
            <tr key={e.request_id} data-selected={e.request_id === selected || undefined} onClick={() => onSelect(e.request_id)}
              className={`cursor-pointer border-b border-rule last:border-0 ${
                e.request_id === selected ? "bg-ink text-white [&_.sub]:text-white/75" : "hover:bg-tint"}`}>
              <td className="td font-mono text-[13px]">
                <button type="button" className="underline" aria-pressed={e.request_id === selected}
                  onClick={(ev) => { ev.stopPropagation(); onSelect(e.request_id); }}>{e.request_id}</button>
              </td>
              <td className="td font-mono text-[13px]">{clock(e.at).slice(0, 12)}</td>
              <td className="td"><StatusCode code={e.status_code} /></td>
              <td className="td font-mono text-[13px]">
                <span className="break-words">{e.method} <Path value={e.endpoint} /></span>
                {(e.event_type || e.attempt > 1) && (
                  <span className="sub block font-sans text-muted">
                    {[e.event_type, e.attempt > 1 && `attempt ${e.attempt}`].filter(Boolean).join(", ")}
                  </span>
                )}
              </td>
              {!selected && <td className="td"><span className="sub text-muted">{e.source} to</span> {e.destination}</td>}
              <td className="td whitespace-nowrap">{ms(e.latency_ms)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** Requests worth comparing: the same event type, or the same method and path with IDs removed. */
export function comparable(target: EventRow, events: EventRow[]): EventRow[] {
  const shape = (e: EventRow) =>
    e.event_type ?? `${e.method} ${(e.endpoint.split("?")[0] ?? "").replace(/_[a-z0-9]+(?=\/|$)/g, "_*")}`;
  return events
    .filter((e) => e.request_id !== target.request_id && shape(e) === shape(target))
    .sort((a, b) => Number(a.status_code >= 400) - Number(b.status_code >= 400));
}

function Detail({ runId, requestId, events, onClose, onSelect }: {
  runId: string; requestId: string; events: EventRow[]; onClose: () => void; onSelect: (id: string) => void;
}) {
  const { data: e, error } = useAsync(`${runId}:${requestId}`, () => api.event(runId, requestId));
  const top = useRef<HTMLDivElement>(null);
  useEffect(() => { top.current?.scrollIntoView?.({ block: "nearest" }); }, []);
  return (
    <div ref={top}>
      <Panel title={requestId} flush aside={
        <button type="button" aria-label="Close request" onClick={onClose} className="p-1 hover:bg-tint"><X aria-hidden className="size-5" /></button>}>
        <div className="space-y-5 p-4 xl:max-h-[calc(100vh-6rem)] xl:overflow-y-auto">
          {error && <ErrorNote>{error}</ErrorNote>}
          {!e && !error && <Loading what="request" />}
          {e && <DetailBody e={e} runId={runId} events={events} onSelect={onSelect} />}
        </div>
      </Panel>
    </div>
  );
}

function Headers({ values }: { values: Record<string, string> }) {
  return (
    <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1 text-[13px]">
      {Object.entries(values).map(([k, v]) => (
        <div key={k} className="contents"><dt className="text-muted">{k}</dt><dd className="font-mono break-all">{v}</dd></div>
      ))}
    </dl>
  );
}

function DetailBody({ e, runId, events, onSelect }: {
  e: EventDetail; runId: string; events: EventRow[]; onSelect: (id: string) => void;
}) {
  const others = comparable(e, events);
  return (
    <>
      <div className="space-y-2">
        <p className="font-mono break-all">{e.method} {e.endpoint}</p>
        <div className="flex flex-wrap items-center gap-2">
          <StatusCode code={e.status_code} />
          <Badge>{ms(e.latency_ms)}</Badge>
          {e.attempt > 1 && <Badge>attempt {e.attempt}</Badge>}
          {e.event_type && <Badge>{e.event_type}</Badge>}
          <span className="text-sm text-muted">{e.source} to {e.destination} at {clock(e.at)}</span>
        </div>
        {e.entity_ids.length > 0 && <p className="font-mono text-[13px]">{e.entity_ids.join("  ")}</p>}
      </div>
      {e.error_stack && (
        <div><h3 className="mb-1 text-lg">Error</h3>
          <CodeBlock className="border-l-4 border-bad whitespace-pre-wrap">{e.error_stack}</CodeBlock></div>
      )}
      <div><h3 className="mb-1 text-lg">Spans</h3><Waterfall e={e} /></div>
      <div className="space-y-2"><h3 className="text-lg">Request</h3><Headers values={e.request_headers} />
        {e.request_body !== null && <Body value={e.request_body} />}</div>
      <div className="space-y-2"><h3 className="text-lg">Response</h3><Headers values={e.response_headers} />
        {e.response_body !== null && <Body value={e.response_body} />}</div>
      <div><h3 className="mb-1 text-lg">Compare with another request</h3>
        {others.length === 0 ? <p className="text-muted">No other request in this incident makes the same call.</p>
          : <Compare e={e} runId={runId} others={others} onSelect={onSelect} />}
      </div>
    </>
  );
}

function Body({ value }: { value: EventDetail["request_body"] }) {
  return typeof value === "string" ? <CodeBlock className="max-h-80 break-all whitespace-pre-wrap">{value}</CodeBlock>
    : <CodeBlock className="max-h-80">{JSON.stringify(value, null, 2)}</CodeBlock>;
}

function Waterfall({ e }: { e: EventDetail }) {
  const total = Math.max(e.latency_ms, 1);
  return (
    <ol className="space-y-2">
      {e.spans.map((s) => (
        <li key={s.span_id}>
          <div className="flex justify-between gap-3 text-[13px]">
            <span className="min-w-0 truncate"><span className="mr-1.5 text-muted">{s.service}</span> <span className="font-mono">{s.operation}</span></span>
            <span className="whitespace-nowrap">{s.status === "error" && <span className="font-semibold text-bad-text">failed, </span>}{ms(s.duration_ms)}</span>
          </div>
          <div className="mt-0.5 h-2 bg-tint">
            <div className={`h-full ${s.status === "error" ? "bg-bad" : "bg-ink"}`} style={{
              marginLeft: `${(s.start_offset_ms / total) * 100}%`, width: `max(2px, ${(s.duration_ms / total) * 100}%)`,
            }} />
          </div>
          {Object.keys(s.attributes).length > 0 && (
            <p className="mt-0.5 font-mono text-xs break-all text-muted">
              {Object.entries(s.attributes).map(([k, v]) => `${k}=${typeof v === "string" ? v : JSON.stringify(v)}`).join("  ")}
            </p>
          )}
        </li>
      ))}
    </ol>
  );
}

function Compare({ e, runId, others, onSelect }: {
  e: EventDetail; runId: string; others: EventRow[]; onSelect: (id: string) => void;
}) {
  const [otherId, setOtherId] = useState(others[0]!.request_id);
  const [part, setPart] = useState<"request" | "response">("request");
  const other = useAsync(`${runId}:${otherId}`, () => api.event(runId, otherId));
  const body = (d: EventDetail) => (part === "request" ? d.request_body : d.response_body);
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-end gap-3">
        <Field label="Other request">
          <select className="field" value={otherId} onChange={(ev) => setOtherId(ev.target.value)}>
            {others.map((o) => <option key={o.request_id} value={o.request_id}>{o.request_id} ({o.status_code})</option>)}
          </select>
        </Field>
        <Segmented label="Body" value={part} onChange={setPart}
          options={[{ value: "request", label: "Request" }, { value: "response", label: "Response" }]} />
        <button type="button" className="h-10 font-semibold underline" onClick={() => onSelect(otherId)}>Open {otherId}</button>
      </div>
      {other.error && <ErrorNote>{other.error}</ErrorNote>}
      {other.data && <JsonDiff before={body(other.data)} after={body(e)} beforeLabel={other.data.request_id} afterLabel={e.request_id} />}
    </div>
  );
}
