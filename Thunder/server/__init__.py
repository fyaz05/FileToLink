
import logging

from aiohttp import web
from aiohttp.http_exceptions import BadHttpMessage

from .exceptions import ShortTransfer


def __getattr__(name):
    # Lazy: a module-level import closes the file_properties -> server -> stream_routes cycle.
    if name == "routes":
        from .stream_routes import routes as _routes
        return _routes
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _trim_server_errors(record: logging.LogRecord) -> bool:
    """Drop errors already logged, and shorten malformed requests to one line."""
    error = record.exc_info[1] if record.exc_info else None
    if isinstance(error, ShortTransfer):
        return False
    if record.levelno == logging.ERROR and isinstance(error, BadHttpMessage):
        record.msg = f"{record.msg}: malformed request ({type(error).__name__})"
        record.levelno, record.levelname = logging.WARNING, "WARNING"
        record.exc_info = None
    return True


logging.getLogger("aiohttp.server").addFilter(_trim_server_errors)


async def web_server():
    from .stream_routes import routes

    web_app = web.Application(client_max_size=50 * 1024 * 1024)
    web_app.add_routes(routes)
    return web_app
