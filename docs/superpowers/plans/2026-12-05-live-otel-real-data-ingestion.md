# Live OpenTelemetry Real-Data Ingestion & Incident Pipeline Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Enforce **Karpathy Guidelines** (surface assumptions, simplicity first, surgical edits, verifiable goals) and **ECC Quality Gates** (`tdd-guide`, `python-reviewer`, `security-reviewer`, `react-reviewer`, `verification-before-completion`).

**Goal:** Connect real OpenTelemetry data (OTLP traces, metrics, logs + optional config-change webhooks) into the existing CHA-BAGAN `collect_incident()` domain pipeline and Operator Console UI so operators and judges can send real telemetry and run full SLO, Attribution, AI Reasoning, Safety Chain, Verification, and PIR workflows—not just static Scenarios A–R.

**Architecture:** Reuse 100% of the existing Hexagonal domain layer (`FixtureBundle` -> `collect_incident()` -> `IncidentService` -> SQLite Audit Store -> React Console) by introducing ONE surgical Anti-Corruption Layer adapter (`LiveTelemetryBundleBuilder`) that translates either (a) live Prometheus + Loki + Tempo query outputs (`LiveTelemetryCorrelator`) or (b) standard OTLP/HTTP JSON payloads (`resourceSpans`/`resourceMetrics`/`resourceLogs`) + SQLite-stored change events into the exact `FixtureBundle` domain contract. Zero parallel pipelines, zero domain-layer breakage.

**Tech Stack:** Python 3.14, FastAPI, SQLite WAL, OpenTelemetry Collector Contrib `0.114.0`, Prometheus `v2.55.1`, Loki `3.2.1`, Tempo `2.6.1`, React 19 + TypeScript + Vite, Pytest, Ruff.

**Spec:** Master Spec §7 (R7 Live Telemetry & OTel), §9 (R9 OTel Collector & Semconv ACL), §11 (API Endpoints), §19 (Hexagonal Architecture), ADR-001, ADR-005.

---

## Karpathy Assumptions & Explicit Tradeoffs (Confirm Before Coding)

1. **Two real-data entry paths, ONE parser:**
   - **Path A (Full OTel Stack via Docker):** Real apps or `curl`/SDK push OTLP to `otel-collector` (`:4317` gRPC / `:4318` HTTP) -> Prometheus/Loki/Tempo -> `POST /incidents/live` queries the window, builds a `FixtureBundle`, and opens a live incident.
   - **Path B (Direct OTLP JSON Push — Zero-Docker Friendly):** `POST /incidents/ingest/otlp` accepts standard OTLP/HTTP JSON (`resourceSpans`, `resourceMetrics`, `resourceLogs`) + optional `changes` directly, validates size/schema, optionally forwards to `otel-collector:4318` if configured, and feeds the exact same `LiveTelemetryBundleBuilder` -> `collect_incident()`.
   - *Why both?* Judges on a laptop without Docker running can still paste/curl real OTLP payloads directly, while Docker demos prove real end-to-end OTel Collector -> Prometheus -> Loki -> Tempo ingestion.
2. **Config Changes in Real OTel:** OTel carries metrics/logs/traces, not Git/K8s config diffs. A minimal `POST /changes` endpoint (or optional `changes` array on OTLP ingest) stores real deployment/mesh change events in SQLite so `attribution_engine` can correlate them by timestamp window. If no change event exists, CHA-BAGAN abstains honestly (`NEEDS_REVIEW`, R2 compliant)—never fabricates a root cause.
3. **No speculative streaming daemon / Kafka / polling worker:** Operator (or alert webhook) triggers `POST /incidents/live` or `POST /incidents/ingest/otlp` on demand. Keeps scope minimal (Karpathy Simplicity First) while remaining compatible with Prometheus Alertmanager webhooks later.
4. **Safety boundary on live remediation:** Live incidents still default to `simulated` (or `git_pr` when configured) remediation mode and honor `L0–L3`, `Kill Switch`, and `SafetyChain` guards identically.

## Global Constraints

- Domain layer (`src/cha_bagan/domain/`) MUST remain pure Python with ZERO FastAPI/HTTP/SQLite/OTel SDK imports (enforced by `tests/test_hexagonal_boundaries.py`).
- All mutating endpoints MUST require `_require_operator_auth` (`CHA_BAGAN_API_TOKEN` when configured).
- Strict input validation & bounded payload limits: `service` matches `^[A-Za-z0-9._-]{1,64}$`, time window finite with `0 < end - start <= 86400`, direct OTLP payload capped at `2 MiB` and `<= 5000` spans/logs/metrics per request.
- Untrusted log/span/change text MUST pass through `scan_untrusted_inputs(bundle)` (R15 prompt-injection defense) identically to fixtures.
- Existing 193 pytest tests, `ruff check .`, `npm run build --prefix web`, and `impeccable detect --json --changed` MUST stay 100% green.

## Review Focus (Top 5 Real-World Failure Modes to Pin with Tests)

1. **Sparse/Empty OTel Window (Zero Spans or Zero Metrics):** Querying a quiet service or empty time range must NOT crash `slo_evaluator` with `ZeroDivisionError` or `ValueError`; it must produce a valid `FixtureBundle` (or return `422 NO_TELEMETRY_OBSERVATIONS` / `NEEDS_REVIEW` with explicit evidence gap).
2. **Out-of-Window or Unsorted OTel Timestamps (Clock Skew):** Real spans/logs often arrive with nanosecond timestamps slightly outside `[start, end]` or out of order; `LiveTelemetryBundleBuilder` must normalize UTC timestamps, clamp or expand window deterministically so `RequestObservation` invariants never raise.
3. **Old vs New OTel Semantic Conventions + Missing Optional Fields:** Real OTLP emitters mix `http.status_code` / `http.response.status_code`, `net.peer.name` / `server.address`, `intValue` strings (`"503"`), and missing latency/route attributes; builder must reuse `normalize_semconv_labels()` and default safely without dropping valid requests.
4. **Prompt Injection Inside Real OTLP Span Attributes / Log Bodies:** Malicious `http.route`, log message, or change commit message submitted via OTLP MUST be flagged by `scan_untrusted_inputs()` and never break JSON/SQLite serialization.
5. **Live Incident `recompute_slo()` & `verify()` Calling `fixtures.load()`:** Calling `/slo/recompute` or `/verification` on a `live_otel` / `otlp_direct` incident must NOT fail with `NotFoundError` looking for a fixture ID; `/slo/recompute` must use the incident's persisted compact observations, and `/verification` must query fresh live telemetry (or accept a recovery OTLP payload).

---

## File Structure

- **Create:** `src/cha_bagan/adapters/driven/telemetry/live_bundle_builder.py` — Pure ACL translating (a) `LiveTelemetryCorrelator` output and (b) raw OTLP/HTTP JSON payloads + change records into `FixtureBundle`.
- **Create:** `scripts/send_otlp_demo.py` — Zero-dependency Python CLI to push realistic real OTLP/HTTP traces, metrics, and logs (+ optional change event) into `otel-collector:4318` or `POST /incidents/ingest/otlp` for live testing/demos.
- **Create:** `tests/test_live_otel_ingestion.py` — Unit + integration TDD tests covering builder, OTLP JSON ingest, change events, live incident creation, live `recompute_slo`, live `verify`, and all 5 Review Focus edge cases.
- **Modify:** `src/cha_bagan/adapters/driven/persistence/sqlite_store.py` — Add lightweight `change_events` table + `save_change_event()` / `list_change_events(start_iso, end_iso, service=None)` and persist compact `_observations` snapshot on live incidents.
- **Modify:** `src/cha_bagan/domain/ports.py` — Add `run_live_incident`, `ingest_otlp_incident`, `record_change_event` to `IncidentCommand` protocol and `save_change_event`/`list_change_events` to `AuditStore` protocol.
- **Modify:** `src/cha_bagan/application/incident_service.py` — Implement `record_change_event()`, `run_live_incident()`, `ingest_otlp_incident()`, plus live-aware branches in `recompute_slo()` and `verify()`.
- **Modify:** `src/cha_bagan/adapters/driving/api/app.py` — Expose `POST /changes`, `POST /incidents/live`, and `POST /incidents/ingest/otlp` with Pydantic validation & auth dependency.
- **Modify:** `web/vite.config.ts`, `web/src/types.ts`, `web/src/App.tsx`, `web/src/components/LiveIngestPanel.tsx` (new) — Add a clean **Live OTel** mode toggle/drawer in the Editorial Fintech console (query live Prometheus/Loki/Tempo window OR paste/upload real OTLP JSON + optional config change, with 1-click sample OTLP loader).

---

### Task 1: `LiveTelemetryBundleBuilder` (Anti-Corruption Layer -> `FixtureBundle`)

**Files:**
- Create: `src/cha_bagan/adapters/driven/telemetry/live_bundle_builder.py`
- Test: `tests/test_live_otel_ingestion.py`

**Interfaces:**
- Consumes: `normalize_semconv_labels`, `_otlp_attributes_to_dict`, `_normalize_span_kind`, `_normalize_status_code` from `cha_bagan.adapters.driven.telemetry.live_query_adapters`; `FixtureBundle`, `RequestObservation` from `cha_bagan.domain.models`.
- Produces:
  - `build_bundle_from_correlated(service: str, start: float, end: float, correlated: dict, changes: list[dict] | None = None, *, title: str | None = None) -> FixtureBundle`
  - `parse_otlp_http_payload(payload: dict, *, default_service: str = "payments-api") -> dict` (returns normalized `metrics`, `logs`, `spans`, `window_start`, `window_end`, `service`)
  - `build_bundle_from_otlp(payload: dict, changes: list[dict] | None = None, *, service: str | None = None, title: str | None = None) -> FixtureBundle`

- [ ] **Step 1: Write failing tests in `tests/test_live_otel_ingestion.py`**
  - Test `build_bundle_from_correlated` converts Prometheus series + Loki logs + Tempo spans + change records into `FixtureBundle` with valid `RequestObservation` tuples, `source_profile="live_otel"`, unique evidence IDs (`MET-*`, `LOG-*`, `TRC-*`, `CHG-*`), and `evaluate(bundle, slo)` computes accurate `edge.error_rate` and `latency.p99_ms`.
  - Test `build_bundle_from_otlp` parses real OTLP/HTTP JSON (`resourceSpans`, `resourceMetrics`, `resourceLogs`) mixing old (`http.status_code`) and new (`http.response.status_code`) semconv attributes into `FixtureBundle` with `source_profile="otlp_direct"`.
  - Test Review Focus #1 (empty spans/metrics -> clean empty `observations=()` + explicit `evidence_gaps` record, no crash in `collect_incident`).
  - Test Review Focus #2 (out-of-order / slightly skewed nanosecond timestamps normalized to UTC without raising).
  - Test Review Focus #4 (prompt injection string in OTLP log body / span attribute caught by `scan_untrusted_inputs(bundle)`).
- [ ] **Step 2: Run tests to verify failure**
  - Run: `uv run pytest tests/test_live_otel_ingestion.py -v` -> Expected: FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement `src/cha_bagan/adapters/driven/telemetry/live_bundle_builder.py`**
  - Derive `RequestObservation` records from Tempo/OTLP `SERVER` spans (fallback to Loki/OTLP HTTP logs if traces absent; fallback to synthesized metric buckets if only Prometheus counters exist).
  - Map `http_status >= 500` or `status == "ERROR"` -> `outcome="error"`, `http_status == 429` + rate-limit flag -> `mesh_rejected=True`, canary label -> `is_canary=True`, span duration -> `latency_ms`.
  - Assign deterministic unique evidence IDs (`MET-...`, `LOG-...`, `TRC-...`, `CHG-...`) and stable `sha256` digest over canonical JSON for incident ID provenance.
- [ ] **Step 4: Run tests to verify pass**
  - Run: `uv run pytest tests/test_live_otel_ingestion.py tests/test_hexagonal_boundaries.py -v` -> Expected: PASS.

---

### Task 2: SQLite Change Events Store & Compact Observation Snapshot

**Files:**
- Modify: `src/cha_bagan/domain/ports.py`
- Modify: `src/cha_bagan/adapters/driven/persistence/sqlite_store.py`
- Test: `tests/test_live_otel_ingestion.py`

**Interfaces:**
- Produces on `AuditStore` / `SQLiteAuditStore`:
  - `save_change_event(event: dict) -> dict` (returns stored event with deterministic `CHG-...` id if omitted)
  - `list_change_events(start_iso: str, end_iso: str, *, service: str | None = None) -> list[dict]`
  - Existing `SQLiteAuditStore.reset()` also clears `change_events`.

- [ ] **Step 1: Write failing persistence tests in `tests/test_live_otel_ingestion.py`**
  - Test `save_change_event` + `list_change_events` filters by timestamp window (including changes up to 30m prior to incident window for `human_recency` guard) and optional service/target, and `reset()` clears them.
- [ ] **Step 2: Run tests to verify failure**
  - Run: `uv run pytest tests/test_live_otel_ingestion.py -k change_event -v` -> Expected: FAIL.
- [ ] **Step 3: Implement `change_events` table & methods in `sqlite_store.py` and declare on `AuditStore` in `ports.py`**
  - Reuse existing `_connect()` / WAL retry pattern in `SQLiteAuditStore`.
- [ ] **Step 4: Run persistence & contract tests**
  - Run: `uv run pytest tests/test_live_otel_ingestion.py tests/test_port_contracts.py -v` -> Expected: PASS.

---

### Task 3: Application Service (`IncidentService`) Live Pipeline, Live Recompute & Live Verification

**Files:**
- Modify: `src/cha_bagan/domain/ports.py`
- Modify: `src/cha_bagan/application/incident_service.py`
- Test: `tests/test_live_otel_ingestion.py`

**Interfaces:**
- Consumes: `build_bundle_from_correlated`, `build_bundle_from_otlp` (Task 1); `save_change_event`, `list_change_events` (Task 2); existing `collect_incident()` in `pipeline.py`.
- Produces on `IncidentCommand` / `IncidentService`:
  - `record_change_event(payload: dict) -> dict`
  - `run_live_incident(service: str, start: float, end: float, *, title: str | None = None) -> dict`
  - `ingest_otlp_incident(payload: dict, *, service: str | None = None, title: str | None = None, changes: list[dict] | None = None) -> dict`
  - Updated `recompute_slo(incident_id: str, objective: float)` supporting `live_otel` / `otlp_direct` via persisted `_observations` snapshot (Review Focus #5).
  - Updated `verify(incident_id: str, actor: str, *, recovery_otlp: dict | None = None)` supporting live re-query against Prometheus/Loki/Tempo (or `recovery_otlp` payload for `otlp_direct`) without hitting `fixtures.load()` (Review Focus #5).

- [ ] **Step 1: Write failing service tests in `tests/test_live_otel_ingestion.py`**
  - Test `run_live_incident` with mocked `LiveTelemetryCorrelator` + recorded change event produces full incident (`AWAITING_APPROVAL` or `NEEDS_REVIEW`), persists audit events, supports `recompute_slo(id, 0.995)`, `approve()`, `act()`, and live `verify()`.
  - Test `run_live_incident` when `live_telemetry is None` raises `CommandError("LIVE_TELEMETRY_NOT_CONFIGURED", ..., 503)`.
  - Test `ingest_otlp_incident` runs full `collect_incident()` end-to-end without Docker, respects `L0` observe-only and `Kill Switch`, and flags prompt injection in OTLP log lines.
- [ ] **Step 2: Run tests to verify failure**
  - Run: `uv run pytest tests/test_live_otel_ingestion.py -k "live_incident or ingest_otlp" -v` -> Expected: FAIL.
- [ ] **Step 3: Implement service methods in `incident_service.py` & `ports.py`**
  - Extract a small private helper `_execute_bundle_pipeline(bundle, ...)` shared by `run_scenario`, `run_live_incident`, and `ingest_otlp_incident` so there is ZERO duplicated pipeline logic (Karpathy Simplicity First).
  - Persist compact observation list (`_live_bundle_snapshot`) on live/OTLP incidents so `recompute_slo()` reconstructs the exact `FixtureBundle` without needing fixture files.
- [ ] **Step 4: Run tests**
  - Run: `uv run pytest tests/test_live_otel_ingestion.py tests/test_audit_regressions_phase6.py -v` -> Expected: PASS.

---

### Task 4: FastAPI Endpoints & OTLP Demo Traffic Generator CLI

**Files:**
- Modify: `src/cha_bagan/adapters/driving/api/app.py`
- Create: `scripts/send_otlp_demo.py`
- Test: `tests/test_live_otel_ingestion.py`

**Interfaces:**
- Produces HTTP endpoints (all protected by `auth_dep`):
  - `POST /changes` (`201`) — record a real deployment/config change event
  - `POST /incidents/live` (`201`) — query live Prometheus/Loki/Tempo window (`{service, start, end, title?}`) and open an incident
  - `POST /incidents/ingest/otlp` (`201`) — ingest standard OTLP/HTTP JSON (`{service?, title?, otlp: {resourceSpans?, resourceMetrics?, resourceLogs?}, changes?}`) with strict `2 MiB` body cap and open an incident
  - Update `POST /incidents/{incident_id}/verification` body (`OperatorRequest`) with optional `recovery_otlp: dict | None = None` for direct OTLP recovery verification.

- [ ] **Step 1: Write failing FastAPI API tests in `tests/test_live_otel_ingestion.py`**
  - Test `POST /changes`, `POST /incidents/live`, `POST /incidents/ingest/otlp` status codes, auth enforcement (`401` when `CHA_BAGAN_API_TOKEN` set), invalid service name (`422`), oversized payload (`413`), and full lifecycle (`ingest -> approve -> act -> verify -> close -> PIR`).
- [ ] **Step 2: Run tests to verify failure**
  - Run: `uv run pytest tests/test_live_otel_ingestion.py -k api -v` -> Expected: FAIL (`404`).
- [ ] **Step 3: Add Pydantic models & routes in `app.py` + create `scripts/send_otlp_demo.py`**
  - `scripts/send_otlp_demo.py` uses stdlib `urllib.request` only (zero new deps), supports `--mode collector` (pushes OTLP to `http://127.0.0.1:4318/v1/{traces,metrics,logs}` + triggers `POST /incidents/live`) and `--mode direct` (pushes directly to `POST /incidents/ingest/otlp`).
- [ ] **Step 4: Run API tests**
  - Run: `uv run pytest tests/test_live_otel_ingestion.py -v` -> Expected: PASS.

---

### Task 5: Editorial Fintech Console UI — Live OTel & OTLP Ingest Panel

**Files:**
- Create: `web/src/components/LiveIngestPanel.tsx`
- Modify: `web/vite.config.ts` (proxy `/incidents`, `/changes`, `/telemetry` cleanly)
- Modify: `web/src/App.tsx`
- Modify: `web/src/style.css`

**Interfaces:**
- Consumes: `POST /incidents/live`, `POST /incidents/ingest/otlp`, `POST /changes` via `request()` in `web/src/api.ts`.
- UI Behavior (matching the warm-stone Editorial Fintech design system & Impeccable Operate mode):
  - Add a clean **Live OTel** navigation item in the sidebar (`#live-ingest`) and a quick **"Ingest Live OTel"** toggle in the topbar/empty desk.
  - Inside `LiveIngestPanel`, provide two clean tabs:
    1. **Query Live OTel Stack** (`service`, `Lookback window: 5m / 15m / 30m / Custom`, optional title -> calls `POST /incidents/live` and loads the resulting live incident right into the console!).
    2. **Direct OTLP JSON Push** (service, optional config change fields, OTLP JSON textarea / `.json` file upload + **"Load sample OTLP outage"** button -> calls `POST /incidents/ingest/otlp` and opens the incident immediately, even without Docker!).
  - Live incidents display a clear `LIVE OTEL` or `OTLP DIRECT` provenance tag in the hero meta row and work seamlessly with every existing panel (ImpactChart, Timeline, Attribution, SLO, Recovery, PIR, Audit Log).

- [ ] **Step 1: Add Vite proxy rule for `/changes` and build `LiveIngestPanel.tsx` + wire into `App.tsx` & `style.css`**
- [ ] **Step 2: Build & run Impeccable mechanical detector**
  - Run: `npm run build --prefix web` -> Expected: 0 TS errors.
  - Run: `C:\Users\DFIT\.gemini\config\skills\impeccable\scripts\impeccable.cmd detect --json --changed` -> Expected: `[]`.
- [ ] **Step 3: Visual screenshot audit at desktop (`1440x900`) and mobile (`390x844`)**
  - Confirm Live OTel tab, Direct OTLP ingest flow, and loaded live incident render cleanly with zero layout drift.

---

### Task 6: ECC Multi-Agent Review Gate & Live Docker End-to-End Verification

- [ ] **Step 1: Run ECC Specialist Reviews in parallel**
  - Invoke `python-reviewer` (hexagonal boundaries, typing, error handling)
  - Invoke `security-reviewer` (SSRF, payload size caps, auth, prompt-injection scanning on OTLP inputs)
  - Invoke `react-reviewer` (React 19 hooks, a11y, XSS safety on rendered OTLP strings)
- [ ] **Step 2: Fix any HIGH/MEDIUM review findings**
- [ ] **Step 3: Run full verification suite (`verification-before-completion`)**
  - `uv run pytest -q` (all existing 193 + new live OTel tests green)
  - `uv run ruff check .` (0 errors)
  - `npm run build --prefix web` (0 errors)
  - Live Docker Observability smoke test: `docker compose -f infra/docker-compose.observability.yml up -d` -> `uv run python scripts/send_otlp_demo.py --mode collector` -> verify live incident opened, attributed, approved, executed, verified, and closed -> `docker compose ... down -v`.
