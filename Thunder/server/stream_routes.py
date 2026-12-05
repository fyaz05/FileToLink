"""HTTP downloads, Range streaming, and player pages."""

import gzip
import re
import secrets
import time
from collections.abc import Mapping
from contextlib import aclosing
from pathlib import Path
from urllib.parse import quote, unquote

from aiohttp import web
from pyrogram.types import Message

from Thunder import StartTime, __version__
from Thunder.bot import StreamBot, multi_clients, work_loads
from Thunder.server.exceptions import FileNotFound, InvalidHash, StreamRetryable, StreamThrottled
from Thunder.utils.bot_utils import quote_media_name
from Thunder.utils.canonical_files import (
    PUBLIC_HASH_LENGTH,
    get_file_by_hash,
)
from Thunder.utils.custom_dl import CHUNK_SIZE, ByteStreamer
from Thunder.utils.flood_wait import FloodBudget
from Thunder.utils.logger import logger
from Thunder.utils.render_template import render_media_page, render_page
from Thunder.utils.time_format import get_readable_time
from Thunder.vars import Var

routes = web.RouteTableDef()

SECURE_HASH_LENGTH = 6
MAX_CONCURRENT_PER_CLIENT = 8
OVERLOAD_RETRY_AFTER_SECONDS = 2
RANGE_REGEX = re.compile(r"^bytes=(?P<start>\d*)-(?P<end>\d*)$")
PATTERN_HASH_FIRST = re.compile(
    rf"^([a-zA-Z0-9_-]{{{SECURE_HASH_LENGTH}}})(\d+)(?:/.*)?$")
VALID_HASH_REGEX = re.compile(r'^[a-zA-Z0-9_-]+$')
VALID_PUBLIC_HASH_REGEX = re.compile(rf'^[0-9a-f]{{{PUBLIC_HASH_LENGTH}}}$')
VALID_DISPOSITIONS = {"inline", "attachment"}

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": "Range, Content-Type, *",
    "Access-Control-Expose-Headers": "Content-Length, Content-Range, Content-Disposition",
}

streamers = {}

HEADERS_SENT_KEY = web.RequestKey("thunder_media_headers_sent", bool)


def get_streamer(client_id: int) -> ByteStreamer:
    if client_id not in streamers:
        streamers[client_id] = ByteStreamer(multi_clients[client_id])
    return streamers[client_id]


def parse_media_request(path: str) -> tuple[int, str]:
    clean_path = unquote(path).strip('/')

    match = PATTERN_HASH_FIRST.match(clean_path)
    if match:
        try:
            message_id = int(match.group(2))
            secure_hash = match.group(1)
            if (len(secure_hash) == SECURE_HASH_LENGTH and
                    VALID_HASH_REGEX.match(secure_hash)):
                return message_id, secure_hash
        except ValueError as e:
            raise InvalidHash(f"Invalid message ID format in path: {e}") from e

    raise InvalidHash("Invalid URL structure or missing hash")


def validate_public_hash(public_hash: str) -> str:
    secure_hash = public_hash.strip().lower()
    if len(secure_hash) != PUBLIC_HASH_LENGTH or not VALID_PUBLIC_HASH_REGEX.match(secure_hash):
        raise InvalidHash("Invalid canonical file hash")
    return secure_hash


def select_optimal_client() -> tuple[int, ByteStreamer]:
    if not work_loads:
        # Transient, like the saturated case below: a 500 implies a broken
        # origin when the right answer is to retry.
        raise web.HTTPServiceUnavailable(
            text=("No available clients to handle the request. "
                  "Please try again later."),
            headers={
                **CORS_HEADERS,
                "Retry-After": str(OVERLOAD_RETRY_AFTER_SECONDS),
            },
        )

    available_clients = [
        (cid, load) for cid, load in work_loads.items()
        if load < MAX_CONCURRENT_PER_CLIENT]

    if not available_clients:
        loads = list(work_loads.values())
        load_range = f"~{min(loads)}–{max(loads)}" if min(loads) != max(loads) else f"~{min(loads)}"
        raise web.HTTPServiceUnavailable(
            text=(
                "All Telegram clients are currently at capacity "
                f"({load_range} active streams). Please retry shortly."
            ),
            headers={
                **CORS_HEADERS,
                "Retry-After": str(OVERLOAD_RETRY_AFTER_SECONDS),
            },
        )

    client_id = min(available_clients, key=lambda x: x[1])[0]
    return client_id, get_streamer(client_id)


def get_content_disposition(query: Mapping[str, str]) -> str:
    disposition = query.get("disposition", "attachment").strip().lower()
    return disposition if disposition in VALID_DISPOSITIONS else "attachment"


def parse_range_header(range_header: str, file_size: int) -> tuple[int, int]:
    if not range_header:
        return 0, file_size - 1

    match = RANGE_REGEX.fullmatch(range_header)
    if not match:
        raise web.HTTPBadRequest(text=f"Invalid range header: {range_header}")

    start_str = match.group("start")
    end_str = match.group("end")
    if start_str:
        start = int(start_str)
        end = int(end_str) if end_str else file_size - 1
    else:
        if not end_str:
            raise web.HTTPBadRequest(text=f"Invalid range header: {range_header}")
        suffix_len = int(end_str)
        if suffix_len <= 0:
            raise web.HTTPRequestRangeNotSatisfiable(
                headers={"Content-Range": f"bytes */{file_size}"})
        start = max(file_size - suffix_len, 0)
        end = file_size - 1

    if start < 0 or end >= file_size or start > end:
        raise web.HTTPRequestRangeNotSatisfiable(
            headers={"Content-Range": f"bytes */{file_size}"}
        )

    return start, end


def _retryable(e: StreamRetryable, text: str) -> web.HTTPServiceUnavailable:
    """Retriable, unlike the 404 a disguised transient error would produce."""
    return web.HTTPServiceUnavailable(
        text=text,
        headers={**CORS_HEADERS, "Retry-After": str(max(1, round(e.retry_after)))},
    )


def _throttled(e: StreamThrottled) -> web.HTTPServiceUnavailable:
    return _retryable(e, "Telegram is throttling this file; retry shortly.")


def _stale(e: StreamRetryable) -> web.HTTPServiceUnavailable:
    return _retryable(e, "Telegram could not prepare this file; retry shortly.")


def _resolve_unique_id(file_info: dict) -> str:
    unique_id = file_info.get("unique_id") or file_info.get("file_unique_id")
    if not unique_id:
        raise FileNotFound("File unique ID not found in info.")
    return unique_id


def _resolve_filename(file_info: dict, mime_type: str) -> str:
    filename = file_info.get("file_name")
    if filename:
        return filename

    ext = mime_type.split('/')[-1] if '/' in mime_type else 'bin'
    ext_map = {'jpeg': 'jpg', 'mpeg': 'mp3', 'octet-stream': 'bin'}
    ext = ext_map.get(ext, ext)
    return f"file_{secrets.token_hex(4)}.{ext}"


async def _serve_media_response(
    request: web.Request,
    *,
    file_info: dict,
    streamer: ByteStreamer,
    media_ref: int | Message,
):
    file_size = int(file_info.get('file_size', 0) or 0)
    if file_size == 0:
        raise FileNotFound("File size is reported as zero or unavailable.")

    range_header = request.headers.get("Range", "")
    start, end = parse_range_header(range_header, file_size)
    content_length = end - start + 1

    if start == 0 and end == file_size - 1:
        range_header = ""

    mime_type = file_info.get('mime_type') or 'application/octet-stream'
    filename = _resolve_filename(file_info, mime_type)
    disposition = get_content_disposition(request.query)

    headers = {
        "Content-Type": mime_type,
        "Content-Length": str(content_length),
        "Content-Disposition": (
            f"{disposition}; filename*=UTF-8''{quote(filename, safe='')}"),
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=31536000",
        "Connection": "keep-alive",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Headers": "Range, Content-Type, *",
        "Access-Control-Expose-Headers": (
            "Content-Length, Content-Range, Content-Disposition"),
        "X-Content-Type-Options": "nosniff"
    }

    if range_header:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    # Resolve the target before prepare() so a throttled fetch can still become
    # a 503; after prepare() only a dropped connection says the same thing.
    budget = FloodBudget()
    target: int | Message = media_ref
    if request.method != "HEAD" and isinstance(media_ref, int):
        target = await streamer.get_message(media_ref, budget)

    response = web.StreamResponse(
        status=206 if range_header else 200,
        headers=headers,
    )
    await response.prepare(request)
    # After prepare(), an HTTPException wedges the connection instead of aborting it.
    request[HEADERS_SENT_KEY] = True

    if request.method == 'HEAD':
        await response.write_eof()
        return response

    bytes_sent = 0
    bytes_to_skip = start % CHUNK_SIZE

    async with aclosing(
        streamer.stream_file(
            target,
            offset=start,
            limit=content_length,
            budget=budget,
        )
    ) as stream:
        async for chunk in stream:
            if bytes_to_skip > 0:
                if len(chunk) <= bytes_to_skip:
                    bytes_to_skip -= len(chunk)
                    continue
                chunk = chunk[bytes_to_skip:]
                bytes_to_skip = 0

            remaining = content_length - bytes_sent
            if len(chunk) > remaining:
                chunk = chunk[:remaining]

            if chunk:
                await response.write(chunk)
                bytes_sent += len(chunk)

            if bytes_sent >= content_length:
                break

    if bytes_sent < content_length:
        logger.warning(
            f"Short transfer: sent {bytes_sent} of {content_length} promised "
            f"bytes for media {media_ref}; aborting the connection"
        )
        response.force_close()
        raise ConnectionResetError(
            f"stream ended after {bytes_sent} of {content_length} bytes")

    await response.write_eof()
    return response


# Explicit allowlist so this route cannot become a directory walk: paths are
# built from this table, not the request.
PLAYER_ASSET_DIR = Path(__file__).resolve().parent.parent / "template"
PLAYER_ASSETS = {
    "player.css": ("player.css", "text/css; charset=utf-8"),
    "player.js": ("player.js", "application/javascript; charset=utf-8"),
}
# Safe to cache hard: the page links these with a ?v= content fingerprint.
ASSET_CACHE_CONTROL = "public, max-age=31536000, immutable"
_asset_cache: dict[str, tuple[str, bytes, bytes]] = {}


@routes.get("/assets/{name}", allow_head=True)
async def player_asset(request: web.Request):
    asset = PLAYER_ASSETS.get(request.match_info["name"])
    if asset is None:
        raise web.HTTPNotFound(text="Asset not found")
    file_name, content_type = asset

    path = PLAYER_ASSET_DIR / file_name
    try:
        stat = path.stat()
    except OSError as e:
        logger.error(f"Player asset missing: {file_name} - {e}")
        raise web.HTTPNotFound(text="Asset not found") from e

    # mtime+size is enough to revalidate a build-time asset.
    etag = f'"{stat.st_mtime_ns:x}-{stat.st_size:x}"'
    if etag in request.headers.get("If-None-Match", ""):
        return web.Response(status=304, headers={"ETag": etag, "Cache-Control": ASSET_CACHE_CONTROL})

    # Cache raw/gzipped bytes per ETag; assets are small and bounded.
    cached = _asset_cache.get(file_name)
    if cached is None or cached[0] != etag:
        try:
            raw = path.read_bytes()
        except OSError as e:
            logger.error(f"Player asset missing: {file_name} - {e}")
            raise web.HTTPNotFound(text="Asset not found") from e
        cached = (etag, raw, gzip.compress(raw, 6))
        _asset_cache[file_name] = cached
    _, body, compressed = cached

    common = {
        "Cache-Control": ASSET_CACHE_CONTROL,
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
        # Gzip is negotiated per response, so the caches must not mix the two.
        "Vary": "Accept-Encoding",
    }
    if "gzip" in request.headers.get("Accept-Encoding", "").lower():
        response = web.Response(
            body=compressed,
            # charset= is passed separately, so the media type must not carry it.
            content_type=content_type.split(";", 1)[0],
            charset="utf-8",
            headers={**common, "Content-Encoding": "gzip"},
        )
    else:
        response = web.Response(
            body=body,
            content_type=content_type.split(";", 1)[0],
            charset="utf-8",
            headers=common,
        )
    return response


@routes.get("/", allow_head=True)
async def root_redirect(request):
    raise web.HTTPFound("https://github.com/fyaz05/FileToLink")


@routes.get("/status", allow_head=True)
async def status_endpoint(request):
    uptime = time.time() - StartTime
    total_load = sum(work_loads.values())
    bot_username = StreamBot.me.username if StreamBot.me else None

    workload_distribution = {str(k): v for k, v in sorted(work_loads.items())}

    # Cached counts only: frequent public probes must not run checks or expose IDs/hosts.
    configuration = request.app.get(CONFIGURATION_STATUS_KEY)

    payload = {
        "server": {
            "status": "operational",
            "version": __version__,
            "uptime": get_readable_time(uptime)
        },
        "telegram_bot": {
            "username": (
                f"@{bot_username}" if bot_username else None
            ),
            "active_clients": len(multi_clients)
        },
        "resources": {
            "total_workload": total_load,
            "workload_distribution": workload_distribution
        }
    }
    if configuration is not None:
        payload["configuration"] = configuration

    return web.json_response(payload, headers={"Access-Control-Allow-Origin": "*"})


CONFIGURATION_STATUS_KEY = web.AppKey("configuration_status", dict)


def configuration_summary(report) -> dict:
    return {
        "startup": bool(report is not None and not report.failures),
        "passed": len(report.passed) if report else 0,
        "warnings": len(report.warnings) if report else 0,
        "failures": len(report.failures) if report else 0,
    }


def refresh_configuration_summary(target: dict, report) -> None:
    """Mutate in place; replacing app state after startup is deprecated."""
    target.clear()
    target.update(configuration_summary(report))


@routes.options("/status")
async def status_options(request: web.Request):
    return web.Response(headers={
        **CORS_HEADERS,
        "Access-Control-Max-Age": "86400"
    })


@routes.options(r"/{path:.+}")
async def media_options(request: web.Request):
    return web.Response(headers={
        **CORS_HEADERS,
        "Access-Control-Max-Age": "86400"
    })


@routes.get(r"/watch/f/{secure_hash}/{name:.+}", allow_head=True)
async def canonical_media_preview(request: web.Request):
    try:
        secure_hash = validate_public_hash(request.match_info["secure_hash"])
        file_record = await get_file_by_hash(secure_hash, raise_on_error=False)
        if not file_record:
            raise FileNotFound("Canonical file not found")

        file_name = file_record.get("file_name") or f"file_{secure_hash}"
        src = f"{Var.URL.rstrip('/')}/f/{secure_hash}/{quote_media_name(file_name)}"
        rendered_page = await render_media_page(
            file_name,
            f"{src}?disposition=inline",
            mime_type=file_record.get("mime_type") or "application/octet-stream",
            file_size=int(file_record.get("file_size") or 0),
        )

        response = web.Response(
            text=rendered_page,
            content_type='text/html',
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Headers": "Range, Content-Type, *",
                "X-Content-Type-Options": "nosniff",
            }
        )
        response.enable_compression()
        return response
    except (InvalidHash, FileNotFound) as e:
        logger.debug(f"Canonical preview error: {type(e).__name__} - {e}", exc_info=True)
        raise web.HTTPNotFound(text="Resource not found", headers=CORS_HEADERS) from e
    except Exception as e:
        error_id = secrets.token_hex(6)
        logger.error(f"Canonical preview error {error_id}: {e}", exc_info=True)
        raise web.HTTPInternalServerError(
            text=f"Server error occurred: {error_id}", headers=CORS_HEADERS) from e


@routes.get(r"/watch/{path:.+}", allow_head=True)
async def media_preview(request: web.Request):
    try:
        path = request.match_info["path"]
        message_id, secure_hash = parse_media_request(path)

        rendered_page = await render_page(message_id, secure_hash)

        response = web.Response(
            text=rendered_page,
            content_type='text/html',
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Headers": "Range, Content-Type, *",
                "X-Content-Type-Options": "nosniff",
            }
        )
        response.enable_compression()
        return response

    except (InvalidHash, FileNotFound) as e:
        logger.debug(
            f"Client error in preview: {type(e).__name__} - {e}",
            exc_info=True)
        raise web.HTTPNotFound(text="Resource not found", headers=CORS_HEADERS) from e
    except Exception as e:
        error_id = secrets.token_hex(6)
        logger.error(f"Preview error {error_id}: {e}", exc_info=True)
        raise web.HTTPInternalServerError(
            text=f"Server error occurred: {error_id}", headers=CORS_HEADERS) from e


@routes.get(r"/f/{secure_hash}/{name:.+}", allow_head=True)
async def canonical_media_delivery(request: web.Request):
    try:
        secure_hash = validate_public_hash(request.match_info["secure_hash"])
        file_record = await get_file_by_hash(secure_hash, raise_on_error=False)
        if not file_record:
            raise FileNotFound("Canonical file not found")

        client_id, streamer = select_optimal_client()
        work_loads[client_id] += 1
        try:
            _resolve_unique_id(file_record)
            media_ref = int(file_record["canonical_message_id"])

            response = await _serve_media_response(
                request,
                file_info=file_record,
                streamer=streamer,
                media_ref=media_ref,
            )
            return response
        except (FileNotFound, InvalidHash, StreamRetryable):
            raise
        except web.HTTPException as e:
            logger.debug(f"Client HTTP error in canonical stream: {e}")
            raise
        except Exception as e:
            if request.get(HEADERS_SENT_KEY):
                logger.debug(
                    f"Canonical stream failed after headers sent: "
                    f"{type(e).__name__} - {e}")
                raise
            error_id = secrets.token_hex(6)
            logger.error(f"Canonical stream error {error_id}: {e}", exc_info=True)
            raise web.HTTPInternalServerError(
                text=f"Server error during streaming: {error_id}") from e
        finally:
            work_loads[client_id] -= 1
    except StreamThrottled as e:
        if request.get(HEADERS_SENT_KEY):
            logger.debug(f"Canonical stream throttled after headers sent: {e}")
            raise
        logger.warning(f"Telegram throttle in canonical stream: {e}")
        raise _throttled(e) from e
    except StreamRetryable as e:
        if request.get(HEADERS_SENT_KEY):
            logger.debug(f"Canonical stream unavailable after headers sent: {e}")
            raise
        logger.warning(f"Telegram stream unavailable in canonical stream: {e}")
        raise _stale(e) from e
    except (InvalidHash, FileNotFound) as e:
        if request.get(HEADERS_SENT_KEY):
            logger.debug(
                f"Canonical stream raised {type(e).__name__} after headers "
                f"sent: {e}")
            raise
        logger.debug(f"Canonical client error: {type(e).__name__} - {e}", exc_info=True)
        raise web.HTTPNotFound(text="Resource not found", headers=CORS_HEADERS) from e
    except web.HTTPException as e:
        if request.get(HEADERS_SENT_KEY):
            raise
        logger.warning(f"HTTP exception in canonical stream: {e}")
        raise
    except Exception as e:
        if request.get(HEADERS_SENT_KEY):
            raise
        error_id = secrets.token_hex(6)
        logger.error(f"Canonical server error {error_id}: {e}", exc_info=True)
        raise web.HTTPInternalServerError(
            text=f"An unexpected server error occurred: {error_id}",
            headers=CORS_HEADERS) from e


@routes.get(r"/{path:.+}", allow_head=True)
async def media_delivery(request: web.Request):
    try:
        path = request.match_info["path"]
        message_id, secure_hash = parse_media_request(path)

        client_id, streamer = select_optimal_client()

        work_loads[client_id] += 1
        try:
            file_info = await streamer.get_file_info(message_id)
            unique_id = _resolve_unique_id(file_info)

            if unique_id[:SECURE_HASH_LENGTH] != secure_hash:
                raise InvalidHash(
                    "Provided hash does not match file's unique ID.")
            return await _serve_media_response(
                request,
                file_info=file_info,
                streamer=streamer,
                media_ref=message_id
            )

        except (FileNotFound, InvalidHash, StreamRetryable):
            raise
        except web.HTTPException as e:
            logger.debug(f"Client HTTP error in media stream: {e}")
            raise
        except Exception as e:
            if request.get(HEADERS_SENT_KEY):
                logger.debug(
                    f"Stream failed after headers sent: {type(e).__name__} - {e}")
                raise
            error_id = secrets.token_hex(6)
            logger.error(
                f"Stream error {error_id}: {e}",
                exc_info=True)
            raise web.HTTPInternalServerError(
                text=f"Server error during streaming: {error_id}") from e
        finally:
            work_loads[client_id] -= 1

    except StreamThrottled as e:
        if request.get(HEADERS_SENT_KEY):
            logger.debug(f"Stream throttled after headers sent: {e}")
            raise
        logger.warning(f"Telegram throttle in media stream: {e}")
        raise _throttled(e) from e
    except StreamRetryable as e:
        if request.get(HEADERS_SENT_KEY):
            logger.debug(f"Stream unavailable after headers sent: {e}")
            raise
        logger.warning(f"Telegram stream unavailable in media stream: {e}")
        raise _stale(e) from e
    except (InvalidHash, FileNotFound) as e:
        if request.get(HEADERS_SENT_KEY):
            logger.debug(
                f"Stream raised {type(e).__name__} after headers sent: {e}")
            raise
        logger.debug(f"Client error: {type(e).__name__} - {e}", exc_info=True)
        raise web.HTTPNotFound(text="Resource not found", headers=CORS_HEADERS) from e
    except web.HTTPException as e:
        if request.get(HEADERS_SENT_KEY):
            raise
        logger.warning(f"HTTP exception in media stream: {e}")
        raise
    except Exception as e:
        if request.get(HEADERS_SENT_KEY):
            raise
        error_id = secrets.token_hex(6)
        logger.error(f"Server error {error_id}: {e}", exc_info=True)
        raise web.HTTPInternalServerError(
            text=f"An unexpected server error occurred: {error_id}",
            headers=CORS_HEADERS) from e
