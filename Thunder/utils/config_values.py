"""Parse config without importing Thunder; collect all problems with usable defaults."""

import base64
import io
import ipaddress
import logging
import os
import re
import sys
from collections.abc import Sequence

from dotenv import load_dotenv

PROBLEMS: list[str] = []
CORRECTIONS: list[str] = []
CONFIG_SOURCE_NOTES: list[str] = []
_CONFIG_ENV_B64_SET = False
_CONFIG_ENV_B64_LOADED = False
_CONFIG_LOADED = False

HEADER = "╠═════════════════ CHECKING CONFIGURATION ══════════════════╣"
FOOTER = "╚═══════════════════════════════════════════════════════════╝"

CONFIG_FILE = "config.env"
_SECRET_CONFIG_FILE = "/etc/secrets/config.env"

_TRUTHY = {"true", "1", "yes", "t", "y", "on", "enabled"}
_FALSY = {"false", "0", "no", "f", "n", "off", "disabled"}
_SCHEME = re.compile(r"^(?:https?|ftp)://", re.IGNORECASE)
_SEPARATORS = re.compile(r"[,\s;]+")
_BOT_TOKEN_RE = re.compile(r"[0-9]+:[A-Za-z0-9_-]{20,}(?=\s|$)")
_ASCII_INT_RE = re.compile(r"-?[0-9]+")
MULTI_TOKEN_KEY_RE = re.compile(r"^MULTI_TOKEN([0-9]+)$")


class ConfigError(ValueError):
    """Aggregate problems; ValueError keeps update.py probes compatible."""

    def __init__(self, problems: Sequence[str], corrections: Sequence[str] = ()):
        self.problems = list(problems)
        self.corrections = list(corrections)
        super().__init__("; ".join(self.problems))


def strip_matching_quotes(text: str) -> str:
    """Remove one matching quote pair only, then trim again."""
    stripped = text.strip()
    if len(stripped) >= 2 and stripped[0] in "\"'" and stripped[-1] == stripped[0]:
        stripped = stripped[1:-1].strip()
    return stripped


def clean_env_str(raw: str | None, default: str = "") -> tuple[str, bool]:
    """Strip outer whitespace and a matching quote pair; return (value_or_default, changed)."""
    if raw is None or not raw.strip():
        return default, False
    cleaned = strip_matching_quotes(raw)
    if not cleaned:
        return default, False
    return cleaned, cleaned != raw


def _strip_comment(text: str) -> tuple[str, bool]:
    """Drop trailing `#` comment text from a token candidate."""
    if "#" not in text:
        return text, False
    return text.split("#", 1)[0].strip(), True


def _find_closing_token_quote(stripped: str) -> int:
    """Find the closing quote of a wrapped token, ignoring quotes inside `#` comments."""
    quote = stripped[0]
    hash_pos = stripped.find("#", 1)
    search_end = hash_pos if hash_pos != -1 else len(stripped)
    closing = stripped.find(quote, 1, search_end)
    if closing != -1 or hash_pos == -1:
        return closing
    if stripped[-1] == quote:
        return len(stripped) - 1
    quotes_in_comment = 0
    pos = hash_pos + 1
    while (pos := stripped.find(quote, pos)) != -1:
        if (
            quote == "'"
            and pos > 0
            and pos + 1 < len(stripped)
            and stripped[pos - 1].isalnum()
            and stripped[pos + 1].isalnum()
        ):
            pos += 1
            continue
        if quotes_in_comment % 2 == 0 and (
            pos + 1 == len(stripped) or stripped[pos + 1].isspace() or stripped[pos + 1] == "#"
        ):
            return pos
        quotes_in_comment += 1
        pos += 1
    return -1


def _extract_token_candidate(stripped: str) -> tuple[str, bool]:
    """Unwrap matching quotes around a token candidate while stripping comments."""
    if len(stripped) < 2 or stripped[0] not in "\"'":
        return _strip_comment(stripped)

    closing = _find_closing_token_quote(stripped)
    if closing + 1 == len(stripped):
        return _strip_comment(stripped[1:closing].strip())
    if closing <= 0 or not (stripped[closing + 1].isspace() or stripped[closing + 1] == "#"):
        return _strip_comment(stripped)

    quoted_val, inner_commented = _strip_comment(stripped[1:closing].strip())
    tail = stripped[closing + 1:].strip()
    if tail.startswith("#"):
        return quoted_val, True

    tail, tail_commented = _strip_comment(tail)
    commented = inner_commented or tail_commented
    if _BOT_TOKEN_RE.match(quoted_val):
        return (quoted_val if not tail else f"{quoted_val} {tail}"), commented
    if commented:
        prefix = f"{stripped[0]}{quoted_val}{stripped[0]}" if inner_commented else stripped[:closing + 1]
        return f"{prefix} {tail}".strip(), True
    return stripped, False


def _clean_bot_token(raw: str | None, default: str = "") -> tuple[str, bool, bool]:
    """Unwrap quotes and drop trailing junk, returning (token, changed, extra_text_removed)."""
    if raw is None:
        return default, False, False
    stripped = raw.strip()
    if not stripped:
        return default, False, False

    text, commented = _extract_token_candidate(stripped)
    if not text:
        return default, commented, commented

    match = _BOT_TOKEN_RE.match(text)
    if match:
        token = match.group(0)
        extra = commented or token != text
        return token, extra or token != raw, extra
    return text, commented or text != raw, commented


def clean_bot_token(raw: str | None, default: str = "") -> tuple[str, bool]:
    """Unwrap quotes and drop trailing junk, returning (token, extra_text_removed).

    Only a leading token is kept: a comment can never replace the configured
    value with a different bot. Malformed values are left for Telegram to reject.
    """
    token, _changed, extra_text = _clean_bot_token(raw, default)
    return token, extra_text


def str_token_env(name: str, default: str = "") -> str:
    """Read a bot token env value and report any cleanup as a correction."""
    token, corrected, _extra_text = _clean_bot_token(os.getenv(name), default)
    if corrected:
        CORRECTIONS.append(name)
    return token


def parse_bool_env(raw: str | None, default: bool) -> tuple[bool | None, bool]:
    """Parse an optional boolean env value; return (parsed_or_none, corrected)."""
    if raw is None or not raw.strip():
        return default, False
    stripped = raw.strip()
    text = strip_matching_quotes(stripped).lower()
    if text in _TRUTHY or text in _FALSY:
        return (text in _TRUTHY), (raw != stripped or stripped.lower() != text)
    return None, False


def resolve_config_file() -> str:
    """Return CONFIG_FILE env override, local config.env, or container secret path."""
    explicit, _ = clean_env_str(os.getenv("CONFIG_FILE"), "")
    if explicit:
        return explicit
    if os.path.isfile(CONFIG_FILE):
        return CONFIG_FILE
    if os.name != "nt" and os.path.isfile(_SECRET_CONFIG_FILE):
        return _SECRET_CONFIG_FILE
    return CONFIG_FILE


def _load_config_env_b64() -> bool:
    """Decode CONFIG_ENV_B64 into the process environment without overriding it."""
    global _CONFIG_ENV_B64_SET, _CONFIG_ENV_B64_LOADED
    _CONFIG_ENV_B64_SET = False
    _CONFIG_ENV_B64_LOADED = False
    raw, _ = clean_env_str(os.getenv("CONFIG_ENV_B64"), "")
    if not raw:
        return False
    _CONFIG_ENV_B64_SET = True
    compact = "".join(raw.split())
    if "=" not in compact and len(compact) % 4 in (2, 3):
        compact += "=" * (4 - len(compact) % 4)
    try:
        decoded = base64.b64decode(compact, validate=True).decode("utf-8-sig")
        loaded = load_dotenv(stream=io.StringIO(decoded), override=False)
        _CONFIG_ENV_B64_LOADED = True
        return loaded
    except ValueError as exc:
        CONFIG_SOURCE_NOTES.append(f"CONFIG_ENV_B64 could not be decoded ({type(exc).__name__}); ignored")
        logging.getLogger(__name__).warning(
            "Ignoring CONFIG_ENV_B64 (%s); using process environment and config file only",
            type(exc).__name__,
        )
        return False


def ensure_config_env() -> bool:
    """Load config sources once per process; `load_config_env()` reruns the loaders."""
    global _CONFIG_LOADED
    if _CONFIG_LOADED:
        return False
    loaded = load_config_env()
    _CONFIG_LOADED = True
    return loaded


def load_config_env() -> bool:
    """Load optional config env sources without replacing process environment values."""
    CONFIG_SOURCE_NOTES.clear()
    loaded_b64 = _load_config_env_b64()
    # CONFIG_FILE may itself come from the decoded payload.
    config_path = resolve_config_file()
    try:
        loaded_file = load_dotenv(config_path, override=False, encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        CONFIG_SOURCE_NOTES.append(f"{config_path} could not be read ({type(exc).__name__}); ignored")
        logging.getLogger(__name__).warning(
            "Ignoring %s (%s); using process environment only",
            config_path,
            type(exc).__name__,
        )
        loaded_file = False
    from Thunder.utils.tuning import apply_auto_read_ahead

    apply_auto_read_ahead()
    return loaded_b64 or loaded_file


class IntTooLargeError(ValueError):
    """Raised when an integer string exceeds Python's digit conversion limit."""


def parse_int(raw: str, *, minimum: int | None = None,
              maximum: int | None = None) -> int:
    """Parse a strict ASCII integer and enforce optional bounds."""
    text = raw.strip()
    if not _ASCII_INT_RE.fullmatch(text):
        raise ValueError("not an ASCII whole number")
    max_digits = sys.get_int_max_str_digits()
    if max_digits and len(text.lstrip("+-")) > max_digits:
        raise IntTooLargeError("too large to parse as a whole number")
    value = int(text)
    if minimum is not None and value < minimum:
        raise ValueError(f"must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"must be at most {maximum}")
    return value


def env_name(name: str, old_name: str) -> str:
    """`name`, or `old_name` while only that one is set."""
    if not clean_env_str(os.getenv(name))[0] and clean_env_str(os.getenv(old_name))[0]:
        return old_name
    return name


def int_env(name: str, default: int, *, required: bool = False,
            minimum: int | None = None,
            maximum: int | None = None,
            expectation: str = "") -> int:
    raw = os.getenv(name, "")
    text = raw.strip()
    if not text:
        if required:
            PROBLEMS.append(f"{name} is not set")
        return default
    try:
        value = parse_int(text, minimum=minimum, maximum=maximum)
    except IntTooLargeError:
        PROBLEMS.append(f"{name} is too large to parse as a whole number")
        return default
    except ValueError as exc:
        msg = str(exc)
        if msg == "not an ASCII whole number":
            PROBLEMS.append(f"{name} must be a whole number, not {text!r}")
        else:
            PROBLEMS.append(f"{name} {expectation or msg}, not {text}".strip())
        return default
    return value


def bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    parsed, corrected = parse_bool_env(raw, default)
    if parsed is None:
        PROBLEMS.append(f"{name} must be True or False, not {(raw or '').strip()!r}")
        return default
    if corrected:
        CORRECTIONS.append(name)
    return parsed


def str_env(name: str, default: str = "") -> str:
    cleaned, corrected = clean_env_str(os.getenv(name), default)
    if corrected:
        CORRECTIONS.append(name)
    return cleaned


def int_set_env(name: str) -> set[int]:
    """Parse comma/semicolon-separated IDs without silently discarding them."""
    raw = os.getenv(name, "")
    if not raw.strip():
        return set()
    cleaned = strip_matching_quotes(raw)
    result: set[int] = set()
    rejected: list[str] = []
    too_large = 0
    for token in _SEPARATORS.split(cleaned):
        if not token:
            continue
        try:
            result.add(parse_int(token))
        except IntTooLargeError:
            too_large += 1
        except ValueError:
            rejected.append(token)
    if rejected:
        PROBLEMS.append(f"{name} has entries that are not numbers: {', '.join(rejected)}")
    if too_large:
        noun = "entry" if too_large == 1 else "entries"
        PROBLEMS.append(f"{name} has {too_large} {noun} too large to parse as whole numbers")
    if "," in cleaned or ";" in cleaned:
        CORRECTIONS.append(f"{name} (commas and semicolons read as separators)")
    return result


def mongo_uri_problem(uri: str) -> str | None:
    """Return a safe MongoDB URI syntax error without opening a connection."""
    if not uri:
        return None
    try:
        # Use PyMongo's no-I/O validator instead of public parse_uri(), which
        # performs DNS SRV/TXT lookups and would block or fail offline.
        from pymongo.uri_parser_shared import _validate_uri

        parsed = _validate_uri(uri, validate=True, warn=False, normalize=False)
    except Exception as exc:
        return (
            f"DATABASE_URL is malformed ({type(exc).__name__}); "
            "use a mongodb:// or mongodb+srv:// connection string"
        )
    if parsed["options"].get("w") == 0:
        return (
            "DATABASE_URL uses unacknowledged write concern (w=0); "
            "this application requires acknowledged database writes"
        )
    return None


def _valid_port(text: str) -> bool:
    if len(text) > 5 or not text.isascii() or not text.isdigit():
        return False
    try:
        parse_int(text, minimum=1, maximum=65535)
    except ValueError:
        return False
    return True


def is_valid_host(host: str) -> bool:
    if not host:
        return True
    if host.startswith("["):
        if not host.endswith("]") or "%" in host:
            return False
        try:
            ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            return False
        return True

    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return False
    candidate = ascii_host.removesuffix(".")
    if not candidate or len(candidate) > 253:
        return False
    labels = candidate.split(".")
    if all(label.isascii() and label.isdigit() for label in labels):
        if ascii_host.endswith("."):
            return False
        try:
            ipaddress.IPv4Address(candidate)
        except ValueError:
            return False
        return True
    for label in labels:
        if not 1 <= len(label) <= 63 or label.startswith("-") or label.endswith("-"):
            return False
        if not all(char.isalnum() or char in "-_" for char in label):
            return False
    return True


def normalise_host(raw: str) -> tuple[str, int | None, list[str]]:
    """Split host/port; return invalid input unchanged for aggregate reporting."""
    notes: list[str] = []
    text = strip_matching_quotes(raw)
    if text != raw.strip():
        notes.append("quotes and spaces")
    if _SCHEME.match(text):
        text = _SCHEME.sub("", text, count=1)
        notes.append("scheme")
    without_slash = text.rstrip("/")
    if without_slash != text:
        notes.append("trailing slash")
    text = without_slash

    if any(char in text for char in "/\\?#@") or any(char.isspace() for char in text):
        return text, None, notes

    if text.startswith("["):
        closing = text.find("]")
        if closing < 0 or "%" in text[:closing + 1]:
            return text, None, notes
        try:
            ipaddress.IPv6Address(text[1:closing])
        except ValueError:
            return text, None, notes
        remainder = text[closing + 1:]
        if not remainder:
            return text[:closing + 1], None, notes
        if not remainder.startswith(":") or not _valid_port(remainder[1:]):
            return text, None, notes
        return text[:closing + 1], int(remainder[1:]), notes

    host, separator, port = text.partition(":")
    if not is_valid_host(host):
        return text, None, notes
    if separator and not _valid_port(port):
        return text, None, notes
    return host, (int(port) if separator else None), notes


def render_config_error(exc: ConfigError, config_found: bool = True,
                        config_path: str | None = None) -> str:
    """Distinguish a missing config file from invalid values.

    Source labels reflect the most recent load_config_env() call.
    """
    lines = [HEADER]
    path = os.path.abspath(config_path or resolve_config_file())
    label = os.path.basename(path) or CONFIG_FILE
    if config_found:
        lines.append(f"   {label}: {path} (optional; environment values take precedence)")
    else:
        lines.append(f"   {label}: NOT FOUND")
        lines.append(f"   Looked in: {path}")
    if _CONFIG_ENV_B64_LOADED:
        lines.append("   CONFIG_ENV_B64: loaded (optional; direct environment variables take precedence)")
    elif _CONFIG_ENV_B64_SET:
        lines.append("   CONFIG_ENV_B64: set but could not be decoded; ignored")
    if not config_found and not _CONFIG_ENV_B64_LOADED:
        lines.append("   Values below came from the environment only.")
    if CONFIG_SOURCE_NOTES:
        lines.append("   Sources ignored:")
        lines.extend(f"     - {note}" for note in CONFIG_SOURCE_NOTES)
    lines.append("")
    lines.extend(f"   ✖ {problem}" for problem in exc.problems)
    if exc.corrections:
        lines.append("")
        lines.append(f"   ◎ Corrections: {', '.join(sorted(set(exc.corrections)))}.")
    lines.append("")
    lines.append(f"   ▶ {len(exc.problems)} problem{'s' if len(exc.problems) != 1 else ''} in configuration.")
    lines.append("   ✖ The bot did not start. Fix all of the above, then start it again.")
    lines.append(FOOTER)
    return "\n".join(lines)
