"""Restart the process after a normal shutdown."""

import contextlib
import os
import queue
import shutil
import sys
from collections.abc import Callable
from pathlib import Path

from Thunder.utils.logger import listener

_stop: Callable[[], object] | None = None
_requested = False


def arm(stop: Callable[[], object] | None) -> None:
    """Register how to begin the shutdown that a restart request needs; None refuses requests."""
    global _stop
    _stop = stop


def request_restart() -> bool:
    """Begin shutdown, after which __main__ restarts; False when the bot cannot be stopped."""
    global _requested
    if _stop is None:
        return False
    _requested = True
    _stop()
    return True


def cancel_restart() -> None:
    """Being told to stop wins over an earlier /restart."""
    global _requested
    _requested = False


def restart_requested() -> bool:
    return _requested


def _flush_for_exec() -> None:
    """Drain queued logs and stdio buffers before os.execv replaces this process."""
    with contextlib.suppress(queue.Full):  # Losing log lines beats staying down.
        listener.stop()
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()


def exec_restart() -> None:
    """Replace the process via thunder.sh, which also updates, else Python directly."""
    repo_dir = Path(__file__).resolve().parents[2]
    script = repo_dir / "thunder.sh"
    bash = shutil.which("bash")
    extra_args = sys.argv[1:]
    os.chdir(repo_dir)
    _flush_for_exec()
    if os.name != "nt" and bash and script.is_file():
        os.execv(bash, ["bash", str(script), *extra_args])
    os.execv(sys.executable, [sys.executable, "-m", "Thunder", *extra_args])
