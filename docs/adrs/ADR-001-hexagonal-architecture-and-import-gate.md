# ADR-001: Hexagonal Architecture (Ports & Adapters) and Automated AST Import Gate

- **Status:** Accepted — Implemented & Verified
- **Date:** 2026-12-04
- **Scope:** §19 Mandatory Architecture, Core Domain Isolation, Config-Only Adapter Swapping

---

## Context

CHA-BAGAN OPS AI combines deterministic FinTech service-mesh reliability math (multi-window SLO burn rates, exclusion counterfactuals, mechanism-based root-cause correlation, safety guard chains, and external AI guardrails) with replaceable external boundaries (HTTP API, SQLite/PostgreSQL storage, synthetic/live telemetry sources, deterministic/LLM/fault reasoning backends, and simulated/GitOps remediation targets).

Section 19 of the specification mandates **Hexagonal Architecture (Ports and Adapters)** with two hard engineering guarantees:

1. The domain core must import **zero** web frameworks, database drivers, HTTP clients, YAML parsers, LLM SDKs, telemetry clients, Git libraries, or Kubernetes clients.
2. Any driven adapter must be swappable live by configuration alone (for example switching `Reasoning` between `rules`, `llm`, and `fault`) without modifying domain or application code, and an automated architecture test must fail the build on any illegal import.

Without a mechanical compile/test gate, rapid iteration under hackathon time pressure tends to leak `fastapi`, `pydantic`, `sqlite3`, or `urllib` directly into domain services, making deterministic replay and live adapter swapping fragile.

---

## Decision

### 1. Four-Layer Package Structure (`src/cha_bagan/`)

We separate the codebase into four strict architectural rings:

| Layer | Directory | Responsibility |
|---|---|---|
| **Domain Core** | `src/cha_bagan/domain/` | Pure models (`models.py`), domain-owned `typing.Protocol` ports (`ports.py`), and deterministic services (`slo_evaluator.py`, `advanced_slo.py`, `attribution_engine.py`, `correlator.py`, `safety_chain.py`, `lifecycle.py`, `guardrails.py`, `agent_controls.py`). |
| **Application Core** | `src/cha_bagan/application/` | Use-case orchestration (`pipeline.py`, `incident_service.py`) implementing the driving port (`IncidentCommand`) exclusively against domain `Protocol` ports. |
| **Adapters** | `src/cha_bagan/adapters/driving/` and `src/cha_bagan/adapters/driven/` | Driving FastAPI HTTP boundary (`adapters/driving/api/app.py`) and driven implementations (`clock/`, `persistence/`, `reasoning/`, `remediation/`, `telemetry/`). Driving adapters never import driven adapters; driven adapter packages never cross-import each other. |
| **Composition Root** | `src/cha_bagan/composition/` | Sole layer permitted to read YAML/environment config (`config_loader.py`), instantiate concrete adapters, and wire them into `IncidentService` and `build_http()` (`container.py`). |

### 2. Domain-Owned Ports (`src/cha_bagan/domain/ports.py`)

- **Implemented today (6 `typing.Protocol` interfaces):**
  - Driving: `IncidentCommand` (22 methods covering scenarios, incident replay, attribution review, evidence lookup, approval, plan editing, takeover, timeout check, execution, verification, closure, SLO recompute, trajectory, PIR, calibration, autonomy/kill-switch controls, and health).
  - Driven: `Clock`, `FixtureSource`, `AuditStore`, `Remediation`, `Reasoning`.
- **Planned live-infrastructure expansion (§19 target 10 ports):** When live R7/R9/R13 infrastructure lanes land, `FixtureSource` decomposes into dedicated `MetricsQuery`, `LogQuery`, `TraceQuery`, and `ChangeEvent` ports alongside a `Notification` port, reusing the exact same composition-root wiring model.

### 3. Config-Only Adapter Wiring

`src/cha_bagan/composition/container.py` reads `config/adapters.yaml` (with environment overrides such as `CHA_BAGAN_REASONING_ADAPTER`, `CHA_BAGAN_DATA_DIR`, `CHA_BAGAN_DB`, `CHA_BAGAN_RECOVERY_DATASET`) to select concrete adapters:

- `reasoning`: `rules` (`RulesReasoningAdapter`), `llm` (`LLMReasoningAdapter`), or `fault` (`FaultReasoningAdapter`).
- `remediation`: `simulated` (`SimulatedCluster`; planned: `git_pr_saga`).
- `store`: `sqlite` (`SQLiteAuditStore`; planned: `postgres`).
- `clock`: `fixed` (`FixedClock` bound to fixture/event time).

### 4. Automated AST + Subprocess Architecture Gate

Instead of a brittle denylist, `tests/test_hexagonal_boundaries.py` enforces a strict **positive allowlist**:

1. **Resolved AST Import Check (`test_source_import_boundaries`)**: Parses every `.py` file under `domain/`, `application/`, `adapters/driving/`, and `adapters/driven/`, resolves relative imports (`node.level > 0`) via `importlib.util.resolve_name`, and asserts:
   - `domain/`: only 16 pure stdlib modules (`__future__`, `abc`, `collections`, `dataclasses`, `datetime`, `decimal`, `enum`, `functools`, `hashlib`, `itertools`, `json`, `math`, `re`, `statistics`, `typing`, `uuid`) and `cha_bagan.domain.*`.
   - `application/`: `PURE | {"time", "logging"}` and `cha_bagan.{domain,application}.*`.
   - `adapters/driving/` & `adapters/driven/`: own adapter subpackage + `cha_bagan.domain.*` (never `cha_bagan.application.*` or sibling adapter packages).
2. **Dynamic Import Ban**: Fails if `importlib`, `__import__`, `exec`, or `eval` appear as names anywhere in the enforced layers.
3. **Subprocess Transitive Side-Effect Check (`test_domain_import_has_no_framework_side_effects`)**: Imports every module in `cha_bagan.domain.*` inside a clean Python subprocess and asserts none of `fastapi`, `yaml`, `sqlite3`, `pydantic`, `uvicorn`, `starlette`, or `httpx2` appear in `sys.modules`.

---

## Consequences

### Positive
- **Deterministic, sub-second domain tests:** Every SLO, attribution, safety-chain, and guardrail rule runs in memory with zero database, HTTP, or container setup.
- **Proven config-only swap:** Switching `CHA_BAGAN_REASONING_ADAPTER=fault` (or `llm`) swaps the live reasoning backend with zero code edits in `domain/` or `application/`.
- **Regression-proof boundaries:** Any accidental `import sqlite3`, `import fastapi`, or `import yaml` inside `domain/` immediately breaks `pytest`.

### Trade-offs & Limitations
- **Wiring verbosity:** Every new cross-cutting capability requires defining a port method in `domain/ports.py`, implementing it in an adapter, and passing it from `composition/container.py`.
- **Current port granularity:** Synthetic telemetry and config changes are currently served through one consolidated `FixtureSource` port; live Prometheus/Loki/Tempo/Git adapters will split this into separate query ports as planned in `docs/planning/ARCHITECTURE.md`.

---

## Verification & Code Links

- Domain ports: [`src/cha_bagan/domain/ports.py`](../../src/cha_bagan/domain/ports.py)
- Composition root: [`src/cha_bagan/composition/container.py`](../../src/cha_bagan/composition/container.py), [`src/cha_bagan/composition/config_loader.py`](../../src/cha_bagan/composition/config_loader.py)
- Adapter configuration: [`config/adapters.yaml`](../../config/adapters.yaml)
- Architecture boundary gate: [`tests/test_hexagonal_boundaries.py`](../../tests/test_hexagonal_boundaries.py)
- Per-port contract tests & config-only swap verification: [`tests/test_port_contracts.py`](../../tests/test_port_contracts.py), [`tests/test_reasoning_and_guardrails.py`](../../tests/test_reasoning_and_guardrails.py)
