import { useState } from "react";
import { count, percent, request, time } from "../api";
import type { Event, Incident, PostIncidentReview, TrajectoryStep } from "../types";

export type AttributionReviewPayload = {
  decision: "confirm" | "correct";
  rationale: string;
  object_kind?: string;
  object_name?: string;
  field?: string;
};

export function Attribution({
  incident, actor, onActorChange, busy, onReview,
}: {
  incident: Incident;
  actor: string;
  onActorChange: (value: string) => void;
  busy: boolean;
  onReview: (payload: AttributionReviewPayload) => void;
}) {
  const cause = incident.attributed_cause;
  const reasoning = incident.reasoning;
  const [editing, setEditing] = useState(false);
  const [rationale, setRationale] = useState("");
  const [objectKind, setObjectKind] = useState(cause.object_kind ?? "");
  const [objectName, setObjectName] = useState(cause.object_name ?? "");
  const [fieldPath, setFieldPath] = useState(cause.fields?.[0]?.path ?? "");
  const fallback = reasoning && (reasoning.mode.includes("fallback") || reasoning.guardrail_violations.length > 0);

  return <section className="panel">
    <div className="section-head">
      <h2>Attribution</h2>
      <div className="chips">
        <span className="label">{cause.status.replaceAll("_", " ")}</span>
        <span className={incident.review_status === "CORRECTED" ? "label warning" : "label"}>
          Review · {incident.review_status}
        </span>
        {cause.mesh_exonerated && <span className="label state">Mesh exonerated</span>}
        {Boolean(cause.collapsed_alerts && cause.collapsed_alerts > 0) && (
          <span className="label warning">Alert storm · {cause.collapsed_alerts} → 1</span>
        )}
      </div>
    </div>
    {incident.input_guardrail_flags?.length > 0 && <div className="guardrail-alert" role="status">
      <strong>Input guardrail flagged untrusted text</strong>
      <p>{incident.input_guardrail_flags.length} record(s) matched prompt-injection heuristics and were treated strictly as inert data.</p>
    </div>}
    {cause.operator_question && <div className="guardrail-alert" role="status">
      <strong>Operator question</strong>
      <p>{cause.operator_question}</p>
    </div>}
    {cause.sources_searched && cause.sources_searched.length > 0 && <div className="source-tags">
      <span className="muted">Sources searched:</span>
      {cause.sources_searched.map((src) => <span key={src} className="label">{src}</span>)}
    </div>}
    {cause.object_name && <>
      <p className="target">{cause.object_kind} / {cause.object_name}</p>
      <p className="muted">
        {cause.namespace}{cause.file && <> · <code>{cause.file}</code></>}
        {cause.revision && <> · revision <code>{cause.revision}</code></>}
        {cause.cause_type && <> · {cause.cause_type.replaceAll("_", " ")}</>}
      </p>
      {Boolean(cause.collapsed_alerts && cause.collapsed_alerts > 0) && <p>
        <strong>Alert storm collapsed</strong> · {count(cause.collapsed_alerts!)} alerting services collapsed onto 1 root upstream
        {cause.affected_services?.length ? <> (<span className="muted">{cause.affected_services.join(", ")}</span>)</> : null}
      </p>}
      {cause.pod_name && (cause.ready_replicas !== undefined || cause.desired_replicas !== undefined) && (
        <p><strong>Replica health</strong> · <code>{cause.pod_name}</code> ({cause.ready_replicas ?? 0}/{cause.desired_replicas ?? 0} replicas Ready)</p>
      )}
      {cause.probes_healthy && <p>
        <strong>Gray failure</strong> · Readiness probes stayed healthy while tail latency breached
        {cause.breaching_routes?.length ? <> on {cause.breaching_routes.map((route, i) => (
          <span key={route}>{i > 0 && ", "}<code>{route}</code></span>
        ))}</> : null}.
      </p>}
      {cause.caller && cause.callee && <p className="route"><strong>{cause.caller}</strong><span aria-label="calls"> → </span><strong>{cause.callee}</strong></p>}
      {cause.fields && cause.fields.length > 0 && <div className="scroll"><table>
        <thead><tr><th>Observed configuration field</th><th>Before</th><th>After</th></tr></thead>
        <tbody>{cause.fields.map((field) => <tr key={field.path}>
          <td><code title={field.path}>{field.path}</code></td><td>{field.before}</td><td>{field.after}</td>
        </tr>)}</tbody>
      </table></div>}
      {cause.timeline && Object.keys(cause.timeline).length > 0 && <p className="muted">{Object.entries(cause.timeline).map(([key, stamp]) =>
        `${key.replace("_at", "")} ${time(stamp)}`).join(" · ")}</p>}
      {cause.mechanism?.queueing && <p>{cause.mechanism.queueing}</p>}
      {cause.mechanism?.rejection && <p>{cause.mechanism.rejection}</p>}
      {cause.ruled_out && cause.ruled_out.length > 0 && <><h3>Ruled-out alternatives</h3><ul>
        {cause.ruled_out.map((alt) => <li key={alt}>{alt}</li>)}
      </ul></>}
    </>}
    {cause.candidates && cause.candidates.length > 0 && <>
      <h3>Ranked candidates</h3>
      {cause.discriminator && <p className="muted"><strong>Discriminator:</strong> {cause.discriminator}</p>}
      <div className="scroll"><table>
        <thead><tr><th>Candidate</th><th>Match</th><th>Actor</th><th>Reason</th></tr></thead>
        <tbody>{cause.candidates.map((cand, idx) => {
          const label = [cand.object_kind, cand.object_name].filter(Boolean).join("/") || cand.commit_sha || `candidate-${idx + 1}`;
          const actors = [cand.author, cand.merger && cand.merger !== cand.author ? `merged by ${cand.merger}` : null]
            .filter(Boolean).join(" · ");
          return <tr key={`${cand.commit_sha ?? label}-${idx}`}>
            <td>
              <code>{label}</code>
              {cand.commit_sha && <><br /><small><code>{cand.commit_sha.slice(0, 12)}</code></small></>}
            </td>
            <td><span className={cand.mechanism_match ? "label state" : "label"}>{cand.mechanism_match ? "Match" : "Ruled out"}</span></td>
            <td>{actors || "—"}</td>
            <td>{cand.reason ?? "—"}</td>
          </tr>;
        })}</tbody>
      </table></div>
    </>}
    {reasoning && <div className="reasoning-box">
      <div className="section-head">
        <h3>AI reasoning proposal</h3>
        <span className={fallback ? "label warning" : "label"}>{reasoning.mode} · {reasoning.provider}</span>
      </div>
      <p><strong>{reasoning.proposal.summary}</strong></p>
      <p>{reasoning.proposal.operator_explanation}</p>
      {reasoning.fallback_reason && <p className="muted">Fallback reason: <code>{reasoning.fallback_reason}</code></p>}
      {reasoning.guardrail_violations.length > 0 && <p className="muted">
        Blocked violations: {reasoning.guardrail_violations.map((v) => <code key={v}>{v} </code>)}
      </p>}
      {reasoning.applied_corrections > 0 && <p className="muted">
        Prior operator corrections loaded: {reasoning.applied_corrections}
      </p>}
    </div>}
    {cause.evidence.length > 0 && <ul className="links" aria-label="Supporting evidence">
      {cause.evidence.map((item) => <li key={`${item.kind}/${item.id}`}>
        <a href={`/incidents/${encodeURIComponent(incident.incident_id)}/evidence/${encodeURIComponent(item.kind)}/${encodeURIComponent(item.id)}`}
          target="_blank" rel="noopener noreferrer">{item.kind} · {item.id}</a>
      </li>)}
    </ul>}
    {cause.gaps.length > 0 && <><h3>Evidence gaps</h3><ul>{cause.gaps.map((gap) => <li key={gap}>{gap}</li>)}</ul></>}
    <div className="review-form">
      <h3>Operator attribution review</h3>
      <div className="controls">
        <label>Reviewer name<input value={actor} onChange={(e) => onActorChange(e.target.value)} maxLength={128} /></label>
        <label>Rationale<input value={rationale} onChange={(e) => setRationale(e.target.value)}
          placeholder="Verified evidence or note correction reason" maxLength={240} /></label>
      </div>
      {editing && <div className="controls">
        <label>Corrected kind<input value={objectKind} onChange={(e) => setObjectKind(e.target.value)} placeholder="DestinationRule / Rollout / Pod" /></label>
        <label>Corrected target<input value={objectName} onChange={(e) => setObjectName(e.target.value)} placeholder="payments-api-canary" /></label>
        <label>Corrected field<input value={fieldPath} onChange={(e) => setFieldPath(e.target.value)} placeholder="Optional field path" /></label>
      </div>}
      <div className="buttons">
        <button type="button" className="secondary" disabled={busy || !actor.trim()}
          onClick={() => onReview({
            decision: "confirm",
            rationale: rationale.trim() || "Confirmed attribution against cited evidence",
          })}>Confirm attribution</button>
        {!editing ? <button type="button" className="secondary" disabled={busy}
          onClick={() => {
            setObjectKind(cause.object_kind ?? "");
            setObjectName(cause.object_name ?? "");
            setFieldPath(cause.fields?.[0]?.path ?? "");
            setEditing(true);
          }}>Correct attribution</button> : <>
          <button type="button" disabled={busy || !actor.trim() || !objectName.trim() || !rationale.trim()}
            onClick={() => {
              onReview({
                decision: "correct", rationale: rationale.trim(),
                object_kind: objectKind.trim() || undefined,
                object_name: objectName.trim() || undefined,
                field: fieldPath.trim() || undefined,
              });
              setEditing(false);
            }}>Save correction</button>
          <button type="button" className="secondary" onClick={() => setEditing(false)}>Cancel</button>
        </>}
      </div>
    </div>
  </section>;
}

export function Plan({ incident }: { incident: Incident }) {
  const { plan, safety_decision: decision, recovery, closure } = incident;
  return <>
    {incident.taken_over && <div className="guardrail-alert" role="status">
      <strong>Operator takeover active (L0)</strong>
      <p>
        {incident.takeover
          ? `${incident.takeover.actor} (${incident.takeover.role}) · ${incident.takeover.rationale} · ${time(incident.takeover.at)}`
          : "Automated execution is halted while an operator holds manual L0 control."}
      </p>
    </div>}
    <p>{decision.reason}</p>
    {decision.refusing_guard && <p><strong>Refusing guard</strong> <code>{decision.refusing_guard}</code></p>}
    {decision.approval_guards.length > 0 && <p><strong>Approval guards</strong> {decision.approval_guards.join(", ")}</p>}
    {plan && <>
      <dl>
        <dt>Target</dt><dd><code>{plan.target}</code></dd>
        {plan.ladder_level && <><dt>Recovery ladder</dt><dd>
          Level {plan.ladder_rank ?? "?"}/{plan.ladder_total ?? 7} · <strong>{plan.ladder_level}</strong>
        </dd></>}
        <dt>Idempotency</dt><dd>{plan.idempotency_class}</dd>
        <dt>Reversibility</dt><dd>{plan.reversibility}</dd>
        <dt>Blast radius</dt><dd>One simulated mesh object · outbound {plan.blast_radius.caller} to {plan.blast_radius.callee}
          {Object.keys(plan.blast_radius.routes).map((route) => <span key={route}> · <code>{route}</code></span>)}</dd>
      </dl>
      <ol>{plan.steps.map((step, idx) =>
        <li key={`${step.level}-${idx}`}><strong>{step.level}</strong> · {step.description}</li>)}</ol>
      {plan.edited_by && <p className="muted">
        Edited by <strong>{plan.edited_by}</strong>{plan.edited_role ? ` (${plan.edited_role})` : ""}
        {plan.edit_rationale ? ` · ${plan.edit_rationale}` : ""}
      </p>}
    </>}
    {incident.approval && <p><strong>Approval</strong> · {incident.approval.decision} by {incident.approval.actor}</p>}
    {recovery && <div className={recovery.metastable_storm ? "recovery recovery-warning" : "recovery"}>
      <h3>{recovery.verified ? "Observed recovery" : recovery.metastable_storm ? "Metastable storm · Recovery failed" : "Recovery failed"}</h3>
      <p>{percent(recovery.availability)} edge availability across {count(recovery.observed_requests)} requests.</p>
      <p>
        <strong>Cause removed:</strong> {recovery.cause_removed ? "Yes (field readback matched)" : "No"}
        {" · "}
        <strong>Symptom resolved:</strong> {recovery.symptom_resolved ? "Yes" : "No"}
        {recovery.hold_elapsed_seconds !== undefined && <>
          {" · "}<strong>Hold:</strong> {Math.round(recovery.hold_elapsed_seconds)}s ({recovery.hold_satisfied ? "satisfied" : "short"})
        </>}
      </p>
      {recovery.metastable_storm && <div className="guardrail-alert" role="status">
        <strong>Metastable storm · Held load-shedding step</strong>
        <p>
          {recovery.recommended_action
            ? <><code>{recovery.recommended_action.level}</code>{recovery.recommended_action.held ? " (held)" : ""} · {recovery.recommended_action.description}</>
            : "Cause removed but retry storm persists; hold temporary load-shedding rather than looping rollback."}
        </p>
      </div>}
      <p className="muted">{recovery.dataset.dataset_id} · {time(recovery.window_start)} to {time(recovery.window_end)}</p>
      {recovery.verified && !closure && <p><strong>Awaiting human closure.</strong></p>}
    </div>}
    {closure && <p><strong>Closed by {closure.actor}</strong> · {time(closure.at)}</p>}
  </>;
}

const isWarnGuardrail = (tag: string) =>
  tag.includes("LOOP") || tag.includes("INJECTION") || tag.includes("UNKNOWN") || tag.includes("EXCEEDED");

export function Trajectory({ steps }: { steps: TrajectoryStep[] }) {
  if (!steps.length) return null;
  return <section className="panel collapsible-panel">
    <details>
      <summary className="section-head">
        <h2>Agent trajectory</h2>
        <span className="label">{steps.length} step{steps.length === 1 ? "" : "s"}</span>
      </summary>
      <ol className="trajectory-list">
        {steps.map((step) => <li key={`${step.step_number}-${step.input_digest}`}>
          <div className="section-head">
            <span>
              <strong>#{step.step_number} {step.role}</strong> · <code>{step.tool}</code>
              {" · "}<small>digest <code>{step.input_digest}</code></small>
            </span>
            <small className="muted">{step.duration_ms} ms</small>
          </div>
          <p>{step.reasoning_summary}</p>
          <p className="muted">Result: {step.result_summary}</p>
          {step.guardrail_decisions.length > 0 && <div className="chips">
            {step.guardrail_decisions.map((item, idx) => (
              <span key={`${item}-${idx}`} className={isWarnGuardrail(item) ? "label warning" : "label"}>{item}</span>
            ))}
          </div>}
        </li>)}
      </ol>
    </details>
  </section>;
}

export function PirViewer({ incidentId }: { incidentId: string }) {
  const [pir, setPir] = useState<PostIncidentReview | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  async function loadPir() {
    setLoading(true);
    setError("");
    try {
      const data = await request<PostIncidentReview>(`/incidents/${encodeURIComponent(incidentId)}/pir`);
      setPir(data);
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "Could not load Post-Incident Review.");
    } finally {
      setLoading(false);
    }
  }

  return <section className="panel collapsible-panel">
    <details onToggle={(event) => {
      if (event.currentTarget.open && !pir && !loading) void loadPir();
    }}>
      <summary className="section-head">
        <h2>Post-Incident Review (PIR)</h2>
        <span className="label">{pir ? `${pir.severity} · ${pir.status.replaceAll("_", " ")}` : "Expand to load"}</span>
      </summary>
      <div className="pir-box">
        <div className="section-head">
          <h3>{pir ? pir.title : "Structured Post-Incident Review"}</h3>
          <button type="button" className="secondary" disabled={loading} onClick={() => void loadPir()}>
            {loading ? "Loading…" : pir ? "Refresh PIR" : "Load PIR"}
          </button>
        </div>
        {error && <p className="notification error" role="alert">{error}</p>}
        {pir && <>
          <p><strong>Root cause ({pir.root_cause.status.replaceAll("_", " ")}):</strong> {pir.root_cause.summary}</p>
          {pir.root_cause.explanation && <p className="muted">{pir.root_cause.explanation}</p>}
          <p>
            <strong>Verification:</strong> {pir.verification_outcome.verified ? "Verified" : "Not verified"}
            {pir.verification_outcome.cause_removed !== null && ` · Cause removed: ${pir.verification_outcome.cause_removed ? "yes" : "no"}`}
            {pir.verification_outcome.symptom_resolved !== null && ` · Symptom resolved: ${pir.verification_outcome.symptom_resolved ? "yes" : "no"}`}
            {pir.verification_outcome.availability !== null && ` · Availability: ${percent(pir.verification_outcome.availability)}`}
            {pir.error_budget_consumed_fraction !== null && ` · Budget consumed: ${percent(pir.error_budget_consumed_fraction)}`}
          </p>
          {pir.actions_taken.length > 0 && <>
            <h3>Actions taken ({pir.actions_taken.length})</h3>
            <ul>{pir.actions_taken.map((act, idx) => <li key={`${act.event_type}-${act.timestamp}-${idx}`}>
              <strong>{(act.event_type ?? "action").replaceAll("_", " ")}</strong>
              {act.actor ? ` · ${act.actor}` : ""}{act.timestamp ? ` · ${time(act.timestamp)}` : ""}
            </li>)}</ul>
          </>}
          {pir.human_checkpoints.length > 0 && <>
            <h3>Human checkpoints ({pir.human_checkpoints.length})</h3>
            <ul>{pir.human_checkpoints.map((cp, idx) => <li key={`${cp.event_type}-${cp.timestamp}-${idx}`}>
              <strong>{(cp.event_type ?? "checkpoint").replaceAll("_", " ")}</strong>
              {cp.actor ? ` · ${cp.actor}` : ""}{cp.timestamp ? ` · ${time(cp.timestamp)}` : ""}
            </li>)}</ul>
          </>}
          {pir.follow_up_items.length > 0 && <>
            <h3>Follow-up items</h3>
            <ul>{pir.follow_up_items.map((item) => <li key={item}>{item}</li>)}</ul>
          </>}
        </>}
      </div>
    </details>
  </section>;
}

export function History({ events }: { events: Event[] }) {
  return <section className="panel history">
    <h2>Incident history</h2>
    <ol>{[...events].reverse().map((event) => <li key={event.sequence}>
      <time dateTime={event.timestamp}>{time(event.timestamp)}</time>
      <strong>{event.event_type.replaceAll("_", " ")}</strong>
      <span>{event.actor}{event.details.receipt_id && ` · ${event.details.receipt_id}`}</span>
    </li>)}</ol>
  </section>;
}
