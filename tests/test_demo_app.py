"""Tests for the demo app: health, metrics, failure injection."""

from fastapi.testclient import TestClient

import app as demo_app_module
from app import app


def _client():
    demo_app_module._failure.clear()
    return TestClient(app)


def test_root_and_health_ok():
    client = _client()
    assert client.get("/").json()["service"] == "gitops-demo-app"
    assert client.get("/health").status_code == 200
    assert client.get("/health").json()["status"] == "ok"


def test_fail_on_makes_health_and_work_return_500():
    client = _client()
    assert client.post("/fail-on").json()["failing"] is True
    assert client.get("/health").status_code == 500
    assert client.get("/work").status_code == 500
    assert client.post("/fail-off").json()["failing"] is False
    assert client.get("/health").status_code == 200
    assert client.get("/work").status_code == 200


def test_metrics_exposes_request_counters():
    client = _client()
    client.get("/health")
    client.get("/work")
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert 'http_requests_total{deployment="demo-app",status="200"}' in resp.text
