import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { percent, request } from "./api";
import {
  Attribution,
  type AttributionReviewPayload,
  History,
  PirViewer,
  Plan,
  Trajectory,
} from "./components/IncidentDetail";
import { SloPanel } from "./components/SloPanel";
import type {
  AutonomyLevel,
  CalibrationMetrics,
  ControlState,
  Dataset,
  Event,
  Incident,
  PlatformObservability,
  Receipt,
  Slo,
} from "./types";
import "./style.css";

const incidentPath = (id: string) => `/incidents/${encodeURIComponent(id)}`;
const showIncident = (id: string) => {
  const url = new URL(window.location.href);
  url.searchParams.set("incident", id);
  window.history.replaceState(null, "", url);
};

function App() {
  const [datasets, setDatasets] = useState<Dataset[]>([]);
  const [selection, setSelection] = useState("A");
  const [incident, setIncident] = useState<Incident | null>(null);
  const [events, setEvents] = useState<Event[]>([]);
  const [control, setControl] = useState<ControlState | null>(null);
  const [calibration, setCalibration] = useState<CalibrationMetrics | null>(null);
  const [platformObs, setPlatformObs] = useState<PlatformObservability | null>(null);
  const [objective, setObjective] = useState("99.9");
  const [recomputed, setRecomputed] = useState<Slo | null>(null);
  const [actor, setActor] = useState("");
  const [editingPlan, setEditingPlan] = useState(false);
  const [stepDraft, setStepDraft] = useState("");
  const [planRationale, setPlanRationale] = useState("");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function refreshMeta() {
    const [ctrl, cal, obs] = await Promise.all([
      request<ControlState>("/control"),
      request<CalibrationMetrics>("/calibration"),
      request<PlatformObservability>("/platform/observability"),
    ]);
    setControl(ctrl);
    setCalibration(cal);
    setPlatformObs(obs);
  }

  async function refresh(id: string) {
    const [detail, history] = await Promise.all([
      request<Incident>(incidentPath(id)),
      request<Event[]>(`/history/${encodeURIComponent(id)}`),
      refreshMeta(),
    ]);
    setIncident(detail);
    setEvents(history);
    return detail;
  }

  useEffect(() => {
    async function load() {
      try {
        const [catalog] = await Promise.all([
          request<Dataset[]>("/scenarios"),
          refreshMeta(),
        ]);
        setDatasets(catalog);
        if (catalog.length) setSelection(catalog[0].id);
        const requested = new URLSearchParams(window.location.search).get("incident");
        if (requested) {
          const detail = await refresh(requested);
          setSelection(detail.provenance.dataset_id);
          setObjective((detail.sli.objective * 100).toString());
        }
      } catch (problem) {
        setError(problem instanceof Error ? problem.message : "The operator console could not load.");
      }
    }
    void load();
  }, []);

  async function interact(work: () => Promise<void>) {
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

  function replay() {
    return interact(async () => {
      const opened = await request<Incident>(`/scenarios/${encodeURIComponent(selection)}/run`, { source: "synthetic" });
      await refresh(opened.incident_id);
      setRecomputed(null);
      setEditingPlan(false);
      setObjective((opened.sli.objective * 100).toString());
      showIncident(opened.incident_id);
      setNotice(`${opened.provenance.label} replay loaded · ${opened.incident_id}`);
    });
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
      setControl(updated);
      if (incident) await refresh(incident.incident_id);
      else await refreshMeta();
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
      setControl(updated);
      if (incident) await refresh(incident.incident_id);
      else await refreshMeta();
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
    return interact(async () => {
      const receipt = await request<Receipt>(`${incidentPath(incident_id)}/actions`, {
        target: plan.target, revision: plan.revision, idempotency_key: `rollback-${incident_id}`,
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
  const firingAlerts = platformObs
    ? (Array.isArray(platformObs.alerts) ? platformObs.alerts : Object.values(platformObs.alerts)).filter((a) => a.firing)
    : [];

  return <>
    <header className="masthead"><div className="shell identity">
      <span className="brand">Cha-Bagan Ops AI</span>
      <div className="control-bar" aria-label="Autonomy and calibration controls">
        {control && <>
          <label>
            <span>Autonomy</span>
            <select
              aria-label="Autonomy level"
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
            className={control.kill_switch_active ? "kill-active" : "kill-off"}
            disabled={busy}
            onClick={() => void toggleKillSwitch(!control.kill_switch_active)}
          >
            {control.kill_switch_active ? "Kill Switch ON (L0)" : "Kill Switch OFF"}
          </button>
        </>}
        {calibration && <span className="label source" title="R14 attribution calibration metrics">
          Calibration · {reviewedCount} reviewed ·{" "}
          {calibration.attribution_precision === null ? "n/a" : percent(calibration.attribution_precision, 0)} precision ·{" "}
          {calibration.corrections_stored} corrections
        </span>}
        {platformObs && <span
          className={platformObs.degraded_mode || firingAlerts.length > 0 ? "label warning" : "label source"}
          title={firingAlerts.length > 0 ? firingAlerts.map((a) => `${a.name}: ${a.reason}`).join(" | ") : "Platform self-observability (R13 / §14B) healthy"}
        >
          Platform §14B · {platformObs.degraded_mode ? "DEGRADED" : firingAlerts.length > 0 ? `${firingAlerts.length} alert(s)` : "Healthy"}
        </span>}
        <span className="label source">Synthetic Dev</span>
      </div>
    </div></header>
    <main className="shell">
      <div className="hero">
        <div><h1>Incident console</h1>
          <p className="muted">Simulated remediation · official replay pending organizer data</p></div>
        <form className="replay" onSubmit={(event) => { event.preventDefault(); void replay(); }}>
          <label htmlFor="dataset">Replay dataset</label>
          <select id="dataset" value={selection} onChange={(event) => setSelection(event.target.value)}>
            {datasets.map((dataset) => <option key={dataset.id} value={dataset.id}>{dataset.title}</option>)}
          </select>
          <button type="submit" disabled={busy || !datasets.length}>Replay</button>
        </form>
      </div>
      {error && <p className="notification error" role="alert">{error}</p>}
      {notice && <p className="notification" role="status">{notice}</p>}
      {incident && <>
        <div className="case">
          <div><h2>{incident.provenance.title}</h2><p className="muted"><code>{incident.incident_id}</code>
            {" · "}{incident.provenance.label} · seed {incident.provenance.seed}</p></div>
          <div className="chips">
            <span className="label state">{incident.status.replaceAll("_", " ")}</span>
            <span className="label">{incident.review_status}</span>
            {incident.autonomy_level && <span className="label">Autonomy {incident.autonomy_level}</span>}
            {incident.taken_over && <span className="label warning">Taken over (L0)</span>}
          </div>
        </div>
        <SloPanel incident={incident} report={recomputed ?? incident} />
        <form className="recompute" onSubmit={(event) => { event.preventDefault(); void recompute(); }}>
          <label htmlFor="objective">Compare objective (%)</label>
          <input id="objective" type="number" min="0.01" max="99.99" step="0.01" value={objective}
            onChange={(event) => setObjective(event.target.value)} required />
          <button className="secondary" disabled={busy}>Recompute</button>
          {recomputed && <button type="button" className="secondary" onClick={() => setRecomputed(null)}>Original</button>}
        </form>
        <div className="pair review">
          <Attribution
            key={incident.incident_id}
            incident={incident}
            actor={actor}
            onActorChange={setActor}
            busy={busy}
            onReview={(payload: AttributionReviewPayload) => {
              void operatorCommand("attribution", payload);
            }}
          />
          <section className="panel">
            <h2>Operator decision</h2>
            <Plan incident={incident} />
            <div className="controls">
              {executionBlockedByAutonomy && incident.status !== "RESOLVED" && <p className="muted" role="status">
                {effectiveAutonomy === "L0"
                  ? "Autonomy L0 (Observe-only): telemetry is read and explained; proposals and execution are disabled."
                  : "Autonomy L1 (Suggest-only): proposals can be reviewed, but execution requires L2 (with approval) or L3."}
              </p>}
              {incident.status !== "RESOLVED" &&
                <label>Demo operator name<input value={actor} onChange={(event) => setActor(event.target.value)} maxLength={128} /></label>}
              <div className="buttons">
                {incident.status === "AWAITING_APPROVAL" && !incident.approval && effectiveAutonomy !== "L0" && <>
                  <button disabled={busy || !actor.trim()} onClick={() => void operatorCommand("approvals", { decision: "approve" })}>Approve rollback</button>
                  <button className="secondary" disabled={busy || !actor.trim()} onClick={() => void operatorCommand("approvals", { decision: "reject" })}>Reject</button>
                </>}
                {incident.status === "AWAITING_APPROVAL" && !executionBlockedByAutonomy && (incident.approval?.decision === "approve" || canRunAtL3) &&
                  <button disabled={busy} onClick={() => void runAction()}>
                    {incident.approval?.decision === "approve" ? "Run approved action" : "Run L3 auto action"}
                  </button>}
                {incident.status === "EXECUTING" &&
                  <button type="button" className="secondary" disabled={busy} onClick={() => void interact(async () => { await refresh(incident.incident_id); })}>
                    Refresh worker status
                  </button>}
                {applied && <button className="secondary" disabled={busy} onClick={() => void runAction()}>Send duplicate request</button>}
                {incident.status === "VERIFYING" && !incident.recovery &&
                  <button disabled={busy || !actor.trim()} onClick={() => void operatorCommand("verification")}>Verify observed recovery</button>}
                {incident.status === "VERIFYING" && incident.recovery?.verified &&
                  <button disabled={busy || !actor.trim()} onClick={() => void operatorCommand("closure")}>Close incident</button>}
                {incident.status === "RESOLVED" &&
                  <button type="button" className="secondary" disabled={busy} onClick={() => void reopenIncident()}>Reopen incident</button>}
                {canEditPlan && effectiveAutonomy !== "L0" && <button type="button" className="secondary" disabled={busy} onClick={() => {
                  setStepDraft(incident.plan?.steps[0]?.description ?? "");
                  setPlanRationale("");
                  setEditingPlan((open) => !open);
                }}>{editingPlan ? "Close plan editor" : "Edit plan"}</button>}
                {canTakeOver && <button type="button" className="secondary" disabled={busy}
                  onClick={() => void takeOverIncident()}>Take over (L0)</button>}
                {canResume && <button type="button" className="secondary" disabled={busy}
                  onClick={() => void resumeIncident()}>Resume agent</button>}
              </div>
              {editingPlan && canEditPlan && incident.plan && <div className="plan-edit">
                <label>Primary step description ({incident.plan.steps[0]?.level ?? "step 1"})
                  <input value={stepDraft} onChange={(event) => setStepDraft(event.target.value)} maxLength={240} />
                </label>
                <label>Edit rationale
                  <input value={planRationale} onChange={(event) => setPlanRationale(event.target.value)}
                    placeholder="Reason for adjusting remediation step" maxLength={128} />
                </label>
                <div className="buttons">
                  <button type="button" disabled={busy || !stepDraft.trim() || !planRationale.trim()}
                    onClick={() => void savePlanEdit()}>Save plan edit</button>
                  <button type="button" className="secondary" onClick={() => setEditingPlan(false)}>Cancel</button>
                </div>
              </div>}
            </div>
          </section>
        </div>
        <Trajectory steps={incident.trajectory ?? []} />
        <PirViewer key={incident.incident_id} incidentId={incident.incident_id} />
        <History events={events} />
      </>}
    </main>
  </>;
}

createRoot(document.getElementById("root")!).render(<App />);
