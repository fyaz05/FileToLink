
class InvalidHash(Exception):
    pass

class FileNotFound(Exception):
    pass

class StreamThrottled(Exception):
    """Telegram flood limit outlasted the stream budget; retry later."""

    def __init__(self, retry_after: int | float):
        super().__init__(f"Telegram asked to wait {retry_after}s")
        self.retry_after = retry_after
