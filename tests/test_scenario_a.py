import json
from dataclasses import replace
from datetime import UTC, timedelta

import pytest

from cha_bagan.adapters.driven.clock.clock import FixedClock
from cha_bagan.adapters.driven.telemetry.fixture_catalog import FixtureCatalog
from cha_bagan.adapters.driven.telemetry.seed import seed_datasets
from cha_bagan.composition.config_loader import load_config
from cha_bagan.domain.services.attribution_engine import attribute
from cha_bagan.domain.services.safety_chain import safety_decision
from cha_bagan.domain.services.slo_evaluator import evaluate


@pytest.fixture(scope="module")
def catalog(tmp_path_factory):
    path = tmp_path_factory.mktemp("fixtures")
    manifest = seed_datasets(path)
    assert manifest == seed_datasets(path)
    assert manifest["seed"] == 20261203
    return FixtureCatalog(path)


def test_compact_parser_uses_columns_window_and_scope(catalog, tmp_path):
    data = catalog.load("A")
    first = data.requests[0]
    assert first.timestamp.isoformat() == "2026-12-02T20:05:00+00:00"
    assert first.timestamp.tzinfo == UTC
    assert first.raw_id == "REQ-00001"
    assert first.scoped_id == "synthetic:A:REQ-00001"
    assert len(data.requests) == 30_000

    # Parser must also succeed when columns appear in a non-standard order
    manifest = json.loads((catalog.path / "index.json").read_text(encoding="utf-8"))
    entry = next(item for item in manifest["scenarios"] if item["id"] == "A")
    raw = json.loads((catalog.path / entry["file"]).read_text(encoding="utf-8"))
    cols = raw["request_observations"]["columns"]
    reordered = list(reversed(cols))
    raw["request_observations"]["columns"] = reordered
    raw["request_observations"]["rows"] = [list(reversed(r)) for r in raw["request_observations"]["rows"][:5]]
    (tmp_path / "index.json").write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / entry["file"]).write_text(json.dumps(raw), encoding="utf-8")
    reloaded = FixtureCatalog(tmp_path).load("A")
    assert len(reloaded.requests) == 5
    assert reloaded.requests[0] == first


@pytest.mark.parametrize("bad", ["naive_time", "negative_offset", "row_length", "outcome", "wrong_type"])
def test_invalid_compact_rows_are_rejected(catalog, tmp_path, bad):
    manifest = json.loads((catalog.path / "index.json").read_text(encoding="utf-8"))
    entry = next(item for item in manifest["scenarios"] if item["id"] == "A")
    path = catalog.path / entry["file"]
    raw = json.loads(path.read_text(encoding="utf-8"))
    observations = raw["request_observations"]
    observations["rows"] = observations["rows"][:1]
    row = observations["rows"][0]
    columns = observations["columns"]
    if bad == "naive_time":
        raw["window"]["start"] = "2026-12-03T02:05:00"
    elif bad == "negative_offset":
        row[columns.index("timestamp")] = -1
    elif bad == "row_length":
        row.pop()
    elif bad == "outcome":
        row[columns.index("outcome")] = "unknown"
    else:
        row[columns.index("is_canary")] = 1
    (tmp_path / "index.json").write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / path.name).write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError):
        FixtureCatalog(tmp_path).load("A")


def test_spike_alone_lacks_long_window(catalog):
    result = evaluate(catalog.load("A"), load_config()["slo"])
    sli, tier = result["sli"], result["burn"][0]
    assert (sli["edge"]["errors"], sli["edge"]["count"]) == (4_260, 30_000)
    assert sli["edge"]["availability"] == pytest.approx(0.858)
    assert sli["metric_edge"]["error_rate"] == pytest.approx(0.142)
    assert result["budget"]["observed_consumed_fraction"] == pytest.approx(4260 / 259200)
    assert tier["short"]["rate"] == pytest.approx(142)
    assert tier["long"]["status"] == "COVERAGE_UNAVAILABLE"
    assert not tier["fired"]


def test_clean_prior_hour_keeps_page_quiet(catalog):
    tier = evaluate(catalog.load("A-clean-hour"), load_config()["slo"])["burn"][0]
    assert tier["short"]["rate"] == pytest.approx(142)
    assert tier["long"]["count"] == 360_000
    assert tier["long"]["rate"] == pytest.approx(11.833333)
    assert not tier["fired"]


def test_sustained_hour_pages(catalog):
    tier = evaluate(catalog.load("A-sustained"), load_config()["slo"])["burn"][0]
    assert tier["short"]["rate"] > tier["threshold"]
    assert tier["long"]["rate"] > tier["threshold"]
    assert tier["fired"]


def test_overlapping_exclusions_and_config_recompute(catalog):
    data = catalog.load("A-exclusions")
    config = load_config()["slo"]
    result = evaluate(data, config)
    sli = result["sli"]
    assert sli["raw"]["errors"] == 4272
    assert sli["edge"]["errors"] == 4260
    assert sli["unique_excluded"] == 12
    assert {name: item["count"] for name, item in sli["exclusions"].items()} == {
        "canary": 5, "mesh_rejected": 5, "retry_attempt": 4,
    }
    assert sli["exclusions"]["canary"]["without_rule"]["errors"] == 4263
    assert sli["edge"] == sli["metric_edge"]
    changed = evaluate(data, {**config, "objective": 0.99})
    assert changed["sli"]["edge"] == sli["edge"]
    assert changed["burn"][0]["short"]["rate"] == pytest.approx(14.2)


def test_attribution_uses_changed_values_and_existing_evidence(catalog):
    data = catalog.load("A")
    cause = attribute(data)
    assert cause["status"] == "ATTRIBUTED"
    assert (cause["object_kind"], cause["object_name"]) == ("DestinationRule", "ledger-service")
    assert cause["revision"] == "a41f9c2"
    assert {field["path"].split(".")[-1]: (field["before"], field["after"])
            for field in cause["fields"]} == {"maxConnections": (200, 20), "http1MaxPendingRequests": (100, 10)}
    assert {item["kind"] for item in cause["evidence"]} == {"metric", "log", "trace", "change"}
    assert all(data.evidence(item["kind"], item["id"]) for item in cause["evidence"])
    assert cause["caller"] == "payments-api"
    assert cause["callee"] == "ledger-service"
    assert cause["gaps"]


def test_variant_ids_times_and_config_are_read_from_data(catalog):
    data = catalog.load("A-variant")
    cause = attribute(data)
    assert cause["status"] == "ATTRIBUTED"
    assert cause["object_name"] == "ledger-v2-pool"
    assert cause["revision"] == "c50d771"
    assert data.requests[0].timestamp.isoformat() == "2026-12-04T20:05:00+00:00"
    assert cause["fields"][0]["after"] == 24


@pytest.mark.parametrize("case", ["A-missing", "A-queue-only"])
def test_unsupported_attribution_requires_review(catalog, case):
    cause = attribute(catalog.load(case))
    assert cause["status"] == "NEEDS_REVIEW"
    assert cause["gaps"]


def test_historical_pending_overflow_cannot_explain_current_503(catalog):
    data = catalog.load("A-clean-hour")
    records = {
        **data.records,
        "metric": [
            {**row, "window_start": data.start.isoformat(),
             "window_end": (data.start + timedelta(minutes=1)).isoformat()}
            if row["name"] == "upstream_rq_pending_overflow" else row
            for row in data.records["metric"]
        ],
    }
    assert attribute(replace(data, records=records))["status"] == "NEEDS_REVIEW"


@pytest.mark.parametrize(("key", "value"), [("object_kind", "VirtualService"), ("field", "spec.otherField")])
def test_unsupported_object_or_field_requires_review(catalog, key, value):
    data = catalog.load("A")
    connection, pending = data.records["change"]
    records = {**data.records, "change": [connection, {**pending, key: value}]}
    assert attribute(replace(data, records=records))["status"] == "NEEDS_REVIEW"


def test_missing_trace_or_callee_server_span_requires_review(catalog):
    data = catalog.load("A")
    no_traces = replace(data, records={**data.records, "trace": []})
    missing_result = attribute(no_traces)
    assert missing_result["status"] == "NEEDS_REVIEW"
    assert any("CLIENT 503 span" in gap for gap in missing_result["gaps"])

    trace_id = data.records["log"][0]["trace_id"]
    callee_only = {
        "id": "TRC-SERVER-01", "trace_id": trace_id, "span_id": "srv01",
        "timestamp": data.records["log"][0]["timestamp"], "service": "ledger-service",
        "span_kind": "SERVER", "status_code": "ERROR", "attributes": {"http.response.status_code": 503},
    }
    server_result = attribute(replace(data, records={**data.records, "trace": [callee_only]}))
    assert server_result["status"] == "NEEDS_REVIEW"
    assert any("SERVER span exists" in gap for gap in server_result["gaps"])


def test_attribution_includes_ruled_out_alternatives(catalog):
    cause = attribute(catalog.load("A"))
    assert cause["status"] == "ATTRIBUTED"
    assert isinstance(cause.get("ruled_out"), list) and len(cause["ruled_out"]) >= 1


def test_metrics_with_appendix_a3_labels_do_not_crash(catalog):
    data = catalog.load("A")
    a3_metric = {
        "id": "MET-A3", "name": "http_requests_total",
        "window_start": data.start.isoformat(), "window_end": data.end.isoformat(),
        "value": 30_000, "labels": {"service": "payments-api", "rollout": "stable"},
    }
    result = evaluate(replace(data, records={**data.records, "metric": [a3_metric]}), load_config()["slo"])
    assert result["sli"]["edge"]["errors"] == 4_260
    assert result["sli"]["metric_edge"] is None


def test_safety_chain_handles_null_message(catalog):
    data = catalog.load("A")
    cause = attribute(data)
    cause["change"] = {**cause["change"], "change_record_id": "EMERGENCY-521", "message": None}
    decision = safety_decision(cause, load_config()["policies"], FixedClock(data.end))
    assert decision["requires_approval"] is True
    assert "human_recency" in decision["approval_guards"]
