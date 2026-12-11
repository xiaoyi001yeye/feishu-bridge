"""Runtime configuration, read from environment only.

Secrets never have defaults and are never logged. Required keys are validated
at startup so a misconfigured deployment fails fast instead of silently
accepting (or worse, ignoring) Feishu events.

Two inbound transports exist:

* ``ws``   -- Feishu open-platform *long connection* (WebSocket). No public
  HTTPS endpoint, domain or certificate is needed. This is the default.
* ``http`` -- the legacy event callback. Kept for private deployments that
  already terminate TLS in front of the bridge.
* ``both`` -- run both; the long connection is the primary path.

The internal HTTP API (``/internal/notify``, ``/internal/reply``,
``/healthz``) is always served.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Mapping

DEFAULT_API_BASE = "https://open.feishu.cn"
DEFAULT_MESSAGE_LINK_TEMPLATE = "https://applink.feishu.cn/client/message/link/open?message_id={message_id}"
TRANSPORTS = ("ws", "http", "both")


class ConfigError(RuntimeError):
    """Raised when required environment variables are missing/ill-formed."""


def _split_set(raw: str) -> frozenset[str]:
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


def _parse_route_rules(raw: str) -> tuple[tuple[str, str], ...]:
    """Parse ``keyword=Agent,keyword2=Agent2`` into ordered (keyword, agent)."""
    rules: list[tuple[str, str]] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if "=" not in item:
            raise ConfigError(
                "FEISHU_ROUTE_RULES item must look like 'keyword=AgentName', got a value without '='"
            )
        keyword, agent = item.split("=", 1)
        keyword, agent = keyword.strip(), agent.strip()
        if not keyword or not agent:
            raise ConfigError("FEISHU_ROUTE_RULES keyword and agent must both be non-empty")
        rules.append((keyword, agent))
    return tuple(rules)


def _validate_template(
    name: str,
    template: str,
    required: tuple[str, ...],
    dummies: Mapping[str, str],
) -> None:
    """Fail startup on a template that can never render.

    A bad ``FEISHU_MESSAGE_LINK_TEMPLATE`` / ``MULTICA_ISSUE_URL_TEMPLATE``
    used to surface as a per-message ValueError inside the worker, i.e. every
    accepted message failed after the user had already been acknowledged.
    Validating with dummy values at startup turns that into a fail-fast
    configuration error.
    """
    if not template:
        return
    for field in required:
        if "{" + field not in template:
            raise ConfigError(f"{name} must contain a {{{field}}} placeholder")
    try:
        template.format(**dummies)
    except (KeyError, IndexError, ValueError) as exc:
        raise ConfigError(f"{name} is not a valid format string: {exc}") from exc


@dataclass(frozen=True)
class Config:
    feishu_app_id: str
    feishu_app_secret: str
    notify_token: str
    default_agent: str
    feishu_bot_open_id: str
    feishu_verify_token: str = ""
    feishu_api_base: str = DEFAULT_API_BASE
    feishu_encrypt_key: str = ""
    allowed_chat_ids: frozenset[str] = field(default_factory=frozenset)
    allowed_sender_open_ids: frozenset[str] = field(default_factory=frozenset)
    route_rules: tuple[tuple[str, str], ...] = ()
    multica_cli_path: str = "multica"
    multica_issue_url_template: str = ""
    inbound_transport: str = "ws"
    require_bot_mention: bool = True
    message_link_template: str = DEFAULT_MESSAGE_LINK_TEMPLATE
    # SQLite state: dedupe, message <-> issue map, reply outbox.
    dedupe_db_path: str = "/var/lib/feishu-bridge/state.db"
    dedupe_ttl_seconds: int = 86400
    message_stale_seconds: int = 300
    outbox_max_attempts: int = 5
    outbox_base_delay_seconds: float = 2.0
    outbox_drain_interval_seconds: float = 15.0
    feishu_max_clock_skew_seconds: int = 300
    request_timeout_seconds: float = 10.0
    http_timeout_seconds: float = 60.0
    listen_host: str = "127.0.0.1"
    listen_port: int = 8080
    ws_log_level: str = "INFO"
    ws_backoff_initial_seconds: float = 1.0
    ws_backoff_max_seconds: float = 30.0
    # How long a long connection may go without an event before /healthz
    # reports ``stale``. Only a hint: a quiet group is indistinguishable from
    # a dead socket without network traffic.
    ws_stale_after_seconds: float = 300.0
    result_poll_enabled: bool = False
    result_poll_interval_seconds: float = 60.0
    result_claim_timeout_seconds: float = 600.0
    log_level: str = "INFO"

    @staticmethod
    def from_env(env: Mapping[str, str] | None = None) -> "Config":
        env = os.environ if env is None else env

        def get(name: str, default: str = "") -> str:
            return (env.get(name) or default).strip()

        def get_bool(name: str, default: bool) -> bool:
            raw = get(name)
            if not raw:
                return default
            lowered = raw.lower()
            if lowered in ("1", "true", "yes", "on"):
                return True
            if lowered in ("0", "false", "no", "off"):
                return False
            raise ConfigError(f"{name} must be a boolean (true/false), got {raw!r}")

        def get_int(name: str, default: int) -> int:
            raw = get(name)
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError as exc:
                raise ConfigError(f"{name} must be an integer") from exc

        def get_float(name: str, default: float) -> float:
            raw = get(name)
            if not raw:
                return default
            try:
                return float(raw)
            except ValueError as exc:
                raise ConfigError(f"{name} must be a number") from exc

        transport = get("FEISHU_INBOUND_TRANSPORT", "ws").lower()
        if transport not in TRANSPORTS:
            raise ConfigError(
                f"FEISHU_INBOUND_TRANSPORT must be one of {', '.join(TRANSPORTS)}, got {transport!r}"
            )

        required = ["FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_NOTIFY_TOKEN"]
        if transport in ("http", "both"):
            required.append("FEISHU_VERIFY_TOKEN")
        missing = [name for name in required if not get(name)]
        if missing:
            raise ConfigError("missing required environment variable(s): " + ", ".join(missing))

        allowed_chats = _split_set(get("FEISHU_ALLOWED_CHAT_IDS"))
        if not allowed_chats:
            raise ConfigError(
                "FEISHU_ALLOWED_CHAT_IDS is empty: inbound events fail closed, list at least one chat_id"
            )

        default_agent = get("FEISHU_DEFAULT_AGENT")
        if not default_agent:
            raise ConfigError(
                "FEISHU_DEFAULT_AGENT is empty: set the Multica agent that receives unrouted tasks"
            )

        bot_open_id = get("FEISHU_BOT_OPEN_ID")
        if not bot_open_id:
            raise ConfigError(
                "FEISHU_BOT_OPEN_ID is empty: without it the bridge cannot tell an @bot message "
                "from an @someone-else message, so it would create issues for the wrong messages"
            )

        message_link_template = get("FEISHU_MESSAGE_LINK_TEMPLATE", DEFAULT_MESSAGE_LINK_TEMPLATE)
        _validate_template(
            "FEISHU_MESSAGE_LINK_TEMPLATE",
            message_link_template,
            ("message_id",),
            {"message_id": "om_dummy"},
        )
        issue_url_template = get("MULTICA_ISSUE_URL_TEMPLATE")
        _validate_template(
            "MULTICA_ISSUE_URL_TEMPLATE",
            issue_url_template,
            ("id",),
            {"id": "00000000-0000-0000-0000-000000000000", "identifier": "RJ-000"},
        )

        return Config(
            feishu_app_id=get("FEISHU_APP_ID"),
            feishu_app_secret=get("FEISHU_APP_SECRET"),
            feishu_verify_token=get("FEISHU_VERIFY_TOKEN"),
            notify_token=get("FEISHU_NOTIFY_TOKEN"),
            default_agent=default_agent,
            feishu_bot_open_id=bot_open_id,
            feishu_api_base=get("FEISHU_API_BASE", DEFAULT_API_BASE).rstrip("/"),
            feishu_encrypt_key=get("FEISHU_ENCRYPT_KEY"),
            allowed_chat_ids=allowed_chats,
            allowed_sender_open_ids=_split_set(get("FEISHU_ALLOWED_OPEN_IDS")),
            route_rules=_parse_route_rules(get("FEISHU_ROUTE_RULES")),
            multica_cli_path=get("MULTICA_CLI_PATH", "multica"),
            multica_issue_url_template=issue_url_template,
            inbound_transport=transport,
            require_bot_mention=get_bool("FEISHU_REQUIRE_BOT_MENTION", True),
            message_link_template=message_link_template,
            dedupe_db_path=get("DEDUPE_DB_PATH", "/var/lib/feishu-bridge/state.db"),
            dedupe_ttl_seconds=get_int("DEDUPE_TTL_SECONDS", 86400),
            message_stale_seconds=get_int("MESSAGE_STALE_SECONDS", 300),
            outbox_max_attempts=get_int("OUTBOX_MAX_ATTEMPTS", 5),
            outbox_base_delay_seconds=get_float("OUTBOX_BASE_DELAY_SECONDS", 2.0),
            outbox_drain_interval_seconds=get_float("OUTBOX_DRAIN_INTERVAL_SECONDS", 15.0),
            feishu_max_clock_skew_seconds=get_int("FEISHU_MAX_CLOCK_SKEW_SECONDS", 300),
            request_timeout_seconds=get_float("FEISHU_REQUEST_TIMEOUT_SECONDS", 10.0),
            http_timeout_seconds=get_float("HTTP_TIMEOUT_SECONDS", 60.0),
            listen_host=get("LISTEN_HOST", "127.0.0.1"),
            listen_port=get_int("LISTEN_PORT", 8080),
            ws_log_level=get("WS_LOG_LEVEL", "INFO").upper(),
            ws_backoff_initial_seconds=get_float("WS_BACKOFF_INITIAL_SECONDS", 1.0),
            ws_backoff_max_seconds=get_float("WS_BACKOFF_MAX_SECONDS", 30.0),
            ws_stale_after_seconds=get_float("WS_STALE_AFTER_SECONDS", 300.0),
            result_poll_enabled=get_bool("FEISHU_RESULT_POLL_ENABLED", False),
            result_poll_interval_seconds=get_float("FEISHU_RESULT_POLL_INTERVAL_SECONDS", 60.0),
            result_claim_timeout_seconds=get_float("FEISHU_RESULT_CLAIM_TIMEOUT_SECONDS", 600.0),
            log_level=get("LOG_LEVEL", "INFO").upper(),
        )


def redact(value: str, keep: int = 0) -> str:
    """Return a log-safe representation of a secret-ish value.

    ``keep=0`` (the default) reveals *nothing* -- not even a prefix or the
    length -- because a partial secret in a log is still a leaked secret.
    Pass ``keep=N`` only for identifiers that are not secret on their own,
    such as an app_id, where a short prefix helps correlate log lines.
    """
    if not value:
        return "<unset>"
    if keep <= 0 or len(value) <= keep:
        return "***"
    return value[:keep] + "*" * (len(value) - keep)
