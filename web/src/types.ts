export type Population = { count: number; errors: number; error_rate: number | null; availability: number | null };
export type BurnWindow = { name: string; seconds: number; covered_seconds: number; rate: number | null };
export type Tier = {
  name: string; notification: string; threshold: number;
  long: BurnWindow; short: BurnWindow; fired: boolean; logic: "AND";
};
export type AutonomyLevel = "L0" | "L1" | "L2" | "L3";
export type ControlState = {
  configured_autonomy: AutonomyLevel;
  kill_switch_active: boolean;
  effective_autonomy: AutonomyLevel;
  actor?: string;
  rationale?: string;
};
export type TrajectoryStep = {
  step_number: number;
  role: string;
  input_digest: string;
  reasoning_summary: string;
  tool: string;
  arguments: Record<string, unknown>;
  result_summary: string;
  guardrail_decisions: string[];
  duration_ms: number;
  tokens: number;
};
export type CalibrationMetrics = {
  total_incidents: number;
  attributed_count: number;
  abstention_count: number;
  confirmed_count: number;
  corrected_count: number;
  unreviewed_count: number;
  attribution_precision: number | null;
  abstention_rate: number | null;
  evidence_path_validity: number | null;
  corrections_stored: number;
  corrections_reused_incidents: number;
};
export type PostIncidentReview = {
  incident_id: string;
  title: string;
  severity: string;
  status: string;
  review_status: string;
  timeline_summary: { timestamp: string | null; event_type: string | null; status: string | null; actor: string | null }[];
  root_cause: {
    status: string;
    cause_type?: string | null;
    target: string | null;
    revision?: string | null;
    summary: string;
    explanation: string | null;
    ruled_out: string[];
    gaps: string[];
  };
  evidence_ids: Evidence[];
  actions_taken: { event_type: string | null; timestamp: string | null; actor: string | null; details: Record<string, unknown> }[];
  verification_outcome: {
    verified: boolean;
    cause_removed: boolean | null;
    symptom_resolved: boolean | null;
    availability: number | null;
    objective: number | null;
  };
  error_budget_consumed_fraction: number | null;
  human_checkpoints: { event_type: string | null; actor: string | null; timestamp: string | null; details: Record<string, unknown> }[];
  follow_up_items: string[];
};
export type LatencySli = {
  threshold_ms: number;
  breaching_routes: string[];
  fired: boolean;
  routes: Record<string, { count: number; p50_ms: number; p95_ms: number; p99_ms: number; breached: boolean }>;
};
export type MerchantSli = {
  breaching_merchants: string[];
  merchants: Record<string, {
    count: number; errors: number | null; error_rate: number | null;
    availability: number | null; breached: boolean; status?: string;
  }>;
};
export type ScrapeGap = {
  has_gap: boolean;
  max_missing_seconds: number;
  no_data_alert: boolean;
  gap_windows?: { start: string; end: string; duration_seconds: number; source: string }[];
};
export type CandidateCause = {
  commit_sha?: string | null;
  object_kind?: string | null;
  object_name?: string | null;
  mechanism_match?: boolean;
  reason?: string;
  author?: string | null;
  merger?: string | null;
  source?: string | null;
};
export type Slo = {
  sli: {
    service: string; window: string; window_start: string; window_end: string; objective: number;
    raw: Population; edge: Population; metric_edge: Population | null; unique_excluded: number;
    measurement_basis?: "observed_counters" | "counters_unavailable" | "sampled_observations" | "request_observations";
    canary_health?: Population;
    rate_limit_shed?: { count: number; share: number };
    latency?: LatencySli;
    merchant?: MerchantSli;
    scrape_gap?: ScrapeGap;
    exclusions: Record<string, { count: number; errors: number; without_rule: Population;
      availability_delta_without_rule: number | null }>;
  };
  burn: Tier[];
  severity?: string;
  severity_reason?: string;
  impact?: {
    routes: Record<string, number>; failed_edge_requests: number; edge_requests: number;
    retry_attempts: number; attempts_per_failed_request?: number; load_amplification_factor?: number | null;
  };
  budget: {
    days: number; assumed_requests_per_second: number; projected_failed_requests_allowed: number;
    observed_failures: number; remaining_after_observed_failures: number; observed_consumed_fraction: number | null;
  };
};
export type Evidence = { kind: string; id: string };
export type InputGuardrailFlag = { kind: string; id: string; field: string; matched: string };
export type ReasoningReport = {
  mode: string; provider: string; live_model_verified: boolean; fallback_reason: string | null;
  guardrail_violations: string[]; loop_detected: boolean; applied_corrections: number;
  proposal: {
    proposed_status: string; summary: string; operator_explanation: string;
    evidence_ids: Evidence[]; ruled_out: string[];
  };
};
export type Provenance = {
  source_profile?: string;
  service?: string;
  label: string; seed: number | null; dataset_id: string; title: string; official_status: string; file: string;
};
export type Incident = Slo & {
  incident_id: string; status: string; review_status: string; severity: string; severity_reason: string;
  provenance: Provenance;
  autonomy_level?: string;
  kill_switch_active?: boolean;
  taken_over?: boolean;
  takeover?: { actor: string; role: string; rationale: string; at: string } | null;
  trajectory?: TrajectoryStep[];
  impact: {
    routes: Record<string, number>; failed_edge_requests: number; edge_requests: number;
    retry_attempts: number; attempts_per_failed_request?: number; load_amplification_factor?: number | null;
  };
  attributed_cause: {
    status: string; cause_type?: string; change_source?: string;
    object_kind?: string; object_name?: string; namespace?: string | null;
    revision?: string | null; caller?: string; callee?: string; file?: string | null;
    pod_name?: string; ready_replicas?: number; desired_replicas?: number;
    candidates?: CandidateCause[];
    discriminator?: string;
    sources_searched?: string[];
    mesh_exonerated?: boolean;
    collapsed_alerts?: number;
    affected_services?: string[];
    breaching_routes?: string[];
    probes_healthy?: boolean;
    operator_question?: string;
    timeline?: Record<string, string>;
    fields?: { path: string; before: number | string; after: number | string }[];
    mechanism?: { queueing: string; rejection: string }; ruled_out?: string[]; gaps: string[]; evidence: Evidence[];
  };
  reasoning: ReasoningReport | null;
  input_guardrail_flags: InputGuardrailFlag[];
  safety_decision: { reason: string; refusing_guard: string | null; approval_guards: string[] };
  plan: null | {
    target: string; revision: string; action_type?: string; idempotency_class: string;
    reversible?: boolean; reversibility: string; requires_git_pr?: boolean;
    ladder_level?: string; ladder_rank?: number; ladder_total?: number; recovery_ladder?: string[];
    blast_radius: { caller: string; callee: string; routes: Record<string, number> };
    requires_approval: boolean; steps: { level: string; description: string }[];
    edited_by?: string; edited_role?: string; edit_rationale?: string; edited_at?: string;
  };
  approval: null | { actor: string; decision: string };
  recovery: null | {
    pending?: boolean;
    trusted_telemetry?: boolean;
    verified: boolean; cause_removed: boolean; symptom_resolved: boolean;
    post_action_observations: boolean; availability: number | null; observed_requests: number;
    hold_satisfied?: boolean; hold_elapsed_seconds?: number;
    metastable_storm?: boolean;
    recommended_action?: { level: string; held: boolean; description: string } | null;
    window_start: string; window_end: string; dataset: Provenance;
  };
  closure: null | { actor: string; at: string };
};
export type Event = {
  sequence: number; event_type: string; actor: string; timestamp: string; details: { receipt_id?: string };
};

export function canVerifyRecovery(incident: Incident) {
  const recovery = incident.recovery;
  const live = ["live_otel", "otlp_direct", "synthetic_otlp"].includes(incident.provenance.source_profile ?? "");
  if (incident.status === "ESCALATED") {
    return Boolean(live && recovery && !recovery.trusted_telemetry && !recovery.hold_satisfied);
  }
  return incident.status === "VERIFYING" && (!recovery || recovery.pending || (live && !recovery.trusted_telemetry));
}
export type Dataset = { id: string; title: string };
export type Receipt = {
  receipt_id: string;
  replayed: boolean;
  queued?: boolean;
  outbox_job_id?: number;
  fence_token?: number;
  status?: string;
};
export type PlatformAlert = { name: string; firing: boolean; reason: string };
export type DashboardPlatform = { worker_online: boolean; sampled: boolean; degraded_mode: boolean; alerts: string[] };
export type RecentIncident = { incident_id: string; status: string; severity: string; dataset_id: string };
export type WorkerJob = { id: number; status: string; attempts: number; updated_at: number };

export type PlatformObservability = {
  availability: number | null;
  degraded_mode: boolean;
  degraded_reasons: string[];
  alerts: Record<string, PlatformAlert> | PlatformAlert[];
  burn_tiers?: { name: string; fired: boolean }[];
};
