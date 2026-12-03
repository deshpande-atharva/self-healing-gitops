"""Demo app deployed and healed by the GitOps platform.

A tiny FastAPI service with:
  GET  /            service info
  GET  /health      200 when healthy, 500 when failure mode is on
  GET  /metrics     Prometheus exposition (http_requests_total by status)
  POST /fail-on     inject failure: /health returns 500 and requests
                    start failing with 500s (drives the error rate up)
  POST /fail-off    clear failure mode
  GET  /work        a normal endpoint that returns 200 (or 500 in failure mode)

Failure injection is how a rollback is demonstrated: flip /fail-on on
the canary (or on the live deployment), watch the error rate cross the
threshold, and watch the platform roll back automatically.
"""

from __future__ import annotations

import threading

from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, Counter, generate_latest

app = FastAPI(title="GitOps Demo App", version="0.1.0")

_failure = threading.Event()

http_requests_total = Counter(
    "http_requests_total",
    "Total HTTP requests handled by the demo app",
    ["deployment", "status"],
)

DEPLOYMENT = "demo-app"


@app.get("/")
def root():
    http_requests_total.labels(deployment=DEPLOYMENT, status="200").inc()
    return {"service": "gitops-demo-app", "failing": _failure.is_set()}


@app.get("/health")
def health():
    if _failure.is_set():
        http_requests_total.labels(deployment=DEPLOYMENT, status="500").inc()
        return Response(content='{"status":"failing"}', status_code=500,
                        media_type="application/json")
    http_requests_total.labels(deployment=DEPLOYMENT, status="200").inc()
    return {"status": "ok"}


@app.get("/work")
def work():
    if _failure.is_set():
        http_requests_total.labels(deployment=DEPLOYMENT, status="500").inc()
        return Response(content='{"error":"injected failure"}', status_code=500,
                        media_type="application/json")
    http_requests_total.labels(deployment=DEPLOYMENT, status="200").inc()
    return {"result": "done"}


@app.post("/fail-on")
def fail_on():
    _failure.set()
    return {"failing": True}


@app.post("/fail-off")
def fail_off():
    _failure.clear()
    return {"failing": False}


@app.get("/metrics")
def metrics():
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)
