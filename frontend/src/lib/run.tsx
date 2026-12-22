import { createContext, type ReactNode, use } from "react";
import { useSearchParams } from "react-router-dom";
import { api, type RunInfo } from "../api/client";
import { useAsync } from "./useAsync";

interface RunContextValue {
  run: RunInfo | undefined;
  runs: RunInfo[];
  loading: boolean;
  error: string | null;
  reload: () => void;
}

const RunContext = createContext<RunContextValue | null>(null);

/** The incident every page works on: `?run=` when present, otherwise the most recent one. */
export function RunProvider({ children }: { children: ReactNode }) {
  const [params] = useSearchParams();
  const { data, error, loading, reload } = useAsync("runs", api.runs);
  const wanted = params.get("run");
  const runs = data ?? [];
  const listed = wanted ? runs.find((r) => r.id === wanted) : runs[0];
  // A linked run can be older than the list, or newer if it was just created.
  const missing = wanted && data && !listed ? wanted : null;
  const linked = useAsync(missing, () => api.run(missing!));
  return (
    <RunContext value={{
      run: listed ?? (missing ? linked.data : undefined),
      runs,
      loading: (loading && !data) || (missing !== null && linked.loading),
      error: error ?? (missing ? linked.error : null),
      reload,
    }}>
      {children}
    </RunContext>
  );
}

export function useRun(): RunContextValue {
  const value = use(RunContext);
  if (!value) throw new Error("useRun needs a RunProvider");
  return value;
}
