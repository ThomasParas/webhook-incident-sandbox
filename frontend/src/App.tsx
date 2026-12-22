import { Beaker, FlaskConical, Inbox, ListTree, Stethoscope } from "lucide-react";
import { useEffect, useRef } from "react";
import { Link, NavLink, Route, Routes, useLocation } from "react-router-dom";
import { RunProvider, useRun } from "./lib/run";
import { AiTriagePanel } from "./pages/AiTriagePanel";
import { DlqReplay } from "./pages/DlqReplay";
import { EvalDashboard } from "./pages/EvalDashboard";
import { IncidentLab } from "./pages/IncidentLab";
import { TraceInspector } from "./pages/TraceInspector";

const PAGES = [
  { to: "/", label: "Incident Lab", icon: Beaker },
  { to: "/traces", label: "Trace Inspector", icon: ListTree },
  { to: "/dlq", label: "DLQ Replay", icon: Inbox },
  { to: "/triage", label: "AI Triage", icon: Stethoscope },
  { to: "/evals", label: "Eval Dashboard", icon: FlaskConical },
];

function Sidebar() {
  const { run } = useRun();
  const { pathname } = useLocation();
  const nav = useRef<HTMLElement>(null);
  // On narrow screens the nav scrolls sideways, so bring the current page into view.
  useEffect(() => {
    const link = nav.current?.querySelector<HTMLElement>("[aria-current=page]");
    if (nav.current && link) nav.current.scrollLeft = link.offsetLeft - 16;
  }, [pathname]);
  const search = run ? `?run=${run.id}` : "";
  return (
    <aside className="border-b-2 border-ink bg-label lg:sticky lg:top-0 lg:flex lg:h-screen lg:w-60 lg:shrink-0 lg:flex-col lg:border-r-2 lg:border-b-0">
      <Link to="/" className="block px-4 pt-4 pb-3 font-display text-3xl leading-[0.9] font-bold">
        AcmeShip <br className="hidden lg:block" />Incident Sandbox
      </Link>
      <nav ref={nav} aria-label="Pages" className="relative flex overflow-x-auto border-t-2 border-ink lg:block">
        {PAGES.map(({ to, label, icon: Icon }) => (
          <NavLink key={to} to={{ pathname: to, search }} end
            className={({ isActive }) =>
              `flex shrink-0 items-center gap-2.5 px-4 py-2.5 font-semibold whitespace-nowrap lg:border-b lg:border-rule ${
                isActive ? "bg-ink text-white" : "hover:bg-tint"}`}>
            <Icon aria-hidden className="size-4.5" />{label}
          </NavLink>
        ))}
      </nav>
      {run && (
        <div className="hidden border-t-2 border-ink p-4 lg:mt-auto lg:block">
          <p className="text-sm text-muted">Current incident</p>
          <p className="font-display text-2xl leading-tight font-bold">{run.title}</p>
          <p className="mt-1 font-mono text-[13px] text-muted">{run.id}</p>
          <p className="text-sm text-muted">Seed {run.seed}, {run.noise} noise</p>
        </div>
      )}
    </aside>
  );
}

export function App() {
  return (
    <RunProvider>
      <div className="lg:flex">
        <Sidebar />
        <main className="min-w-0 flex-1 px-4 py-6 sm:px-6 lg:px-8">
          <div className="mx-auto max-w-[1400px]">
            <Routes>
              <Route path="/" element={<IncidentLab />} />
              <Route path="/traces" element={<TraceInspector />} />
              <Route path="/dlq" element={<DlqReplay />} />
              <Route path="/triage" element={<AiTriagePanel />} />
              <Route path="/evals" element={<EvalDashboard />} />
              <Route path="*" element={<p>That page does not exist. <Link className="underline" to="/">Go to the Incident Lab</Link></p>} />
            </Routes>
          </div>
        </main>
      </div>
    </RunProvider>
  );
}
