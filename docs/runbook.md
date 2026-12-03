# Runbook — in-cluster verification on your machine

Run these on **your own machine** (macOS/Windows with Docker Desktop
29.10.1). The build VM has no Docker daemon, so none of this was run
there — this runbook is the verification step. Every command below was
written against the files in this repo; expected outputs are noted
where they matter.

## 0. Prerequisites

- Docker Desktop running (`docker info` works)
- `kind` installed (`brew install kind` on macOS, or download the
  release binary)
- `helm` installed (`brew install helm`, or the GitHub release tarball)
- `kubectl` installed

## 1. Create the kind cluster

```bash
kind create cluster --config kind/cluster.yaml
kubectl cluster-info --context kind-gitops-demo
kubectl get nodes
```

Expected: 1 control-plane + 2 worker nodes, all `Ready`. The cluster
maps host port 8080 to the control-plane Service NodePort (30080);
Grafana and Prometheus are reached by `kubectl port-forward` (steps 3, 6).

## 2. Build and load the images

```bash
docker build -t gitops-platform:0.1.3 .
docker build -t gitops-demo-app:v1 demo-app/
docker build -t gitops-demo-app:v2 demo-app/
```

The chart and the desired-state manifests reference the `ghcr.io`
image names, and those images are not published to GHCR — so retag
your local builds to the names the manifests expect, then load those
into kind (`pullPolicy` is `IfNotPresent`, so kind uses the loaded
copies and never tries to download them):

```bash
docker tag gitops-platform:0.1.3 ghcr.io/deshpande-atharva/self-healing-gitops:0.1.3
docker tag gitops-demo-app:v1 ghcr.io/deshpande-atharva/gitops-demo-app:v1
docker tag gitops-demo-app:v2 ghcr.io/deshpande-atharva/gitops-demo-app:v2
kind load docker-image ghcr.io/deshpande-atharva/self-healing-gitops:0.1.3 --name gitops-demo
kind load docker-image ghcr.io/deshpande-atharva/gitops-demo-app:v1 --name gitops-demo
kind load docker-image ghcr.io/deshpande-atharva/gitops-demo-app:v2 --name gitops-demo
```

Note: `v1` and `v2` are the same image here (the demo app has one
build); the canary difference is the image tag the reconciler promotes
between. To make the canary visibly different, edit
`demo-app/app.py` (e.g. bump the version string) before the `v2` build.

## 3. Install Prometheus + Grafana

```bash
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update
helm install prometheus prometheus-community/kube-prometheus-stack \
  --namespace monitoring --create-namespace \
  -f monitoring/prometheus-values.yaml
kubectl -n monitoring get pods -w   # wait until all Running
```

Create the dashboard ConfigMap and confirm Grafana picks it up:

```bash
kubectl -n monitoring create configmap gitops-dashboard \
  --from-file=monitoring/grafana-dashboard.json \
  --dry-run=client -o yaml | kubectl apply -f -
# The Grafana sidecar only loads ConfigMaps labeled grafana_dashboard=1
# (see monitoring/prometheus-values.yaml) — without this label the
# dashboard never appears in the UI:
kubectl -n monitoring label configmap gitops-dashboard grafana_dashboard="1" --overwrite
```

## 4. Deploy the platform

```bash
helm install gitops-platform charts/gitops-platform \
  --namespace gitops --create-namespace
kubectl -n gitops get pods -w   # wait for Running
curl -s localhost:8080/health
```

Expected: `{"status":"ok","dry_run":false}`. Open the status page at
<http://localhost:8080/>.

## 5. Deploy the demo app

The platform's reconciler reads `desired-state/` (baked into the
platform image) on its first tick, so the demo app deploys itself
within ~30s. Confirm:

```bash
kubectl -n demo get deployments
kubectl -n demo get pods
curl -s localhost:8080/api/deployments
```

Expected: `demo-app` 4/4 Ready, `demo-app-canary` 0 replicas.

## 6. Generate traffic and watch the dashboard

```bash
kubectl -n demo port-forward svc/demo-app 8001:80 &
for i in $(seq 1 50); do curl -s http://localhost:8001/work > /dev/null; done
```

Open Grafana (port-forward; user `admin`, password `gitops-demo`):

```bash
kubectl -n monitoring port-forward svc/prometheus-grafana 3000:80 &
```

Then open <http://localhost:3000/>, Dashboards →
"GitOps Platform — Deploy Status, Rollouts & Alerts". You should see
4 ready replicas and a ~0% error rate. Prometheus is at
<http://localhost:9090/> via
`kubectl -n monitoring port-forward svc/prometheus-kube-prometheus-prometheus 9090:9090`.

## 7. Demonstrate the auto-rollback

Inject failure into the live deployment:

```bash
curl -s -X POST http://localhost:8001/fail-on
for i in $(seq 1 100); do curl -s http://localhost:8001/work > /dev/null; done
```

Then watch the platform react (two consecutive failed health checks,
30s apart by default):

```bash
curl -s localhost:8080/api/alerts
curl -s localhost:8080/api/rollouts
kubectl -n demo get deployments
```

Expected: a CRITICAL alert ("rolled back demo-app…"), a `rollback`
rollout record, and the deployment back on its previous revision —
and it STAYS there (the rollback pins the failing revision, so the
reconciler does not re-apply it on the next tick). Clear the failure
afterwards:

```bash
curl -s -X POST http://localhost:8001/fail-off
```

Note: a rollback needs a previous revision in the platform's state
history — i.e. a real deploy or revision change must have happened
since the platform (re)started. On a fresh start, run step 8's canary
first (the promotion records the previous revision), or change the
stable image once, before the fail test.

## 8. Demonstrate a canary

The canary image is already `gitops-demo-app:v2` in
`desired-state/demo-app.yaml` (the stable is `v1`), so on the next
reconcile tick the platform starts a canary automatically — no edit
needed. Trigger a tick now and watch it:

```bash
curl -s -X POST localhost:8080/api/deploy -H 'Content-Type: application/json' -d '{}'
kubectl -n demo get deployments -w
```

Expected: canary scales 1 → 2 → 4 replicas while stable shrinks,
then promotes (stable takes the `v2` image, canary scales to 0). To
see a canary rollback instead, run `POST /fail-on` against a canary
pod while the canary is in flight — the error rate crosses 5% and the
canary scales to 0 with stable untouched.

After the promotion, the stable is `v2` in the cluster but the
desired-state file still says `v1`. That is the GitOps merge step:
update the stable image to `v2` in `desired-state/demo-app.yaml`,
rebuild the platform image with the updated `desired-state/` and
`helm upgrade` (same tag — delete the platform pod so it picks up the
rebuilt image: `kubectl -n gitops delete pod -l app.kubernetes.io/name=gitops-platform`).
Until the merge, the promotion is pinned: the reconciler will not
revert it to `v1`, and no new canary starts. To run a fresh canary
later, change the canary image to a new tag (e.g. `v3`).

## 9. Manual rollback via the API

```bash
curl -s -X POST localhost:8080/api/rollback \
  -H 'Content-Type: application/json' \
  -d '{"namespace":"demo","name":"demo-app","reason":"manual rollback test"}'
```

## 10. Tear down

```bash
kind delete cluster --name gitops-demo
```

## Troubleshooting

- **Control plane reports `dry_run: true` in-cluster**: the chart sets
  `GITOPS_DRY_RUN: "0"` via ConfigMap; check `kubectl -n gitops get
  configmap` and the pod logs.
- **Reconciler can't reach the API server**: check the ServiceAccount
  and ClusterRoleBinding (`kubectl -n gitops get sa,clusterrolebinding`).
- **No metrics in Grafana**: confirm the Prometheus scrape targets are
  up at <http://localhost:9090/targets> (port-forward the Prometheus
  service first: `kubectl -n monitoring port-forward svc/prometheus-kube-prometheus-prometheus 9090:9090`).
- **Error rate stays "no data"**: the `/metrics` fallback needs real
  request traffic in the window — run the traffic loop in step 6.
- **Platform pod stuck in `ImagePullBackOff` / `ErrImagePull`**: the
  image name does not match what is loaded. The chart and manifests
  reference the `ghcr.io` names — make sure you ran the retag + load
  commands in step 2 (the local `gitops-platform` / `gitops-demo-app`
  tags alone are not enough).
- **Reconcile ticks fail with
  `V1Service.__init__() got an unexpected keyword argument
  'apiVersion'`**: fixed in image 0.1.1 — the manifest helper was
  passing the camelCase `apiVersion` key to the generated client
  models, which only accept `api_version`. Pull the latest image and
  rebuild/reload if you see this on an older tag.
- **Reconcile ticks fail with `namespaces "demo" not found`**: fixed
  in image 0.1.2 — the reconciler now creates each target namespace
  itself before applying manifests. On 0.1.1 or older, create it
  manually once: `kubectl create namespace demo`.
- **Grafana "Reconcile runs" panel stays at 0 / "No data"**: fixed in
  image 0.1.2 — the counter is now incremented on every reconcile
  tick (background and manual), not only on manual `POST /api/deploy`.
- **A `deploy` rollout is recorded on every tick / the canary warning
  repeats every 30s**: fixed in image 0.1.3 — the revision read back
  from the cluster never matched the desired one (the live object was
  hashed from a stripped-down manifest), and the canary check looked
  up the canary's own name instead of the stable deployment. The
  platform now stamps the revision as an annotation, stores the full
  live manifest for rollbacks, and compares the canary image against
  the stable deployment.
- **A rollback is undone on the next tick / a canary re-starts right
  after promoting**: fixed in image 0.1.3 — the reconciler now pins
  the superseded desired revision after a rollback or a promotion, so
  it does not re-apply it. The pin clears when the desired state is
  updated to the pinned-out version (step 8's merge step).
