import { useCallback, useEffect, useRef, useState } from "react";

export interface AsyncState<T> {
  data: T | undefined;
  error: string | null;
  loading: boolean;
  reload: () => void;
}

/** Runs `load` when `key` changes and ignores results that arrive after a newer request. A null key
 *  means "nothing to load". Previous data stays visible while the next result loads. */
export function useAsync<T>(key: string | null, load: () => Promise<T>): AsyncState<T> {
  const [state, setState] = useState<{ key: string | null; data?: T; error: string | null; loading: boolean }>({
    key: null, error: null, loading: key !== null,
  });
  const [version, setVersion] = useState(0);
  const latest = useRef(load);
  latest.current = load;

  useEffect(() => {
    if (key === null) {
      setState({ key: null, error: null, loading: false });
      return;
    }
    let active = true;
    setState((s) => ({ ...s, error: null, loading: true }));
    latest.current().then(
      (data) => active && setState({ key, data, error: null, loading: false }),
      (e: unknown) => active && setState({ key, error: e instanceof Error ? e.message : String(e), loading: false }),
    );
    return () => { active = false; };
  }, [key, version]);

  const reload = useCallback(() => setVersion((v) => v + 1), []);
  return { data: state.data, error: state.error, loading: state.loading, reload };
}
