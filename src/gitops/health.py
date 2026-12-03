"""Health checking: k8s probes + metrics-based error-rate checks.

Two independent signals, evaluated in order:

1. **Probe health** — from the cluster: a deployment is probe-healthy
   when it has at least one pod and every pod is Ready (readiness and
   liveness probe results are what make a pod Ready in Kubernetes).
2. **Error-rate health** — from metrics. Preferred source is a
   Prometheus server (``GITOPS_PROMETHEUS_URL``): the query is the 5xx
   rate over the total request rate for the deployment's pods over the
   last 5 minutes. Fallback, when no Prometheus URL is configured, is
   polling the workload's own ``/metrics`` endpoint and computing the
   error rate from ``http_requests_total`` counter deltas between two
   scrapes. The demo app exposes exactly those counters, so the
   fallback works end-to-end without a Prometheus install.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

import httpx

from .config import Settings
from .k8s_client import ClusterClient

PROM_ERROR_RATE_QUERY = (
    'sum(rate(http_requests_total{{deployment="{deployment}",status=~"5.."}}[5m]))'
    " / "
    'sum(rate(http_requests_total{{deployment="{deployment}"}}[5m]))'
)

_COUNTER_RE = re.compile(
    r'^http_requests_total\{[^}]*status="(?P<status>\d+)"[^}]*\}\s+(?P<value>[0-9.e+]+)$',
    re.MULTILINE,
)


@dataclass
class HealthResult:
    deployment: str
    probe_healthy: bool
    error_rate: float | None
    metrics_healthy: bool
    reason: str

    @property
    def healthy(self) -> bool:
        return self.probe_healthy and self.metrics_healthy


def check_probe_health(client: ClusterClient, namespace: str, deployment: str) -> tuple[bool, str]:
    """True when the deployment has >=1 pod and all pods are Ready."""
    pods = client.list_pods(namespace, deployment)
    if not pods:
        return False, "no pods found"
    not_ready = [p.name for p in pods if not p.ready or not p.probes_ok]
    if not_ready:
        return False, f"{len(not_ready)}/{len(pods)} pods not ready: {', '.join(not_ready)}"
    return True, f"{len(pods)}/{len(pods)} pods ready"


def query_prometheus_error_rate(
    prometheus_url: str, deployment: str, http_client: httpx.Client | None = None
) -> float | None:
    """Error rate (0.0-1.0) from Prometheus, or None when unavailable."""
    query = PROM_ERROR_RATE_QUERY.format(deployment=deployment)
    own_client = http_client is None
    client = http_client or httpx.Client(timeout=10.0, trust_env=False)
    try:
        resp = client.get(
            f"{prometheus_url.rstrip('/')}/api/v1/query", params={"query": query}
        )
        resp.raise_for_status()
        data = resp.json()
        results = data.get("data", {}).get("result", [])
        if not results:
            return None
        value = results[0].get("value", [None, None])[1]
        return float(value) if value not in (None, "NaN", "+Inf") else None
    except Exception:
        return None
    finally:
        if own_client:
            client.close()


def scrape_metrics_error_rate(
    metrics_url: str,
    http_client: httpx.Client | None = None,
    interval_seconds: float = 5.0,
) -> float | None:
    """Error rate from two scrapes of a /metrics endpoint.

    Parses ``http_requests_total{status="..."}`` counters, waits
    ``interval_seconds``, scrapes again, and computes
    5xx-delta / total-delta. Returns None when there is no traffic in
    the window (no requests observed) or the endpoint is unreachable.
    """
    own_client = http_client is None
    client = http_client or httpx.Client(timeout=10.0, trust_env=False)
    try:
        first = _scrape_counters(client, metrics_url)
        if first is None:
            return None
        time.sleep(interval_seconds)
        second = _scrape_counters(client, metrics_url)
        if second is None:
            return None
        total_delta = sum(second.values()) - sum(first.values())
        if total_delta <= 0:
            return None
        err_delta = sum(
            v2 - first.get(k, 0.0)
            for k, v2 in second.items()
            if k.startswith("5")
        )
        return max(0.0, min(1.0, err_delta / total_delta))
    except Exception:
        return None
    finally:
        if own_client:
            client.close()


def _scrape_counters(client: httpx.Client, url: str) -> dict[str, float] | None:
    try:
        resp = client.get(url)
        resp.raise_for_status()
    except Exception:
        return None
    counters: dict[str, float] = {}
    for match in _COUNTER_RE.finditer(resp.text):
        counters[match.group("status")] = float(match.group("value"))
    return counters or None


class HealthChecker:
    """Evaluates both health signals for a deployment."""

    def __init__(
        self,
        settings: Settings,
        client: ClusterClient,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.settings = settings
        self.cluster = client
        self.http = http_client or httpx.Client(timeout=10.0, trust_env=False)

    def check(
        self,
        namespace: str,
        deployment: str,
        metrics_url: str | None = None,
    ) -> HealthResult:
        probe_ok, probe_reason = check_probe_health(self.cluster, namespace, deployment)
        error_rate: float | None = None
        if self.settings.prometheus_url:
            error_rate = query_prometheus_error_rate(
                self.settings.prometheus_url, deployment, self.http
            )
        elif metrics_url:
            error_rate = scrape_metrics_error_rate(metrics_url, self.http)
        metrics_ok = True
        metrics_reason = "no metrics source configured"
        if error_rate is not None:
            metrics_ok = error_rate <= self.settings.max_error_rate
            metrics_reason = f"error_rate={error_rate:.3f} (max {self.settings.max_error_rate})"
        reason = f"probes: {probe_reason}; metrics: {metrics_reason}"
        return HealthResult(
            deployment=deployment,
            probe_healthy=probe_ok,
            error_rate=error_rate,
            metrics_healthy=metrics_ok,
            reason=reason,
        )
