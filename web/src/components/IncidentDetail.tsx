import { count, percent, time } from "../api";
import type { Event, Incident } from "../types";

export function Attribution({ incident }: { incident: Incident }) {
  const cause = incident.attributed_cause;
  return <section className="panel">
    <div className="section-head"><h2>Attribution</h2><span className="label">{cause.status.replaceAll("_", " ")}</span></div>
    {cause.object_name && <>
      <p className="target">{cause.object_kind} / {cause.object_name}</p>
      <p className="muted">{cause.namespace} · <code>{cause.file}</code> · revision <code>{cause.revision}</code></p>
      <p className="route"><strong>{cause.caller}</strong><span aria-label="calls"> → </span><strong>{cause.callee}</strong></p>
      <div className="scroll"><table>
        <thead><tr><th>Observed configuration field</th><th>Before</th><th>After</th></tr></thead>
        <tbody>{cause.fields?.map((field) => <tr key={field.path}>
          <td><code title={field.path}>{field.path}</code></td><td>{field.before}</td><td>{field.after}</td>
        </tr>)}</tbody>
      </table></div>
      {cause.timeline && <p className="muted">{Object.entries(cause.timeline).map(([key, stamp]) =>
        `${key.replace("_at", "")} ${time(stamp)}`).join(" · ")}</p>}
      {cause.mechanism?.queueing && <p>{cause.mechanism.queueing}</p>}
      {cause.mechanism?.rejection && <p>{cause.mechanism.rejection}</p>}
      {cause.ruled_out && cause.ruled_out.length > 0 && <><h3>Ruled-out alternatives</h3><ul>
        {cause.ruled_out.map((alt) => <li key={alt}>{alt}</li>)}
      </ul></>}
    </>}
    {cause.evidence.length > 0 && <ul className="links" aria-label="Supporting evidence">
      {cause.evidence.map((item) => <li key={`${item.kind}/${item.id}`}>
        <a href={`/incidents/${encodeURIComponent(incident.incident_id)}/evidence/${encodeURIComponent(item.kind)}/${encodeURIComponent(item.id)}`}
          target="_blank" rel="noopener noreferrer">{item.kind} · {item.id}</a>
      </li>)}
    </ul>}
    {cause.gaps.length > 0 && <><h3>Evidence gaps</h3><ul>{cause.gaps.map((gap) => <li key={gap}>{gap}</li>)}</ul></>}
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
