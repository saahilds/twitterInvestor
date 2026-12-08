"""Fire-and-forget JSON events for an external supervisor (Grokbot).

Off unless GROKBOT_WEBHOOK_URL is set. Failures are logged and never raised
into the trading loop. Outage events are deduped until the matching state
clears; uncertain_tweet is deduped per tweet id.
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Do not follow redirects; a redirect would leak the bearer token."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def _default_post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> bool:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            return 200 <= response.status < 300
    except urllib.error.HTTPError:
        return False


class GrokbotWebhook:
    def __init__(
        self,
        *,
        url: str | None,
        secret: str | None,
        logger: logging.Logger | None = None,
        timeout_seconds: float = 3.0,
        retries: int = 2,
        background: bool = True,
        transport: Callable[[str, bytes, dict[str, str], float], bool] | None = None,
        sleeper: Callable[[float], None] | None = None,
    ) -> None:
        self.url = (url or "").strip() or None
        self.secret = secret or ""
        self.enabled = self.url is not None
        self.timeout_seconds = max(0.5, float(timeout_seconds))
        self.retries = max(0, int(retries))
        self.background = background
        self.logger = logger or logging.getLogger(__name__)
        self._transport = transport or _default_post
        self._sleeper = sleeper or time.sleep
        self._sent: set[str] = set()
        self._lock = threading.Lock()
        self._host = socket.gethostname()

    def emit(
        self,
        event_type: str,
        details: dict[str, Any] | None = None,
        *,
        dedupe_key: str | None = None,
        clear_keys: tuple[str, ...] = (),
    ) -> None:
        """Schedule a POST. Returns immediately. Never raises."""
        if not self.enabled or self.url is None:
            return
        try:
            with self._lock:
                for key in clear_keys:
                    self._sent.discard(key)
                if dedupe_key and dedupe_key in self._sent:
                    return
                if dedupe_key:
                    self._sent.add(dedupe_key)
            payload = self._payload(event_type, details or {})
            body = json.dumps(payload, default=str).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.secret}",
            }
            if self.background:
                threading.Thread(
                    target=self._deliver,
                    args=(event_type, body, headers),
                    name=f"grokbot-{event_type}",
                    daemon=True,
                ).start()
                return
            self._deliver(event_type, body, headers)
        except Exception as exc:  # pragma: no cover - defensive
            self.logger.warning(
                "grokbot_webhook_emit_failed",
                extra={"event_type": "grokbot_webhook", "error": str(exc)},
            )

    def clear_prefix(self, prefix: str) -> None:
        """Allow a later transition (login recovered, feed down again) to notify."""
        with self._lock:
            self._sent = {key for key in self._sent if not key.startswith(prefix)}

    def _payload(self, event_type: str, details: dict[str, Any]) -> dict[str, Any]:
        body = dict(details)
        body["event_type"] = event_type
        body["ts"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        body["host"] = self._host
        return body

    def _deliver(self, event_type: str, body: bytes, headers: dict[str, str]) -> None:
        assert self.url is not None
        attempts = self.retries + 1
        last_error: str | None = None
        for attempt in range(attempts):
            if attempt:
                # 0.25s, 0.5s, ... — stays off the trading-loop thread.
                self._sleeper(0.25 * (2 ** (attempt - 1)))
            try:
                if self._transport(self.url, body, headers, self.timeout_seconds):
                    return
                last_error = "non_2xx"
            except Exception as exc:
                last_error = str(exc)
        self.logger.warning(
            "grokbot_webhook_failed",
            extra={
                "event_type": "grokbot_webhook",
                "supervisor_event": event_type,
                "attempts": attempts,
                "error": last_error,
            },
        )
