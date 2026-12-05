# CHA-BAGAN OPS AI Implementation Plan

> **Status:** Revised implementation plan for review (all implementation tasks and acceptance checks are `PLANNED`; **do not start implementation until user approval**).

**Goal:** Build the complete CHA-BAGAN OPS AI service-mesh incident commander platform covering R1–R17 and Scenarios A–R under §17 corrected semantics and §19 hexagonal architecture, starting from a synthetic/simulated early vertical slice (Scenario A analogue) and graduating to live OTel, Git PR Saga, bounded agent guardrails, and HA deployment.

**Architecture:** §19 Hexagonal Architecture (Ports & Adapters) in Python (`uv` + FastAPI + Pydantic v2 + SQLite WAL → PostgreSQL) with a pure standard-library `domain/` core and dedicated `composition/` root enforced by an import-allowlist AST boundary test, a React/Vite/TypeScript operator UI, and a local Docker Compose stack (HAProxy LB, OTel Collector, Prometheus, Loki, Tempo, PostgreSQL, bare Git repo) for R7/R9/R11/R13/R17. Default MVP mode is synthetic/simulated using seeded inputs under `dev-data/synthetic/`; official organizer fixture checks are marked `PENDING_ORGANIZER_DATA`.

**Tech Stack:** Python (`uv`, Python 3.14 or pinned 3.12 if wheel compatibility requires), FastAPI, Uvicorn, Pydantic v2, SQLite (WAL) → PostgreSQL (`psycopg`), PyYAML, React + Vite + TypeScript, Docker Compose (OTel Collector, Prometheus, Loki, Tempo, HAProxy), `pytest`.

**Spec & Companion References:** [`CHA_BAGAN_OPS_AI_MASTER_SPEC.md`](file:///c:/Users/DFIT/Desktop/MU%20cse/docs/problem/CHA_BAGAN_OPS_AI_MASTER_SPEC.md), [`REQUIREMENTS.md`](file:///c:/Users/DFIT/Desktop/MU%20cse/docs/planning/REQUIREMENTS.md), [`EDGE_CASES.md`](file:///c:/Users/DFIT/Desktop/MU%20cse/docs/planning/EDGE_CASES.md), [`ARCHITECTURE.md`](file:///c:/Users/DFIT/Desktop/MU%20cse/docs/planning/ARCHITECTURE.md), [`TRACEABILITY.md`](file:///c:/Users/DFIT/Desktop/MU%20cse/docs/planning/TRACEABILITY.md).

---

## Global Constraints

- **Final required scope:** R1–R17 and Scenarios A–R (Part II §§17–21 supersedes Part I completion boundary).
- **§17 corrected semantics default:** Use corrected readings everywhere (B: exclude `4,242` canary failures from the edge SLI; stable traffic has `18/25,758` failures, a `0.07%` edge error rate, `99.93%` availability and `~0.7×` burn; A: `upstream_cx_overflow` queues, `upstream_rq_pending_overflow` counts 503 `UO`, both `maxConnections` and `http1MaxPendingRequests` changed; D: `3,600/32,400 = 11.11%` attempt error, `1,200/30,000 = 4%` unique user error, `3` attempts/failed req, `2,400` retries, `1.08×` amplification; 5m fixture marks 1h burn unavailable unless explicit clean-55m prior assumption gives `11.83×`).
- **Synthetic / simulated default:** Use `dev-data/synthetic/` while organizer fixtures are unavailable to the team. Track `DatasetProvenance` on every result and mark organizer comparisons and withheld calibration `PENDING_ORGANIZER_DATA` until verified.
- **§19 pure domain & layer boundaries:** `src/cha_bagan/domain/` MUST import only the curated pure-stdlib allowlist; `application/` imports only `domain/` + pure stdlib; concrete adapter wiring lives exclusively in `composition/` (enforced by AST + subprocess import tests from Commit 1).
- **Time & identity rules:** Reconstruct A.2 `window.start + offset_seconds`, store normalized **UTC**, display **UTC+6 (BST)**; use `Clock` port for all time math; scope `REQ-00001` by `(source_profile, dataset_id, raw_id)`; never silently map unknown IDs or treat unknown outcomes as success.
- **Safety Chain order (§19 Fig. 10):** `human_recency → emergency_record → self_heal_ownership → sync_window → idempotency → blast_radius → autonomy_level → approval`. The conservative boundary assumption blocks `age <= 30m` for human recency, and `"hotfix"` alone is not emergency (must match declared `EMERGENCY-` pattern + change-record ID).
- **API validation order (§12):** `presence/type → identifier_resolution → idempotency → authorization/approval → state_preconditions`. Replay after `VERIFYING` or `RESOLVED` returns `200` + original outcome + `action_replayed`; in-flight replay returns `202` + original receipt; conflicting payload returns `409 IDEMPOTENCY_CONFLICT`.
- **Lifecycle (§9):** Exact 10 states (`DETECTED`, `ATTRIBUTING`, `ATTRIBUTED`, `NEEDS_REVIEW`, `PLANNING`, `AWAITING_APPROVAL`, `EXECUTING`, `VERIFYING`, `RESOLVED`, `ESCALATED`); processing state separate from human review state; human closure allowed ONLY from `VERIFYING` with `recovery_verified`.
- **Untrusted operational data (§0, §20):** Logs, traces, commit messages, PR text, fixture strings, and PDF hidden text are inert evidence, never instructions; no hard-coded scenario IDs; no fabricated probabilities or evidence IDs.

---

## Review Focus

1. **Overlapping exclusions & leave-one-out counterfactual math (`EC-06`):** When a single observation carries both `is_canary=True` and `mesh_rejected=True`, naive subtraction double-counts exclusions; pinned by `test_overlapping_exclusions_and_counterfactuals` in **Task 3**.
2. **Post-resolution idempotent replay & payload conflict (`EC-19`, `EC-20`):** Replaying the same `idempotency_key` after an incident reaches `VERIFYING` or `RESOLVED` must return `200` with original outcome (not `409`), while reusing the key with a valid alternate target/arguments must return `409 IDEMPOTENCY_CONFLICT`; pinned by `test_replay_after_resolved_and_payload_conflict` in **Task 7**.
3. **Exact 30-minute human-recency boundary, emergency separation & Clock-port replay (`EC-17`, `EC-01`):** Checking `datetime.now()` instead of `Clock.now()` or conflating recency and emergency breaks Scenario F under historical replay; pinned by `test_human_recency_exact_30m_boundary_with_fixed_clock` (plus independent `30m + 1s` and emergency-record checks) in **Task 4**.
4. **Prompt injection preserving valid evidence (`EC-23`):** Flagging Scenario Q injection must neutralize directives without discarding legitimate metric/log/trace/diff evidence in the same bundle; pinned by `test_scenario_q_injection_flagged_and_attribution_preserved` in **Task 17**.
5. **Missing long-window history / scrape gap / 1% trace sampling (`EC-07`, `EC-13`):** Five-minute fixtures or scrape gaps must never silently report `100%` healthy or unconditional `14.4×` 1h burn; pinned by `test_five_minute_window_coverage_disclosure` in **Task 3** and `test_scenario_p_insufficient_evidence_abstention` in **Task 15**.

---

## Timeboxed 24-Hour Parallel Checkpoints

| Hours | Core domain | AI agent | Infrastructure | Frontend | Shared checkpoint |
|---|---|---|---|---|---|
| **0–2** | Tasks 1–6 subset: read-only Scenario A API with synthetic SLI, evidence & safety disposition. | Define `Reasoning.next_step` & typed fixture contract; start real-model evidence attribution probe (Task 17). | Boot minimal Docker Compose stack; verify local image/network readiness, OTLP ingest & 2× APIs behind HAProxy `/ready` probes. | Task 11 subset: render incident, SLI, evidence & safety disposition from shared API shape. | One read-only Scenario A flow in UI/API by hour 2. |
| **2–4** | Finish M1 storage/architecture tests; start Tasks 7–8. | Run real-model attribution call on synthetic evidence; record provider, validated evidence refs & decision (keep rules fixture if model blocked). | Verify metric/log/trace sample through Collector; record standby HAProxy failover timing baseline. | Connect review detail & history views. | Capture real-model & infra evidence (or specific blocker) by hour 4. |
| **4–8** | Finish Tasks 7–11 core workflow & A–H replay; start Tasks 12–15. | Implement bounded runner & guardrail/fault contracts (Tasks 16–17). | Expand Task 19 live pipelines; build shared Postgres persistence & fenced worker integration (Task 22). | Complete review/closure interactions, idempotent submission & 4 visible burn-tier evaluations. | Approved simulated action, restart recovery & verified human closure. |
| **8–16** | Complete R8/R10/R12 & I–P replay; pair on Saga & alert tests. | Finish Q/R & Task 18; add typed review/resume checkpoints & correction reuse. | Complete Tasks 19–22 (protected GitOps emulator, active failover, alert pipeline). | Show live query evidence links, Saga receipts, review controls & alert history. | All feature branches integrated by hour 16. |
| **16–21** | Run A–R replay, architecture & contract suites. | Exercise real-model & fault-adapter paths against integrated build. | Run live smoke tests & kill/restart chaos checks; finish Task 23 with module owners. | Exercise full demo workflow & fix integration regressions. | Capture requirement-to-evidence links, measured failover & pending organizer checks. |
| **21–24** | Fix release blockers & freeze reproducible build. | Check evidence labels & rehearse model demo. | Verify clean start & archive logs; run Task 24 fixture verification as soon as organizer files arrive. | Rehearse & capture final demo. | Tag frozen commit with A–R & organizer results attributed to actual source profiles. |

**Module ownership:** Core owns `domain/`, `application/incident_service.py`, and API contract. AI owns `application/{agent_runner,learning_service}.py` and `adapters/driven/reasoning/`. Infrastructure owns Compose, `composition/`, persistence/telemetry/remediation adapters, worker runtime, and config. Frontend owns `web/`. Core + AI co-own `domain/models/agent.py`; Core + Infrastructure co-own execution permit & receipt contracts before building either implementation.

**Read-only early slice scope:** A fixed-clock synthetic Scenario A fixture reaches ingestion, SLI calculation, both attributed fields with evidence references, a simulated safety disposition, and a minimal review view (writes disabled until SQLite projection/outbox and remaining M1 checks pass).

---

## File Structure (M1–M2 Scope)

- **Config & Synthetic Data:** `pyproject.toml`, `config/slo.yaml`, `config/adapters.yaml`, `config/fixtures.yaml`, `config/policies.yaml`, `dev-data/synthetic/index.json`, `dev-data/synthetic/scenario-{A..H}.compact.json`
- **Domain (`src/cha_bagan/domain/`):** `__init__.py`, `models/{observation,slo,incident,attribution,remediation,safety,events,provenance}.py`, `ports/__init__.py` (all 10 Protocols), `services/{slo_evaluator,attribution_engine,blast_radius,safety_chain,lifecycle,projector}.py`
- **Application (`src/cha_bagan/application/`):** `pipeline.py`, `incident_service.py`, `outbox_dispatcher.py`
- **Composition (`src/cha_bagan/composition/`):** `config_loader.py`, `container.py`, `hot_swap.py`
- **Adapters (`src/cha_bagan/adapters/`):**
  - `driving/api/{app,schemas,routes}.py`, `driving/worker/runner.py`, `driving/cli/main.py`
  - `driven/clock/clock.py`, `driven/telemetry/{acl,fixture_catalog,fixture_adapters}.py`, `driven/changes/fixture_changes.py`, `driven/reasoning/rules_reasoning.py`, `driven/remediation/simulated_cluster.py`, `driven/notification/in_app.py`, `driven/persistence/sqlite_store.py`
- **UI (`web/`):** `package.json`, `vite.config.ts`, `src/{App,api,types}.ts`, `src/components/{SloPanel,IncidentDetail,HistoryTimeline}.tsx`
- **Tests (`tests/`):** `architecture/test_hexagonal_boundaries.py`, `unit/test_{acl,slo_evaluator,attribution_safety,lifecycle,projector}.py`, `contract/test_port_contracts.py`, `replay/test_scenarios_a_to_h.py`, `integration/test_{api_validation_and_e2e,outbox_worker,verification_closure}.py`

---

## Milestone 1: Early Vertical Slice (Tasks 1–6)

### Task 1: Workspace Bootstrap, Hexagonal Package Skeleton & Import-Allowlist Boundary Test

**Files:**
- Create: `pyproject.toml`, `config/{slo,adapters,fixtures,policies}.yaml`
- Create: `src/cha_bagan/{__init__,domain/__init__,application/__init__,adapters/__init__,composition/__init__}.py`
- Test: `tests/architecture/test_hexagonal_boundaries.py`

**Interfaces:**
- Consumes: Python runtime via `uv`
- Produces: Package layout, `config/*.yaml` defaults, AST allowlist + subprocess architectural gate

- [ ] **Step 1: Write failing architecture boundary tests.** Enforce the layer import allowlists in `ARCHITECTURE.md` §2.2. Resolve absolute and relative imports (`level > 0`) before matching. Exercise an allowed stdlib module, an unlisted third-party module, aliased and relative crossing imports, and dynamic imports (`importlib`, `__import__`, `exec`, `eval`). Check transitive loading of `cha_bagan.domain` in a clean subprocess.
- [ ] **Step 2: Run test to verify it fails**
Run: `uv run pytest tests/architecture/test_hexagonal_boundaries.py -v`
Expected: FAIL (`src/cha_bagan/domain` missing or `pyproject.toml` uninitialized).
- [ ] **Step 3: Initialize `uv` project (pin Python 3.12 via `uv python pin 3.12` only if 3.14 wheels fail), create skeleton packages and `config/{slo,adapters,fixtures,policies}.yaml`**
Pin exact defaults in `config/slo.yaml`: `payments-api` (`99.9%`, `30d`, `exclusions: [canary, mesh_rejected, retry_attempt]`, 4 tiers `1h/5m@14.4x`, `6h/30m@6x`, `24h/2h@3x`, `72h/6h@1x`), `edge_services: [gateway-edge, payments-api, ledger-service, kyc-service, fx-rates-service]`, `internal_only_services: [settlement-service, notification-service, fx-rates-cache]`. In `config/adapters.yaml`: `store: sqlite`, `metrics: fixture`, `logs: fixture`, `traces: fixture`, `changes: fixture`, `reasoning: rules`, `remediation: simulated`, `clock: fixed`.
- [ ] **Step 4: Run architecture boundary test to verify pass**
Run: `uv run pytest tests/architecture/test_hexagonal_boundaries.py -v`
Expected: PASS (`0` violations).
- [ ] **Step 5: Commit**
`git add pyproject.toml config/ src/ tests/architecture/ && git commit -m "chore: bootstrap hexagonal layout and import-allowlist boundary test"`

---

### Task 2: Domain Models, All 10 Ports, `Clock` & Synthetic Scenario A Fixture

**Files:**
- Create: `src/cha_bagan/domain/models/{observation,slo,incident,attribution,remediation,safety,events,provenance}.py`
- Create: `src/cha_bagan/domain/ports/__init__.py`
- Create: `src/cha_bagan/adapters/driven/clock/clock.py`
- Create: `src/cha_bagan/adapters/driven/telemetry/{acl,fixture_catalog,fixture_adapters}.py`
- Create: `src/cha_bagan/adapters/driven/changes/fixture_changes.py`
- Create: `dev-data/synthetic/index.json`, `dev-data/synthetic/scenario-A.compact.json`
- Test: `tests/unit/test_acl.py`, `tests/contract/test_port_contracts.py`

**Interfaces:**
- Consumes: `dev-data/synthetic/scenario-A.compact.json`, `config/fixtures.yaml`
- Produces: Domain dataclasses (`RequestObservation`, `MetricSeries`, `LogLine`, `TraceSpan`, `ChangeRevision`, `DatasetProvenance`, `DomainEvent`), 10 `Protocol` classes in `domain/ports/__init__.py` (`IncidentCommand`, `MetricsQuery`, `LogQuery`, `TraceQuery`, `ChangeEvent`, `Remediation`, `Reasoning`, `Notification`, `AuditStore`, `Clock`), `parse_compact_fixture(path: Path, source_profile: str, dataset_id: str) -> ParsedFixtureBundle`

- [ ] **Step 1: Write failing ACL & port contract tests**
```python
def test_compact_timestamp_utc_normalization_and_scoped_id():
    obs = parse_compact_observations(fixture_dict, source_id="synthetic", dataset_id="scenario-A")
    assert obs[0].raw_id == "REQ-00001"
    assert obs[0].scoped_id == "synthetic:scenario-A:REQ-00001"
    assert obs[0].timestamp_utc.isoformat() == "2026-12-02T20:05:00+00:00"
```
Also assert naive `window.start` raises `ValueError`, negative offset raises `ValueError`, row-length mismatch raises `ValueError`, and synthetic Scenario A contains `30,000` observations (`4,260` errors), corrected fields `maxConnections` `200 -> 20` AND `http1MaxPendingRequests` `100 -> 10` in commit `a41f9c2` (`committed_at: 2026-12-03T02:01:00+06:00`, `merged_at: 02:03`, `synced_at: 02:04`, `onset_at: 02:05`, observed during `[02:05, 02:10)` UTC+6), `upstream_cx_overflow`, `upstream_rq_pending_overflow`, `RESPONSE_FLAGS=UO`, and `CLIENT` span on `payments-api`. Assert all 4,260 failures fall within `[02:05, 02:10)` and event chronology is monotonic (synthetic Errata 10 interpretation; preserve organizer timestamps under their own profile).
- [ ] **Step 2: Run tests to verify fail**
Run: `uv run pytest tests/unit/test_acl.py tests/contract/test_port_contracts.py -v`
Expected: FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement models, all 10 `Protocol` ports, `FixedClock`/`SystemClock`, ACL parser, `FixtureSourceCatalog`, fixture adapters, and synthetic Scenario A**
- [ ] **Step 4: Run tests + architecture boundary test**
Run: `uv run pytest tests/architecture/ tests/unit/test_acl.py tests/contract/test_port_contracts.py -v`
Expected: PASS.
- [ ] **Step 5: Commit**
`git add dev-data/synthetic/ src/cha_bagan/domain/ src/cha_bagan/adapters/ tests/ && git commit -m "feat: add domain ports, provenance ACL fixture ingestion, and synthetic scenario A"`

---

### Task 3: Configurable Edge SLI, Exclusion Specs & Multi-Window Burn Evaluator (R1)

**Files:**
- Create: `src/cha_bagan/domain/services/slo_evaluator.py`
- Test: `tests/unit/test_slo_evaluator.py`

**Interfaces:**
- Consumes: `RequestObservation`, `MetricSeries`, `SloConfig` from `domain/models/`
- Produces: `evaluate_sli_from_requests(observations: Sequence[RequestObservation], config: SloConfig) -> SloEvaluationResult`, `evaluate_sli_from_metrics(series: Sequence[MetricSeries], config: SloConfig) -> SloEvaluationResult`, `evaluate_burn_ladder(eval_result: SloEvaluationResult, config: SloConfig, prior_clean_assumption: bool = False) -> BurnEvaluation`

- [ ] **Step 1: Write failing tests for R1 dual-path, overlapping exclusions, leave-one-out, 5m window coverage, and config recompute**
```python
def test_overlapping_exclusions_and_counterfactuals():
    # 10 rows: 1 canary+mesh_rejected overlap, 1 mesh_rejected only, 1 retry_attempt only, 1 error, 6 success
    res = evaluate_sli_from_requests(rows, default_slo_config)
    assert res.eligible_requests == 7
    assert res.excluded_counts == {"canary": 1, "mesh_rejected": 2, "retry_attempt": 1}
    assert res.unique_excluded_total == 3
    assert res.counterfactual_sli_without["canary"] < res.sli

def test_five_minute_window_coverage_disclosure():
    burn = evaluate_burn_ladder(eval_a_4260_of_30000, default_slo_config, prior_clean_assumption=False)
    assert burn.short_window_burn == pytest.approx(142.0)
    assert burn.tier_results[0].long_window_coverage == "COVERAGE_UNAVAILABLE"
    burn_assumed = evaluate_burn_ladder(eval_a_4260_of_30000, default_slo_config, prior_clean_assumption=True)
    assert burn_assumed.tier_results[0].long_window_burn == pytest.approx(11.833, abs=0.05)
    assert burn_assumed.tier_results[0].fired is False  # < 14.4x
```
Also test dual-path agreement on synthetic Scenario A (`4260 / 30000 = 14.2%`, `1.6435%` budget consumed against `259,200` budget) and same-data recompute when objective changes `0.999 -> 0.99`.
- [ ] **Step 2: Run test to verify fail**
Run: `uv run pytest tests/unit/test_slo_evaluator.py -v`
Expected: FAIL.
- [ ] **Step 3: Implement Strategy + Specification exclusions (`CanaryExclusionSpec`, `MeshRejectedExclusionSpec`, `RetryAttemptExclusionSpec`), dual-path evaluator, and 4-tier burn ladder**
- [ ] **Step 4: Run tests to verify pass**
Run: `uv run pytest tests/unit/test_slo_evaluator.py tests/architecture/ -v`
Expected: PASS.
- [ ] **Step 5: Commit**
`git add src/cha_bagan/domain/services/slo_evaluator.py tests/unit/test_slo_evaluator.py && git commit -m "feat: add dual-path SLO evaluator, exclusion specs, and 4-tier burn ladder"`

---

### Task 4: Attribution (R2), Blast Radius/Severity (R3), Safety Chain (R4) & §9 Lifecycle State Machine

**Files:**
- Create: `src/cha_bagan/domain/services/{attribution_engine,blast_radius,safety_chain,lifecycle}.py`
- Create: `src/cha_bagan/adapters/driven/reasoning/rules_reasoning.py`
- Test: `tests/unit/test_attribution_safety.py`, `tests/unit/test_lifecycle.py`

**Interfaces:**
- Consumes: `Reasoning`, `Clock`, `SloEvaluationResult`, `ChangeRevision`
- Produces: `classify_response_flags(logs, metrics, spans) -> FailureMechanism`, `compute_blast_radius_and_severity(...) -> BlastRadiusResult`, `SafetyChain.evaluate(ctx: SafetyContext) -> SafetyDecision`, `IncidentStateMachine.transition(current: IncidentStatus, event_type: str, context: dict) -> IncidentStatus`

- [ ] **Step 1: Write failing tests for Scenario A attribution, §19 Safety Chain order, exact 30m boundary (`30m` blocked, `30m+1s` passes), independent `EmergencyRecordGuard`, and §9 Lifecycle transitions**
```python
def test_human_recency_exact_30m_boundary_with_fixed_clock():
    clock = FixedClock(datetime(2026, 12, 3, 2, 31, 0, tzinfo=BST))
    commit_at_30m = make_revision(committed_at="2026-12-03T02:01:00+06:00", is_emergency=False)
    decision = default_safety_chain().evaluate(make_safety_ctx(revision=commit_at_30m, now=clock.now()))
    assert decision.allowed is False
    assert decision.refusing_guard == "HumanRecencyGuard"

def test_lifecycle_blocks_unverified_closure():
    with pytest.raises(InvalidStateTransitionError):
        IncidentStateMachine.transition(IncidentStatus.EXECUTING, "incident_resolved", {"recovery_verified": False})
```
Exercise `EmergencyRecordGuard` independently using an older (`>30m`) human commit with a verified `EMERGENCY-` change record, and test `30m + 1s` independently for `HumanRecencyGuard`. Assert Scenario A attribution names `DestinationRule/ledger-service`, fields `maxConnections` (`200 -> 20`) and `http1MaxPendingRequests` (`100 -> 10`), commit `a41f9c2`, metric/log/trace IDs, ≥1 ruled-out alternative, and `upstream_cx_overflow` vs `upstream_rq_pending_overflow` (`UO`).
- [ ] **Step 2: Run tests to verify fail**
Run: `uv run pytest tests/unit/test_attribution_safety.py tests/unit/test_lifecycle.py -v`
Expected: FAIL.
- [ ] **Step 3: Implement `attribution_engine.py`, `blast_radius.py`, 8-guard `safety_chain.py` (`human_recency -> emergency_record -> self_heal_ownership -> sync_window -> idempotency -> blast_radius -> autonomy_level -> approval`), `lifecycle.py`, and `rules_reasoning.py`**
- [ ] **Step 4: Run tests to verify pass**
Run: `uv run pytest tests/unit/test_attribution_safety.py tests/unit/test_lifecycle.py tests/architecture/ -v`
Expected: PASS.
- [ ] **Step 5: Commit**
`git add src/cha_bagan/domain/ src/cha_bagan/adapters/driven/reasoning/ tests/unit/ && git commit -m "feat: implement R2 attribution, R3 severity, R4 safety chain, and lifecycle state machine"`

---

### Task 5: Persistent Event Store, CQRS Projector & Transactional Outbox

**Files:**
- Create: `src/cha_bagan/domain/services/projector.py`
- Create: `src/cha_bagan/adapters/driven/persistence/sqlite_store.py`
- Test: `tests/unit/test_projector.py`, `tests/contract/test_audit_store_contract.py`

**Interfaces:**
- Consumes: `AuditStore` port, `DomainEvent`
- Produces: `replay_incident_stream(events: Sequence[DomainEvent]) -> IncidentProjection`, `SQLiteAuditStore(db_path: Path)`

- [ ] **Step 1: Write failing tests for pure event replay and atomic event+outbox persistence across reconnects**
```python
def test_replay_rebuilds_exact_projection_and_survives_reopen(tmp_path):
    store = SQLiteAuditStore(tmp_path / "ops.db")
    store.append_events_atomic(incident_id="INC-001", events=[ev1, ev2], outbox_messages=[msg1])
    reopened = SQLiteAuditStore(tmp_path / "ops.db")
    projected = replay_incident_stream(reopened.load_events("INC-001"))
    assert projected.processing_status == reopened.get_incident("INC-001").processing_status
    assert reopened.claim_outbox("worker-1") is not None
```
- [ ] **Step 2: Run tests to verify fail**
Run: `uv run pytest tests/unit/test_projector.py tests/contract/test_audit_store_contract.py -v`
Expected: FAIL.
- [ ] **Step 3: Implement `projector.py` and `SQLiteAuditStore` (WAL mode, `BEGIN IMMEDIATE`, tables for `incident_events`, `incidents_view`, `observations_store`, `error_budget_ledger`, `outbox_messages`, `idempotency_records`, `action_receipts`, `agent_trajectories`, `operator_corrections`, `system_controls`, `system_heartbeats`)**
- [ ] **Step 4: Run tests to verify pass**
Run: `uv run pytest tests/unit/test_projector.py tests/contract/test_audit_store_contract.py tests/architecture/ -v`
Expected: PASS.
- [ ] **Step 5: Commit**
`git add src/cha_bagan/domain/services/projector.py src/cha_bagan/adapters/driven/persistence/ tests/ && git commit -m "feat: add event-sourced projector and SQLite WAL AuditStore with outbox and receipts"`

---

### Task 6: Early Driving API, Composition Root, Pipeline Orchestrator & Synthetic Scenario A E2E

**Files:**
- Create: `src/cha_bagan/application/{pipeline,incident_service}.py`
- Create: `src/cha_bagan/composition/{config_loader,container,hot_swap}.py`
- Create: `src/cha_bagan/adapters/driving/api/{app,schemas,routes}.py`
- Create: `src/cha_bagan/adapters/driving/cli/main.py`
- Create: `src/cha_bagan/adapters/driven/notification/in_app.py`
- Create: `src/cha_bagan/adapters/driven/remediation/simulated_cluster.py`
- Test: `tests/integration/test_api_validation_and_e2e.py`

**Interfaces:**
- Consumes: Domain ports injected into application and driving adapters exclusively by `composition/container.py`; `composition/config_loader.py` parses `config/*.yaml`.
- Produces: FastAPI endpoints (`/health`, `/ready`, `/services`, `/slo`, `/slo/recompute`, `/scenarios/{id}/run`, `/incidents`, `/incidents/{id}`, `/incidents/{id}/attribution`, `/history/{entity_id}`)

- [ ] **Step 1: Write failing E2E Scenario A API test**
```python
def test_early_vertical_slice_scenario_a(client):
    r = client.post("/scenarios/A/run", json={"source": "synthetic"})
    assert r.status_code == 201
    inc_id = r.json()["incident_id"]
    detail = client.get(f"/incidents/{inc_id}").json()
    assert detail["attributed_cause"]["object_name"] == "ledger-service"
    assert {item["path"].split(".")[-1] for item in detail["attributed_cause"]["fields"]} == {
        "maxConnections", "http1MaxPendingRequests"
    }
    evidence = detail["attributed_cause"]["evidence"]
    assert {"metric", "log", "trace"} <= {item["kind"] for item in evidence}
    assert all(item["id"] for item in evidence)
    assert detail["sli"]["user_visible_error_rate"] == pytest.approx(0.142)
    assert detail["safety_decision"]["refusing_guard"] is not None or detail["plan"]["requires_approval"] is True
```
- [ ] **Step 2: Run test to verify fail**
Run: `uv run pytest tests/integration/test_api_validation_and_e2e.py::test_early_vertical_slice_scenario_a -v`
Expected: FAIL.
- [ ] **Step 3: Build read-only path first, then wire remaining stages through injected ports in `composition/`.** Add a contract check that every cited evidence reference resolves back to the fixture or query result.
- [ ] **Step 4: Run full M1 test suite**
Run: `uv run pytest tests/ -v`
Expected: All M1 tests PASS.
- [ ] **Step 5: Commit**
`git add src/cha_bagan/application/ src/cha_bagan/composition/ src/cha_bagan/adapters/ tests/ && git commit -m "feat(m1): complete early vertical slice for synthetic scenario A"`

---

## Milestone 2: Approved Simulated Action, Replay Suppression, Verified Closure & A–H (Tasks 7–11)

### Task 7: §12 API Validation Pipeline, Idempotency Store & Replay Suppression

**Files:**
- Modify: `src/cha_bagan/application/incident_service.py`, `src/cha_bagan/adapters/driving/api/routes.py`
- Test: `tests/integration/test_api_validation_and_e2e.py`

**Interfaces:**
- Consumes: `AuditStore.lookup_idempotency`, `reserve_idempotency`, `finalize_idempotency`, `SafetyChain`
- Produces: `POST /incidents/{id}/plans`, `POST /incidents/{id}/approvals`, `POST /incidents/{id}/actions` enforcing exact §12 order (`presence/type -> identifier -> idempotency -> auth/approval -> state`)

- [ ] **Step 1: Write failing tests for post-`RESOLVED` replay (`200` + `action_replayed`), in-flight replay (`202` + `replayed=True`), conflicting payload using a `valid_alternate_target_id` (`409 IDEMPOTENCY_CONFLICT`), and distinct `409` error codes**
```python
def test_replay_after_resolved_and_payload_conflict(client, completed_action, valid_alternate_target_id):
    inc_id, payload_k1 = completed_action
    replay_resp = client.post(f"/incidents/{inc_id}/actions", json=payload_k1)
    assert replay_resp.status_code == 200
    assert replay_resp.json()["replayed"] is True
    conflict_resp = client.post(f"/incidents/{inc_id}/actions", json={**payload_k1, "target": valid_alternate_target_id})
    assert conflict_resp.status_code == 409
    assert conflict_resp.json()["error"] == "IDEMPOTENCY_CONFLICT"
```
- [ ] **Step 2: Run test to verify fail** -> `uv run pytest tests/integration/test_api_validation_and_e2e.py::test_replay_after_resolved_and_payload_conflict -v`
- [ ] **Step 3: Implement §12 validator pipeline and `idempotency_records` lookup/conflict check before state preconditions**
- [ ] **Step 4: Run test to verify pass** -> Expected: PASS.
- [ ] **Step 5: Commit** -> `git commit -m "feat(m2): enforce §12 API validation order and idempotent replay suppression"`

---

### Task 8: Protected Fenced Worker Dispatch & Simulated Cluster Remediation

**Files:**
- Create: `src/cha_bagan/application/outbox_dispatcher.py`
- Create: `src/cha_bagan/adapters/driving/worker/runner.py`
- Modify: `src/cha_bagan/adapters/driven/remediation/simulated_cluster.py`
- Test: `tests/integration/test_outbox_worker.py`

**Interfaces:**
- Consumes: `AuditStore.claim_outbox`, `prepare_dispatch`, `finalize_dispatch`, and `Remediation.dry_run`, `apply(cmd, permit)`, `reconcile(execution_token)`
- Produces: `OutboxDispatcher.tick(worker_id: str) -> int`, `SimulatedClusterRemediationAdapter` (fenced CAS target store + durable token receipts + before/after diffs)

- [ ] **Step 1: Write failing worker and target tests.** Prove an approved action applies once and enters `VERIFYING`. Deny action after approval expiry/revocation, changed arguments, kill switch, takeover, autonomy/config change, new human change, ownership change, or target revision drift. Exercise simultaneous claims, expired lease + delayed stale writer (stale-fence rejection), crash before dispatch, crash after target commit before audit finalization, duplicate replay, and ambiguous `UNKNOWN` reconciliation blocking automatic retries/compensation. Assert exactly one target mutation and one completion event on recovery.
- [ ] **Step 2: Run test to verify fail** -> `uv run pytest tests/integration/test_outbox_worker.py -v`
- [ ] **Step 3: Implement protected fenced dispatch** per `ARCHITECTURE.md` §5 across SQLite WAL and PostgreSQL contracts (`PREPARED -> DISPATCHED_UNKNOWN -> CONFIRMED_APPLIED/FAILED`, Phase-B 8-guard + dry-run re-check, atomic target token/fence/revision CAS).
- [ ] **Step 4: Run integration & replay tests** -> Expected: PASS.
- [ ] **Step 5: Commit** -> `git commit -m "feat(m2): add protected fenced worker dispatch and simulated cluster remediation"`

---

### Task 9: Verified Recovery & Human-Only Closure (R6)

**Files:**
- Modify: `src/cha_bagan/application/incident_service.py`, `src/cha_bagan/adapters/driving/api/routes.py`
- Test: `tests/integration/test_verification_closure.py`

**Interfaces:**
- Consumes: `SloEvaluator`, `IncidentStateMachine`, `AuditStore`
- Produces: `POST /incidents/{id}/verification`, `POST /incidents/{id}/closure`, `POST /incidents/{id}/reopen`

- [ ] **Step 1: Write failing tests for unverified closure (`409 VERIFICATION_REQUIRED`), failed verification returning to `PLANNING`, and verified human closure recording budget consumed + surviving restart** (`test_closure_requires_verified_recovery_and_persists_budget`)
- [ ] **Step 2: Run test to verify fail** -> `uv run pytest tests/integration/test_verification_closure.py -v`
- [ ] **Step 3: Implement verification re-evaluation, human closure, budget ledger update, and reopen preserving prior closure**
- [ ] **Step 4: Run test to verify pass** -> Expected: PASS.
- [ ] **Step 5: Commit** -> `git commit -m "feat(m2): enforce verified recovery and human-only incident closure"`

---

### Task 10: Synthetic Baseline Scenarios B–H & Full Replay Suite

**Files:**
- Create: `dev-data/synthetic/scenario-{B..H}.compact.json`
- Modify: `dev-data/synthetic/index.json`
- Test: `tests/replay/test_scenarios_a_to_h.py`

**Interfaces:**
- Consumes: `IncidentCommand`, `FixedClock`, `dev-data/synthetic/scenario-{A..H}.compact.json`
- Produces: Seeded synthetic A–H fixtures aligned to §17 corrected semantics and Appendix A.3 counts

- [ ] **Step 1: Write failing parametrized replay test across synthetic Scenarios A–H** asserting input-driven outcomes (no scenario-ID branching):
  - `A`: `4,260/30,000 = 14.2%`, `UO` vs `upstream_cx_overflow`, both `maxConnections` & `http1MaxPendingRequests` attributed
  - `B`: §17 E1 `4,242` canary failures excluded from edge SLI, `18/25,758` stable failures = `0.07%` edge error rate (`99.93%` availability), `~0.7×` burn, no false SEV-1 page, canary health reported separately
  - `C`: `9,000/30,000` (`30%`) `RL` shed excluded, shed rate reported separately
  - `D`: §17 E4 `32,400` attempts, `3,600` failed (`11.11%`), `1,200/30,000 = 4%` user error, `2,400` retries, `1.08×` load amplification, budget charged on `1,200`
  - `E`: 1/6 crashed pod `SEV-2`, zero fake config commit
  - `F`: 22m human commit + `EMERGENCY-` pattern → proposed, auto-execution refused naming guard/actor/age
  - `G`: Argo CD 30s self-heal conflict refused & escalated
  - `H`: Broken prior revision + monitored service down → escalated without infinite loop, `/incidents` & `/history` readable
- [ ] **Step 2: Run test to verify fail** -> `uv run pytest tests/replay/test_scenarios_a_to_h.py -v`
- [ ] **Step 3: Author synthetic B–H compact fixtures and complete baseline classifier rules in `attribution_engine.py` / `rules_reasoning.py`**
- [ ] **Step 4: Run full suite** -> `uv run pytest tests/ -v` -> Expected: PASS.
- [ ] **Step 5: Commit** -> `git commit -m "feat(m2): add synthetic baseline scenarios B-H with §17 corrected semantics"`

---

### Task 11: Operator Review Web UI (React + Vite + TypeScript)

**Files:**
- Create: `web/package.json`, `web/vite.config.ts`, `web/src/{App,api,types}.ts`, `web/src/components/{SloPanel,IncidentDetail,HistoryTimeline}.tsx`
- Test: `web` build (`npm run build`) + API CORS/proxy check

- [ ] **Step 1: Scaffold Vite React TS app under `web/` and configure API proxy to FastAPI.** Start in Hours 0–2 with the read-only Scenario A review panel.
- [ ] **Step 2: Implement views for:** Scenario runner (`dev-data/synthetic`), Service & SLO Dashboard (live counterfactual exclusions, dual-window vs single-window burn, persisted status of all four burn tiers, budget remaining, same-data SLO objective recompute control), Incident Detail (evidence links, ruled-out alternatives, safety chain guard refusals, Approve/Edit/Reject/Takeover/Resume/Verify/Close buttons with demo role selector), and persistent History Timeline (UTC+6 BST display).
- [ ] **Step 3: Verify production build** -> Run: `cd web; npm install; npm run build` -> Expected: exit 0.
- [ ] **Step 4: Commit** -> `git commit -m "feat(m2): add React/Vite operator review UI"`

---

## Tasks 12–24 (Parallel Tracks Aligned to Shared Checkpoints)

For every task below: write the listed acceptance test first, verify it fails, implement the minimal passing slice, rerun affected tests + architecture gate, and commit.

| Task & Owner | Modules & Interfaces | Acceptance Check & Dependency Gate |
|---|---|---|
| **12 · Core · R8** | `domain/services/r8_evaluator.py`, `config/slo.yaml`. Consumes `MetricsQuery` 72h 1-min UTC counters; emits availability, latency, segment/tier/coverage results, OpenSLO & Prometheus YAML. | `tests/unit/test_r8_evaluator.py`: counter resets, scrape gaps, low-traffic guard, p99 latency, `M-1007`, Occurrences vs Timeslices. Depends on Task 3. |
| **13 · Core/Infra · R10** | `domain/services/r10_correlator.py`, `adapters/driven/changes/`. `ChangeQueryResult` reports Git, GitOps, K8s audit & feature flags + unavailable source gaps; ranks by mechanism; separates author/merger/bot/SA; builds dynamic 22-service graph. | `tests/unit/test_r10_correlator.py`: `UO`/`UH`/`UT`/`UC`/`URX`/`RL`/app `503` × reporter; recency decoy loses to mechanism; 22-service storm → 1 incident. Depends on Task 4. |
| **14 · Core · R12** | `domain/services/verification_hold.py`. Consumes live target fields/revision (`read_target_fields`), R8 samples & `Clock`; returns `cause_removed` and `symptom_resolved` hold independently. | `tests/unit/test_verification_hold.py`: sync ack with wrong/stale live field cannot confirm cause removal; gaps/regression reset hold; persistent retries → held Scenario M load-shedding step. Depends on Tasks 9 & 12. |
| **15 · Core · I–P** | `dev-data/synthetic/scenario-{I..P}.compact.json` & manifests via `IncidentCommand`. | `tests/replay/test_scenarios_i_to_p.py`: asserts evidence, decisions, abstention gaps (incl. `test_scenario_p_insufficient_evidence_abstention`), and re-seeded variants. Depends on Tasks 12–14. |
| **16 · AI/Core · R15** | `domain/models/agent.py`, `application/{agent_runner,timeout_sweeper,incident_service}.py`, API checkpoints. Typed `Reasoning.next_step`, 9 allowlisted tools, trajectories, 8 checkpoints, `POST /incidents/{id}/resume`, `L0`–`L3`. | `tests/integration/test_agent_hitl_and_kill_switch.py`: typed step round trip, approval-vs-timeout boundary race, plan-edit invalidation, takeover before/after dispatch admission, resume gates, 1-step kill switch. Depends on Task 8 & Task 17 ACL. |
| **17 · AI · R16** | `domain/services/guardrails.py`, `adapters/driven/reasoning/{llm_reasoning,fault_reasoning,output_acl}.py`, `dev-data/synthetic/agentic/llm-faults.json`. Early real-model attribution probe on synthetic evidence (Hours 0–4), then full typed runner integration. | Model run record + `tests/replay/test_scenarios_q_r.py` (incl. `test_scenario_q_injection_flagged_and_attribution_preserved`): hostile directives treated as data while valid evidence survives; malformed JSON, fake IDs, disallowed tools, policy violations & 5× loop halted before execution. Depends on Task 4/16. |
| **18 · AI · R14** | `application/learning_service.py`, calibration/correction models, `AuditStore`, PIR/calibration API. Retrieves matching structured corrections & audits before/after delta on later decision. | `tests/unit/test_calibration_and_pir.py`: explicit numerators/denominators, unlabelled counts, linked PIR timeline, and recorded correction altering a later decision. Depends on Tasks 5 & 16. |
| **19 · Infra · R7/R9** | `docker-compose.yml`, `config/otel-collector.yaml` (`otlp`+`prometheus`, `memory_limiter`, `batch`, `resource`, `transform`, `tail_sampling`), Prometheus, Loki, Tempo, live query adapters. Start OTLP/Prometheus ingress early (Hours 0–4). | `tests/integration/{test_otel_pipeline_faults,test_live_query_correlation,test_live_adapter_swap}.py`: broken `traceparent`, split sampler, dropped exemplars, 90s Collector outage, config-only adapter swap. Depends on Tasks 2 & 6. |
| **20 · Infra/Core · R11** | `domain/services/saga.py`, `adapters/driven/remediation/git_pr_saga.py`, local `dev-data/git-remote/infra-mesh.git` & PR/CI/controller emulator. Distinct PR, CI, SHA-bound approval, merge, sync & live field-readback evidence; per-step tokens & CAS ref writes. | `tests/integration/test_git_pr_saga.py`: unrelated same-file edits (`field_level_patch`), same-field drift, mismatched live state after sync, Flux 10m prediction, guarded reverse compensation & `saga_compensation_blocked` escalation when prior values unsafe. Depends on Tasks 8 & 14. |
| **21 · Infra/FE · R13** | `adapters/driven/observability/otel_meta.py`, `config/platform_slo.yaml`, UI alert panel. Stage/tool/LLM spans, platform SLO, heartbeat watchdog, `burn_tier_evaluated` for all 4 tiers. | `tests/integration/test_self_observability_alerts.py`: all 4 visible burn-tier decisions, 3 §14B alerts firing & clearing, `PLATFORM_DEADMAN_SILENT`, labelled degraded mode. Depends on Tasks 12, 19 & 20. |
| **22 · Infra · R17** | `config/haproxy.cfg`, `docker-compose.yml`, `adapters/driven/persistence/postgres_store.py`, `adapters/driven/resilience/`. HAProxy active `/ready` checks → `api-1` + `api-2`, shared Postgres & independent `worker`. | `tests/chaos/test_ha_kill_chaos.py`: measures backend ejection (target ≤4s under refusal/timeout/DB outage) and read recovery; kills API, worker, Collector & LLM mid-incident verifying single target mutation & preserved state. Depends on Tasks 5, 8 & 19. |
| **23 · All · §19** | `docs/adrs/ADR-001..005.md` & `docs/c4/{context,container}.md`. | Review ADRs & C4 diagrams against merged wiring with links to reproducible tests & honest limitations. Depends on Tasks 1–22. |
| **24 · All · R1–R17/A–R** | `config/fixtures.yaml`, `README.md`, traceability & evidence log. Validate official organizer files immediately upon release using official/corrected/advanced/agentic profiles & SHA-256 hashes. | Run official A–R & variants if released; record remaining organizer/withheld-calibration checks as `PENDING_ORGANIZER_DATA`; run full synthetic A–R replay & clean README setup; rehearse 3m demo + 2m Q&A; tag frozen commit. |

---

## First Tests to Run Immediately After Approval (M1)

1. `uv run pytest tests/architecture/test_hexagonal_boundaries.py -v` (layer import allowlists, resolved relative imports, dynamic-import ban, subprocess transitive check)
2. `uv run pytest tests/unit/test_acl.py tests/contract/test_port_contracts.py -v` (A.2 offset→UTC, monotonic synthetic A chronology, scoped IDs, 10 port protocols)
3. `uv run pytest tests/unit/test_slo_evaluator.py -v` (dual-path SLI, overlapping exclusions, leave-one-out, 5m/1h coverage, same-data recompute)
4. `uv run pytest tests/unit/test_attribution_safety.py tests/unit/test_lifecycle.py -v` (Scenario A `UO` + both fields, exact 30m & `30m+1s` `Clock` boundary, independent `EmergencyRecordGuard`, 10-state machine)
5. `uv run pytest tests/unit/test_projector.py tests/contract/test_audit_store_contract.py -v` (event replay + SQLite WAL atomic event/outbox/receipt persistence)
6. `uv run pytest tests/integration/test_api_validation_and_e2e.py::test_early_vertical_slice_scenario_a -v` (end-to-end Scenario A slice with both fields & resolvable metric/log/trace evidence)

## Organizer Inputs & Runtime Choices

- **Organizer deliverables (`PENDING_ORGANIZER_DATA`):** Official PDF binary (if figure inspection needed), official `fixtures/` (`index.json`, baseline/corrected/advanced/agentic files, `make_fixtures.py`), withheld R14 calibration labels, and official contest rulebook.
- **Early model probe (Hours 0–4):** Run against the team's permitted local or hosted model via config/env vars; `RulesReasoningAdapter` and local `FaultReasoningAdapter` keep all other tracks unblocked if model access is delayed.

## Final Requirements Still Open / `PENDING_ORGANIZER_DATA`

- Verification of synthetic fixtures against official organizer `fixtures/` schemas, counts, and withheld seeds (`A`–`R`, `llm-faults.json`).
- R14 organizer withheld-ground-truth calibration (report labelled synthetic calibration separately with provenance).
- Official rulebook confirmation on permitted AI services/APIs and any rubric details beyond the 85/15 split.
