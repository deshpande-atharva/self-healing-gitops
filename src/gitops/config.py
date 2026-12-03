"""Configuration for the GitOps platform, read from the environment.

Every setting has a sane default so the platform runs locally in dry-run
mode with no cluster and no remote Git repo.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


@dataclass
class Settings:
    """All platform settings, sourced from environment variables."""

    # Desired state source: a local directory (default) and/or a remote
    # Git URL. When GITOPS_GIT_URL is set the reconciler clones/pulls it
    # into GITOPS_GIT_WORKDIR and reads manifests from there instead.
    desired_state_dir: str = os.environ.get(
        "GITOPS_DESIRED_STATE_DIR", "desired-state"
    )
    git_url: str = os.environ.get("GITOPS_GIT_URL", "")
    git_branch: str = os.environ.get("GITOPS_GIT_BRANCH", "main")
    git_workdir: str = os.environ.get("GITOPS_GIT_WORKDIR", ".gitops-state")
    git_sync_interval_seconds: int = int(
        os.environ.get("GITOPS_GIT_SYNC_INTERVAL_SECONDS", "60")
    )

    # Kubernetes target.
    namespace: str = os.environ.get("GITOPS_NAMESPACE", "demo")
    kubeconfig: str = os.environ.get("KUBECONFIG", "")
    # When true (default when no kubeconfig/cluster is reachable) the
    # reconciler uses an in-memory fake cluster instead of the real
    # kubernetes client. Set GITOPS_DRY_RUN=0 with a working kubeconfig
    # to talk to a real cluster.
    dry_run: bool = os.environ.get("GITOPS_DRY_RUN", "1") == "1"

    # Reconcile loop cadence.
    reconcile_interval_seconds: int = int(
        os.environ.get("GITOPS_RECONCILE_INTERVAL_SECONDS", "30")
    )

    # Health / canary thresholds.
    # Error rate above this fraction during a canary step (or for a
    # steady-state deployment) triggers rollback.
    max_error_rate: float = float(os.environ.get("GITOPS_MAX_ERROR_RATE", "0.05"))
    # Consecutive failed health evaluations before a rollback fires.
    max_consecutive_failures: int = int(
        os.environ.get("GITOPS_MAX_CONSECUTIVE_FAILURES", "2")
    )
    # Canary replica steps: fraction of total replicas the canary holds
    # at each stage, in order. Final stage (1.0) means promotion.
    canary_steps: list[float] = field(
        default_factory=lambda: [0.25, 0.5, 1.0]
    )
    # Seconds to observe a canary step before advancing.
    canary_step_interval_seconds: int = int(
        os.environ.get("GITOPS_CANARY_STEP_INTERVAL_SECONDS", "60")
    )
    # Prometheus base URL for error-rate queries. Empty -> fall back to
    # polling each deployment's /metrics endpoint directly.
    prometheus_url: str = os.environ.get("GITOPS_PROMETHEUS_URL", "")

    # Alerting.
    alert_webhook_url: str = os.environ.get("GITOPS_ALERT_WEBHOOK_URL", "")

    # Control plane.
    host: str = os.environ.get("GITOPS_HOST", "0.0.0.0")
    port: int = int(os.environ.get("GITOPS_PORT", "8080"))

    @classmethod
    def from_env(cls) -> "Settings":
        return cls()
