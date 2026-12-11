"""Feishu long-connection (WebSocket) event source.

Feishu's open platform lets a self-built app receive events over an
*outbound* WebSocket instead of a public HTTPS callback. The app dials out,
so an intranet host with no public IP, domain or certificate works -- which
is exactly the constraint this bridge runs under.

``lark-oapi`` is used only for the transport primitives (endpoint
negotiation, protobuf framing, ping/pong, SDK-internal auto-reconnect). No
business rule lives here: the SDK event is converted to the same envelope
shape the HTTP callback produced and handed to
:class:`bridge.core.InboundProcessor`.

The SDK's ``Client.start()`` blocks for the lifetime of the connection and
reconnects internally. This wrapper adds a second, outer safety net: if
``start()`` ever raises (bad credentials, DNS failure, handshake rejection,
SDK bug) it is rebuilt and retried with capped exponential backoff, so
systemd is not the only thing that can bring the bridge back.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping

logger = logging.getLogger(__name__)

SDK_PACKAGE = "lark-oapi"


def _get(obj: Any, attribute: str, default: Any = None) -> Any:
    return getattr(obj, attribute, default) if obj is not None else default


def _text(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else default


def event_to_envelope(data: Any) -> dict[str, Any]:
    """Convert an SDK ``P2ImMessageReceiveV1`` object to the bridge envelope.

    Explicit field extraction rather than a generic serializer: the payload
    shape is Feishu's documented ``im.message.receive_v1`` and must stay
    identical whether it arrived over WebSocket or HTTP.
    """
    header = _get(data, "header")
    event = _get(data, "event")
    sender = _get(event, "sender")
    message = _get(event, "message")
    sender_id = _get(sender, "sender_id")

    mentions: list[dict[str, Any]] = []
    for mention in _get(message, "mentions") or []:
        mention_id = _get(mention, "id")
        mentions.append(
            {
                "key": _text(_get(mention, "key")),
                "name": _text(_get(mention, "name")),
                "mentioned_type": _text(_get(mention, "mentioned_type")),
                "id": {
                    "open_id": _text(_get(mention_id, "open_id")),
                    "user_id": _text(_get(mention_id, "user_id")),
                    "union_id": _text(_get(mention_id, "union_id")),
                },
            }
        )

    return {
        "schema": "2.0",
        "header": {
            "event_id": _text(_get(header, "event_id")),
            "event_type": _text(_get(header, "event_type"), "im.message.receive_v1"),
            "token": _text(_get(header, "token")),
            "create_time": _text(_get(header, "create_time")),
        },
        "event": {
            "sender": {
                "sender_id": {"open_id": _text(_get(sender_id, "open_id"))},
                "sender_type": _text(_get(sender, "sender_type")),
                "tenant_key": _text(_get(sender, "tenant_key")),
            },
            "message": {
                "message_id": _text(_get(message, "message_id")),
                "root_id": _text(_get(message, "root_id")),
                "parent_id": _text(_get(message, "parent_id")),
                "chat_id": _text(_get(message, "chat_id")),
                "chat_type": _text(_get(message, "chat_type")),
                "thread_id": _text(_get(message, "thread_id")),
                "message_type": _text(_get(message, "message_type")),
                "content": _text(_get(message, "content")),
                "mentions": mentions,
            },
        },
    }


@dataclass(frozen=True)
class ConnectionState:
    """Observable state of the long connection.

    The SDK owns the socket lifecycle (endpoint negotiation, ping/pong, its
    own reconnect loop), so this object only reports what the SDK lets us
    observe:

    ``running``
        The SDK client loop is active in this process. It does **not** mean
        the socket is up: ``start()`` blocks for the whole lifetime of the
        client and reconnects internally without returning.
    ``reconnecting``
        The SDK called ``on_reconnecting`` and has not called
        ``on_reconnected`` since: the link is down and the SDK is retrying.
        Only meaningful on SDK builds that expose those callbacks (1.9.0
        does). On older builds it stays ``False`` and ``stale`` is the only
        hint.
    ``stale``
        No event has been seen for ``stale_after`` seconds since the later
        of ``last_event_at``/``last_start_at``/``last_reconnected_at``. A
        quiet group produces no events either, so ``stale`` is a hint, never
        proof that the link is dead.
    """

    running: bool = False
    reconnecting: bool = False
    connected: bool | None = None
    ever_connected: bool = False
    reconnects: int = 0
    sdk_reconnects: int = 0
    attempts: int = 0
    last_event_at: float = 0.0
    last_start_at: float = 0.0
    last_reconnected_at: float = 0.0
    last_error: str = ""
    stale_after: float = 300.0
    sdk_callbacks: bool = False

    def as_dict(self, now: float | None = None) -> dict[str, Any]:
        """Render for ``/healthz``.

        ``healthy`` is the field to alert on: the process is supervising the
        client, the link has been proven at least once, and the SDK has not
        reported a connection loss. Starting the SDK is **not** proof -- before
        the first event/reconnect ``ever_connected`` is false and the link is
        not healthy. ``stale`` stays separate because an idle chat is not a
        failure.
        """
        moment = time.time() if now is None else now
        reference = max(self.last_event_at, self.last_start_at, self.last_reconnected_at)
        since_event = (moment - self.last_event_at) if self.last_event_at else None
        since_reference = (moment - reference) if reference else None
        stale = bool(since_reference is not None and since_reference > self.stale_after)
        if not self.running:
            link = "stopped"
        elif self.reconnecting:
            link = "reconnecting"
        elif self.connected:
            link = "up"
        else:
            link = "unknown"
        healthy = bool(
            self.running
            and self.ever_connected
            and self.connected is not False
            and not self.reconnecting
        )
        return {
            "transport": "ws",
            "running": self.running,
            "connected": self.connected,
            "ever_connected": self.ever_connected,
            "link": link,
            "healthy": healthy,
            "reconnecting": self.reconnecting,
            "stale": stale,
            "stale_after": self.stale_after,
            "seconds_since_event": None if since_event is None else round(since_event, 3),
            "reconnects": self.reconnects,
            "sdk_reconnects": self.sdk_reconnects,
            "sdk_callbacks": self.sdk_callbacks,
            "attempts": self.attempts,
            "last_event_at": self.last_event_at,
            "last_start_at": self.last_start_at,
            "last_reconnected_at": self.last_reconnected_at,
            "last_error": self.last_error,
        }


class LongConnectionSource:
    def __init__(
        self,
        *,
        app_id: str,
        app_secret: str,
        handler: Callable[[dict[str, Any]], Any],
        domain: str = "https://open.feishu.cn",
        encrypt_key: str = "",
        verification_token: str = "",
        log_level: str = "INFO",
        client_factory: Callable[[], Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        backoff_initial: float = 1.0,
        backoff_max: float = 30.0,
        stale_after: float = 300.0,
    ) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._handler = handler
        self._domain = domain.rstrip("/")
        self._encrypt_key = encrypt_key
        self._verification_token = verification_token
        self._log_level = log_level
        self._client_factory = client_factory
        self._sleep = sleep
        self._clock = clock
        self._backoff_initial = max(0.1, backoff_initial)
        self._backoff_max = max(self._backoff_initial, backoff_max)
        self._lock = threading.Lock()
        self._state = ConnectionState(stale_after=max(1.0, stale_after))

    # -- state exposed to /healthz --------------------------------------
    def state(self) -> ConnectionState:
        with self._lock:
            return self._state

    def _update(self, **changes: Any) -> None:
        with self._lock:
            self._state = replace(self._state, **changes)

    # -- SDK wiring ------------------------------------------------------
    def _default_client_factory(self, dispatcher: Any) -> Any:
        # Imported lazily so an HTTP-only deployment (or the unit tests) does
        # not need the SDK installed.
        #
        # lark_oapi.ws grabs the current event loop at *import* time. When the
        # client is built from a worker thread (as in ``run_forever``) older
        # Python versions raise "no current event loop"; make sure this thread
        # owns one before importing.
        import asyncio

        try:
            asyncio.get_event_loop()
        except RuntimeError:
            asyncio.set_event_loop(asyncio.new_event_loop())

        from lark_oapi.ws import Client  # type: ignore[import-not-found]

        level = getattr(logging, self._log_level.upper(), logging.INFO)
        try:
            from lark_oapi.core.enum import LogLevel as SdkLogLevel

            sdk_level = SdkLogLevel(level)
        except Exception:  # pragma: no cover - SDK internals changed
            sdk_level = None
        kwargs: dict[str, Any] = {"event_handler": dispatcher, "domain": self._domain, "auto_reconnect": True}
        if sdk_level is not None:
            kwargs["log_level"] = sdk_level
        return Client(self._app_id, self._app_secret, **kwargs)

    def build_event_dispatcher(self) -> Any:
        from lark_oapi.event.dispatcher_handler import (  # type: ignore[import-not-found]
            EventDispatcherHandler,
        )

        builder = EventDispatcherHandler.builder(self._encrypt_key, self._verification_token)
        builder.register_p2_im_message_receive_v1(self.handle_sdk_event)
        return builder.build()

    def _build_client(self) -> Any:
        if self._client_factory is not None:
            client = self._client_factory()
        else:
            client = self._default_client_factory(self.build_event_dispatcher())
        self._attach_callbacks(client)
        return client

    # -- SDK lifecycle callbacks -----------------------------------------
    def _attach_callbacks(self, client: Any) -> None:
        """Subscribe to the SDK's reconnect lifecycle when it exposes it.

        ``lark-oapi`` 1.9.0 calls ``on_reconnecting`` before every retry
        cycle (including a failed *first* connect) and ``on_reconnected``
        once the link is back. That is the only honest disconnect signal the
        SDK offers -- ``Client.start()`` never returns while it is retrying.
        Older builds without these attributes leave the callbacks off; the
        ``stale`` field in ``/healthz`` is then the only hint.
        """
        attached = True
        for name, callback in (
            ("on_reconnecting", self._on_sdk_reconnecting),
            ("on_reconnected", self._on_sdk_reconnected),
        ):
            if not hasattr(client, name):
                attached = False
                continue
            try:
                setattr(client, name, callback)
            except Exception as exc:  # pragma: no cover - defensive
                attached = False
                logger.warning("cannot subscribe to %s on the Feishu SDK client: %s", name, exc)
        self._update(sdk_callbacks=attached)
        if not attached:
            logger.warning(
                "this lark-oapi build exposes no reconnect callbacks; "
                "/healthz can only report 'stale' when events stop arriving"
            )

    def _on_sdk_reconnecting(self) -> None:
        self._update(
            reconnecting=True,
            connected=False,
            sdk_reconnects=self.state().sdk_reconnects + 1,
            last_error="connection lost; the Feishu SDK is reconnecting",
        )
        logger.warning("Feishu long connection lost; the SDK is reconnecting")

    def _on_sdk_reconnected(self) -> None:
        self._update(
            reconnecting=False,
            connected=True,
            ever_connected=True,
            last_reconnected_at=self._clock(),
            last_error="",
        )
        logger.info("Feishu long connection re-established by the SDK")

    # -- SDK callback ----------------------------------------------------
    def handle_sdk_event(self, data: Any) -> None:
        try:
            envelope = event_to_envelope(data)
            # An event is proof the link is alive: clear any reconnect flag
            # the SDK may have left behind.
            self._update(
                last_event_at=self._clock(),
                connected=True,
                ever_connected=True,
                reconnecting=False,
            )
            self._handler(envelope)
        except Exception:
            # Never let a bug in our handler kill the SDK receive loop.
            logger.exception("error while handling a long-connection event")

    # -- outer reconnect loop --------------------------------------------
    def _backoff(self, attempt: int) -> float:
        delay = self._backoff_initial * (2 ** max(0, attempt - 1))
        return min(self._backoff_max, delay)

    def _wait(self, stop: threading.Event | None, delay: float) -> bool:
        if stop is None:
            self._sleep(delay)
            return True
        return not stop.wait(delay)

    def run_forever(self, stop: threading.Event | None = None) -> None:
        attempt = 0
        while stop is None or not stop.is_set():
            attempt += 1
            self._update(attempts=attempt)
            try:
                client = self._build_client()
            except Exception as exc:
                self._update(last_error=str(exc)[:300])
                logger.error("cannot build Feishu long-connection client: %s", exc)
                delay = self._backoff(attempt)
                if not self._wait(stop, delay):
                    return
                continue

            # The SDK client is now supervising the connection, but nothing
            # proves the socket is up yet: leave ``connected`` unset so
            # /healthz does not claim a link we have not observed.
            self._update(
                running=True,
                reconnecting=False,
                connected=None,
                last_start_at=self._clock(),
                last_error="",
            )
            logger.info("Feishu long connection starting (attempt %d)", attempt)
            try:
                client.start()
                logger.warning("Feishu long connection returned; reconnecting")
            except Exception as exc:
                self._update(last_error=str(exc)[:300])
                logger.error("Feishu long connection failed: %s", exc)
            finally:
                self._update(running=False, reconnecting=False)

            if stop is not None and stop.is_set():
                return
            self._update(reconnects=self.state().reconnects + 1)
            delay = self._backoff(attempt)
            logger.info("reconnecting the Feishu long connection in %.1fs", delay)
            if not self._wait(stop, delay):
                return
