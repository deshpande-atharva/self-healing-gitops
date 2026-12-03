"""Self-healing GitOps deployment platform.

Control plane (FastAPI) + reconciler that reads desired state from a Git
repo of manifests, applies it to Kubernetes, watches health (k8s probes
and Prometheus error-rate checks), auto-rolls back on failure, and runs
canary deploys as two Deployments (stable + canary) with replica-based
traffic shifting.
"""

__version__ = "0.1.0"
