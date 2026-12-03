"""The reconcile loop — the heart of the platform.

Each tick:

1. Sync desired state (local dir, or pull the remote Git repo).
2. For every desired Deployment, compare its revision hash with what
   the cluster runs. If it differs, apply the new manifest and record
   a rollout. A manifest labelled ``gitops/canary: "true"`` starts a
   canary instead of a direct apply.
3. For every in-flight canary, evaluate it (error rate + probes) and
   advance / hold / promote / roll back.
4. For every steady-state deployment, run the health check. On
   ``max_consecutive_failures`` consecutive failures, auto-roll back
   to the last healthy revision (the previous manifest the cluster ran)
   and raise a CRITICAL alert.
5. Raise alerts (and fire the webhook) on rollbacks, failed health
   checks, and reconcile errors.

Rollback needs a previous revision: the fake client keeps manifest
history, and the real client relies on the same idea — the platform
records each applied revision in its own state history before applying
the next one, so a rollback target always exists when a deployment
has been updated at least once.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid

from .canary import CanaryEngine
from .config import Settings
from .git_source import GitSource
from .health import HealthChecker
from .k8s_client import ClusterClient, FakeClusterClient, RealClusterClient
from .manifest import DesiredDeployment, load_desired_state
from .metrics import reconcile_runs
from .notifier import WebhookNotifier
from .state import AlertSeverity, RolloutRecord, RolloutStatus, State, DeploymentRecord

logger = logging.getLogger(__name__)


class Reconciler:
    def __init__(
        self,
        settings: Settings,
        client: ClusterClient,
        state: State | None = None,
    ) -> None:
        self.settings = settings
        self.client = client
        self.state = state or State()
        self.health = HealthChecker(settings, client)
        self.canary = CanaryEngine(settings, client, self.health, self.state)
        self.notifier = WebhookNotifier(settings.alert_webhook_url)
        self.git = GitSource(settings)
        self._failures: dict[str, int] = {}
        self._stop = threading.Event()

    # -- main loop ---------------------------------------------------
    def run_forever(self) -> None:
        logger.info("reconciler started (interval=%ss)", self.settings.reconcile_interval_seconds)
        while not self._stop.is_set():
            self.reconcile_once()
            self._stop.wait(self.settings.reconcile_interval_seconds)

    def stop(self) -> None:
        self._stop.set()

    def reconcile_once(self) -> None:
        try:
            desired_dir = self.git.desired_state_dir()
            deployments, others = load_desired_state(desired_dir)
            # Kubernetes will not create namespaced resources in a
            # namespace that does not exist yet, so make sure every
            # target namespace exists before applying anything.
            namespaces = {self.settings.namespace}
            namespaces.update(d.namespace for d in deployments)
            namespaces.update(
                (obj.get("metadata") or {}).get("namespace", self.settings.namespace)
                for obj in others
            )
            for ns in sorted(namespaces):
                self.client.ensure_namespace(ns)
            for obj in others:
                ns = (obj.get("metadata") or {}).get("namespace", self.settings.namespace)
                self.client.apply_object(ns, obj)
            for desired in deployments:
                self._reconcile_deployment(desired)
            self._evaluate_canaries()
            self._check_steady_state_health(deployments)
            self.state.note_reconcile()
            reconcile_runs.inc()
        except Exception as exc:  # never let one tick kill the loop
            logger.exception("reconcile tick failed")
            self.state.note_reconcile(error=str(exc))
            reconcile_runs.inc()
            self._alert("", AlertSeverity.WARNING, f"reconcile failed: {exc}")

    # -- per-deployment reconcile ------------------------------------
    def _reconcile_deployment(self, desired: DesiredDeployment) -> None:
        ns, name = desired.namespace, desired.name
        current = self.client.get_deployment(ns, name)
        if current is None:
            if desired.is_canary:
                # A canary manifest with no stable deployment yet is a
                # config error — the stable deployment must exist first.
                self._alert(name, AlertSeverity.WARNING,
                            f"canary {name} has no stable deployment {desired.stable_name}; skipping")
                return
            self.client.apply_deployment(ns, desired.manifest)
            self._record_rollout(desired, "", desired.revision, "deploy", RolloutStatus.HEALTHY,
                                 "initial deploy")
            self._upsert_state(desired, current=None)
            self.state.add_event(name, f"deployed {name}@{desired.revision} (initial)")
            return
        if current.revision == desired.revision:
            self._upsert_state(desired, current=current)
            return
        # Revision changed: new desired state.
        if desired.is_canary:
            self.canary.start(ns, desired.stable_name, desired.manifest, desired.replicas)
            self._record_rollout(desired, current.revision, desired.revision,
                                 "canary", RolloutStatus.IN_PROGRESS, "canary started")
        else:
            self._record_revision_history(desired, current)
            self.client.apply_deployment(ns, desired.manifest)
            self._record_rollout(desired, current.revision, desired.revision,
                                 "deploy", RolloutStatus.IN_PROGRESS, "rollout started")
            self._upsert_state(desired, current=current)
            self.state.add_event(name, f"rollout {current.revision} -> {desired.revision}")

    def _record_revision_history(self, desired: DesiredDeployment, current) -> None:
        rec = self.state.get_deployment(desired.namespace, desired.name)
        if rec is None:
            rec = DeploymentRecord(
                name=desired.name, namespace=desired.namespace,
                image=current.image, replicas=current.replicas,
                desired_replicas=desired.replicas, revision=current.revision,
            )
            self.state.upsert_deployment(rec)
        rec.history.append({"revision": current.revision, "image": current.image,
                            "manifest": current.manifest})

    # -- canary evaluation -------------------------------------------
    def _evaluate_canaries(self) -> None:
        for key in list(self.canary.active.keys()):
            ns, stable = key.split("/", 1)
            decision = self.canary.evaluate(ns, stable)
            self.state.add_event(stable, f"canary evaluation: {decision.value}")

    # -- steady-state health + auto-rollback --------------------------
    def _check_steady_state_health(self, deployments: list[DesiredDeployment]) -> None:
        for desired in deployments:
            if desired.is_canary:
                continue
            key = f"{desired.namespace}/{desired.name}"
            if key in self.canary.active:
                continue  # canary engine owns health while in flight
            result = self.health.check(desired.namespace, desired.name)
            rec = self.state.get_deployment(desired.namespace, desired.name)
            if rec is not None:
                rec.healthy = result.healthy
                rec.error_rate = result.error_rate
                rec.last_checked_at = time.time()
            if result.healthy:
                self._failures[key] = 0
                continue
            self._failures[key] = self._failures.get(key, 0) + 1
            self.state.add_event(desired.name, f"health check failed: {result.reason}")
            if self._failures[key] >= self.settings.max_consecutive_failures:
                self._failures[key] = 0
                self.rollback(desired.namespace, desired.name,
                              reason=f"health failed: {result.reason}")

    # -- rollback ------------------------------------------------------
    def rollback(self, namespace: str, name: str, reason: str) -> bool:
        """Roll back to the last healthy revision. Returns True on success."""
        rec = self.state.get_deployment(namespace, name)
        previous = None
        if rec is not None and rec.history:
            previous = rec.history[-1]
        if previous is None and isinstance(self.client, FakeClusterClient):
            previous_manifest = self.client.previous_manifest(namespace, name)
            if previous_manifest is not None:
                previous = {"revision": "prev", "image": "", "manifest": previous_manifest}
        if previous is None:
            self._alert(name, AlertSeverity.CRITICAL,
                        f"rollback requested for {name} but no previous revision exists: {reason}")
            return False
        manifest = previous["manifest"]
        self.client.apply_deployment(namespace, manifest)
        if rec is not None:
            rec.history = rec.history[:-1]
            rec.revision = previous["revision"]
            rec.image = previous.get("image") or rec.image
        rollout = self._record_rollout(
            DesiredDeployment(name=name, namespace=namespace, image=rec.image if rec else "",
                              replicas=1, manifest=manifest),
            rec.revision if rec else "", previous["revision"],
            "rollback", RolloutStatus.ROLLED_BACK, reason)
        self._alert(name, AlertSeverity.CRITICAL,
                    f"rolled back {name} to revision {previous['revision']}: {reason}")
        self.state.add_event(name, f"rolled back to {previous['revision']}: {reason}")
        return True

    # -- helpers -------------------------------------------------------
    def _upsert_state(self, desired: DesiredDeployment, current) -> None:
        rec = self.state.get_deployment(desired.namespace, desired.name)
        if rec is None:
            rec = DeploymentRecord(
                name=desired.name, namespace=desired.namespace,
                image=desired.image, replicas=desired.replicas,
                desired_replicas=desired.replicas, revision=desired.revision,
            )
            if current is not None:
                rec.history.append({"revision": current.revision, "image": current.image,
                                    "manifest": current.manifest})
            self.state.upsert_deployment(rec)
        else:
            rec.image = desired.image
            rec.desired_replicas = desired.replicas
            rec.revision = desired.revision

    def _record_rollout(self, desired, from_rev, to_rev, kind, status, reason) -> RolloutRecord:
        rec = RolloutRecord(
            id=str(uuid.uuid4())[:8], deployment=desired.name,
            namespace=desired.namespace, from_revision=from_rev,
            to_revision=to_rev, kind=kind, status=status, reason=reason,
        )
        if status != RolloutStatus.IN_PROGRESS:
            rec.finished_at = time.time()
        return self.state.add_rollout(rec)

    def _alert(self, deployment: str, severity: AlertSeverity, message: str) -> None:
        alert = self.state.add_alert(deployment, severity, message)
        if self.notifier.notify(alert):
            self.state.mark_alert_delivered(alert.id)


def build_reconciler(settings: Settings, state: State | None = None) -> Reconciler:
    """Construct a reconciler with the right cluster client.

    Dry-run (default) or no kubeconfig -> fake in-memory cluster.
    Otherwise the real kubernetes client.
    """
    if settings.dry_run:
        client: ClusterClient = FakeClusterClient()
    else:
        client = RealClusterClient(settings.kubeconfig)
    return Reconciler(settings, client, state)
