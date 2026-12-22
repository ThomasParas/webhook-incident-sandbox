import { useEffect, useState } from "react";

const DURATION_MS = 5000;
const TICK_MS = 50;

/** Counts from 0 to `total` over about five seconds. Starts finished when inactive or when the user
 *  prefers reduced motion. */
export function usePlayback(total: number, active: boolean): { shown: number; playing: boolean; skip: () => void } {
  const [shown, setShown] = useState(0);
  const [skipped, setSkipped] = useState(false);
  const still = !active || skipped || window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
  const playing = !still && shown < total;

  useEffect(() => {
    if (!playing) return;
    const step = Math.max(1, Math.round(total / (DURATION_MS / TICK_MS)));
    const interval = Math.max(TICK_MS, DURATION_MS / total);
    const timer = setInterval(() => setShown((n) => Math.min(total, n + step)), interval);
    return () => clearInterval(timer);
  }, [playing, total]);

  return { shown: still ? total : shown, playing, skip: () => setSkipped(true) };
}
