"""Environment configuration, validated at import."""


import ipaddress

from Thunder.utils.config_values import (
    CORRECTIONS,
    PROBLEMS,
    ConfigError,
    bool_env,
    env_name,
    int_env,
    int_set_env,
    is_valid_host,
    mongo_uri_problem,
    normalise_host,
    parse_int,
    str_env,
    str_token_env,
)
from Thunder.utils.logger import logger, redact_secrets
from Thunder.utils.public_host import resolve_public_host_source
from Thunder.utils.tuning import auto_env_int, auto_stream_cap

_MAX_TIMEOUT_SECONDS = 86_400 * 365
_MAX_TOKEN_TTL_HOURS = 8_760 * 10


def _sanitize_host_for_error(raw: str) -> str:
    """Strip any userinfo segment and redact configured secrets before echoing a host."""
    sanitized = raw
    if "@" in raw:
        scheme, sep, rest = raw.partition("://")
        if sep and "@" not in scheme:
            _auth, _at, host_part = rest.rpartition("@")
            sanitized = f"{scheme}://***@{host_part}"
        else:
            _auth, _at, host_part = raw.rpartition("@")
            sanitized = f"***@{host_part}"
    return redact_secrets(sanitized)


def _format_url_host(host: str) -> str:
    try:
        ipaddress.IPv6Address(host)
    except ValueError:
        return host
    return f"[{host}]"


class Var:
    API_ID: int = int_env("API_ID", 0, required=True, minimum=1)
    API_HASH: str = str_env("API_HASH")
    BOT_TOKEN: str = str_token_env("BOT_TOKEN")

    if not API_HASH:
        PROBLEMS.append("API_HASH is not set")
    if not BOT_TOKEN:
        PROBLEMS.append("BOT_TOKEN is not set")

    _database_name_key: str = env_name("DATABASE_NAME", "NAME")
    # Replace characters MongoDB rejects in a database name (pymongo InvalidName).
    DATABASE_NAME: str = "".join(
        char if char.isalnum() or char in "-_" else "_"
        for char in str_env(_database_name_key, "ThunderF2L")
    ) or "Thunder"
    if len(DATABASE_NAME.encode("utf-8")) >= 64:
        PROBLEMS.append(f"{_database_name_key} must produce a database name shorter than 64 UTF-8 bytes")

    SLEEP_THRESHOLD: int = int_env("SLEEP_THRESHOLD", 30, minimum=0, maximum=_MAX_TIMEOUT_SECONDS)
    WORKERS: int = int_env("WORKERS", 8, minimum=1)
    # Bounds peer resolution, message fetch and the first media chunk.
    OPERATION_SETUP_DEADLINE: int = int_env(
        "OPERATION_SETUP_DEADLINE", 360, minimum=1, maximum=_MAX_TIMEOUT_SECONDS)
    # Aborts a stream that makes no progress; not a total-download cap.
    STREAM_IDLE_TIMEOUT: int = int_env(
        "STREAM_IDLE_TIMEOUT", 60, minimum=1, maximum=_MAX_TIMEOUT_SECONDS)
    # Process-wide active stream cap; auto scales with token count; 0 disables it.
    MAX_CONCURRENT_STREAMS_TOTAL: int = auto_env_int(
        "MAX_CONCURRENT_STREAMS_TOTAL", auto_stream_cap(), minimum=0)
    # Bounds secondary client construction/start; 0 disables the bound.
    MAX_CONCURRENT_CLIENT_STARTUPS: int = int_env("MAX_CONCURRENT_CLIENT_STARTUPS", 4, minimum=0)

    # A channel id is always negative; a positive value would resolve to a user
    # chat, and every upload would fail with a confusing copy error.
    BIN_CHANNEL: int = int_env(
        "BIN_CHANNEL", 0, required=True, maximum=-1,
        expectation="must be a channel id such as -1001234567890")

    PORT: int = int_env("PORT", 8080, minimum=1, maximum=65535)
    BIND_ADDRESS: str = str_env("BIND_ADDRESS", "0.0.0.0")
    _bind_candidate: str = BIND_ADDRESS
    _bind_valid = False
    if _bind_candidate and "%" not in _bind_candidate and not any(char.isspace() for char in _bind_candidate):
        try:
            ipaddress.ip_address(_bind_candidate)
        except ValueError:
            _bind_valid = (
                not set(_bind_candidate).intersection("/\\?#@:")
                and is_valid_host(_bind_candidate)
            )
        else:
            _bind_valid = True
    if not _bind_valid:
        PROBLEMS.append(
            f"BIND_ADDRESS {_sanitize_host_for_error(BIND_ADDRESS)!r} "
            "must be a valid host or IP address without a port"
        )
    PING_INTERVAL: int = int_env("PING_INTERVAL", 840, minimum=1, maximum=_MAX_TIMEOUT_SECONDS)
    # 0 disables the post-boot channel watcher.
    CHANNEL_WATCH_INTERVAL: int = int_env(
        "CHANNEL_WATCH_INTERVAL", 3600, minimum=0, maximum=_MAX_TIMEOUT_SECONDS)
    HIDE_PORT: bool = bool_env(env_name("HIDE_PORT", "NO_PORT"), True)

    OWNER_ID: int = int_env("OWNER_ID", 0, minimum=0)

    _fqdn_raw: str = str_env("FQDN")
    _fqdn_host, _fqdn_port, _fqdn_notes = normalise_host(_fqdn_raw)
    FQDN, FQDN_PORT, _platform_name, _platform_raw, platform_used = resolve_public_host_source(
        _fqdn_host, _fqdn_port, BIND_ADDRESS
    )
    HAS_SSL: bool = bool_env("HAS_SSL", True)
    PROTOCOL: str = "https" if HAS_SSL else "http"
    # An explicit FQDN port is public and wins over the bind port.
    _public_port: int | None = FQDN_PORT or (None if HIDE_PORT else PORT)
    PORT_SEGMENT: str = f":{_public_port}" if _public_port else ""
    URL: str = f"{PROTOCOL}://{_format_url_host(FQDN)}{PORT_SEGMENT}/"

    if _fqdn_notes:
        CORRECTIONS.append(f"FQDN ({', '.join(_fqdn_notes)})")

    configured_invalid = bool(_fqdn_raw) and (
        not _fqdn_host or (FQDN == _fqdn_host and not is_valid_host(_fqdn_host))
    )
    platform_invalid = bool(platform_used and FQDN and not is_valid_host(FQDN))
    if configured_invalid:
        PROBLEMS.append(
            f"FQDN {_sanitize_host_for_error(_fqdn_raw)!r} is not a valid host or host:port. "
            "Use a host name or bracketed IPv6 address with an optional numeric "
            "port (1–65535), without a path.")
    if platform_invalid:
        PROBLEMS.append(
            f"{_platform_name or 'platform host'} {_sanitize_host_for_error(_platform_raw or '')!r} "
            "is not a valid host or host:port. "
            "Use a host name or bracketed IPv6 address with an optional numeric "
            "port (1–65535), without a path.")

    SET_COMMANDS: bool = bool_env("SET_COMMANDS", True)

    DATABASE_URL: str = str_env("DATABASE_URL")

    if not DATABASE_URL:
        PROBLEMS.append("DATABASE_URL is not set")
    else:
        database_uri_problem = mongo_uri_problem(DATABASE_URL)
        if database_uri_problem:
            PROBLEMS.append(database_uri_problem)

    MAX_BATCH_FILES: int = int_env("MAX_BATCH_FILES", 50, minimum=1)

    CHANNEL_LINKS: bool = bool_env(env_name("CHANNEL_LINKS", "CHANNEL"), False)

    BANNED_CHANNELS: set[int] = int_set_env("BANNED_CHANNELS")

    MULTI_CLIENT: bool = False

    FORCE_CHANNEL_ID: int | None = None
    FORCE_CHANNEL_PROBLEM: str = ""

    force_channel_env: str = str_env("FORCE_CHANNEL_ID")

    if force_channel_env:
        # Invalid optional config disables the feature with a warning.
        try:
            FORCE_CHANNEL_ID = parse_int(force_channel_env, maximum=-1)
        except ValueError:
            FORCE_CHANNEL_ID = None
        if FORCE_CHANNEL_ID is None:
            FORCE_CHANNEL_PROBLEM = (
                f"FORCE_CHANNEL_ID must be a channel id such as -1001234567890, "
                f"not {force_channel_env!r}. Force-subscribe is off until it is fixed.")

    TOKEN_ENABLED: bool = bool_env("TOKEN_ENABLED", False)
    TOKEN_TTL_HOURS: int = int_env("TOKEN_TTL_HOURS", 24, minimum=1, maximum=_MAX_TOKEN_TTL_HOURS)

    SHORTEN_TOKEN_LINKS: bool = bool_env(env_name("SHORTEN_TOKEN_LINKS", "SHORTEN_ENABLED"), False)
    SHORTEN_MEDIA_LINKS: bool = bool_env("SHORTEN_MEDIA_LINKS", False)
    URL_SHORTENER_API_KEY: str = str_env("URL_SHORTENER_API_KEY")
    URL_SHORTENER_SITE: str = str_env("URL_SHORTENER_SITE")

    GLOBAL_RATE_LIMIT: bool = bool_env("GLOBAL_RATE_LIMIT", False)
    MAX_GLOBAL_REQUESTS_PER_MINUTE: int = int_env("MAX_GLOBAL_REQUESTS_PER_MINUTE", 4, minimum=1)

    RATE_LIMIT_ENABLED: bool = bool_env("RATE_LIMIT_ENABLED", False)
    MAX_FILES_PER_PERIOD: int = int_env("MAX_FILES_PER_PERIOD", 2, minimum=1)
    RATE_LIMIT_PERIOD_MINUTES: int = int_env("RATE_LIMIT_PERIOD_MINUTES", 1, minimum=1)
    MAX_QUEUE_SIZE: int = int_env("MAX_QUEUE_SIZE", 100, minimum=1)
    MAX_QUEUE_PER_USER: int = int_env("MAX_QUEUE_PER_USER", 10, minimum=1)

    # Raised once, after every value has been looked at, so the report is complete.
    if PROBLEMS:
        logger.critical("%d configuration problem(s); see the startup report", len(PROBLEMS))
        raise ConfigError(PROBLEMS, CORRECTIONS)
