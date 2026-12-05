# C4 Level 2 — Container Diagram

**System:** CHA-BAGAN OPS AI  
**Scope:** Runtime containers, hexagonal boundaries, data stores, and the Operator Console's live update path.

---

## Container Diagram

```mermaid
flowchart TB
    OP["Human Operator Browser (React 19 + TypeScript + Vite SPA - UTC+6 BST)"]

    subgraph APP_PROC["CHA-BAGAN OPS AI Python Process (Implemented - Uvicorn 127.0.0.1:8765)"]
        API["Driving Adapter: FastAPI HTTP API (adapters/driving/api/app.py - Pydantic & Static web/dist)"]
        COMP["Composition Root (composition/container.py & config_loader.py - config/*.yaml + .env)"]

        subgraph CORE["Pure Core (Zero Framework/DB/HTTP Imports - Enforced by AST Gate)"]
            APP["Application Layer (application/incident_service.py & pipeline.py - IncidentCommand)"]
            DOM["Domain Core (domain/ports.py, models.py & services: SLO, Correlator, Attribution, Safety Chain, Guardrails, Agent Controls, Lifecycle)"]
        end

        subgraph DRIVEN["Driven Adapters (adapters/driven/)"]
            FIX_AD["FixtureCatalog Adapter (telemetry/fixture_catalog.py - ACL & SHA-256)"]
            LIVE_AD["Live Telemetry Query Adapters"]
            STORE_AD["SQLiteAuditStore Adapter (persistence/sqlite_store.py - WAL & BEGIN IMMEDIATE)"]
            REAS_AD["Reasoning Adapters (Rules | LLM | Fault - Config-Swappable)"]
            REM_AD["SimulatedCluster & FixedClock Adapters (remediation/ & clock/)"]
        end
    end

    SQLITE[("SQLite WAL Database (.ops/scenario-a.sqlite: incidents_view, incident_events, operator_corrections, control_state)")]
    FILES[("Fixture Files (fixtures/index.json, A-R compact JSON, agentic/llm-faults.json)")]
    LLM_EXT["External or Local LLM API (OpenAI-Compat / Gemini / Ollama - HTTPS/HTTP)"]

    subgraph HA["Live and HA Docker Compose Services"]
        HAP["HAProxy Load Balancer (Active /ready Probes)"]
        API2["FastAPI Replica api-2"]
        WORKER["Independent Outbox Worker"]
        OTEL["OTel Collector + Prometheus / Loki / Tempo"]
        GIT["Local Bare GitOps Repo & PR/CI/Controller Emulator"]
    end

    OP -->|"Standalone REST, SSE, SPA assets"| API
    OP -->|"HA REST, SSE, SPA assets"| HAP
    API -->|"IncidentCommand Port"| APP
    COMP -->|"Wires Config & Concrete Adapters"| API
    COMP -->|"Injects Driven Ports"| APP
    APP -->|"Pure Python Calls"| DOM
    APP -->|"FixtureSource Port"| FIX_AD
    APP -->|"Live Telemetry Port"| LIVE_AD
    APP -->|"AuditStore Port"| STORE_AD
    APP -->|"Reasoning Port"| REAS_AD
    APP -->|"Remediation & Clock Ports"| REM_AD

    FIX_AD -->|"File Read & Validation"| FILES
    STORE_AD -->|"SQLite WAL Transactions"| SQLITE
    REAS_AD -->|"HTTPS JSON (LLM Mode Only)"| LLM_EXT

    HAP -->|"Active /ready probes and routing"| API
    HAP -->|"Active /ready probes and routing"| API2
    API2 -->|"Shared SQLite WAL"| SQLITE
    WORKER -->|"Transactional outbox and worker heartbeat"| SQLITE
    LIVE_AD -->|"R7/R9 Live Queries"| OTEL
    REM_AD -->|"R11 Git PR Saga"| GIT
```

---

## Containers & Technologies

| Container | Status | Technology & Code Location | Responsibility |
|---|---|---|---|
| **Operator Console SPA** | **Implemented** | React 19, TypeScript 5.9, Vite 7 (`web/src/`, built to `web/dist/`) | Interactive incident triage, §17 SLI/exclusion & counterfactual panels, evidence drawer, attribution confirm/correct, plan editor, kill switch, autonomy selector, trajectory replay, calibration & PIR views. Displays timestamps in UTC+6 BST. |
| **FastAPI Driving Adapter & CLI** | **Implemented** | Python 3.14, FastAPI, Pydantic, Uvicorn (`src/cha_bagan/adapters/driving/api/app.py`, CLI `cha-bagan` in `composition/container.py`) | Serves SPA assets, REST commands, health probes, GitHub/Argo CD receivers and read-only SSE routes. Maps `CommandError` to structured HTTP responses. |
| **Composition Root** | **Implemented** | PyYAML + `.env` loader (`src/cha_bagan/composition/config_loader.py`, `container.py`) | Sole layer allowed to import concrete adapters and read `config/{slo,fixtures,policies,adapters}.yaml`; supports config-only adapter switching (`CHA_BAGAN_REASONING_ADAPTER=rules\|llm\|fault`). |
| **Application & Domain Core** | **Implemented** | Pure Python 3.14 stdlib (`src/cha_bagan/application/`, `src/cha_bagan/domain/`) | Zero framework/DB/HTTP imports enforced by `tests/test_hexagonal_boundaries.py`. Executes 8-stage triage/attribution/safety pipeline, 10-state FSM, §17 dual-path SLO math, R8/R10 evaluators, R14 calibration/PIR, R15 HITL controls, and R16 external code guardrails. |
| **SQLite WAL Persistence Store** | **Implemented** | SQLite3 WAL (`src/cha_bagan/adapters/driven/persistence/sqlite_store.py`) | Atomic `BEGIN IMMEDIATE` writes over `incidents_view`, `incident_events` (ordered append-only log), `operator_corrections`, and `control_state`; guarantees restart survival and concurrent duplicate-action suppression. |
| **Fixture Catalog & Seed Generator** | **Implemented** | Local JSON files + SHA-256 ACL (`src/cha_bagan/adapters/driven/telemetry/`) | Generates and validates synthetic compact fixtures A–R (`seed=20261203`), normalizing offsets to UTC and scoping observation IDs (`{profile}:{dataset}:{raw_id}`). |
| **Reasoning Adapters (`Rules` / `LLM` / `Fault`)** | **Implemented** | `urllib.request` (stdlib HTTP) + pure domain guardrails (`src/cha_bagan/adapters/driven/reasoning/`) | Provides deterministic offline reasoning, live `openai_compat`/`gemini`/`ollama` inference with automatic `rules_fallback`, and `FaultReasoningAdapter` (`fixtures/agentic/llm-faults.json`) for guardrail verification. |
| **Simulated Cluster & Clock Adapters** | **Implemented** | In-process Python (`adapters/driven/remediation/simulated_cluster.py`, `clock/clock.py`) | Enforces optimistic revision/field drift checks (`TARGET_DRIFT`), preserves unrelated fields on restore, and binds replay timestamps via `FixedClock`. |
| **HAProxy + `api-2` + Outbox Worker** | **Implemented with SQLite (R17)** | Docker Compose, HAProxy, shared SQLite volume | Load balances REST and SSE across two replicas. Executes outbox work in a separate process with durable receipts and fences. |
| **OTel Collector + Prometheus / Loki / Tempo + Git PR Saga** | **Implemented in local modes (R7 / R9 / R11 / R13)** | Docker Compose, OTel Collector, PromQL/LogQL/TraceQL, local Git | Live telemetry ingestion/querying, platform self-telemetry (§14B alerts), and compensable Git PR remediation Saga. |

---

## Inter-Container Protocols & Trust Boundaries

| Hop | Protocol / Mechanism | Trust Boundary & Enforcement |
|---|---|---|
| **Browser SPA -> FastAPI API** | HTTP/1.1 JSON (`POST`/`GET`) on `127.0.0.1:8765` | Pydantic request schemas (`Name` trimmed 1..128 chars, strict `Literal` enums, `0 < objective < 1`); `IncidentCommand` enforces state transitions and human authorization. |
| **Driving API -> Core -> Driven Adapters** | In-process Python `typing.Protocol` interfaces (`domain/ports.py`) | Enforced statically by AST allowlist and subprocess import isolation in `tests/test_hexagonal_boundaries.py` and dynamically by `tests/test_port_contracts.py`. |
| **FixtureCatalog -> Fixture Files** | Local filesystem JSON read | Path traversal guard (`path.is_relative_to`), strict column/type/offset validation, SHA-256 provenance, followed by `scan_untrusted_inputs()` prompt-injection flagging. |
| **LLMReasoningAdapter -> External LLM API** | HTTPS/HTTP POST JSON (`timeout_seconds=30`, bearer key from gitignored `.env`) | **Untrusted output boundary:** every response must pass `validate_reasoning_output()` (JSON schema, real evidence IDs, no probabilities, no policy overrides) or degrade to `rules_fallback`. |
| **SQLiteAuditStore -> `.ops/*.sqlite`** | SQLite WAL + `PRAGMA foreign_keys = ON` + `BEGIN IMMEDIATE` | **Transactional durability boundary:** state snapshot, simulated target, idempotency receipts, and audit events commit atomically or roll back together. |

## Real-Time Dashboard Event Flow

1. REST commands and the worker keep using the existing application and state machine. SQLite writes compact notifications when incident audit records, controls, corrections or outbox rows change. Triggers commit those notifications in the same transaction as their source records.
2. `DashboardStream` reads batches of at most 100 events through its store port. The FastAPI adapter polls off the event loop and streams named SSE frames. Connections hold no open SQLite transaction. The notification journal keeps approximately the latest 10,000 entries. The audit history has its existing retention.
3. The browser refreshes targeted REST views after coalescing notifications. On startup, or if its cursor has expired, it reloads a snapshot. After failover it sends `Last-Event-ID` to whichever API HAProxy selects and processes any retained missed notifications in order. No session affinity is required.
4. Each API samples its local platform monitor every three seconds. Shared, expiring replica samples and worker heartbeats expose health changes through any replica. Pipeline stages that commit together are visible together. Worker claim, retry and completion can arrive independently as each outbox update commits.

SSE frames carry event names and stable IDs. The dedicated dashboard read endpoints and streams share the existing optional operator bearer token. If delivery is unavailable, the browser polls REST. See [the dashboard README](../../README.md#live-operator-dashboard) for routes, environment settings and demo commands.

| Updates | Event names |
|---|---|
| Snapshot and list | `snapshot`, `dashboard_reset`, `incident_created`, `incident_detected`, `incident_resolved`, `incident_reopened` |
| Analysis and plan | `telemetry_collected`, `observation_completed`, `slo_evaluated`, `attribution_started`, `correlation_completed`, `reasoning_completed`, `cause_attributed`, `attribution_needs_review`, `attribution_confirmed`, `attribution_corrected`, `plan_proposed`, `plan_edited` |
| Approval and action | `approval_requested`, `plan_approved`, `plan_rejected`, `action_queued`, `remediation_started`, `action_applied`, `action_failed`, `action_refused`, `action_replayed` |
| Outbox and verification | `worker_job_queued`, `worker_job_claimed`, `worker_retry_scheduled`, `worker_job_completed`, `worker_job_failed`, `verification_started`, `recovery_verified`, `recovery_failed` |
| Platform | `autonomy_changed`, `kill_switch_changed`, `calibration_changed`, `platform_degraded_changed`, `platform_alerts_changed`, `worker_health_changed` |

Other incident audit event names also flow through the incident stream. The recovery verdict returned by REST carries the hold details. Heartbeats are SSE comments and have no event ID.
