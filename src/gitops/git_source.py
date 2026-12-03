"""Desired-state source: local directory or a remote Git repo.

The reconciler reads manifests from a directory. That directory is
either the repo-local ``desired-state/`` folder, or — when
``GITOPS_GIT_URL`` is set — a clone of a remote Git repo kept in
``GITOPS_GIT_WORKDIR`` and refreshed with ``git fetch`` + ``git reset
--hard origin/<branch>`` on every sync (the repo is treated as the
single source of truth; local edits in the workdir are discarded).
"""

from __future__ import annotations

import os
import subprocess

from .config import Settings


class GitSource:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def enabled(self) -> bool:
        return bool(self.settings.git_url)

    def sync(self) -> str:
        """Clone (first run) or pull (later runs) the remote repo.

        Returns the directory manifests should be read from.
        """
        workdir = self.settings.git_workdir
        url = self.settings.git_url
        branch = self.settings.git_branch
        if os.path.isdir(os.path.join(workdir, ".git")):
            self._run(["git", "fetch", "origin"], cwd=workdir)
            self._run(
                ["git", "reset", "--hard", f"origin/{branch}"], cwd=workdir
            )
        else:
            os.makedirs(workdir, exist_ok=True)
            self._run(
                ["git", "clone", "--branch", branch, "--depth", "1", url, workdir],
                cwd=".",
            )
        return workdir

    def desired_state_dir(self) -> str:
        """Directory the reconciler reads manifests from."""
        if self.enabled:
            return self.sync()
        return self.settings.desired_state_dir

    @staticmethod
    def _run(cmd: list[str], cwd: str) -> str:
        result = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, timeout=120
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"git command failed: {' '.join(cmd)}\n{result.stderr.strip()}"
            )
        return result.stdout
