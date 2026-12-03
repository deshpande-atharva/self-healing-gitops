"""Tests for the reconciler against the fake Kubernetes client."""

import copy

import pytest

from gitops.config import Settings
from gitops.k8s_client import FakeClusterClient
from gitops.reconciler import Reconciler
from gitops.state import State


def _manifest(name, image, replicas=2, namespace="demo"):
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": namespace, "labels": {}},
        "spec": {
            "replicas": replicas,
            "template": {"spec": {"containers": [{"image": image}]}},
        },
    }


def _setup(tmp_path, settings_overrides=None):
    state_dir = tmp_path / "desired-state"
    state_dir.mkdir()
    settings = Settings(
        desired_state_dir=str(state_dir),
        dry_run=True,
        max_consecutive_failures=2,
        canary_step_interval_seconds=0,
    )
    if settings_overrides:
        for k, v in settings_overrides.items():
            setattr(settings, k, v)
    client = FakeClusterClient()
    return Reconciler(settings, client, State()), client, state_dir


def _write(state_dir, manifest):
    import yaml

    (state_dir / f"{manifest['metadata']['name']}.yaml").write_text(
        yaml.safe_dump(manifest)
    )


def test_initial_deploy(tmp_path):
    rec, client, state_dir = _setup(tmp_path)
    _write(state_dir, _manifest("demo-app", "img:v1"))
    rec.reconcile_once()
    info = client.get_deployment("demo", "demo-app")
    assert info is not None and info.image == "img:v1" and info.replicas == 2
    assert len(rec.state.rollouts) == 1
    assert rec.state.rollouts[0].kind == "deploy"


def test_revision_change_triggers_rollout_and_keeps_history(tmp_path):
    rec, client, state_dir = _setup(tmp_path)
    _write(state_dir, _manifest("demo-app", "img:v1"))
    rec.reconcile_once()
    _write(state_dir, _manifest("demo-app", "img:v2"))
    rec.reconcile_once()
    info = client.get_deployment("demo", "demo-app")
    assert info.image == "img:v2"
    stored = rec.state.get_deployment("demo", "demo-app")
    assert len(stored.history) == 1
    assert stored.history[0]["image"] == "img:v1"


def test_noop_reconcile_when_revision_unchanged(tmp_path):
    rec, client, state_dir = _setup(tmp_path)
    _write(state_dir, _manifest("demo-app", "img:v1"))
    rec.reconcile_once()
    rec.reconcile_once()
    assert len(rec.state.rollouts) == 1  # no second rollout


def test_auto_rollback_after_consecutive_health_failures(tmp_path):
    rec, client, state_dir = _setup(tmp_path)
    _write(state_dir, _manifest("demo-app", "img:v1"))
    rec.reconcile_once()
    _write(state_dir, _manifest("demo-app", "img:v2"))
    rec.reconcile_once()
    assert client.get_deployment("demo", "demo-app").image == "img:v2"
    # Break all pods: readiness probes fail.
    client.set_pod_health("demo", "demo-app", False)
    rec.reconcile_once()  # failure 1 — no rollback yet
    assert client.get_deployment("demo", "demo-app").image == "img:v2"
    rec.reconcile_once()  # failure 2 — threshold hit, rollback fires
    info = client.get_deployment("demo", "demo-app")
    assert info.image == "img:v1"
    assert any(r.kind == "rollback" for r in rec.state.rollouts)
    assert any(a.severity.value == "critical" for a in rec.state.alerts)


def test_rollback_without_history_fails_cleanly(tmp_path):
    rec, client, state_dir = _setup(tmp_path)
    _write(state_dir, _manifest("demo-app", "img:v1"))
    rec.reconcile_once()
    assert rec.rollback("demo", "demo-app", "test") is False
    assert any("no previous revision" in a.message for a in rec.state.alerts)


def test_reconcile_survives_missing_desired_state_dir(tmp_path):
    settings = Settings(desired_state_dir=str(tmp_path / "missing"), dry_run=True)
    rec = Reconciler(settings, FakeClusterClient(), State())
    rec.reconcile_once()  # must not raise
    assert rec.state.last_error is not None


def test_reconcile_ensures_target_namespace(tmp_path):
    rec, client, state_dir = _setup(tmp_path)
    _write(state_dir, _manifest("demo-app", "img:v1"))
    rec.reconcile_once()
    assert "demo" in client.namespaces
    assert client.get_deployment("demo", "demo-app") is not None


def test_reconcile_runs_counter_increments_per_tick(tmp_path):
    from gitops.metrics import reconcile_runs

    rec, client, state_dir = _setup(tmp_path)
    _write(state_dir, _manifest("demo-app", "img:v1"))
    before = reconcile_runs._value.get()
    rec.reconcile_once()
    assert reconcile_runs._value.get() == before + 1
    rec.reconcile_once()
    assert reconcile_runs._value.get() == before + 2


def _canary_manifest(name, image, stable_name, replicas=0):
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": name,
            "namespace": "demo",
            "labels": {"app": "demo-app", "gitops/canary": "true"},
            "annotations": {"gitops/stable-deployment": stable_name},
        },
        "spec": {
            "replicas": replicas,
            "template": {"spec": {"containers": [{"image": image}]}},
        },
    }


def test_rollback_pin_holds_on_next_tick(tmp_path):
    """After a rollback, the reconciler must not re-apply the failing
    desired revision on the next tick (that would undo the rollback)."""
    rec, client, state_dir = _setup(tmp_path)
    _write(state_dir, _manifest("demo-app", "img:v1"))
    rec.reconcile_once()
    _write(state_dir, _manifest("demo-app", "img:v2"))
    rec.reconcile_once()
    client.set_pod_health("demo", "demo-app", False)
    rec.reconcile_once()  # failure 1
    rec.reconcile_once()  # failure 2 -> rollback to v1
    assert client.get_deployment("demo", "demo-app").image == "img:v1"
    rollouts_before = len(rec.state.rollouts)
    rec.reconcile_once()  # pin must hold: no re-apply of v2
    assert client.get_deployment("demo", "demo-app").image == "img:v1"
    assert len(rec.state.rollouts) == rollouts_before


def test_rollback_pin_clears_on_new_desired_revision(tmp_path):
    rec, client, state_dir = _setup(tmp_path)
    _write(state_dir, _manifest("demo-app", "img:v1"))
    rec.reconcile_once()
    _write(state_dir, _manifest("demo-app", "img:v2"))
    rec.reconcile_once()
    client.set_pod_health("demo", "demo-app", False)
    rec.reconcile_once()
    rec.reconcile_once()  # rollback to v1, pinned
    assert client.get_deployment("demo", "demo-app").image == "img:v1"
    _write(state_dir, _manifest("demo-app", "img:v3"))
    rec.reconcile_once()  # new desired revision clears the pin
    assert client.get_deployment("demo", "demo-app").image == "img:v3"
    assert rec.state.get_deployment("demo", "demo-app").pinned_revision == ""


def test_canary_starts_when_images_differ(tmp_path):
    rec, client, state_dir = _setup(tmp_path)
    _write(state_dir, _manifest("demo-app", "img:v1", replicas=4))
    _write(state_dir, _canary_manifest("demo-app-canary", "img:v2", "demo-app"))
    rec.reconcile_once()
    assert f"demo/demo-app" in rec.canary.active
    canary = client.get_deployment("demo", "demo-app-canary")
    # Started at 25% (1 replica) and advanced to 50% (2) in the same
    # tick: _evaluate_canaries runs right after the reconcile, and the
    # test's step interval is 0.
    assert canary is not None and canary.replicas == 2
    assert not any("no stable deployment" in a.message for a in rec.state.alerts)


def test_canary_skipped_when_images_match(tmp_path):
    rec, client, state_dir = _setup(tmp_path)
    _write(state_dir, _manifest("demo-app", "img:v1", replicas=4))
    _write(state_dir, _canary_manifest("demo-app-canary", "img:v1", "demo-app"))
    rec.reconcile_once()
    assert not rec.canary.active
    assert client.get_deployment("demo", "demo-app-canary") is None
    assert not any("no stable deployment" in a.message for a in rec.state.alerts)


def test_canary_warns_when_stable_missing(tmp_path):
    rec, client, state_dir = _setup(tmp_path)
    _write(state_dir, _canary_manifest("demo-app-canary", "img:v2", "demo-app"))
    rec.reconcile_once()
    assert any("no stable deployment" in a.message for a in rec.state.alerts)


def test_promote_records_previous_revision_in_history(tmp_path):
    rec, client, state_dir = _setup(tmp_path)
    _write(state_dir, _manifest("demo-app", "img:v1", replicas=4))
    _write(state_dir, _canary_manifest("demo-app-canary", "img:v2", "demo-app"))
    for _ in range(5):
        rec.reconcile_once()
    stable = client.get_deployment("demo", "demo-app")
    assert stable.image == "img:v2"  # promoted
    stored = rec.state.get_deployment("demo", "demo-app")
    assert len(stored.history) >= 1
    assert stored.history[-1]["image"] == "img:v1"


def test_to_info_reads_revision_annotation_and_full_manifest():
    from kubernetes.client import (
        V1Container,
        V1Deployment,
        V1DeploymentSpec,
        V1DeploymentStatus,
        V1LabelSelector,
        V1ObjectMeta,
        V1PodSpec,
        V1PodTemplateSpec,
    )

    from gitops.k8s_client import RealClusterClient

    dep = V1Deployment(
        metadata=V1ObjectMeta(
            name="demo-app",
            namespace="demo",
            annotations={"gitops/revision": "abc123def456"},
        ),
        spec=V1DeploymentSpec(
            replicas=4,
            selector=V1LabelSelector(match_labels={"app": "demo-app"}),
            template=V1PodTemplateSpec(
                metadata=V1ObjectMeta(labels={"app": "demo-app"}),
                spec=V1PodSpec(containers=[V1Container(name="demo-app", image="img:v1")]),
            ),
        ),
        status=V1DeploymentStatus(ready_replicas=4, available_replicas=4),
    )
    info = RealClusterClient._to_info(dep)
    assert info.revision == "abc123def456"
    assert info.image == "img:v1"
    # Rollback target must be a complete manifest, not the reduced
    # identity (no pod template) the old code stored.
    assert info.manifest["spec"]["template"]["spec"]["containers"][0]["image"] == "img:v1"
    assert "status" not in info.manifest
    assert "resourceVersion" not in info.manifest["metadata"]
