# ADR-002: GitOps Conflict Avoidance, Self-Heal Refusal, and Compensable Git PR Saga

- **Status:** Accepted — Safety-Chain Refusal, Optimistic Drift Guard & Verification Split Implemented; Live Git PR Saga Adapter Planned (R11)
- **Date:** 2026-12-04
- **Scope:** §2 D3, §6 R4, §13 Scenario G, §17 Errata 9 & 11, §18 R11/R12, §19 Figure 10

---

## Context

In Kolapata Pay's service mesh, a GitOps controller continuously reconciles cluster state from a Git repository. One of the platform's three defining operational distinctions (§2) is: **"a fix that fights another controller is worse than no fix."**

Patching a Kubernetes `DestinationRule` directly out-of-band when a GitOps controller owns that object causes two severe failure modes (§17 Errata 9 & 11):

1. **Argo CD rapid self-heal oscillation (~30 s reconcile):** Git still holds the bad `maxConnections: 20` / `http1MaxPendingRequests: 10` values. An out-of-band rollback briefly lowers errors toward baseline (~0.7%), after which Argo CD self-heal reverts the cluster back to the broken Git state (~14% errors), oscillating with growing self-heal backoff while operators watch alerts flap.
2. **Flux delayed silent regression (~10 min poll interval):** Section 17 Erratum 11 emphasizes that the 30-second interval applies to the Argo CD example, not Flux. Under a 600-second Flux reconciliation interval, an out-of-band fix appears to "work" during an initial 5-minute check, only to silently revert 10 minutes later after the incident has been closed.
3. **Concurrent Git edits:** Even when remediating through Git, a naive `git revert` fails with merge conflicts if another team edited unrelated fields in the same YAML manifest after the offending commit.

---

## Decision

We prevent controller fights through a **two-layer defense**: deterministic out-of-band refusal implemented in the domain safety chain today, paired with a six-step compensable Git PR Saga specification for live GitOps remediation (R11).

### 1. Implemented Today: Safety-Chain Refusal, Drift Protection & Verification Split

- **Mandatory Controller Ownership & Sync-Window Refusal (`src/cha_bagan/domain/services/safety_chain.py`):**
  - `safety_decision()` evaluates `human_recency` (1,800 s via `Clock` port) and `emergency_record` (`\bEMERGENCY-[0-9]+\b`), then unconditionally checks:
    - `self_heal_ownership`: if `change.get("self_heal")` is truthy, returns `refusing_guard="self_heal_ownership"`, `requires_approval=False`, naming the owning controller (e.g., `"Argo CD will revert this out-of-band action."`).
    - `sync_window`: if `change.get("sync_in_progress")` is truthy, returns `refusing_guard="sync_window"`, `requires_approval=False`.
  - When a `refusing_guard` is present, `collect_incident()` (`src/cha_bagan/application/pipeline.py`) transitions the incident directly to `ESCALATED` (`action_refused`).
  - Both `IncidentService.approve()` and `IncidentService.act()` (`src/cha_bagan/application/incident_service.py`) hard-block execution with `409 ACTION_REFUSED` (carrying `guard: "self_heal_ownership"` or `"sync_window"`), recording an `action_refused` audit event.
- **No L3 Auto-Execution for GitOps PRs (`src/cha_bagan/domain/services/agent_controls.py`):**
  - `can_auto_execute()` returns `(False, "L3_REQUIRES_HUMAN_APPROVAL")` whenever `plan.get("requires_git_pr")` is `True`, and rejects any plan whenever `safety_decision["refusing_guard"]` is set.
  - `ALLOWED_TOOLS` exposes `open_revert_pr` as the sole write tool (`target`, `revision`, mandatory `idempotency_key`, and boolean `dry_run`), with zero raw cluster write (`kubectl_apply`) or shell tools.
- **Field-Scoped Optimistic Drift Guard (`src/cha_bagan/adapters/driven/remediation/simulated_cluster.py`):**
  - `SimulatedCluster.apply()` checks both `target["revision"] == plan["revision"]` and every `expected` field value before writing; any drift raises `CommandError("TARGET_DRIFT", ...)`, transitioning the incident to `ESCALATED` without overwriting concurrent changes. Unrelated fields on the target object are preserved verbatim.
- **Cause Removed vs. Symptom Resolved & Loop Prevention (`src/cha_bagan/domain/services/advanced_slo.py`):**
  - `evaluate_verification_hold()` verifies field-level readback (`cause_removed`) separately from post-action SLO hold recovery (`symptom_resolved`, `hold_seconds=60`). If `cause_removed` is `True` while retry amplification sustains failures (Scenario M metastable storm), it flags `metastable_storm=True` and recommends a held `load_shed` step instead of looping another rollback.

### 2. Target Architecture (R11): Six-Step Compensable Git PR Saga

When the planned `GitPRSagaRemediationAdapter` (backed by a local bare Git repository and PR/CI/controller stand-in per `docs/planning/ARCHITECTURE.md` §8) is wired through the `Remediation` port, GitOps-owned targets follow a strict **Git-native Saga**:

1. **`S1_CONFLICT_SAFE_PATCH` (Field-Level Patch, Not Blind `git revert`):** Compare current `main` HEAD against the offending commit. When unrelated fields in the same YAML manifest were modified concurrently, apply a **YAML AST three-way field-level patch** restoring only attributed fields whose live Git values still match the offending values (e.g., `maxConnections: 20 -> 200`, `http1MaxPendingRequests: 10 -> 100`) while keeping concurrent edits intact (`conflict_resolution_mode="field_level_patch"`).
2. **`S2_OPEN_REVERT_PR`:** Push deterministic branch `ops-revert/{incident_id}/{step_token[:12]}` with commit trailer `Idempotency-Key: <step_token>` and open a PR embedding verified metric/log/trace evidence IDs, ruled-out alternatives, and blast radius.
3. **`S3_CI_AND_HUMAN_APPROVAL`:** Require deterministic manifest/policy CI checks to pass plus named human approval bound to the exact PR commit SHA and diff hash (approval timeout escalates; never auto-approves).
4. **`S4_SYNC_WINDOW_AND_MERGE`:** Respect active sync/freeze windows and merge using expected base SHA (CAS). If `main` advances before merge, re-run `S1` conflict analysis and invalidate stale CI/approval whenever the patch changes.
5. **`S5_CONTROLLER_SYNC_CONFIRM` & Flux 10-Minute Silent-Regression Predictor:** Poll the controller until `synced_commit_sha == merge_commit_sha` within `sync_timeout`. When the owning controller is Flux-style (`poll_interval = 600s`), compute `predicted_silent_regression_at_utc = last_reconcile_utc + 600s`, refuse any out-of-band patch prior to that window, and surface the predicted silent-regression timestamp to operators.
6. **`S6_LIVE_FIELD_READBACK_TO_R12`:** Read live target fields at or after the synced revision and verify every attributed field matches desired values before `cause_removed=True` enters R12 verification hold.

### 3. Guarded Reverse-Order Compensations (`S5 -> S4 -> S2`)

On Saga failure or timeout, uncertain forward steps are reconciled first, and completed steps compensate in strict reverse order — each with its own idempotency step token and fresh safety/revision preconditions:

1. **Undo `S5`:** Re-enable auto-sync only if this Saga modified controller sync state and the controller revision still matches post-step state.
2. **Undo `S4`:** Never blindly revert a merged fix back to known-broken values. Evaluate a field-scoped compensating PR only if safe, non-drifted, CI-validated, and freshly approved by a human; if reverting would re-introduce the outage or drift makes reversal unsafe, emit `saga_compensation_blocked` and escalate to operators.
3. **Undo `S2`:** Close the remediation PR and clean up its branch only when PR identity and head SHA still match this Saga, retaining all audit receipts.

---

## Consequences

### Positive
- **Zero controller flapping:** Argo CD self-heal conflicts (Scenario G and variant `A-controller`) are deterministically refused before any cluster mutation occurs.
- **No silent Flux regressions:** Controller reconcile cadence is modeled explicitly instead of assuming 30-second Argo CD timing.
- **Conflict-safe Git mutations:** Concurrent edits to unrelated YAML fields survive remediation without manual merge-conflict breakage.

### Trade-offs & Limitations
- **Higher mean time to remediate (MTTR) for GitOps targets:** Routing through Git PR, CI, human approval, and controller sync takes longer than an out-of-band cluster patch, by design, to guarantee durable convergence.
- **Implementation status boundary:** Today's verified codebase enforces the safety-chain refusal (`self_heal_ownership`, `sync_window`), optimistic `TARGET_DRIFT` guard, `open_revert_pr` tool schema, and R12 cause/symptom separation; the live `GitPRSagaRemediationAdapter` (local bare Git repo + PR/CI/controller emulator) remains scheduled in the R11 infrastructure lane (`docs/planning/TRACEABILITY.md`).

---

## Verification & Code Links

- Safety chain & refusal guards: [`src/cha_bagan/domain/services/safety_chain.py`](../../src/cha_bagan/domain/services/safety_chain.py)
- Optimistic field-level drift guard: [`src/cha_bagan/adapters/driven/remediation/simulated_cluster.py`](../../src/cha_bagan/adapters/driven/remediation/simulated_cluster.py)
- Verification cause/symptom split & metastable storm guard: [`src/cha_bagan/domain/services/advanced_slo.py`](../../src/cha_bagan/domain/services/advanced_slo.py)
- Tool & autonomy Git PR gate: [`src/cha_bagan/domain/services/agent_controls.py`](../../src/cha_bagan/domain/services/agent_controls.py)
- Scenario G & `A-controller` refusal tests: [`tests/test_scenarios_b_to_h.py`](../../tests/test_scenarios_b_to_h.py), [`tests/test_operator_flow.py`](../../tests/test_operator_flow.py)
- Target R11 Saga blueprint: [`docs/planning/ARCHITECTURE.md`](../planning/ARCHITECTURE.md)
