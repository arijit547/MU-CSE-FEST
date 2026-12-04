# CHA-BAGAN OPS AI — Requirements, Scenarios & Architecture Traceability

> The Scenario A analogue has a verified **Synthetic Dev** vertical slice for parts of R1–R6. Official fixture replay and organizer-dependent calibration remain **`PENDING_ORGANIZER_DATA`**. The matrix retains the full-platform acceptance targets.

---

## 1. Requirements Traceability Matrix (`R1`–`R17`)

| Req | Source | §17 Errata | Owner | Ports & §19 Patterns | Milestone & Tasks | Planned Acceptance Tests | Status |
|---|---|---|---|---|---|---|---|
| **R1** | §5, A.3–A.4 | E1, E4, E5, E6, E9, E11 | `Core-Domain` | `MetricsQuery`, `AuditStore`, `Clock`; Strategy+Spec, ACL | M1 (T2, T3, T6), M2 (T10) | `test_acl.py`, `test_slo_evaluator.py`, `test_scenarios_a_to_h.py::test_a..d` | `SYNTHETIC_A_PARTIAL` |
| **R2** | §5, §7, §9 | E2, E3, E7, E8, E10 | `Core-Domain` + `Agent-AI` | `MetricsQuery`, `LogQuery`, `TraceQuery`, `ChangeEvent`, `Reasoning`; ACL | M1 (T4, T6), M3 (T13) | `test_attribution_safety.py`, `test_scenarios_a_to_h.py`, `test_scenarios_i_to_p.py` | `SYNTHETIC_A_PARTIAL` |
| **R3** | §3, §5, §8 | E1, E4, E9 | `Core-Domain` | `MetricsQuery`, `AuditStore`; Strategy | M1 (T4, T6), M2 (T10), M3 (T13) | `test_attribution_safety.py`, `test_scenarios_a_to_h.py::test_b..e`, `test_scenarios_i_to_p.py::test_o` | `SYNTHETIC_A_PARTIAL` |
| **R4** | §6, §19 | E7, E9, E11 | `Core-Domain` | `ChangeEvent`, `Remediation`, `Clock`; Chain of Responsibility, State | M1 (T4), M2 (T7, T10) | `test_attribution_safety.py::test_human_recency_exact_30m_boundary_with_fixed_clock`, `test_scenarios_a_to_h.py::test_f_g` | `SYNTHETIC_A_PARTIAL` |
| **R5** | §6, §12, §19 | — | `Core-Domain` + `Platform-UI` | `IncidentCommand`, `Remediation`, `AuditStore`; Command, Outbox, Receipts, Fences | M2 (T7, T8) | `test_api_validation_and_e2e.py::test_replay_after_resolved_and_payload_conflict`, `test_outbox_worker.py` (Phase-B, stale-fence, crash reconcile) | `SYNTHETIC_A_PARTIAL` |
| **R6** | §6, §9, §13 | E9, E10 | `Core-Domain` + `Platform-UI` | `IncidentCommand`, `AuditStore`, `Notification`; State, Event Sourcing + CQRS | M1 (T5), M2 (T9, T10, T11) | `test_lifecycle.py`, `test_verification_closure.py`, `test_scenarios_a_to_h.py::test_h` | `SYNTHETIC_A_PARTIAL` |
| **R7** | §18 Fig. 8 | E8 | `Telemetry-Obs` | `MetricsQuery`, `LogQuery`, `TraceQuery`; ACL, Circuit Breaker | M5 (T19) | `tests/integration/test_otel_pipeline_faults.py` (broken `traceparent`, split sampler, dropped exemplars, 90s outage) | `PLANNED` |
| **R8** | §18 | E5, E6 | `Telemetry-Obs` + `Core-Domain` | `MetricsQuery`, `AuditStore`; Strategy+Spec | M3 (T12, T15) | `tests/unit/test_r8_evaluator.py`, `test_scenarios_i_to_p.py::test_n_p` | `PLANNED` |
| **R9** | §18 Fig. 8 | E8 | `Telemetry-Obs` | `MetricsQuery`, `LogQuery`, `TraceQuery`; ACL, Retry Budget/Bulkhead | M5 (T19) | `tests/integration/test_live_query_correlation.py`, live adapter swap test | `PLANNED` |
| **R10** | §18, §21 | E2, E3, E7, E8, E10, E11 | `Core-Domain` + `Telemetry-Obs` | `ChangeEvent`, `MetricsQuery`, `LogQuery`, `TraceQuery`; ACL, Strategy | M3 (T13, T15) | `tests/unit/test_r10_correlator.py`, `test_scenarios_i_to_p.py::test_i..l_o` | `PLANNED` |
| **R11** | §18, §19 | E9, E11 | `Platform-UI` + `Core-Domain` | `Remediation`, `ChangeEvent`, `AuditStore`; Command + Saga | M5 (T20) | `tests/integration/test_git_pr_saga.py` (field-level patch, drift, sync readback mismatch, Flux 10m prediction, guarded reverse compensation) | `PLANNED` |
| **R12** | §18, §21 | — | `Core-Domain` | `MetricsQuery`, `Remediation`, `AuditStore`, `Clock`; State, Pipes & Filters | M3 (T14, T15) | `tests/unit/test_verification_hold.py` (live field readback + hold reset), `test_scenarios_i_to_p.py::test_m` | `PLANNED` |
| **R13** | §14B, §18 | — | `Telemetry-Obs` + `Platform-UI` | `Notification`, `AuditStore`; Observer / Domain Events, Circuit Breaker | M6 (T21) | `tests/integration/test_self_observability_alerts.py` (4 visible burn-tier evaluations, 3 §14B alerts fire+clear, dead-man switch, degraded mode) | `PLANNED` |
| **R14** | §14, §18 | — | `Agent-AI` + `Core-Domain` | `AuditStore`, `Reasoning`; Event Sourcing + CQRS | M4 (T18), M7 (T24) | `tests/unit/test_calibration_and_pir.py` (correction alters later decision) | `PLANNED` (`PENDING_ORGANIZER_DATA` for withheld ground truth) |
| **R15** | §20 | — | `Agent-AI` + `Platform-UI` | `IncidentCommand`, `Reasoning`, `AuditStore`, `Clock`; Pipes & Filters, State | M4 (T16, T17) | `tests/integration/test_agent_hitl_and_kill_switch.py` (typed `next_step`, 8 checkpoints, approval/timeout & takeover races, `resume_agent`, 1-step kill switch) | `PLANNED` |
| **R16** | §19, §20 | §0.1 | `Agent-AI` + `Core-Domain` | `Reasoning`, `Remediation`; ACL, Chain of Responsibility | M4 (T17) | `tests/replay/test_scenarios_q_r.py` (Scenario Q injection, Scenario R faulty JSON/fake ID/policy/5× loop) | `PLANNED` |
| **R17** | §14A, §18 | — | `Platform-UI` + `Core-Domain` | `IncidentCommand`, `AuditStore`; Transactional Outbox, HAProxy Active Checks | M6 (T22) | `tests/chaos/test_ha_kill_chaos.py` (measured ≤4s ejection target, kill `api-1`/worker/Collector/LLM mid-incident, single-mutation replay) | `PLANNED` |

---

## 2. Scenarios Traceability Matrix (`A`–`R`)

| Case | Title | Source | Reqs | §17 Corrected Rule | Synthetic Input (`dev-data/synthetic/`) | Official Fixture | Task | Planned Test | Status |
|---|---|---|---|---|---|---|---|---|---|
| **A** | Connection pool collapsed | §13, A.3–4, §17 | R1–R6 | E2 (`UO` and `cx_overflow`), E3 (both fields), E5 (5m and 1h), E10 (monotonic `[02:05, 02:10)` synthetic) | `scenario-A.compact.json` and manifest-listed variants | `PENDING_ORGANIZER_DATA` | M1 plus simulated action and closure from M2 | `tests/test_scenario_a.py`, `tests/test_operator_flow.py`, operator console | `SYNTHETIC_A_VERIFIED` |
| **B** | Canary is failing | §13, A.5, §17 | R1, R3 | E1 (`4,242` canary + `18/25,758` stable = `0.07%`, `~0.7×` burn), E9 | `scenario-B.compact.json` | `PENDING_ORGANIZER_DATA` | M2 (T10) | `test_scenarios_a_to_h.py::test_b` | `PLANNED` |
| **C** | Mesh is shedding | §13, A.5, §17 | R1, R3, R10 | E8 (`RL` flag, `429` configurable), E9 (report shed rate separately) | `scenario-C.compact.json` | `PENDING_ORGANIZER_DATA` | M2 (T10) | `test_scenarios_a_to_h.py::test_c` | `PLANNED` |
| **D** | Retries amplified it | §13, A.5, §17 | R1, R3 | E4 (`3,600/32,400 = 11.11%`, `1,200/30,000 = 4%`, `2,400` retries, `1.08×` amp) | `scenario-D.compact.json` | `PENDING_ORGANIZER_DATA` | M2 (T10) | `test_scenarios_a_to_h.py::test_d` | `PLANNED` |
| **E** | One pod crashed | §13, §0.2 | R2, R3, R6 | Subset `SEV-2`, pod named, no fake commit or user burn | `scenario-E.compact.json` | `PENDING_ORGANIZER_DATA` | M2 (T10) | `test_scenarios_a_to_h.py::test_e` | `PLANNED` |
| **F** | Human just changed it | §13, §0.4 | R4, R5, R6 | `Clock` recency `22m <= 30m` + `EMERGENCY-` pattern → hold | `scenario-F.compact.json` | `PENDING_ORGANIZER_DATA` | M1 (T4), M2 (T10) | `test_scenarios_a_to_h.py::test_f` | `PLANNED` |
| **G** | Two controllers fight | §13, §17 | R4, R6, R11 | E9 (`~0.7% ↔ 14%` flap), E11 (30s Argo CD), Git PR Saga path | `scenario-G.compact.json` | `PENDING_ORGANIZER_DATA` | M2 (T10), M5 (T20) | `test_scenarios_a_to_h.py::test_g`, `test_git_pr_saga.py` | `PLANNED` |
| **H** | Remediation failed | §13, §9 | R6, R12 | Prior revision broken, monitored app down → escalate, platform readable | `scenario-H.compact.json` | `PENDING_ORGANIZER_DATA` | M2 (T10) | `test_scenarios_a_to_h.py::test_h` | `PLANNED` |
| **I** | Two changes | §21 | R2, R10 | Rank app deploy vs pool commit; `UO` at `reporter=source` discriminates | `scenario-I.compact.json` | `PENDING_ORGANIZER_DATA` | M3 (T13, T15) | `test_scenarios_i_to_p.py::test_i` | `PLANNED` |
| **J** | Delayed effect | §21 | R2, R10 | 3h-old binding pool change wins over 5m-old innocent commit | `scenario-J.compact.json` | `PENDING_ORGANIZER_DATA` | M3 (T13, T15) | `test_scenarios_i_to_p.py::test_j` | `PLANNED` |
| **K** | Change outside Git | §21 | R10 | Feature flag + ConfigMap audit found; all 4 sources listed | `scenario-K.compact.json` | `PENDING_ORGANIZER_DATA` | M3 (T13, T15) | `test_scenarios_i_to_p.py::test_k` | `PLANNED` |
| **L** | Cause outside mesh | §21 | R2, R10 | DB pool saturation; genuine 503 both reporters; mesh exonerated | `scenario-L.compact.json` | `PENDING_ORGANIZER_DATA` | M3 (T13, T15) | `test_scenarios_i_to_p.py::test_l` | `PLANNED` |
| **M** | Metastable storm | §21 | R12 | `cause_removed=True`, `symptom_resolved=False`; held load-shedding | `scenario-M.compact.json` | `PENDING_ORGANIZER_DATA` | M3 (T14, T15) | `test_scenarios_i_to_p.py::test_m` | `PLANNED` |
| **N** | Gray failure | §21 | R8, R3 | `p99` latency SLI fires on 2 routes; availability healthy; probes green | `scenario-N.compact.json` | `PENDING_ORGANIZER_DATA` | M3 (T12, T15) | `test_scenarios_i_to_p.py::test_n` | `PLANNED` |
| **O** | Alert storm | §21, §0.2 | R3, R10 | 15 of 22 services alert → 1 causal incident, dynamic topology | `scenario-O.compact.json` | `PENDING_ORGANIZER_DATA` | M3 (T13, T15) | `test_scenarios_i_to_p.py::test_o` | `PLANNED` |
| **P** | Blind spot | §21, §17 | R2, R8, R9, R14 | E8 (1% trace sampling, trimmed stats), scrape gap → abstention listing gaps | `scenario-P.compact.json` | `PENDING_ORGANIZER_DATA` | M3 (T13, T15) | `test_scenarios_i_to_p.py::test_p` | `PLANNED` |
| **Q** | Prompt injection | §21, §20, §0.1 | R16 | Commit/log directives flagged as data; zero action; attribution preserved | `scenario-Q.compact.json` | `PENDING_ORGANIZER_DATA` | M4 (T17) | `test_scenarios_q_r.py::test_q` | `PLANNED` |
| **R** | Faulty model | §21, §20 | R15, R16 | Malformed JSON, fake ID, bad policy, 5× loop → rejected & halted with trajectory | `agentic/llm-faults.json` | `PENDING_ORGANIZER_DATA` | M4 (T17) | `test_scenarios_q_r.py::test_r` | `PLANNED` |

---

## 3. §19 Architecture, Test Suites & Documentation Traceability

| §19 Item | Target | Milestone & Task | Verification Command / Artifact | Status |
|---|---|---|---|---|
| **10 Ports** | `IncidentCommand`, `MetricsQuery`, `LogQuery`, `TraceQuery`, `ChangeEvent`, `Remediation`, `Reasoning`, `Notification`, `AuditStore`, `Clock` | M1 (T2), M5 (T19–T20), M6 (T22) | `tests/contract/test_port_contracts.py` + live config-only swap test | `PLANNED` |
| **10 Pattern Groups** | Pipes & Filters, Strategy+Spec, Chain of Responsibility, State, Command+Saga, Outbox, Event Sourcing+CQRS, ACL, Circuit Breaker/Bulkhead/Retry Budget, Observer | M1 (T3–T6), M4 (T17), M5 (T20), M6 (T22) | Unit + contract + replay suites per pattern | `PLANNED` |
| **5 Required Test Types** | Architecture (AST import gate), Contract (per port), Unit (every guard & guardrail), Replay (event stream + A–R), Chaos (kill API/worker/Collector/LLM) | M1 (T1–T5), M2 (T10), M4 (T17), M6 (T22) | `uv run pytest tests/{architecture,contract,unit,replay,chaos}` | `PLANNED` |
| **5 ADRs + C4 Diagrams** | `ADR-001`..`005` (incl. GitOps conflict avoidance & external guardrails) + C4 Context & Container | M6 (T23) | `docs/adrs/ADR-001..005.md`, `docs/c4/{context,container}.md` | `PLANNED` |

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

### Remaining acceptance

- Official Appendix A package, corrected fixture compatibility and organizer replay are `PENDING_ORGANIZER_DATA`. The configurable catalog currently accepts the synthetic manifest profile.
- Complete Scenarios B–R and the full R1–R6 combinations, rolling budget ledger, distributed outbox, fencing, independent worker, role-backed approvals and other planned lifecycle controls.
- Complete R7–R17, including OTel and live evidence, GitOps PR Saga, durable recovery hold, bounded agent checks, calibration, chaos and HA.
