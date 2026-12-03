"""Control plane: FastAPI service exposing deploy status, rollouts,
alerts, and deploy/rollback commands, plus a small HTML status page.

Endpoints:
  GET  /                  status page (HTML)
  GET  /health            liveness probe for the control plane itself
  GET  /metrics           Prometheus exposition (request counts, reconcile runs)
  GET  /api/deployments   list deployments with health + revision
  GET  /api/deployments/{namespace}/{name}
  GET  /api/rollouts      rollout history (newest first)
  GET  /api/alerts        alerts (newest first)
  GET  /api/events        recent reconcile events
  POST /api/deploy        trigger a reconcile tick now
  POST /api/rollback      roll back a deployment to its last healthy revision
"""

from __future__ import annotations

import time

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, Counter, generate_latest
from pydantic import BaseModel

from .config import Settings
from .reconciler import Reconciler, build_reconciler
from .state import State

reconcile_runs = Counter(
    "gitops_reconcile_runs_total", "Reconcile ticks run by this control plane"
)
api_requests = Counter(
    "gitops_api_requests_total", "Control-plane API requests", ["method", "endpoint"]
)


class RollbackRequest(BaseModel):
    namespace: str
    name: str
    reason: str = "manual rollback via API"


class DeployRequest(BaseModel):
    reason: str = "manual deploy trigger via API"


def create_app(settings: Settings | None = None, reconciler: Reconciler | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    if reconciler is None:
        state = State()
        reconciler = build_reconciler(settings, state)
    else:
        state = reconciler.state

    app = FastAPI(
        title="Self-Healing GitOps Control Plane",
        description="Deploy status, rollouts, alerts, and deploy/rollback commands.",
        version="0.1.0",
    )
    app.state.settings = settings
    app.state.reconciler = reconciler
    app.state.state = state

    @app.get("/health")
    def health():
        api_requests.labels(method="GET", endpoint="/health").inc()
        return {"status": "ok", "dry_run": settings.dry_run}

    @app.get("/metrics")
    def metrics():
        return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)

    @app.get("/", response_class=HTMLResponse)
    def status_page():
        api_requests.labels(method="GET", endpoint="/").inc()
        return _render_status_page(state, settings)

    @app.get("/api/deployments")
    def list_deployments():
        api_requests.labels(method="GET", endpoint="/api/deployments").inc()
        return [vars(d) for d in state.list_deployments()]

    @app.get("/api/deployments/{namespace}/{name}")
    def get_deployment(namespace: str, name: str):
        api_requests.labels(method="GET", endpoint="/api/deployments/{name}").inc()
        rec = state.get_deployment(namespace, name)
        if rec is None:
            raise HTTPException(status_code=404, detail="deployment not found")
        return vars(rec)

    @app.get("/api/rollouts")
    def list_rollouts():
        api_requests.labels(method="GET", endpoint="/api/rollouts").inc()
        return [vars(r) for r in reversed(state.rollouts)]

    @app.get("/api/alerts")
    def list_alerts():
        api_requests.labels(method="GET", endpoint="/api/alerts").inc()
        return [vars(a) for a in reversed(state.alerts)]

    @app.get("/api/events")
    def list_events():
        api_requests.labels(method="GET", endpoint="/api/events").inc()
        return [vars(e) for e in reversed(state.events[-100:])]

    @app.post("/api/deploy")
    def trigger_deploy(_req: DeployRequest):
        api_requests.labels(method="POST", endpoint="/api/deploy").inc()
        reconcile_runs.inc()
        reconciler.reconcile_once()
        return {
            "status": "reconciled",
            "reconcile_runs": state.reconcile_runs,
            "deployments": len(state.deployments),
        }

    @app.post("/api/rollback")
    def trigger_rollback(req: RollbackRequest):
        api_requests.labels(method="POST", endpoint="/api/rollback").inc()
        ok = reconciler.rollback(req.namespace, req.name, req.reason)
        if not ok:
            raise HTTPException(
                status_code=409,
                detail=f"no previous healthy revision for {req.namespace}/{req.name}",
            )
        return {"status": "rolled_back", "deployment": f"{req.namespace}/{req.name}"}

    return app


def _render_status_page(state: State, settings: Settings) -> str:
    rows = ""
    for d in state.list_deployments():
        badge = "healthy" if d.healthy else "UNHEALTHY"
        rows += (
            f"<tr><td>{d.namespace}/{d.name}</td><td>{d.image}</td>"
            f"<td>{d.replicas}/{d.desired_replicas}</td><td>{d.revision}</td>"
            f"<td>{badge}</td><td>{d.error_rate if d.error_rate is not None else '-'}</td></tr>"
        )
    alerts = "".join(
        f"<li>[{a.severity.value}] {a.deployment}: {a.message}</li>"
        for a in reversed(state.alerts[-10:])
    )
    rollouts = "".join(
        f"<li>{r.deployment}: {r.kind} {r.from_revision} -&gt; {r.to_revision} "
        f"({r.status.value}) {r.reason}</li>"
        for r in reversed(state.rollouts[-10:])
    )
    last = (
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(state.last_reconcile_at))
        if state.last_reconcile_at
        else "never"
    )
    return f"""<!DOCTYPE html>
<html><head><title>GitOps Control Plane</title>
<style>body{{font-family:system-ui,sans-serif;margin:2em}}table{{border-collapse:collapse}}td,th{{border:1px solid #ccc;padding:6px 10px}}</style>
</head><body>
<h1>Self-Healing GitOps — Control Plane</h1>
<p>Mode: {'<b>dry-run (fake cluster)</b>' if settings.dry_run else '<b>live cluster</b>'} |
Namespace: {settings.namespace} | Reconcile runs: {state.reconcile_runs} |
Last reconcile: {last} | Desired state: {settings.desired_state_dir or settings.git_url}</p>
<h2>Deployments</h2>
<table><tr><th>Deployment</th><th>Image</th><th>Replicas</th><th>Revision</th><th>Health</th><th>Error rate</th></tr>
{rows or '<tr><td colspan="6">no deployments yet — trigger a reconcile</td></tr>'}</table>
<h2>Recent rollouts</h2><ul>{rollouts or '<li>none yet</li>'}</ul>
<h2>Recent alerts</h2><ul>{alerts or '<li>none</li>'}</ul>
<p><a href="/api/deployments">deployments JSON</a> · <a href="/api/rollouts">rollouts JSON</a> ·
<a href="/api/alerts">alerts JSON</a> · <a href="/metrics">metrics</a></p>
</body></html>"""


app = create_app()
