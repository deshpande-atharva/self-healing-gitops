"""Alert webhook notifier.

On every alert event the platform POSTs a JSON payload to the
configured webhook URL (``GITOPS_ALERT_WEBHOOK_URL`` — a Slack
incoming webhook, a generic HTTP endpoint, or anything that accepts
JSON). Delivery is best-effort and non-blocking: a failed POST is
recorded on the alert and logged, never raised into the reconcile loop.
"""

from __future__ import annotations

import logging

import httpx

from .state import AlertRecord

logger = logging.getLogger(__name__)


def build_payload(alert: AlertRecord) -> dict:
    return {
        "event": "gitops_alert",
        "alert_id": alert.id,
        "deployment": alert.deployment,
        "severity": alert.severity.value,
        "message": alert.message,
        "created_at": alert.created_at,
    }


class WebhookNotifier:
    def __init__(self, webhook_url: str, http_client: httpx.Client | None = None) -> None:
        self.webhook_url = webhook_url
        self.http = http_client or httpx.Client(timeout=10.0, trust_env=False)

    @property
    def enabled(self) -> bool:
        return bool(self.webhook_url)

    def notify(self, alert: AlertRecord) -> bool:
        """POST the alert payload. Returns True when the endpoint
        accepted it (any 2xx); False otherwise (including no URL)."""
        if not self.enabled:
            return False
        try:
            resp = self.http.post(self.webhook_url, json=build_payload(alert))
            ok = 200 <= resp.status_code < 300
            if not ok:
                logger.warning(
                    "alert webhook %s returned %s", self.webhook_url, resp.status_code
                )
            return ok
        except Exception as exc:  # network errors must not break reconcile
            logger.warning("alert webhook POST failed: %s", exc)
            return False
