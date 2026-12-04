import { count, percent, time } from "../api";
import type { BurnWindow, Incident, Slo } from "../types";

const exclusionNames: Record<string, string> = {
  canary: "Canary", mesh_rejected: "Mesh limiter", retry_attempt: "Retry attempts",
};

function burn(window: BurnWindow) {
  return window.rate === null
    ? `${window.name} · unavailable (${count(window.covered_seconds)}/${count(window.seconds)}s)`
    : `${window.name} · ${window.rate.toFixed(2)}×`;
}

export function SloPanel({ incident, report }: { incident: Incident; report: Slo }) {
  const { sli, budget } = report;
  const severity = report.severity ?? incident.severity;
  const severityReason = report.severity_reason ?? incident.severity_reason;
  const routes = report.impact?.routes ?? incident.impact.routes;
  const impact = report.impact ?? incident.impact;
  const canary = sli.canary_health;
  const shed = sli.rate_limit_shed;
  const page = report.burn.some((tier) => tier.fired && tier.notification === "page");
  return <>
    <section className="stats" aria-label="Traffic and severity">
      <div><h2>Edge availability</h2><strong>{percent(sli.edge.availability)}</strong><p>{percent(sli.objective, 1)} objective</p></div>
      <div><h2>Edge error rate</h2><strong>{percent(sli.edge.error_rate)}</strong><p>{count(sli.edge.errors)} / {count(sli.edge.count)} eligible requests</p></div>
      <div><h2>Raw error rate</h2><strong>{percent(sli.raw.error_rate)}</strong><p>{count(sli.raw.errors)} / {count(sli.raw.count)} observed attempts</p></div>
      <div><h2>Impact severity</h2><strong>{severity}</strong><p>{severityReason}</p></div>
    </section>
    {((canary && canary.count > 0) || (shed && shed.count > 0) || impact.retry_attempts > 0) &&
      <section className="metric-callouts" aria-label="Corrected §17 isolation metrics">
        {canary && canary.count > 0 && <div>
          <h3>Canary health (separate from steady-state SLO)</h3>
          <p><strong>{percent(canary.error_rate)} error rate</strong> · {count(canary.errors)} / {count(canary.count)} canary requests</p>
        </div>}
        {shed && shed.count > 0 && <div>
          <h3>Local rate-limiter shed</h3>
          <p><strong>{percent(shed.share)} of traffic shed</strong> · {count(shed.count)} HTTP 429 (RL) responses</p>
        </div>}
        {impact.retry_attempts > 0 && <div>
          <h3>Retry amplification</h3>
          <p><strong>{impact.load_amplification_factor?.toFixed(2) ?? "—"}× load amplification</strong> · {count(impact.retry_attempts)} retry attempts
            {impact.attempts_per_failed_request ? ` · ${impact.attempts_per_failed_request.toFixed(2)} attempts / failed request` : ""}</p>
        </div>}
      </section>}
    <div className="pair">
      <section className="panel">
        <h2>Edge indicator</h2>
        <p className="muted">{sli.service} · {sli.window} · {time(sli.window_start)} to {time(sli.window_end)}</p>
        <p>{count(sli.unique_excluded)} distinct attempts excluded. Rules may overlap.</p>
        <div className="scroll"><table>
          <thead><tr><th>Rule</th><th>Attempts</th><th>Errors</th><th>Edge availability without rule</th><th>Change</th></tr></thead>
          <tbody>{Object.entries(sli.exclusions).map(([rule, item]) => <tr key={rule}>
            <td>{exclusionNames[rule] ?? rule}</td><td>{count(item.count)}</td><td>{count(item.errors)}</td>
            <td>{percent(item.without_rule.availability, 3)}</td>
            <td>{item.availability_delta_without_rule === null ? "Unavailable" :
              `${(item.availability_delta_without_rule * 100).toFixed(3)} pp`}</td>
          </tr>)}</tbody>
        </table></div>
        <p className="muted">Metric cross-check {sli.metric_edge ? percent(sli.metric_edge.error_rate) : "unavailable"}</p>
        {Object.entries(routes).map(([route, failures]) =>
          <p key={route}><code>{route}</code> · {count(failures)} failed edge requests</p>)}
      </section>
      <section className="panel">
        <div className="section-head"><h2>Burn rate</h2><span className={page ? "label warning" : "label"}>{page ? "Page fired" : "No page"}</span></div>
        <p className="muted">The long and short window must both meet the tier threshold.</p>
        <div className="scroll"><table>
          <thead><tr><th>Tier</th><th>Long</th><th>Short</th><th>Threshold</th><th>AND result</th></tr></thead>
          <tbody>{report.burn.map((tier) => <tr key={tier.name}>
            <td>{tier.name}<br /><small>{tier.notification}</small></td><td>{burn(tier.long)}</td>
            <td>{burn(tier.short)}</td><td>{tier.threshold}×</td>
            <td>{tier.fired ? "Fired" : tier.long.rate === null || tier.short.rate === null ? "Insufficient data" : "Quiet"}</td>
          </tr>)}</tbody>
        </table></div>
        <h3>Projected {budget.days}-day error budget</h3>
        <p>{percent(budget.observed_consumed_fraction)} consumed by observed failures · {count(budget.remaining_after_observed_failures)}
          {" / "}{count(budget.projected_failed_requests_allowed)} failures remaining.</p>
        <p className="muted">Projection uses {count(budget.assumed_requests_per_second)} requests/second and the configured objective.</p>
      </section>
    </div>
  </>;
}
