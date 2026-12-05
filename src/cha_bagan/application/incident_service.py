import math
import re
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from cha_bagan.application.outbox_worker import OutboxWorker
from cha_bagan.application.pipeline import (
    classify_severity,
    collect_incident,
    incident_identifier,
)
from cha_bagan.domain.models import FixtureBundle
from cha_bagan.domain.ports import (
    AuditStore,
    Clock,
    FixtureSource,
    LiveTelemetryPort,
    Notification,
    OutboxPort,
    Reasoning,
    Remediation,
    TelemetryIngestPort,
)
from cha_bagan.domain.services.advanced_slo import (
    detect_scrape_gap,
    evaluate_latency_sli,
    evaluate_merchant_sli,
    evaluate_verification_hold,
)
from cha_bagan.domain.services.agent_controls import (
    apply_plan_edit,
    build_takeover_record,
    build_trajectory_step,
    can_auto_execute,
    check_approval_timeout,
    compute_calibration_metrics,
    effective_autonomy,
    generate_post_incident_review,
)
from cha_bagan.domain.services.lifecycle import (
    CommandError,
    NotFoundError,
    record,
    transition,
)
from cha_bagan.domain.services.safety_chain import propose, safety_decision
from cha_bagan.domain.services.self_observability import PlatformTelemetryMonitor
from cha_bagan.domain.services.slo_evaluator import evaluate


def _public(incident: dict) -> dict:
    return {key: value for key, value in incident.items() if not key.startswith("_")}


def _arm_approval(incident: dict) -> None:
    incident["_approval_requested_at"] = datetime.now(UTC).isoformat()
    incident["_approval_evidence_at"] = incident["updated_at"]


_LIVE_INCIDENT_SOURCES = {"live_otel", "otlp_direct", "synthetic_otlp"}


class IncidentService:
    def __init__(self, fixtures: FixtureSource, store: AuditStore, cluster: Remediation,
                 clock_for: Callable[[datetime], Clock], config: dict, reasoning: Reasoning | None = None,
                 fault_reasoning: Reasoning | None = None, monitor: PlatformTelemetryMonitor | None = None,
                 outbox: OutboxPort | None = None, dispatch_mode: str = "sync",
                 live_telemetry: LiveTelemetryPort | None = None,
                 telemetry_ingest: TelemetryIngestPort | None = None,
                 notifier: Notification | None = None):
        self.fixtures, self.store, self.cluster = fixtures, store, cluster
        self.clock_for = clock_for
        self.config = config
        self.reasoning = reasoning
        self.fault_reasoning = fault_reasoning
        self.monitor = monitor or PlatformTelemetryMonitor()
        self.outbox = outbox
        self.dispatch_mode = dispatch_mode
        self.live_telemetry = live_telemetry
        self.telemetry_ingest = telemetry_ingest
        self.notifier = notifier
        self.monitor.record_heartbeat(time.time())

    def get_control_state(self) -> dict:
        controls = self.store.get_controls()
        configured = controls.get("autonomy_level", "L2")
        kill_switch = controls.get("kill_switch", "false") == "true"
        return {
            "configured_autonomy": configured,
            "kill_switch_active": kill_switch,
            "effective_autonomy": effective_autonomy(configured, kill_switch),
        }

    def set_autonomy(self, level: str, actor: str, rationale: str) -> dict:
        try:
            effective_autonomy(level, False)
        except ValueError as err:
            raise CommandError("INVALID_AUTONOMY_LEVEL", str(err), 422) from err
        self.store.set_controls({
            "autonomy_level": level, "autonomy_updated_by": actor, "autonomy_rationale": rationale,
        })
        return {**self.get_control_state(), "actor": actor, "rationale": rationale}

    def set_kill_switch(self, active: bool, actor: str, rationale: str) -> dict:
        self.store.set_controls({
            "kill_switch": "true" if active else "false",
            "kill_switch_updated_by": actor, "kill_switch_rationale": rationale,
        })
        return {**self.get_control_state(), "actor": actor, "rationale": rationale}

    def platform_observability(self) -> dict:
        now = time.time()
        q_stats = self.outbox.queue_stats(now=now) if self.outbox is not None else None
        return self.monitor.evaluate_platform_slo(now, queue_stats=q_stats)

    def prometheus_metrics(self) -> str:
        now = time.time()
        self.monitor.record_scrape(now)
        q_stats = self.outbox.queue_stats(now=now) if self.outbox is not None else None
        return self.monitor.render_prometheus_metrics(now, queue_stats=q_stats)

    def query_live_telemetry(
        self,
        service: str,
        start: float,
        end: float,
        incident_id: str | None = None,
        *,
        include_all_spans: bool = False,
    ) -> dict:
        if not isinstance(service, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", service):
            raise CommandError("INVALID_SERVICE_NAME", "service must match ^[A-Za-z0-9._-]{1,64}$.", 422)
        if (
            isinstance(start, bool)
            or isinstance(end, bool)
            or not (math.isfinite(start) and math.isfinite(end) and 0.0 <= start < end <= 4_102_444_800.0)
        ):
            raise CommandError("INVALID_TIME_WINDOW", "start and end must be valid UTC epochs with end > start.", 422)
        if incident_id is not None:
            if not isinstance(incident_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", incident_id):
                raise CommandError("INVALID_INCIDENT_ID", "incident_id must match ^[A-Za-z0-9._-]{1,64}$.", 422)
            # Verify incident exists so unvalidated IDs cannot grow per-incident budget maps unboundedly.
            self.store.get(incident_id)
        if self.live_telemetry is None:
            return {
                "mode": "fixture",
                "degraded_mode": True,
                "gap_codes": ["LIVE_TELEMETRY_NOT_CONFIGURED"],
                "message": "Set CHA_BAGAN_TELEMETRY_MODE=live to query Prometheus, Loki, and Tempo.",
            }
        metric_re = (
            "http_requests_total|http_requests_errors_total|"
            "http_server_request_duration_seconds_count|upstream_cx_overflow(_total)?|upstream_rq_pending_overflow(_total)?|up"
        )
        promql = (
            f'{{__name__=~"{metric_re}",service_name="{service}"}} '
            f'or {{__name__=~"{metric_re}",service="{service}"}}'
            if include_all_spans
            else f'rate(http_requests_errors_total{{service="{service}"}}[5m])'
        )
        traceql = (
            f'{{resource.service.name="{service}"}}'
            if include_all_spans
            else f'{{resource.service.name="{service}" && status=error}}'
        )
        step = "15s" if include_all_spans and (end - start) <= 600 else "60s"
        return self.live_telemetry.correlate(
            promql=promql,
            exemplar_promql=f'http_request_duration_seconds_bucket{{service="{service}"}}',
            logql=f'{{service_name="{service}"}}',
            traceql=traceql,
            start=start,
            end=end,
            step=step,
            incident_id=incident_id,
        )

    def remediation_mode(self) -> str:
        return str(self.config.get("adapters", {}).get("remediation", "simulated"))

    def scenarios(self) -> list[dict]:
        return self.fixtures.list_scenarios()

    def services(self) -> dict:
        slo = self.config.get("slo", {})
        return {
            "default_service": slo.get("service", "payments-api"),
            "objective": slo.get("objective", 0.999),
            "budget_days": slo.get("budget_days", 30),
            "edge_services": list(slo.get("edge_services", ())),
            "internal_only_services": list(slo.get("internal_only_services", ())),
        }

    def _slo_config_for_service(self, service: str) -> dict:
        base = dict(self.config["slo"])
        edge_services = list(base.get("edge_services") or ())
        internal_only = set(base.get("internal_only_services") or ())
        if service not in edge_services and service not in internal_only:
            edge_services.append(service)
        return {**base, "service": service, "edge_services": edge_services}

    def _execute_bundle_pipeline(
        self,
        bundle: FixtureBundle,
        *,
        slo_config: dict | None = None,
        persist_snapshot: bool = False,
        span_tag: str = "scenario",
        changes_to_persist: list[dict] | None = None,
    ) -> dict:
        started = time.perf_counter()
        dataset_id = str(bundle.provenance.get("dataset_id") or span_tag)
        try:
            control = self.get_control_state()
            replay_id = None
            if bundle.provenance["source_profile"] == "synthetic":
                scope = (control["effective_autonomy"], control["kill_switch_active"])
                replay_id = incident_identifier(bundle, scope)
                stored = self._saved_replay(bundle, replay_id, scope)
                if stored is not None:
                    if self._should_retry_fallback_reasoning(stored, bundle, control):
                        return self._retry_cached_reasoning(stored, bundle)
                    return _public(stored)
            corrections = self.store.list_corrections()
            active_reasoning = (
                self.fault_reasoning
                if bundle.provenance.get("reasoning_adapter") == "fault" and self.fault_reasoning is not None
                else self.reasoning
            )
            effective_slo = slo_config or self.config["slo"]
            incident, events = collect_incident(
                bundle, effective_slo, self.config["policies"],
                self.clock_for(bundle.end), reasoning=active_reasoning, corrections=corrections,
                autonomy_level=control["configured_autonomy"], kill_switch_active=control["kill_switch_active"],
                remediation_mode=self.remediation_mode(),
                incident_id=replay_id,
            )
            if persist_snapshot and self.telemetry_ingest is not None:
                incident["_live_bundle_snapshot"] = self.telemetry_ingest.serialize_snapshot(bundle)
            if incident["status"] == "AWAITING_APPROVAL":
                _arm_approval(incident)
            stored = self.store.create(incident, events, changes=changes_to_persist) if changes_to_persist else self.store.create(incident, events)
        except Exception:
            self.monitor.record_stage_span(
                "pipeline", (time.perf_counter() - started) * 1000, False,
                {"dataset_id": dataset_id}, timestamp_epoch=time.time(),
            )
            raise
        now = time.time()
        elapsed_ms = (time.perf_counter() - started) * 1000
        self.monitor.record_stage_span(
            "pipeline", elapsed_ms, True, {"dataset_id": dataset_id}, timestamp_epoch=now,
        )
        self.monitor.record_heartbeat(now)
        reasoning_rep = incident.get("reasoning") or {}
        if reasoning_rep:
            degraded = "fallback" in str(reasoning_rep.get("mode", ""))
            self.monitor.record_dependency_call(
                "reasoning", elapsed_ms, ok=not degraded, degraded=degraded, timestamp_epoch=now,
            )
        return _public(stored)

    def _saved_replay(self, bundle: FixtureBundle, replay_id: str, scope: tuple[str, bool]) -> dict | None:
        try:
            return self.store.get(replay_id)
        except NotFoundError:
            pass
        legacy_id = incident_identifier(bundle)
        try:
            legacy = self.store.get(legacy_id)
        except NotFoundError:
            return None
        if (legacy.get("autonomy_level"), legacy.get("kill_switch_active", False)) != scope:
            return None
        # Older snapshots did not store an immutable replay scope. Takeover and resume can change the displayed level.
        if any(event["event_type"] in {"operator_takeover", "agent_resumed"} for event in self.store.history(legacy_id)):
            return None
        return legacy

    def _should_retry_fallback_reasoning(self, stored: dict, bundle: FixtureBundle, control: dict) -> bool:
        if control["effective_autonomy"] == "L0":
            return False
        if bundle.provenance.get("reasoning_adapter") == "fault":
            return False
        if getattr(self.reasoning, "mode", None) != "llm":
            return False
        if (
            stored.get("approval") is not None
            or stored.get("actions")
            or stored.get("recovery") is not None
            or stored.get("review_status") != "UNREVIEWED"
            or stored.get("status") == "RESOLVED"
            or stored.get("taken_over")
        ):
            return False
        reasoning = stored.get("reasoning") or {}
        return reasoning.get("mode") == "rules" or reasoning.get("fallback_reason") in {
            "LLM_UNAVAILABLE",
            "LLM_NOT_CONFIGURED",
        }

    def _retry_cached_reasoning(self, stored: dict, bundle: FixtureBundle) -> dict:
        started = time.perf_counter()
        corrections = self.store.list_corrections()
        baseline = stored.get("attributed_cause") or {}
        slo_payload = {"sli": stored.get("sli", {}), "burn": stored.get("burn", []), "impact": stored.get("impact", {})}
        refreshed = self.reasoning.analyze(bundle, baseline, slo_payload, corrections)
        now = time.time()
        elapsed_ms = (time.perf_counter() - started) * 1000
        degraded = "fallback" in str(refreshed.get("mode", ""))
        self.monitor.record_dependency_call("reasoning", elapsed_ms, ok=not degraded, degraded=degraded, timestamp_epoch=now)
        if degraded:
            return _public(stored)

        def apply(incident: dict, events: list[dict]) -> dict:
            incident["reasoning"] = refreshed
            record(
                incident,
                events,
                "reasoning_refreshed",
                "system",
                mode=refreshed.get("mode"),
                provider=refreshed.get("provider"),
            )
            return _public(incident)

        return self.store.mutate(stored["incident_id"], apply)

    def run_scenario(self, dataset_id: str) -> dict:
        started = time.perf_counter()
        if not any(item["id"] == dataset_id for item in self.fixtures.list_scenarios(include_variants=True)):
            self.monitor.record_stage_span(
                "collect", (time.perf_counter() - started) * 1000, False,
                {"dataset_id": dataset_id}, timestamp_epoch=time.time(),
            )
            raise NotFoundError(dataset_id)
        bundle = self.fixtures.load(dataset_id)
        if bundle.provenance["source_profile"] != "synthetic":
            raise CommandError("SOURCE_UNSUPPORTED", "This replay accepts the synthetic source profile.")
        return self._execute_bundle_pipeline(bundle, span_tag=dataset_id)

    def _normalize_utc_timestamp(self, raw: object, field_name: str, fallback: str) -> str:
        if raw is None or raw == "":
            return fallback
        if not isinstance(raw, str):
            raise CommandError("INVALID_CHANGE_EVENT", f"{field_name} must be an ISO-8601 timestamp with timezone.", 422)
        try:
            parsed = datetime.fromisoformat(raw.strip())
        except ValueError as exc:
            raise CommandError("INVALID_CHANGE_EVENT", f"{field_name} is not a valid ISO-8601 timestamp.", 422) from exc
        if parsed.tzinfo is None:
            raise CommandError("INVALID_CHANGE_EVENT", f"{field_name} must include a timezone offset.", 422)
        return parsed.astimezone(UTC).isoformat()

    def _normalize_change(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise CommandError("INVALID_CHANGE_EVENT", "Change event must be a JSON object.", 422)
        if not payload.get("object_name") or not payload.get("object_kind"):
            raise CommandError("INVALID_CHANGE_EVENT", "object_kind and object_name are required.", 422)
        now_iso = datetime.now(tz=UTC).isoformat()
        committed = self._normalize_utc_timestamp(payload.get("committed_at"), "committed_at", now_iso)
        merged = self._normalize_utc_timestamp(payload.get("merged_at"), "merged_at", committed)
        synced = self._normalize_utc_timestamp(payload.get("synced_at"), "synced_at", "")
        if str(payload.get("source") or "").lower() == "git" and not payload.get("gitops_synced"):
            synced = ""
        return {
            **payload,
            "committed_at": committed,
            "merged_at": merged,
            "synced_at": synced or None,
        }

    def record_change_event(self, payload: dict) -> dict:
        return self.store.save_change_event(self._normalize_change(payload))

    def record_gitops_sync(
        self,
        commit_sha: str,
        synced_at: str,
        *,
        argocd_app: str | None = None,
        sync_status: str | None = None,
        fallback_events: list[dict] | None = None,
    ) -> dict:
        if not isinstance(commit_sha, str) or not re.fullmatch(r"[A-Za-z0-9._-]{7,64}", commit_sha.strip()):
            raise CommandError("INVALID_CHANGE_EVENT", "commit_sha must be 7-64 valid characters.", 422)
        sha = commit_sha.strip().lower()
        now_iso = datetime.now(tz=UTC).isoformat()
        normalized_synced = self._normalize_utc_timestamp(synced_at, "synced_at", now_iso)
        updated = self.store.mark_change_synced(
            sha,
            normalized_synced,
            argocd_app=argocd_app,
            sync_status=sync_status,
            resources=fallback_events,
        )
        if updated:
            return {
                "matched_commit": True,
                "updated_count": len(updated),
                "created_count": 0,
                "events": updated,
            }
        created: list[dict] = []
        for raw in (fallback_events or [])[:100]:
            if not isinstance(raw, dict):
                continue
            item = {
                **raw,
                "commit_sha": sha,
                "source": "gitops",
                "gitops_synced": True,
                "synced_at": normalized_synced,
                **({"argocd_app": argocd_app} if argocd_app else {}),
                **({"sync_status": sync_status} if sync_status else {}),
            }
            created.append(self.record_change_event(item))
        return {
            "matched_commit": False,
            "updated_count": 0,
            "created_count": len(created),
            "events": created,
        }

    def _scoped_changes(self, bundle: FixtureBundle, changes: list[dict]) -> list[dict]:
        scope = bundle.provenance.get("deployment_scope") or {}
        if scope.get("ambiguous"):
            return []
        scoped = []
        for change in changes:
            relevant_keys = (key for key in ("environment", "cluster")
                             if change.get(key) or (scope.get(key) and change.get("source") == "gitops"))
            if all(scope.get(key) == change.get(key) for key in relevant_keys):
                scoped.append(change)
        applications: dict[tuple, set] = {}
        for change in scoped:
            signature = tuple(change.get(key) for key in ("commit_sha", "object_kind", "namespace", "object_name"))
            if change.get("argocd_app"):
                applications.setdefault(signature, set()).add(change["argocd_app"])
        return [change for change in scoped if len(applications.get(tuple(change.get(key) for key in (
            "commit_sha", "object_kind", "namespace", "object_name",
        )), ())) <= 1]

    def run_live_incident(self, service: str, start: float, end: float, *, title: str | None = None) -> dict:
        if not isinstance(service, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", service):
            raise CommandError("INVALID_SERVICE_NAME", "service must match ^[A-Za-z0-9._-]{1,64}$.", 422)
        if (
            isinstance(start, bool)
            or isinstance(end, bool)
            or not (
                math.isfinite(start)
                and math.isfinite(end)
                and 0.0 <= start < end <= 4_102_444_800.0
                and (end - start) <= 86400
            )
        ):
            raise CommandError("INVALID_TIME_WINDOW", "start and end must be valid UTC epochs with 0 < end - start <= 86400.", 422)
        if self.live_telemetry is None:
            raise CommandError(
                "LIVE_TELEMETRY_NOT_CONFIGURED",
                "Set CHA_BAGAN_TELEMETRY_MODE=live to ingest incidents from Prometheus, Loki, and Tempo.",
                503,
            )
        if self.telemetry_ingest is None:
            raise CommandError("INGEST_ADAPTER_MISSING", "TelemetryIngestPort is not configured.", 503)
        correlated = self.query_live_telemetry(service, start, end, include_all_spans=True)
        lookback_start = datetime.fromtimestamp(max(0.0, start - 1800.0), tz=UTC).isoformat()
        window_end_iso = datetime.fromtimestamp(end, tz=UTC).isoformat()
        changes = self.store.list_change_events(lookback_start, window_end_iso)
        try:
            bundle = self.telemetry_ingest.build_from_correlated(service, start, end, correlated, title=title)
            bundle = self.telemetry_ingest.attach_changes(bundle, self._scoped_changes(bundle, changes))
        except (TypeError, ValueError, OverflowError, OSError) as exc:
            raise CommandError("INVALID_TELEMETRY_DATA", str(exc), 422) from exc
        return self._execute_bundle_pipeline(
            bundle, slo_config=self._slo_config_for_service(service), persist_snapshot=True, span_tag=f"live:{service}",
        )

    def ingest_otlp_incident(
        self,
        payload: dict,
        *,
        service: str | None = None,
        title: str | None = None,
        changes: list[dict] | None = None,
        source: str = "otlp",
    ) -> dict:
        if service is not None and (not isinstance(service, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", service)):
            raise CommandError("INVALID_SERVICE_NAME", "service must match ^[A-Za-z0-9._-]{1,64}$.", 422)
        if self.telemetry_ingest is None:
            raise CommandError("INGEST_ADAPTER_MISSING", "TelemetryIngestPort is not configured.", 503)
        # Validate OTLP payload first so failed ingests never leave orphan change events in SQLite.
        try:
            bundle = self.telemetry_ingest.build_from_otlp(payload, changes=None, service=service, title=title)
        except (TypeError, ValueError, OverflowError, OSError) as exc:
            raise CommandError("INVALID_OTLP_PAYLOAD", str(exc), 422) from exc
        synthetic = source == "synthetic" or bundle.provenance.get("source_profile") == "synthetic_otlp"
        if synthetic:
            bundle = replace(bundle, provenance={**bundle.provenance, "source_profile": "synthetic_otlp",
                                                 "label": "Synthetic Dev", "official_status": "SELF_GENERATED_SYNTHETIC"})
        changes_to_persist = []
        if changes:
            normalized = [self._normalize_change(ch) for ch in changes[:100]]
            changes_to_persist = [] if synthetic else normalized
            attached_changes = [change for change in normalized if change.get("synced_at")]
        elif synthetic:
            attached_changes = []
        else:
            lookback_start = (bundle.start - timedelta(minutes=30)).isoformat()
            attached_changes = self.store.list_change_events(lookback_start, bundle.end.isoformat())
        if attached_changes:
            bundle = self.telemetry_ingest.attach_changes(bundle, self._scoped_changes(bundle, attached_changes))
        target_service = str(bundle.provenance.get("service") or service or self.config["slo"]["service"])
        return self._execute_bundle_pipeline(
            bundle,
            slo_config=self._slo_config_for_service(target_service),
            persist_snapshot=True,
            span_tag=f"otlp:{target_service}",
            changes_to_persist=changes_to_persist,
        )

    def get_incident(self, incident_id: str) -> dict:
        return _public(self.store.get(incident_id))

    def list_incidents(self) -> list[dict]:
        return [_public(incident) for incident in self.store.list()]

    def history(self, incident_id: str) -> list[dict]:
        return self.store.history(incident_id)

    def evidence(self, incident_id: str, kind: str, record_id: str) -> dict:
        incident = self.store.get(incident_id)
        for item in incident["_evidence"].get(kind, ()):
            if item["id"] == record_id:
                return item
        raise NotFoundError(record_id)

    def health(self) -> bool:
        self.fixtures.list_scenarios()
        return self.store.ping()

    def recompute_slo(self, incident_id: str, objective: float) -> dict:
        incident = self.store.get(incident_id)
        stored = incident["provenance"]
        if stored.get("source_profile") in _LIVE_INCIDENT_SOURCES:
            snapshot = incident.get("_live_bundle_snapshot")
            if snapshot is None or self.telemetry_ingest is None:
                raise CommandError("LIVE_SNAPSHOT_UNAVAILABLE", "Original live telemetry snapshot is unavailable.", 409)
            bundle = self.telemetry_ingest.deserialize_snapshot(snapshot)
        else:
            bundle = self.fixtures.load(stored["dataset_id"])
            if bundle.provenance["sha256"] != stored["sha256"]:
                raise CommandError("FIXTURE_CHANGED", "Restore the original fixture to recompute this replay.")
        base_slo = incident.get("_slo_config") or self.config["slo"]
        recompute_cfg = {**base_slo, "objective": objective}
        result = evaluate(bundle, recompute_cfg)
        result["sli"]["latency"] = evaluate_latency_sli(bundle, recompute_cfg)
        result["sli"]["merchant"] = evaluate_merchant_sli(bundle, recompute_cfg)
        result["sli"]["scrape_gap"] = detect_scrape_gap(bundle)
        severity, severity_reason = classify_severity(result, incident.get("attributed_cause"))
        return {**result, "severity": severity, "severity_reason": severity_reason, "provenance": stored}

    def review_attribution(
        self,
        incident_id: str,
        actor: str,
        decision: str,
        rationale: str,
        override: dict | None = None,
    ) -> dict:
        if decision not in ("confirm", "correct"):
            raise CommandError("INVALID_DECISION", f"Unsupported attribution review decision: {decision}.", 422)
        captured_corrections: list[dict] = []

        def apply(incident: dict, events: list[dict]) -> dict:
            prior = dict(incident["attributed_cause"])
            if decision == "confirm":
                incident["review_status"] = "CONFIRMED"
                record(incident, events, "attribution_confirmed", actor, rationale=rationale)
            else:
                updated = {**prior}
                override_fields = override or {}
                for key in ("object_kind", "object_name", "revision", "file", "namespace"):
                    if override_fields.get(key):
                        updated[key] = override_fields[key]
                if override_fields.get("object_name") or override_fields.get("object_kind"):
                    updated["status"] = "ATTRIBUTED"
                    updated.setdefault("object_kind", "Resource")
                    updated.setdefault("object_name", updated["object_kind"])
                if override_fields.get("field"):
                    updated["fields"] = [{
                        "path": override_fields["field"],
                        "before": override_fields.get("previous_value"),
                        "after": override_fields.get("current_value"),
                    }]
                updated["operator_rationale"] = rationale
                incident["attributed_cause"] = updated
                incident["review_status"] = "CORRECTED"
                captured_corrections.append({
                    "incident_id": incident_id, "dataset_id": incident["provenance"]["dataset_id"],
                    "actor": actor, "rationale": rationale, "before": prior, "after": updated,
                    "timestamp": incident["updated_at"],
                })
                record(incident, events, "attribution_corrected", actor, rationale=rationale, override=override_fields)

                if incident["status"] not in ("EXECUTING", "VERIFYING", "RESOLVED"):
                    if incident["approval"] is not None:
                        prior_approval = incident["approval"]
                        incident["approval"] = None
                        record(
                            incident, events, "approval_invalidated", actor,
                            reason="Attribution corrected; prior approval invalidated and re-approval required.",
                            prior_actor=prior_approval.get("actor"),
                        )
                    rebound_clock = self.clock_for(datetime.fromisoformat(incident["updated_at"]))
                    new_decision = safety_decision(
                        updated, self.config["policies"], rebound_clock,
                        remediation_mode=self.remediation_mode(),
                    )
                    new_plan = propose(updated, new_decision, incident["impact"])
                    incident["safety_decision"] = new_decision
                    incident["plan"] = new_plan
                    incident["_target"] = (
                        {
                            "revision": new_plan["revision"],
                            "fields": {field["path"]: field["expected"] for field in new_plan["diff"]},
                        }
                        if new_plan else None
                    )
                    if new_plan is not None and new_decision["refusing_guard"] is None:
                        if incident["status"] == "NEEDS_REVIEW":
                            transition(incident, events, "ATTRIBUTING", "attribution_reopened", actor=actor)
                            transition(incident, events, "ATTRIBUTED", "cause_attributed", actor=actor,
                                       target=new_plan["target"])
                            transition(incident, events, "PLANNING", "planning_started", actor=actor)
                            transition(incident, events, "AWAITING_APPROVAL", "plan_proposed", actor=actor,
                                       target=new_plan["target"], revision=new_plan["revision"])
                        else:
                            record(
                                incident, events, "plan_regenerated", actor,
                                target=new_plan["target"], revision=new_plan["revision"],
                            )
                        if incident["status"] == "AWAITING_APPROVAL":
                            _arm_approval(incident)
                    elif new_decision["refusing_guard"] is not None and incident["status"] == "AWAITING_APPROVAL":
                        transition(
                            incident, events, "ESCALATED", "action_refused", actor=actor,
                            guard=new_decision["refusing_guard"], reason=new_decision["reason"],
                        )
            if incident["status"] == "ATTRIBUTING":
                self._plan_after_reopen(incident, events, actor)
            return _public(incident)

        result = self.store.mutate(incident_id, apply)
        for correction in captured_corrections:
            self.store.save_correction(correction)
        return result

    def _plan_after_reopen(self, incident: dict, events: list[dict], actor: str) -> None:
        cause = incident["attributed_cause"]
        decision = safety_decision(
            cause, self.config["policies"], self.clock_for(datetime.fromisoformat(incident["updated_at"])),
            remediation_mode=self.remediation_mode(),
        )
        plan = propose(cause, decision, incident["impact"])
        incident["safety_decision"], incident["plan"] = decision, plan
        if cause.get("status") != "ATTRIBUTED" or plan is None:
            transition(incident, events, "NEEDS_REVIEW", "attribution_needs_review", actor=actor)
            return
        transition(incident, events, "ATTRIBUTED", "cause_attributed", actor=actor, target=plan["target"])
        transition(incident, events, "PLANNING", "plan_proposed", actor=actor, target=plan["target"])
        if decision["refusing_guard"]:
            transition(incident, events, "ESCALATED", "action_refused", actor=actor, **decision)
        else:
            transition(incident, events, "AWAITING_APPROVAL", "approval_requested", actor=actor, **decision)
            _arm_approval(incident)

    def trajectory(self, incident_id: str) -> list[dict]:
        return list(self.store.get(incident_id).get("trajectory", ()))

    def pir(self, incident_id: str) -> dict:
        incident = self.store.get(incident_id)
        events = self.store.history(incident_id)
        return generate_post_incident_review(_public(incident), events)

    def calibration(self) -> dict:
        incidents = self.store.list()
        corrections = self.store.list_corrections()
        return compute_calibration_metrics(incidents, corrections)

    def edit_plan(self, incident_id: str, actor: str, role: str, rationale: str,
                  step_updates: list[dict] | None = None, diff_updates: list[dict] | None = None) -> dict:
        captured_corrections: list[dict] = []

        def apply(incident: dict, events: list[dict]) -> dict:
            if incident["plan"] is None or incident["status"] in ("EXECUTING", "VERIFYING", "RESOLVED"):
                raise CommandError("INVALID_STATE_TRANSITION", "Plan can only be edited before execution.")
            if incident["approval"] is not None:
                raise CommandError("INVALID_STATE_TRANSITION", "Approved plans cannot be edited after approval.")
            if diff_updates is not None:
                existing_diff = incident["plan"].get("diff") or []
                target_fields = (incident.get("_target") or {}).get("fields") or {}
                if existing_diff and not diff_updates:
                    raise CommandError("INVALID_PLAN_EDIT", "Cannot clear required restoration diff fields.", 422)
                for item in diff_updates:
                    if item.get("path") not in target_fields:
                        raise CommandError(
                            "INVALID_PLAN_EDIT", f"Unknown target diff field: {item.get('path')}.", 422,
                        )
                attributed_fields = (incident.get("attributed_cause") or {}).get("fields") or []
                required_paths = {
                    f["path"] for f in attributed_fields
                    if isinstance(f, dict) and f.get("path") and f.get("path") in target_fields
                }
                if not required_paths:
                    required_paths = {
                        f["path"] for f in existing_diff if isinstance(f, dict) and f.get("path")
                    }
                updated_paths = {item.get("path") for item in diff_updates if isinstance(item, dict)}
                missing_paths = sorted(required_paths - updated_paths)
                if missing_paths:
                    raise CommandError(
                        "INVALID_PLAN_EDIT",
                        f"Plan diff must preserve all attributed root-cause fields; missing: {', '.join(missing_paths)}.",
                        422,
                    )
            try:
                updated_plan, correction = apply_plan_edit(
                    incident["plan"], actor, role, rationale,
                    step_updates=step_updates, diff_updates=diff_updates, edited_at=incident["updated_at"],
                )
            except (TypeError, ValueError) as err:
                raise CommandError("INVALID_PLAN_EDIT", str(err), 422) from err
            incident["plan"] = updated_plan
            captured_corrections.append({"incident_id": incident_id, "kind": "plan_edit", **correction})
            record(incident, events, "plan_edited", actor, role=role, rationale=rationale)
            return _public(incident)

        result = self.store.mutate(incident_id, apply)
        for correction in captured_corrections:
            self.store.save_correction(correction)
        return result

    def takeover(self, incident_id: str, actor: str, role: str, rationale: str) -> dict:
        def apply(incident: dict, events: list[dict]) -> dict:
            if incident["status"] == "RESOLVED":
                raise CommandError("INVALID_STATE_TRANSITION", "Resolved incidents cannot be taken over.")
            rec = build_takeover_record(incident_id, actor, role, rationale, incident["updated_at"])
            incident["taken_over"] = True
            incident["takeover"] = rec
            incident["autonomy_level"] = "L0"
            record(incident, events, "operator_takeover", actor, role=role, rationale=rationale)
            return _public(incident)
        return self.store.mutate(incident_id, apply)

    def resume(self, incident_id: str, actor: str, role: str, rationale: str) -> dict:
        control = self.get_control_state()
        if control["kill_switch_active"]:
            raise CommandError("KILL_SWITCH_ACTIVE", "Cannot resume agent while kill switch is active.")

        def apply(incident: dict, events: list[dict]) -> dict:
            if incident["status"] == "RESOLVED":
                raise CommandError("INVALID_STATE_TRANSITION", "Resolved incidents must be reopened rather than resumed.")
            if not incident.get("taken_over") and incident["status"] != "ESCALATED":
                raise CommandError("INVALID_STATE_TRANSITION", "Incident is neither taken over nor escalated.")
            incident["taken_over"] = False
            incident["takeover"] = None
            incident["autonomy_level"] = control["effective_autonomy"]
            if incident["status"] == "ESCALATED":
                transition(incident, events, "PLANNING", "agent_resumed", actor=actor, role=role, rationale=rationale)
            else:
                record(incident, events, "agent_resumed", actor, role=role, rationale=rationale)
            return _public(incident)
        return self.store.mutate(incident_id, apply)

    def check_timeout(self, incident_id: str, now_iso: str | None = None) -> dict:
        parsed_now: datetime | None = None
        if now_iso is not None:
            try:
                parsed_now = datetime.fromisoformat(now_iso)
            except ValueError as err:
                raise CommandError("INVALID_TIMESTAMP", "now_iso must be a valid ISO-8601 timestamp.", 422) from err
            if parsed_now.tzinfo is None:
                raise CommandError("INVALID_TIMESTAMP", "now_iso must include a timezone offset.", 422)

        def apply(incident: dict, events: list[dict]) -> dict:
            if incident["status"] != "AWAITING_APPROVAL" or incident.get("approval") is not None:
                return {"timed_out": False, "status": incident["status"], "auto_approved": False}
            timestamp = incident.get("_approval_requested_at", incident["updated_at"])
            use_fixture_clock = parsed_now is not None and incident["provenance"].get("source_profile") == "synthetic"
            if use_fixture_clock:
                timestamp = incident.get("_approval_evidence_at", incident["updated_at"])
            requested_at = datetime.fromisoformat(timestamp)
            now = parsed_now if use_fixture_clock else datetime.now(UTC)
            timeout_s = int(self.config["policies"].get("approval_timeout_seconds", 900))
            verdict = check_approval_timeout(requested_at, now, timeout_seconds=timeout_s)
            if verdict["timed_out"]:
                incident["updated_at"] = now.isoformat()
                transition(incident, events, "ESCALATED", "approval_timed_out", reason=verdict["reason"])
            return {**verdict, "status": incident["status"]}
        return self.store.mutate(incident_id, apply)

    def approve(self, incident_id: str, actor: str, decision: str) -> dict:
        if decision not in ("approve", "reject"):
            raise CommandError("INVALID_DECISION", f"Unsupported approval decision: {decision}.", 422)

        def apply(incident: dict, events: list[dict]) -> dict:
            guard = incident["safety_decision"]["refusing_guard"]
            if guard:
                raise CommandError("ACTION_REFUSED", incident["safety_decision"]["reason"])
            if incident["status"] != "AWAITING_APPROVAL" or incident["approval"] is not None:
                raise CommandError("INVALID_STATE_TRANSITION", "This incident has no pending approval.")
            incident["approval"] = {"actor": actor, "decision": decision, "at": incident["updated_at"]}
            if decision == "approve":
                record(incident, events, "plan_approved", actor)
            else:
                transition(incident, events, "NEEDS_REVIEW", "plan_rejected", actor=actor)
            return _public(incident)
        return self.store.mutate(incident_id, apply)

    def act(self, incident_id: str, request: dict) -> dict:
        enqueued_job: dict | None = None

        def enqueue_apply(incident: dict, events: list[dict]) -> dict:
            nonlocal enqueued_job
            if incident["provenance"].get("source_profile") == "synthetic_otlp" and self.remediation_mode() != "simulated":
                record(incident, events, "action_refused", guard="synthetic_evidence", reason="Synthetic sample only.")
                return {"error": "ACTION_REFUSED", "message": "Synthetic OTLP only permits simulated remediation."}
            plan = incident["plan"]
            if plan is None:
                record(incident, events, "action_refused", reason="No executable remediation plan exists.")
                return {"error": "INVALID_STATE_TRANSITION", "message": "No executable remediation plan exists."}

            key = request["idempotency_key"]
            payload = {"target": request["target"], "revision": request["revision"]}
            prior = incident["_receipts"].get(key)
            if prior:
                if prior["payload"] != payload:
                    record(incident, events, "action_refused",
                           reason="This key already belongs to a different action payload.", idempotency_key=key)
                    return {"error": "IDEMPOTENCY_CONFLICT",
                            "message": "This key already belongs to a different action payload."}
                outcome = prior["outcome"]
                if outcome.get("queued") and self.outbox is not None:
                    durable = self.outbox.get_receipt(incident_id, key)
                    if durable is not None and isinstance(durable.get("receipt"), dict):
                        outcome = durable["receipt"]
                        incident["_receipts"][key] = {"payload": payload, "outcome": outcome}
                record(incident, events, "action_replayed", receipt_id=outcome["receipt_id"])
                return {**outcome, "replayed": True}

            known_revisions = {
                plan["revision"],
                *(item.get("commit_sha") for item in incident["_evidence"].get("change", ())),
            }
            if request["target"] != plan["target"]:
                raise NotFoundError(request["target"])
            if request["revision"] not in known_revisions:
                raise NotFoundError(request["revision"])

            decision = incident["safety_decision"]
            guard = decision["refusing_guard"]
            if guard:
                record(incident, events, "action_refused", guard=guard, reason=decision["reason"])
                return {"error": "ACTION_REFUSED", "guard": guard, "message": decision["reason"]}

            if incident["status"] != "AWAITING_APPROVAL":
                msg = f"Cannot execute action while incident is {incident['status']}."
                record(incident, events, "action_refused", reason=msg)
                return {"error": "INVALID_STATE_TRANSITION", "message": msg}

            control = self.get_control_state()
            if control["kill_switch_active"]:
                msg = "Kill switch is active (autonomy forced to L0); automated execution is halted."
                record(incident, events, "action_refused", guard="kill_switch", reason=msg)
                return {"error": "KILL_SWITCH_ACTIVE", "guard": "kill_switch", "message": msg}
            if incident.get("taken_over"):
                msg = "An operator has taken over this incident (autonomy forced to L0)."
                record(incident, events, "action_refused", guard="operator_takeover", reason=msg)
                return {"error": "OPERATOR_TAKEOVER_ACTIVE", "guard": "operator_takeover", "message": msg}
            if control["effective_autonomy"] == "L0":
                msg = "Autonomy is L0 (observe-only); remediation execution is disabled."
                record(incident, events, "action_refused", guard="autonomy_level", reason=msg)
                return {"error": "AUTONOMY_L0_OBSERVE_ONLY", "guard": "autonomy_level", "message": msg}
            if control["effective_autonomy"] == "L1":
                msg = "Autonomy is L1 (suggest-only); raise autonomy to L2 (with approval) or L3 to execute actions."
                record(incident, events, "action_refused", guard="autonomy_level", reason=msg)
                return {"error": "AUTONOMY_L1_SUGGEST_ONLY", "guard": "autonomy_level", "message": msg}

            approval = incident["approval"]
            auto_ok, _auto_reason = can_auto_execute(
                control["configured_autonomy"], control["kill_switch_active"], plan, decision,
            )
            if (not approval or approval["decision"] != "approve") and not auto_ok:
                record(incident, events, "action_refused", guard=None, reason=decision["reason"])
                return {"error": "APPROVAL_REQUIRED", "guard": None, "message": decision["reason"]}

            if request["revision"] != plan["revision"]:
                msg = "Requested revision does not match the approved proposal."
                record(incident, events, "action_refused", reason=msg)
                return {"error": "TARGET_DRIFT", "message": msg}

            actor = approval["actor"] if approval and approval["decision"] == "approve" else "agent-L3"
            receipt_id = "ACT-" + sha256(f"{incident_id}:{key}".encode()).hexdigest()[:16]
            job_payload = {
                "target": request["target"],
                "revision": request["revision"],
                "actor": actor,
                "receipt_id": receipt_id,
            }
            if self.outbox is not None:
                incident["_pending_outbox_job"] = {
                    "incident_id": incident_id,
                    "idempotency_key": key,
                    "payload": job_payload,
                }
            enqueued_job = {
                "id": 0,
                "incident_id": incident_id,
                "idempotency_key": key,
                "payload": job_payload,
            }
            transition(
                incident, events, "EXECUTING", "action_queued",
                actor=actor, receipt_id=receipt_id,
            )
            queued_outcome = {
                "receipt_id": receipt_id,
                "outbox_job_id": None,
                "status": incident["status"],
                "queued": True,
                "target": plan["target"],
                "simulated": self.remediation_mode() != "git_pr",
                "replayed": False,
                "actor": actor,
                "queued_at": incident["updated_at"],
                "diff": plan["diff"],
            }
            incident["_receipts"][key] = {"payload": payload, "outcome": queued_outcome}
            return queued_outcome

        queued = self.store.mutate(incident_id, enqueue_apply)
        if "error" in queued or queued.get("replayed") or not queued.get("queued"):
            return queued

        # Fallback enqueue if a non-SQLite store did not commit _pending_outbox_job atomically.
        if self.outbox is not None and queued.get("outbox_job_id") is None:
            job_row = self.outbox.enqueue(
                incident_id,
                request["idempotency_key"],
                {
                    "target": request["target"],
                    "revision": request["revision"],
                    "actor": queued["actor"],
                    "receipt_id": queued["receipt_id"],
                },
            )
            queued["outbox_job_id"] = job_row["id"]

        if self.dispatch_mode == "async" and self.outbox is not None:
            return queued

        # Standalone sync mode still executes through the exact same fenced OutboxWorker path.
        if self.outbox is not None:
            def pre_check(job: dict) -> tuple[bool, str | None]:
                state = self.get_control_state()
                if state["kill_switch_active"]:
                    return False, "KILL_SWITCH_ACTIVE"
                inc = self.store.get(job["incident_id"])
                if inc.get("taken_over"):
                    return False, "OPERATOR_TAKEOVER_ACTIVE"
                return True, None

            worker = OutboxWorker(
                self.outbox, self.execute_outbox_job, pre_check=pre_check, worker_id="inline-outbox-worker",
            )
            worker_res = worker.process_once(job_id=queued.get("outbox_job_id"))
            if worker_res and worker_res.get("status") == "COMPLETED" and isinstance(worker_res.get("receipt"), dict):
                return worker_res["receipt"]
            refreshed = self.store.get(incident_id)
            prior = refreshed.get("_receipts", {}).get(request["idempotency_key"])
            if prior and isinstance(prior.get("outcome"), dict) and not prior["outcome"].get("queued"):
                return prior["outcome"]
            err_code = str((worker_res or {}).get("reason") or (worker_res or {}).get("error") or "OUTBOX_EXECUTION_FAILED")
            def mark_escalated(inc: dict, evs: list[dict]) -> dict:
                if inc["status"] == "EXECUTING":
                    transition(inc, evs, "ESCALATED", "action_failed", reason=err_code, receipt_id=queued["receipt_id"])
                failure = {"error": err_code, "message": err_code, "receipt_id": queued["receipt_id"]}
                inc["_receipts"][request["idempotency_key"]] = {
                    "payload": {"target": request["target"], "revision": request["revision"]},
                    "outcome": failure,
                }
                return failure
            return self.store.mutate(incident_id, mark_escalated)

        return self.execute_outbox_job(enqueued_job or {
            "id": 0, "incident_id": incident_id, "idempotency_key": request["idempotency_key"],
            "payload": {"target": request["target"], "revision": request["revision"], "actor": queued["actor"],
                        "receipt_id": queued["receipt_id"]},
        }, fence_token=0)

    def execute_outbox_job(self, job: dict, *, fence_token: int) -> dict:
        incident_id = job["incident_id"]
        key = job["idempotency_key"]
        job_id = int(job.get("id", 0))
        req_payload = job["payload"]

        # Re-check active fence BEFORE mutating the target so a stale worker can never apply.
        if self.outbox is not None and job_id > 0 and not self.outbox.is_fence_active(job_id, fence_token):
            raise CommandError("STALE_FENCE_REJECTED", f"Worker fence {fence_token} is no longer active for job {job_id}.")

        control = self.get_control_state()
        if control["kill_switch_active"]:
            raise CommandError("KILL_SWITCH_ACTIVE", "Kill switch is active; refusing target mutation.")
        if control["effective_autonomy"] in ("L0", "L1"):
            raise CommandError(
                f"AUTONOMY_{control['effective_autonomy']}_BLOCKED",
                f"Autonomy {control['effective_autonomy']} does not permit executing remediation.",
            )

        def apply_mutation(incident: dict, events: list[dict]) -> dict:
            if incident.get("taken_over"):
                raise CommandError("OPERATOR_TAKEOVER_ACTIVE", "Operator takeover active; refusing target mutation.")
            prior = incident["_receipts"].get(key)
            if prior and isinstance(prior.get("outcome"), dict) and not prior["outcome"].get("queued"):
                return prior["outcome"]
            if incident["status"] != "EXECUTING":
                raise CommandError(
                    "INVALID_STATE_TRANSITION",
                    f"Outbox job expects EXECUTING incident, found {incident['status']}.",
                )
            if self.outbox is not None and job_id > 0 and not self.outbox.is_fence_active(job_id, fence_token):
                raise CommandError("STALE_FENCE_REJECTED", f"Worker fence {fence_token} expired before apply.")

            plan = incident["plan"]
            if plan is None:
                raise CommandError("INVALID_STATE_TRANSITION", "No executable remediation plan exists.")
            actor = str(req_payload.get("actor") or "worker")
            receipt_id = str(req_payload.get("receipt_id") or "ACT-" + sha256(f"{incident_id}:{key}".encode()).hexdigest()[:16])
            payload_sig = {"target": req_payload["target"], "revision": req_payload["revision"]}

            target_payload = {
                **(incident["_target"] or {}),
                "idempotency_key": key,
                "approved_by": actor,
                "fence_token": fence_token,
            }
            plan_payload = {
                **plan,
                **({"file": incident["attributed_cause"]["file"]}
                   if incident["attributed_cause"].get("file") and "file" not in plan else {}),
            }
            record(incident, events, "remediation_started", actor, outbox_job_id=job_id)
            try:
                incident["_target"] = self.cluster.apply(target_payload, plan_payload)
            except CommandError as error:
                if "CONTROLLER_REVERT" in str(error):
                    self.monitor.record_controller_revert(
                        plan["target"], str(error), timestamp_epoch=time.time(),
                    )
                transition(incident, events, "ESCALATED", "action_failed", reason=str(error), receipt_id=receipt_id)
                failure = {"error": error.code, "message": str(error), "receipt_id": receipt_id, "fence_token": fence_token}
                incident["_receipts"][key] = {"payload": payload_sig, "outcome": failure}
                return failure

            transition(
                incident, events, "VERIFYING", "action_applied",
                actor=actor, receipt_id=receipt_id, outbox_job_id=job_id, fence_token=fence_token,
                target=plan["target"], diff=plan["diff"], evidence=incident["attributed_cause"]["evidence"],
            )
            incident["_action_observed_at"] = datetime.now(UTC).isoformat()
            traj = list(incident.get("trajectory") or ())
            traj.append(
                build_trajectory_step(
                    len(traj) + 1, "execution",
                    {"target": plan["target"], "outbox_job_id": job_id, "fence_token": fence_token},
                    f"Executed {plan['action_type']} via fenced outbox worker (fence={fence_token}).",
                    "open_revert_pr" if self.remediation_mode() == "git_pr" else "execute_remediation",
                    {"target": plan["target"], "revision": plan["revision"], "idempotency_key": key},
                    f"status=VERIFYING, receipt_id={receipt_id}",
                    ["FENCE_VERIFIED", f"OUTBOX_JOB_{job_id}"], 15,
                )
            )
            incident["trajectory"] = traj
            git_receipt = incident["_target"].get("git_pr_receipt") if isinstance(incident["_target"], dict) else None
            outcome = {
                "receipt_id": receipt_id,
                "outbox_job_id": job_id,
                "fence_token": fence_token,
                "status": incident["status"],
                "queued": False,
                "target": plan["target"],
                "simulated": git_receipt is None,
                "replayed": False,
                "actor": actor,
                "applied_at": incident["updated_at"],
                "diff": plan["diff"],
                **({"git_pr_receipt": git_receipt} if git_receipt is not None else {}),
            }
            incident["_receipts"][key] = {"payload": payload_sig, "outcome": outcome}
            self.monitor.record_heartbeat(time.time())
            return outcome

        return self.store.mutate(incident_id, apply_mutation)

    def _recovery_action_time(self, incident_id: str, incident: dict) -> datetime | None:
        if incident.get("_action_observed_at"):
            return datetime.fromisoformat(incident["_action_observed_at"])
        if self.outbox is None:
            return None
        last_action = next((event for event in reversed(self.store.history(incident_id))
                            if event.get("event_type") == "action_applied"), None)
        receipt_id = (last_action or {}).get("details", {}).get("receipt_id")
        if not receipt_id:
            return None
        for key, entry in incident.get("_receipts", {}).items():
            if (entry.get("outcome") or {}).get("receipt_id") != receipt_id:
                continue
            receipt = self.outbox.get_receipt(incident_id, key)
            if receipt and (receipt.get("receipt") or {}).get("receipt_id") == receipt_id:
                return datetime.fromtimestamp(receipt["created_at"], UTC)
        return None

    def verify(self, incident_id: str, actor: str, *, recovery_otlp: dict | None = None) -> dict:
        current = self.store.get(incident_id)
        is_live = current["provenance"].get("source_profile") in _LIVE_INCIDENT_SOURCES
        if recovery_otlp is not None:
            raise CommandError("UNTRUSTED_RECOVERY_DATA", "Recovery must use server-collected telemetry.", 422)
        previous = current["recovery"] or {}
        if previous and not previous.get("pending") and (not is_live or previous.get("trusted_telemetry")):
            return _public(current)
        retry_legacy = is_live and current["status"] == "ESCALATED" and previous and not previous.get("hold_satisfied")
        if current["status"] != "VERIFYING" and not retry_legacy:
            raise CommandError("INVALID_STATE_TRANSITION", "An applied simulated action must be awaiting verification.")
        action_at = datetime.fromisoformat(current["updated_at"])
        if is_live:
            if self.telemetry_ingest is None:
                raise CommandError("INGEST_ADAPTER_MISSING", "TelemetryIngestPort is not configured.", 503)
            if self.live_telemetry is None:
                raise CommandError("RECOVERY_DATA_UNAVAILABLE", "Enable live telemetry to collect recovery observations.", 503)
            observed_action = self._recovery_action_time(incident_id, current)
            if observed_action is None:
                raise CommandError("ACTION_TIME_UNVERIFIED", "The applied action has no recorded observation time.", 409)
            action_at = observed_action
            target_service = str(current["provenance"].get("service") or current["_slo_config"]["service"])
            try:
                query_end = time.time()
                win_sec = int(current["_slo_config"]["display_window"]["seconds"])
                query_start = max(action_at.timestamp(), query_end - win_sec)
                if query_end <= query_start:
                    raise CommandError("RECOVERY_PENDING", "Waiting for telemetry after the applied action.", 409)
                correlated = self.query_live_telemetry(
                    target_service, query_start, query_end, incident_id=incident_id, include_all_spans=True,
                )
                bundle = self.telemetry_ingest.build_from_correlated(
                    target_service, query_start, query_end, correlated, title=f"Live Recovery · {target_service}",
                )
                original_scope = current["provenance"].get("deployment_scope") or {}
                observed_scope = bundle.provenance.get("deployment_scope") or {}
                if original_scope.get("ambiguous") or observed_scope.get("ambiguous") or any(
                    observed_scope.get(key) != value for key, value in original_scope.items()
                ):
                    raise CommandError("RECOVERY_SCOPE_UNVERIFIED", "Recovery telemetry must match the incident deployment scope.", 409)
                result = evaluate(bundle, current["_slo_config"])
                result["sli"]["latency"] = evaluate_latency_sli(bundle, current["_slo_config"])
                result["sli"]["merchant"] = evaluate_merchant_sli(bundle, current["_slo_config"])
            except CommandError:
                raise
            except (KeyError, OSError, ValueError, TypeError, AttributeError, OverflowError) as error:
                raise CommandError("RECOVERY_DATA_UNAVAILABLE", "Live recovery telemetry could not be evaluated.", 503) from error
        else:
            dataset = (
                self.config["fixtures"].get("recovery_dataset_override")
                or self.fixtures.recovery_for(current["provenance"]["dataset_id"])
                or self.config["fixtures"]["recovery_dataset"]
            )
            try:
                bundle = self.fixtures.load(dataset)
                result = evaluate(bundle, current["_slo_config"])
                result["sli"]["latency"] = evaluate_latency_sli(bundle, current["_slo_config"])
                result["sli"]["merchant"] = evaluate_merchant_sli(bundle, current["_slo_config"])
            except (NotFoundError, KeyError, OSError, ValueError) as error:
                raise CommandError("RECOVERY_DATA_UNAVAILABLE", "The configured recovery sample is unavailable.", 503) from error

        def apply(incident: dict, events: list[dict]) -> dict:
            stored_recovery = incident["recovery"] or {}
            if stored_recovery and not stored_recovery.get("pending") and (not is_live or stored_recovery.get("trusted_telemetry")):
                return _public(incident)
            if retry_legacy and incident["status"] == "ESCALATED" and stored_recovery == previous:
                transition(incident, events, "VERIFYING", "recovery_verification_retried", actor=actor)
            if incident["status"] != "VERIFYING":
                raise CommandError("INVALID_STATE_TRANSITION", "An applied simulated action must be awaiting verification.")
            if is_live and incident.get("_action_observed_at") != current.get("_action_observed_at"):
                raise CommandError("STALE_RECOVERY_CHECK", "The action changed during verification.")

            record(incident, events, "verification_started", actor)
            sli = result["sli"]
            hold_seconds = int(self.config["policies"].get("verification_hold_seconds", 60))
            verdict = evaluate_verification_hold(incident, bundle, result, action_at, hold_seconds=hold_seconds)
            pending = is_live and not verdict["verified"] and (
                not verdict["hold_satisfied"] or not verdict["post_action_observations"]
                or not verdict["affected_routes_observed"] or verdict["availability"] is None
                or not verdict["coverage_ok"]
            )
            verified = verdict["verified"] and not pending
            if not pending:
                incident["updated_at"] = max(action_at, self.clock_for(bundle.end).now()).isoformat()
            incident["recovery"] = {
                **verdict, "verified": verified, "pending": bool(pending), "trusted_telemetry": is_live,
                "window_start": sli["window_start"], "window_end": sli["window_end"], "dataset": bundle.provenance,
            }
            if verified:
                record(incident, events, "recovery_verified", actor, **incident["recovery"])
            elif pending:
                record(incident, events, "recovery_pending", actor, **incident["recovery"])
            else:
                transition(incident, events, "ESCALATED", "recovery_failed", actor=actor, **incident["recovery"])
            traj = list(incident.get("trajectory") or ())
            traj.append(
                build_trajectory_step(
                    len(traj) + 1, "verification",
                    {"dataset": bundle.provenance.get("dataset_id"), "hold_seconds": hold_seconds},
                    f"Evaluated recovery hold: cause_removed={verdict['cause_removed']}, "
                    f"symptom_resolved={verdict['symptom_resolved']}.",
                    "verify_recovery",
                    {"incident_id": incident_id, "actor": actor},
                    f"verified={verified}, status={incident['status']}",
                    ["RECOVERY_VERIFIED" if verified else "RECOVERY_PENDING" if pending else "RECOVERY_FAILED"], 11,
                )
            )
            incident["trajectory"] = traj
            return _public(incident)
        return self.store.mutate(incident_id, apply)

    def close(self, incident_id: str, actor: str) -> dict:
        def apply(incident: dict, events: list[dict]) -> dict:
            if incident["status"] == "RESOLVED":
                msg = "A human already closed this incident."
                record(incident, events, "closure_refused", actor, reason=msg)
                return {"error": "INVALID_STATE_TRANSITION", "message": msg}
            recovery = incident["recovery"] or {}
            live_without_proof = incident["provenance"].get("source_profile") in _LIVE_INCIDENT_SOURCES and not recovery.get("trusted_telemetry")
            if incident["status"] != "VERIFYING" or not recovery.get("verified") or live_without_proof:
                msg = "Observed recovery is required before human closure."
                record(incident, events, "closure_refused", actor, reason=msg)
                return {"error": "VERIFICATION_REQUIRED", "message": msg}
            incident["closure"] = {"actor": actor, "at": incident["updated_at"], "budget": incident["budget"]}
            transition(incident, events, "RESOLVED", "incident_resolved", actor=actor, budget=incident["budget"])
            traj = list(incident.get("trajectory") or ())
            traj.append(
                build_trajectory_step(
                    len(traj) + 1, "closure",
                    {"actor": actor, "verified": True},
                    f"Operator {actor} closed incident after verified recovery.",
                    "close_incident",
                    {"incident_id": incident_id, "actor": actor},
                    "status=RESOLVED",
                    ["HUMAN_CLOSURE_RECORDED"], 5,
                )
            )
            incident["trajectory"] = traj
            return _public(incident)
        return self.store.mutate(incident_id, apply)

    def reopen(self, incident_id: str, actor: str, role: str, rationale: str) -> dict:
        def apply(incident: dict, events: list[dict]) -> dict:
            if incident["status"] != "RESOLVED":
                raise CommandError("INVALID_STATE_TRANSITION", "Only RESOLVED incidents can be reopened.")
            # Preserve prior closure record and history while returning to ATTRIBUTING per §9.
            incident["reopened"] = {"actor": actor, "role": role, "rationale": rationale, "at": incident["updated_at"]}
            incident["recovery"] = None
            incident["approval"] = None
            incident["review_status"] = "UNREVIEWED"
            transition(incident, events, "ATTRIBUTING", "incident_reopened", actor=actor, role=role, rationale=rationale)
            return _public(incident)
        return self.store.mutate(incident_id, apply)
