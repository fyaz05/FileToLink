"""The shared logger: non-blocking queue, rotating file, and console output.

Handlers write from a listener thread so logging never blocks the event loop.
"""

import atexit
import logging
import os
import queue
import re
import stat
import sys
import tempfile
from functools import lru_cache
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from pathlib import Path
from urllib.parse import unquote_plus

from Thunder.utils.config_values import clean_bot_token, clean_env_str
from Thunder.utils.log_groups import LogGrouper

_default_log_dir = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs"
)
_fallback_log_dir = os.path.join(tempfile.gettempdir(), "thunder", "logs")
LOG_DIR, _ = clean_env_str(os.getenv("LOG_DIR"), _default_log_dir)
LOG_FILE = os.path.join(LOG_DIR, "bot.txt")

_SECRET_ENV_KEYS = ("API_HASH", "URL_SHORTENER_API_KEY", "CONFIG_ENV_B64")
_SENSITIVE_URI_PARAMS = (
    "session_token",
    "aws_session_token",
    "tlscertificatekeyfilepassword",
)
_SENSITIVE_PARAM_RE = re.compile(
    r"(?i)\b(?:" + "|".join(_SENSITIVE_URI_PARAMS) + r")\s*[:=]\s*([^&#;]+)"
)

logging._srcfile = None
logging.logThreads = False
logging.logProcesses = False

log_queue = queue.Queue(maxsize=10000)
SENTINEL_TIMEOUT_SECONDS = 5.0


class _Listener(QueueListener):
    """Write queued records, grouping bulk repeats.

    Grouping happens here, not in a logger filter or level: custom_dl reads wzgram's flood
    warnings as they are logged.
    """

    def __init__(self, records: queue.Queue, *handlers: logging.Handler) -> None:
        super().__init__(records, *handlers, respect_handler_level=True)
        self._records = records
        self._grouper = LogGrouper()

    def dequeue(self, block: bool) -> logging.LogRecord:
        while True:
            if self._grouper.remaining() == 0:
                self._write_summaries()
            try:
                return self._records.get(block, self._grouper.remaining())
            except queue.Empty:
                continue

    def handle(self, record: logging.LogRecord) -> None:
        if self._grouper.admit(record):
            super().handle(record)

    def _write_summaries(self) -> None:
        for record in self._grouper.flush():
            super().handle(record)

    def stop(self) -> None:
        super().stop()
        self._write_summaries()

    def enqueue_sentinel(self) -> None:
        """Wait for room; the default raises queue.Full at once."""
        self._records.put(None, timeout=SENTINEL_TIMEOUT_SECONDS)


def _looks_like_mongo_host(segment: str) -> bool:
    """Return whether text after '@' resembles a MongoDB host list."""
    host_part = segment.split("/", 1)[0].split("?", 1)[0]
    if (
        not host_part
        or any(ch in host_part for ch in "=&;")
        or any(ch.isspace() for ch in host_part)
    ):
        return False
    return all(
        bool(item) and (
            bool(re.fullmatch(r"[^/:?#]+:[0-9]+", item))
            if (":" in item and not (item.startswith("[") and "]" in item))
            else ("." in item or (item.startswith("[") and "]" in item))
        )
        for item in host_part.split(",")
    )


@lru_cache(maxsize=4)
def _database_secrets(uri: str) -> frozenset[str]:
    """Credential fragments of one connection string."""
    _scheme, separator, rest = uri.partition("://")
    if not separator:
        return frozenset()
    secrets: set[str] = set()
    # Check authority (before /, ?, #) first so '@' in paths/queries stays out of userinfo;
    # fall back only for unescaped separators in a password.
    authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
    has_query = "?" in rest
    query = rest.partition("?")[2] if has_query else ""
    userinfo, at, _host = authority.rpartition("@")
    if not at and not _looks_like_mongo_host(authority):
        candidate_userinfo, candidate_at, candidate_host = rest.rpartition("@")
        if (
            candidate_at
            and _looks_like_mongo_host(candidate_host)
            and "=" not in candidate_userinfo.partition("?")[2]
        ):
            userinfo, at = candidate_userinfo, candidate_at
    if at and userinfo:
        _user, colon, password = userinfo.partition(":")
        if colon:
            # A bare username is not a credential; redacting it would mangle
            # ordinary words such as "admin" in every log line.
            secrets.add(userinfo)
            # Match PyMongo's own decoding (unquote_plus) so space-encoded
            # passwords are covered in both raw and decoded form.
            for candidate in (password, unquote_plus(password)):
                if candidate:
                    secrets.add(candidate)
    if has_query:
        for match in _SENSITIVE_PARAM_RE.finditer(query):
            value = match.group(1).strip()
            for candidate in (value, unquote_plus(value)):
                if candidate:
                    secrets.add(candidate)
    return frozenset(secrets)


def _secret_env_snapshot() -> tuple[tuple[str, str], ...]:
    items: list[tuple[str, str]] = []
    db_url = os.getenv("DATABASE_URL", "").strip()
    if db_url:
        items.append(("DATABASE_URL", db_url))
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if bot_token:
        items.append(("BOT_TOKEN", bot_token))
    for key in _SECRET_ENV_KEYS:
        value = os.getenv(key, "").strip()
        if value:
            items.append((key, value))
    for key, raw in os.environ.items():
        if key.startswith("MULTI_TOKEN"):
            value = raw.strip()
            if value:
                items.append((key, value))
    return tuple(sorted(items))


@lru_cache(maxsize=8)
def _compile_redactor(
    snapshot: tuple[tuple[str, str], ...],
) -> re.Pattern[str] | None:
    secrets: set[str] = set()
    for key, value in snapshot:
        if key == "DATABASE_URL":
            secrets.update(_database_secrets(value))
        elif key == "BOT_TOKEN" or key.startswith("MULTI_TOKEN"):
            cleaned, _ = clean_bot_token(value, "")
            for candidate in (value, cleaned):
                if candidate:
                    secrets.add(candidate)
        else:
            cleaned, _ = clean_env_str(value, "")
            for candidate in (value, cleaned):
                if candidate:
                    secrets.add(candidate)
    if not secrets:
        return None
    parts: list[str] = []
    for secret in sorted(secrets, key=len, reverse=True):
        if len(secret) >= 4:
            parts.append(re.escape(secret))
        else:
            # Short secrets must not mangle every word that contains them;
            # redact them only as standalone tokens.
            parts.append(rf"(?<![0-9A-Za-z]){re.escape(secret)}(?![0-9A-Za-z])")
    return re.compile("|".join(parts))


def redact_secrets(text: str) -> str:
    """Hide configured credentials and tokens, including inside tracebacks."""
    pattern = _compile_redactor(_secret_env_snapshot())
    if pattern is None:
        return text
    return pattern.sub("***", text)


class RedactingFormatter(logging.Formatter):
    """Format first, so credentials are stripped from messages and tracebacks alike."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


formatter = RedactingFormatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

first_warning: str | None = None


def _assert_dir_mode(directory: Path, forbidden_mode: int) -> None:
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise OSError(f"fallback directory is not a directory: {directory}")
    if os.name != "nt" and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & forbidden_mode):
        raise OSError(f"fallback directory is not private: {directory}")


def _ensure_private_dir(directory: Path, forbidden_mode: int) -> None:
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        pass
    else:
        if os.name != "nt":
            os.chmod(directory, 0o700)
    _assert_dir_mode(directory, forbidden_mode)


def probe_writable_dir(target: Path) -> None:
    """Ensure target exists and is writable by creating a temporary file."""
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target):
        pass


def _ensure_private_dir_tree(target: Path) -> None:
    """Create missing directories with mode 0o700 without touching existing ones."""
    missing: list[Path] = []
    current = target
    while not current.exists() and not current.is_symlink() and current != current.parent:
        missing.append(current)
        current = current.parent
    if current.is_symlink() and not current.is_dir():
        raise OSError(f"log directory path is a dangling symlink: {current}")
    for directory in reversed(missing):
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            if directory.is_symlink() or not directory.is_dir():
                raise
            continue
        if os.name != "nt":
            info = os.lstat(directory)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                raise OSError(f"log directory is not a directory owned by current user: {directory}")
            os.chmod(directory, 0o700)


def prepare_private_fallback_dir(target: Path, base: Path | None = None) -> None:
    """Create and validate a private temp fallback tree independent of umask."""
    root = Path(tempfile.gettempdir()) if base is None else base
    if target.is_relative_to(root) and target != root:
        current = root
        for part in target.relative_to(root).parts:
            current = current / part
            _ensure_private_dir(current, 0o077 if current == target else 0o022)
    else:
        _assert_dir_mode(target.parent, 0o022)
        _ensure_private_dir(target, 0o077)
    with tempfile.NamedTemporaryFile(dir=target):
        pass


file_handler = None
for _candidate_dir in dict.fromkeys((LOG_DIR, _fallback_log_dir)):
    _candidate_file = os.path.join(_candidate_dir, "bot.txt")
    try:
        if _candidate_dir == _fallback_log_dir:
            prepare_private_fallback_dir(Path(_candidate_dir))
        else:
            _ensure_private_dir_tree(Path(_candidate_dir))
        candidate = RotatingFileHandler(
            _candidate_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        try:
            if os.name != "nt":
                info = os.lstat(_candidate_file)
                if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid():
                    os.chmod(_candidate_file, 0o600)
            candidate.setFormatter(formatter)
        except OSError:
            candidate.close()
            raise
        file_handler = candidate
        LOG_DIR = _candidate_dir
        LOG_FILE = _candidate_file
        break
    except OSError as exc:
        if first_warning is None:
            first_warning = f"LOG_DIR {_candidate_dir} is not writable ({exc}); falling back"

handlers: list[logging.Handler] = []
if file_handler is not None:
    handlers.append(file_handler)

_console_stream = sys.__stdout__ or sys.__stderr__
if _console_stream is not None:
    console_handler = logging.StreamHandler(stream=_console_stream)
    console_handler.setFormatter(formatter)
    if hasattr(console_handler.stream, "reconfigure"):
        console_handler.stream.reconfigure(encoding="utf-8", errors="replace")
    handlers.append(console_handler)

listener = _Listener(log_queue, *handlers)
listener.start()

logger = logging.getLogger("ThunderBot")
logger.setLevel(logging.INFO)
logger.propagate = False
_queue_handler = QueueHandler(log_queue)
logger.addHandler(_queue_handler)
# Library warnings and errors (wzgram, aiohttp, asyncio) get the same file and redaction.
logging.getLogger().addHandler(_queue_handler)

if file_handler is None:
    logger.warning("File logging disabled; no writable log directory found")
elif first_warning is not None:
    logger.warning("%s; using %s", first_warning, LOG_DIR)

atexit.register(listener.stop)

__all__ = ["LOG_FILE", "logger"]
