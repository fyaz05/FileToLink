import time

from Thunder.utils.config_values import ensure_config_env

StartMonotonic = time.monotonic()
__version__ = "2.6.8"

# Normalize auto tuning before any submodule imports wzgram.
ensure_config_env()


def uptime_seconds() -> float:
    """Seconds since process import, immune to wall-clock jumps."""
    return max(0.0, time.monotonic() - StartMonotonic)
