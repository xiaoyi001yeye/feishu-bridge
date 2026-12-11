"""Tiny HTTP adapter over :class:`bridge.service.FeishuBridgeService`.

Standard library only: one process, no framework, no implicit request
parsing beyond what the bridge needs. Anything the service does not
explicitly route is a 404.
"""

from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from .service import MAX_BODY_BYTES, FeishuBridgeService, HttpResult

logger = logging.getLogger(__name__)


class BridgeRequestHandler(BaseHTTPRequestHandler):
    server_version = "feishu-bridge"
    sys_version = ""
    service: FeishuBridgeService  # injected by make_server
    health_extra: Callable[[], dict[str, Any]] | None = None

    # keep request logs terse and free of payloads
    def log_message(self, fmt: str, *args: Any) -> None:
        logger.info("%s - %s", self.address_string(), fmt % args)

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        path = self._path()
        if path == "/healthz":
            extra = self.health_extra() if self.health_extra else None
            self._respond(self.service.health(extra))
            return
        if path == "/internal/pending-results":
            self._respond(self.service.handle_pending_results(self.headers.get("Authorization", "")))
            return
        self._respond(HttpResult(404, {"error": "not found"}))

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        path = self._path()
        if path == "/feishu/event":
            if not self.service.callback_enabled:
                self._respond(HttpResult(404, {"error": "event callback disabled (long connection mode)"}))
                return
            body = self._read_body()
            if body is None:
                return
            self._respond(self.service.handle_event(body, self.headers))
            return
        if path == "/internal/notify":
            body = self._read_body()
            if body is None:
                return
            self._respond(self.service.handle_notify(self.headers.get("Authorization", ""), body))
            return
        if path == "/internal/reply":
            body = self._read_body()
            if body is None:
                return
            self._respond(self.service.handle_reply(self.headers.get("Authorization", ""), body))
            return
        self._respond(HttpResult(404, {"error": "not found"}))

    # -- helpers ---------------------------------------------------------
    def _path(self) -> str:
        raw = self.path.split("?", 1)[0]
        return raw.rstrip("/") or "/"

    def _read_body(self) -> bytes | None:
        try:
            length = int(self.headers.get("Content-Length") or "")
        except (TypeError, ValueError):
            self._respond(HttpResult(411, {"error": "content-length required"}))
            return None
        if length < 0:
            self._respond(HttpResult(400, {"error": "invalid content-length"}))
            return None
        if length > MAX_BODY_BYTES:
            self._respond(HttpResult(413, {"error": "body too large"}))
            return None
        return self.rfile.read(length) if length else b""

    def _respond(self, result: HttpResult) -> None:
        payload = json.dumps(result.body, ensure_ascii=False).encode("utf-8")
        self.send_response(result.status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            logger.debug("client disconnected before response was written")


def make_server(
    host: str,
    port: int,
    service: FeishuBridgeService,
    health_extra: Callable[[], dict[str, Any]] | None = None,
) -> ThreadingHTTPServer:
    handler = type(
        "BoundBridgeRequestHandler",
        (BridgeRequestHandler,),
        {"service": service, "health_extra": staticmethod(health_extra) if health_extra else None},
    )
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server
