"""Tests for health checks: probes, Prometheus queries, /metrics fallback."""

import httpx
import pytest

from gitops.config import Settings
from gitops.health import (
    HealthChecker,
    check_probe_health,
    query_prometheus_error_rate,
    scrape_metrics_error_rate,
)
from gitops.k8s_client import FakeClusterClient


def _manifest(name, replicas=2):
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": "demo", "labels": {}},
        "spec": {
            "replicas": replicas,
            "template": {"spec": {"containers": [{"image": "img:v1"}]}},
        },
    }


def test_probe_health_all_ready():
    client = FakeClusterClient()
    client.apply_deployment("demo", _manifest("demo-app"))
    ok, reason = check_probe_health(client, "demo", "demo-app")
    assert ok and "2/2 pods ready" in reason


def test_probe_health_no_pods():
    client = FakeClusterClient()
    ok, reason = check_probe_health(client, "demo", "missing")
    assert not ok and reason == "no pods found"


def test_probe_health_failing_pods():
    client = FakeClusterClient()
    client.apply_deployment("demo", _manifest("demo-app"))
    client.set_pod_health("demo", "demo-app", False)
    ok, reason = check_probe_health(client, "demo", "demo-app")
    assert not ok and "not ready" in reason


def test_prometheus_error_rate_query():
    def handler(request):
        assert "http_requests_total" in str(request.url)
        return httpx.Response(
            200,
            json={"data": {"result": [{"value": [1234567890, "0.12"]}]}},
        )

    transport = httpx.MockTransport(handler)
    rate = query_prometheus_error_rate(
        "http://prometheus:9090", "demo-app", httpx.Client(transport=transport)
    )
    assert rate == pytest.approx(0.12)


def test_prometheus_empty_result_returns_none():
    def handler(request):
        return httpx.Response(200, json={"data": {"result": []}})

    rate = query_prometheus_error_rate(
        "http://prometheus:9090", "demo-app",
        httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert rate is None


def test_prometheus_unreachable_returns_none():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    rate = query_prometheus_error_rate(
        "http://prometheus:9090", "demo-app",
        httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert rate is None


def test_metrics_scrape_error_rate():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            body = (
                'http_requests_total{deployment="demo-app",status="200"} 90\n'
                'http_requests_total{deployment="demo-app",status="500"} 10\n'
            )
        else:
            body = (
                'http_requests_total{deployment="demo-app",status="200"} 100\n'
                'http_requests_total{deployment="demo-app",status="500"} 20\n'
            )
        return httpx.Response(200, text=body)

    rate = scrape_metrics_error_rate(
        "http://demo-app/metrics",
        httpx.Client(transport=httpx.MockTransport(handler)),
        interval_seconds=0,
    )
    # total delta 20, 5xx delta 10 -> 0.5
    assert rate == pytest.approx(0.5)


def test_metrics_scrape_no_traffic_returns_none():
    def handler(request):
        return httpx.Response(
            200,
            text='http_requests_total{deployment="demo-app",status="200"} 5\n',
        )

    rate = scrape_metrics_error_rate(
        "http://demo-app/metrics",
        httpx.Client(transport=httpx.MockTransport(handler)),
        interval_seconds=0,
    )
    assert rate is None


def test_health_checker_marks_unhealthy_on_probes():
    settings = Settings(dry_run=True, max_error_rate=0.05)
    client = FakeClusterClient()
    client.apply_deployment("demo", _manifest("demo-app"))
    client.set_pod_health("demo", "demo-app", False)
    checker = HealthChecker(settings, client)
    result = checker.check("demo", "demo-app")
    assert not result.healthy
    assert not result.probe_healthy
