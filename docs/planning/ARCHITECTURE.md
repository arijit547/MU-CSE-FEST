# CHA-BAGAN OPS AI — System Architecture (Revised)

> **Evidence and Implementation Status (per §0 & §14D):**
> - **`VERIFIED_LOCAL_ENV`:** Workspace inspection confirmed [`docs/problem/CHA_BAGAN_OPS_AI_MASTER_SPEC.md`](file:///c:/Users/DFIT/Desktop/MU%20cse/docs/problem/CHA_BAGAN_OPS_AI_MASTER_SPEC.md) (1,550 lines, consolidated working copy embedding the verbatim statement) and local runtimes (Python 3.14.5, `uv 0.12.9`, Node `v24.17.0`, `npm`, Go, Docker `29.8.2` daemon active, `sqlite3`, Git `2.54.0`).
> - **`PROPOSED_ARCHITECTURE` (`NOT_YET_IMPLEMENTED`):** Every module, port, adapter, schema, alert rule, Saga step, and test below is a design target. Runtime behavior is pending implementation and verification.
> - **`PENDING_ORGANIZER_DATA`:** Official PDF binary, official `fixtures/` (`make_fixtures.py`, `corrected/`, `advanced/`, `agentic/`), withheld R14 calibration labels, and the official contest rulebook remain pending organizer release. Synthetic fixtures under `dev-data/synthetic/` are the MVP default.

---

## 1. Implementation Options Comparison (3 Feasible Stacks)

| Criterion | Option 1: Python (`uv` + FastAPI + SQLite WAL → PostgreSQL) + React/Vite/TS + Docker Compose **(Recommended)** | Option 2: Full-Stack TypeScript (Node 24 + Fastify + Drizzle + React/Vite/TS + Docker Compose) | Option 3: Go Backend (`net/http` + PostgreSQL) + React/Vite/TS + Docker Compose |
|---|---|---|---|
| **Compliance (R1–R17, §19, §20)** | **Full.** Python AST allowlist verifier cleanly enforces strict layer boundaries; native match to Appendix A Python tooling; mature OTel & LLM ecosystems. | **Full**, requires extra boundary-linter config (`dependency-cruiser`) and translating Appendix A Python fixtures. | **Full**, strong compile-time packages, higher boilerplate for rapid JSON-schema/agent/calibration iteration. |
| **Time to First-Hour Slice** | **Fastest (~60 min).** Zero containers required for synthetic/simulated MVP. | **Fast (~75 min).** Extra TS/ESM/worker setup. | **Slower (~110 min).** Struct/SQL/HTTP boilerplate slows 24h iteration. |
| **Technical Risk** | **Low.** Verify wheel availability on Python 3.14 in Task 1; pin Python `3.12` via `uv python pin 3.12` if any dependency lacks 3.14 wheels. | **Low–Medium.** Dual-process worker/API & OTel config friction. | **Medium.** Slower iteration on R14–R16. |
| **Demo Reliability** | **High.** Runs offline in synthetic/simulated mode; Docker Compose layers OTel, Prometheus, Loki, Tempo, HAProxy, PostgreSQL, and local bare Git repo for R7/R9/R11/R13/R17. | **High.** Comparable container footprint. | **High** once built. |
| **Stack Reuse** | Reuses `VERIFIED_LOCAL_ENV` (`uv`, Python, Node 24, `sqlite3`, Git, Docker 29.8). | Reuses Node 24 + Docker. | Reuses Go + Node 24 + Docker. |

**Recommendation (`PROPOSED_ARCHITECTURE`):** **Option 1** — Python (`uv`, pin `3.12` if any wheel is missing on `3.14`) + FastAPI + SQLite WAL (MVP) / PostgreSQL (R17 HA) + React/Vite/TypeScript UI + Docker Compose with **HAProxy** (active health checks) and local OTel/Prometheus/Loki/Tempo/Git stack.

---

## 2. §19 Hexagonal Architecture, Composition Root & Strict Import Allowlist

### 2.1 Dependency Rule & Dedicated Composition Root

Concrete adapter selection and dependency injection live in a dedicated **`composition/`** root — **never** inside `domain/` or `application/`.

```text
src/cha_bagan/
├── domain/                          # PURE CORE — Python stdlib pure-logic allowlist ONLY
│   ├── models/                      # observation, slo, incident, attribution, remediation, safety,
│   │                                # agent (AgentStepRequest/Decision), events, calibration, provenance, alerts
│   ├── ports/                       # All 10 domain-owned typing.Protocol interfaces
│   └── services/                    # slo_evaluator (R1), r8_evaluator (R8), r10_correlator (R10),
│                                    # blast_radius (R3), safety_chain (R4, 8 guards), lifecycle (State),
│                                    # saga (R11), verification_hold (R12), projector (Event Sourcing),
│                                    # guardrails (R16 pure-Python input/tool/output/policy/budget checks)
├── application/                     # USE CASES — depends ONLY on domain/ + pure stdlib (ZERO adapters/)
│   ├── pipeline.py                  # 8-stage Pipes & Filters (Collect→Observe→Correlate→Attribute→
│   │                                # Decide→Remediate→Verify→Learn)
│   ├── incident_service.py          # Implements driving port IncidentCommand + all R15 HITL checkpoints
│   ├── agent_runner.py              # Bounded Observe→Plan→Act→Reflect loop + typed tool dispatcher
│   ├── outbox_dispatcher.py         # Worker Phase-B safety/precondition re-check + fenced crash reconciliation
│   ├── timeout_sweeper.py           # Approval timeout escalation (never auto-approves) + hold checks
│   └── learning_service.py          # R14 calibration metrics, PIR generation, correction reuse
├── adapters/                        # EXTERNAL BOUNDARIES — never cross-import driving <-> driven
│   ├── driving/
│   │   ├── api/                     # FastAPI app, Pydantic HTTP schemas, §12 validation, /health & /ready
│   │   ├── worker/                  # Independent background outbox, timeout & heartbeat worker process
│   │   └── cli/                     # Scenario replay, seed, fixture verification & chaos CLI
│   └── driven/
│       ├── telemetry/               # FixtureMetrics/Logs/Traces + PromQL/Loki/Tempo + ACL + provenance
│       ├── changes/                 # FixtureChangeEvents + Git + GitOps + K8sAudit + FeatureFlags
│       ├── remediation/             # SimulatedClusterRemediation + GitPRSagaRemediation (fenced & reconcilable)
│       ├── reasoning/               # RulesReasoning + LLMReasoning (Pydantic ACL) + FaultReasoning
│       ├── persistence/             # SQLiteAuditStore (WAL) + PostgresAuditStore (events/outbox/receipts/fences)
│       ├── notification/            # InAppNotifier + WebhookNotifier
│       ├── clock/                   # SystemClock + FixedClock (historical replay)
│       ├── resilience/              # CircuitBreaker + Bulkhead + RetryBudget wrappers per adapter
│       └── observability/           # OTelMetaObserver (R13 spans/metrics/logs, own SLO, dead-man switch)
└── composition/                     # COMPOSITION ROOT — SOLE layer allowed to wire config → adapters → app
    ├── config_loader.py             # Reads config/*.yaml + env vars; validates schema; exposes config hash
    ├── container.py                 # Builds wired ServiceContainer (ports → concrete resilient adapters)
    └── hot_swap.py                  # Coordinated config-only adapter swap (standalone + HA config version)

web/                                 # React + Vite + TypeScript Operator UI
config/                              # slo.yaml, adapters.yaml, fixtures.yaml, policies.yaml,
                                     # platform_slo.yaml, otel-collector.yaml, haproxy.cfg
dev-data/synthetic/                  # Seeded synthetic scenarios A–R & agentic/llm-faults.json
fixtures/                            # Organizer fixtures (PENDING_ORGANIZER_DATA — never mixed with synthetic)
docs/adrs/                           # ADR-001..005 (incl. GitOps conflict avoidance & outside-model guardrails)
docs/c4/                             # C4 Context & Container Mermaid diagrams
tests/                               # architecture/, contract/, unit/, replay/, integration/, chaos/
```

### 2.2 Strengthened Architecture Boundary Tests (`tests/architecture/test_hexagonal_boundaries.py`)

Instead of a brittle denylist, the architecture gate enforces an **explicit import allowlist** with **resolved relative-import paths**, **dynamic-import prohibition**, and a **runtime `sys.modules` check**:

| Layer | Allowed Imports (Allowlist) | Explicitly Forbidden |
|---|---|---|
| `cha_bagan.domain.*` | `cha_bagan.domain.*` + pure stdlib allowlist (`__future__`, `abc`, `collections`, `collections.abc`, `dataclasses`, `datetime`, `decimal`, `enum`, `functools`, `hashlib`, `itertools`, `json`, `math`, `re`, `statistics`, `typing`, `uuid`) | **Everything else**, including stdlib I/O (`os`, `pathlib`, `sqlite3`, `http`, `urllib`, `socket`, `subprocess`, `shutil`), `pydantic`, `fastapi`, `yaml`, `httpx`, `psycopg`, `opentelemetry`, LLM SDKs, `git`, `kubernetes`, `application`, `adapters`, `composition` |
| `cha_bagan.application.*` | `cha_bagan.application.*`, `cha_bagan.domain.*` + pure stdlib allowlist + `logging`, `time` | **All** `cha_bagan.adapters.*`, `cha_bagan.composition.*`, and all third-party frameworks/DB/HTTP/LLM/OTel/Git/K8s packages |
| `cha_bagan.adapters.driving.*` | `cha_bagan.adapters.driving.*`, `cha_bagan.domain.*` (ports/models) + driving libs (`fastapi`, `starlette`, `pydantic`, `uvicorn`, CLI) | Direct imports of `cha_bagan.adapters.driven.*` or `cha_bagan.application.*` concrete classes (must call injected `IncidentCommand` port from `composition/`) |
| `cha_bagan.adapters.driven.*` | `cha_bagan.adapters.driven.<own_subpkg>.*`, `cha_bagan.adapters.driven.resilience.*`, `cha_bagan.domain.*` + adapter's own infra SDK | `cha_bagan.adapters.driving.*`, `cha_bagan.application.*`, `cha_bagan.composition.*` |
| `cha_bagan.composition.*` | `cha_bagan.domain.*`, `cha_bagan.application.*`, `cha_bagan.adapters.*`, `yaml`, `os`, `pathlib` | Business/SLO/safety logic (wiring only) |

**Boundary Verifier Checks:**
1. **Resolved AST Graph Check:** Resolves every `import x` and relative `from ..x import y` (`level > 0`) against the file's canonical package path before matching against the layer's allowlist.
2. **Dynamic Import Ban:** Fails if `importlib`, `__import__`, `exec`, or `eval` appear anywhere inside `domain/` or `application/`.
3. **Runtime Transitive Load Check:** Imports `cha_bagan.domain` in a clean subprocess and asserts zero forbidden third-party modules appear in `sys.modules`.

---

## 3. All 10 Domain-Owned Ports, Config-Selectable Adapters & Fixture Provenance

### 3.1 Domain-Owned Ports (`src/cha_bagan/domain/ports/`)

| # | Port | Key Protocol Methods | Initial MVP Adapter (Default) | Config-Selectable Adapter(s) | `config/adapters.yaml` Key |
|---|---|---|---|---|---|
| 1 | **`IncidentCommand`** *(driving)* | `run_scenario`, `get_incident`, `list_incidents`, `recompute_slo`, `confirm_or_correct_attribution`, `create_plan`, `edit_plan`, `decide_approval`, `execute_action`, `takeover_agent`, `resume_agent`, `set_autonomy`, `activate_kill_switch`, `verify_recovery`, `close_incident`, `reopen_incident`, `get_pir`, `get_calibration` | `IncidentApplicationService` (wired in `composition/`, driven by FastAPI & CLI) | Single-process standalone OR R17 HA (`api-1`, `api-2`, `worker`) | `runtime.mode: standalone \| ha` |
| 2 | **`MetricsQuery`** | `fetch_requests(window, service)`, `query_series(expr, window)`, `query_72h_counters(service, window)`, `health_check()` | `FixtureMetricsAdapter` | `PrometheusQueryAdapter` (PromQL) | `adapters.metrics: fixture \| prometheus` |
| 3 | **`LogQuery`** | `query_logs(service, window, filters)`, `health_check()` | `FixtureLogAdapter` | `LokiQueryAdapter` (LogQL) | `adapters.logs: fixture \| loki` |
| 4 | **`TraceQuery`** | `query_spans(service, window, trace_id)`, `health_check()` | `FixtureTraceAdapter` | `TempoQueryAdapter` (TraceQL) | `adapters.traces: fixture \| tempo` |
| 5 | **`ChangeEvent`** | `list_changes(window, targets) -> ChangeQueryResult(events, searched_sources, unavailable_sources)`, `health_check()` | `FixtureChangeAdapter` | `MultiSourceChangeAdapter` (Git + GitOps + K8s audit + Feature flags) | `adapters.changes: fixture \| live_multi` |
| 6 | **`Remediation`** | `dry_run(cmd)`, `apply(cmd, permit)`, `reconcile(execution_token)`, `compensate(step, permit)`, `check_sync_status(target)`, `read_target_fields(target, field_paths)` | `SimulatedClusterRemediationAdapter` | `GitPRSagaRemediationAdapter` (local bare Git + PR/CI/sync Saga) | `adapters.remediation: simulated \| git_pr_saga` |
| 7 | **`Reasoning`** | `attribute(evidence_bundle, priors, budget_ctx)`, `propose_plan(attribution, priors, budget_ctx)`, `next_step(request: AgentStepRequest) -> AgentStepDecision`, `health_check()` | `RulesReasoningAdapter` (deterministic, offline) | `LLMReasoningAdapter` (hosted/local HTTP) \| `FaultReasoningAdapter` (`llm-faults.json`) | `adapters.reasoning: rules \| llm \| fault` |
| 8 | **`Notification`** | `publish(domain_event)`, `list_alerts()` | `InAppNotifier` | `WebhookNotifier` | `adapters.notification: in_app \| webhook` |
| 9 | **`AuditStore`** | `append_events_atomic`, `load_events`, `get_incident`, `list_incidents`, `lookup_idempotency`, `reserve_idempotency`, `finalize_idempotency`, `claim_outbox`, `prepare_dispatch`, `finalize_dispatch`, `upsert_receipt`, `get_receipt`, `save_correction`, `find_corrections`, `get_system_controls`, `upsert_heartbeat`, `ping` | `SQLiteAuditStore` (WAL) | `PostgresAuditStore` (R17 HA shared store) | `adapters.store: sqlite \| postgres` |
| 10 | **`Clock`** | `now() -> datetime` (always UTC-aware) | `FixedClock` (historical replay) | `SystemClock` (live UTC) | `adapters.clock: fixed \| system` |

**Coordinated Live Config-Only Adapter Swap:** Updating `config/adapters.yaml` and incrementing `system_controls.adapter_config_version` (or restarting containers with the updated config mount) triggers `composition/hot_swap.py` to drain in-flight requests and rebind the selected port across **all** API instances and the worker without code changes.

### 3.2 Configurable Fixture Sources & Provenance (`config/fixtures.yaml`)

Every fixture-backed adapter loads through `FixtureSourceCatalog` (in `adapters/driven/telemetry/fixture_catalog.py`), supporting five distinct, explicitly named source profiles:

| Source Profile | Default Path | Purpose | Status |
|---|---|---|---|
| `synthetic` *(MVP default)* | `dev-data/synthetic/` | Seeded synthetic analogues for A–R + `agentic/llm-faults.json` (unblocks M1–M6 engineering) | `PROPOSED_ARCHITECTURE` |
| `official_baseline` | `fixtures/` | Official Part I baseline `index.json` + `scenario-A..H.compact.json` | `PENDING_ORGANIZER_DATA` |
| `official_corrected` | `fixtures/corrected/` | Official §17 corrected baseline fixtures | `PENDING_ORGANIZER_DATA` |
| `official_advanced` | `fixtures/advanced/` (+ `variants/`) | Official Part II Scenarios I–P and variants | `PENDING_ORGANIZER_DATA` |
| `official_agentic` | `fixtures/agentic/llm-faults.json` | Official Scenario R faulty-model replay fixture | `PENDING_ORGANIZER_DATA` |

**Mandatory `DatasetProvenance` Envelope:** Every ingested record, incident projection, and calibration report persists `{source_profile, dataset_id, file_path, file_sha256, semantics_mode ("corrected_s17" | "legacy_part1"), seed, loaded_at_utc, evidence_label ("simulated" | "implemented" | "measured")}`.
- **No silent mixing:** Runs cannot combine `legacy_part1` and `corrected_s17` numbers, nor present `synthetic` runs as official organizer verification.
- **No fabricated retry join IDs (§0.5):** Request-path deduplication uses actual `attempt_number` and metric-path counters (`upstream_rq_total`, `upstream_rq_retry`); missing user-request join IDs are reported as explicit gaps.

---

## 4. All 10 §19 Design Patterns & 8-Stage Pipeline

### 4.1 Eight-Stage Pipes & Filters Pipeline (`application/pipeline.py`)

```mermaid
flowchart LR
    UI["Operator UI (React/Vite)"] --> HAP["HAProxy LB (Active /ready Check)"]
    HAP --> API["FastAPI Driving Adapter (api-1 / api-2)"]
    WRK["Independent Worker (Outbox / Timeout / Heartbeat)"] --> COMP["Composition Root (config/*.yaml)"]
    API --> COMP
    COMP --> CMD["IncidentCommand Port"]

    subgraph CORE["Domain Core + Application (Pure Python - Zero Infra Imports)"]
        CMD --> P1["1. Collect (ACL + Provenance)"]
        P1 --> P2["2. Observe (R1/R8 Dual-Path SLI & Burn)"]
        P2 --> P3["3. Correlate (R9 Joins + Gaps)"]
        P3 --> P4["4. Attribute (R2/R10 Flags x Reporter + Ranker)"]
        P4 --> P5["5. Decide (R3 Severity + R4 8-Guard Safety Chain)"]
        P5 --> P6["6. Remediate (R5/R11 Outbox + Receipts + Saga)"]
        P6 --> P7["7. Verify (R6/R12 Hold + Cause vs Symptom)"]
        P7 --> P8["8. Learn (R14 Calibration + PIR + Correction Reuse)"]
    end

    CORE -->|"Driven Ports (Wrapped by Resilience)"| DRV["Telemetry | Changes | Reasoning | Remediation | Store | Notify | Clock"]
```

Early exits are first-class typed stage outputs:
- **Stage 2 (`Observe`)** → Healthy edge with zero subset/config anomaly exits cleanly; canary/pod fault creates `SEV-2` without false `SEV-1` page.
- **Stage 4 (`Attribute`)** → Insufficient evidence exits to `NEEDS_REVIEW` / `UNATTRIBUTED` naming missing signals and asking one specific operator question.
- **Stage 5 (`Decide`)** → Refusal by any of the 8 Safety Chain guards exits to `AWAITING_APPROVAL` or `ESCALATED` naming the guard and reason.

### 4.2 Mapping of All 10 Mandatory §19 Design Pattern Groups

| # | §19 Pattern | Module Location | Verification Target |
|---|---|---|---|
| 1 | **Pipes and Filters** | `application/pipeline.py` | Typed stage envelopes; any stage can short-circuit with a persisted reason event. |
| 2 | **Strategy + Specification** | `domain/services/slo_evaluator.py`, `r8_evaluator.py`, `safety_chain.py` | Composable exclusion specs (`Canary`, `MeshRejected`, `RetryAttempt`), `Occurrences` vs `Timeslices`, ladder policy, `L0`–`L3` policy; each explains exact count removed. |
| 3 | **Chain of Responsibility** | `domain/services/safety_chain.py` | Exact 8-guard order: `1. HumanRecency → 2. EmergencyRecord → 3. SelfHealOwner → 4. SyncWindow → 5. Idempotency → 6. BlastRadius → 7. AutonomyLevel → 8. Approval` (reconciles Fig. 10 & §19 table). |
| 4 | **State** | `domain/services/lifecycle.py` | Exact 10 §9 states (`DETECTED`, `ATTRIBUTING`, `ATTRIBUTED`, `NEEDS_REVIEW`, `PLANNING`, `AWAITING_APPROVAL`, `EXECUTING`, `VERIFYING`, `RESOLVED`, `ESCALATED`); illegal transitions impossible by construction. |
| 5 | **Command + Saga** | `domain/models/remediation.py`, `domain/services/saga.py`, `adapters/driven/remediation/git_pr_saga.py` | `idempotency_key`, precondition, `dry_run`, `apply(cmd, permit)`, `reconcile`, `compensate(step, permit)`; guarded reverse compensations on failure. |
| 6 | **Transactional Outbox** | `AuditStore` (`outbox_messages`) + `application/outbox_dispatcher.py` | Atomic commit with `incident_events` + `action_receipts` + `lease_fence`; survives worker crashes without lost/duplicate dispatch. |
| 7 | **Event Sourcing + CQRS** | `incident_events` + `domain/services/projector.py` | Wiping projections and replaying `incident_events` reconstructs exact `incidents_view`, `error_budget_ledger`, and `agent_trajectories`. |
| 8 | **Anti-Corruption Layer** | `adapters/driven/telemetry/acl.py`, `adapters/driven/reasoning/output_acl.py` | Normalizes A.2 offsets→UTC, old/new OTel semconv (`http.status_code` vs `http.response.status_code`), Istio text logs (`RESPONSE_FLAGS`), and raw LLM JSON at boundaries only. |
| 9 | **Circuit Breaker, Bulkhead, Retry Budget** | `adapters/driven/resilience/` | Wraps every outbound adapter independently (see §6). |
| 10 | **Observer / Domain Events** | `domain/models/events.py` + `application/event_bus.py` | `AuditStore`, `Notification`, and `OtelMetaObserver` subscribe; stages never call UI directly. |

---

## 5. Fenced Worker Execution, Durable Receipts, Target Idempotency & Crash Reconciliation

### 5.1 Two-Phase Safety Check & Fenced Crash-Safe Execution Sequence

At enqueue, the API validates in exact §12 order (`presence/type → identifier_resolution → idempotency → auth/approval → state_preconditions`) and commits the incident event, outbox row, `PREPARED` receipt, and idempotency reservation together. A matching completed replay returns `200 OK` with the original recorded response (even after `VERIFYING`/`RESOLVED`). A matching in-flight replay returns `202 Accepted` with the original receipt, and a different payload with the same key returns `409 IDEMPOTENCY_CONFLICT`. An escalated ambiguous attempt retains a durable key and exposes its receipt and uncertainty to the operator.

```mermaid
sequenceDiagram
    participant API as Incident API
    participant DB as AuditStore
    participant W as Worker
    participant T as Protected Target Adapter
    API->>DB: Commit queued action, outbox, PREPARED receipt & idempotency key
    W->>DB: Claim outbox row & acquire monotonic target fence
    W->>T: Reconcile execution_token if previous dispatch is DISPATCHED_UNKNOWN
    W->>W: Reload controls, approval & fresh ChangeEvent/sync facts; rerun 8 guards & dry-run
    W->>DB: Commit DISPATCHED_UNKNOWN & versioned permit under current fence
    W->>T: Apply with execution_token, target_fence, control_epoch & expected_revision
    T-->>W: Durable receipt, refusal or UNKNOWN outcome
    W->>DB: Finalize or escalate atomically under current fence
```

- **Fresh safety inputs (Phase-B Re-Check):** Before dispatch, reload kill switch, autonomy, takeover, exact approval binding and expiry when required, policy/config version, and target revision. Fetch fresh change and GitOps ownership evidence, rerun all eight guards, and repeat `dry_run`. An expired approval (`Clock.now() >= expires_at`), stale evidence, or failed precondition refuses the write and records the reason.
- **Fenced admission:** Each claim issues a strictly increasing `target_fence` in the protected target scope. The target authority invalidates older permits when installing a new fence and stores its highest accepted fence. Immediately before mutation, the protected write entry point enforces current `target_fence`, `control_epoch`, approval expiry, `expected_target_revision`, and `execution_token` bound to `request_digest`, serializing permit validation with a conditional CAS target write. Takeover, kill switch, revocation, and config changes invalidate older permits at the same admission boundary; work already admitted before the control change may finish and must be reconciled. If an adapter cannot enforce these conditions, it may only `dry_run` and escalate for manual execution.
- **Crash recovery:** Persist `DISPATCHED_UNKNOWN` before any call that can mutate a target. `reconcile(execution_token)` yields `APPLIED`, `NOT_APPLIED`, or `UNKNOWN`:
  - `APPLIED`: finalize from the original durable target receipt.
  - `NOT_APPLIED`: permit retry with the same `execution_token`, a fresh fence, and fresh Phase-B safety checks when the target verifies absence and invalidates older writers.
  - `UNKNOWN`: keep receipt uncertain, **block automatic retries and compensation** for that target, and escalate when reconciliation budget expires.
  - Finalization verifies the current fence and writes receipt, outbox outcome, idempotency replay outcome, and lifecycle event in one transaction; a superseded worker cannot finalize.

### 5.2 Persistent Storage Schema (`SQLiteAuditStore` WAL & `PostgresAuditStore`)

1. **`incident_events`:** `event_id` (UUID), `stream_id`, `stream_version` (`UNIQUE(stream_id, stream_version)`), `event_type` (all 13 §9 types + `prompt_injection_detected`, `review_question_raised`, `plan_edited`, `approval_granted/rejected/timed_out`, `agent_taken_over`, `agent_resumed`, `autonomy_changed`, `kill_switch_activated`, `correction_recorded`, `correction_reused`, `saga_step_completed/compensated`, `saga_compensation_blocked`, `burn_tier_evaluated`, `alert_fired/cleared`, `metastable_storm_detected`), `occurred_at_utc`, `actor`, `actor_role`, `payload_json`, `correlation_id`.
2. **`incidents_view` (CQRS Projection):** `incident_id` (PK), `service_id`, `provenance_json`, `severity`, `severity_reason`, **`processing_status`** (10 §9 states), **`review_status`** (`UNREVIEWED | NEEDS_HUMAN | CONFIRMED | CORRECTED | CLOSED`), `human_owner`, `agent_paused` (BOOL), `autonomy_level` (`L0`–`L3`), `attributed_cause_json`, `blast_radius_json`, `active_plan_id`, `active_plan_version`, `approval_attempt_id`, `approval_expires_at_utc`, `cause_removed` (BOOL), `symptom_resolved` (BOOL), `symptom_healthy_since_utc`, `error_budget_consumed_fraction`, `updated_at_utc`.
3. **`observations_store`:** `scoped_observation_id` (`PK = {source_profile}:{dataset_id}:{raw_id}`), `raw_id`, `provenance_json`, `timestamp_utc`, `service`, `route`, `outcome`, `attempt_number`, `is_canary`, `mesh_rejected`, `latency_ms`, `raw_json`.
4. **`error_budget_ledger`:** `service_id`, `window_start_utc`, `window_end_utc`, `eligible_requests`, `unique_failures`, `allowed_failures`, `consumed_fraction`, `remaining_fraction`, `config_hash`, `updated_at_utc`.
5. **`outbox_messages`:** `outbox_id` (PK), `dedup_key` (`UNIQUE`), `aggregate_id`, `command_type`, `payload_json`, `status` (`PENDING | IN_FLIGHT | SUCCEEDED | FAILED_ESCALATED`), `attempts`, `locked_by`, `locked_until_utc`, `lease_fence`, `created_at_utc`.
6. **`idempotency_records`:** `PK(command_scope, idempotency_key)`, `request_hash`, `status` (`IN_FLIGHT | COMPLETED | REJECTED`), `http_status`, `response_json`, `created_at_utc`, `updated_at_utc`.
7. **`action_receipts` (Durable Target Receipts):** `receipt_id` (PK), `outbox_id`, `incident_id`, `idempotency_key`, `execution_token` (`UNIQUE = sha256(incident_id|plan_id|action_id|idempotency_key)`), `state` (`PREPARED | DISPATCHED_UNKNOWN | CONFIRMED_APPLIED | CONFIRMED_FAILED | COMPENSATED`), `target_ref`, `target_fence`, `request_digest`, `control_epoch`, `expected_target_revision`, `before_state_json`, `after_state_json`, `reconciliation_attempts`, `updated_at_utc`.
8. **`agent_trajectories`, `operator_corrections`, `system_controls`, `system_heartbeats`:** Durable storage for §20 step trajectories, R14 corrections, versioned kill-switch/approval/takeover controls & per-target fences, and R13 worker heartbeats.

**Target-Side Idempotency Guarantee:**
- **`SimulatedClusterRemediationAdapter`:** Commits the conditional config change and unique token-to-receipt insertion in the same target-side transaction. Same-digest replay returns stored outcome; token collision with different digest or stale fence refuses the write. In standalone and HA tests, the protected simulator shares an authoritative store with execution controls.
- **`GitPRSagaRemediationAdapter`:** Derives a stable per-step token (`sha256(parent_token | step_id)`). The local PR/CI/controller emulator persists the unique step token atomically with state changes; Git ref updates use expected-old-value CAS + atomic receipt ref in the same ref transaction via the protected gateway. Deterministic branch `ops-revert/{incident_id}/{token[:12]}` and commit trailer `Idempotency-Key: <step_token>` support lookup and audit; resume requires reconciling uncertain steps first. External integrations require equivalent provider-side guarantees before enabling mutating automation.

---

## 6. Outbound Adapter Resilience & Failure-Handling Matrix

Every outbound adapter is wrapped in `composition/container.py` with independent `CircuitBreaker`, `Bulkhead`, and `RetryBudget` decorators from `adapters/driven/resilience/`.

| Outbound Adapter | Timeout | Bulkhead | Retry Budget | Circuit Breaker | Failure / Degraded Behavior |
|---|---|---|---|---|---|
| **`MetricsQuery`** (`Prometheus` / `Fixture`) | `3s` | `4` concurrent | `10%` budget, max `2` retries (5xx/net) | Open after `3` fails, `30s` half-open | Record `telemetry_query_gap`; enter **labelled read-only degraded mode**; never fabricate `0%` errors or auto-remediate without fresh SLI. |
| **`LogQuery`** (`Loki` / `Fixture`) | `3s` | `4` concurrent | `10%`, max `2` retries | `3` fails, `30s` half-open | Record `log_evidence_gap`; abstain (`NEEDS_REVIEW`) if R2 log proof is missing for config attribution. |
| **`TraceQuery`** (`Tempo` / `Fixture`) | `3s` | `4` concurrent | `10%`, max `2` retries | `3` fails, `30s` half-open | Record `trace_evidence_gap` (note 1% sampling / orphan `CLIENT` caveat); never invent spans. |
| **`ChangeEvent`** (Git / GitOps / K8s Audit / Flags) | `3s` / source | `2` / source (isolated) | `10%`, max `2` retries / source | Per-source `3` fails, `30s` | One failing source never blocks others; report `searched_sources` + `unavailable_sources`. If GitOps ownership source is down, **fail closed** (`SelfHealOwnerGuard` refuses with `OWNERSHIP_UNKNOWN`). |
| **`Reasoning`** (`LLMReasoningAdapter`) | `15s` | `2` concurrent | Max `1` retry (429/5xx) | `3` fails, `60s` half-open | Open breaker triggers **labelled AI-degraded fallback** to deterministic `RulesReasoningAdapter` (or `NEEDS_REVIEW` preserving raw evidence); zero impact on telemetry or API reads. |
| **`Remediation`** (`Simulated` / `GitPRSaga`) | `10s` | `1` per target object | **0 blind retries** on uncertain transport | `2` consecutive target fails, `60s` | Persist `DISPATCHED_UNKNOWN` → run `reconcile(execution_token)` before any retry; on confirmed failure escalate and evaluate guarded reverse compensation under §8. |
| **`Notification`** (`InApp` / `Webhook`) | `2s` | `4` concurrent | Async outbox, max `3` exp. backoff | `5` fails, `60s` half-open | Log `notification_delivery_failed`; never roll back incident state or block remediation. |
| **`AuditStore`** (`SQLite` / `Postgres`) | `2s` conn / `5s` stmt | Pool `10` (Postgres) | `1` retry on serialization conflict only | N/A (core state) | **Fail-closed on all writes** (`503 AUDIT_STORE_UNAVAILABLE`); `/ready` returns `503` so HAProxy ejects the instance after configured failed readiness probes. |
| **`OtelMetaObserver`** (R13 exporter) | `2s` export | Bounded queue (`512`) | Drop-oldest on overflow | `5` fails, `30s` | Non-blocking; local `/metrics` scrape & DB heartbeats continue uninterrupted; never crash API/worker. |

**Monitored-Service vs Platform Failure Separation (R6, R13):** When the monitored Kolapata Pay service is completely down (Scenario H), the platform itself remains `HEALTHY` (`200 OK` on `/ready`, `/incidents`, `/history`), serving full history while reporting the monitored outage.

---

## 7. §20 Bounded Agent, External Guardrails & Complete R15 Human Checkpoints

### 7.1 Bounded Agent Loop, Typed Reasoning Step & 5 External Guardrail Layers

- **Loop (`application/agent_runner.py`):** `Observe → Plan → Act (typed tool) → Reflect`. Operates strictly through 9 allowlisted tools (`query_metrics`, `query_logs`, `get_trace`, `list_changes`, `propose_attribution`, `propose_plan`, `simulate_dry_run`, `execute_remediation`, `open_revert_pr`). Never writes `incidents_view` directly; all mutations flow through `IncidentCommand` + §9 State Machine + §19 Safety Chain.
- **Typed Reasoning Step (`domain/models/agent.py`):**
  - `AgentStepRequest`: `{incident_id, step_no, phase, sanitized_evidence_refs, previous_tool_result (typed, optional), validated_correction_priors, allowed_tool_ids, remaining_budget}`.
  - `AgentStepDecision` (discriminated union): `CallTool(tool_id, typed_args, evidence_ids) | RequestReview(question, missing_evidence) | Finish(outcome, summary, evidence_ids)`.
  - Rules, LLM, and Fault adapters all share `Reasoning.next_step(request) -> AgentStepDecision`; raw adapter output is decoded through `output_acl.py` returning typed faults for invalid output.
- **Runner Ownership:** `AgentRunner` performs normalization, policy checks, schema/evidence validation, and budget accounting before invoking tools through ports, feeding sanitized typed results into the next step. A model decision cannot approve an action or alter platform controls. **Takeover and kill switch are re-checked after inference and immediately before tool dispatch.**
- **Trajectory Persistence:** Every step records `{step_no, input_digest, reasoning_summary, tool_name, tool_args, tool_result_summary, guardrail_decisions, duration_ms, prompt_tokens, completion_tokens}` in `agent_trajectories`.
- **5 External Code Guardrails (Pure Python in `domain/services/guardrails.py` + Pydantic boundary in `output_acl.py`):**
  1. **Input Guardrail:** Scans logs, commits, PR text, span attributes for prompt-injection directives (including Scenario Q and §0.1 PDF text patterns); emits `prompt_injection_detected` with provenance, strips directive authority, and preserves valid operational evidence.
  2. **Tool Guardrail:** Allowlist, strict argument schema validation, least-privilege check, zero shell/raw-cluster tools, mandatory `dry_run` + `idempotency_key` on write tools.
  3. **Output Guardrail:** Strict JSON schema check, verifies every cited evidence ID exists in store/query outputs (rejects unknown IDs per §8), rejects fabricated probability numbers (§7).
  4. **Policy Guardrail:** Runs full 8-guard §19 Safety Chain; enforces `L0`–`L3` autonomy (`L0` observe-only, `L1` suggest, `L2` act with exact approval, `L3` act on idempotent/reversible allowlisted actions); model output can never raise autonomy.
  5. **Budget Guardrail:** Per-incident caps (`12` steps, `20` tool calls, `32,000` tokens, `60s` wall-clock), hourly executed action cap (`5/hr`), repeated identical plan/action detector (`2` repeats) → halts agent immediately and transitions to `ESCALATED` with full trajectory.

### 7.2 Explicit Design of All R15 Human Checkpoints

Every checkpoint records **`actor`**, **`actor_role`** (`sre-oncall | platform-owner | service-owner | eng-manager`), **`occurred_at_utc`** (via `Clock`), and **`rationale`**:

| Checkpoint | Trigger / Endpoint | State & Persistence Behavior |
|---|---|---|
| **1. Confirm / Correct Attribution** | `POST /incidents/{id}/attribution` | Confirms (`review_status=CONFIRMED`) or overrides object/field/old/new/commit (`review_status=CORRECTED`); appends `cause_attributed` + (on override) `correction_recorded` into `operator_corrections` for R14 reuse; moves `NEEDS_REVIEW → ATTRIBUTING → ATTRIBUTED`. |
| **2. Answer Specific Question (`NEEDS_REVIEW`)** | `POST /incidents/{id}/review-response` | When evidence is thin, agent records `review_question_raised` with 1 specific question + missing evidence list; operator answer appends `review_input_supplied` and resumes `NEEDS_REVIEW → ATTRIBUTING`. |
| **3. Edit Plan Before Execution** | `PATCH /incidents/{id}/plans/{plan_id}` | Operator edits ladder step, arguments, or target; creates immutable `plan_version + 1`, persists diff in `operator_corrections` (`correction_type="plan_edit"`), invalidates prior approvals, re-runs Safety Chain, emits `plan_edited`. |
| **4. Approve / Reject Plan or Action** | `POST /incidents/{id}/approvals` | Binds `approval_binding_hash` to `(approval_attempt_id, plan_id, plan_version, action_id, canonical_args, target_revision, expires_at_utc)` and moves `AWAITING_APPROVAL → PLANNING` with approval recorded; accepted action enqueue then moves `PLANNING → EXECUTING`. Both commits require expected incident & plan versions. Rejection appends `approval_rejected` and moves `AWAITING_APPROVAL → NEEDS_REVIEW`. |
| **5. Take Over Running Agent** | `POST /incidents/{id}/takeover` | Atomically sets `human_owner = actor`, `agent_paused = True`, invalidates active dispatch permits/approval, halts new agent steps within 1 step, appends `agent_taken_over`, and transitions to `ESCALATED`. |
| **6. Lower Autonomy / Kill Switch** | `POST /incidents/{id}/autonomy`, `POST /admin/kill-switch` | Kill switch sets `system_controls.kill_switch_active = True` (versioned control epoch in `AuditStore`), checked at every agent step (before & after inference) and worker Phase-B re-check, forcing every incident to `L0` within **1 step** (`kill_switch_activated`). |
| **7. Approval Timeout (Never Auto-Approve)** | `application/timeout_sweeper.py` (worker / `Clock` tick) | Scans `AWAITING_APPROVAL` where `Clock.now() >= approval_expires_at_utc` (default `15m`); appends `approval_timed_out` + `incident_escalated` and transitions `AWAITING_APPROVAL → ESCALATED` via the exact same versioned conditional transition keyed by incident version and `approval_attempt_id`. Timed-out approval is terminal. |
| **8. Human-Only Closure & Reopen** | `POST /incidents/{id}/closure`, `POST /incidents/{id}/reopen` | Closure succeeds ONLY from `VERIFYING` with recorded `recovery_verified` (else `409 VERIFICATION_REQUIRED`), recording `error_budget_consumed_fraction`. Reopen moves `RESOLVED → ATTRIBUTING` preserving original closure event + reopen rationale. |

**Takeover, Timeout & Resume (`POST /incidents/{id}/resume`):**
- Takeover invalidates active dispatch permits/approvals, records previous processing state, and suppresses pending work with a confirmed no-write outcome. Already-admitted target work stays under reconciliation; a late receipt is audited while the incident remains operator-owned and paused in `ESCALATED` (no automatic transition to `VERIFYING`).
- `POST /incidents/{id}/resume` requires owner or authorized operator, clear kill switch, no unresolved mutation outcome, and current policy evaluation; releases ownership and returns `ESCALATED → PLANNING` under a new `approval_attempt_id`. Timeout escalation likewise requires explicit operator replan/resume; late approval against an expired `approval_attempt_id` returns `409`.

---

## 8. R11 GitOps Remediation Saga (PR, CI, Approval, Sync, Field Readback & Guarded Compensations)

Proposed modules are `domain/services/saga.py` (pure state transitions) and `adapters/driven/remediation/git_pr_saga.py` (backed by local bare Git repo `dev-data/git-remote/infra-mesh.git` + local PR/CI/controller emulator):

1. **`S1_CONFLICT_SAFE_PATCH`:** Compares current `main` HEAD against offending commit. If concurrent edits touched other fields in the same YAML file (where naive `git revert` would conflict), computes a **YAML AST field-level three-way patch** restoring *only* attributed fields whose live Git values still match the offending values (e.g., `maxConnections: 20 → 200`, `http1MaxPendingRequests: 10 → 100`) while preserving unrelated concurrent edits (`conflict_resolution_mode="field_level_patch"`).
2. **`S2_OPEN_REVERT_PR`:** Pushes deterministic branch `ops-revert/{incident_id}/{step_token[:12]}` with commit trailer `Idempotency-Key: <step_token>` and opens PR containing metric/log/trace evidence IDs, ruled-out alternatives, and blast radius.
3. **`S3_CI_AND_HUMAN_APPROVAL`:** Runs deterministic CI manifest/policy validator (`ci_passed`) and requires named human approval bound to exact PR commit SHA & diff hash (timeout → escalate + guarded compensation).
4. **`S4_SYNC_WINDOW_AND_MERGE`:** Verifies active sync window (holds if inside freeze window) and merges the approved PR into `main` using approved head and expected base revision. A changed base re-runs conflict analysis and invalidates CI/approval whenever the candidate changes.
5. **`S5_CONTROLLER_SYNC_CONFIRM`:** Polls GitOps controller until `synced_commit_sha == merge_commit_sha` within `sync_timeout`.
   - **Flux 10-Minute Silent Regression Predictor:** When controller type is `flux` (`poll_interval=600s`), computes `predicted_silent_regression_at_utc = last_reconcile_utc + 600s`, blocks out-of-band patches before the 10-minute silent revert occurs, and flags the predicted timestamp.
6. **`S6_LIVE_FIELD_READBACK_TO_R12`:** Calls `Remediation.read_target_fields(target, field_paths)` at or after the controller-observed deployment revision and compares **every attributed field** against its approved desired value (both `maxConnections` and `http1MaxPendingRequests` in Scenario A). Persists `{merge_sha, observed_revision, target_id, field_paths, expected_values, observed_values, timestamp_utc}`. A sync acknowledgement with stale, missing, or mismatched live values leaves `cause_removed=False`; worker retries reads within verification budget and escalates on expiry.

**Guarded Reverse-Order Compensations (`S5 → S4 → S2`):**
Every mutating compensation carries its own idempotency step token and fresh safety, ownership, and revision preconditions. Any uncertain forward mutation is reconciled first before reversing:
1. **Undo `S5`:** Restore auto-sync only if this Saga modified it, ownership is current, and controller config matches the post-step revision.
2. **Undo `S4`:** After merge, evaluate a field-scoped compensating revision against current Git & live target state, requiring a validated safe candidate, preservation of unrelated changes, CI, fresh human approval, and merge/sync guards. **If prior values caused the incident, drift invalidates the patch, or safety is ambiguous**, record `saga_compensation_blocked` and escalate with verified evidence (leaving local Git/cluster state available for manual recovery).
3. **Undo `S2`:** Close remediation PR and clean up its branch only when PR identity/ownership and expected head still match this Saga; record failure reason and preserve audit receipt.

---

## 9. R12 Verification Hold Periods & R14 Calibration / Correction Reuse

### 9.1 R12 Verification Hold & Metastable Storm (`domain/services/verification_hold.py`)
- Tracks **`cause_removed`** (fresh field-level readback confirms approved values on every attributed field, with controller revision evidence for GitOps) independently from **`symptom_resolved`** (R8 evaluator confirms availability, latency, and per-merchant indicators below recovery threshold).
- **Hold Period:** Requires continuous clean R8 evaluation for `verification_hold_seconds` (configurable; default `300s` = `5` consecutive clean 1-minute buckets via `Clock` port) before emitting `recovery_verified`. Missing coverage, a cause mismatch, or symptom regression clears `symptom_healthy_since_utc`; a cause mismatch also invalidates `cause_removed`. Emit `recovery_verified` only with current cause evidence and a completed symptom hold.
- **Metastable Retry Storm (Scenario M):** If `cause_removed=True` AND `symptom_resolved=False` AND retry amplification / queue depth stays above `metastable_retry_threshold` after cause removal → emits `metastable_storm_detected`, suppresses any rollback loop, and proposes a **held load-shedding / retry-damping step** (`AWAITING_APPROVAL`, `L2`).
- **Failed Remediation Cap (Scenario H):** If `cause_removed=True` and symptom persists without retry-storm signature past `max_remediation_attempts` (default `1` auto / `2` total), transitions `VERIFYING → ESCALATED` with full evidence bundle.

### 9.2 R14 Calibration Metrics, PIR & Concrete Correction Reuse (`application/learning_service.py`)
- **Calibration Metrics** (strictly over labelled/evaluable records; unlabelled cases excluded from precision denominator and reported explicitly; zero fabricated LLM probabilities):
  - `attribution_precision = TP_exact_cause / (TP_exact_cause + FP_wrong_cause)`
  - `correct_abstention_rate = TN_correct_abstention / (TN_correct_abstention + FN_unsupported_claim)`
  - `evidence_path_validity = resolved_evidence_links / total_cited_evidence_links`
  - Every calibration summary returns `{value, numerator, denominator, unlabelled_count, provenance, evidence_label}`.
- **Post-Incident Review (PIR):** Generated from `incident_events` via `GET /incidents/{id}/pir` (timeline in UTC+6 BST, SLI/budget consumed, attribution + evidence, refusals, verification hold, human corrections).
- **Concrete Correction Reuse (Demonstrably Changes a Later Decision):**
  - Human attribution corrections (`cause_corrected`) and plan edits (`plan_edited`) are indexed in `operator_corrections` by structured fingerprint `{service_id, response_flags, reporter, candidate_object_kind, field_pattern, symptom_signature}`.
  - On subsequent incidents, `LearningService.lookup_priors(fingerprint)` loads matching corrections and injects them as explicit, auditable priors into `RulesReasoningAdapter` (re-ranking candidates / down-weighting previously corrected false positives such as `fx-rates-cache` or updating preferred ladder step) and `LLMReasoningAdapter` context.
  - Emits `correction_reused(prior_correction_id, before_decision, after_decision)` so judges directly observe a recorded correction altering a later decision.

---

## 10. R13 Platform Self-Observability, Platform SLO, Dead-Man's Switch & §14B Alerts

- **Self-Instrumentation (`adapters/driven/observability/otel_meta.py`):** Emits OTel traces (per pipeline stage, agent tool call, LLM call), Prometheus metrics (`/metrics`), and structured JSON logs with `trace_id` & `incident_id`.
- **Platform Own SLO (`config/platform_slo.yaml`):**
  - API read availability: `99.5%` non-5xx over 30d on `/incidents`, `/slo`, `/history`, `/health`.
  - API read latency: `p95 <= 500ms` (reported with measured route, percentile, concurrency, duration, and tool method per §14B).
  - Outbox dispatch freshness: `99%` of pending commands claimed within `15s` when worker healthy.
- **Dead-Man's Switch:** Worker updates `ops_worker_heartbeat_timestamp_seconds` AND `system_heartbeats` every `10s`. Prometheus rule `absent(ops_worker_heartbeat_timestamp_seconds) or (time() - ops_worker_heartbeat_timestamp_seconds > 30)` + API watchdog fire `PLATFORM_DEADMAN_SILENT` if heartbeats stop.
- **Four Visible Service Burn Tiers (`burn_tier_evaluated`):** Evaluate each long/short pair independently and persist a `burn_tier_evaluated` event per `(evaluation_id, service, tier)` recording threshold, rates, window coverage, timestamp, and `TRIGGERED | BELOW_THRESHOLD | INSUFFICIENT_DATA`. Route both page tiers (`1h/5m @ 14.4×`, `6h/30m @ 6×`) and both ticket tiers (`24h/2h @ 3×`, `72h/6h @ 1×`); display all four decisions in the SLO UI even when notification delivery deduplicates across tiers. Missing coverage stays visible as unknown (never implies recovery). Emit alert transition and delivery events separately.
- **All Three §14B Alerts (Persisted `alert_fired` / `alert_cleared` + Prometheus Rules + Live UI):**

| Alert ID | Trigger Condition | Observation Window | Recovery Condition | Firing & Clearing Evidence |
|---|---|---|---|---|
| **`ALERT_SLO_PAGE_BURN`** | Monitored service exceeds configured dual-window page tier (`1h >= 14.4× AND 5m >= 14.4×`, or Tier 2 `6h/30m >= 6×`) with valid window coverage | Tier long/short window (`1h/5m` or `6h/30m`) | Short window drops below threshold for `5m` hold OR both windows below threshold | `alert_fired` / `alert_cleared` events + Prometheus alert state + UI banner |
| **`ALERT_WORKER_STALLED_OR_QUEUE_AGED`** | `(now - last_worker_heartbeat > 30s)` OR `(oldest_pending_outbox_age > 60s)` | `30s` heartbeat / `60s` queue age | Fresh heartbeat `< 15s` AND oldest pending outbox `< 15s` for `2` consecutive checks (`20s`) | Stop worker during chaos test while queueing action → fires; restart worker → drains & clears |
| **`ALERT_SELF_HEAL_REVERTED_ACTION`** | Observed target state reverts to pre-action bad value within watch window (`120s` Argo CD / `900s` Flux) OR GitOps revert event detected | `120s` (Argo CD) / `900s` (Flux) post-action | No out-of-band revert across watch window AND target reconciled via confirmed Git PR sync | Scenario G firing & clearing events + `ops_self_heal_reverts_total` counter |

---

## 11. R7 Live OTel Pipeline & R17 HA Serving Topology (HAProxy Active Health Checks)

### 11.1 HAProxy Active Health Checks

The selected **HAProxy (`haproxy:2.9-alpine`)** deployment actively probes `/ready` on each API instance (unlike open-source Nginx, which lacks active HTTP health checks). Measure backend ejection and end-to-end read recovery independently in the HA chaos suite.

- **Active Health Check Config (`config/haproxy.cfg`):**
  - `option httpchk GET /ready` + `http-check expect status 200` + explicit `timeout check 1s`
  - `default-server inter 2s fastinter 1s downinter 2s fall 2 rise 2 on-marked-down shutdown-sessions` → intended target backend ejection within **≤4 seconds** for a killed or DB-disconnected API instance (to be verified empirically under injected connection refusal, timeout, and DB outage).
  - `timeout connect 1s`, `timeout server 10s`, `retries 2`, `option redispatch`.
  - HAProxy stats dashboard exposed at `:8404/stats` for live judge verification.
- **Dependency-Aware Endpoints:**
  - `GET /health` → Liveness (`200` if process event loop responsive).
  - `GET /ready` → Readiness (`200` ONLY when `AuditStore.ping()` succeeds and schema version is valid; returns `503` with component breakdown if DB unreachable; returns `200` with `degraded_components: [...]` when optional telemetry/LLM is degraded so UI stays readable).

### 11.2 Docker Compose Stack (`live-obs` & `ha` profiles)
- **HA Serving (R17):** `haproxy-lb` (`:8080`, stats `:8404`) → `api-1` (`:8001`) + `api-2` (`:8002`) + independent `worker` + shared `postgres` (`16-alpine`).
- **Live Telemetry Pipeline (R7, R9, R13):** Stand-in Kolapata Pay load generator → **`otel-collector`** (`otlp` + `prometheus` receivers; `memory_limiter`, `batch`, `resource`, `transform` semconv normalizer, `tail_sampling` keeping error traces) → `prometheus`, `loki`, `tempo`.
- **GitOps Stand-In (R11):** Local bare Git repo (`dev-data/git-remote/infra-mesh.git`) + simulated Argo CD (`30s`) / Flux (`10m`) controller.

---

## 12. Architectural Traceability Matrix (R1–R17 & Scenarios A–R → Modules → Planned Tests)

> **Status Legend:** All rows below are **`PROPOSED / NOT_YET_IMPLEMENTED`** (`PENDING_ORGANIZER_DATA` where official organizer fixtures/ground truth apply).

| Req | Scenarios | Primary Modules (`src/cha_bagan/`) | Ports & Patterns Used | Planned Tests (`tests/`) | Status |
|---|---|---|---|---|---|
| **R1** | A, B, C, D | `domain/services/slo_evaluator.py`, `adapters/driven/telemetry/acl.py` | `MetricsQuery`, `AuditStore`, `Clock`; Strategy+Spec, ACL | `unit/test_acl.py`, `unit/test_slo_evaluator.py`, `replay/test_scenarios_a_to_h.py::test_a..d` | `PROPOSED` (`PENDING_ORGANIZER_DATA` official A–D) |
| **R2** | A, E, I, J, L, P | `domain/services/attribution_engine.py`, `adapters/driven/reasoning/` | `MetricsQuery`, `LogQuery`, `TraceQuery`, `ChangeEvent`, `Reasoning`; ACL | `unit/test_attribution_safety.py`, `replay/test_scenarios_a_to_h.py`, `replay/test_scenarios_i_to_p.py` | `PROPOSED` |
| **R3** | A, B, C, D, E, N, O | `domain/services/blast_radius.py` | `MetricsQuery`, `AuditStore`; Strategy | `unit/test_attribution_safety.py`, `replay/test_scenarios_a_to_h.py::test_b..e`, `replay/test_scenarios_i_to_p.py::test_n_o` | `PROPOSED` |
| **R4** | A, F, G | `domain/services/safety_chain.py` | `ChangeEvent`, `Remediation`, `Clock`; Chain of Responsibility (8 guards) | `unit/test_attribution_safety.py`, `replay/test_scenarios_a_to_h.py::test_f_g` | `PROPOSED` |
| **R5** | A, F, G | `application/incident_service.py`, `application/outbox_dispatcher.py`, `adapters/driven/persistence/` | `IncidentCommand`, `Remediation`, `AuditStore`; Command, Outbox, Receipts, Fences | `integration/test_api_validation_and_e2e.py`, `integration/test_outbox_worker.py` (Phase-B, stale-fence rejection, lease expiry & crash reconciliation) | `PROPOSED` |
| **R6** | A–H | `domain/services/lifecycle.py`, `domain/services/projector.py`, `web/` | `IncidentCommand`, `AuditStore`, `Notification`; State, Event Sourcing+CQRS | `unit/test_lifecycle.py`, `unit/test_projector.py`, `integration/test_verification_closure.py`, `replay/test_scenarios_a_to_h.py::test_h` | `PROPOSED` (`PENDING_ORGANIZER_DATA` official A–H) |
| **R7** | Live / A–P | `config/otel-collector.yaml`, `adapters/driven/telemetry/{prom,loki,tempo}_*.py` | `MetricsQuery`, `LogQuery`, `TraceQuery`; ACL, Circuit Breaker | `integration/test_otel_pipeline_faults.py` (broken `traceparent`, split sampler, dropped exemplars, 90s outage) | `PROPOSED` |
| **R8** | N, P, `M-1007` | `domain/services/r8_evaluator.py` | `MetricsQuery`, `AuditStore`; Strategy+Spec (Occurrences vs Timeslices) | `unit/test_r8_evaluator.py`, `replay/test_scenarios_i_to_p.py::test_n_p` | `PROPOSED` |
| **R9** | Live / I–P | `adapters/driven/telemetry/{prom,loki,tempo}_*.py`, `domain/services/r10_correlator.py` | `MetricsQuery`, `LogQuery`, `TraceQuery`; ACL, Bulkhead/Retry Budget | `integration/test_live_query_correlation.py`, `integration/test_live_adapter_swap.py` | `PROPOSED` |
| **R10** | C, I, J, K, L, O, P | `domain/services/r10_correlator.py`, `adapters/driven/changes/` | `ChangeEvent` (4 sources), `MetricsQuery`, `LogQuery`, `TraceQuery` | `unit/test_r10_correlator.py`, `replay/test_scenarios_i_to_p.py::test_i..l_o` | `PROPOSED` |
| **R11** | G | `domain/services/saga.py`, `adapters/driven/remediation/git_pr_saga.py` | `Remediation`, `ChangeEvent`, `AuditStore`; Command + Saga | `integration/test_git_pr_saga.py` (field conflicts, sync with mismatched fields, safe & blocked compensation, Flux prediction) | `PROPOSED` |
| **R12** | H, M | `domain/services/verification_hold.py` | `MetricsQuery`, `Remediation`, `AuditStore`, `Clock`; State, Pipes & Filters | `unit/test_verification_hold.py`, `replay/test_scenarios_i_to_p.py::test_m` | `PROPOSED` |
| **R13** | H, G, Chaos | `adapters/driven/observability/otel_meta.py`, `config/platform_slo.yaml` | `Notification`, `AuditStore`; Observer, Circuit Breaker | `integration/test_self_observability_alerts.py` (4 visible tier decisions, 3 alert lifecycles, dead-man switch & degraded mode) | `PROPOSED` |
| **R14** | P, All | `application/learning_service.py` | `AuditStore`, `Reasoning`; Event Sourcing+CQRS | `unit/test_calibration_and_pir.py` (precision/abstention/link validity + correction changes later decision) | `PROPOSED` (`PENDING_ORGANIZER_DATA` withheld ground truth) |
| **R15** | Q, R, All | `domain/models/agent.py`, `application/{agent_runner,timeout_sweeper,incident_service}.py` | `IncidentCommand`, `Reasoning`, `AuditStore`, `Clock`; Pipes & Filters, State | `integration/test_agent_hitl_and_kill_switch.py` (typed step round trip, 8 checkpoints, 1-step kill switch, approval-expiry races, takeover & resume) | `PROPOSED` |
| **R16** | Q, R | `domain/services/guardrails.py`, `adapters/driven/reasoning/{output_acl,fault_reasoning}.py` | `Reasoning`, `Remediation`; ACL, Chain of Responsibility | `replay/test_scenarios_q_r.py` (Scenario Q injection + §0.1 text; Scenario R malformed JSON/fake ID/policy/5× loop) | `PROPOSED` |
| **R17** | A–R Chaos | `config/haproxy.cfg`, `adapters/driven/persistence/postgres_store.py`, `composition/container.py` | `IncidentCommand`, `AuditStore`; Transactional Outbox, Active Health Checks | `chaos/test_ha_kill_chaos.py` (kill `api-1`, worker, Collector, LLM mid-incident; measured ejection & concurrent replay) | `PROPOSED` |
| **§19** | All | `composition/`, `tests/architecture/test_hexagonal_boundaries.py`, `docs/adrs/`, `docs/c4/` | All 10 ports, all 10 patterns, strict import allowlist | `architecture/test_hexagonal_boundaries.py`, `contract/test_port_contracts.py` | `PROPOSED` |

---

## 13. Required §19 Documentation Artifacts (`docs/adrs/`, `docs/c4/` — `PROPOSED`)

1. **`ADR-001`:** Hexagonal Architecture, Dedicated Composition Root & Import-Allowlist Enforcement.
2. **`ADR-002` (Mandatory §19):** GitOps Conflict Avoidance, Field-Level Revert Patching & Guarded Compensable Git PR Saga.
3. **`ADR-003` (Mandatory §19):** External Code Guardrails Outside the Model (5 Layers, Typed Agent Steps, Untrusted Data, Autonomy & Kill Switch).
4. **`ADR-004`:** Event Sourcing, Transactional Outbox, Fenced Permits, Durable Action Receipts & Crash Reconciliation.
5. **`ADR-005`:** §17 Corrected SLO Arithmetic, Multi-Window Coverage, R12 Live Readback/Hold Periods & HAProxy Active Health Failover.
6. **`docs/c4/context.md` & `docs/c4/container.md`:** C4 Context and Container Mermaid diagrams synchronized with this architecture.
