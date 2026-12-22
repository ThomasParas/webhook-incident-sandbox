import type { EventRow } from "../api/client";
import { clock, ms, statusTone } from "../lib/format";

const FILL = { ok: "fill-ink", warn: "fill-warn", bad: "fill-bad" } as const;
const BASE = 56;
const DROP = { ok: 0, warn: 10, bad: 20 } as const;

/** Slow requests get wider bars. Log scale, because latencies run from 3 ms to 148 s. */
export function barWidth(latencyMs: number): number {
  return 1.5 + Math.min(4, Math.max(0, Math.log10(Math.max(latencyMs, 1)) - 1) * 1.15);
}

/** The run's timeline drawn as a barcode, one bar per request in log order. Failures hang below the
 *  baseline, so they can be told apart without color. */
export function Barcode({ events, shown = events.length, selected, dimmed, onSelect }: {
  events: EventRow[]; shown?: number; selected?: string | null; dimmed?: (id: string) => boolean;
  onSelect?: (requestId: string) => void;
}) {
  const gap = 3;
  let cursor = 0;
  const bars = events.map((event) => {
    const width = barWidth(event.latency_ms);
    const bar = { event, x: cursor, width };
    cursor += width + gap;
    return bar;
  });
  const total = Math.max(cursor - gap, 1);
  const failures = events.filter((e) => e.status_code >= 400).length;
  return (
    <svg
      viewBox={`0 0 ${total} ${BASE + DROP.bad}`} preserveAspectRatio="none" className="block h-24 w-full"
      role="img" aria-label={`Timeline of ${events.length} requests, ${failures} failed. The same requests are listed as text on this page.`}
    >
      {bars.slice(0, shown).map(({ event, x, width }) => {
        const tone = statusTone(event.status_code);
        const faded = dimmed?.(event.request_id) ?? false;
        return (
          <g key={event.request_id} onClick={onSelect && (() => onSelect(event.request_id))}
            className={onSelect ? "group cursor-pointer" : undefined}>
            <title>{`${event.request_id}  ${event.status_code}  ${event.method} ${event.endpoint}\n${clock(event.at)} UTC, ${ms(event.latency_ms)}`}</title>
            {/* Hit area wider than the bar */}
            <rect x={x - gap / 2} y={0} width={width + gap} height={BASE + DROP.bad}
              className={selected === event.request_id ? "fill-focus/25" : "fill-transparent group-hover:fill-ink/10"} />
            <rect x={x} y={0} width={width} height={BASE + DROP[tone]} opacity={faded ? 0.18 : 1} className={FILL[tone]} />
          </g>
        );
      })}
    </svg>
  );
}

export function BarcodeKey() {
  return (
    <ul className="flex flex-wrap gap-x-5 gap-y-1 text-sm text-muted">
      <li className="flex items-center gap-1.5"><span aria-hidden className="h-4 w-1 bg-ink" />2xx</li>
      <li className="flex items-center gap-1.5"><span aria-hidden className="h-4 w-1 bg-warn" />4xx, hangs low</li>
      <li className="flex items-center gap-1.5"><span aria-hidden className="h-4 w-1 bg-bad" />5xx, hangs lowest</li>
      <li>Wider bars took longer</li>
    </ul>
  );
}
