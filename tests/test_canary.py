"""Tests for canary decisions and the canary engine (fake client)."""

from gitops.canary import CanaryDecision, CanaryEngine
from gitops.config import Settings
from gitops.health import HealthChecker
from gitops.k8s_client import FakeClusterClient
from gitops.state import State


def _settings(**overrides):
    s = Settings(dry_run=True, max_error_rate=0.05, canary_step_interval_seconds=0)
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


def _engine(settings, client):
    state = State()
    return CanaryEngine(settings, client, HealthChecker(settings, client), state)


def _manifest(name, image, replicas=4):
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": "demo", "labels": {}},
        "spec": {
            "replicas": replicas,
            "template": {"spec": {"containers": [{"image": image}]}},
        },
    }


# -- pure decision function ------------------------------------------
def test_decide_rollback_on_high_error_rate():
    e = _engine(_settings(), FakeClusterClient())
    assert e.decide(0.20, True, 0, 60.0) == CanaryDecision.ROLLBACK


def test_decide_rollback_on_failed_probes():
    e = _engine(_settings(), FakeClusterClient())
    assert e.decide(0.0, False, 0, 60.0) == CanaryDecision.ROLLBACK


def test_decide_hold_inside_observation_window():
    e = _engine(_settings(canary_step_interval_seconds=60), FakeClusterClient())
    assert e.decide(0.01, True, 0, 10.0) == CanaryDecision.HOLD


def test_decide_advance_after_window():
    e = _engine(_settings(), FakeClusterClient())
    assert e.decide(0.01, True, 0, 60.0) == CanaryDecision.ADVANCE


def test_decide_promote_on_last_step():
    e = _engine(_settings(), FakeClusterClient())
    assert e.decide(0.01, True, 2, 60.0) == CanaryDecision.PROMOTE


def test_decide_error_rate_at_threshold_is_ok():
    e = _engine(_settings(), FakeClusterClient())
    assert e.decide(0.05, True, 0, 60.0) == CanaryDecision.ADVANCE


# -- engine against the fake cluster ----------------------------------
def test_canary_full_flow_promotes():
    settings = _settings()
    client = FakeClusterClient()
    client.apply_deployment("demo", _manifest("demo-app", "img:v1", 4))
    engine = _engine(settings, client)
    engine.start("demo", "demo-app", _manifest("demo-app-canary", "img:v2", 4), 4)
    assert client.get_deployment("demo", "demo-app-canary").replicas == 1  # 25% of 4
    assert engine.evaluate("demo", "demo-app") == CanaryDecision.ADVANCE
    assert client.get_deployment("demo", "demo-app-canary").replicas == 2  # 50%
    assert engine.evaluate("demo", "demo-app") == CanaryDecision.ADVANCE
    assert client.get_deployment("demo", "demo-app-canary").replicas == 4  # 100%
    assert engine.evaluate("demo", "demo-app") == CanaryDecision.PROMOTE
    stable = client.get_deployment("demo", "demo-app")
    assert stable.image == "img:v2" and stable.replicas == 4
    assert client.get_deployment("demo", "demo-app-canary").replicas == 0


def test_canary_rolls_back_when_pods_unhealthy():
    settings = _settings()
    client = FakeClusterClient()
    client.apply_deployment("demo", _manifest("demo-app", "img:v1", 4))
    engine = _engine(settings, client)
    engine.start("demo", "demo-app", _manifest("demo-app-canary", "img:v2", 4), 4)
    client.set_pod_health("demo", "demo-app-canary", False)
    assert engine.evaluate("demo", "demo-app") == CanaryDecision.ROLLBACK
    assert client.get_deployment("demo", "demo-app-canary").replicas == 0
    stable = client.get_deployment("demo", "demo-app")
    assert stable.image == "img:v1" and stable.replicas == 4
