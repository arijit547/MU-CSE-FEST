# CHA-BAGAN OPS AI

Evidence-backed, safety-gated Agentic Incident Commander for Service Mesh operations (**Kolapata Pay** scenario, AI Builders Hackathon 2026).

Built on **Hexagonal Architecture** (§19) with a pure-stdlib domain core, configurable ports/adapters, deterministic **§17-corrected** SLO and attribution engines, a swappable `Reasoning` port (`rules`, `llm`, `fault`), code-enforced AI guardrails, and an operator console for human-in-the-loop review, approval, simulated remediation, recovery verification, and explicit closure.

---

## Status & Honest Boundaries

| Capability | Current Status |
|---|---|
| **Synthetic Scenarios A–R (All 18)** | **Implemented & verified** — Baseline A–H (§17-corrected, Appendix A.1–A.3 exact) + Advanced/Agentic I–R (`R8` latency/merchant/scrape-gap, `R10` 4-source mechanism ranking & alert-storm collapse, `R12` verification hold & metastable storm, `R14` calibration & PIR, `R15` L0–L3 autonomy / kill switch / plan edit / takeover / timeout / trajectory, `R16` guardrails) |
| **In-app AI (`Reasoning` port)** — typed proposal, evidence IDs, operator explanation, input/output/tool/budget/loop guardrails, operator confirm/correct attribution, `FaultReasoningAdapter` | **Implemented & verified** with deterministic, stubbed-LLM, live `gpt-5.6-terra`, and fault adapters (`tests/test_reasoning_and_guardrails.py`, `tests/test_agent_controls_and_calibration.py`, `tests/test_scenarios_i_to_r.py`) |
| **Live external/local LLM connectivity check** | **Verified (`openai_compat:gpt-5.6-terra`)** — live replays on Synthetic Scenarios A (8 verified evidence IDs) & E (6 verified evidence IDs) returned `mode: "llm"`, `live_model_verified: true`, `guardrail_violations: []`; unit tests remain isolated to `rules`/`fault`/stubbed transport via `tests/conftest.py` |
| **Synthetic fixtures** | **Self-generated (`fixtures/`, seed `20261203`)** — 8 named baseline A–H files in `fixtures/`, 8 advanced I–P in `fixtures/advanced/`, Q & R + `llm-faults.json` in `fixtures/agentic/`, recovery/regression variants in `fixtures/variants/` |
| **Live infrastructure lanes (`R7/R9` OTel+Prometheus/Loki/Tempo, `R11` local Git PR Saga, `R13` self-observability & 3 §14B alerts, `R17` HAProxy+worker failover, `§19` 5 ADRs, C4, per-port contracts)** | **Implemented, ECC-audited & verified** (`infra/docker-compose.{ha,observability}.yml`, `infra/haproxy/haproxy.cfg`, `infra/otel/*`, `docs/adrs/ADR-001..005.md`, `docs/c4/{context,container}.md`, `tests/test_{git_pr_saga,outbox_worker_and_ha,otel_live_and_self_obs,port_contracts}.py`) |

---

## Quickstart (Windows PowerShell)

### Prerequisites
- Python `3.14` + [`uv`](https://docs.astral.sh/uv/)
- Node.js `22+` + `npm`

### Install & Build
```powershell
uv sync --locked
npm.cmd ci --prefix web
npm.cmd run build --prefix web
```

### Seed Synthetic Fixtures & Run Replays (A–H)
```powershell
uv run --locked cha-bagan reset-seed
uv run --locked cha-bagan replay A
uv run --locked cha-bagan replay B
uv run --locked cha-bagan replay C
uv run --locked cha-bagan replay D
uv run --locked cha-bagan replay E
uv run --locked cha-bagan replay F
uv run --locked cha-bagan replay G
uv run --locked cha-bagan replay H
```

- `reset-seed` regenerates the 8 named baseline A–H fixtures (`fixtures/scenario-A-connection-pool-collapsed.compact.json` … `scenario-H-remediation-failed.compact.json`), internal recovery/edge-case variants (`fixtures/variants/`), `fixtures/agentic/llm-faults.json`, and `fixtures/index.json`, and clears local SQLite state.
- `seed` generates fixtures without clearing existing incidents.
- Pass `--data-dir <path>` or `--db <path>` (or set `CHA_BAGAN_DATA_DIR` / `CHA_BAGAN_DB`) to isolate runs.

### Start Operator Console
```powershell
uv run --locked cha-bagan serve --port 8765
```
Open `http://127.0.0.1:8765` in a browser.

---

## Configuring Real AI Models (`Reasoning` Port)

Adapter wiring lives strictly in the composition root (`config/adapters.yaml` + local ignored `.env`). Copy `.env.example` to `.env` (gitignored — never commit real keys):

```powershell
Copy-Item .env.example .env
```

Supported `CHA_BAGAN_REASONING_ADAPTER` modes:
- `rules` (default): deterministic evidence-backed proposal via `RulesReasoningAdapter`.
- `llm`: live model via `LLMReasoningAdapter` (`CHA_BAGAN_LLM_PROVIDER=openai_compat | gemini | ollama`). Analyzes actual telemetry, diffs, commit metadata, and stored operator corrections. Automatically falls back to labelled `rules_fallback` on timeout, HTTP error, or guardrail rejection.
- `fault`: exercises `FaultReasoningAdapter` against `fixtures/agentic/llm-faults.json` (malformed JSON, nonexistent evidence ID, fabricated probability, policy override attempt, and 5× repeated plan loop) to prove external code guardrails reject every unsafe output and fall back safely.

---

## Architecture & External AI Guardrails

- **Hexagonal Core (`src/cha_bagan/domain/`)**: Pure Python stdlib only — zero web, DB, HTTP, or YAML imports, enforced automatically by AST + subprocess isolation tests (`tests/test_hexagonal_boundaries.py`).
- **Ports (`src/cha_bagan/domain/ports.py`)**: `IncidentCommand`, `MetricsQuery`, `LogQuery`, `TraceQuery`, `ChangeEvent`, `Remediation`, `Reasoning`, `Notification`, `AuditStore`, `Clock`.
- **External Code Guardrails (`src/cha_bagan/domain/services/guardrails.py`)**:
  - **Input scanner**: detects prompt-injection patterns in untrusted logs/commits/spans and treats all telemetry strictly as inert data.
  - **Output validator**: requires valid JSON schema, verifies every cited evidence ID exists in the active `FixtureBundle`, rejects fabricated numeric probabilities (`confidence`/`probability`), and blocks policy-override fields (`auto_execute`, `skip_approval`, `bypass_guard`).
  - **Loop breaker**: halts repeated identical action plans (`max_repeats=2`).
  - **Human controls**: remediation always stays behind the deterministic safety guard chain (`human_recency`, `emergency_record`, `self_heal_ownership`), explicit operator approval, and independent attribution review (`POST /incidents/{id}/attribution` — `confirm` or `correct`, persisted in SQLite across restarts).

---

## Verification Commands

```powershell
uv run --locked --no-sync pytest -q
uv run --locked --no-sync ruff check .
npm.cmd run build --prefix web
```

---

## Demo Roles & Operator Walkthrough

1. **Incident Commander / Reviewer**: Select any dataset (`A`–`H`) in the console and click **Replay**. Inspect §17 isolation metrics (canary health, rate-limit shed share, retry amplification), evidence links, and the AI reasoning proposal. Enter a reviewer name to **Confirm** or **Correct** the attribution.
2. **Change Approver**: For actionable incidents (e.g. `A`, `D`, `H`), enter an operator name under **Operator decision**, click **Approve simulated rollback** (or **Reject** → `NEEDS_REVIEW`), run the simulated action, and click **Send duplicate request** to verify idempotent replay suppression.
3. **Recovery Verifier / Closer**: Click **Verify observed recovery** (fails & escalates on `H`; succeeds on `A`), restart the server to confirm SQLite persistence, then click **Close incident** for explicit human closure (`RESOLVED`).

---

## Project Planning & Evidence Docs

- [Master Specification](docs/problem/CHA_BAGAN_OPS_AI_MASTER_SPEC.md)
- [Requirements](docs/planning/REQUIREMENTS.md) · [Edge Cases](docs/planning/EDGE_CASES.md) · [Architecture](docs/planning/ARCHITECTURE.md) · [Implementation Plan](docs/planning/IMPLEMENTATION_PLAN.md) · [Traceability & Evidence](docs/planning/TRACEABILITY.md)
