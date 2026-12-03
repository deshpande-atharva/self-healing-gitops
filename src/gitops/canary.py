"""Canary deploys — real mechanism, no service mesh.

How it works (documented precisely here and in the README):

* A canary pair is **two Deployments** — ``<name>`` (stable) and
  ``<name>-canary`` — selected by the **same Service** (both carry the
  ``app=<name>`` label). Kubernetes sends traffic to the Service's pods
  roughly in proportion to the number of Ready pods behind it, so the
  canary's traffic share is controlled by **replica counts**: with
  ``N`` total replicas, a canary holding ``k`` replicas gets ~``k/N``
  of the traffic. No service mesh, no ingress weighting.
* The reconciler advances the canary through ``canary_steps``
  (default 25% -> 50% -> 100% of replicas), observing the canary's
  error rate at each step for ``canary_step_interval_seconds``.
* **Promote** (step reaches 100% and stays healthy): the stable
  Deployment is updated to the canary image and scaled back to full
  replicas; the canary Deployment is scaled to 0.
* **Rollback** (error rate exceeds ``max_error_rate`` at any step, or
  pods stop being Ready): the canary Deployment is scaled to 0
  immediately; the stable Deployment keeps serving the old revision
  untouched.

The engine below is pure decision logic over the cluster client, so it
is fully unit-testable with the fake client.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from enum import Enum

from .config import Settings
from .health import HealthChecker
from .k8s_client import ClusterClient
from .state import State


class CanaryDecision(str, Enum):
    ADVANCE = "advance"  # healthy at this step; move to the next step
    HOLD = "hold"  # healthy but observation window not elapsed yet
    ROLLBACK = "rollback"  # error rate / probes failed
    PROMOTE = "promote"  # final step healthy; promote canary to stable


@dataclass
class CanaryState:
    deployment: str
    namespace: str
    canary_name: str
    step_index: int = 0
    step_started_at: float = 0.0
    total_replicas: int = 4


class CanaryEngine:
    def __init__(
        self,
        settings: Settings,
        client: ClusterClient,
        health: HealthChecker,
        state: State,
    ) -> None:
        self.settings = settings
        self.client = client
        self.health = health
        self.state = state
        self.active: dict[str, CanaryState] = {}

    # -- public API --------------------------------------------------
    def start(
        self, namespace: str, stable_name: str, canary_manifest: dict, total_replicas: int
    ) -> CanaryState:
        """Create the canary Deployment at the first step's replica count."""
        canary_name = f"{stable_name}-canary"
        steps = self.settings.canary_steps
        canary_replicas = max(1, round(total_replicas * steps[0]))
        manifest = _with_replicas(canary_manifest, canary_replicas)
        self.client.apply_deployment(namespace, manifest)
        cs = CanaryState(
            deployment=stable_name,
            namespace=namespace,
            canary_name=canary_name,
            step_index=0,
            step_started_at=time.time(),
            total_replicas=total_replicas,
        )
        self.active[f"{namespace}/{stable_name}"] = cs
        self.state.add_event(
            stable_name,
            f"canary started: {canary_name} at {canary_replicas}/{total_replicas} replicas",
        )
        return cs

    def evaluate(
        self, namespace: str, stable_name: str, metrics_url: str | None = None
    ) -> CanaryDecision:
        """One evaluation tick for an in-flight canary."""
        key = f"{namespace}/{stable_name}"
        cs = self.active.get(key)
        if cs is None:
            raise ValueError(f"no active canary for {key}")
        result = self.health.check(namespace, cs.canary_name, metrics_url)
        if not result.healthy:
            self._rollback(cs, result.reason)
            return CanaryDecision.ROLLBACK
        elapsed = time.time() - cs.step_started_at
        if elapsed < self.settings.canary_step_interval_seconds:
            return CanaryDecision.HOLD
        if cs.step_index >= len(self.settings.canary_steps) - 1:
            self._promote(cs)
            return CanaryDecision.PROMOTE
        cs.step_index += 1
        cs.step_started_at = time.time()
        self._apply_step(cs)
        return CanaryDecision.ADVANCE

    def decide(
        self, error_rate: float | None, probes_ok: bool, step_index: int, elapsed_seconds: float
    ) -> CanaryDecision:
        """Pure decision function (no I/O) — the unit-testable core.

        Rules: probes failing or error rate above threshold -> rollback.
        Healthy but inside the observation window -> hold. Healthy and
        past the window on the last step -> promote, otherwise advance.
        """
        if not probes_ok:
            return CanaryDecision.ROLLBACK
        if error_rate is not None and error_rate > self.settings.max_error_rate:
            return CanaryDecision.ROLLBACK
        if elapsed_seconds < self.settings.canary_step_interval_seconds:
            return CanaryDecision.HOLD
        if step_index >= len(self.settings.canary_steps) - 1:
            return CanaryDecision.PROMOTE
        return CanaryDecision.ADVANCE

    # -- internals ---------------------------------------------------
    def _apply_step(self, cs: CanaryState) -> None:
        steps = self.settings.canary_steps
        canary_replicas = max(1, round(cs.total_replicas * steps[cs.step_index]))
        stable_replicas = max(0, cs.total_replicas - canary_replicas)
        self.client.scale_deployment(cs.namespace, cs.canary_name, canary_replicas)
        self.client.scale_deployment(cs.namespace, cs.deployment, stable_replicas)
        self.state.add_event(
            cs.deployment,
            f"canary step {cs.step_index + 1}/{len(steps)}: "
            f"canary={canary_replicas} stable={stable_replicas} replicas",
        )

    def _rollback(self, cs: CanaryState, reason: str) -> None:
        self.client.scale_deployment(cs.namespace, cs.canary_name, 0)
        self.client.scale_deployment(cs.namespace, cs.deployment, cs.total_replicas)
        self.state.add_event(cs.deployment, f"canary rolled back: {reason}")
        self.active.pop(f"{cs.namespace}/{cs.deployment}", None)

    def _promote(self, cs: CanaryState) -> None:
        canary = self.client.get_deployment(cs.namespace, cs.canary_name)
        stable = self.client.get_deployment(cs.namespace, cs.deployment)
        if canary is not None and stable is not None:
            # Record the pre-promotion revision so a later rollback can
            # restore it: promotion is a deploy, and without a history
            # entry there is nothing to roll back to. Deep-copy: the
            # promotion below mutates the manifest in place, and a
            # shallow copy would rewrite the history entry's image too.
            import copy

            rec = self.state.get_deployment(cs.namespace, cs.deployment)
            if rec is not None:
                rec.history.append(
                    {"revision": stable.revision, "image": stable.image,
                     "manifest": copy.deepcopy(stable.manifest)}
                )
                # Pin the superseded desired revision so the reconciler
                # does not revert the promotion on the next tick. The
                # pin clears when the desired state is updated to the
                # promoted image (the GitOps merge step) — until then
                # the promoted version stays live and no new canary
                # starts (its image now matches the stable's).
                rec.pinned_revision = stable.revision
            manifest = copy.deepcopy(stable.manifest)
            manifest["spec"]["template"]["spec"]["containers"][0]["image"] = canary.image
            manifest["spec"]["replicas"] = cs.total_replicas
            self.client.apply_deployment(cs.namespace, manifest)
        self.client.scale_deployment(cs.namespace, cs.canary_name, 0)
        self.state.add_event(
            cs.deployment, f"canary promoted: {cs.canary_name} image -> stable"
        )
        self.active.pop(f"{cs.namespace}/{cs.deployment}", None)


def _with_replicas(manifest: dict, replicas: int) -> dict:
    import copy

    m = copy.deepcopy(manifest)
    m["spec"]["replicas"] = replicas
    return m
