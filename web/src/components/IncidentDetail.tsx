import { useEffect, useRef, useState } from "react";
import { count, percent, time } from "../api";
import { canVerifyRecovery } from "../types";
import type { Event, Incident, PostIncidentReview, TrajectoryStep } from "../types";
import {
  AlertTriangleIcon,
  ArrowRightIcon,
  ArrowUpIcon,
  CheckIcon,
  ChevronRightIcon,
  ClockIcon,
  ExternalLinkIcon,
  GitIcon,
  InfoCircleIcon,
  MetricIcon,
  ShieldIcon,
  TraceIcon,
} from "./Icons";

export type AttributionReviewPayload = {
  decision: "confirm" | "correct";
  rationale: string;
  object_kind?: string;
  object_name?: string;
  field?: string;
};

export const DEFAULT_RECOVERY_LADDER = [
  "retry with backoff",
  "refresh",
  "circuit-break",
  "fall back",
  "roll back",
  "quarantine",
  "escalate to a human",
];

export type EvidenceSignal = {
  id: string;
  kind: "git" | "metrics" | "traces";
  badge: string;
  shortTime: string;
  title: string;
  subtitle: string;
  detailSource: string;
  detailTitle: string;
  detailCopy: string;
  detailCode: string;
  chartAt: number;
  chartNote: string;
};

function shortClock(iso: string | undefined): string {
  if (!iso) return "--:--";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "--:--";
  return new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Dhaka",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(d);
}

export function buildEvidenceSignals(incident: Incident): EvidenceSignal[] {
  const cause = incident.attributed_cause;
  const timeline = cause.timeline ?? {};
  const firstStamp = timeline.committed_at ?? timeline.merged_at ?? timeline.synced_at ?? incident.sli.window_start;
  const windowClock = shortClock(incident.sli.window_start);
  const firstClock = shortClock(firstStamp);
  const firstField = cause.fields?.[0];
  const hasFieldValues = Boolean(firstField && (firstField.before != null || firstField.after != null));
  const targetLabel = [cause.object_kind, cause.object_name].filter(Boolean).join(" / ") || incident.sli.service;
  const routeKeys = Object.keys(incident.impact.routes);
  const topRoute = routeKeys[0] ?? "/v1/payments/charge";

  const signal1: EvidenceSignal = {
    id: "change",
    kind: "git",
    badge: cause.change_source ? cause.change_source.replaceAll("_", " ") : "Config",
    shortTime: firstClock,
    title: firstField ? "Configuration field changed" : cause.object_name ? `${cause.object_kind ?? "Target"} event recorded` : "Telemetry window opened",
    subtitle: targetLabel,
    detailSource: cause.change_source ? `Change · ${cause.change_source}` : "Configuration change",
    detailTitle: firstField
      ? `${firstField.path.split(".").slice(-1)[0]} modified`
      : cause.object_name
        ? `Observed change on ${targetLabel}`
        : "Change correlation checked",
    detailCopy: hasFieldValues && firstField
      ? `Observed ${firstField.path} changed from ${firstField.before} to ${firstField.after} on ${targetLabel}${cause.revision ? ` (revision ${cause.revision})` : ""}.`
      : firstField
        ? `Observed ${firstField.path} recorded on ${targetLabel}.`
        : incident.reasoning?.proposal.summary ?? incident.severity_reason,
    detailCode: hasFieldValues && firstField
      ? `${firstField.path}: ${firstField.before} → ${firstField.after}`
      : firstField
        ? `${firstField.path}`
        : cause.revision
          ? `${targetLabel} @ ${cause.revision}`
          : `${incident.sli.service} · ${incident.sli.window}`,
    chartAt: 0.14,
    chartNote: hasFieldValues && firstField
      ? `${firstClock} · ${firstField.path.split(".").slice(-1)[0]} changed from ${firstField.before} to ${firstField.after}`
      : `${firstClock} · ${targetLabel} correlation anchor`,
  };

  const signal2: EvidenceSignal = {
    id: "metrics",
    kind: "metrics",
    badge: "Metrics",
    shortTime: windowClock,
    title: cause.mechanism?.queueing
      ? "Upstream pool saturation detected"
      : incident.sli.latency?.fired
        ? "Tail latency p99 breached"
        : "Edge SLI impact detected",
    subtitle: cause.callee ? `${cause.callee} upstream` : incident.sli.service,
    detailSource: "Mesh & edge metrics",
    detailTitle: cause.mechanism?.queueing
      ? "Queueing & overflow pressure spiked"
      : `Edge availability at ${percent(incident.sli.edge.availability)}`,
    detailCopy: cause.mechanism?.queueing
      ?? `${count(incident.sli.edge.errors)} failed eligible requests out of ${count(incident.sli.edge.count)} across ${incident.sli.window} (${percent(incident.sli.edge.error_rate)} error rate).`,
    detailCode: `edge_error_rate = ${percent(incident.sli.edge.error_rate)} · raw = ${percent(incident.sli.raw.error_rate)}`,
    chartAt: 0.50,
    chartNote: `${windowClock} · ${incident.sli.service} edge error rate reached ${percent(incident.sli.edge.error_rate)}`,
  };

  const signal3: EvidenceSignal = {
    id: "traces",
    kind: "traces",
    badge: "Traces",
    shortTime: windowClock,
    title: cause.mechanism?.rejection
      ? "Client-side 503 rejections logged"
      : cause.probes_healthy
        ? "Gray failure · probes stayed healthy"
        : "Correlated failure traces",
    subtitle: cause.caller && cause.callee ? `${cause.caller} → ${cause.callee}` : topRoute,
    detailSource: "Distributed traces & logs",
    detailTitle: cause.caller && cause.callee
      ? `Errors surfaced on ${cause.caller} → ${cause.callee}`
      : `Impact observed on ${topRoute}`,
    detailCopy: cause.mechanism?.rejection
      ?? incident.reasoning?.proposal.operator_explanation
      ?? `${count(incident.impact.failed_edge_requests)} failed edge requests recorded with ${cause.evidence.length} cited evidence records.`,
    detailCode: cause.evidence[0]
      ? `${cause.evidence[0].kind}:${cause.evidence[0].id} · ${topRoute}`
      : `route=${topRoute} · failed=${count(incident.impact.failed_edge_requests)}`,
    chartAt: 0.62,
    chartNote: cause.caller && cause.callee
      ? `${windowClock} · ${cause.caller} → ${cause.callee} recorded ${count(incident.impact.failed_edge_requests)} failures`
      : `${windowClock} · ${count(incident.impact.failed_edge_requests)} failed edge requests on ${topRoute}`,
  };

  return [signal1, signal2, signal3];
}

export function EvidenceTimeline({
  signals,
  activeIndex,
  onSelect,
}: {
  signals: EvidenceSignal[];
  activeIndex: number;
  onSelect: (index: number) => void;
}) {
  const selected = signals[activeIndex] ?? signals[0];
  return <section id="timeline" className="runbook-section" aria-labelledby="timeline-heading">
    <div className="section-head">
      <div>
        <h2 id="timeline-heading">Evidence timeline</h2>
        <p>Follow the change and telemetry signals through the payment service mesh.</p>
      </div>
      <span className="mono muted">{signals.length} correlated signals</span>
    </div>
    <div className="telemetry">
      <div className="panel timeline" aria-label="Evidence signals">
        {signals.map((sig, idx) => (
          <button
            key={sig.id}
            type="button"
            className="event"
            aria-pressed={idx === activeIndex}
            onClick={() => onSelect(idx)}
          >
            <time className="mono muted">{sig.shortTime}</time>
            <span className="event-dot" />
            <span>
              <span className="event-title">{sig.title}</span>
              <small>{sig.subtitle}</small>
            </span>
            <span className="tag quiet">{sig.badge}</span>
          </button>
        ))}
      </div>
      <div className="panel event-detail">
        <span className="tag">{selected.detailSource}</span>
        <h3>{selected.detailTitle}</h3>
        <p>{selected.detailCopy}</p>
        <div className="readout mono">{selected.detailCode}</div>
        <a href="#impact" className="text-link">
          <span>Show on service impact</span>
          <ArrowUpIcon size={15} />
        </a>
      </div>
    </div>
  </section>;
}

export function AttributionSection({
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
  const observeOnly = cause.cause_type === "observe_only";

  const rawCauseType = cause.cause_type ? cause.cause_type.replaceAll("_", " ") : "Root cause";
  const titledCauseType = rawCauseType.charAt(0).toUpperCase() + rawCauseType.slice(1);
  const headline = cause.object_name
    ? `${titledCauseType} at ${cause.object_name}`
    : cause.status === "NEEDS_REVIEW"
      ? "Evidence ambiguous — human attribution review required"
      : "No single upstream fault attributed";

  return <section id="attribution" className="runbook-section" aria-labelledby="attribution-heading">
    <div className="section-head">
      <div>
        <h2 id="attribution-heading">AI attribution</h2>
        <p>Trace customer-facing errors to the verified upstream bottleneck or abstain when evidence is incomplete.</p>
      </div>
      <div className="inline" style={{ flexWrap: "wrap" }}>
        <span className={cause.status === "NEEDS_REVIEW" ? "tag wait" : "tag"}>
          {cause.status.replaceAll("_", " ")}
        </span>
        <span className={incident.review_status === "CORRECTED" ? "tag wait" : incident.review_status === "CONFIRMED" ? "tag" : "tag quiet"}>
          Review · {incident.review_status}
        </span>
        {cause.mesh_exonerated && <span className="tag">Mesh exonerated</span>}
        {Boolean(cause.collapsed_alerts && cause.collapsed_alerts > 0) && (
          <span className="tag wait">Alert storm · {cause.collapsed_alerts} → 1</span>
        )}
      </div>
    </div>

    {incident.input_guardrail_flags?.length > 0 && <div className="guard-alert severe" role="status">
      <AlertTriangleIcon size={16} />
      <div>
        <strong>Input guardrail flagged untrusted text</strong>
        <p>{incident.input_guardrail_flags.length} record(s) matched prompt-injection heuristics and were treated strictly as inert data.</p>
      </div>
    </div>}

    {(observeOnly || cause.operator_question) && <div className="guard-alert" role="status">
      <InfoCircleIcon size={16} />
      <div>
        <strong>{observeOnly ? "Replay saved in L0 · Observe only" : "Operator question"}</strong>
        <p>{observeOnly
          ? "An LLM proposal requires a fresh replay at effective autonomy L1 or higher. This replay retains its saved L0 result."
          : cause.operator_question}</p>
      </div>
    </div>}

    <div className="callout">
      <div>
        <h3>{headline}</h3>
        <p>
          {reasoning?.proposal.summary ?? incident.severity_reason}
          {cause.namespace && <> · namespace <code>{cause.namespace}</code></>}
          {cause.file && <> · <code>{cause.file}</code></>}
          {cause.revision && <> · rev <code>{cause.revision}</code></>}
        </p>
        {cause.sources_searched && cause.sources_searched.length > 0 && <div className="review-controls" style={{ marginTop: 10 }}>
          <span className="muted" style={{ fontSize: 12 }}>Sources searched:</span>
          {cause.sources_searched.map((src) => <span key={src} className="tag quiet">{src}</span>)}
        </div>}
      </div>
      <div className="route" aria-label="Service attribution topology">
        <div className="node">
          <strong className="mono">{cause.caller ?? incident.sli.service}</strong>
          <small>Customer-facing errors</small>
        </div>
        <ArrowRightIcon size={18} />
        <div className="node cause">
          <strong className="mono">{cause.callee ?? cause.object_name ?? "Needs review"}</strong>
          <small>{cause.object_kind ?? (cause.mesh_exonerated ? "External dependency" : "Attributed target")}</small>
        </div>
      </div>
    </div>

    <div className="pair" style={{ marginBottom: 14 }}>
      <div className="panel">
        <h3>Observed evidence &amp; mechanism</h3>
        {Boolean(cause.collapsed_alerts && cause.collapsed_alerts > 0) && <p style={{ marginTop: 8, fontSize: 13.5 }}>
          <strong>Alert storm collapsed</strong> · {count(cause.collapsed_alerts!)} alerting services collapsed onto 1 root upstream
          {cause.affected_services?.length ? <> (<span className="muted">{cause.affected_services.join(", ")}</span>)</> : null}
        </p>}
        {cause.pod_name && (cause.ready_replicas !== undefined || cause.desired_replicas !== undefined) && (
          <p style={{ marginTop: 8, fontSize: 13.5 }}><strong>Replica health</strong> · <code>{cause.pod_name}</code> ({cause.ready_replicas ?? 0}/{cause.desired_replicas ?? 0} replicas Ready)</p>
        )}
        {cause.probes_healthy && <p style={{ marginTop: 8, fontSize: 13.5 }}>
          <strong>Gray failure</strong> · Readiness probes stayed healthy while tail latency breached
          {cause.breaching_routes?.length ? <> on {cause.breaching_routes.map((route, i) => (
            <span key={route}>{i > 0 && ", "}<code>{route}</code></span>
          ))}</> : null}.
        </p>}
        {cause.fields && cause.fields.length > 0 && <div className="scroll"><table className="ledger-table">
          <thead><tr><th>Observed configuration field</th><th>Before</th><th>After</th></tr></thead>
          <tbody>{cause.fields.map((field, idx) => <tr key={`${field.path}-${idx}`}>
            <td><code title={field.path}>{field.path}</code></td>
            <td><span className="diff-before">{field.before ?? "—"}</span></td>
            <td><span className="diff-after">{field.after ?? "—"}</span></td>
          </tr>)}</tbody>
        </table></div>}
        {cause.timeline && Object.keys(cause.timeline).length > 0 && <p className="muted mono" style={{ marginTop: 8 }}>
          {Object.entries(cause.timeline).map(([key, stamp]) => `${key.replace("_at", "")} ${time(stamp)}`).join(" · ")}
        </p>}
        {cause.mechanism?.queueing && <p style={{ marginTop: 8, fontSize: 13.5 }}>{cause.mechanism.queueing}</p>}
        {cause.mechanism?.rejection && <p style={{ marginTop: 6, fontSize: 13.5 }}>{cause.mechanism.rejection}</p>}
        {cause.evidence.length > 0 && <>
          <p className="muted" style={{ marginTop: 12, fontSize: 12, fontWeight: 700 }}>Supporting evidence records</p>
          <ul className="evidence-links" aria-label="Supporting evidence">
            {cause.evidence.map((item) => <li key={`${item.kind}/${item.id}`}>
              <a href={`/incidents/${encodeURIComponent(incident.incident_id)}/evidence/${encodeURIComponent(item.kind)}/${encodeURIComponent(item.id)}`}
                target="_blank" rel="noopener noreferrer">
                <span>{item.kind} · {item.id}</span>
                <ExternalLinkIcon size={12} />
              </a>
            </li>)}
          </ul>
        </>}
      </div>

      <div className="reasoning-card">
        {reasoning ? <>
          <div className="panel-head">
            <h3>AI reasoning proposal</h3>
            <span className={fallback ? "tag wait" : "tag"}>{reasoning.mode} · {reasoning.provider}</span>
          </div>
          <p><strong>{reasoning.proposal.summary}</strong></p>
          <p>{reasoning.proposal.operator_explanation}</p>
          {reasoning.fallback_reason && <p className="muted">Fallback reason: <code>{reasoning.fallback_reason}</code></p>}
          {reasoning.guardrail_violations.length > 0 && <p className="muted">
            Blocked violations: {reasoning.guardrail_violations.map((v, idx) => <code key={`${v}-${idx}`}>{v}</code>)}
          </p>}
          {reasoning.applied_corrections > 0 && <p className="muted">
            Prior operator corrections loaded: {reasoning.applied_corrections}
          </p>}
        </> : <>
          <h3>AI reasoning proposal</h3>
          <p className="muted">{observeOnly
            ? "Model call skipped at L0 (observe only)."
            : "Deterministic evidence correlation completed without a separate LLM proposal."}</p>
        </>}
      </div>
    </div>

    {cause.candidates && cause.candidates.length > 0 && <div className="panel" style={{ marginBottom: 14 }}>
      <div className="panel-head">
        <h3>Ranked attribution candidates</h3>
        {cause.discriminator && <span className="muted" style={{ fontSize: 12.5 }}>Discriminator: {cause.discriminator}</span>}
      </div>
      <div className="scroll"><table className="ledger-table">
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
            <td><span className={cand.mechanism_match ? "tag" : "tag quiet"}>{cand.mechanism_match ? "Match" : "Ruled out"}</span></td>
            <td>{actors || "—"}</td>
            <td>{cand.reason ?? "—"}</td>
          </tr>;
        })}</tbody>
      </table></div>
    </div>}

    {cause.ruled_out && cause.ruled_out.length > 0 && <details className="accordion">
      <summary>
        <span>Ruled-out alternatives ({cause.ruled_out.length})</span>
        <ChevronRightIcon size={16} className="ico chevron" />
      </summary>
      <div className="accordion-body">
        <ul>{cause.ruled_out.map((alt, idx) => <li key={`${alt}-${idx}`}>{alt}</li>)}</ul>
      </div>
    </details>}

    {cause.gaps.length > 0 && <details className="accordion">
      <summary>
        <span>Evidence gaps ({cause.gaps.length})</span>
        <ChevronRightIcon size={16} className="ico chevron" />
      </summary>
      <div className="accordion-body">
        <ul>{cause.gaps.map((gap, idx) => <li key={`${gap}-${idx}`}>{gap}</li>)}</ul>
      </div>
    </details>}

    <div className="review-controls">
      <button type="button" className="control compact" disabled={busy || !actor.trim()}
        onClick={() => onReview({
          decision: "confirm",
          rationale: rationale.trim() || "Confirmed attribution against cited evidence",
        })}>Confirm attribution</button>
      <button type="button" className="control compact" disabled={busy} aria-expanded={editing}
        onClick={() => {
          if (!editing) {
            setObjectKind(cause.object_kind ?? "");
            setObjectName(cause.object_name ?? "");
            setFieldPath(cause.fields?.[0]?.path ?? "");
          }
          setEditing((open) => !open);
        }}>{editing ? "Hide correction form" : "Correct attribution"}</button>
      <span className="muted" style={{ fontSize: 12.5 }}>
        {!actor.trim() ? "Enter an operator name in Operator decision or below to record review." : `Review status: ${incident.review_status}`}
      </span>
    </div>

    {editing && <form className="review-grid" onSubmit={(e) => {
      e.preventDefault();
      if (busy || !actor.trim() || !objectName.trim() || !rationale.trim()) return;
      onReview({
        decision: "correct",
        rationale: rationale.trim(),
        object_kind: objectKind.trim() || undefined,
        object_name: objectName.trim() || undefined,
        field: fieldPath.trim() || undefined,
      });
      setEditing(false);
    }}>
      <label>Reviewer name<input value={actor} onChange={(e) => onActorChange(e.target.value)} placeholder="e.g. arijit.sre" maxLength={128} required /></label>
      <label>Rationale<input value={rationale} onChange={(e) => setRationale(e.target.value)} placeholder="Why this cause is correct" maxLength={240} required /></label>
      <label>Corrected kind<input value={objectKind} onChange={(e) => setObjectKind(e.target.value)} placeholder="DestinationRule / Rollout" /></label>
      <label>Corrected target<input value={objectName} onChange={(e) => setObjectName(e.target.value)} placeholder="ledger-service" required /></label>
      <label>Corrected field<input value={fieldPath} onChange={(e) => setFieldPath(e.target.value)} placeholder="Optional field path" /></label>
      <div className="inline" style={{ alignItems: "flex-end" }}>
        <button type="submit" className="control primary compact" disabled={busy || !actor.trim() || !objectName.trim() || !rationale.trim()}>
          Save correction
        </button>
        <button type="button" className="control compact" onClick={() => setEditing(false)}>Cancel</button>
      </div>
    </form>}
  </section>;
}

export function RecoverySection({
  incident,
  actor,
  busy,
  onVerify,
  onClose,
  onReopen,
}: {
  incident: Incident;
  actor: string;
  busy: boolean;
  onVerify: () => void;
  onClose: () => void;
  onReopen: () => void;
}) {
  const recovery = incident.recovery;
  const closure = incident.status === "RESOLVED" ? incident.closure : null;
  const needsVerification = canVerifyRecovery(incident);
  const verified = Boolean(recovery?.verified && !needsVerification);
  const statusCardClass = recovery
    ? recovery.metastable_storm || !verified
      ? "panel recovery-status warning"
      : "panel recovery-status verified"
    : "panel recovery-status";

  const statusTitle = closure
    ? "Incident closed"
    : recovery
      ? verified
        ? "Observed recovery verified"
        : recovery.pending
          ? "Waiting for recovery evidence"
          : recovery.metastable_storm
          ? "Metastable storm · Recovery failed"
          : "Recovery failed"
      : incident.status === "VERIFYING"
        ? "Ready to verify"
        : "Pending remediation";

  const statusCopy = closure
    ? `Closed by ${closure.actor} at ${time(closure.at)}.`
    : recovery
      ? `${percent(recovery.availability)} edge availability across ${count(recovery.observed_requests)} post-action requests (${recovery.dataset.dataset_id}).`
      : incident.status === "VERIFYING"
        ? "Remediation action has completed. Run observed recovery verification against post-action telemetry."
        : "Verification becomes available after an approved remediation action runs.";

  return <section id="recovery" className="runbook-section" aria-labelledby="recovery-heading">
    <div className="section-head">
      <div>
        <h2 id="recovery-heading">Recovery verification</h2>
        <p>Verify field readback, post-action SLI recovery, and hold duration before human closure.</p>
      </div>
      {recovery && <span className={verified ? "tag" : "tag severe"}>{verified ? "Verified" : recovery.pending ? "Pending" : "Failed"}</span>}
    </div>
    <div className="recovery-grid">
      <div className={statusCardClass}>
        <div className="inline">
          {verified ? <CheckIcon size={18} /> : <ClockIcon size={18} />}
          <h3>{statusTitle}</h3>
        </div>
        <p>{statusCopy}</p>
        {recovery?.metastable_storm && <div className="guard-alert severe" role="status">
          <AlertTriangleIcon size={16} />
          <div>
            <strong>Metastable storm · Held load-shedding step</strong>
            <p>
              {recovery.recommended_action
                ? <><code>{recovery.recommended_action.level}</code>{recovery.recommended_action.held ? " (held)" : ""} · {recovery.recommended_action.description}</>
                : "Cause removed but retry storm persists; hold temporary load-shedding rather than looping rollback."}
            </p>
          </div>
        </div>}
        <div className="decision-actions">
          {needsVerification && (
            <button type="button" className="control primary" disabled={busy || !actor.trim()} onClick={onVerify}>
              Verify observed recovery
            </button>
          )}
          {incident.status === "VERIFYING" && verified && (
            <button type="button" className="control primary" disabled={busy || !actor.trim()} onClick={onClose}>
              Close incident
            </button>
          )}
          {incident.status === "RESOLVED" && (
            <button type="button" className="control" disabled={busy} onClick={onReopen}>
              Reopen incident
            </button>
          )}
        </div>
        {(needsVerification || incident.status === "VERIFYING") && !actor.trim() && (
          <p className="operator-note">Enter an operator name in the Operator decision card above to sign verification or closure.</p>
        )}
      </div>

      <div className="panel">
        <h3>Verification criteria</h3>
        <ul className="criteria">
          <li>
            <GitIcon size={15} />
            <span>Cause removed (field readback matched)</span>
            <span className={`mono ${recovery ? (recovery.cause_removed ? "passed" : "failed") : ""}`}>
              {recovery ? (recovery.cause_removed ? "Passed" : "Failed") : "Pending"}
            </span>
          </li>
          <li>
            <MetricIcon size={15} />
            <span>Edge &amp; SLI symptom resolved</span>
            <span className={`mono ${recovery ? (recovery.symptom_resolved ? "passed" : "failed") : ""}`}>
              {recovery ? (recovery.symptom_resolved ? "Passed" : "Failed") : "Pending"}
            </span>
          </li>
          <li>
            <TraceIcon size={15} />
            <span>Verification hold window</span>
            <span className={`mono ${recovery?.hold_elapsed_seconds !== undefined ? (recovery.hold_satisfied ? "passed" : "failed") : ""}`}>
              {recovery?.hold_elapsed_seconds !== undefined
                ? `${Math.round(recovery.hold_elapsed_seconds)}s (${recovery.hold_satisfied ? "Satisfied" : "Short"})`
                : "Pending"}
            </span>
          </li>
          <li>
            <ShieldIcon size={15} />
            <span>Operator closes incident</span>
            <span className={`mono ${closure ? "passed" : ""}`}>
              {closure ? `Closed (${closure.actor})` : "Pending"}
            </span>
          </li>
        </ul>
      </div>
    </div>
  </section>;
}

const isWarnGuardrail = (tag: string) =>
  tag.includes("LOOP") || tag.includes("INJECTION") || tag.includes("UNKNOWN") || tag.includes("EXCEEDED");

export function AuditSection({
  incidentId,
  events,
  trajectory,
}: {
  incidentId: string;
  events: Event[];
  trajectory: TrajectoryStep[];
}) {
  const [pir, setPir] = useState<PostIncidentReview | null>(null);
  const [loadingPir, setLoadingPir] = useState(false);
  const [pirError, setPirError] = useState("");
  const pirDetailsRef = useRef<HTMLDetailsElement | null>(null);
  const pirAbortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    setPir(null);
    return () => {
      pirAbortRef.current?.abort();
    };
  }, [incidentId, events.length]);

  async function loadPir() {
    pirAbortRef.current?.abort();
    const controller = new AbortController();
    pirAbortRef.current = controller;
    setLoadingPir(true);
    setPirError("");
    try {
      const response = await fetch(`/incidents/${encodeURIComponent(incidentId)}/pir`, {
        signal: controller.signal,
      });
      if (!response.ok) throw new Error(`Request failed (${response.status})`);
      const data = (await response.json()) as PostIncidentReview;
      if (pirAbortRef.current === controller) setPir(data);
    } catch (problem) {
      if (problem instanceof DOMException && problem.name === "AbortError") return;
      if (pirAbortRef.current === controller) {
        setPirError(problem instanceof Error ? problem.message : "Could not load Post-Incident Review.");
      }
    } finally {
      if (pirAbortRef.current === controller) setLoadingPir(false);
    }
  }

  return <section id="audit" className="runbook-section" aria-labelledby="audit-heading">
    <div className="section-head">
      <div>
        <h2 id="audit-heading">Audit log</h2>
        <p>Immutable SQLite event history, operator decisions, agent trajectory, and Post-Incident Review.</p>
      </div>
      <span className="mono muted">{events.length} event{events.length === 1 ? "" : "s"}</span>
    </div>

    <div className="scroll">
      <table className="ledger-table">
        <thead><tr><th scope="col">Time</th><th scope="col">Event</th><th scope="col">Actor &amp; receipt</th></tr></thead>
        <tbody>
          {[...events].reverse().map((event) => (
            <tr key={event.sequence}>
              <td className="mono muted" style={{ whiteSpace: "nowrap" }}>{time(event.timestamp)}</td>
              <td><strong>{event.event_type.replaceAll("_", " ")}</strong></td>
              <td>{event.actor}{event.details.receipt_id && <> · <code>{event.details.receipt_id}</code></>}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>

    {trajectory.length > 0 && <details className="accordion">
      <summary>
        <span>Agent trajectory ({trajectory.length} step{trajectory.length === 1 ? "" : "s"})</span>
        <ChevronRightIcon size={16} className="ico chevron" />
      </summary>
      <div className="accordion-body">
        <ol className="trajectory-list">
          {trajectory.map((step) => <li key={`${step.step_number}-${step.input_digest}`}>
            <div className="panel-head">
              <span>
                <strong>#{step.step_number} {step.role}</strong> · <code>{step.tool}</code>{" "}
                <small className="muted">digest <code>{step.input_digest}</code></small>
              </span>
              <span className="tag quiet">{step.duration_ms} ms</span>
            </div>
            <p>{step.reasoning_summary}</p>
            <p className="muted">Result: {step.result_summary}</p>
            {step.guardrail_decisions.length > 0 && <div className="review-controls" style={{ marginTop: 6 }}>
              {step.guardrail_decisions.map((item, idx) => (
                <span key={`${item}-${idx}`} className={isWarnGuardrail(item) ? "tag severe" : "tag quiet"}>{item}</span>
              ))}
            </div>}
          </li>)}
        </ol>
      </div>
    </details>}

    <details ref={pirDetailsRef} className="accordion" onToggle={(event) => {
      if (event.currentTarget.open && !pir && !loadingPir) void loadPir();
    }}>
      <summary>
        <span>Post-incident review (PIR)</span>
        <span className="inline">
          <span className="tag quiet">{pir ? `${pir.severity} · ${pir.status.replaceAll("_", " ")}` : "Expand to load"}</span>
          <ChevronRightIcon size={16} className="ico chevron" />
        </span>
      </summary>
      <div className="accordion-body">
        <div className="panel">
          <div className="panel-head" style={{ marginBottom: 10 }}>
            <h3>{pir ? pir.title : "Structured Post-Incident Review"}</h3>
            <button type="button" className="control compact" disabled={loadingPir} onClick={() => void loadPir()}>
              {loadingPir ? "Loading…" : pir ? "Refresh PIR" : "Load PIR"}
            </button>
          </div>
          {pirError && <p className="guard-alert severe" role="alert">{pirError}</p>}
          {loadingPir && !pir && <div className="skeleton-stack">
            <div className="skeleton-row" />
            <div className="skeleton-row" />
          </div>}
          {pir && <>
            <p style={{ color: "var(--ink)" }}><strong>Root cause ({pir.root_cause.status.replaceAll("_", " ")}):</strong> {pir.root_cause.summary}</p>
            {pir.root_cause.explanation && <p style={{ marginTop: 6 }}>{pir.root_cause.explanation}</p>}
            <p style={{ marginTop: 8, color: "var(--ink)" }}>
              <strong>Verification:</strong> {pir.verification_outcome.verified ? "Verified" : "Not verified"}
              {pir.verification_outcome.cause_removed !== null && ` · Cause removed: ${pir.verification_outcome.cause_removed ? "yes" : "no"}`}
              {pir.verification_outcome.symptom_resolved !== null && ` · Symptom resolved: ${pir.verification_outcome.symptom_resolved ? "yes" : "no"}`}
              {pir.verification_outcome.availability !== null && ` · Availability: ${percent(pir.verification_outcome.availability)}`}
              {pir.error_budget_consumed_fraction !== null && ` · Budget consumed: ${percent(pir.error_budget_consumed_fraction)}`}
            </p>
            {pir.actions_taken.length > 0 && <>
              <p style={{ marginTop: 12, fontWeight: 700, color: "var(--ink)" }}>Actions taken ({pir.actions_taken.length})</p>
              <ul>{pir.actions_taken.map((act, idx) => <li key={`${act.event_type}-${act.timestamp}-${idx}`}>
                <strong>{(act.event_type ?? "action").replaceAll("_", " ")}</strong>
                {act.actor ? ` · ${act.actor}` : ""}{act.timestamp ? ` · ${time(act.timestamp)}` : ""}
              </li>)}</ul>
            </>}
            {pir.human_checkpoints.length > 0 && <>
              <p style={{ marginTop: 12, fontWeight: 700, color: "var(--ink)" }}>Human checkpoints ({pir.human_checkpoints.length})</p>
              <ul>{pir.human_checkpoints.map((cp, idx) => <li key={`${cp.event_type}-${cp.timestamp}-${idx}`}>
                <strong>{(cp.event_type ?? "checkpoint").replaceAll("_", " ")}</strong>
                {cp.actor ? ` · ${cp.actor}` : ""}{cp.timestamp ? ` · ${time(cp.timestamp)}` : ""}
              </li>)}</ul>
            </>}
            {pir.follow_up_items.length > 0 && <>
              <p style={{ marginTop: 12, fontWeight: 700, color: "var(--ink)" }}>Follow-up items</p>
              <ul>{pir.follow_up_items.map((item) => <li key={item}>{item}</li>)}</ul>
            </>}
          </>}
        </div>
      </div>
    </details>
  </section>;
}
