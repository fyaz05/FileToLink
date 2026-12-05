
class InvalidHash(Exception):
    pass

class FileNotFound(Exception):
    pass

class StreamRetryable(Exception):
    """The file exists but cannot be served right now; retry after the given delay."""

    def __init__(self, retry_after: int | float, message: str | None = None):
        super().__init__(message or f"retry after {retry_after}s")
        self.retry_after = retry_after


class StreamThrottled(StreamRetryable):
    """Telegram flood limit outlasted the stream budget; retry later."""

    def __init__(self, retry_after: int | float):
        super().__init__(retry_after, f"Telegram asked to wait {retry_after}s")
