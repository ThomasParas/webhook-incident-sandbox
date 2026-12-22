import type { Json } from "../api/client";

export interface DiffRow {
  path: string;
  kind: "added" | "removed" | "changed" | "same";
  before?: Json;
  after?: Json;
}

function isBranch(value: Json | undefined): value is Json[] | { [key: string]: Json } {
  return typeof value === "object" && value !== null && Object.keys(value).length > 0;
}

/** Flat, path-by-path structural diff. Object key order is ignored; array order is not. */
export function diffJson(before: Json, after: Json, path = ""): DiffRow[] {
  if (isBranch(before) && isBranch(after) && Array.isArray(before) === Array.isArray(after)) {
    const a = before as Record<string, Json>;
    const b = after as Record<string, Json>;
    return [...new Set([...Object.keys(a), ...Object.keys(b)])].flatMap((key) => {
      const child = Array.isArray(before) ? `${path}[${key}]` : path ? `${path}.${key}` : key;
      if (!(key in a)) return [{ path: child, kind: "added" as const, after: b[key] }];
      if (!(key in b)) return [{ path: child, kind: "removed" as const, before: a[key] }];
      return diffJson(a[key] as Json, b[key] as Json, child);
    });
  }
  const kind = JSON.stringify(before) === JSON.stringify(after) ? "same" : "changed";
  return [{ path: path || "(root)", kind, before, after }];
}
