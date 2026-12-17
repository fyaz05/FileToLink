"""Auto-tuned capacity defaults from configured token count."""

import os
import re

from Thunder.utils.config_values import clean_bot_token, int_env

_MULTI_TOKEN_KEY = re.compile(r"^MULTI_TOKEN\d+$")
MIN_STREAM_CAP = 16
MIN_READ_AHEAD = 64
READ_AHEAD_PER_TOKEN = 16
_auto_read_ahead: str | None = None


def configured_token_count() -> int:
    """Count distinct configured tokens, including primary."""
    tokens: set[str] = set()
    primary, _ = clean_bot_token(os.getenv("BOT_TOKEN"), "")
    if primary:
        tokens.add(primary)
    for key, value in os.environ.items():
        if _MULTI_TOKEN_KEY.match(key):
            token, _ = clean_bot_token(value, "")
            if token:
                tokens.add(token)
    return max(1, len(tokens))


def auto_stream_cap(token_count: int | None = None) -> int:
    count = configured_token_count() if token_count is None else token_count
    return max(MIN_STREAM_CAP, count)


def auto_read_ahead(token_count: int | None = None) -> int:
    count = configured_token_count() if token_count is None else token_count
    return max(MIN_READ_AHEAD, READ_AHEAD_PER_TOKEN * count)


def auto_env_int(name: str, auto_value: int, *, minimum: int | None = None) -> int:
    raw = os.getenv(name, "").strip()
    if not raw or raw.lower() == "auto":
        return auto_value
    return int_env(name, auto_value, minimum=minimum)


def apply_auto_read_ahead() -> None:
    """Set WZGRAM_MAX_READ_AHEAD unless explicitly configured."""
    global _auto_read_ahead
    raw = os.getenv("WZGRAM_MAX_READ_AHEAD")
    cleaned = raw.strip() if raw is not None else ""
    if cleaned and cleaned.lower() != "auto" and cleaned != _auto_read_ahead:
        _auto_read_ahead = None
        if not re.fullmatch(r"[0-9]+", cleaned) or int(cleaned) <= 0:
            from Thunder.utils import config_values

            problem = (
                f"WZGRAM_MAX_READ_AHEAD must be a positive whole number, not {cleaned!r}")
            if problem not in config_values.PROBLEMS:
                config_values.PROBLEMS.append(problem)
            value = str(auto_read_ahead())
            _auto_read_ahead = value
            os.environ["WZGRAM_MAX_READ_AHEAD"] = value
        return
    value = str(auto_read_ahead())
    _auto_read_ahead = value
    os.environ["WZGRAM_MAX_READ_AHEAD"] = value
