import type { Json } from "../api/client";
import { type DiffRow, diffJson } from "../lib/diff";

const MARK = { added: "+", removed: "−", changed: "~", same: "" } as const;
const ROW = {
  added: "bg-ok/10", removed: "bg-bad/10", changed: "bg-warn/15", same: "text-muted",
} as const;

const show = (value: Json | undefined) => (value === undefined ? "" : JSON.stringify(value));

export function JsonDiff({ before, after, beforeLabel, afterLabel }: {
  before: Json; after: Json; beforeLabel: string; afterLabel: string;
}) {
  const rows: DiffRow[] = diffJson(before, after);
  if (rows.every((r) => r.kind === "same")) return <p className="text-muted">These two bodies are identical.</p>;
  return (
    <div className="overflow-x-auto border border-rule">
      <table className="w-full font-mono text-[13px]">
        <thead className="font-sans">
          <tr className="border-b border-rule">
            <th className="th"><span className="sr-only">Change</span></th>
            <th className="th">Field</th><th className="th">{beforeLabel}</th><th className="th">{afterLabel}</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.path} className={ROW[r.kind]}>
              <td className="px-2 py-1 text-center font-bold"><span aria-hidden>{MARK[r.kind]}</span>
                <span className="sr-only">{r.kind}</span></td>
              <td className="px-3 py-1 whitespace-nowrap">{r.path}</td>
              <td className="px-3 py-1 break-all">{show(r.before)}</td>
              <td className="px-3 py-1 break-all">{show(r.after)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
