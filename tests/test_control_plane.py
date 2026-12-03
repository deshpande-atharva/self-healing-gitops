"""Tests for the control plane API (FastAPI TestClient, dry-run mode)."""

import yaml
from fastapi.testclient import TestClient

from gitops.config import Settings
from gitops.control_plane import create_app
from gitops.k8s_client import FakeClusterClient
from gitops.reconciler import Reconciler
from gitops.state import State


def _build(tmp_path):
    state_dir = tmp_path / "desired-state"
    state_dir.mkdir()
    manifest = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "demo-app", "namespace": "demo", "labels": {}},
        "spec": {
            "replicas": 2,
            "template": {"spec": {"containers": [{"image": "img:v1"}]}},
        },
    }
    (state_dir / "demo-app.yaml").write_text(yaml.safe_dump(manifest))
    settings = Settings(desired_state_dir=str(state_dir), dry_run=True)
    reconciler = Reconciler(settings, FakeClusterClient(), State())
    return TestClient(create_app(settings, reconciler)), reconciler


def test_health_endpoint(tmp_path):
    client, _ = _build(tmp_path)
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    assert resp.json()["dry_run"] is True


def test_status_page_renders(tmp_path):
    client, _ = _build(tmp_path)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Self-Healing GitOps" in resp.text


def test_metrics_endpoint_exposes_prometheus_format(tmp_path):
    client, _ = _build(tmp_path)
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert "gitops_reconcile_runs_total" in resp.text


def test_deploy_trigger_reconciles_and_lists_deployment(tmp_path):
    client, rec = _build(tmp_path)
    resp = client.post("/api/deploy", json={"reason": "test"})
    assert resp.status_code == 200
    assert resp.json()["deployments"] == 1
    resp = client.get("/api/deployments")
    assert resp.json()[0]["name"] == "demo-app"
    assert resp.json()[0]["image"] == "img:v1"


def test_get_single_deployment_and_404(tmp_path):
    client, _ = _build(tmp_path)
    client.post("/api/deploy", json={})
    assert client.get("/api/deployments/demo/demo-app").status_code == 200
    assert client.get("/api/deployments/demo/nope").status_code == 404


def test_rollout_and_alert_lists(tmp_path):
    client, _ = _build(tmp_path)
    client.post("/api/deploy", json={})
    assert len(client.get("/api/rollouts").json()) == 1
    assert client.get("/api/alerts").json() == []


def test_manual_rollback_endpoint(tmp_path):
    client, rec = _build(tmp_path)
    client.post("/api/deploy", json={})
    # No previous revision yet -> 409
    resp = client.post(
        "/api/rollback",
        json={"namespace": "demo", "name": "demo-app", "reason": "test"},
    )
    assert resp.status_code == 409
