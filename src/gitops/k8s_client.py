"""Kubernetes client abstraction.

``ClusterClient`` is the interface the reconciler and canary engine use.
Two implementations ship:

* :class:`FakeClusterClient` — in-memory, used by the unit tests and by
  the control plane's dry-run mode (no cluster needed).
* :class:`RealClusterClient` — thin wrapper over the official
  ``kubernetes`` Python client (AppsV1 + CoreV1 APIs).

The fake client models the parts of Deployment behaviour the
reconciler depends on: apply (create-or-replace), scale, pod
readiness, and revision history via annotations.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field

from .manifest import revision_of


@dataclass
class PodInfo:
    name: str
    deployment: str
    namespace: str
    ready: bool
    phase: str = "Running"
    # Container-level readiness/liveness probe results, as reported by
    # the kubelet. In the fake client these are set directly by tests.
    probes_ok: bool = True


@dataclass
class DeploymentInfo:
    name: str
    namespace: str
    image: str
    replicas: int
    ready_replicas: int
    available_replicas: int
    revision: str
    manifest: dict = field(default_factory=dict)


class ClusterClient:
    """Interface the reconciler programs against."""

    def ensure_namespace(self, namespace: str) -> None:
        """Create the namespace if it does not exist yet (no-op if it does).

        Namespaced resources cannot be created in a missing namespace,
        so the reconciler calls this before applying any manifests.
        """
        raise NotImplementedError

    def apply_deployment(
        self, namespace: str, manifest: dict, revision: str | None = None
    ) -> DeploymentInfo:
        """Create or replace a Deployment.

        ``revision`` is the revision identity to stamp on the object
        (annotation ``gitops/revision``). When omitted it is computed
        from the manifest. Callers restoring a previous revision pass
        that revision explicitly, so the object read back carries the
        same revision the history entry recorded.
        """
        raise NotImplementedError

    def apply_object(self, namespace: str, manifest: dict) -> None:
        raise NotImplementedError

    def get_deployment(self, namespace: str, name: str) -> DeploymentInfo | None:
        raise NotImplementedError

    def list_deployments(self, namespace: str) -> list[DeploymentInfo]:
        raise NotImplementedError

    def scale_deployment(self, namespace: str, name: str, replicas: int) -> DeploymentInfo:
        raise NotImplementedError

    def delete_deployment(self, namespace: str, name: str) -> None:
        raise NotImplementedError

    def list_pods(self, namespace: str, deployment: str) -> list[PodInfo]:
        raise NotImplementedError


class FakeClusterClient(ClusterClient):
    """In-memory cluster for tests and dry-run mode.

    Pods are derived from the Deployment spec: ``replicas`` pods exist,
    each ready unless ``set_pod_health`` says otherwise. Scaling updates
    the pod set immediately. Revision history is kept per deployment so
    rollback can restore a previous manifest.
    """

    def __init__(self) -> None:
        self.deployments: dict[str, DeploymentInfo] = {}
        self.history: dict[str, list[dict]] = {}
        self.namespaces: set[str] = set()
        self._pod_health: dict[str, bool] = {}  # pod name -> probes_ok

    def _key(self, namespace: str, name: str) -> str:
        return f"{namespace}/{name}"

    def ensure_namespace(self, namespace: str) -> None:
        self.namespaces.add(namespace)

    def apply_deployment(
        self, namespace: str, manifest: dict, revision: str | None = None
    ) -> DeploymentInfo:
        meta = manifest["metadata"]
        name = meta["name"]
        spec = manifest["spec"]
        containers = spec["template"]["spec"]["containers"]
        image = containers[0]["image"]
        replicas = int(spec.get("replicas", 1))
        revision = revision or revision_of(manifest)
        key = self._key(namespace, name)
        existing = self.deployments.get(key)
        if existing is not None and existing.revision != revision:
            self.history.setdefault(key, []).append(existing.manifest)
        info = DeploymentInfo(
            name=name,
            namespace=namespace,
            image=image,
            replicas=replicas,
            ready_replicas=replicas,
            available_replicas=replicas,
            revision=revision,
            manifest=copy.deepcopy(manifest),
        )
        self.deployments[key] = info
        return info

    def apply_object(self, namespace: str, manifest: dict) -> None:
        # Non-Deployment kinds are accepted and recorded but not modelled.
        return None

    def get_deployment(self, namespace: str, name: str) -> DeploymentInfo | None:
        return self.deployments.get(self._key(namespace, name))

    def list_deployments(self, namespace: str) -> list[DeploymentInfo]:
        return [d for d in self.deployments.values() if d.namespace == namespace]

    def scale_deployment(self, namespace: str, name: str, replicas: int) -> DeploymentInfo:
        info = self.deployments[self._key(namespace, name)]
        info.replicas = replicas
        info.ready_replicas = replicas
        info.available_replicas = replicas
        info.manifest["spec"]["replicas"] = replicas
        return info

    def delete_deployment(self, namespace: str, name: str) -> None:
        self.deployments.pop(self._key(namespace, name), None)

    def list_pods(self, namespace: str, deployment: str) -> list[PodInfo]:
        info = self.get_deployment(namespace, deployment)
        if info is None:
            return []
        pods = []
        for i in range(info.replicas):
            pod_name = f"{deployment}-{info.revision}-{i}"
            probes_ok = self._pod_health.get(pod_name, True)
            pods.append(
                PodInfo(
                    name=pod_name,
                    deployment=deployment,
                    namespace=namespace,
                    ready=probes_ok,
                    probes_ok=probes_ok,
                )
            )
        return pods

    def set_pod_health(self, namespace: str, deployment: str, healthy: bool) -> None:
        """Test/dry-run helper: make all pods of a deployment (un)healthy."""
        info = self.get_deployment(namespace, deployment)
        if info is None:
            return
        for i in range(info.replicas):
            self._pod_health[f"{deployment}-{info.revision}-{i}"] = healthy

    def previous_manifest(self, namespace: str, name: str) -> dict | None:
        """Most recent superseded manifest, or None."""
        hist = self.history.get(self._key(namespace, name))
        return copy.deepcopy(hist[-1]) if hist else None


class RealClusterClient(ClusterClient):
    """Wrapper over the official kubernetes Python client."""

    def __init__(self, kubeconfig: str = "") -> None:
        from kubernetes import client, config

        try:
            if kubeconfig:
                config.load_kube_config(config_file=kubeconfig)
            else:
                config.load_kube_config()
        except Exception:
            # Inside a cluster (the platform runs as a Pod), fall back
            # to in-cluster service-account credentials.
            config.load_incluster_config()
        self.apps = client.AppsV1Api()
        self.core = client.CoreV1Api()

    def ensure_namespace(self, namespace: str) -> None:
        from kubernetes import client as k8s_client
        from kubernetes.client.rest import ApiException

        body = k8s_client.V1Namespace(
            metadata=k8s_client.V1ObjectMeta(name=namespace)
        )
        try:
            self.core.create_namespace(body)
        except ApiException as exc:
            if exc.status != 409:  # already exists — nothing to do
                raise

    def apply_deployment(
        self, namespace: str, manifest: dict, revision: str | None = None
    ) -> DeploymentInfo:
        from kubernetes import client as k8s_client
        from kubernetes.client.rest import ApiException

        name = manifest["metadata"]["name"]
        # Stamp the revision as an annotation so _to_info reads back the
        # same revision the caller intended. Hashing the live object
        # would never match: the API server adds defaults (strategy,
        # revisionHistoryLimit, ...) that the desired manifest lacks,
        # so without the annotation the reconciler sees a "revision
        # change" on every tick and re-applies forever. revision_of
        # strips the annotation before hashing, so a manifest read back
        # from the cluster hashes to the same value it was stamped with.
        revision = revision or revision_of(manifest)
        annotated = copy.deepcopy(manifest)
        annotations = (annotated.get("metadata") or {}).setdefault("annotations", {})
        annotations["gitops/revision"] = revision
        body = k8s_client.V1Deployment(**_strip_unknown(annotated))
        try:
            resp = self.apps.create_namespaced_deployment(namespace, body)
        except ApiException as exc:
            if exc.status != 409:
                raise
            resp = self.apps.replace_namespaced_deployment(name, namespace, body)
        return self._to_info(resp)

    def apply_object(self, namespace: str, manifest: dict) -> None:
        kind = manifest.get("kind")
        if kind == "Service":
            from kubernetes import client as k8s_client
            from kubernetes.client.rest import ApiException

            name = manifest["metadata"]["name"]
            body = k8s_client.V1Service(**_strip_unknown(manifest))
            try:
                self.core.create_namespaced_service(namespace, body)
            except ApiException as exc:
                if exc.status != 409:
                    raise
                self.core.replace_namespaced_service(name, namespace, body)
        # Other kinds are intentionally not managed in v0.1.

    def get_deployment(self, namespace: str, name: str) -> DeploymentInfo | None:
        from kubernetes.client.rest import ApiException

        try:
            resp = self.apps.read_namespaced_deployment(name, namespace)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise
        return self._to_info(resp)

    def list_deployments(self, namespace: str) -> list[DeploymentInfo]:
        resp = self.apps.list_namespaced_deployment(namespace)
        return [self._to_info(d) for d in resp.items]

    def scale_deployment(self, namespace: str, name: str, replicas: int) -> DeploymentInfo:
        body = {"spec": {"replicas": replicas}}
        resp = self.apps.patch_namespaced_deployment_scale(name, namespace, body)
        return self._to_info(resp)

    def delete_deployment(self, namespace: str, name: str) -> None:
        self.apps.delete_namespaced_deployment(name, namespace)

    def list_pods(self, namespace: str, deployment: str) -> list[PodInfo]:
        resp = self.core.list_namespaced_pod(
            namespace, label_selector=f"app={deployment}"
        )
        pods = []
        for pod in resp.items:
            ready = all(
                (c.ready for c in (pod.status.container_statuses or []))
            ) and pod.status.phase == "Running"
            pods.append(
                PodInfo(
                    name=pod.metadata.name,
                    deployment=deployment,
                    namespace=namespace,
                    ready=ready,
                    phase=pod.status.phase or "Unknown",
                    probes_ok=ready,
                )
            )
        return pods

    @staticmethod
    def _to_info(dep) -> DeploymentInfo:
        spec = dep.spec
        containers = spec.template.spec.containers
        image = containers[0].image if containers else ""
        annotations = dep.metadata.annotations or {}
        revision = annotations.get("gitops/revision")
        if revision is None:
            # Deployment not created by this platform: fall back to a
            # hash of its (reduced) identity so it still gets a
            # revision — it will not match any desired revision, which
            # is correct: a foreign Deployment is a change to apply.
            revision = _reduced_revision(dep)
        return DeploymentInfo(
            name=dep.metadata.name,
            namespace=dep.metadata.namespace,
            image=image,
            replicas=spec.replicas or 0,
            ready_replicas=dep.status.ready_replicas or 0,
            available_replicas=dep.status.available_replicas or 0,
            revision=revision,
            manifest=_live_manifest(dep),
        )


def _live_manifest(dep) -> dict:
    """Full live Deployment as a plain dict, minus server-managed fields.

    Used as the rollback target: it must be a complete, valid manifest
    (template + containers), not the reduced identity the old code
    stored — rolling back to a manifest with no pod template fails API
    validation. ``status`` and the metadata the API server owns
    (resourceVersion, uid, timestamps, managedFields, generation) are
    stripped so the manifest can be re-applied cleanly.
    """
    from kubernetes.client import ApiClient

    raw = ApiClient().sanitize_for_serialization(dep)
    raw.pop("status", None)
    meta = raw.get("metadata") or {}
    for key in (
        "resourceVersion",
        "uid",
        "creationTimestamp",
        "managedFields",
        "generation",
    ):
        meta.pop(key, None)
    return raw


def _reduced_revision(dep) -> str:
    """Fallback revision for Deployments this platform did not create."""
    import hashlib
    import json

    spec = dep.spec
    manifest = {
        "metadata": {"name": dep.metadata.name, "namespace": dep.metadata.namespace},
        "spec": {"replicas": spec.replicas or 0},
    }
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()[:12]


def _strip_unknown(manifest: dict) -> dict:
    """Drop keys the generated client models do not accept at top level.

    The manifests carry ``apiVersion`` (camelCase), but the generated
    models take ``api_version`` — passing ``apiVersion`` raises
    ``TypeError: V1Service.__init__() got an unexpected keyword argument
    'apiVersion'`` and fails every reconcile tick. ``kind`` is a valid
    kwarg (same spelling), and the API server does not need apiVersion
    in the body of a namespaced create/replace call.
    """
    keep = {"kind", "metadata", "spec"}
    return {k: v for k, v in manifest.items() if k in keep}
