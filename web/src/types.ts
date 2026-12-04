export type Population = { count: number; errors: number; error_rate: number | null; availability: number | null };
export type BurnWindow = { name: string; seconds: number; covered_seconds: number; rate: number | null };
export type Tier = {
  name: string; notification: string; threshold: number;
  long: BurnWindow; short: BurnWindow; fired: boolean; logic: "AND";
};
export type Slo = {
  sli: {
    service: string; window: string; window_start: string; window_end: string; objective: number;
    raw: Population; edge: Population; metric_edge: Population | null; unique_excluded: number;
    canary_health?: Population;
    rate_limit_shed?: { count: number; share: number };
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
  label: string; seed: number | null; dataset_id: string; title: string; official_status: string; file: string;
};
export type Incident = Slo & {
  incident_id: string; status: string; review_status: string; severity: string; severity_reason: string;
  provenance: Provenance;
  impact: {
    routes: Record<string, number>; failed_edge_requests: number; edge_requests: number;
    retry_attempts: number; attempts_per_failed_request?: number; load_amplification_factor?: number | null;
  };
  attributed_cause: {
    status: string; cause_type?: string; object_kind?: string; object_name?: string; namespace?: string | null;
    revision?: string | null; caller?: string; callee?: string; file?: string | null;
    pod_name?: string; ready_replicas?: number; desired_replicas?: number;
    timeline?: Record<string, string>;
    fields?: { path: string; before: number | string; after: number | string }[];
    mechanism?: { queueing: string; rejection: string }; ruled_out?: string[]; gaps: string[]; evidence: Evidence[];
  };
  reasoning: ReasoningReport | null;
  input_guardrail_flags: InputGuardrailFlag[];
  safety_decision: { reason: string; refusing_guard: string | null; approval_guards: string[] };
  plan: null | {
    target: string; revision: string; idempotency_class: string; reversibility: string;
    blast_radius: { caller: string; callee: string; routes: Record<string, number> };
    requires_approval: boolean; steps: { level: string; description: string }[];
  };
  approval: null | { actor: string; decision: string };
  recovery: null | { verified: boolean; cause_removed: boolean; symptom_resolved: boolean;
    post_action_observations: boolean; availability: number | null; observed_requests: number;
    window_start: string; window_end: string; dataset: Provenance };
  closure: null | { actor: string; at: string };
};
export type Event = {
  sequence: number; event_type: string; actor: string; timestamp: string; details: { receipt_id?: string };
};
export type Dataset = { id: string; title: string };
export type Receipt = { receipt_id: string; replayed: boolean };
