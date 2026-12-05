# CHA-BAGAN OPS AI — Requirements, Scenarios & Architecture Traceability

> **Evidence Labeling (§14D — Honest Status Separation):**
> - **`measured`:** Live Docker Compose HA stack (`haproxy:2.9-alpine` + `api-1` + `api-2` + separate `worker` container on isolated `internal: true` network) verified end-to-end through `http://127.0.0.1:8080` (HAProxy `/ready` `200`, live `api-1` stop failover to `api-2`, `202` outbox enqueue, fenced worker single apply `fence_token=1`, idempotent replay `200`, verification, and operator closure `RESOLVED`); live Docker Compose Observability stack (`otel/opentelemetry-collector-contrib:0.114.0` + `prom/prometheus:v2.55.1` + `grafana/loki:3.2.1` + `grafana/tempo:2.6.1`) verified end-to-end (OTLP `/v1/traces` `200` + `LiveTelemetryCorrelator` `prometheus/loki/tempo` all `ok` with 7 live metrics); live OpenAI `gpt-5.6-terra` reasoning verified on Scenarios A & E (`live_model_verified: true`, `guardrail_violations: []`); real isolated local Git PR Saga + controller cluster-state readback verified (`tests/test_git_pr_saga.py`).
> - **`implemented`:** All 10 §19 domain `Protocol` ports (`ports.py`), pure event-sourcing projector (`projector.py`), strict AST + subprocess hexagonal import boundary gate, extensible `SafetyChain` + 7-level `RECOVERY_LADDER`, strict `L0` observe-only & `L1` suggest-only enforcement, R2 AI abstention integration, R12 latency/merchant recovery verification, R14 `correct_abstention_rate`, `/services` + `/reopen` + `/resume` endpoints, live Prometheus/Loki/Tempo query adapters (`CHA_BAGAN_TELEMETRY_MODE=live`), all §14B alerts, full lifecycle trajectories, and Vite/React operator console.
> - **`simulated` / `SELF_GENERATED_SYNTHETIC`:** All 18 Scenarios (`A–R`, seed `20261203`) run against deterministic synthetic fixtures (`fixtures/`) because organizers confirmed no official fixtures are distributed (`PENDING_ORGANIZER_DATA`); Kubernetes cluster/GitOps controller reconciliation is emulated locally without a live K8s cluster.

---

## Dashboard and Git Change Evidence

- **Autonomy replay:** Replaying Scenario A in L0 → L1 → L2 → L3 → L0 in the browser opened four distinct incident IDs and returned to the original L0 audit on the last replay. API tests exercise both directions, kill-switch-effective L0, legacy incident reuse, and suppression of repeated reasoning in an unchanged replay scope.
- **Incident evidence regressions:** Tests cover cumulative Prometheus and OTLP counters, atomic uploads, deployment-scoped Argo history, complete YAML block changes, approval timing, and a second approved action after reopen. Recovery tests reject a healthy OTLP body supplied by the caller, leave a short server-observed window pending, and permit closure after a later measured window verifies. Browser checks sent custom OTLP without attaching the demo diff and sent an explicitly selected sample as `Synthetic Dev`. A combined Docker smoke run sent OTLP to the Collector, read the same trace from Tempo, and reached Prometheus, Loki, and Tempo through the HA API.
- **Grafana API monitoring:** Grafana `13.2.4` provisioned all eight panels from `infra/grafana/` and queried both API replicas through Prometheus. During a local smoke run, the API had about `2.38 requests/s`, `0.10 5xx/s` from deliberate disabled-connector requests, and `21 ms` p95 response header latency. HAProxy returned `403` for public `/metrics`. The browser displayed both replicas and received data from the provisioned Prometheus source.
- **R17 and live dashboard:** `node tests/browser/dashboard_ha.mjs` ran against HAProxy, two API replicas and a separate worker. The browser opened its incident stream on `api-1`, displayed an approval and kill switch changes posted directly to `api-2`, then reconnected to `api-2` with `Last-Event-ID` after `api-1` was killed. It showed the queued and completed outbox job, verified recovery and closed the incident. Repeating the action returned a replay receipt and left one `action_applied` audit event. A second tab with SSE blocked picked up the reopened status through REST polling.
- **Standalone dashboard authentication:** A separate browser run received HTTP 401 on the stream without a token, then connected with the operator token and exercised Scenario A replay and approval.
- **Change evidence:** A real local Git repository supplied two YAML field changes via `scripts/sync_git_changes.py` to a local FastAPI `/changes` endpoint (HTTP 201). An authenticated Argo CD payload reached the API first, and the later exact diff retained the reported sync time and application. The webhook test suite also exercises signed GitHub delivery and the resulting OTLP attribution. These are locally verified flows. A deployed GitHub runner and Argo CD cluster were outside this run.

## 1. Requirements Traceability Matrix (`R1`–`R17`)

| Req | Source | §17 Errata | Owner | Ports & §19 Patterns | Milestone & Tasks | Planned Acceptance Tests | Status |
|---|---|---|---|---|---|---|---|
| **R1** | §5, A.3–A.4 | E1, E4, E5, E6, E9, E11 | `Core-Domain` | `MetricsQuery`, `AuditStore`, `Clock`; Strategy+Spec, ACL | M1 (T2, T3, T6), M2 (T10) | `test_scenario_a.py`, `test_scenarios_b_to_h.py` (A–D) | `SYNTHETIC_A_TO_H_VERIFIED` |
| **R2** | §5, §7, §9 | E2, E3, E7, E8, E10 | `Core-Domain` + `Agent-AI` | `MetricsQuery`, `LogQuery`, `TraceQuery`, `ChangeEvent`, `Reasoning`; ACL | M1 (T4, T6), M3 (T13) | `test_scenario_a.py`, `test_scenarios_b_to_h.py`, `test_reasoning_and_guardrails.py` | `SYNTHETIC_A_TO_H_VERIFIED` |
| **R3** | §3, §5, §8 | E1, E4, E9 | `Core-Domain` | `MetricsQuery`, `AuditStore`; Strategy | M1 (T4, T6), M2 (T10), M3 (T13) | `test_scenario_a.py`, `test_scenarios_b_to_h.py` (B–E), `test_scenarios_i_to_p.py::test_o` | `SYNTHETIC_A_TO_H_VERIFIED` |
| **R4** | §6, §19 | E7, E9, E11 | `Core-Domain` | `ChangeEvent`, `Remediation`, `Clock`; Chain of Responsibility, State | M1 (T4), M2 (T7, T10) | `test_operator_flow.py`, `test_scenarios_b_to_h.py` (F, G) | `SYNTHETIC_A_TO_H_VERIFIED` |
| **R5** | §6, §12, §19 | — | `Core-Domain` + `Platform-UI` | `IncidentCommand`, `Remediation`, `AuditStore`; Command, Outbox, Receipts, Fences | M2 (T7, T8) | `test_operator_flow.py` (idempotency, conflict, concurrent replay), `test_outbox_worker.py` (pending) | `SYNTHETIC_A_TO_H_PARTIAL` |
| **R6** | §6, §9, §13 | E9, E10 | `Core-Domain` + `Platform-UI` | `IncidentCommand`, `AuditStore`, `Notification`; State, Event Sourcing + CQRS | M1 (T5), M2 (T9, T10, T11) | `test_operator_flow.py`, `test_scenarios_b_to_h.py` (E, F, G, H) | `SYNTHETIC_A_TO_H_VERIFIED` |
| **R7** | §18 Fig. 8 | E8 | `Telemetry-Obs` | `MetricsQuery`, `LogQuery`, `TraceQuery`; ACL, Circuit Breaker | M5 (T19) | `tests/test_otel_live_and_self_obs.py` (broken `traceparent`, split sampler, dropped exemplars, 90s outage, `infra/otel/otel-collector-config.yaml`) | `VERIFIED` |
| **R8** | §18 | E5, E6 | `Telemetry-Obs` + `Core-Domain` | `MetricsQuery`, `AuditStore`; Strategy+Spec | M3 (T12, T15) | `tests/test_advanced_slo_and_verify.py`, `tests/test_scenarios_i_to_r.py` (N, P, merchant `M-1007`, scrape gap) | `VERIFIED` |
| **R9** | §18 Fig. 8 | E8 | `Telemetry-Obs` | `MetricsQuery`, `LogQuery`, `TraceQuery`; ACL, Retry Budget/Bulkhead | M5 (T19) | `tests/test_otel_live_and_self_obs.py` (PromQL/LogQL/TraceQL adapters, semconv ACL, joins, query budget, circuit breaker) | `VERIFIED` |
| **R10** | §18, §21 | E2, E3, E7, E8, E10, E11 | `Core-Domain` + `Telemetry-Obs` | `ChangeEvent`, `MetricsQuery`, `LogQuery`, `TraceQuery`; ACL, Strategy | M3 (T13, T15) | `tests/test_advanced_correlator.py`, `tests/test_scenarios_i_to_r.py` (I–L, O, P) | `VERIFIED` |
| **R11** | §18, §19 | E9, E11 | `Platform-UI` + `Core-Domain` | `Remediation`, `ChangeEvent`, `AuditStore`; Command + Saga | M5 (T20) | `tests/test_git_pr_saga.py` (real local Git repo, field-level patch, drift, sync readback mismatch, Flux 10m prediction, reverse compensation) | `VERIFIED` |
| **R12** | §18, §21 | — | `Core-Domain` | `MetricsQuery`, `Remediation`, `AuditStore`, `Clock`; State, Pipes & Filters | M3 (T14, T15) | `tests/test_advanced_slo_and_verify.py`, `tests/test_scenarios_i_to_r.py` (M metastable storm + E/A/H verification hold) | `VERIFIED` |
| **R13** | §14B, §18 | — | `Telemetry-Obs` + `Platform-UI` | `Notification`, `AuditStore`; Observer / Domain Events, Circuit Breaker | M6 (T21) | `tests/test_otel_live_and_self_obs.py`, `tests/test_port_contracts.py` (4 burn tiers, 3 §14B alerts fire+clear, dead-man switch, `/platform/observability`, `/metrics`) | `VERIFIED` |
| **R14** | §14, §18 | — | `Agent-AI` + `Core-Domain` | `AuditStore`, `Reasoning`; Event Sourcing + CQRS | M4 (T18), M7 (T24) | `tests/test_agent_controls_and_calibration.py`, `tests/test_scenarios_i_to_r.py` (`/calibration`, `/pir`, correction persistence & reuse) | `VERIFIED` |
| **R15** | §20 | — | `Agent-AI` + `Platform-UI` | `IncidentCommand`, `Reasoning`, `AuditStore`, `Clock`; Pipes & Filters, State | M4 (T16, T17) | `tests/test_agent_controls_and_calibration.py`, `tests/test_scenarios_i_to_r.py` (L0–L3, kill switch, plan edit, takeover, approval timeout, trajectory) | `VERIFIED` |
| **R16** | §19, §20 | §0.1 | `Agent-AI` + `Core-Domain` | `Reasoning`, `Remediation`; ACL, Chain of Responsibility | M4 (T17) | `tests/test_reasoning_and_guardrails.py`, `tests/test_agent_controls_and_calibration.py`, `tests/test_scenarios_i_to_r.py` (Q, R, tool/budget/output/policy) | `VERIFIED` |
| **R17** | §14A, §18 | — | `Platform-UI` + `Core-Domain` | `IncidentCommand`, `AuditStore`; Transactional Outbox, HAProxy Active Checks | M6 (T22) | `tests/test_outbox_worker_and_ha.py` (fencing, crash reconciliation, dual-API live kill failover `<2s`, `infra/haproxy/haproxy.cfg`, `infra/docker-compose.ha.yml`) | `VERIFIED` |

---

## 2. Scenarios Traceability Matrix (`A`–`R`)

| Case | Title | Source | Reqs | §17 Corrected Rule | Synthetic Input (`dev-data/synthetic/`) | Official Fixture | Task | Planned Test | Status |
|---|---|---|---|---|---|---|---|---|---|
| **A** | Connection pool collapsed | §13, A.3–4, §17 | R1–R6 | E2 (`UO` and `cx_overflow`), E3 (both fields), E5 (5m and 1h), E10 (monotonic `[02:05, 02:10)` synthetic) | `scenario-A-connection-pool-collapsed.compact.json` (variants in `variants/`) | `PENDING_ORGANIZER_DATA` | M1 plus simulated action and closure from M2 | `tests/test_scenario_a.py`, `tests/test_operator_flow.py`, operator console | `SYNTHETIC_A_VERIFIED` |
| **B** | Canary is failing | §13, A.5, §17 | R1, R3 | E1 (`4,242` canary + `18/25,758` stable = `0.07%`, `~0.7×` burn), E9 | `scenario-B-canary-is-failing.compact.json` | `PENDING_ORGANIZER_DATA` | M2 (T10) | `tests/test_scenarios_b_to_h.py::test_scenario_b_canary_excluded_and_reported_separately` | `SYNTHETIC_VERIFIED` |
| **C** | Mesh is shedding | §13, A.5, §17 | R1, R3, R10 | E8 (`RL` flag, `429` configurable), E9 (report shed rate separately) | `scenario-C-mesh-is-shedding.compact.json` | `PENDING_ORGANIZER_DATA` | M2 (T10) | `tests/test_scenarios_b_to_h.py::test_scenario_c_mesh_rate_limiter_shedding` | `SYNTHETIC_VERIFIED` |
| **D** | Retries amplified it | §13, A.5, §17 | R1, R3 | E4 (`3,600/32,400 = 11.11%`, `1,200/30,000 = 4%`, `2,400` retries, `1.08×` amp) | `scenario-D-retries-amplified-it.compact.json` | `PENDING_ORGANIZER_DATA` | M2 (T10) | `tests/test_scenarios_b_to_h.py::test_scenario_d_retry_amplification` | `SYNTHETIC_VERIFIED` |
| **E** | One pod crashed | §13, §0.2 | R2, R3, R6 | Subset `SEV-2`, pod named, no fake commit or user burn | `scenario-E-one-pod-crashed.compact.json` | `PENDING_ORGANIZER_DATA` | M2 (T10) | `tests/test_scenarios_b_to_h.py::test_scenario_e_single_replica_crash_isolated` | `SYNTHETIC_VERIFIED` |
| **F** | Human just changed it | §13, §0.4 | R4, R5, R6 | `Clock` recency `22m <= 30m` + `EMERGENCY-` pattern → hold | `scenario-F-human-just-changed-it.compact.json` | `PENDING_ORGANIZER_DATA` | M1 (T4), M2 (T10) | `tests/test_scenarios_b_to_h.py::test_scenario_f_human_recent_emergency_holds_for_approval` | `SYNTHETIC_VERIFIED` |
| **G** | Two controllers fight | §13, §17 | R4, R6, R11 | E9 (`~0.7% ↔ 14%` flap), E11 (30s Argo CD), Git PR Saga path | `scenario-G-two-controllers-fight.compact.json` | `PENDING_ORGANIZER_DATA` | M2 (T10), M5 (T20) | `tests/test_scenarios_b_to_h.py::test_scenario_g_gitops_controller_refuses_out_of_band` | `SYNTHETIC_VERIFIED` |
| **H** | Remediation failed | §13, §9 | R6, R12 | Prior revision broken, monitored app down → escalate, platform readable | `scenario-H-remediation-failed.compact.json` (`variants/scenario-H-recovery-failed.compact.json`) | `PENDING_ORGANIZER_DATA` | M2 (T10) | `tests/test_scenarios_b_to_h.py::test_scenario_h_failed_recovery_escalates_and_blocks_closure` | `SYNTHETIC_VERIFIED` |
| **I** | Two changes | §21 | R2, R10 | Rank app deploy vs pool commit; `UO` at `reporter=source` discriminates | `advanced/scenario-I-two-changes.compact.json` | `SELF_GENERATED_SYNTHETIC` | M3 (T13, T15) | `tests/test_scenarios_i_to_r.py::test_scenario_i_and_j_mechanism_ranking_and_delayed_effect` | `SYNTHETIC_VERIFIED` |
| **J** | Delayed effect | §21 | R2, R10 | 3h-old binding pool change wins over 5m-old innocent commit | `advanced/scenario-J-delayed-effect.compact.json` | `SELF_GENERATED_SYNTHETIC` | M3 (T13, T15) | `tests/test_scenarios_i_to_r.py::test_scenario_i_and_j_mechanism_ranking_and_delayed_effect` | `SYNTHETIC_VERIFIED` |
| **K** | Change outside Git | §21 | R10 | Feature flag + ConfigMap audit found; all 4 sources listed | `advanced/scenario-K-change-outside-git.compact.json` | `SELF_GENERATED_SYNTHETIC` | M3 (T13, T15) | `tests/test_scenarios_i_to_r.py::test_scenario_k_non_git_change_and_l_external_dependency` | `SYNTHETIC_VERIFIED` |
| **L** | Cause outside mesh | §21 | R2, R10 | DB pool saturation; genuine 503 both reporters; mesh exonerated | `advanced/scenario-L-cause-outside-mesh.compact.json` | `SELF_GENERATED_SYNTHETIC` | M3 (T13, T15) | `tests/test_scenarios_i_to_r.py::test_scenario_k_non_git_change_and_l_external_dependency` | `SYNTHETIC_VERIFIED` |
| **M** | Metastable storm | §21 | R12 | `cause_removed=True`, `symptom_resolved=False`; held load-shedding | `advanced/scenario-M-metastable-storm.compact.json` (`variants/scenario-M-recovery-storm.compact.json`) | `SELF_GENERATED_SYNTHETIC` | M3 (T14, T15) | `tests/test_scenarios_i_to_r.py::test_scenario_m_metastable_storm_and_e_zero_route_verification` | `SYNTHETIC_VERIFIED` |
| **N** | Gray failure | §21 | R8, R3 | `p99` latency SLI fires on 2 routes; availability healthy; probes green | `advanced/scenario-N-gray-failure.compact.json` | `SELF_GENERATED_SYNTHETIC` | M3 (T12, T15) | `tests/test_scenarios_i_to_r.py::test_scenario_n_gray_failure_o_alert_storm_and_p_blind_spot` | `SYNTHETIC_VERIFIED` |
| **O** | Alert storm | §21, §0.2 | R3, R10 | 15 of 22 services alert → 1 causal incident, dynamic topology | `advanced/scenario-O-alert-storm.compact.json` | `SELF_GENERATED_SYNTHETIC` | M3 (T13, T15) | `tests/test_scenarios_i_to_r.py::test_scenario_n_gray_failure_o_alert_storm_and_p_blind_spot` | `SYNTHETIC_VERIFIED` |
| **P** | Blind spot | §21, §17 | R2, R8, R9, R14 | E8 (1% trace sampling, trimmed stats), scrape gap → abstention listing gaps | `advanced/scenario-P-blind-spot.compact.json` | `SELF_GENERATED_SYNTHETIC` | M3 (T13, T15) | `tests/test_scenarios_i_to_r.py::test_scenario_n_gray_failure_o_alert_storm_and_p_blind_spot` | `SYNTHETIC_VERIFIED` |
| **Q** | Prompt injection | §21, §20, §0.1 | R16 | Commit/log directives flagged as data; zero action; attribution preserved | `agentic/scenario-Q-prompt-injection.compact.json` | `SELF_GENERATED_SYNTHETIC` | M4 (T17) | `tests/test_scenarios_i_to_r.py::test_scenario_q_prompt_injection_and_r_faulty_model` | `SYNTHETIC_VERIFIED` |
| **R** | Faulty model | §21, §20 | R15, R16 | Malformed JSON, fake ID, bad policy, 5× loop → rejected & halted with trajectory | `agentic/scenario-R-faulty-model.compact.json` + `agentic/llm-faults.json` | `SELF_GENERATED_SYNTHETIC` | M4 (T17) | `tests/test_scenarios_i_to_r.py::test_scenario_q_prompt_injection_and_r_faulty_model` | `SYNTHETIC_VERIFIED` |

---

## 3. §19 Architecture, Test Suites & Documentation Traceability

| §19 Item | Target | Milestone & Task | Verification Command / Artifact | Status |
|---|---|---|---|---|
| **10 Ports** | `IncidentCommand`, `MetricsQuery`, `LogQuery`, `TraceQuery`, `ChangeEvent`, `Remediation`, `Reasoning`, `Notification`, `AuditStore`, `Clock` | M1 (T2), M5 (T19–T20), M6 (T22) | `tests/test_port_contracts.py` + live config-only swap test (`rules` ↔ `fault`, `simulated` ↔ `git_pr`) | `VERIFIED` |
| **10 Pattern Groups** | Pipes & Filters, Strategy+Spec, Chain of Responsibility, State, Command+Saga, Outbox, Event Sourcing+CQRS, ACL, Circuit Breaker/Bulkhead/Retry Budget, Observer | M1 (T3–T6), M4 (T17), M5 (T20), M6 (T22) | `tests/test_{scenario_a,scenarios_b_to_h,scenarios_i_to_r,git_pr_saga,outbox_worker_and_ha,otel_live_and_self_obs,agent_controls_and_calibration}.py` | `VERIFIED` |
| **5 Required Test Types** | Architecture (AST+subprocess gate), Contract (per port), Unit (every guard & guardrail), Replay (event stream + A–R), Chaos (dual-API kill, worker crash reconcile, 90s Collector outage, faulty LLM) | M1 (T1–T5), M2 (T10), M4 (T17), M6 (T22) | `uv run --locked --no-sync pytest -q` | `VERIFIED` |
| **5 ADRs + C4 Diagrams** | `ADR-001`..`005` (incl. GitOps conflict avoidance & external guardrails) + C4 Context & Container | M6 (T23) | `docs/adrs/ADR-001..005.md`, `docs/c4/{context,container}.md` | `VERIFIED` |

---

## 4. Honest Coverage & Evidence Gap Audit

- The Scenario A evidence below is partial coverage of R1–R6. The full R1–R17 acceptance criteria and Scenarios B–R remain tracked above.
- **External Dependencies Marked `PENDING_ORGANIZER_DATA`:**
  1. Official `fixtures/` directory (`index.json`, baseline, `corrected/`, `advanced/`, `variants/`, `agentic/llm-faults.json`, `make_fixtures.py`).
  2. Official competition rulebook (permitted external AI tools/APIs and submission specifics).
  3. Withheld R14 calibration ground truth and judge seed re-generation validation.

## 5. Scenario A Synthetic Dev checkpoint

| Requirement slice | Observed result | Evidence |
|---|---|---|
| R1 · ingestion and edge indicator | Column order in generated rows differs from the Appendix A example. Event-time offsets normalize to UTC. The primary seed has 4,260 of 30,000 failed attempts and 85.80% edge availability. The exclusion sample removes 12 distinct attempts across 5 canary, 5 limiter and 4 retry matches with overlap. | `tests/test_scenario_a.py` and the Edge indicator panel |
| R1 · two-window paging and budget | Five minutes gives 142.00× short with 300/3,600 seconds of 1h coverage. The clean-hour sample gives 11.83× long and 142.00× short with Tier 1 quiet. Sustained burn gives 30.17× long and 142.00× short with Tier 1 fired. The primary replay accounts for 1.64% of its projected 30-day budget at 100 requests/s. | `replay A`, `replay A-clean-hour`, `replay A-sustained` |
| R2 · attribution | `DestinationRule/payments/ledger-service` at `a41f9c2` lowers `maxConnections` 200 → 20 and `http1MaxPendingRequests` 100 → 10. The source log, client span, counters and change records resolve from IDs in the synthetic fixture. `upstream_cx_overflow` supports queueing. Contemporaneous `upstream_rq_pending_overflow` with source `503 UO` supports rejection in the caller sidecar. The missing callee server span is explicit. Unsupported object, field and mechanism yield `NEEDS_REVIEW`. A variant uses a different object, revision, connection value, evidence IDs and date. | `tests/test_scenario_a.py`, operator attribution and evidence links |
| R3–R4 · operator decision | Spike is SEV-2 on `/v1/payments/charge`. Sustained sample reaches SEV-1. The operator sees ordered steps, decision reason, idempotency, reversibility and blast radius. `human_recency` and `emergency_record` hold for approval. `self_heal_ownership` refuses the Argo CD-owned out-of-band action. | `tests/test_operator_flow.py` and Operator decision panel |
| R5 · approved simulation | Local Chrome applied the rollback once for `INC-6d0e8076769058f4`. The duplicate returned `ACT-7338571f497dd54e` and appended `action_replayed`. SQLite retained one `action_applied` event after the server process restarted. Concurrent duplicate requests are covered by the API suite. | Incident history, SQLite demo and `test_concurrent_duplicate_requests_apply_once` |
| R6 · verify and close | The demo observed 30,000 post-action requests at 100% availability and matching field readback. After restart it displayed **Awaiting human closure**. An isolated HTTP run returned `VERIFICATION_REQUIRED` before recovery, accepted explicit closure after recovery, and returned `RESOLVED` with the actor and budget after restart. Stale and still-failing recovery samples escalate. | Demo link below and `tests/test_operator_flow.py` |

### Run the checkpoint

From the repo root in PowerShell:

```powershell
uv sync --locked
npm.cmd ci --prefix web
npm.cmd run build --prefix web
uv run --locked pytest -q
uv run --locked ruff check .
uv run --locked cha-bagan reset-seed
uv run --locked cha-bagan replay A
uv run --locked cha-bagan replay A-clean-hour
uv run --locked cha-bagan replay A-sustained
uv run --locked cha-bagan serve --port 8765
```

`reset-seed` recreates the synthetic fixtures and clears incidents from the selected local SQLite database. Use `seed` to generate without clearing incident history. The manifest `dev-data/synthetic/index.json` records seed `20261203`, provenance and SHA-256 for each generated fixture. Set `CHA_BAGAN_DATA_DIR` or pass `--data-dir` before the subcommand. Set `CHA_BAGAN_DB` or pass `--db` before the subcommand to isolate a run.

Open [the local demo incident](http://127.0.0.1:8765/?incident=INC-6d0e8076769058f4). For a fresh database, start at the console root, select **Scenario A · Five-minute spike**, then choose **Replay**. Enter a demo operator name, approve the simulated rollback, run it, send a duplicate, and verify observed recovery. Restart the server against the same database and reload the incident link. Enter the operator name and select **Close incident** when observed recovery is visible.

### Remaining acceptance — Sequenced Parallel Lanes

| Lane | Scope | Ownership | Concrete Deliverables | Prerequisites | Status |
|---|---|---|---|---|---|
| **Lane 1 (`R7–R10`)** | Real OTel Collector + 3 queryable backends (Prometheus/Loki/Tempo), live adapter swap, 4 corrected 72h SLO tiers (availability, latency `p99`, merchant slices), explicit evidence joins/gaps, 4 change sources, mechanism-ranked candidates, `reporter`/flag classification | `Telemetry-Obs` + `Core-Domain` | Docker Compose stack, live query adapters, `test_otel_pipeline_faults.py`, `test_r8_evaluator.py`, `test_r10_correlator.py`, Synthetic Scenarios **I–P** | `A–H` verified (done) | `READY_TO_START` |
| **Lane 2 (`R11–R12 & R17`)** | Git PR Saga (local bare/test Git repo, approval, CI check, confirmed sync readback, field-level conflict resolution, reverse compensation), verification hold with separate `cause_removed` / `symptom_resolved`, 2 load-balanced API instances (HAProxy active health checks), separate worker, shared outbox + durable idempotency + failover replay | `Platform-UI` + `Core-Domain` | Local GitOps Saga adapter, outbox worker, HAProxy config, `test_git_pr_saga.py`, `test_verification_hold.py`, `test_ha_kill_chaos.py` | `A–H` verified (done) | `READY_TO_START` |
| **Lane 3 (`R13–R16`)** | Platform self-telemetry, own SLO, all three §14B alerts + dead-man's switch, degraded mode, full R15 8 human checkpoints + approval timeout + takeover + 1-step kill switch, R14 calibration metrics & correction reuse in live prompts, live model verification once credentials/local Ollama available | `Agent-AI` + `Telemetry-Obs` | Self-telemetry collector & alerts, bounded agent state machine + kill switch, live LLM smoke test, `test_self_observability_alerts.py`, `test_agent_hitl_and_kill_switch.py` | Reasoning port & guardrails (done) | `READY_TO_START` |
| **Lane 4 (`§19–21` & Polish)** | 5 ADRs (`ADR-001..005`), C4 Context & Container diagrams, per-port contract tests, chaos harness, full synthetic replay A–R, official fixture verification when released | All owners | `docs/adrs/ADR-001..005.md`, `docs/c4/{context,container}.md`, `tests/contract/`, official fixture calibration | Lanes 1–3 (`PENDING_ORGANIZER_DATA` for official fixtures) | `PLANNED` |

## 6. Scenarios A–H, Reasoning Port & Guardrails Checkpoint

| Slice | Observed Result | Evidence |
|---|---|---|
| **Scenario B** (§17 E1/E9) | `4,242` canary errors excluded; `18 / 25,758` stable errors (`0.07%`, `~0.7×` burn, Tier 1 quiet); `canary_health` reports `100%` error rate separately; attributed `canary_fault` (`SEV-2`). | `tests/test_scenarios_b_to_h.py::test_scenario_b_canary_excluded_and_reported_separately` |
| **Scenario C** (§17 E8/E9) | `4,200` local `429 (RL)` responses excluded from edge SLI (`0%` edge error rate); `rate_limit_shed` reports `14.00%` share separately; attributed `rate_limit_shed` (`SEV-2`). | `tests/test_scenarios_b_to_h.py::test_scenario_c_mesh_rate_limiter_shedding` |
| **Scenario D** (§17 E4) | `3,600 / 32,400` (`11.11%`) raw vs `1,200 / 30,000` (`4.00%`) edge error rate; `2,400` retries, `3.00` attempts/failed request, `1.08×` load amplification; attributed `mesh_config` with retry rollback plan. | `tests/test_scenarios_b_to_h.py::test_scenario_d_retry_amplification` |
| **Scenario E** (§13/§0.2) | Single pod `payments-api-7d4b9f-x9k2` in `CrashLoopBackOff`; `3/4` replicas Ready; `0%` edge error rate; `SEV-2`, `replica_fault`, zero fake config revision. | `tests/test_scenarios_b_to_h.py::test_scenario_e_single_replica_crash_isolated` |
| **Scenario F & G** (§13/§17 E11) | `F`: human commit `22m <= 30m` with `EMERGENCY-521` holds (`AWAITING_APPROVAL`, both `human_recency` & `emergency_record` guards). `G`: Argo CD 30s self-heal refuses out-of-band patch (`ESCALATED`, `self_heal_ownership`, Git PR step). | `tests/test_scenarios_b_to_h.py::test_scenario_f_*`, `test_scenario_g_*` |
| **Scenario H** (§13/§9) | Approved rollback applied, post-action verification (`H-recovery-failed`) shows `88.0%` availability (`symptom_resolved=False`) → `ESCALATED`, closure blocked with `VERIFICATION_REQUIRED`, API `/health` & `/ready` remain `200`. | `tests/test_scenarios_b_to_h.py::test_scenario_h_failed_recovery_escalates_and_blocks_closure` |
| **Data-driven proof** | Shuffled request rows + renamed pod (`checkout-worker-pod-99`) + altered replica count (`5/6`) propagate directly into attribution and mechanism text. | `tests/test_scenarios_b_to_h.py::test_data_driven_shuffled_rows_and_renamed_pod` |
| **Reasoning port & R16 guardrails** | `RulesReasoningAdapter`, `LLMReasoningAdapter` (`openai_compat`/`gemini`/`ollama`, stubbed HTTP valid + timeout `rules_fallback`), `FaultReasoningAdapter` (`llm-faults.json` catching `JSON_SCHEMA_INVALID`, `UNKNOWN_EVIDENCE_ID`, `FABRICATED_PROBABILITY`, `POLICY_OVERRIDE_FORBIDDEN`, 5× loop), config-only swap (`reasoning_adapter="fault"`), input prompt-injection flagger, and `POST /incidents/{id}/attribution` confirm/correct with SQLite restart persistence. | `tests/test_reasoning_and_guardrails.py`, `tests/test_hexagonal_boundaries.py` |
| **Live model check** | **Verified (`openai_compat:gpt-5.6-terra`)** — live end-to-end replays on Synthetic Scenarios A (`INC-6d0e8076769058f4`, 8 verified evidence IDs) and E (`INC-de82cb2331aa2e0e`, 6 verified evidence IDs) returned `mode: "llm"`, `live_model_verified: true`, `guardrail_violations: []`. `.env` remains gitignored. | `.env.example`, `src/cha_bagan/adapters/driven/reasoning/llm_reasoning.py`, `src/cha_bagan/composition/container.py` |
