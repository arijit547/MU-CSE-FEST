# ADR-005: Section 17 Corrected Semantics, Dual-Path SLI Evaluation, and Telemetry Anti-Corruption Layer

- **Status:** Accepted — Implemented & Verified across Scenarios A–P; Live OTel Collector Adapters Planned (R7/R9)
- **Date:** 2026-12-04
- **Scope:** §5 R1–R3, §17 Errata 1–11, §18 R8/R10, §19 Anti-Corruption Layer & Strategy+Specification, Appendices A–C

---

## Context

Part I of the Master Specification contained eleven technical and arithmetic errata later corrected in **Section 17** (six P1, four P2, one P3) alongside four ingestion pitfalls in Appendix A (integer second offsets requiring UTC reconstruction from `window.start`, positional column indexing fragility, fixture-local `REQ-00001` ID collisions, and dual-path request vs. metric parity).

Silently mixing legacy Part I numbers with Part II §17-corrected rules causes broken alerting, inverted Envoy causality, and misleading error budgets — for example treating a 0.7% error rate as inside a 99.9% SLO (it is actually a 7× burn), confusing `upstream_cx_overflow` with 503 rejections, paging on a 5-minute spike without 1-hour history, or charging retry attempts to the user error budget.

---

## Decision

We standardize the entire domain core and synthetic dataset suite (`seed=20261203`) on **§17-corrected semantics**, isolating all raw telemetry parsing and schema validation inside a dedicated **Anti-Corruption Layer (ACL)**.

### 1. Telemetry Anti-Corruption Layer (`src/cha_bagan/adapters/driven/telemetry/fixture_catalog.py`)

`FixtureCatalog` translates compact fixture JSON into immutable domain `FixtureBundle` and `RequestObservation` values while rejecting malformed input at the boundary:

- **Column-name mapping (never positional `r[3]`):** Validates unique column headers containing all 8 required fields and zips each row by column name (`dict(zip(columns, row, strict=True))`), proven invariant to reordered columns (`test_compact_parser_uses_columns_window_and_scope`).
- **Strict UTC timestamp reconstruction:** Parses offset-aware `window.start` and `window.end` (`parse_time()` rejects naive timestamps), validates `0 <= offset < (end - start)` as strict `int`, and normalizes every observation timestamp to UTC. UI presentation converts to Bangladesh Standard Time (`Asia/Dhaka`, UTC+6) in `web/src/api.ts`.
- **Scoped observation identity:** Preserves `raw_id = "REQ-00001"` while assigning `scoped_id = f"{source_profile}:{dataset_id}:{raw_id}"` so records from different datasets never collide.
- **Provenance & tamper protection:** Computes `sha256` over raw file bytes, rejects path traversal (`path.is_relative_to(self.path)`), rejects missing/duplicate evidence IDs, and verifies unchanged fixture `sha256` on `IncidentService.recompute_slo()` (`409 FIXTURE_CHANGED`).

### 2. Implementation of All 11 Section 17 Errata

| Erratum | Domain Rule Implemented | Verified Code Location |
|---|---|---|
| **E1 (P1)** | Scenario B uses `4,242` failing canary + `18 / 25,758` stable (`~0.07%` error, `~99.93%` availability, `~0.7×` burn, no page) = `4,260 / 30,000` (`14.2%`) raw. | `slo_evaluator.py`, `seed.py` |
| **E2 & E3 (P1)** | `upstream_cx_overflow` proves queueing; contemporaneous `upstream_rq_pending_overflow` + source `503 UO` proves caller-side rejection; `DestinationRule` commit must lower **both** `maxConnections` and `http1MaxPendingRequests`. | `attribution_engine.py`, `correlator.py` |
| **E4 (P1)** | Scenario D tracks `3,600 / 32,400` (`11.11%`) attempt error rate separately from `1,200 / 30,000` (`4.0%`) unique edge error rate, `2,400` retries, `3.0` attempts/failed request, and `1.08×` load amplification (`raw / (raw - retries)`), charging budget only on unique failures (`1,200`). | `slo_evaluator.py` |
| **E5 & E6 (P1)** | Four dual-window tiers configured in `config/slo.yaml` (`1h/5m @ 14.4×` page, `6h/30m @ 6×` page, `24h/2h @ 3×` ticket, `72h/6h @ 1×` ticket) require **both** windows (`AND` logic). A 5-minute window marks 1h coverage `COVERAGE_UNAVAILABLE`; clean prior 55m yields `11.83×` (< `14.4×`, no page); sustained burn fires `SEV-1`. | `slo_evaluator.py`, `config/slo.yaml` |
| **E7 & E8 (P2)** | `classify_response_signals()` maps `response_flags × reporter`: `UO`+source -> `mesh_pool_overflow`, `RL`+429 -> `local_rate_limit`, `UT`+504 -> `upstream_timeout`, `UH`+source -> `outlier_ejection`, 5xx with `-` at both source & destination -> `upstream_application_or_dependency_5xx`. Caller `CLIENT` span + absent callee `SERVER` span records explicit sampling caveat; missing/trimmed stats or scrape gaps trigger `NEEDS_REVIEW` abstention (Scenario P). | `correlator.py`, `attribution_engine.py`, `advanced_slo.py` |
| **E9 (P2)** | Excluded canary and rate-limiter failures remain visible through separate `canary_health`, `rate_limit_shed`, deduplicated `unique_excluded`, and leave-one-out counterfactuals (`without_rule`, `availability_delta_without_rule`). GitOps flapping is prevented via ADR-002. | `slo_evaluator.py`, `safety_chain.py` |
| **E10 (P2)** | Commit, merge, and controller sync timestamps are stored separately and validated monotonically (`committed_at <= merged_at <= synced_at <= onset`). | `attribution_engine.py`, `correlator.py` |
| **E11 (P3)** | 30-day budget math computes `projected_budget = round(rps * budget_days * 86400 * (1 - objective))` (e.g., `4,260 / 259,200 = 1.6435%` for 5m at 14.2%). Dual-path evaluation computes `sli["edge"]` (request observations) and `sli["metric_edge"]` (`http_requests_total` / `http_requests_errors_total`) independently without ever summing them. | `slo_evaluator.py` |

### 3. Extended R8 & R10 Domain Evaluators

- **Latency `p99` & Low-Traffic Guard (`advanced_slo.py::evaluate_latency_sli`):** Nearest-rank `p50`/`p95`/`p99` per route after exclusions, guarded by `low_traffic_min_requests=20`, detecting Scenario N gray failures where availability is 100% and readiness probes stay green.
- **Per-Merchant SLI (`advanced_slo.py::evaluate_merchant_sli`):** Isolates single-merchant outages (e.g., `M-1007` at 100% failure) hidden inside a healthy aggregate.
- **Scrape-Gap Detection (`advanced_slo.py::detect_scrape_gap`):** Flags gaps `>= 30s` from missing second offsets, `up == 0`, or `scrape_gap` metrics (`no_data_alert=True`) so missing data is never misread as 100% availability.
- **Four-Source Mechanism Correlator (`correlator.py::correlate_advanced`):** Searches `git`, `gitops`, `k8s_audit`, and `feature_flag` sources (Scenario K), ranks multiple commits by mechanism rather than recency (Scenarios I & J), exonerates mesh config on external dependency saturation (Scenario L), and collapses 15-of-22-service alert storms into a single upstream root incident (Scenario O).

---

## Consequences

### Positive
- **Mathematically consistent alerting:** Every scenario A–P evaluates deterministically from input data (invariant to row shuffling, column order, and renamed objects/pods) without false SEV-1 pages or silent budget drift.
- **Clean boundary for live R7/R9 backends:** Future `PrometheusQueryAdapter`, `LokiQueryAdapter`, and `TempoQueryAdapter` implementations only need to normalize OTel semconv (`http.status_code` vs `http.response.status_code`), Istio text logs, and PromQL/LogQL/TraceQL payloads into the same domain structures without changing any evaluator math.

### Trade-offs & Limitations
- **No legacy Part I toggle:** To prevent silent mixing of incompatible arithmetic (§0), legacy Part I miscalculations (such as treating 0.7% as inside 99.9%) are deliberately not enabled by default.
- **Synthetic vs. live collector status:** All 18 scenarios (`A`–`R`) and their variants are verified against deterministic self-generated synthetic fixtures (`official_status: "SELF_GENERATED_SYNTHETIC"`); live OTel Collector + Prometheus/Loki/Tempo ingestion (R7/R9) and official organizer fixtures (`PENDING_ORGANIZER_DATA`) remain separate verification gates.

---

## Verification & Code Links

- Telemetry ACL & compact parser: [`src/cha_bagan/adapters/driven/telemetry/fixture_catalog.py`](../../src/cha_bagan/adapters/driven/telemetry/fixture_catalog.py)
- Dual-path SLI & burn-rate evaluator: [`src/cha_bagan/domain/services/slo_evaluator.py`](../../src/cha_bagan/domain/services/slo_evaluator.py)
- Latency, merchant, scrape-gap & verification hold evaluators: [`src/cha_bagan/domain/services/advanced_slo.py`](../../src/cha_bagan/domain/services/advanced_slo.py)
- Attribution & advanced correlator: [`src/cha_bagan/domain/services/attribution_engine.py`](../../src/cha_bagan/domain/services/attribution_engine.py), [`src/cha_bagan/domain/services/correlator.py`](../../src/cha_bagan/domain/services/correlator.py)
- SLO configuration: [`config/slo.yaml`](../../config/slo.yaml)
- Verification suites: [`tests/test_scenario_a.py`](../../tests/test_scenario_a.py), [`tests/test_scenarios_b_to_h.py`](../../tests/test_scenarios_b_to_h.py), [`tests/test_advanced_slo_and_verify.py`](../../tests/test_advanced_slo_and_verify.py), [`tests/test_advanced_correlator.py`](../../tests/test_advanced_correlator.py), [`tests/test_scenarios_i_to_r.py`](../../tests/test_scenarios_i_to_r.py)
