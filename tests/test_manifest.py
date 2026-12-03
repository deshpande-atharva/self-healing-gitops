"""Tests for desired-state manifest parsing."""

import copy

import pytest

from gitops.manifest import load_desired_state


def _deployment(name, image, replicas=2, canary=False):
    doc = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": "demo",
                     "labels": {"gitops/canary": "true"} if canary else {}},
        "spec": {
            "replicas": replicas,
            "template": {"spec": {"containers": [{"image": image}]}},
        },
    }
    if canary:
        doc["metadata"]["annotations"] = {"gitops/stable-deployment": "demo-app"}
    return doc


def test_load_repo_desired_state(tmp_path):
    """The repo's own desired-state/ dir parses: stable + canary + Service."""
    import pathlib

    repo_dir = pathlib.Path(__file__).parent.parent / "desired-state"
    deployments, others = load_desired_state(str(repo_dir))
    by_name = {d.name: d for d in deployments}
    assert set(by_name) == {"demo-app", "demo-app-canary"}
    assert by_name["demo-app"].image == "ghcr.io/deshpande-atharva/gitops-demo-app:v1"
    assert by_name["demo-app"].replicas == 4
    assert not by_name["demo-app"].is_canary
    assert by_name["demo-app-canary"].is_canary
    assert by_name["demo-app-canary"].stable_name == "demo-app"
    assert len(others) == 1 and others[0]["kind"] == "Service"


def test_revision_changes_with_image(tmp_path):
    d = tmp_path / "state"
    d.mkdir()
    import yaml

    (d / "a.yaml").write_text(yaml.safe_dump(_deployment("app", "img:v1")))
    deps, _ = load_desired_state(str(d))
    rev1 = deps[0].revision
    (d / "a.yaml").write_text(yaml.safe_dump(_deployment("app", "img:v2")))
    deps, _ = load_desired_state(str(d))
    assert deps[0].revision != rev1


def test_revision_stable_for_identical_manifest(tmp_path):
    d = tmp_path / "state"
    d.mkdir()
    import yaml

    doc = _deployment("app", "img:v1")
    (d / "a.yaml").write_text(yaml.safe_dump(doc))
    (d / "b.yaml").write_text(yaml.safe_dump(copy.deepcopy(doc)))
    deps, _ = load_desired_state(str(d))
    assert deps[0].revision == deps[1].revision


def test_missing_dir_raises():
    with pytest.raises(FileNotFoundError):
        load_desired_state("/nonexistent/desired-state")


def test_deployment_without_containers_raises(tmp_path):
    d = tmp_path / "state"
    d.mkdir()
    (d / "bad.yaml").write_text(
        "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: x\n"
        "spec:\n  template:\n    spec:\n      containers: []\n"
    )
    with pytest.raises(ValueError):
        load_desired_state(str(d))
