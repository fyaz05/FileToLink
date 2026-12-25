"""Collapse warnings that repeat in bulk into one summary per window."""

import logging
import re
import time
from collections.abc import Callable

WINDOW_SECONDS = 60.0

# wzgram warnings logged once per connection or chunk, by summary label.
_TELEGRAM = {
    "connections closed": re.compile(r"Connection closed by the server$"),
    "flood waits": re.compile(r'\[(?P<bot>.+)\] Waiting for (?P<wait>\d+) seconds .*"upload\.GetFile"'),
    "retries": re.compile(r'\[.+\] Retrying "upload\.GetFile" '),
    "failed connections": re.compile(r"Connection failed! Trying again"),
    "session start retries": re.compile(r"Session start attempt \d+ "),
    "short media pools": re.compile(r"Media pool for DC \d+ is short"),
}
# Warnings grouped only with exact copies of themselves.
_REPEATED = re.compile(
    r"Unable to connect due to network issues|Server sent transport error: "
    r"|Stream refused: |Queue full, request for user |Queue limit reached, request for user ")
_LOGGERS = frozenset({
    "ThunderBot", "pyrogram.client", "pyrogram.session.session", "pyrogram.connection.connection"})


class LogGrouper:
    """Pass the first warning of each kind and count the rest. Not thread-safe."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._ends_at: float | None = None
        # label or exact message -> repeats held back in this window
        self._held: dict[str, int] = {}
        self._bots: set[str] = set()
        self._max_wait = 0

    def remaining(self) -> float | None:
        """Seconds until the window ends; None when none is open."""
        return None if self._ends_at is None else max(0.0, self._ends_at - self._clock())

    def admit(self, record: logging.LogRecord) -> bool:
        """Return whether to log `record`, whose message must already be formatted."""
        if record.levelno != logging.WARNING or record.name not in _LOGGERS:
            return True
        kind = self._kind(str(record.msg))
        if kind is None:
            return True
        if self._ends_at is None:
            self._ends_at = self._clock() + WINDOW_SECONDS
        first = kind not in self._held
        self._held[kind] = 0 if first else self._held[kind] + 1
        return first

    def _kind(self, message: str) -> str | None:
        for label, pattern in _TELEGRAM.items():
            if match := pattern.match(message):
                if label == "flood waits":
                    self._bots.add(match["bot"])
                    self._max_wait = max(self._max_wait, int(match["wait"]))
                return label
        return message if _REPEATED.match(message) else None

    def flush(self) -> list[logging.LogRecord]:
        """End the window and return its summaries. Kinds that repeated stay held back."""
        elapsed = WINDOW_SECONDS - (self.remaining() or 0.0)
        repeated = {kind: count for kind, count in self._held.items() if count}
        telegram = [f"{label}: {repeated[label]}" for label in _TELEGRAM if label in repeated]
        if "flood waits" in repeated:
            telegram.append(f"longest wait: {self._max_wait}s, bots waiting: {len(self._bots)}")
        lines = [f"{kind} ({count} more in {elapsed:.0f}s)"
                 for kind, count in repeated.items() if kind not in _TELEGRAM]
        if telegram:
            lines.append(f"Telegram repeats, last {elapsed:.0f}s: {', '.join(telegram)}")
        self._held = dict.fromkeys(repeated, 0)
        self._bots.clear()
        self._max_wait = 0
        self._ends_at = self._clock() + WINDOW_SECONDS if repeated else None
        return [
            logging.LogRecord("ThunderBot", logging.WARNING, "", 0, line, None, None) for line in lines]
