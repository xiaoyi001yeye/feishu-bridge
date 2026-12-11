"""Service entrypoint: ``python -m bridge``.

Wires the pieces and chooses the inbound transport:

* ``ws``   (default) -- outbound WebSocket long connection to Feishu. No
  public HTTPS endpoint required. The internal HTTP API still listens on
  loopback for notify/reply/health.
* ``http`` -- legacy Feishu event callback only.
* ``both`` -- both inbound paths; duplicate suppression is shared.

Restart behaviour (at-least-once): the message store survives the process.
A message bound to an issue is never replayed. A message that was accepted
and acknowledged but died before its issue was bound is replayed on the next
start **regardless of age** -- never silently dropped. The narrow window
between a successful ``multica issue create`` and writing its id back can
still produce one duplicate issue if the process is killed inside it;
``messages.message_id`` is the operator's dedupe key for that case.

Only one bridge process may own a state database: a ``flock`` on
``<DEDUPE_DB_PATH>.lock`` is taken before the store is opened, and a second
instance exits with status 3 instead of racing startup replay.
"""

from __future__ import annotations

import logging
import signal
import sys
import threading
from typing import Any

from . import __version__
from .config import Config, ConfigError, redact
from .feishu import FeishuClient
from .http_server import make_server
from .multica import MulticaCliClient
from .poller import IssueStatusPoller
from .replier import OutboxReplier
from .service import FeishuBridgeService
from .store import BridgeStore, SingleInstanceLock, StoreLockError
from .ws_client import LongConnectionSource

logger = logging.getLogger("feishu-bridge")


def build_components(config: Config) -> tuple[FeishuBridgeService, BridgeStore, OutboxReplier, Any]:
    feishu = FeishuClient(
        app_id=config.feishu_app_id,
        app_secret=config.feishu_app_secret,
        api_base=config.feishu_api_base,
        timeout=config.request_timeout_seconds,
    )
    multica = MulticaCliClient(
        cli_path=config.multica_cli_path,
        timeout=config.http_timeout_seconds,
        url_template=config.multica_issue_url_template,
    )
    store = BridgeStore(config.dedupe_db_path, ttl_seconds=config.dedupe_ttl_seconds)
    replier = OutboxReplier(
        feishu,
        store,
        max_attempts=config.outbox_max_attempts,
        base_delay=config.outbox_base_delay_seconds,
    )
    service = FeishuBridgeService(config, feishu=feishu, multica=multica, store=store, replier=replier)
    return service, store, replier, multica


def log_startup(config: Config) -> None:
    """One-line startup banner. Secrets must never appear here.

    ``redact()`` with the default ``keep=0`` replaces a secret with ``***``:
    not even a prefix or the length is logged, because either one narrows a
    brute-force search. Only the app_id (an identifier, not a credential)
    keeps a short prefix so log lines can be correlated.
    """
    logger.info(
        "starting feishu-bridge %s transport=%s chats=%d app_id=%s secret=%s default_agent=%s",
        __version__,
        config.inbound_transport,
        len(config.allowed_chat_ids),
        redact(config.feishu_app_id, keep=4),
        redact(config.feishu_app_secret),
        config.default_agent,
    )


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        config = Config.from_env()
    except ConfigError as exc:
        logger.error("配置错误 / configuration error: %s", exc)
        return 2

    logging.getLogger().setLevel(config.log_level)
    log_startup(config)

    # Kernel-enforced single instance: without it two processes would both
    # replay unfinished messages and create duplicate issues.
    guard = SingleInstanceLock(config.dedupe_db_path)
    try:
        guard.acquire()
    except StoreLockError as exc:
        logger.error("拒绝启动 / refusing to start: %s", exc)
        return 3

    service, store, replier, multica = build_components(config)
    stop = threading.Event()
    ws_source: LongConnectionSource | None = None

    def health_extra() -> dict[str, Any]:
        extra: dict[str, Any] = {"inbound_transport": config.inbound_transport}
        if ws_source is not None:
            extra["long_connection"] = ws_source.state().as_dict()
        return extra

    server = make_server(config.listen_host, config.listen_port, service, health_extra=health_extra)
    http_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5}, name="http", daemon=True)
    http_thread.start()
    logger.info("internal HTTP API listening on %s:%d", config.listen_host, config.listen_port)

    def outbox_loop() -> None:
        while not stop.wait(config.outbox_drain_interval_seconds):
            try:
                delivered = replier.drain()
            except Exception:
                logger.exception("outbox drain failed")
                continue
            if delivered:
                logger.info("outbox drain delivered %d queued repl%s", delivered, "y" if delivered == 1 else "ies")

    threading.Thread(target=outbox_loop, name="outbox", daemon=True).start()

    if config.result_poll_enabled:
        poller = IssueStatusPoller(
            store,
            multica,
            service.processor,
            claim_timeout=config.result_claim_timeout_seconds,
        )

        def poll_loop() -> None:
            while not stop.wait(config.result_poll_interval_seconds):
                try:
                    poller.tick()
                except Exception:
                    logger.exception("result poll failed")

        threading.Thread(target=poll_loop, name="result-poll", daemon=True).start()
        logger.info("fallback result polling enabled every %.0fs", config.result_poll_interval_seconds)
    else:
        logger.info("fallback result polling disabled (push mode: GET /internal/pending-results)")

    # Replay before the long connection starts: an immediate redelivery of a
    # replayed message must observe it as in flight (duplicate) instead of
    # racing the replay for the same claim.
    try:
        recovered = service.processor.resume_unfinished()
    except Exception:
        logger.exception("startup recovery failed")
        recovered = 0
    if recovered:
        logger.info("recovered %d unfinished message(s)", recovered)

    ws_thread: threading.Thread | None = None
    if config.inbound_transport in ("ws", "both"):
        ws_source = LongConnectionSource(
            app_id=config.feishu_app_id,
            app_secret=config.feishu_app_secret,
            handler=service.processor.accept_envelope,
            domain=config.feishu_api_base,
            encrypt_key=config.feishu_encrypt_key,
            log_level=config.ws_log_level,
            backoff_initial=config.ws_backoff_initial_seconds,
            backoff_max=config.ws_backoff_max_seconds,
            stale_after=config.ws_stale_after_seconds,
        )
        ws_thread = threading.Thread(
            target=ws_source.run_forever, kwargs={"stop": stop}, name="feishu-ws", daemon=True
        )
        ws_thread.start()
        logger.info("Feishu long connection starting (no public callback needed)")

    def _stop(signum: int, _frame: object) -> None:
        logger.info("received signal %s, shutting down", signum)
        # Stop intake first: frames that arrive during shutdown must not be
        # scheduled onto an executor that is about to close.
        service.processor.begin_shutdown()
        stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    try:
        while not stop.wait(1.0):
            pass
    finally:
        server.shutdown()
        server.server_close()
        if ws_thread is not None:
            ws_thread.join(timeout=2.0)
        service.close()
        try:
            replier.drain(limit=50)
        except Exception:
            logger.exception("final outbox drain failed")
        store.close()
        guard.release()
        logger.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
