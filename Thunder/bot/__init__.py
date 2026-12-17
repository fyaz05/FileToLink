"""Primary client and shared workload tables."""

import os
import tempfile
from pathlib import Path

from Thunder.utils.config_values import clean_env_str, ensure_config_env

# wzgram reads WZGRAM_MAX_READ_AHEAD when pyrogram.client is imported.
ensure_config_env()

from pyrogram import Client  # noqa: E402

from Thunder.utils.logger import logger, prepare_private_fallback_dir  # noqa: E402
from Thunder.vars import Var  # noqa: E402


def _probe_writable_dir(target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target):
        pass


def _private_fallback_dir(target: Path) -> None:
    prepare_private_fallback_dir(target, Path(tempfile.gettempdir()))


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
# Active clients that must not receive traffic but still need shutdown retries.
cleanup_registry = {}
# Boot-time identity kept for /doctor so it never re-derives a client's slot.
client_keys = {}
client_bot_ids = {}
