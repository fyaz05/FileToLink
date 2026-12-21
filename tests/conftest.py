"""Shared fixtures for the Thunder test suite."""
import atexit
import os
import shutil
import sys
import tempfile

import pytest

# Var validates required configuration at import time, so set placeholders
# before any Thunder module is imported. Tests never reach the network.
os.environ.setdefault("API_ID", "123456")
os.environ.setdefault("API_HASH", "0123456789abcdef0123456789abcdef")
os.environ.setdefault("BOT_TOKEN", "123456:AA" + "x" * 30)
os.environ.setdefault("BIN_CHANNEL", "-1001234567890")
os.environ.setdefault("OWNER_ID", "123456")
os.environ.setdefault("DATABASE_URL", "mongodb://localhost:27017/thunder_test")
os.environ.setdefault("NAME", "thunder_test")

# Isolate logs, sessions, and config from the repo and host.
_test_state_dir = tempfile.mkdtemp(prefix="thunder_test_state_")
os.environ.setdefault("CONFIG_FILE", os.path.join(_test_state_dir, "missing.env"))
os.environ["LOG_DIR"] = os.path.join(_test_state_dir, "logs")
os.environ["SESSION_DIR"] = os.path.join(_test_state_dir, "sessions")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _cleanup_test_state_dir() -> None:
    logger_mod = sys.modules.get("Thunder.utils.logger")
    if logger_mod is not None:
        for target, action in ((logger_mod.listener, "stop"), (logger_mod.file_handler, "close")):
            if target is not None:
                try:
                    getattr(target, action)()
                except Exception:
                    pass
    shutil.rmtree(_test_state_dir, ignore_errors=True)


atexit.register(_cleanup_test_state_dir)


@pytest.fixture(autouse=True)
def clean_workloads():
    """Every test starts and ends with empty workload and selection state."""
    def reset_state():
        bot_mod = sys.modules.get("Thunder.bot")
        if bot_mod is not None:
            bot_mod.work_loads.clear()
            bot_mod.multi_clients.clear()
            bot_mod.cleanup_registry.clear()
            bot_mod.client_keys.clear()
            bot_mod.client_bot_ids.clear()
            bot_mod.work_loads[0] = 0
        stream_routes = sys.modules.get("Thunder.server.stream_routes")
        if stream_routes is not None:
            stream_routes.streamers.clear()
            stream_routes.reset_selection_state()
        rate_limiter_mod = sys.modules.get("Thunder.utils.rate_limiter")
        if rate_limiter_mod is not None:
            rate_limiter_mod.rate_limiter.invalidate_auth_cache()
        database_mod = sys.modules.get("Thunder.utils.database")
        if database_mod is not None and hasattr(database_mod.db, "invalidate_ban_cache"):
            database_mod.db.invalidate_ban_cache()
        force_channel_mod = sys.modules.get("Thunder.utils.force_channel")
        member_cache = getattr(force_channel_mod, "_member_cache", None)
        if member_cache is not None:
            member_cache.clear()
        render_mod = sys.modules.get("Thunder.utils.render_template")
        fallback_pages = getattr(render_mod, "_fallback_pages", None)
        if fallback_pages is not None:
            fallback_pages.clear()

    reset_state()
    yield
    reset_state()
