import { count, percent, time } from "../api";
import type { BurnWindow, Incident, Slo } from "../types";
import { AlertTriangleIcon, InfoCircleIcon } from "./Icons";

const exclusionNames: Record<string, string> = {
  canary: "Canary",
  mesh_rejected: "Mesh limiter",
  retry_attempt: "Retry attempts",
};

function burn(window: BurnWindow) {
  return window.rate === null
    ? `${window.name} · unavailable (${count(window.covered_seconds)}/${count(window.seconds)}s)`
    : `${window.name} · ${window.rate.toFixed(2)}×`;
}

export function severityTone(severity: string): "sev-critical" | "sev-warn" | "sev-ok" {
  const normalized = severity.toUpperCase().replaceAll("-", "").replaceAll(" ", "");
  if (normalized.includes("SEV1") || normalized.includes("CRITICAL") || normalized.includes("P0")) return "sev-critical";
  if (normalized.includes("SEV2") || normalized.includes("HIGH") || normalized.includes("WARN")) return "sev-warn";
  return "sev-ok";
}

export function SloPanel({
  incident,
  report,
  objective,
  onObjectiveChange,
  recomputed,
  onRecompute,
  onResetRecompute,
  busy,
}: {
  incident: Incident;
  report: Slo;
  objective: string;
  onObjectiveChange: (value: string) => void;
  recomputed: Slo | null;
  onRecompute: () => void;
  onResetRecompute: () => void;
  busy: boolean;
}) {
  const { sli, budget } = report;
  const severity = report.severity ?? incident.severity;
  const severityReason = report.severity_reason ?? incident.severity_reason;
  const routes = report.impact?.routes ?? incident.impact.routes;
  const impact = report.impact ?? incident.impact;
  const canary = sli.canary_health;
  const shed = sli.rate_limit_shed;
  const latency = sli.latency ?? incident.sli.latency;
  const merchant = sli.merchant ?? incident.sli.merchant;
  const scrapeGap = sli.scrape_gap ?? incident.sli.scrape_gap;
  const hasLatency = Boolean(latency?.fired);
  const hasMerchant = Boolean(merchant && merchant.breaching_merchants.length > 0);
  const hasScrapeGap = Boolean(scrapeGap?.has_gap);
  const hasCallouts =
    Boolean(canary && canary.count > 0) ||
    Boolean(shed && shed.count > 0) ||
    impact.retry_attempts > 0 ||
    hasLatency ||
    hasMerchant ||
    hasScrapeGap;
  const page = report.burn.some((tier) => tier.fired && tier.notification === "page");

  const consumedPct = budget.observed_consumed_fraction === null
    ? 0
    : Math.min(100, Math.max(0, budget.observed_consumed_fraction * 100));
  const budgetFillTone = consumedPct >= 80 ? "danger" : consumedPct >= 35 ? "warn" : "";
  const edgeBreached = sli.edge.availability !== null && sli.edge.availability < sli.objective;

  return <section id="slo" className="runbook-section" aria-labelledby="slo-heading">
    <div className="section-head">
      <div>
        <h2 id="slo-heading">SLO &amp; burn rate</h2>
        <p>{sli.measurement_basis === "sampled_observations"
          ? "Rates describe the uploaded sample. Burn paging needs request counters."
          : sli.measurement_basis === "counters_unavailable"
            ? "Request counters with a measured interval are unavailable. Traces and logs remain visible as evidence."
            : "Customer-facing edge SLI with exclusions isolated, multi-window burn tiers, and projected error budget."}</p>
      </div>
      <span className={page ? "tag severe" : "tag"}>{page ? "Page fired" : "No page"}</span>
    </div>

    <div className="stats" aria-label="Traffic and severity">
      <div className={edgeBreached ? "stat-cell sev-warn" : "stat-cell sev-ok"}>
        <h3>Edge availability</h3>
        <strong>{percent(sli.edge.availability)}</strong>
        <p>{percent(sli.objective, 1)} objective</p>
      </div>
      <div className={sli.edge.error_rate && sli.edge.error_rate > (1 - sli.objective) ? "stat-cell sev-warn" : "stat-cell sev-ok"}>
        <h3>Edge error rate</h3>
        <strong>{percent(sli.edge.error_rate)}</strong>
        <p>{count(sli.edge.errors)} / {count(sli.edge.count)} eligible requests</p>
      </div>
      <div className="stat-cell sev-ok">
        <h3>Raw error rate</h3>
        <strong>{percent(sli.raw.error_rate)}</strong>
        <p>{count(sli.raw.errors)} / {count(sli.raw.count)} observed attempts</p>
      </div>
      <div className={`stat-cell ${severityTone(severity)}`}>
        <h3>Impact severity</h3>
        <strong>{severity}</strong>
        <p>{severityReason}</p>
      </div>
    </div>

    {hasCallouts &&
      <div className="metric-callouts" aria-label="Isolation and advanced SLI metrics">
        {canary && canary.count > 0 && <div className="callout-card">
          <div className="inline"><InfoCircleIcon size={15} /><h3>Canary health (separate from steady-state SLO)</h3></div>
          <p><strong>{percent(canary.error_rate)} error rate</strong> · {count(canary.errors)} / {count(canary.count)} canary requests</p>
        </div>}
        {shed && shed.count > 0 && <div className="callout-card">
          <div className="inline"><InfoCircleIcon size={15} /><h3>Local rate-limiter shed</h3></div>
          <p><strong>{percent(shed.share)} of traffic shed</strong> · {count(shed.count)} HTTP 429 (RL) responses</p>
        </div>}
        {impact.retry_attempts > 0 && <div className="callout-card">
          <div className="inline"><InfoCircleIcon size={15} /><h3>Retry amplification</h3></div>
          <p><strong>{impact.load_amplification_factor?.toFixed(2) ?? "—"}× load amplification</strong> · {count(impact.retry_attempts)} retry attempts
            {impact.attempts_per_failed_request ? ` · ${impact.attempts_per_failed_request.toFixed(2)} attempts / failed request` : ""}</p>
        </div>}
        {hasLatency && latency && <div className="callout-card warn">
          <div className="inline"><AlertTriangleIcon size={15} /><h3>Latency p99 SLI breached (&gt; {latency.threshold_ms} ms)</h3></div>
          <p>{latency.breaching_routes.map((route, idx) => {
            const stats = latency.routes[route];
            return <span key={route}>
              {idx > 0 && " · "}<code>{route}</code>{" "}
              <strong>{stats ? `${Math.round(stats.p99_ms)} ms` : "breached"}</strong>
            </span>;
          })}</p>
        </div>}
        {hasMerchant && merchant && <div className="callout-card warn">
          <div className="inline"><AlertTriangleIcon size={15} /><h3>Per-merchant SLI breached</h3></div>
          <p>{merchant.breaching_merchants.map((id, idx) => {
            const stats = merchant.merchants[id];
            return <span key={id}>
              {idx > 0 && " · "}<code>{id}</code>{" "}
              <strong>{stats ? `${percent(stats.error_rate)} error rate` : "breached"}</strong>
              {stats ? ` (${stats.errors === null ? "—" : count(stats.errors)}/${count(stats.count)})` : ""}
            </span>;
          })}</p>
        </div>}
        {hasScrapeGap && scrapeGap && <div className="callout-card warn" role="status">
          <div className="inline"><AlertTriangleIcon size={15} /><h3>Scrape gap{scrapeGap.no_data_alert ? " · No-data alert" : ""}</h3></div>
          <p><strong>{count(scrapeGap.max_missing_seconds)}s missing</strong> · counter continuity incomplete</p>
        </div>}
      </div>}

    <div className="pair">
      <div className="panel">
        <div className="panel-head">
          <h3>Edge indicator</h3>
          <span className="tag quiet">{sli.service}</span>
        </div>
        <p className="muted" style={{ marginTop: 6, fontSize: 13 }}>{sli.window} · {time(sli.window_start)} to {time(sli.window_end)}</p>
        <p style={{ marginTop: 6, fontSize: 13.5 }}>{count(sli.unique_excluded)} distinct attempts excluded. Rules may overlap.</p>
        <div className="scroll"><table className="ledger-table">
          <thead><tr><th>Rule</th><th>Attempts</th><th>Errors</th><th>Availability without rule</th><th>Change</th></tr></thead>
          <tbody>{Object.entries(sli.exclusions).map(([rule, item]) => <tr key={rule}>
            <td>{exclusionNames[rule] ?? rule}</td>
            <td>{count(item.count)}</td>
            <td>{count(item.errors)}</td>
            <td>{percent(item.without_rule.availability, 3)}</td>
            <td>{item.availability_delta_without_rule === null ? "Unavailable" :
              `${(item.availability_delta_without_rule * 100).toFixed(3)} pp`}</td>
          </tr>)}</tbody>
        </table></div>
        <p className="muted" style={{ fontSize: 13 }}>Metric cross-check · {sli.metric_edge ? percent(sli.metric_edge.error_rate) : "unavailable"}</p>
        {Object.keys(routes).length > 0 && <div className="review-controls" style={{ marginTop: 10 }}>
          {Object.entries(routes).map(([route, failures]) => (
            <span key={route} className="tag quiet">
              <code>{route}</code> · <strong>{count(failures)}</strong> failed
            </span>
          ))}
        </div>}
      </div>

      <div className="panel">
        <div className="panel-head">
          <h3>Multi-window burn rate</h3>
          <span className={page ? "tag severe" : "tag"}>{page ? "Page fired" : "No page"}</span>
        </div>
        <p className="muted" style={{ marginTop: 6, fontSize: 13 }}>Long and short windows must both meet the tier threshold (AND logic).</p>
        <div className="scroll"><table className="ledger-table">
          <thead><tr><th>Tier</th><th>Long</th><th>Short</th><th>Threshold</th><th>AND result</th></tr></thead>
          <tbody>{report.burn.map((tier) => <tr key={tier.name}>
            <td><strong>{tier.name}</strong><br /><small className="muted">{tier.notification}</small></td>
            <td>{burn(tier.long)}</td>
            <td>{burn(tier.short)}</td>
            <td>{tier.threshold}×</td>
            <td>
              <span className={tier.fired ? "tag severe" : tier.long.rate === null || tier.short.rate === null ? "tag wait" : "tag quiet"}>
                {tier.fired ? "Fired" : tier.long.rate === null || tier.short.rate === null ? "Insufficient data" : "Quiet"}
              </span>
            </td>
          </tr>)}</tbody>
        </table></div>
        <div className="budget-box">
          <div className="panel-head">
            <strong style={{ fontSize: 13.5 }}>Projected {budget.days}-day error budget</strong>
            <span className="tag quiet">{percent(budget.observed_consumed_fraction)} consumed</span>
          </div>
          <div className="budget-track" role="progressbar" aria-valuenow={Math.round(consumedPct)} aria-valuemin={0} aria-valuemax={100} aria-label="Projected error budget consumed">
            <div className={`budget-fill ${budgetFillTone}`} style={{ width: `${consumedPct}%` }} />
          </div>
          <p style={{ fontSize: 13 }}>{count(budget.remaining_after_observed_failures)} / {count(budget.projected_failed_requests_allowed)} projected failures remaining.</p>
          <p className="muted" style={{ fontSize: 12, marginTop: 3 }}>Projection assumes {count(budget.assumed_requests_per_second)} requests/second at the configured objective.</p>
        </div>
      </div>
    </div>

    <div className="recompute-bar">
      <form className="recompute-form" onSubmit={(event) => { event.preventDefault(); onRecompute(); }}>
        <label htmlFor="objective">Compare objective (%)</label>
        <input id="objective" type="number" min="0.01" max="99.99" step="0.01" value={objective}
          onChange={(event) => onObjectiveChange(event.target.value)} required />
        <button type="submit" className="control compact" disabled={busy}>Recompute</button>
        {recomputed && <button type="button" className="control compact" onClick={onResetRecompute}>Reset to original</button>}
      </form>
      <span className="muted" style={{ fontSize: 12.5 }}>
        {recomputed ? "Showing simulated objective comparison over the same observations." : "Test burn-rate sensitivity without mutating the incident."}
      </span>
    </div>
  </section>;
}
