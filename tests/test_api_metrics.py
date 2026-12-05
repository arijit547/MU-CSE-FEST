from types import SimpleNamespace

from fastapi.testclient import TestClient

from cha_bagan.adapters.driving.api.app import build_http


def test_api_metrics_track_status_and_latency_by_route_template(tmp_path):
    commands = SimpleNamespace(
        prometheus_metrics=lambda: "cha_bagan_degraded_mode 0\n", remediation_mode=lambda: "simulated",
    )
    app = build_http(commands, tmp_path)

    @app.get("/metric-test/{item}")
    def instrumented_route(item: str):
        if item == "error":
            raise RuntimeError("Test server error")
        return {"item": item}

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/metric-test/private-id-123").status_code == 200
        assert client.get("/metric-test/private-id-456").status_code == 200
        assert client.get("/metric-test/error").status_code == 500
        assert client.get("/secret-in-unknown-url").status_code == 404
        assert client.get("/health").status_code == 200
        client.get("/metrics")
        response = client.get("/metrics")

    assert response.status_code == 200
    data = response.text
    assert 'cha_bagan_http_requests_total{method="GET",route="/metric-test/{item}",status="200"} 2' in data
    assert 'cha_bagan_http_requests_total{method="GET",route="/metric-test/{item}",status="500"} 1' in data
    assert 'cha_bagan_http_requests_total{method="GET",route="unmatched",status="404"} 1' in data
    assert 'cha_bagan_http_response_start_seconds_bucket{method="GET",route="/metric-test/{item}",le="+Inf"} 3' in data
    assert 'cha_bagan_http_response_start_seconds_count{method="GET",route="/metric-test/{item}"} 3' in data
    assert "cha_bagan_degraded_mode 0" in data
    assert all(value not in data for value in ("private-id-", "secret-in-unknown-url", 'route="/health"', 'route="/metrics"'))
