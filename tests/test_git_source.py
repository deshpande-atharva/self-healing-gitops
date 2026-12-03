"""Tests for the Git desired-state source (local dir + remote clone)."""

import os
import subprocess

import pytest

from gitops.config import Settings
from gitops.git_source import GitSource


def _init_repo(path, manifest_name="app.yaml"):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / manifest_name).write_text(
        "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: remote-app\n"
        "  namespace: demo\nspec:\n  replicas: 1\n  template:\n"
        "    spec:\n      containers:\n        - image: img:v1\n"
    )
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)


def test_local_dir_passthrough(tmp_path):
    settings = Settings(desired_state_dir=str(tmp_path), git_url="")
    source = GitSource(settings)
    assert source.enabled is False
    assert source.desired_state_dir() == str(tmp_path)


def test_remote_git_clone_and_pull(tmp_path):
    remote = tmp_path / "remote"
    _init_repo(remote)
    workdir = tmp_path / "workdir"
    settings = Settings(
        git_url=str(remote), git_branch="main", git_workdir=str(workdir)
    )
    source = GitSource(settings)
    assert source.enabled is True
    out = source.desired_state_dir()
    assert out == str(workdir)
    assert (workdir / "app.yaml").exists()
    # Second sync pulls (no-op) and still returns the workdir.
    assert source.desired_state_dir() == str(workdir)


def test_remote_git_bad_url_raises(tmp_path):
    settings = Settings(
        git_url=str(tmp_path / "does-not-exist"), git_workdir=str(tmp_path / "w")
    )
    with pytest.raises(RuntimeError):
        GitSource(settings).sync()
