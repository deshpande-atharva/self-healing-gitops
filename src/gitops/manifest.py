"""Desired-state manifests: parsing and revision hashing.

Desired state is a directory of YAML files (one Kubernetes object per
document, `---`-separated multi-doc files supported). The reconciler
only manages `apps/v1 Deployment` objects in this version; Services and
other kinds are applied as-is through the same client but are not
health-checked or rolled back by the reconciler.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from dataclasses import dataclass

import yaml


@dataclass
class DesiredDeployment:
    """A Deployment as declared in the desired-state repo."""

    name: str
    namespace: str
    image: str
    replicas: int
    # The full parsed Deployment manifest, kept so the k8s client can
    # apply it verbatim.
    manifest: dict
    # True when this Deployment is the canary half of a canary pair
    # (labelled `gitops/canary: "true"` in the manifest).
    is_canary: bool = False
    # Name of the stable Deployment this canary belongs to, from the
    # `gitops/stable-deployment` annotation.
    stable_name: str = ""

    @property
    def revision(self) -> str:
        """Short content hash of the manifest — the revision identity."""
        return revision_of(self.manifest)


def revision_of(manifest: dict) -> str:
    """Short content hash of a manifest — the revision identity.

    Shared by DesiredDeployment.revision and the cluster client, which
    stamps it as an annotation so the revision read back from the
    cluster matches the desired one. The ``gitops/revision`` annotation
    itself is stripped before hashing: a manifest read back from the
    cluster carries the annotation, and hashing it would produce a
    different value than the desired revision.
    """
    stripped = copy.deepcopy(manifest)
    annotations = (stripped.get("metadata") or {}).get("annotations") or {}
    annotations.pop("gitops/revision", None)
    blob = json.dumps(stripped, sort_keys=True).encode()
    return hashlib.sha256(blob).hexdigest()[:12]


def load_desired_state(directory: str) -> tuple[list[DesiredDeployment], list[dict]]:
    """Load all manifests under ``directory``.

    Returns (deployments, other_objects). Raises FileNotFoundError when
    the directory does not exist and ValueError on malformed YAML.
    """
    deployments: list[DesiredDeployment] = []
    others: list[dict] = []
    if not os.path.isdir(directory):
        raise FileNotFoundError(f"desired-state directory not found: {directory}")

    for root, _dirs, files in os.walk(directory):
        for fname in sorted(files):
            if not (fname.endswith(".yaml") or fname.endswith(".yml")):
                continue
            path = os.path.join(root, fname)
            with open(path, encoding="utf-8") as fh:
                docs = list(yaml.safe_load_all(fh))
            for doc in docs:
                if not isinstance(doc, dict):
                    continue
                kind = doc.get("kind")
                if kind == "Deployment":
                    deployments.append(_parse_deployment(doc, path))
                else:
                    others.append(doc)
    return deployments, others


def _parse_deployment(doc: dict, path: str) -> DesiredDeployment:
    meta = doc.get("metadata") or {}
    spec = doc.get("spec") or {}
    template = spec.get("template") or {}
    pod_spec = template.get("spec") or {}
    containers = pod_spec.get("containers") or []
    if not containers:
        raise ValueError(f"{path}: Deployment {meta.get('name')} has no containers")
    labels = meta.get("labels") or {}
    annotations = meta.get("annotations") or {}
    return DesiredDeployment(
        name=meta.get("name", ""),
        namespace=meta.get("namespace", "default"),
        image=containers[0].get("image", ""),
        replicas=int(spec.get("replicas", 1)),
        manifest=doc,
        is_canary=labels.get("gitops/canary") == "true",
        stable_name=annotations.get("gitops/stable-deployment", ""),
    )
