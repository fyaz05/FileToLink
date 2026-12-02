"""The shared logger: non-blocking queue, rotating file, and console output.

Handlers write from a listener thread so logging never blocks the event loop.
"""

import atexit
import logging
import os
import queue
import sys
import tempfile
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler

from Thunder.utils.config_values import clean_env_str, load_config_env

load_config_env()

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

formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

first_warning: str | None = None
file_handler = None
for _candidate_dir in dict.fromkeys((LOG_DIR, _fallback_log_dir)):
    _candidate_file = os.path.join(_candidate_dir, "bot.txt")
    try:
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

__all__ = ["logger", "LOG_FILE"]
