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

## Live Operator Dashboard

The console refreshes recent incidents, selected incident details, audit history, the latest outbox job, and platform controls as events arrive. Operator actions still use REST. `Connected`, `Reconnecting`, `Disconnected`, and `Polling Fallback` show the connection state. **Refresh dashboard** also works independently of the stream.

### Run locally or with HAProxy

```powershell
npm.cmd run build --prefix web
uv run --locked cha-bagan serve --port 8765
```

For the HA demo, seed the fixtures before bringing up Compose and open [the console through HAProxy](http://127.0.0.1:8080/).

```powershell
uv run --locked cha-bagan seed
npm.cmd run build --prefix web
docker compose -f infra/docker-compose.ha.yml up -d --build
```

Open the console in two tabs. In one tab, replay Scenario A. Select it from **Open recent incident** in the other tab. Approve and run the action in the first tab. Watch the second tab show the worker result, verification, and closure without reloading. For failover, stop one API container during the flow and keep the same `:8080` URL. Use the dedicated test stack below for a repeatable check that stops the replica currently serving the stream.

### Stream endpoints and authentication

| Endpoint | Response |
|---|---|
| `GET /platform/stream` | Named SSE notifications for incidents, platform controls, calibration, health and worker jobs. |
| `GET /incidents/{incident_id}/stream` | Only the selected incident's SSE notifications, plus dashboard reset. |
| `GET /platform/dashboard/incidents` | Up to 100 recent incident summaries for the incident picker. |
| `GET /platform/dashboard/status` | Platform alert/degraded state across recent replica samples and worker heartbeat availability. |
| `GET /incidents/{incident_id}/worker` | Latest job number, state, attempt count and update time. |

Streams use `text/event-stream`. A notification has a decimal `id`, an `event` name, and JSON `data` containing only the relevant incident ID and audit sequence when available. A new or stale cursor receives a `snapshot` instruction. Reconnects supply `Last-Event-ID`, retry with backoff, and reload the authoritative REST snapshot. After repeated connection failures the UI polls REST every five seconds while still trying SSE. Heartbeat comments default to ten seconds. `.env.example` lists the polling interval and per-process connection limit.

When `CHA_BAGAN_API_TOKEN` is set, both SSE endpoints and their dashboard read endpoints require the operator bearer token. The console prompts for it, keeps it in page memory, and sends it in the `Authorization` header. Roles and incident-level permissions follow the existing API's shared-token model. Use HTTPS when serving the console beyond localhost.

### Browser failover test on an isolated stack

```powershell
uv run --locked cha-bagan seed
npm.cmd run build --prefix web
npm.cmd install --prefix .ops/sse-e2e --no-save --no-package-lock playwright
$env:NODE_PATH = (Resolve-Path .ops/sse-e2e/node_modules).Path
$env:CHA_BAGAN_BROWSER_CHANNEL = 'msedge'
docker compose -p cha-bagan-sse-test -f infra/docker-compose.ha.yml up -d
node tests/browser/dashboard_ha.mjs
docker compose -p cha-bagan-sse-test -f infra/docker-compose.ha.yml down
```

Use an unused host port `8080` and run the dedicated stack with the API token unset for this test. The script resets only the named test stack's data, stops one replica while the browser is connected, checks replay through HAProxy, and checks REST fallback with streams blocked in a second browser tab. Set `CHA_BAGAN_BROWSER_CHANNEL` for an installed Chrome/Edge channel, or install Playwright Chromium and leave it unset.

## Grafana API Monitoring

Open [CHA-BAGAN API Monitoring](http://127.0.0.1:3001/d/cha-bagan-api/cha-bagan-api-monitoring). Docker Compose provisions the dashboard and its Prometheus data source. Grafana is bound to localhost with a read-only viewer, using host port `3001` so the Docker default `3000` is available for other apps.

On a fresh HA setup, start the two stacks under the same Compose project so Prometheus can scrape each API on the private network.

```powershell
uv run --locked cha-bagan seed
npm.cmd run build --prefix web
docker compose -f infra/docker-compose.ha.yml -f infra/docker-compose.observability.yml up -d --build
```

If HA and observability already run as separate Compose projects, connect Prometheus, Loki, and Tempo to the HA project's backend network with the service names the APIs expect. Substitute your project names. Repeat each attachment after recreating that container.

```powershell
docker compose -p infra -f infra/docker-compose.observability.yml up -d
foreach ($service in 'prometheus', 'loki', 'tempo') {
    $container = docker compose -p infra -f infra/docker-compose.observability.yml ps -q $service
    docker network connect --alias $service cha-bagan-sse-demo_backend $container
}
```

For a standalone API on port `8765`, the API must be reachable from Docker at `host.docker.internal:8765`. Select **Standalone** in Grafana. Choose an instance or leave **All** selected to aggregate the traffic panels across both replicas.

**What the dashboard shows** · Prometheus scrape health per replica, request rate by endpoint, 5xx rate, p95 time to response headers, and p99 pipeline stage duration. Health probes, Prometheus scrapes and static assets are excluded from API request counts. Route templates group incident paths without exposing incident IDs as metric labels. The 5xx panels cover responses from FastAPI. HAProxy keeps its public `/metrics` block in place.

## GitHub and Argo CD Change Evidence

`POST /webhooks/github` accepts signed GitHub push and merged-PR metadata. The GitHub Actions workflow runs `scripts/sync_git_changes.py` to extract exact before/after YAML field values from Git and POST them to `/changes`. Configure `CHA_BAGAN_API_URL` and the API token in repository secrets to enable that delivery. `POST /webhooks/argocd` accepts authenticated Argo CD Notifications and associates the rollout timestamp with the Git revision even when the exact YAML diff arrives later. The Argo CD ConfigMap shows how to subscribe Applications to sync notifications.

To inspect what the diff sender produces locally, run `uv run --locked python scripts/sync_git_changes.py --base HEAD~1 --head HEAD --dry-run`. GitHub, workflow, and Argo CD credentials are documented in `.env.example`.

Successful rollout observations are stored separately from Git commits and scoped to the Argo application and reported environment or cluster. Include matching deployment labels on telemetry when the rollout is scoped. The combined HA and observability Compose command connects both APIs to Prometheus, Loki, and Tempo. Set `CHA_BAGAN_TELEMETRY_MODE=fixture` for an HA-only run.

The built-in OTLP sample is labeled **Synthetic Dev**. Its optional example diff stays with that incident. Live recovery uses server-collected post-action counters, and **Verify observed recovery** can be retried when evidence is pending. Uploaded trace samples can be explored as samples. Live burn decisions use observed counter deltas and display an evidence gap when those counters are unavailable.

## Configuring Real AI Models (`Reasoning` Port)

Adapter wiring lives strictly in the composition root (`config/adapters.yaml` + local ignored `.env`). Copy `.env.example` to `.env` (gitignored — never commit real keys):

```powershell
Copy-Item .env.example .env
```

Supported `CHA_BAGAN_REASONING_ADAPTER` modes:
- `rules` (default): deterministic evidence-backed proposal via `RulesReasoningAdapter`.
- `llm`: live model via `LLMReasoningAdapter` (`CHA_BAGAN_LLM_PROVIDER=openai_compat | gemini | ollama`). Analyzes actual telemetry, diffs, commit metadata, and stored operator corrections. Automatically falls back to labelled `rules_fallback` on timeout, HTTP error, or guardrail rejection.
- `fault`: exercises `FaultReasoningAdapter` against `fixtures/agentic/llm-faults.json` (malformed JSON, nonexistent evidence ID, fabricated probability, policy override attempt, and 5× repeated plan loop) to prove external code guardrails reject every unsafe output and fall back safely.

For an existing HA stack, set `CHA_BAGAN_REASONING_ADAPTER=llm` and the provider settings in `.env`. Recreate the two API services with the same Compose project name and `--env-file .env` so the containers receive those settings. For a reasoning-only demo, use effective autonomy **L1** and replay a scenario. Each synthetic fixture has a separate replay per effective autonomy and kill switch state. Repeating the same settings opens that replay's saved incident and audit history. L0 skips the model call.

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
