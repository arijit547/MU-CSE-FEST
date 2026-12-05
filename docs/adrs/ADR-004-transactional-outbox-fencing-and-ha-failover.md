# ADR-004: Transactional Persistence, Outbox Dispatch, Monotonic Fencing, and HA Failover

- **Status:** Accepted — Atomic SQLite WAL & Idempotent Receipts Implemented; Multi-Instance HAProxy + Postgres Outbox Worker Planned (R17)
- **Date:** 2026-12-04
- **Scope:** §6 R5/R6, §12 API Validation Order, §18 R17 (HA & Worker Separation), §19 Transactional Outbox & Event Sourcing/CQRS

---

## Context

An incident remediation platform must never lose an audit event, corrupt incident state on restart, or apply a remediation twice under network retries, concurrent operator clicks, or API instance crashes:

1. **Idempotent replay integrity (R5, §12):** Submitting the same `idempotency_key` and payload twice — concurrently or after a process restart, including after the incident has moved to `VERIFYING` or `RESOLVED` — must return the original receipt with zero duplicate side effects while recording `action_replayed`. Reusing the same key with a different target or revision must return `409 IDEMPOTENCY_CONFLICT`.
2. **Survival across monitored outages and restarts (R6):** Incidents, events, budgets, corrections, and control states (`autonomy_level`, `kill_switch`) must survive server restarts and remain readable even when the monitored Kolapata Pay service is 100% down (Scenario H).
3. **High availability and crash-safe asynchronous dispatch (R17, §19):** Scaling to two load-balanced API instances plus a separate remediation worker introduces split-brain, stale-writer, and uncertain-dispatch hazards (crashing after an external target write succeeds but before the receipt commits).

---

## Decision

We implement atomic single-node durability and idempotency behind the `AuditStore` port today, designed to promote cleanly to a shared PostgreSQL Transactional Outbox + Fenced Worker topology for R17 without modifying domain logic.

### 1. Implemented Today: Atomic SQLite WAL Store & Idempotent Execution

- **Storage Engine (`src/cha_bagan/adapters/driven/persistence/sqlite_store.py`):**
  - `SQLiteAuditStore` configures `PRAGMA journal_mode = WAL`, `PRAGMA foreign_keys = ON`, `timeout=10`, and `isolation_level=None` with explicit `BEGIN IMMEDIATE` write transactions (`commit()` on success, `rollback()` on any `BaseException`).
  - Four tables provide projection + append-only event log + learning + control durability:
    - `incidents_view(id TEXT PRIMARY KEY, snapshot TEXT NOT NULL)`
    - `incident_events(sequence INTEGER PRIMARY KEY AUTOINCREMENT, incident_id TEXT NOT NULL REFERENCES incidents_view(id) ON DELETE CASCADE, payload TEXT NOT NULL)` indexed on `(incident_id, sequence)`
    - `operator_corrections(id INTEGER PRIMARY KEY AUTOINCREMENT, incident_id TEXT NOT NULL, payload TEXT NOT NULL)`
    - `control_state(key TEXT PRIMARY KEY, value TEXT NOT NULL)`
- **Idempotent Creation & Atomic Mutation:**
  - `create()` uses `INSERT OR IGNORE` keyed by deterministic `incident_id` (`INC-<sha256(source_profile:dataset_id:sha256)[:16]>`), returning the existing persisted incident on replay without duplicating initial events.
  - `mutate(incident_id, update)` acquires a single `BEGIN IMMEDIATE` write lock, loads the incident snapshot, executes domain transitions and `SimulatedCluster.apply()`, stores `_receipts[idempotency_key]`, updates `incidents_view`, and appends `incident_events` in one atomic commit. Concurrent duplicate HTTP requests serialize cleanly at SQLite's write lock so exactly one executes and the second replays the stored receipt (`test_concurrent_duplicate_requests_apply_once`).
- **Ordered Validation Inside `IncidentService.act()` (`src/cha_bagan/application/incident_service.py`):**
  1. Verify an executable plan exists (`INVALID_STATE_TRANSITION`).
  2. Look up `idempotency_key` in `_receipts` *before* state preconditions: mismatched `{target, revision}` returns `409 IDEMPOTENCY_CONFLICT`; matching payload replays the original receipt (`replayed: True`) and appends `action_replayed` even in `VERIFYING` or `RESOLVED`.
  3. Resolve `target` and `revision` against known plan/change identifiers (`404 UNKNOWN_ID`).
  4. Enforce safety-chain `refusing_guard` (`409 ACTION_REFUSED`).
  5. Verify incident state is `AWAITING_APPROVAL` (`409 INVALID_STATE_TRANSITION`).
  6. Re-read persisted `control_state` for global `kill_switch` (`409 KILL_SWITCH_ACTIVE`) and per-incident `taken_over` (`409 OPERATOR_TAKEOVER_ACTIVE`).
  7. Require explicit human approval or `L3` allowlisted auto-execution (`409 APPROVAL_REQUIRED`), then verify exact approved revision (`409 TARGET_DRIFT`).
- **Dependency-Aware Readiness (`src/cha_bagan/adapters/driving/api/app.py`):**
  - `GET /health` reports process liveness (`200`).
  - `GET /ready` calls `IncidentCommand.health()` (`FixtureCatalog.list_scenarios()` + `SQLiteAuditStore.ping()` checking required tables in `sqlite_master`), returning `503` whenever storage or fixtures are impaired.

### 2. Target Architecture (R17): Transactional Outbox, Monotonic Fencing & HA Failover

When promoting from single-node SQLite to the multi-process R17 deployment (`docs/planning/ARCHITECTURE.md` §5):

- **Load-Balanced Stateless API (`api-1`, `api-2`) + Independent Worker:** Two FastAPI instances sit behind a local HAProxy load balancer running active HTTP `/ready` probes. Killing one API instance ejects it within the health-check interval while the surviving replica serves all reads and commands from the shared `PostgresAuditStore`.
- **Transactional Outbox (`outbox_messages` + `idempotency_records` + `action_receipts`):** API enqueue commits the incident event, outbox row (`PENDING`), `PREPARED` receipt, and idempotency reservation in one database transaction.
- **Two-Phase Safety Re-Check & Monotonic Fencing:**
  - The independent worker claims an outbox row and acquires a strictly increasing `target_fence` per target scope.
  - Before any mutating target call, the worker reloads `control_epoch` (kill switch, autonomy, takeover), approval binding/expiry, and fresh GitOps ownership facts, re-running all safety guards and `dry_run`.
  - Before invoking the external target, the worker commits `DISPATCHED_UNKNOWN` with a deterministic `execution_token = sha256(incident_id|plan_id|action_id|idempotency_key)` and `target_fence`.
  - Protected target adapters enforce `(target_fence, control_epoch, expected_target_revision, execution_token)` atomically via conditional CAS; superseded workers with stale fences cannot mutate targets or finalize receipts.
- **Crash Reconciliation (`reconcile(execution_token)`):** After a worker crash on `DISPATCHED_UNKNOWN`, the recovering worker queries target state before any retry:
  - `APPLIED`: finalize from the original target receipt without re-executing.
  - `NOT_APPLIED`: retry with the same `execution_token`, a fresh monotonic fence, and fresh Phase-B safety checks.
  - `UNKNOWN`: keep receipt uncertain, **block blind retries and compensations**, and escalate to human operators.

---

## Consequences

### Positive
- **Zero-dependency local reliability:** SQLite WAL + `BEGIN IMMEDIATE` delivers ACID durability, restart persistence, and deterministic concurrent-duplicate suppression out of the box.
- **No domain rewrite for R17 HA:** Because `IncidentService` interacts solely through `AuditStore`, swapping `SQLiteAuditStore` for `PostgresAuditStore` + an outbox worker occurs strictly at the adapter and composition layers.
- **Honest readiness signaling:** Load balancers can rely on `/ready` reflecting real store and catalog health while Scenario H's monitored-service outage leaves the platform itself healthy (`200`).

### Trade-offs & Limitations
- **Single-writer lock in SQLite:** `BEGIN IMMEDIATE` serializes concurrent writes within one local node, which is ideal for synthetic/simulated verification but cannot be shared safely across multiple network-isolated containers without migrating to `PostgresAuditStore`.
- **Implementation status boundary:** Single-node atomic SQLite persistence, restart durability, concurrent duplicate suppression, and `/health` + `/ready` checks are implemented and verified today; the HAProxy + 2 API replicas + Postgres outbox worker + fencing chaos suite is sequenced in the R17 infrastructure lane (`docs/planning/TRACEABILITY.md`).

---

## Verification & Code Links

- Audit store implementation: [`src/cha_bagan/adapters/driven/persistence/sqlite_store.py`](../../src/cha_bagan/adapters/driven/persistence/sqlite_store.py)
- Idempotent execution & control checks: [`src/cha_bagan/application/incident_service.py`](../../src/cha_bagan/application/incident_service.py)
- Liveness & dependency-aware readiness endpoints: [`src/cha_bagan/adapters/driving/api/app.py`](../../src/cha_bagan/adapters/driving/api/app.py)
- Restart, concurrency, idempotency conflict & readiness tests: [`tests/test_operator_flow.py`](../../tests/test_operator_flow.py), [`tests/test_port_contracts.py`](../../tests/test_port_contracts.py)
- Target R17 Outbox/Fencing schema & sequence design: [`docs/planning/ARCHITECTURE.md`](../planning/ARCHITECTURE.md)
