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

from Thunder.utils.config_values import clean_env_str, ensure_config_env

ensure_config_env()

_default_log_dir = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs"
)
_fallback_log_dir = os.path.join(tempfile.gettempdir(), "thunder", "logs")
LOG_DIR, _ = clean_env_str(os.getenv("LOG_DIR"), _default_log_dir)
LOG_FILE = os.path.join(LOG_DIR, "bot.txt")

logging._srcfile = None
logging.logThreads = False
logging.logProcesses = False

log_queue = queue.Queue(maxsize=10000)


@lru_cache(maxsize=4)
def _database_secrets(uri: str) -> frozenset[str]:
    """Credential fragments of one connection string."""
    _scheme, separator, rest = uri.partition("://")
    if not separator:
        return frozenset()
    # Isolate the authority first: "@" may legitimately appear in the path
    # or query (for example ?appName=bot@prod). A raw "#" is kept because
    # MongoDB passwords may contain it.
    authority = rest.split("/", 1)[0].split("?", 1)[0]
    userinfo, at, _host = authority.rpartition("@")
    if not at or not userinfo:
        return frozenset()
    user, colon, password = userinfo.partition(":")
    if not colon:
        # A bare username is not a credential; redacting it would mangle
        # ordinary words such as "admin" in every log line.
        return frozenset()
    secrets = {userinfo}
    # Match PyMongo's own decoding (unquote_plus) so space-encoded passwords
    # are covered in both raw and decoded form.
    for candidate in (password, unquote_plus(password)):
        if candidate:
            secrets.add(candidate)
    return frozenset(secrets)


def redact_secrets(text: str) -> str:
    """Hide configured database credentials, including inside tracebacks."""
    secrets = _database_secrets(os.getenv("DATABASE_URL", "").strip())
    for secret in sorted(secrets, key=len, reverse=True):
        if len(secret) >= 4:
            text = text.replace(secret, "***")
        else:
            # Short secrets must not mangle every word that contains them;
            # redact them only as standalone tokens.
            text = re.sub(
                rf"(?<![0-9A-Za-z]){re.escape(secret)}(?![0-9A-Za-z])", "***", text)
    return text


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
            os.makedirs(_candidate_dir, exist_ok=True)
        file_handler = RotatingFileHandler(
            _candidate_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        file_handler.setFormatter(formatter)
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

listener = QueueListener(log_queue, *handlers, respect_handler_level=True)
listener.start()

logger = logging.getLogger("ThunderBot")
logger.setLevel(logging.INFO)
logger.propagate = False
logger.addHandler(QueueHandler(log_queue))

if file_handler is None:
    logger.warning("File logging disabled; no writable log directory found")
elif first_warning is not None:
    logger.warning("%s; using %s", first_warning, LOG_DIR)

atexit.register(listener.stop)

__all__ = ["LOG_FILE", "logger"]
