"""Shared Prometheus counters for the control plane and reconciler.

Kept in their own module so the reconciler can increment
``reconcile_runs`` on background ticks without a circular import:
control_plane imports the reconciler, so the reconciler cannot import
control_plane to reach the counters.
"""

from prometheus_client import Counter

reconcile_runs = Counter(
    "gitops_reconcile_runs_total", "Reconcile ticks run by this control plane"
)
api_requests = Counter(
    "gitops_api_requests_total", "Control-plane API requests", ["method", "endpoint"]
)
