
import time

StartMonotonic = time.monotonic()
__version__ = "2.5.7"


def uptime_seconds() -> float:
    """Seconds since process import, immune to wall-clock jumps."""
    return max(0.0, time.monotonic() - StartMonotonic)
