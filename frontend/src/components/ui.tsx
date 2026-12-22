import { AlertTriangle, LoaderCircle } from "lucide-react";
import type { ButtonHTMLAttributes, ReactNode } from "react";
import { Link } from "react-router-dom";
import { statusTone } from "../lib/format";

const cx = (...parts: (string | false | undefined)[]) => parts.filter(Boolean).join(" ");

/** A panel styled as a shipping label: white stock, heavy rule, no rounding. */
export function Panel({ title, aside, children, className, flush }: {
  title?: ReactNode; aside?: ReactNode; children: ReactNode; className?: string; flush?: boolean;
}) {
  return (
    <section className={cx("bg-label border-2 border-ink min-w-0", className)}>
      {title && (
        <header className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 border-b-2 border-ink px-4 py-2.5">
          <h2 className="text-2xl leading-none">{title}</h2>
          {aside}
        </header>
      )}
      <div className={flush ? "" : "p-4"}>{children}</div>
    </section>
  );
}

export function PageTitle({ children, sub }: { children: ReactNode; sub: ReactNode }) {
  return (
    <div className="mb-5">
      <h1 className="text-5xl leading-[0.95] tracking-tight">{children}</h1>
      <p className="mt-2 max-w-[68ch] text-muted">{sub}</p>
    </div>
  );
}

export function Button({ variant = "secondary", busy, children, className, disabled, ...rest }:
  ButtonHTMLAttributes<HTMLButtonElement> & { variant?: "primary" | "secondary"; busy?: boolean }) {
  return (
    <button
      type="button"
      disabled={disabled || busy}
      className={cx(
        "inline-flex h-10 items-center justify-center gap-2 border-2 border-ink px-4 font-semibold whitespace-nowrap",
        "transition-colors disabled:border-rule disabled:bg-tint disabled:text-muted",
        variant === "primary" ? "bg-ink text-white enabled:hover:bg-bad enabled:hover:border-bad"
          : "bg-label enabled:hover:bg-ink enabled:hover:text-white",
        className,
      )}
      {...rest}
    >
      {busy && <LoaderCircle aria-hidden className="size-4 animate-spin" />}
      {children}
    </button>
  );
}

const TONES = {
  ok: "text-ok border-ok",
  warn: "text-warn-text border-warn",
  bad: "text-bad-text border-bad",
  neutral: "text-muted border-rule",
} as const;
export type Tone = keyof typeof TONES;

export function Badge({ tone = "neutral", icon, children }: { tone?: Tone; icon?: ReactNode; children: ReactNode }) {
  return (
    <span className={cx(
      "inline-flex items-center gap-1 border-[1.5px] bg-label px-1.5 py-px text-[13px] font-semibold whitespace-nowrap",
      "[&>svg]:size-3.5", TONES[tone])}>
      {icon}{children}
    </span>
  );
}

export function StatusCode({ code }: { code: number }) {
  return <Badge tone={statusTone(code)}><span className="font-mono">{code}</span></Badge>;
}

export function Segmented<T extends string>({ label, value, options, onChange }: {
  label: string; value: T; options: { value: T; label: string }[]; onChange: (value: T) => void;
}) {
  return (
    <fieldset>
      <legend className="mb-1 text-sm font-semibold">{label}</legend>
      <div className="flex w-fit border-2 border-ink">
        {options.map((o) => (
          <label key={o.value} className={cx(
            "flex h-9 items-center border-ink px-3 font-semibold not-first:border-l-2",
            "has-[:focus-visible]:outline-3 has-[:focus-visible]:outline-focus",
            o.value === value ? "bg-ink text-white" : "bg-label hover:bg-tint")}>
            <input type="radio" className="sr-only" name={label} value={o.value} checked={o.value === value}
              onChange={() => onChange(o.value)} />
            {o.label}
          </label>
        ))}
      </div>
    </fieldset>
  );
}

export function Field({ label, children, hint }: { label: string; children: ReactNode; hint?: ReactNode }) {
  return (
    <label className="block min-w-0">
      <span className="mb-1 block text-sm font-semibold">{label}</span>
      {children}
      {hint && <span className="mt-1 block text-sm text-muted">{hint}</span>}
    </label>
  );
}

export function ErrorNote({ children, onRetry }: { children: ReactNode; onRetry?: () => void }) {
  return (
    <div role="alert" className="flex items-start gap-3 border-2 border-bad bg-label px-4 py-3">
      <AlertTriangle aria-hidden className="mt-0.5 size-5 shrink-0 text-bad" />
      <div className="min-w-0 break-words">{children}</div>
      {onRetry && <button type="button" onClick={onRetry} className="ml-auto font-semibold underline">Try again</button>}
    </div>
  );
}

export function Loading({ what }: { what: string }) {
  return (
    <p role="status" className="flex items-center gap-2 p-4 text-muted">
      <LoaderCircle aria-hidden className="size-4 animate-spin" /> Loading {what}
    </p>
  );
}

export function NoRun({ loading, error }: { loading: boolean; error: string | null }) {
  if (loading) return <Loading what="incidents" />;
  if (error) return <ErrorNote>{error}</ErrorNote>;
  return (
    <Panel>
      <p className="text-lg">There is no incident to look at yet.</p>
      <Link to="/" className="mt-3 inline-block font-semibold underline">Inject one in the Incident Lab</Link>
    </Panel>
  );
}

export function CodeBlock({ children, className }: { children: string; className?: string }) {
  return (
    <pre tabIndex={0} className={cx("overflow-auto bg-tint p-3 font-mono text-[13px] leading-relaxed", className)}>
      {children}
    </pre>
  );
}
