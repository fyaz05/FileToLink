"""Auto-tuned capacity defaults from configured token count."""

import os

from Thunder.utils import config_values
from Thunder.utils.config_values import (
    MULTI_TOKEN_KEY_RE,
    IntTooLargeError,
    clean_bot_token,
    parse_int,
    strip_matching_quotes,
)

MIN_STREAM_CAP = 16
MIN_READ_AHEAD = 64
READ_AHEAD_PER_TOKEN = 16
# Last auto value written; reloads recompute it (equal explicit values are rescaled).
_AUTO_READ_AHEAD: str | None = None


def configured_token_count() -> int:
    """Count the primary plus valid MULTI_TOKEN client slots."""
    primary, _ = clean_bot_token(os.getenv("BOT_TOKEN"), "")
    slots = 1 if primary else 0
    for key, value in os.environ.items():
        if MULTI_TOKEN_KEY_RE.match(key):
            token, _ = clean_bot_token(value, "")
            if token:
                slots += 1
    return max(1, slots)


def auto_stream_cap(token_count: int | None = None) -> int:
    count = configured_token_count() if token_count is None else token_count
    return max(MIN_STREAM_CAP, count)


def auto_read_ahead(token_count: int | None = None) -> int:
    count = configured_token_count() if token_count is None else token_count
    return max(MIN_READ_AHEAD, READ_AHEAD_PER_TOKEN * count)


def auto_env_int(name: str, auto_value: int, *, minimum: int | None = None) -> int:
    raw = strip_matching_quotes(os.getenv(name, ""))
    if not raw or raw.lower() == "auto":
        return auto_value
    try:
        return parse_int(raw, minimum=minimum)
    except IntTooLargeError:
        config_values.PROBLEMS.append(f"{name} is too large to parse as a whole number")
        return auto_value
    except ValueError as exc:
        msg = str(exc)
        if msg == "not an ASCII whole number":
            problem = f"{name} must be a whole number, not {raw!r}"
        else:
            problem = f"{name} {msg}, not {raw}"
        config_values.PROBLEMS.append(problem)
        return auto_value


def apply_auto_read_ahead() -> None:
    """Set WZGRAM_MAX_READ_AHEAD unless explicitly overridden, recomputing auto values."""
    global _AUTO_READ_AHEAD
    raw = os.getenv("WZGRAM_MAX_READ_AHEAD")
    cleaned = strip_matching_quotes(raw) if raw is not None else ""
    if cleaned and cleaned.lower() != "auto" and raw != _AUTO_READ_AHEAD:
        try:
            parsed = parse_int(cleaned, minimum=1)
        except IntTooLargeError:
            problem = "WZGRAM_MAX_READ_AHEAD is too large to parse as a whole number"
            if problem not in config_values.PROBLEMS:
                config_values.PROBLEMS.append(problem)
        except ValueError:
            problem = f"WZGRAM_MAX_READ_AHEAD must be a positive whole number, not {cleaned!r}"
            if problem not in config_values.PROBLEMS:
                config_values.PROBLEMS.append(problem)
        else:
            os.environ["WZGRAM_MAX_READ_AHEAD"] = str(parsed)
            _AUTO_READ_AHEAD = None
            return
    value = str(auto_read_ahead())
    os.environ["WZGRAM_MAX_READ_AHEAD"] = value
    _AUTO_READ_AHEAD = value
