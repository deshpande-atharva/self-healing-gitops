"""Tests for the webhook notifier (verified POSTs, no real network)."""

import json

import httpx

from gitops.notifier import WebhookNotifier, build_payload
from gitops.state import AlertRecord, AlertSeverity


def _alert():
    return AlertRecord(
        id="abc123", deployment="demo-app", severity=AlertSeverity.CRITICAL,
        message="rolled back demo-app",
    )


def test_payload_shape():
    payload = build_payload(_alert())
    assert payload["event"] == "gitops_alert"
    assert payload["deployment"] == "demo-app"
    assert payload["severity"] == "critical"
    assert payload["message"] == "rolled back demo-app"


def test_notify_posts_json_and_returns_true():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True})

    notifier = WebhookNotifier(
        "https://hooks.example.com/alerts",
        httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert notifier.notify(_alert()) is True
    assert seen["url"] == "https://hooks.example.com/alerts"
    assert seen["body"]["event"] == "gitops_alert"


def test_notify_non_2xx_returns_false():
    def handler(request):
        return httpx.Response(500, text="boom")

    notifier = WebhookNotifier(
        "https://hooks.example.com/alerts",
        httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert notifier.notify(_alert()) is False


def test_notify_network_error_returns_false():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    notifier = WebhookNotifier(
        "https://hooks.example.com/alerts",
        httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert notifier.notify(_alert()) is False


def test_notify_disabled_without_url():
    notifier = WebhookNotifier("")
    assert notifier.enabled is False
    assert notifier.notify(_alert()) is False
