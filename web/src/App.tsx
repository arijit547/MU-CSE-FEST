import { useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { percent, request, RequestError, setOperatorToken } from "./api";
import { useConnectionStatus, useIncidentStream, usePlatformStream } from "./dashboardStream";
import {
  AlertTriangleIcon,
  ArrowRightIcon,
  ArrowUpIcon,
  CheckIcon,
  ClockIcon,
  CloseIcon,
  ConsoleIcon,
  GitIcon,
  InfoCircleIcon,
  LeafIcon,
  ListIcon,
  MetricIcon,
  PlayIcon,
  PowerAlertIcon,
  ShieldIcon,
  TraceIcon,
} from "./components/Icons";
import { buildImpactSeries, ImpactChart } from "./components/ImpactChart";
import {
  AttributionSection,
  type AttributionReviewPayload,
  AuditSection,
  buildEvidenceSignals,
  DEFAULT_RECOVERY_LADDER,
  EvidenceTimeline,
  RecoverySection,
} from "./components/IncidentDetail";
import { buildSampleHealthyOtlpRecovery, LiveIngestPanel } from "./components/LiveIngestPanel";
import { severityTone, SloPanel } from "./components/SloPanel";
import type {
  AutonomyLevel,
  CalibrationMetrics,
  ControlState,
  DashboardPlatform,
  Dataset,
  Event,
  Incident,
  PlatformObservability,
  RecentIncident,
  Receipt,
  Slo,
  WorkerJob,
} from "./types";
import "./style.css";

const incidentPath = (id: string) => `/incidents/${encodeURIComponent(id)}`;
const showIncident = (id: string) => {
  const url = new URL(window.location.href);
  url.searchParams.set("incident", id);
  window.history.replaceState(null, "", url);
};

const FLAGSHIP_IDS = ["A", "C", "J", "P", "Q", "G"];

const LIFECYCLE_STAGES = [
  { key: "OBSERVE", label: "Observe & SLI" },
  { key: "DECIDE", label: "Approval gate" },
  { key: "EXECUTE", label: "Remediate" },
  { key: "VERIFY", label: "Verify recovery" },
  { key: "CLOSED", label: "Human closure" },
];

function getStageState(status: string, idx: number): "done" | "current" | "halted" | "" {
  if (status === "RESOLVED") return "done";
  if (status === "NEEDS_REVIEW" || status === "ESCALATED") {
    if (idx === 0) return "done";
    if (idx === 1) return "halted";
    return "";
  }
  const activeIdx =
    status === "AWAITING_APPROVAL" ? 1
    : status === "EXECUTING" ? 2
    : status === "VERIFYING" ? 3
    : 0;
  if (idx < activeIdx) return "done";
  if (idx === activeIdx) return "current";
  return "";
}

function statusTagClass(status: string): string {
  if (status === "RESOLVED") return "tag";
  if (status === "NEEDS_REVIEW" || status === "ESCALATED") return "tag severe";
  if (status === "AWAITING_APPROVAL") return "tag wait";
  return "tag";
}

function App() {
  const [datasets, setDatasets] = useState<Dataset[]>([]);
  const [loadingCatalog, setLoadingCatalog] = useState(true);
  const [selection, setSelection] = useState("A");
  const [incident, setIncident] = useState<Incident | null>(null);
  const [events, setEvents] = useState<Event[]>([]);
  const [control, setControl] = useState<ControlState | null>(null);
  const [calibration, setCalibration] = useState<CalibrationMetrics | null>(null);
  const [platformObs, setPlatformObs] = useState<PlatformObservability | null>(null);
  const [dashboardPlatform, setDashboardPlatform] = useState<DashboardPlatform | null>(null);
  const [recentIncidents, setRecentIncidents] = useState<RecentIncident[]>([]);
  const [workerJob, setWorkerJob] = useState<WorkerJob | null>(null);
  const [tokenRevision, setTokenRevision] = useState(0);
  const [objective, setObjective] = useState("99.9");
  const [recomputed, setRecomputed] = useState<Slo | null>(null);
  const [actor, setActor] = useState("");
  const [editingPlan, setEditingPlan] = useState(false);
  const [stepDraft, setStepDraft] = useState("");
  const [planRationale, setPlanRationale] = useState("");
  const [activeSignal, setActiveSignal] = useState(0);
  const [showLiveIngest, setShowLiveIngest] = useState(false);
  const [activeNav, setActiveNav] = useState("overview");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const selectRef = useRef<HTMLSelectElement | null>(null);
  const progressBarRef = useRef<HTMLDivElement | null>(null);
  const userActionStartedRef = useRef(false);
  const activeIncidentId = useRef<string | null>(null);
  const incidentRead = useRef(0);
  const metaRead = useRef(0);
  const platformRead = useRef(0);
  const listRead = useRef(0);

  async function refreshMeta() {
    const revision = ++metaRead.current;
    const [ctrl, cal, obs] = await Promise.all([
      request<ControlState>("/control"),
      request<CalibrationMetrics>("/calibration"),
      request<PlatformObservability>("/platform/observability"),
    ]);
    if (revision !== metaRead.current) return;
    setControl(ctrl);
    setCalibration(cal);
    setPlatformObs(obs);
  }

  async function refresh(id: string) {
    if (activeIncidentId.current !== id) return null;
    const revision = ++incidentRead.current;
    try {
      const [detail, history, job] = await Promise.all([
        request<Incident>(incidentPath(id)),
        request<Event[]>(`/history/${encodeURIComponent(id)}`),
        request<WorkerJob | null>(`${incidentPath(id)}/worker`).catch((problem: unknown) => {
          if (problem instanceof RequestError && [401, 403, 404].includes(problem.status)) return null;
          throw problem;
        }),
      ]);
      if (activeIncidentId.current === id && revision === incidentRead.current) {
        setIncident(detail);
        setEvents(history);
        setWorkerJob(job);
      }
      return detail;
    } catch (problem) {
      if (problem instanceof RequestError && problem.status === 404) {
        if (activeIncidentId.current === id && revision === incidentRead.current) {
          activeIncidentId.current = null;
          setIncident(null);
          setEvents([]);
          setWorkerJob(null);
        }
        return null;
      }
      throw problem;
    }
  }

  async function refreshPlatform() {
    const revision = ++platformRead.current;
    try {
      const status = await request<DashboardPlatform>("/platform/dashboard/status");
      if (revision === platformRead.current) setDashboardPlatform(status);
    } catch (problem) {
      if (!(problem instanceof RequestError && [401, 403, 404].includes(problem.status))) throw problem;
    }
  }

  async function refreshList() {
    const revision = ++listRead.current;
    try {
      const latest = await request<RecentIncident[]>("/platform/dashboard/incidents");
      if (revision === listRead.current) setRecentIncidents(latest);
    } catch (problem) {
      if (!(problem instanceof RequestError && [401, 403, 404].includes(problem.status))) throw problem;
    }
  }

  const platformStream = usePlatformStream(tokenRevision, async (updates) => {
    const all = updates.some(({ event }) => event === "snapshot" || event === "dashboard_reset");
    const controls = updates.some(({ event }) => event === "autonomy_changed" || event === "kill_switch_changed");
    const calibrationChanged = updates.some(({ event }) => [
      "calibration_changed", "incident_created", "attribution_confirmed", "attribution_corrected",
      "incident_resolved", "incident_reopened", "recovery_verified", "recovery_failed",
    ].includes(event));
    const health = updates.some(({ event }) => event.startsWith("platform_") || event === "worker_health_changed");
    await Promise.all([
      all || controls || calibrationChanged || health ? refreshMeta() : undefined,
      all || health ? refreshPlatform() : undefined,
      all || updates.some(({ incidentId }) => incidentId !== undefined) ? refreshList() : undefined,
    ]);
  });
  const incidentStream = useIncidentStream(incident?.incident_id ?? null, tokenRevision, async () => {
    if (incident) await refresh(incident.incident_id);
  });
  const connection = useConnectionStatus(platformStream, incidentStream);

  useEffect(() => {
    let cancelled = false;
    async function load() {
      try {
        const [catalog] = await Promise.all([
          request<Dataset[]>("/scenarios"),
          refreshMeta(),
        ]);
        if (cancelled) return;
        setDatasets(catalog);
        if (catalog.length) setSelection(catalog[0].id);
        const requested = new URLSearchParams(window.location.search).get("incident");
        if (requested && !userActionStartedRef.current) {
          activeIncidentId.current = requested;
          const detail = await refresh(requested);
          if (!detail || cancelled || userActionStartedRef.current) return;
          if (catalog.some((d) => d.id === detail.provenance.dataset_id)) {
            setSelection(detail.provenance.dataset_id);
          }
          setObjective((detail.sli.objective * 100).toString());
        }
      } catch (problem) {
        if (!cancelled) {
          setError(problem instanceof Error ? problem.message : "The operator console could not load.");
        }
      } finally {
        if (!cancelled) setLoadingCatalog(false);
      }
    }
    void load();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    let rafId = 0;
    const ids = ["overview", "timeline", "attribution", "slo", "recovery", "audit"];
    const update = () => {
      rafId = 0;
      const maxScroll = document.documentElement.scrollHeight - window.innerHeight;
      const ratio = maxScroll <= 0 ? 0 : Math.min(1, Math.max(0, window.scrollY / maxScroll));
      if (progressBarRef.current) {
        progressBarRef.current.style.transform = `scaleX(${ratio})`;
      }
      let current = "overview";
      for (const id of ids) {
        const el = document.getElementById(id);
        if (el && el.getBoundingClientRect().top < window.innerHeight * 0.38) {
          current = id;
        }
      }
      if (ratio > 0.96 && document.getElementById("audit")) current = "audit";
      setActiveNav((prev) => (prev === current ? prev : current));
    };
    const onScroll = () => {
      if (!rafId) {
        rafId = requestAnimationFrame(update);
      }
    };
    window.addEventListener("scroll", onScroll, { passive: true });
    update();
    return () => {
      window.removeEventListener("scroll", onScroll);
      if (rafId) cancelAnimationFrame(rafId);
    };
  }, [incident?.incident_id]);

  async function interact(work: () => Promise<void>) {
    userActionStartedRef.current = true;
    setError("");
    setNotice("");
    setBusy(true);
    try {
      await work();
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "Request failed.");
    } finally {
      setBusy(false);
    }
  }

  async function openIncident(id: string) {
    const previous = activeIncidentId.current;
    activeIncidentId.current = id;
    let opened: Incident | null;
    try {
      opened = await refresh(id);
    } catch (problem) {
      if (activeIncidentId.current === id) activeIncidentId.current = previous;
      throw problem;
    }
    if (!opened) return;
    setRecomputed(null);
    setEditingPlan(false);
    setShowLiveIngest(false);
    setActiveSignal(0);
    setObjective((opened.sli.objective * 100).toString());
    showIncident(id);
  }

  function replay(datasetId?: string) {
    const targetId = datasetId ?? selection;
    if (datasetId) setSelection(datasetId);
    return interact(async () => {
      const opened = await request<Incident>(`/scenarios/${encodeURIComponent(targetId)}/run`, { source: "synthetic" });
      await openIncident(opened.incident_id);
      setNotice(`${opened.provenance.label} replay loaded · ${opened.incident_id}`);
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  }

  function ingestOtlp(payload: {
    service: string;
    title: string;
    otlp: Record<string, unknown>;
    changes?: Record<string, unknown>[];
  }) {
    return interact(async () => {
      const opened = await request<Incident>("/incidents/ingest/otlp", payload);
      await openIncident(opened.incident_id);
      setNotice(`OTLP payload ingested · ${opened.incident_id}`);
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  }

  function queryLiveOtel(payload: { service: string; start: number; end: number; title?: string }) {
    return interact(async () => {
      const opened = await request<Incident>("/incidents/live", payload);
      await openIncident(opened.incident_id);
      setNotice(`Live OTel window ingested · ${opened.incident_id}`);
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  }

  function verifyIncident() {
    if (!incident) return;
    if (incident.provenance.source_profile === "otlp_direct") {
      const targetSvc = incident.provenance.service ?? incident.sli.service;
      const recovery_otlp = buildSampleHealthyOtlpRecovery(targetSvc, incident.sli.window_end);
      return operatorCommand("verification", { recovery_otlp });
    }
    return operatorCommand("verification");
  }

  function operatorCommand(command: string, args: object = {}) {
    if (!incident) return;
    return interact(async () => {
      const id = incident.incident_id;
      await request(`${incidentPath(id)}/${command}`, { actor, ...args });
      await refresh(id);
    });
  }

  function updateAutonomy(level: AutonomyLevel) {
    return interact(async () => {
      const updated = await request<ControlState>("/control/autonomy", {
        level,
        actor: actor.trim() || "console-operator",
        rationale: `Updated configured autonomy to ${level} from console`,
      });
      await refreshMeta();
      setNotice(`Autonomy set to ${updated.configured_autonomy} (effective ${updated.effective_autonomy})`);
    });
  }

  function toggleKillSwitch(active: boolean) {
    return interact(async () => {
      const updated = await request<ControlState>("/control/kill-switch", {
        active,
        actor: actor.trim() || "console-operator",
        rationale: active
          ? "Activated kill switch from operator console"
          : "Deactivated kill switch from operator console",
      });
      await refreshMeta();
      setNotice(active
        ? "Kill switch ON · effective autonomy forced to L0"
        : `Kill switch OFF · effective autonomy ${updated.effective_autonomy}`);
    });
  }

  function savePlanEdit() {
    if (!incident?.plan) return;
    const id = incident.incident_id;
    const updatedSteps = incident.plan.steps.length
      ? incident.plan.steps.map((step, idx) => (idx === 0 ? { ...step, description: stepDraft.trim() } : step))
      : [{ level: "roll back", description: stepDraft.trim() }];
    return interact(async () => {
      await request(`${incidentPath(id)}/plan`, {
        actor: actor.trim() || "operator",
        role: "operator",
        rationale: planRationale.trim(),
        step_updates: updatedSteps,
      });
      await refresh(id);
      setEditingPlan(false);
      setPlanRationale("");
      setNotice("Plan updated and recorded as an operator correction.");
    });
  }

  function takeOverIncident() {
    if (!incident) return;
    const id = incident.incident_id;
    return interact(async () => {
      await request(`${incidentPath(id)}/takeover`, {
        actor: actor.trim() || "incident-commander",
        role: "incident-commander",
        rationale: "Operator assumed manual L0 control from console",
      });
      await refresh(id);
      setNotice(`Manual L0 takeover recorded for ${id}`);
    });
  }

  function resumeIncident() {
    if (!incident) return;
    const id = incident.incident_id;
    return interact(async () => {
      await request(`${incidentPath(id)}/resume`, {
        actor: actor.trim() || "incident-commander",
        role: "incident-commander",
        rationale: "Operator resumed agent control from console",
      });
      await refresh(id);
      setNotice(`Agent resumed for ${id}`);
    });
  }

  function reopenIncident() {
    if (!incident) return;
    const id = incident.incident_id;
    return interact(async () => {
      await request(`${incidentPath(id)}/reopen`, {
        actor: actor.trim() || "sre-oncall",
        role: "sre-oncall",
        rationale: "Reopened from operator console while preserving prior closure",
      });
      await refresh(id);
      setNotice(`Incident ${id} reopened (prior closure preserved)`);
    });
  }

  function runAction() {
    if (!incident?.plan) return;
    const { incident_id, plan } = incident;
    const reopenCount = events.filter((e) => e.event_type === "incident_reopened").length;
    const keySuffix = reopenCount > 0 ? `-r${reopenCount}` : "";
    return interact(async () => {
      const receipt = await request<Receipt>(`${incidentPath(incident_id)}/actions`, {
        target: plan.target, revision: plan.revision, idempotency_key: `rollback-${incident_id}${keySuffix}`,
      });
      await refresh(incident_id);
      if (receipt.replayed) {
        setNotice(`Duplicate suppressed · original receipt ${receipt.receipt_id}`);
      } else if (receipt.queued) {
        setNotice(`Action queued in outbox (#${receipt.outbox_job_id ?? "?"}) · awaiting worker execution`);
      } else {
        setNotice(`Action applied · receipt ${receipt.receipt_id}`);
      }
    });
  }

  function recompute() {
    if (!incident) return;
    return interact(async () => {
      const report = await request<Slo>(`${incidentPath(incident.incident_id)}/slo/recompute`, {
        objective: Number(objective) / 100,
      });
      setRecomputed(report);
      setNotice("Objective comparison loaded for the same observations.");
    });
  }

  const applied = events.some((event) => event.event_type === "action_applied" || event.event_type === "action_queued");
  const canEditPlan = Boolean(
    incident?.plan && !incident.approval && !["EXECUTING", "VERIFYING", "RESOLVED"].includes(incident.status),
  );
  const canTakeOver = Boolean(incident && incident.status !== "RESOLVED" && !incident.taken_over);
  const canResume = Boolean(
    incident && !control?.kill_switch_active && (incident.taken_over || incident.status === "ESCALATED") && incident.status !== "RESOLVED",
  );
  const effectiveAutonomy = control?.effective_autonomy ?? "L2";
  const executionBlockedByAutonomy = effectiveAutonomy === "L0" || effectiveAutonomy === "L1";
  const l3AllowlistedActions = new Set(["retry_with_backoff", "refresh", "circuit_break_route"]);
  const l3BlockingGuards = new Set(["human_recency", "emergency_record"]);
  const canRunAtL3 = Boolean(
    incident?.status === "AWAITING_APPROVAL"
    && incident.plan
    && !incident.taken_over
    && control?.effective_autonomy === "L3"
    && !control.kill_switch_active
    && incident.safety_decision.refusing_guard === null
    && incident.plan.idempotency_class === "idempotent"
    && incident.plan.reversible === true
    && Boolean(incident.plan.reversibility?.trim())
    && l3AllowlistedActions.has(incident.plan.action_type ?? "")
    && !incident.plan.requires_git_pr
    && !incident.safety_decision.approval_guards.some((guard) => l3BlockingGuards.has(guard)),
  );
  const reviewedCount = calibration ? calibration.confirmed_count + calibration.corrected_count : 0;
  const localAlerts = platformObs
    ? (Array.isArray(platformObs.alerts) ? platformObs.alerts : Object.values(platformObs.alerts)).filter((a) => a.firing)
    : [];
  const firingAlerts = dashboardPlatform?.sampled
    ? dashboardPlatform.alerts.map((name) => localAlerts.find((alert) => alert.name === name) ?? {
      name, reason: "Reported by a platform replica.",
    })
    : localAlerts;
  const platformDegraded = dashboardPlatform?.sampled ? dashboardPlatform.degraded_mode : platformObs?.degraded_mode;
  const platformUnhealthy = Boolean(platformDegraded || firingAlerts.length > 0);

  const featuredDatasets = useMemo(() => {
    const byId = new Map(datasets.map((d) => [d.id, d]));
    const picked = FLAGSHIP_IDS.map((id) => byId.get(id)).filter((d): d is Dataset => Boolean(d));
    return picked.length >= 4 ? picked : datasets.slice(0, 6);
  }, [datasets]);

  const signals = useMemo(() => (incident ? buildEvidenceSignals(incident) : []), [incident]);
  const impactSeries = useMemo(() => (incident ? buildImpactSeries(incident) : null), [incident]);
  const currentSignal = signals[activeSignal] ?? signals[0];

  const firstField = incident?.attributed_cause.fields?.[0];
  const ladderSteps = incident?.plan?.recovery_ladder?.length ? incident.plan.recovery_ladder : DEFAULT_RECOVERY_LADDER;
  const ladderLevel = incident?.plan?.ladder_level ?? incident?.plan?.steps[0]?.level ?? null;
  const derivedRank = ladderLevel ? ladderSteps.indexOf(ladderLevel) + 1 : 0;
  const activeRank = incident?.plan?.ladder_rank ?? (derivedRank > 0 ? derivedRank : null);

  const recoveryTileLabel = incident?.closure
    ? "Incident closed"
    : incident?.recovery?.verified
      ? "Recovery verified"
      : incident?.recovery
        ? "Recovery failed"
        : incident?.status === "VERIFYING"
          ? "Ready to verify"
          : "Pending remediation";

  const rawSummary = incident?.reasoning?.proposal.summary ?? incident?.severity_reason ?? "";
  const heroSubtitle = rawSummary.includes(". ") && rawSummary.length > 155
    ? `${rawSummary.slice(0, rawSummary.indexOf(". ") + 1)}`
    : rawSummary;

  const sevTone = incident ? severityTone(incident.severity) : "sev-ok";
  const sevTagClass = sevTone === "sev-critical" ? "tag severe" : sevTone === "sev-warn" ? "tag wait" : "tag quiet";

  return <>
    <a className="skip control" href="#overview">Skip to incident</a>
    <div className="shell">
      <aside className="sidebar" aria-label="Workspace navigation">
        <a className="brand" href="#overview">
          <span className="brand-mark"><LeafIcon size={21} /></span>
          <span>
            <strong>CHA-BAGAN</strong>
            <small>OPS AI</small>
          </span>
        </a>

        <nav className="nav" aria-label="Incident sections">
          <a className="nav-link" href="#overview" aria-current={activeNav === "overview" && !showLiveIngest ? "location" : undefined}
            onClick={() => setShowLiveIngest(false)}>
            <ConsoleIcon size={17} /><span>Incident console</span>
          </a>
          <button
            type="button"
            className="nav-link"
            aria-expanded={showLiveIngest}
            aria-controls="live-ingest"
            aria-current={showLiveIngest ? "location" : undefined}
            style={{ width: "100%", background: showLiveIngest ? "var(--surface)" : "transparent" }}
            onClick={() => {
              setShowLiveIngest((open) => !open);
              window.scrollTo({ top: 0, behavior: "smooth" });
            }}
          >
            <PlayIcon size={17} /><span>Live OTel ingest</span>
          </button>
          <a className="nav-link" href="#timeline" aria-current={activeNav === "timeline" && !showLiveIngest ? "location" : undefined}
            onClick={(e) => {
              if (!incident) { e.preventDefault(); selectRef.current?.focus(); }
            }}>
            <ClockIcon size={17} /><span>Evidence timeline</span>
          </a>
          <a className="nav-link" href="#attribution" aria-current={activeNav === "attribution" && !showLiveIngest ? "location" : undefined}>
            <TraceIcon size={17} /><span>AI attribution</span>
          </a>
          <a className="nav-link" href="#slo" aria-current={activeNav === "slo" && !showLiveIngest ? "location" : undefined}>
            <MetricIcon size={17} /><span>SLO &amp; burn rate</span>
          </a>
          <a className="nav-link" href="#recovery" aria-current={activeNav === "recovery" && !showLiveIngest ? "location" : undefined}>
            <ShieldIcon size={17} /><span>Recovery check</span>
          </a>
          <a className="nav-link" href="#audit" aria-current={activeNav === "audit" && !showLiveIngest ? "location" : undefined}>
            <ListIcon size={17} /><span>Audit log</span>
          </a>
        </nav>

        {control && <div className="sidebar-controls" aria-label="Autonomy and kill switch controls">
          <div className="sidebar-controls-head">
            <span className="inline"><ShieldIcon size={14} /><span>Safety controls</span></span>
            <span className="mono muted">{control.effective_autonomy}</span>
          </div>
          <label>
            <span>Autonomy level</span>
            <select
              aria-label="Autonomy level"
              value={control.configured_autonomy}
              disabled={busy}
              onChange={(event) => void updateAutonomy(event.target.value as AutonomyLevel)}
            >
              <option value="L0">L0 · Observe only</option>
              <option value="L1">L1 · Suggest only</option>
              <option value="L2">L2 · Human approval</option>
              <option value="L3">L3 · Bounded auto</option>
            </select>
          </label>
          <button
            type="button"
            className={control.kill_switch_active ? "control danger kill-btn" : "control kill-btn"}
            disabled={busy}
            onClick={() => void toggleKillSwitch(!control.kill_switch_active)}
          >
            <PowerAlertIcon size={14} />
            <span>{control.kill_switch_active ? "Kill Switch ON (L0)" : "Kill Switch OFF"}</span>
          </button>
        </div>}

        {(calibration || platformObs) && <div className="sidebar-telemetry" aria-label="Platform telemetry">
          {platformObs && <div className="telemetry-line" title={firingAlerts.length > 0 ? firingAlerts.map((a) => `${a.name}: ${a.reason}`).join(" | ") : "Platform self-observability (§14B) healthy"}>
            <span className="inline">
              <span className={`status-dot ${platformDegraded ? "danger" : firingAlerts.length > 0 ? "" : "healthy"}`} />
              <span>Platform §14B</span>
            </span>
            <strong>{platformDegraded ? "Degraded" : firingAlerts.length > 0 ? `${firingAlerts.length} alert` : "Healthy"}</strong>
          </div>}
          {dashboardPlatform?.sampled && <div className="telemetry-line">
            <span>Background worker</span><strong>{dashboardPlatform.worker_online ? "Online" : "No heartbeat"}</strong>
          </div>}
          {calibration && <div className="telemetry-line" title="R14 attribution calibration metrics">
            <span>Precision ({reviewedCount} rev)</span>
            <strong>{calibration.attribution_precision === null ? "n/a" : percent(calibration.attribution_precision, 0)}</strong>
          </div>}
          {calibration && <div className="telemetry-line">
            <span>Stored corrections</span>
            <strong>{calibration.corrections_stored}</strong>
          </div>}
        </div>}

        <div className="workspace">
          <span className="avatar" aria-hidden="true">KP</span>
          <span>
            <strong>Kolapata Pay</strong>
            <small>Service mesh simulation</small>
          </span>
        </div>
      </aside>

      <div>
        <header className="topbar">
          <div className="topbar-left">
            <ConsoleIcon size={17} />
            <span>Incident console</span>
            <span className={connection.status === "Connected" ? "tag" : "tag wait"} role="status" aria-label="Live updates">
              {connection.status}
            </span>
          </div>
          <form className="top-actions" onSubmit={(event) => { event.preventDefault(); void replay(); }}>
            <span className="environment mono">
              {incident?.provenance.source_profile === "live_otel"
                ? "Live OTel"
                : incident?.provenance.source_profile === "otlp_direct"
                  ? "OTLP Direct"
                  : "Synthetic Dev"}
            </span>
            <button
              type="button"
              aria-expanded={showLiveIngest}
              aria-controls="live-ingest"
              className={showLiveIngest ? "control primary compact" : "control compact"}
              onClick={() => {
                setShowLiveIngest((open) => !open);
                window.scrollTo({ top: 0, behavior: "smooth" });
              }}
            >
              <span>Live OTel</span>
            </button>
            <select
              ref={selectRef}
              id="replay-control"
              className="control"
              aria-label="Replay dataset"
              value={selection}
              disabled={busy || !datasets.length}
              onChange={(event) => setSelection(event.target.value)}
            >
              {datasets.map((dataset) => <option key={dataset.id} value={dataset.id}>{dataset.title}</option>)}
            </select>
            <button type="submit" className="control ink" disabled={busy || !datasets.length}>
              <PlayIcon size={14} />
              <span>{busy ? "Loading…" : "Replay"}</span>
            </button>
          </form>
          <div ref={progressBarRef} className="progress-line" aria-hidden="true" />
        </header>

        <main className="wrap">
          {connection.authRequired && <form className="notice-banner" onSubmit={(event) => {
            event.preventDefault();
            const form = event.currentTarget;
            setOperatorToken(String(new FormData(form).get("token") ?? ""));
            form.reset();
            setTokenRevision((revision) => revision + 1);
          }}>
            <label htmlFor="stream-token">Operator token</label>
            <input id="stream-token" type="password" name="token" autoComplete="off" required />
            <button type="submit" className="control compact">Connect live updates</button>
          </form>}
          <div className="dashboard-refresh">
            {recentIncidents.length > 0 && <select className="control compact" aria-label="Open recent incident"
              value={incident?.incident_id ?? ""} disabled={busy} onChange={(event) => {
                const id = event.target.value;
                if (id) void interact(() => openIncident(id));
              }}>
              <option value="" disabled>Open recent incident</option>
              {incident && !recentIncidents.some((item) => item.incident_id === incident.incident_id) &&
                <option value={incident.incident_id}>{incident.incident_id} · {incident.status}</option>}
              {recentIncidents.map((item) => <option key={item.incident_id} value={item.incident_id}>
                {item.dataset_id} · {item.status} · {item.incident_id}
              </option>)}
            </select>}
            <button type="button" className="control compact" disabled={busy} onClick={() => void interact(async () => {
              await Promise.all([
                refreshMeta(), refreshPlatform(), refreshList(), incident ? refresh(incident.incident_id) : undefined,
              ]);
            })}>Refresh dashboard</button>
          </div>
          {control && <div className="mobile-controls" aria-label="Mobile autonomy controls">
            <label className="inline" style={{ fontSize: 12.5, fontWeight: 700 }}>
              <span>Autonomy</span>
              <select
                className="control compact"
                value={control.configured_autonomy}
                disabled={busy}
                onChange={(event) => void updateAutonomy(event.target.value as AutonomyLevel)}
              >
                <option value="L0">L0</option>
                <option value="L1">L1</option>
                <option value="L2">L2</option>
                <option value="L3">L3</option>
              </select>
            </label>
            <button
              type="button"
              className={control.kill_switch_active ? "control danger compact" : "control compact"}
              disabled={busy}
              onClick={() => void toggleKillSwitch(!control.kill_switch_active)}
            >
              {control.kill_switch_active ? "Kill Switch ON" : "Kill Switch OFF"}
            </button>
            {platformObs && <span className={platformUnhealthy ? "tag severe" : "tag"}>
              §14B · {platformDegraded ? "Degraded" : firingAlerts.length > 0 ? `${firingAlerts.length} alert` : "Healthy"}
            </span>}
          </div>}

          {error && <div className="notice-banner error" role="alert">
            <span className="inline"><AlertTriangleIcon size={16} /><span>{error}</span></span>
            <button type="button" className="control icon-only" aria-label="Dismiss error" onClick={() => setError("")}><CloseIcon size={14} /></button>
          </div>}
          <div role="status" aria-live="polite">
            {notice && <div className="notice-banner">
              <span className="inline"><CheckIcon size={16} /><span>{notice}</span></span>
              <button type="button" className="control icon-only" aria-label="Dismiss notice" onClick={() => setNotice("")}><CloseIcon size={14} /></button>
            </div>}
          </div>

          {showLiveIngest && (
            <LiveIngestPanel
              busy={busy}
              onClose={() => setShowLiveIngest(false)}
              onIngestOtlp={(payload) => void ingestOtlp(payload)}
              onQueryLive={(payload) => void queryLiveOtel(payload)}
            />
          )}

          {!incident && <section id="overview" aria-labelledby="desk-title">
            <div className="hero">
              <div className="meta-row">
                <span className="mono muted">KOLAPATA PAY · PAYMENT MESH</span>
                <span className="tag">{datasets.length} scenarios ready</span>
                {control && <span className="tag wait">Effective autonomy · {control.effective_autonomy}</span>}
              </div>
              <h1 id="desk-title">Evidence-backed incident command</h1>
              <p>Replay any synthetic payment-mesh failure scenario to inspect <strong>SLO burn</strong>, <strong>root-cause attribution</strong>, and <strong>safety-gated remediation</strong>.</p>
            </div>

            <div className="empty-grid">
              <div className="panel">
                <div className="panel-head">
                  <h2>Flagship scenarios</h2>
                  <span className="mono muted">1-click replay</span>
                </div>
                <p className="muted" style={{ marginTop: 6, fontSize: 13.5 }}>Select any dataset in the top bar or launch a representative fintech failure mode below.</p>
                {loadingCatalog ? <div className="skeleton-stack">
                  <div className="skeleton-row" />
                  <div className="skeleton-row" />
                  <div className="skeleton-row" />
                  <div className="skeleton-row" />
                </div> : <ul className="scenario-list">
                  {featuredDatasets.map((dataset) => (
                    <li key={dataset.id} className="scenario-item">
                      <span className="inline">
                        <span className="scenario-code">{dataset.id}</span>
                        <span style={{ fontWeight: 620, fontSize: 14 }}>{dataset.title}</span>
                      </span>
                      <button type="button" className="control compact" disabled={busy} onClick={() => void replay(dataset.id)}>
                        <PlayIcon size={12} /><span>Launch</span>
                      </button>
                    </li>
                  ))}
                </ul>}
              </div>

              <div className="panel">
                <h2>Fintech safety architecture</h2>
                <p className="muted" style={{ marginTop: 6, fontSize: 13.5 }}>Every incident passes four deterministic operational gates.</p>
                <ul className="guardrail-list">
                  <li>
                    <strong>1. Multi-window SLO burn gate</strong>
                    <p>Separates edge availability impact from canary rollouts, mesh limiters, and retry storms.</p>
                  </li>
                  <li>
                    <strong>2. Evidence-anchored attribution</strong>
                    <p>Correlates Git changes, metrics, logs, and traces; abstains to human review when uncertain.</p>
                  </li>
                  <li>
                    <strong>3. Safety chain &amp; 7-level recovery ladder</strong>
                    <p>Enforces human recency, emergency locks, and autonomy bounds (<code>L0</code>–<code>L3</code>) before proposing fixes.</p>
                  </li>
                  <li>
                    <strong>4. Observed verification &amp; closure</strong>
                    <p>Confirms field readback and post-action SLI recovery before allowing human closure.</p>
                  </li>
                </ul>
              </div>
            </div>
          </section>}

          {incident && impactSeries && <>
            <section id="overview" aria-labelledby="incident-title">
              <div className="hero">
                <div className="meta-row">
                  <span className="mono inc-id muted">{incident.incident_id}</span>
                  {(incident.provenance.source_profile === "live_otel" || incident.provenance.source_profile === "otlp_direct") && (
                    <span className="tag">{incident.provenance.label}</span>
                  )}
                  <span className={sevTagClass}>{incident.severity}</span>
                  <span className={statusTagClass(incident.status)}>
                    <span className={`status-dot ${incident.status === "RESOLVED" ? "healthy" : incident.status === "NEEDS_REVIEW" || incident.status === "ESCALATED" ? "danger" : ""}`} aria-hidden="true" />
                    <span>{incident.status.replaceAll("_", " ")}</span>
                  </span>
                  <span className={incident.review_status === "CORRECTED" ? "tag wait" : incident.review_status === "CONFIRMED" ? "tag" : "tag quiet"}>
                    {incident.review_status}
                  </span>
                  {incident.autonomy_level && <span className="tag quiet">Autonomy {incident.autonomy_level}</span>}
                  {incident.taken_over && <span className="tag severe">Taken over (L0)</span>}
                </div>
                <h1 id="incident-title">{incident.provenance.title}</h1>
                <p>
                  {heroSubtitle}
                  {" "}
                  <span className="mono muted">({incident.provenance.label} · seed {incident.provenance.seed ?? "n/a"})</span>
                </p>
              </div>

              <ol className="life" aria-label="Incident lifecycle">
                {LIFECYCLE_STAGES.map((stage, idx) => {
                  const st = getStageState(incident.status, idx);
                  return (
                    <li key={stage.key} className={st} aria-current={st === "current" ? "step" : undefined}>
                      <span className="marker">
                        {st === "done" ? <CheckIcon size={13} /> : idx + 1}
                      </span>
                      <span>{stage.label}</span>
                    </li>
                  );
                })}
              </ol>

              <div className="overview-grid">
                <div>
                  <section className="panel" id="impact" aria-labelledby="impact-heading">
                    <div className="panel-head">
                      <h2 id="impact-heading">Service impact</h2>
                      <span className="mono muted">{impactSeries.timeLabels[0]}–{impactSeries.timeLabels[impactSeries.timeLabels.length - 1]} BST</span>
                    </div>
                    <div className="impact-head">
                      <div className={`reading ${impactSeries.isHealthy ? "healthy" : ""}`}>
                        <strong>{impactSeries.primaryReading}</strong>
                        <span>{impactSeries.primaryLabel} · {percent(incident.sli.edge.availability)} edge avail</span>
                      </div>
                      <span className={`chart-key mono ${impactSeries.isHealthy ? "healthy" : ""}`}>{incident.sli.service}</span>
                    </div>
                    <ImpactChart
                      series={impactSeries}
                      markerPosition={currentSignal?.chartAt ?? 0.14}
                      replayKey={incident.incident_id}
                    />
                    <div className="chart-note">
                      <GitIcon size={15} />
                      <span>{currentSignal?.chartNote ?? incident.severity_reason}</span>
                    </div>
                  </section>

                  <section className="panel evidence-mini" aria-labelledby="evidence-heading">
                    <div className="panel-head">
                      <h2 id="evidence-heading">Evidence</h2>
                      <a href="#timeline"><span>View timeline</span><ArrowRightIcon size={15} /></a>
                    </div>
                    {signals.map((sig, idx) => (
                      <div key={sig.id} className="mini-row">
                        <span className="mini-source">
                          {sig.kind === "git" ? <GitIcon size={14} /> : sig.kind === "metrics" ? <MetricIcon size={14} /> : <TraceIcon size={14} />}
                          <span>{sig.badge}</span>
                        </span>
                        <time className="mono muted">{sig.shortTime}</time>
                        <span>
                          <a href="#timeline" onClick={() => setActiveSignal(idx)} style={{ color: "var(--ink)", fontWeight: 550 }}>
                            {sig.title}
                          </a>
                        </span>
                      </div>
                    ))}
                  </section>
                </div>

                <div>
                  <section className="panel operator" aria-labelledby="decision-heading">
                    <div className="panel-head">
                      <h2 id="decision-heading">Operator decision</h2>
                      <span className={
                        incident.safety_decision.refusing_guard
                          ? "tag severe"
                          : incident.status === "RESOLVED"
                            ? "tag"
                            : incident.approval?.decision === "approve"
                              ? "tag"
                              : "tag wait"
                      }>
                        {incident.safety_decision.refusing_guard
                          ? "Safety refused"
                          : incident.status === "RESOLVED"
                            ? "Resolved"
                            : incident.approval
                              ? `Approval · ${incident.approval.decision}`
                              : incident.plan?.requires_approval
                                ? "Approval required"
                                : "Review ready"}
                      </span>
                    </div>

                    {incident.taken_over && <div className="guard-alert severe" role="status">
                      <AlertTriangleIcon size={15} />
                      <div>
                        <strong>Operator takeover active (L0)</strong>
                        <p>{incident.takeover ? `${incident.takeover.actor} (${incident.takeover.role}) · ${incident.takeover.rationale}` : "Automated execution halted."}</p>
                      </div>
                    </div>}

                    {incident.safety_decision.refusing_guard && <div className="guard-alert severe" role="status">
                      <AlertTriangleIcon size={15} />
                      <div>
                        <strong>Refusing guard · <code>{incident.safety_decision.refusing_guard}</code></strong>
                        <p>{incident.safety_decision.reason}</p>
                      </div>
                    </div>}

                    {incident.plan ? <>
                      <h3 className="operator-title">
                        {incident.plan.steps[0]?.level
                          ? `${incident.plan.steps[0].level[0].toUpperCase()}${incident.plan.steps[0].level.slice(1)} · ${incident.attributed_cause.object_name ?? incident.plan.target}`
                          : incident.plan.target}
                      </h3>
                      <p className="operator-desc">{incident.safety_decision.reason}</p>

                      {firstField && (firstField.before != null || firstField.after != null) ? (
                        <div className="diff-strip mono">
                          <del>{firstField.after ?? "—"}</del>
                          <ArrowRightIcon size={15} />
                          <strong>{firstField.before ?? "—"}</strong>
                          <span className="muted">{firstField.path.split(".").slice(-1)[0]}</span>
                        </div>
                      ) : (
                        <div className="diff-strip mono">
                          <strong>{incident.plan.target}</strong>
                          <span className="muted">· {incident.plan.idempotency_class}</span>
                        </div>
                      )}

                      {ladderLevel && <div className="ladder-compact">
                        <div className="ladder-compact-head">
                          <span>Recovery ladder</span>
                          <span className="mono">Level {activeRank ?? "?"}/{incident.plan.ladder_total ?? ladderSteps.length} · {ladderLevel}</span>
                        </div>
                        <div className="ladder-strip" aria-label="7-level recovery ladder">
                          {ladderSteps.map((level, idx) => {
                            const rank = idx + 1;
                            const cls = activeRank === rank ? "active" : activeRank !== null && rank < activeRank ? "passed" : "";
                            return <span key={level} className={`ladder-rung ${cls}`}>{rank}. {level}</span>;
                          })}
                        </div>
                      </div>}

                      <ol className="plan-steps-compact">
                        {incident.plan.steps.map((step, idx) => (
                          <li key={`${step.level}-${idx}`}>
                            <span className="step-badge">{idx + 1}</span>
                            <span><strong>{step.level}</strong> · {step.description}</span>
                          </li>
                        ))}
                      </ol>

                      {incident.safety_decision.approval_guards.length > 0 && <div className="review-controls" style={{ marginTop: 8 }}>
                        <span className="muted" style={{ fontSize: 11.5, fontWeight: 700 }}>Guards:</span>
                        {incident.safety_decision.approval_guards.map((g) => <span key={g} className="tag wait">{g}</span>)}
                      </div>}

                      {incident.plan.edited_by && <p className="operator-note">
                        Edited by <strong>{incident.plan.edited_by}</strong>{incident.plan.edit_rationale ? ` · ${incident.plan.edit_rationale}` : ""}
                      </p>}
                    </> : !incident.safety_decision.refusing_guard && (
                      <p className="operator-desc" style={{ marginTop: 12 }}>{incident.safety_decision.reason}</p>
                    )}

                    {executionBlockedByAutonomy && incident.status !== "RESOLVED" && <div className="guard-alert info" role="status">
                      <InfoCircleIcon size={15} />
                      <span>
                        {effectiveAutonomy === "L0"
                          ? "Autonomy L0 (Observe-only): proposals and execution are disabled."
                          : "Autonomy L1 (Suggest-only): switch sidebar Autonomy to L2 or L3 to execute."}
                      </span>
                    </div>}

                    <div className="operator-form">
                      {incident.status !== "RESOLVED" && <>
                        <label htmlFor="operator-name">Operator name</label>
                        <input
                          id="operator-name"
                          value={actor}
                          onChange={(event) => setActor(event.target.value)}
                          placeholder="Enter your name (e.g. arijit.sre)"
                          maxLength={128}
                        />
                      </>}
                      <div className="decision-actions">
                        {workerJob && <span className="tag" role="status" aria-label="Latest worker job">
                          Job #{workerJob.id} · {workerJob.status} · {workerJob.attempts} {workerJob.attempts === 1 ? "attempt" : "attempts"}
                        </span>}
                        {incident.status === "AWAITING_APPROVAL" && !incident.approval && effectiveAutonomy !== "L0" && <>
                          <button type="button" className="control primary" disabled={busy || !actor.trim()}
                            onClick={() => void operatorCommand("approvals", { decision: "approve" })}>
                            Approve rollback
                          </button>
                          <button type="button" className="control danger-soft" disabled={busy || !actor.trim()}
                            onClick={() => void operatorCommand("approvals", { decision: "reject" })}>
                            Reject
                          </button>
                        </>}
                        {incident.status === "AWAITING_APPROVAL" && !executionBlockedByAutonomy && (incident.approval?.decision === "approve" || canRunAtL3) && (
                          <button type="button" className="control primary" disabled={busy} onClick={() => void runAction()}>
                            {incident.approval?.decision === "approve" ? "Run approved action" : "Run L3 auto action"}
                          </button>
                        )}
                        {incident.status === "EXECUTING" && (
                          <button type="button" className="control primary" disabled={busy}
                            onClick={() => void interact(async () => { await refresh(incident.incident_id); })}>
                            Refresh worker status
                          </button>
                        )}
                        {incident.status === "VERIFYING" && !incident.recovery && (
                          <button type="button" className="control primary" disabled={busy || !actor.trim()}
                            onClick={() => void verifyIncident()}>
                            {incident.provenance.source_profile === "otlp_direct" ? "Verify with healthy OTLP" : "Verify observed recovery"}
                          </button>
                        )}
                        {incident.status === "VERIFYING" && incident.recovery?.verified && (
                          <button type="button" className="control primary" disabled={busy || !actor.trim()}
                            onClick={() => void operatorCommand("closure")}>
                            Close incident
                          </button>
                        )}
                        {incident.status === "RESOLVED" && (
                          <button type="button" className="control" disabled={busy} onClick={() => void reopenIncident()}>
                            Reopen incident
                          </button>
                        )}
                        {applied && (
                          <button type="button" className="control compact" disabled={busy} onClick={() => void runAction()}>
                            Send duplicate request
                          </button>
                        )}
                        {canEditPlan && effectiveAutonomy !== "L0" && (
                          <button type="button" className="control compact" aria-expanded={editingPlan} disabled={busy} onClick={() => {
                            setStepDraft(incident.plan?.steps[0]?.description ?? "");
                            setPlanRationale("");
                            setEditingPlan((open) => !open);
                          }}>
                            {editingPlan ? "Close editor" : "Edit plan"}
                          </button>
                        )}
                        {canTakeOver && (
                          <button type="button" className="control compact" disabled={busy} onClick={() => void takeOverIncident()}>
                            Take over (L0)
                          </button>
                        )}
                        {canResume && (
                          <button type="button" className="control compact" disabled={busy} onClick={() => void resumeIncident()}>
                            Resume agent
                          </button>
                        )}
                      </div>
                      {incident.status !== "RESOLVED" && !actor.trim() && (
                        <p className="operator-note">Enter an operator name to record approval, verification, or closure.</p>
                      )}
                      {editingPlan && canEditPlan && incident.plan && <form className="plan-edit-box" onSubmit={(e) => {
                        e.preventDefault();
                        if (busy || !stepDraft.trim() || !planRationale.trim()) return;
                        void savePlanEdit();
                      }}>
                        <label>
                          <span>Primary step description ({incident.plan.steps[0]?.level ?? "step 1"})</span>
                          <input value={stepDraft} onChange={(event) => setStepDraft(event.target.value)} maxLength={240} required />
                        </label>
                        <label>
                          <span>Edit rationale</span>
                          <input value={planRationale} onChange={(event) => setPlanRationale(event.target.value)}
                            placeholder="Reason for adjusting remediation step" maxLength={128} required />
                        </label>
                        <div className="decision-actions">
                          <button type="submit" className="control primary compact" disabled={busy || !stepDraft.trim() || !planRationale.trim()}>
                            Save plan edit
                          </button>
                          <button type="button" className="control compact" onClick={() => setEditingPlan(false)}>Cancel</button>
                        </div>
                      </form>}
                    </div>
                  </section>

                  <a className="pending-tile" href="#recovery">
                    {incident.recovery?.verified ? <CheckIcon size={16} /> : <ClockIcon size={16} />}
                    <span>Recovery verification</span>
                    <span className="muted">{recoveryTileLabel}</span>
                    <ArrowRightIcon size={15} />
                  </a>
                </div>
              </div>
            </section>

            <EvidenceTimeline
              signals={signals}
              activeIndex={activeSignal}
              onSelect={setActiveSignal}
            />

            <AttributionSection
              key={`attr-${incident.incident_id}`}
              incident={incident}
              actor={actor}
              onActorChange={setActor}
              busy={busy}
              onReview={(payload: AttributionReviewPayload) => {
                void operatorCommand("attribution", payload);
              }}
            />

            <SloPanel
              incident={incident}
              report={recomputed ?? incident}
              objective={objective}
              onObjectiveChange={setObjective}
              recomputed={recomputed}
              onRecompute={() => void recompute()}
              onResetRecompute={() => setRecomputed(null)}
              busy={busy}
            />

            <RecoverySection
              incident={incident}
              actor={actor}
              busy={busy}
              onVerify={() => void verifyIncident()}
              onClose={() => void operatorCommand("closure")}
              onReopen={() => void reopenIncident()}
            />

            <AuditSection
              key={`audit-${incident.incident_id}`}
              incidentId={incident.incident_id}
              events={events}
              trajectory={incident.trajectory ?? []}
            />
          </>}

          <footer className="foot">
            <span>Kolapata Pay · CHA-BAGAN OPS AI · {incident ? incident.provenance.dataset_id : "Synthetic Dev"} · Simulated data</span>
            <a className="text-link" href="#overview">
              <span>Back to overview</span>
              <ArrowUpIcon size={14} />
            </a>
          </footer>
        </main>
      </div>
    </div>
  </>;
}

createRoot(document.getElementById("root")!).render(<App />);
