# Self-Healing GitOps Deployment Platform

A control plane + reconciler that deploys services from a Git repo of
manifests, watches their health, runs canary deploys, and **auto-rolls
back** when a deploy goes bad — without a human in the loop.

## Problem

Deploying services by hand is slow and fragile: a bad image goes out,
error rates spike, and someone has to notice, find the last good
revision, and roll it back. This platform closes that loop: desired
state lives in Git, a reconciler applies it to Kubernetes, health
checks (probes + error rates) watch every deployment, and failures
trigger an automatic rollback to the last healthy revision.

## Architecture

```
Git repo of manifests (desired-state/)
        │  clone/pull (GITOPS_GIT_URL) or local dir
        ▼
┌─────────────────────────────────────────────────┐
│ Reconciler (src/gitops/reconciler.py)           │
│  • diff desired vs actual revision hashes       │
│  • apply new manifests via kubernetes client    │
│  • start canaries, evaluate, promote/rollback   │
│  • health-check steady state, auto-rollback     │
└──────┬───────────────────────────────┬──────────┘
       │                               │
       ▼                               ▼
 Kubernetes cluster            Control plane (FastAPI)
 (Deployments, Services,          • GET  /api/deployments
  readiness/liveness probes)     • GET  /api/rollouts, /api/alerts
                                 • POST /api/deploy, /api/rollback
                                 • GET  / (status page), /metrics
       │
       ▼
 Prometheus (error-rate queries) + Grafana dashboard
       │
       ▼
 Webhook notifier (POSTs alert JSON on every alert)
```

## How the reconcile loop works

Every `GITOPS_RECONCILE_INTERVAL_SECONDS` (default 30s) the reconciler:

1. **Syncs desired state** — reads the local `desired-state/` directory,
   or clones/pulls the remote Git repo set by `GITOPS_GIT_URL`
   (`GITOPS_GIT_BRANCH`, default `main`) into `GITOPS_GIT_WORKDIR` and
   reads manifests from there.
2. **Diffs by revision** — each Deployment manifest is hashed (SHA-256,
   first 12 hex chars). If the cluster runs a different revision, the
   new manifest is applied and a rollout is recorded. Unchanged
   revisions are a no-op.
3. **Canaries** — a manifest labelled `gitops/canary: "true"` with the
   annotation `gitops/stable-deployment: <name>` does **not** replace
   the stable Deployment. Instead the canary engine creates a second
   Deployment, `<name>-canary`, and both are selected by the **same
   Service** (label `app=<name>`). Traffic splits by replica count:
   with 4 total replicas, a canary at 1 replica gets ~25% of requests.
   The engine steps through 25% → 50% → 100% of replicas, observing
   the canary's error rate at each step (`GITOPS_CANARY_STEP_INTERVAL_SECONDS`,
   default 60s). Healthy at 100% → **promote** (stable takes the
   canary image, canary scales to 0). Error rate above
   `GITOPS_MAX_ERROR_RATE` (default 0.05) or failing probes at any
   step → **rollback** (canary scales to 0, stable untouched). No
   service mesh is used or claimed.
4. **Health checks** — two signals per deployment: **probe health**
   (all pods Ready, i.e. readiness/liveness probes passing) and
   **error-rate health** (5xx rate from Prometheus
   `http_requests_total`, or — when no Prometheus URL is configured —
   by polling the workload's own `/metrics` endpoint and computing the
   error rate from counter deltas). After
   `GITOPS_MAX_CONSECUTIVE_FAILURES` (default 2) consecutive failures,
   the reconciler **auto-rolls back** to the last healthy revision and
   raises a CRITICAL alert.
5. **Alerting** — every rollback, failed health check, and reconcile
   error creates an alert (visible at `/api/alerts` and on the status
   page) and, when `GITOPS_ALERT_WEBHOOK_URL` is set, POSTs a JSON
   payload to that webhook.

## What is verified, and what is not

**Verified in this environment (Dec 3, 2026):**

- **46/46 pytest tests pass** (`pytest -q`, ~2s) — reconciler logic
  against a fake Kubernetes client, canary promote/rollback decisions
  on error-rate thresholds, rollback triggers, webhook notifier POSTs
  (mock transport), health checks (probes, Prometheus query, /metrics
  fallback), control-plane API, Git sync against a local repo, demo-app
  endpoints.
- **Helm charts render and lint** — `helm lint` passes for both charts
  (helm v3.18.4); `helm template` renders 6 objects for
  `gitops-platform` and 3 for `demo-app` (stable + canary Deployments
  + Service).
- **All YAML manifests parse** (non-chart YAML validated with PyYAML;
  chart templates validated by `helm template`).
- **Demo app runs locally** (uvicorn): `/health` 200 → `POST /fail-on`
  → `/health` 500, `/metrics` shows `http_requests_total` counters
  (200: 2, 500: 1) → `POST /fail-off` → `/health` 200 again.
- **Control plane runs locally** (uvicorn, dry-run/fake-cluster mode):
  `/health` returns `{"status":"ok","dry_run":true}`; `POST
  /api/deploy` reconciled the repo's `desired-state/` and reported 1
  deployment (`demo-app`, image `ghcr.io/deshpande-atharva/gitops-demo-app:v1`,
  revision `6b6fa98c6368`, healthy); status page and `/metrics`
  (`gitops_reconcile_runs_total`, `gitops_api_requests_total`) verified.

**NOT verified here — pending on the user's machine:**
this VM has no Docker daemon, so **no live in-cluster deployment has
been run**. The kind cluster, Prometheus/Grafana install, platform
deploy, demo deploy, failure injection, and rollback observation are
all documented step-by-step in `docs/runbook.md` and must be run on a
machine with Docker Desktop. Nothing in this README claims a live
cluster deployment.

## Quick start (local, dry-run — no cluster needed)

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
PYTHONPATH=src .venv/bin/python -m gitops.main   # control plane on :8080
curl -s localhost:8080/health
curl -s -X POST localhost:8080/api/deploy -H 'Content-Type: application/json' -d '{}'
curl -s localhost:8080/api/deployments
```

Run the demo app locally:

```bash
.venv/bin/uvicorn app:app --app-dir demo-app --port 8001
curl -s localhost:8001/health
curl -s -X POST localhost:8001/fail-on   # inject failure
curl -s localhost:8001/metrics | grep http_requests_total
curl -s -X POST localhost:8001/fail-off  # clear it
```

Run the tests:

```bash
PYTHONPATH=src:demo-app .venv/bin/python -m pytest -q
```

## Full in-cluster run

See [`docs/runbook.md`](docs/runbook.md) for the exact commands:
kind cluster creation, Prometheus/Grafana install, platform deploy,
demo deploy, failure injection, and rollback observation.

## Configuration

| Env var | Default | Meaning |
|---|---|---|
| `GITOPS_DESIRED_STATE_DIR` | `desired-state` | Local manifests directory |
| `GITOPS_GIT_URL` | _(empty)_ | Remote Git repo of manifests (when set, used instead of the local dir) |
| `GITOPS_GIT_BRANCH` | `main` | Branch to sync |
| `GITOPS_GIT_WORKDIR` | `.gitops-state` | Clone location for the remote repo |
| `GITOPS_NAMESPACE` | `demo` | Namespace the reconciler manages |
| `GITOPS_DRY_RUN` | `1` | `1` = fake in-memory cluster; `0` = real cluster via kubeconfig |
| `GITOPS_RECONCILE_INTERVAL_SECONDS` | `30` | Reconcile tick cadence |
| `GITOPS_MAX_ERROR_RATE` | `0.05` | Error-rate threshold for rollback |
| `GITOPS_MAX_CONSECUTIVE_FAILURES` | `2` | Failed health checks before auto-rollback |
| `GITOPS_CANARY_STEP_INTERVAL_SECONDS` | `60` | Observation window per canary step |
| `GITOPS_PROMETHEUS_URL` | _(empty)_ | Prometheus base URL; empty = poll `/metrics` directly |
| `GITOPS_ALERT_WEBHOOK_URL` | _(empty)_ | Webhook URL for alert POSTs |
| `GITOPS_PORT` | `8080` | Control-plane HTTP port |

## Repo layout

```
src/gitops/          control plane, reconciler, canary, health, notifier, git source
demo-app/            demo FastAPI service with /health, /metrics, /fail-on
desired-state/       example manifests the reconciler reads (demo-app stable + canary)
charts/              Helm charts: gitops-platform, demo-app
kind/                kind cluster config
monitoring/          Grafana dashboard JSON (importable), Prometheus values
docs/runbook.md      exact user-side runbook
tests/               46 pytest tests
.github/workflows/ci.yml   fast unit tests only
```

## Honest limits

- In-cluster deployment is **not** verified (no Docker in this VM);
  see the runbook for the user-side verification step.
- The canary traffic split is replica-proportional through one
  Service, not weighted routing — there is no service mesh, and the
  split is approximate (Kubernetes distributes Service traffic across
  Ready pods, not by exact weights).
- The `/metrics` error-rate fallback needs request traffic in the
  sampling window; with zero traffic it reports "no data" (not 0%).
- State (deployments, rollouts, alerts) is in-memory; restarting the
  control plane clears it. Git remains the source of truth for desired
  state, the cluster for actual state.
