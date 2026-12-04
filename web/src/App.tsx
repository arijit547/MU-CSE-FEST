import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { request } from "./api";
import { Attribution, type AttributionReviewPayload, History, Plan } from "./components/IncidentDetail";
import { SloPanel } from "./components/SloPanel";
import type { Dataset, Event, Incident, Receipt, Slo } from "./types";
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
  const [objective, setObjective] = useState("99.9");
  const [recomputed, setRecomputed] = useState<Slo | null>(null);
  const [actor, setActor] = useState("");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function refresh(id: string) {
    const [detail, history] = await Promise.all([
      request<Incident>(incidentPath(id)), request<Event[]>(`/history/${encodeURIComponent(id)}`),
    ]);
    setIncident(detail);
    setEvents(history);
    return detail;
  }

  useEffect(() => {
    async function load() {
      try {
        const catalog = await request<Dataset[]>("/scenarios");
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

  function runAction() {
    if (!incident?.plan) return;
    const { incident_id, plan } = incident;
    return interact(async () => {
      const receipt = await request<Receipt>(`${incidentPath(incident_id)}/actions`, {
        target: plan.target, revision: plan.revision, idempotency_key: `rollback-${incident_id}`,
      });
      await refresh(incident_id);
      setNotice(receipt.replayed ? `Duplicate suppressed · original receipt ${receipt.receipt_id}` :
        `Simulated action applied · receipt ${receipt.receipt_id}`);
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

  const applied = events.some((event) => event.event_type === "action_applied");
  return <>
    <header className="masthead"><div className="shell identity">
      <span className="brand">Cha-Bagan Ops AI</span><span className="label source">Synthetic Dev</span>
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
              {((incident.status === "AWAITING_APPROVAL" && !incident.approval) || incident.status === "VERIFYING") &&
                <label>Demo operator name<input value={actor} onChange={(event) => setActor(event.target.value)} maxLength={128} /></label>}
              <div className="buttons">
                {incident.status === "AWAITING_APPROVAL" && !incident.approval && <>
                  <button disabled={busy || !actor.trim()} onClick={() => void operatorCommand("approvals", { decision: "approve" })}>Approve simulated rollback</button>
                  <button className="secondary" disabled={busy || !actor.trim()} onClick={() => void operatorCommand("approvals", { decision: "reject" })}>Reject</button>
                </>}
                {incident.status === "AWAITING_APPROVAL" && incident.approval?.decision === "approve" &&
                  <button disabled={busy} onClick={() => void runAction()}>Run simulated rollback</button>}
                {applied && <button className="secondary" disabled={busy} onClick={() => void runAction()}>Send duplicate request</button>}
                {incident.status === "VERIFYING" && !incident.recovery &&
                  <button disabled={busy || !actor.trim()} onClick={() => void operatorCommand("verification")}>Verify observed recovery</button>}
                {incident.status === "VERIFYING" && incident.recovery?.verified &&
                  <button disabled={busy || !actor.trim()} onClick={() => void operatorCommand("closure")}>Close incident</button>}
              </div>
            </div>
          </section>
        </div>
        <History events={events} />
      </>}
    </main>
  </>;
}

createRoot(document.getElementById("root")!).render(<App />);
