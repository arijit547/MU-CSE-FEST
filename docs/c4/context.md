# C4 Level 1 — System Context Diagram

**System:** CHA-BAGAN OPS AI (Agentic Incident Commander for Kolapata Pay Service Mesh)  
**Scope:** Personas, external systems, protocols, and trust boundaries — distinguishing currently implemented local/synthetic integrations from planned R7/R9/R11/R13/R17 live infrastructure.

---

## System Context Diagram

```mermaid
flowchart LR
    subgraph PERSONAS["Human Operators (Trusted Authorization Boundary)"]
        SRE["SRE On-Call (Triage, Review, Approve, Verify, Close)"]
        PLAT["Platform Engineer (Mesh Owner, Autonomy & Kill Switch)"]
        SVC["Service Owner (Attribution Correction & Plan Edit)"]
        MGR["Engineering Manager (Error Budget, PIR & Calibration)"]
    end

    SYS["CHA-BAGAN OPS AI Platform (Observe - Correlate - Attribute - Decide - Remediate - Verify - Learn)"]

    subgraph IMPL["Implemented External & Local Boundaries"]
        FIX["Synthetic Telemetry & Fault Fixtures (fixtures/ seed 20261203, llm-faults.json)"]
        SIM["Simulated Cluster Target (SimulatedCluster - Optimistic Drift Guard)"]
        LLM["External or Local LLM Provider (OpenAI-Compat / Gemini / Ollama - Optional)"]
    end

    subgraph PLANNED["Planned Live Infrastructure (R7 / R9 / R11 / R13)"]
        MESH["Kolapata Pay Mesh & OTel Collector (Prometheus, Loki, Tempo, Audit/Flags)"]
        GITOPS["GitOps Repository & Controller (Argo CD / Flux PR Saga & CI)"]
    end

    SRE -->|"HTTPS / HTTP JSON & Console UI (UTC+6 BST)"| SYS
    PLAT -->|"Controls (L0-L3, Kill Switch, Takeover)"| SYS
    SVC -->|"Attribution Review & Plan Edits"| SYS
    MGR -->|"Read Budget, Calibration & PIR"| SYS

    SYS -->|"Read Compact JSON & SHA-256 Provenance (Untrusted Data)"| FIX
    SYS -->|"Apply Verified Field-Scoped Diff (Idempotent)"| SIM
    SYS -->|"HTTPS JSON Prompt / Strict Guardrail Validation (Untrusted Output)"| LLM

    SYS -.->|"Planned: PromQL / LogQL / TraceQL & 4 Change Sources (R7/R9)"| MESH
    SYS -.->|"Planned: Revert PR, CI, Sync Confirm & Readback (R11)"| GITOPS
```

---

## Personas

| Persona | Primary Responsibilities in CHA-BAGAN OPS AI | Key Interactions |
|---|---|---|
| **SRE On-Call** | Triages firing burn tiers and latency/merchant breaches, inspects evidence links, executes approved remediations, verifies post-action recovery holds, and performs explicit human closure. | Replay scenarios, inspect evidence & trajectories, approve/reject plans, execute idempotent actions, verify recovery, close incidents (`RESOLVED`). |
| **Platform Engineer (Mesh Owner)** | Governs service-mesh configuration (`DestinationRule`, `EnvoyFilter`), GitOps controller conflict boundaries, global autonomy (`L0`–`L3`), and emergency kill switch / agent takeover. | Toggle global kill switch (`L0` within 1 step), set autonomy level, trigger incident takeover, coordinate GitOps-owned escalations (Scenario G). |
| **Service Owner** | Confirms or corrects AI root-cause attributions, edits remediation steps/diffs prior to approval, and handles replica or external-dependency faults (`payments-api`, `ledger-service`). | `POST /incidents/{id}/attribution` (`confirm`/`correct`), `POST /incidents/{id}/plan` (stored as R14 corrections). |
| **Engineering Manager** | Reviews 30-day error-budget burn, post-incident reviews (PIRs), and R14 calibration metrics (precision, abstention rate, evidence-path validity). | `GET /incidents/{id}/pir`, `GET /calibration`, `POST /incidents/{id}/slo/recompute`. |

---

## External Systems & Status

| External System | Status | Protocol / Interface | Purpose & Failure Behavior |
|---|---|---|---|
| **Synthetic Fixture Catalog (`fixtures/`)** | **Implemented** | Local JSON files (`index.json`, `scenario-A..H`, `advanced/I..P`, `agentic/Q..R`, `variants/`, `llm-faults.json`) | Deterministic seed (`20261203`) telemetry and fault replay inputs with SHA-256 provenance validation; tamper detection raises `FIXTURE_CHANGED`. |
| **Simulated Cluster Target (`SimulatedCluster`)** | **Implemented** | In-process `Remediation` port | Executes field-scoped rollbacks with optimistic `TARGET_DRIFT` checks and preserves unrelated fields. |
| **External / Local LLM Provider** | **Implemented (Optional)** | HTTPS/HTTP JSON (`openai_compat`, `gemini`, `ollama`) via `LLMReasoningAdapter` | Generates structured JSON explanations over untrusted evidence catalog; timeouts, outages, or guardrail violations automatically degrade to `rules_fallback`. |
| **Kolapata Pay Mesh & OTel Collector (Prometheus / Loki / Tempo)** | **Planned (R7 / R9 / R13)** | OTLP / PromQL / LogQL / TraceQL over HTTP | Live telemetry ingestion, semconv normalization, tail sampling, and platform self-observability alerts (§14B). |
| **GitOps Repository & Controller (Argo CD / Flux)** | **Planned (R11)** | Git / PR API / Controller sync readback | Six-step compensable Git PR Saga avoiding out-of-band fights with self-healing controllers (see [ADR-002](../adrs/ADR-002-gitops-conflict-avoidance-and-pr-saga.md)). |

---

## Trust Boundaries

1. **Human Operator Boundary (Trusted Authorization):** Named actors (`actor`, `role`, `rationale`) authorize approvals, plan edits, takeovers, kill-switch toggles, and human-only closures. Approvals never happen automatically on timeout.
2. **Telemetry & Change Ingestion Boundary (Untrusted Data):** Logs, trace attributes, commit messages, and PR text are treated strictly as untrusted data. `FixtureCatalog` validates schemas/offsets at the ACL boundary, and `scan_untrusted_inputs()` flags prompt-injection directives without executing them (Scenario Q).
3. **LLM Inference Boundary (Untrusted Output):** Every model response crosses `validate_reasoning_output()` outside the model (strict JSON schema, real evidence ID check, zero fabricated probabilities, zero policy overrides; see [ADR-003](../adrs/ADR-003-external-code-guardrails-and-bounded-agent.md)).
4. **Remediation Execution Boundary (Safety-Gated & Idempotent):** No target mutation occurs without passing the deterministic safety chain (`human_recency`, `emergency_record`, `self_heal_ownership`, `sync_window`), autonomy/kill-switch check, approval check, and idempotency key lookup.
