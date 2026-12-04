import { useState } from "react";
import { count, percent, time } from "../api";
import type { Event, Incident } from "../types";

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
      </div>
    </div>
    {incident.input_guardrail_flags?.length > 0 && <div className="guardrail-alert" role="status">
      <strong>Input guardrail flagged untrusted text</strong>
      <p>{incident.input_guardrail_flags.length} record(s) matched prompt-injection heuristics and were treated strictly as inert data.</p>
    </div>}
    {cause.object_name && <>
      <p className="target">{cause.object_kind} / {cause.object_name}</p>
      <p className="muted">
        {cause.namespace}{cause.file && <> · <code>{cause.file}</code></>}
        {cause.revision && <> · revision <code>{cause.revision}</code></>}
        {cause.cause_type && <> · {cause.cause_type.replaceAll("_", " ")}</>}
      </p>
      {cause.pod_name && <p><strong>Replica health</strong> · <code>{cause.pod_name}</code> ({cause.ready_replicas ?? 0}/{cause.desired_replicas ?? 0} replicas Ready)</p>}
      {cause.caller && cause.callee && <p className="route"><strong>{cause.caller}</strong><span aria-label="calls"> → </span><strong>{cause.callee}</strong></p>}
      {cause.fields && cause.fields.length > 0 && <div className="scroll"><table>
        <thead><tr><th>Observed configuration field</th><th>Before</th><th>After</th></tr></thead>
        <tbody>{cause.fields.map((field) => <tr key={field.path}>
          <td><code title={field.path}>{field.path}</code></td><td>{field.before}</td><td>{field.after}</td>
        </tr>)}</tbody>
      </table></div>}
      {cause.timeline && <p className="muted">{Object.entries(cause.timeline).map(([key, stamp]) =>
        `${key.replace("_at", "")} ${time(stamp)}`).join(" · ")}</p>}
      {cause.mechanism?.queueing && <p>{cause.mechanism.queueing}</p>}
      {cause.mechanism?.rejection && <p>{cause.mechanism.rejection}</p>}
      {cause.ruled_out && cause.ruled_out.length > 0 && <><h3>Ruled-out alternatives</h3><ul>
        {cause.ruled_out.map((alt) => <li key={alt}>{alt}</li>)}
      </ul></>}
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
          onClick={() => onReview({ decision: "confirm", rationale })}>Confirm attribution</button>
        {!editing ? <button type="button" className="secondary" disabled={busy}
          onClick={() => {
            setObjectKind(cause.object_kind ?? "");
            setObjectName(cause.object_name ?? "");
            setFieldPath(cause.fields?.[0]?.path ?? "");
            setEditing(true);
          }}>Correct attribution</button> : <>
          <button type="button" disabled={busy || !actor.trim() || !objectName.trim()}
            onClick={() => {
              onReview({
                decision: "correct", rationale,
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
    <p>{decision.reason}</p>
    {decision.refusing_guard && <p><strong>Refusing guard</strong> <code>{decision.refusing_guard}</code></p>}
    {decision.approval_guards.length > 0 && <p><strong>Approval guards</strong> {decision.approval_guards.join(", ")}</p>}
    {plan && <>
      <dl>
        <dt>Target</dt><dd><code>{plan.target}</code></dd>
        <dt>Idempotency</dt><dd>{plan.idempotency_class}</dd>
        <dt>Reversibility</dt><dd>{plan.reversibility}</dd>
        <dt>Blast radius</dt><dd>One simulated mesh object · outbound {plan.blast_radius.caller} to {plan.blast_radius.callee}
          {Object.keys(plan.blast_radius.routes).map((route) => <span key={route}> · <code>{route}</code></span>)}</dd>
      </dl>
      <ol>{plan.steps.map((step) =>
        <li key={step.level}><strong>{step.level}</strong> · {step.description}</li>)}</ol>
    </>}
    {incident.approval && <p><strong>Approval</strong> · {incident.approval.decision} by {incident.approval.actor}</p>}
    {recovery && <div className="recovery">
      <h3>{recovery.verified ? "Observed recovery" : "Recovery failed"}</h3>
      <p>{percent(recovery.availability)} edge availability across {count(recovery.observed_requests)} requests ·
        field readback {recovery.cause_removed ? "matched" : "did not match"} the approved restoration.</p>
      <p className="muted">{recovery.dataset.dataset_id} · {time(recovery.window_start)} to {time(recovery.window_end)}</p>
      {recovery.verified && !closure && <p><strong>Awaiting human closure.</strong></p>}
    </div>}
    {closure && <p><strong>Closed by {closure.actor}</strong> · {time(closure.at)}</p>}
  </>;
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
