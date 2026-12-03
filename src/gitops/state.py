"""In-memory platform state: deployments, rollouts, alerts, events.

The control plane and the reconciler share one State instance. It is
deliberately simple (a process-local store with a lock) — persistence
across restarts is out of scope for v0.1; the Git repo is the source of
truth for desired state, and the cluster is the source of truth for
actual state.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum


class RolloutStatus(str, Enum):
    IN_PROGRESS = "in_progress"
    HEALTHY = "healthy"
    ROLLED_BACK = "rolled_back"
    FAILED = "failed"
    PROMOTED = "promoted"


class AlertSeverity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


@dataclass
class DeploymentRecord:
    name: str
    namespace: str
    image: str
    replicas: int
    desired_replicas: int
    revision: str  # sha256 of the rendered manifest, short form
    healthy: bool = True
    error_rate: float | None = None
    last_checked_at: float = 0.0
    # Revision history, newest last. Rollback restores the last healthy
    # entry (the one before the current revision).
    history: list[dict] = field(default_factory=list)
    # Desired revision a rollback is holding back (the failing version).
    # While the desired revision equals this, the reconciler does not
    # re-apply it — without the hold, the next tick would "fix" the
    # rollback by re-applying the failing revision. Cleared when the
    # desired revision changes (a new version is pushed) or the live
    # deployment already matches it.
    pinned_revision: str = ""


@dataclass
class RolloutRecord:
    id: str
    deployment: str
    namespace: str
    from_revision: str
    to_revision: str
    kind: str  # "deploy" | "canary" | "rollback" | "promote"
    status: RolloutStatus
    reason: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None


@dataclass
class AlertRecord:
    id: str
    deployment: str
    severity: AlertSeverity
    message: str
    created_at: float = field(default_factory=time.time)
    webhook_delivered: bool = False


@dataclass
class EventRecord:
    timestamp: float
    deployment: str
    message: str


class State:
    """Thread-safe in-memory store shared by the control plane and reconciler."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.deployments: dict[str, DeploymentRecord] = {}
        self.rollouts: list[RolloutRecord] = []
        self.alerts: list[AlertRecord] = []
        self.events: list[EventRecord] = []
        self.reconcile_runs: int = 0
        self.last_reconcile_at: float | None = None
        self.last_error: str | None = None

    # -- deployments -------------------------------------------------
    def upsert_deployment(self, rec: DeploymentRecord) -> None:
        with self._lock:
            self.deployments[f"{rec.namespace}/{rec.name}"] = rec

    def get_deployment(self, namespace: str, name: str) -> DeploymentRecord | None:
        with self._lock:
            return self.deployments.get(f"{namespace}/{name}")

    def list_deployments(self) -> list[DeploymentRecord]:
        with self._lock:
            return list(self.deployments.values())

    # -- rollouts ----------------------------------------------------
    def add_rollout(self, rec: RolloutRecord) -> RolloutRecord:
        with self._lock:
            self.rollouts.append(rec)
            return rec

    def finish_rollout(
        self, rollout_id: str, status: RolloutStatus, reason: str = ""
    ) -> None:
        with self._lock:
            for r in self.rollouts:
                if r.id == rollout_id:
                    r.status = status
                    r.reason = reason
                    r.finished_at = time.time()
                    break

    # -- alerts / events ---------------------------------------------
    def add_alert(
        self, deployment: str, severity: AlertSeverity, message: str
    ) -> AlertRecord:
        with self._lock:
            rec = AlertRecord(
                id=str(uuid.uuid4())[:8],
                deployment=deployment,
                severity=severity,
                message=message,
            )
            self.alerts.append(rec)
            return rec

    def mark_alert_delivered(self, alert_id: str) -> None:
        with self._lock:
            for a in self.alerts:
                if a.id == alert_id:
                    a.webhook_delivered = True
                    break

    def add_event(self, deployment: str, message: str) -> None:
        with self._lock:
            self.events.append(
                EventRecord(timestamp=time.time(), deployment=deployment, message=message)
            )
            self.events = self.events[-500:]

    # -- reconcile bookkeeping ---------------------------------------
    def note_reconcile(self, error: str | None = None) -> None:
        with self._lock:
            self.reconcile_runs += 1
            self.last_reconcile_at = time.time()
            self.last_error = error
