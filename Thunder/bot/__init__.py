"""Primary client and shared workload tables."""

import os
import stat
import tempfile
from pathlib import Path

from pyrogram import Client
from Thunder.utils.config_values import clean_env_str
from Thunder.utils.logger import logger
from Thunder.vars import Var


def _probe_writable_dir(target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target):
        pass


def _assert_dir_mode(directory: Path, forbidden_mode: int) -> None:
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise OSError(f"fallback session path is not a directory: {directory}")
    if os.name != "nt" and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & forbidden_mode):
        raise OSError(f"fallback session directory is not private: {directory}")


def _ensure_private_dir(directory: Path, forbidden_mode: int) -> None:
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        pass
    else:
        if os.name != "nt":
            os.chmod(directory, 0o700)
    _assert_dir_mode(directory, forbidden_mode)


def _private_fallback_dir(target: Path) -> None:
    base = Path(tempfile.gettempdir())
    if target.is_relative_to(base) and target != base:
        current = base
        for part in target.relative_to(base).parts:
            current = current / part
            _ensure_private_dir(current, 0o077 if current == target else 0o022)
    else:
        _assert_dir_mode(target.parent, 0o022)
        _ensure_private_dir(target, 0o077)
    with tempfile.NamedTemporaryFile(dir=target):
        pass


_session_dir_raw, _ = clean_env_str(os.getenv("SESSION_DIR"), ".")
SESSION_DIR = Path(_session_dir_raw)
try:
    _probe_writable_dir(SESSION_DIR)
except OSError as exc:
    _fallback_session_dir = Path(tempfile.gettempdir()) / "thunder" / "sessions"
    try:
        _private_fallback_dir(_fallback_session_dir)
        logger.warning(
            "SESSION_DIR %s is not writable (%s); using %s",
            SESSION_DIR,
            exc,
            _fallback_session_dir,
        )
        SESSION_DIR = _fallback_session_dir
    except OSError:
        logger.warning("SESSION_DIR %s is not writable (%s)", SESSION_DIR, exc)

StreamBot = Client(
    name="Web Streamer",
    api_id=Var.API_ID,
    api_hash=Var.API_HASH,
    bot_token=Var.BOT_TOKEN,
    sleep_threshold=Var.SLEEP_THRESHOLD,
    workers=Var.WORKERS,
    max_concurrent_transmissions=1000,
    workdir=SESSION_DIR,
)

multi_clients = {}
work_loads = {}
# The bot's @username, known only once the primary client has connected.
# Access it through these two functions: importing the variable by name would
# freeze its import-time value in the caller.
_bot_username: str | None = None


def set_bot_username(username: str | None) -> None:
    global _bot_username
    _bot_username = username


def get_bot_username() -> str | None:
    return _bot_username
# Active clients that must not receive traffic but still need shutdown retries.
cleanup_registry = {}
# Boot-time identity kept for /doctor so it never re-derives a client's slot.
client_keys = {}
client_bot_ids = {}
