#!/usr/bin/env python3
"""Expose only POST /external/decision for Tailscale Funnel.

The trading app stays on 127.0.0.1:8000. This proxy binds 127.0.0.1:8001 and
forwards a single path. Funnel the proxy, not port 8000.

    uv run python scripts/runner/external_decision_proxy.py
    sudo tailscale funnel --bg http://127.0.0.1:8001
"""

from __future__ import annotations

import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

UPSTREAM = os.environ.get(
    "EXTERNAL_DECISION_UPSTREAM",
    "http://127.0.0.1:8000/external/decision",
)
BIND_HOST = os.environ.get("EXTERNAL_DECISION_PROXY_HOST", "127.0.0.1")
BIND_PORT = int(os.environ.get("EXTERNAL_DECISION_PROXY_PORT", "8001"))
FORWARDED_PATH = "/external/decision"
_FORWARDED_HEADERS = ("content-type", "x-signature", "x-timestamp")
# Match app/services/external_decision.MAX_BODY_BYTES so Funnel cannot OOM us.
_MAX_BODY_BYTES = 65_536


def is_proxied_request(method: str, path: str) -> bool:
    clean = urlsplit(path).path
    return method.upper() == "POST" and clean == FORWARDED_PATH


class DecisionProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle_one_request(self) -> None:
        # One handler instance serves the whole keep-alive connection.
        self._body_consumed = False
        self._body_bytes = b""
        self._oversized = False
        super().handle_one_request()

    def do_POST(self) -> None:  # noqa: N802
        if not self._consume_request_body():
            return
        if not is_proxied_request("POST", self.path):
            self._reject(404, b"not_found")
            return
        headers = {
            name: value
            for name in _FORWARDED_HEADERS
            if (value := self.headers.get(name))
        }
        request = Request(UPSTREAM, data=self._body_bytes, headers=headers, method="POST")
        try:
            with urlopen(request, timeout=30) as response:
                payload = response.read()
                status = response.status
                content_type = response.headers.get("Content-Type", "application/json")
        except HTTPError as exc:
            payload = exc.read()
            status = exc.code
            content_type = exc.headers.get("Content-Type", "application/json") if exc.headers else "application/json"
        except (URLError, TimeoutError, OSError):
            self._reject(502, b"upstream_unavailable")
            return
        self._send(status, payload, content_type)

    def do_GET(self) -> None:  # noqa: N802
        self._reject_unread(404, b"not_found")

    def do_PUT(self) -> None:  # noqa: N802
        self._reject_unread(404, b"not_found")

    def do_DELETE(self) -> None:  # noqa: N802
        self._reject_unread(404, b"not_found")

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        # 501 and other base-class errors must not leave a body on the socket.
        if not self._body_consumed and not self._consume_request_body():
            return
        super().send_error(code, message, explain)

    def _reject_unread(self, status: int, body: bytes) -> None:
        if not self._consume_request_body():
            return
        self._reject(status, body)

    def _declared_length(self) -> int | None:
        raw = self.headers.get("Content-Length")
        if raw is None or str(raw).strip() == "":
            return 0
        try:
            return int(str(raw).strip())
        except ValueError:
            return None

    def _consume_request_body(self) -> bool:
        """Read Content-Length bytes so the next keep-alive request stays intact.

        Returns False when this method already sent the response (oversized or
        unreadable length). Those responses close the connection.
        """
        if self._body_consumed:
            return not self._oversized
        self._body_consumed = True
        length = self._declared_length()
        if length is None or length < 0:
            self._reject(400, b"bad_content_length", close=True)
            return False
        if length > _MAX_BODY_BYTES:
            self._oversized = True
            self._reject(413, b"body_too_large", close=True)
            return False
        if length:
            self._body_bytes = self.rfile.read(length)
            if len(self._body_bytes) < length:
                self._body_bytes = b""
                self._reject(400, b"short_body", close=True)
                return False
        return True

    def _reject(self, status: int, body: bytes, *, close: bool = False) -> None:
        self._send(status, body, "text/plain; charset=utf-8", close=close)

    def _send(self, status: int, body: bytes, content_type: str, *, close: bool = False) -> None:
        if close:
            self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if close:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:
        # Path and status only. Never log the body or signature.
        print(f"external_decision_proxy {self.command} {urlsplit(self.path).path} {args[1] if len(args) > 1 else ''}")


def main() -> None:
    server = ThreadingHTTPServer((BIND_HOST, BIND_PORT), DecisionProxyHandler)
    print(f"forwarding POST {FORWARDED_PATH} -> {UPSTREAM} on http://{BIND_HOST}:{BIND_PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
