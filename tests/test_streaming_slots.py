"""Slot conservation and truncation behaviour of the download routes.

Runs a real aiohttp server on localhost and drives it with a real client, so
the assertions cover the path a user actually takes rather than a mock of it.
"""
import asyncio
import gzip
import logging
from types import SimpleNamespace
from urllib.parse import urlsplit

import aiohttp
import pytest
from aiohttp import web
from aiohttp.http_exceptions import BadHttpMethod
from bson.errors import InvalidBSON
from pymongo.errors import PyMongoError
from pyrogram.errors import AuthKeyUnregistered, FloodWait

from Thunder.bot import multi_clients, work_loads
from Thunder.server import _trim_server_errors, stream_routes as sr
from Thunder.server.exceptions import FileNotFound, InvalidHash, StreamRetryable, StreamThrottled
from Thunder.utils.bot_utils import build_fallback_token
from Thunder.utils.flood_wait import Deadline, FloodBudget
from Thunder.vars import Var

FILE_SIZE = 64 * 1024
CHUNK = 16 * 1024
FALLBACK_TOKEN = build_fallback_token(1, "abcdef123456")


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


class FakeStreamer:
    """Stands in for ByteStreamer using the same get_message/get_file_info_sync/stream_file contract."""

    def __init__(self, mode="ok"):
        self.mode = mode
        self.closed = False
        self.yielded = 0
        self.get_message_calls = []
        self.stream_calls = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.message = SimpleNamespace(id=1)

    async def get_message(self, message_id, budget=None, *, max_flood_wait=None, deadline=None):
        self.get_message_calls.append((message_id, budget))
        if self.mode == "throttled_fetch":
            raise StreamThrottled(240)
        if self.mode == "flood_wait_fetch":
            raise FloodWait(value=5)
        if self.mode == "fail_info":
            raise RuntimeError("metadata fetch failed")
        return self.message

    def get_file_info_sync(self, message):
        return {
            "message_id": getattr(message, "id", 1),
            "file_size": FILE_SIZE,
            "mime_type": "application/octet-stream",
            "file_unique_id": "abcdef123456",
            "file_name": "video.mp4",
        }

    async def stream_file(self, media_ref, offset=0, limit=0, budget=None, max_flood_wait=None,
                          deadline=None, expected_unique_id=None):
        self.stream_calls.append((media_ref, offset, limit, budget))
        try:
            if self.mode == "throttled_stream_start":
                raise StreamThrottled(240)
            if self.mode == "stale_stream_start":
                raise StreamRetryable(1.6, "Telegram file reference kept expiring")
            if self.mode == "missing_stream_start":
                raise FileNotFound("Message 1 not found")
            if self.mode == "hold":
                self.entered.set()
                await self.release.wait()
            if self.mode == "stall":
                await asyncio.Event().wait()
            if self.mode == "empty":
                return
            chunks = 2 if self.mode == "short" else FILE_SIZE // CHUNK
            for index in range(chunks):
                if self.mode == "fail_mid" and index == 2:
                    raise RuntimeError("transport failed mid-stream")
                if self.mode == "throttled_mid" and index == 1:
                    raise StreamThrottled(60)
                self.yielded += 1
                yield b"x" * CHUNK
                if self.mode == "stall_after_one" and index == 0:
                    await asyncio.Event().wait()
        finally:
            if self.mode == "raise_on_close":
                raise RuntimeError("close failed")
            if self.mode == "hang_on_close":
                await asyncio.Event().wait()
            self.closed = True


@pytest.fixture
async def server(monkeypatch):
    """Localhost app serving the real routes with a controllable streamer."""
    monkeypatch.setattr(sr, "validate_public_hash", lambda h: "a" * 20)
    holder = {
        "streamer": FakeStreamer(),
        "canonical_record": {
            "canonical_message_id": 1,
            "file_size": FILE_SIZE,
            "mime_type": "application/octet-stream",
            "file_unique_id": "abcdef123456",
            "file_name": "video.mp4",
        },
    }

    async def fake_get_file_by_hash(secure_hash):
        error = holder.get("lookup_error")
        if isinstance(error, BaseException):
            raise error
        return holder["canonical_record"]

    monkeypatch.setattr(sr, "get_file_by_hash", fake_get_file_by_hash)
    monkeypatch.setattr(sr, "get_streamer", lambda client_id: holder["streamer"])

    work_loads.clear()
    multi_clients.clear()
    sr.reset_selection_state()
    work_loads[0] = 0

    app = web.Application()
    app.add_routes(sr.routes)
    runner = web.AppRunner(app, handler_cancellation=True, shutdown_timeout=5)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site.port

    yield f"http://127.0.0.1:{port}/d/{FALLBACK_TOKEN}/video.mp4", holder

    await runner.cleanup()


async def wait_for_release():
    async def poll():
        # Handler cleanup mutates work_loads directly without a completion event.
        while any(work_loads.values()):  # noqa: ASYNC110
            await asyncio.sleep(0.02)

    await asyncio.wait_for(poll(), 8.0)


async def test_completed_download_releases_slot(server):
    base, holder = server
    async with aiohttp.ClientSession() as session:
        async with session.get(base) as response:
            body = await response.read()
            assert response.status == 200
    assert len(body) == FILE_SIZE
    await wait_for_release()
    streamer = holder["streamer"]
    assert len(streamer.get_message_calls) == 1, "fallback route must fetch Message only once"
    assert streamer.stream_calls[0][0] is streamer.message
    assert isinstance(streamer.get_message_calls[0][1], FloodBudget)
    assert streamer.get_message_calls[0][1] is streamer.stream_calls[0][3]
    assert work_loads[0] == 0


async def test_head_releases_slot_and_propagates_fetch_errors(server):
    base, holder = server
    async with aiohttp.ClientSession() as session:
        async with session.head(base) as response:
            assert response.status == 200
        assert len(holder["streamer"].get_message_calls) == 1
        assert holder["streamer"].stream_calls == []

        holder["streamer"] = FakeStreamer("throttled_fetch")
        async with session.head(base) as response:
            assert response.status == 503
            assert response.headers["Retry-After"] == "240"
    await wait_for_release()
    assert work_loads[0] == 0


async def test_range_request_releases_slot(server):
    base, holder = server
    async with aiohttp.ClientSession() as session:
        async with session.get(base, headers={"Range": "bytes=100-199"}) as response:
            body = await response.read()
            assert response.status == 206
            assert response.headers["Content-Range"] == f"bytes 100-199/{FILE_SIZE}"
    assert len(body) == 100
    await wait_for_release()
    # The route stops pulling once content_length is satisfied.
    assert holder["streamer"].yielded == 1
    assert holder["streamer"].closed is True
    assert work_loads[0] == 0


async def test_range_end_is_clamped_to_file_size(server):
    base, _ = server
    async with aiohttp.ClientSession() as session:
        async with session.get(
            base, headers={"Range": f"bytes=0-{FILE_SIZE + 100}"}
        ) as response:
            body = await response.read()
            assert response.status == 206
            assert response.headers["Content-Range"] == f"bytes 0-{FILE_SIZE - 1}/{FILE_SIZE}"
    assert len(body) == FILE_SIZE
    await wait_for_release()


@pytest.mark.parametrize(
    "range_value",
    ["bytes=0-99", "bytes=abc-def", "items=0-1", "bytes=0-1,3-4"],
)
async def test_head_ignores_range(server, range_value):
    base, _ = server
    async with aiohttp.ClientSession() as session:
        async with session.head(base, headers={"Range": range_value}) as response:
            assert response.status == 200
            assert response.headers["Content-Length"] == str(FILE_SIZE)
            assert "Content-Range" not in response.headers
            await response.read()
    await wait_for_release()


async def test_multi_range_is_ignored(server):
    base, _ = server
    async with aiohttp.ClientSession() as session:
        async with session.get(base, headers={"Range": "bytes=0-1,3-4"}) as response:
            body = await response.read()
            assert response.status == 200
            assert "Content-Range" not in response.headers
    assert len(body) == FILE_SIZE
    await wait_for_release()


async def test_malformed_range_is_rejected(server):
    base, _ = server
    async with aiohttp.ClientSession() as session:
        async with session.get(base, headers={"Range": "bytes=abc-def"}) as response:
            assert response.status == 400
            await response.read()
    await wait_for_release()


@pytest.mark.parametrize(
    ("mode", "expected_retry_after"),
    [
        ("throttled_fetch", "240"),
        ("flood_wait_fetch", "5"),
        ("throttled_stream_start", "240"),
        ("stale_stream_start", "2"),
    ],
)
async def test_pre_payload_retryable_errors_return_503_with_retry_after(
    server, mode, expected_retry_after
):
    base, holder = server
    holder["streamer"] = FakeStreamer(mode)
    async with aiohttp.ClientSession() as session:
        async with session.get(base) as response:
            await response.read()
            assert response.status == 503
            assert response.headers["Retry-After"] == expected_retry_after
    await wait_for_release()
    assert work_loads[0] == 0


async def test_canonical_route_behaviours_and_errors(server):
    base, holder = server
    root = _origin(base)
    canonical = f"{root}/f/{'a' * 20}/video.mp4"

    holder["streamer"] = FakeStreamer("throttled_fetch")
    async with aiohttp.ClientSession() as session:
        async with session.head(canonical) as response:
            assert response.status == 200
        assert holder["streamer"].get_message_calls == []
        assert holder["streamer"].stream_calls == []

        holder["streamer"] = FakeStreamer("ok")
        async with session.get(canonical) as response:
            body = await response.read()
            assert response.status == 200
        assert len(body) == FILE_SIZE

        holder["streamer"] = FakeStreamer("throttled_stream_start")
        async with session.get(canonical) as response:
            await response.read()
            assert response.status == 503
            assert response.headers["Retry-After"] == "240"

        holder["streamer"] = FakeStreamer("stale_stream_start")
        async with session.get(canonical) as response:
            await response.read()
            assert response.status == 503
            assert response.headers["Retry-After"] == "2"

        holder["streamer"] = FakeStreamer("missing_stream_start")
        async with session.get(canonical) as response:
            await response.read()
            assert response.status == 404

        holder["streamer"] = FakeStreamer("fail_mid")
        with pytest.raises(aiohttp.ClientPayloadError):
            async with session.get(canonical) as response:
                await response.read()

        holder["canonical_record"] = None
        async with session.get(canonical) as response:
            assert response.status == 404
    await wait_for_release()
    assert work_loads[0] == 0


@pytest.mark.parametrize("path", ["/f/{hash}/video.mp4", "/watch/f/{hash}/video.mp4"])
async def test_canonical_lookup_outage_returns_503(server, path, monkeypatch):
    base, holder = server
    logged = []
    warnings = []
    monkeypatch.setattr(sr.logger, "error", lambda msg, *a, **kw: logged.append((msg, kw)))
    monkeypatch.setattr(sr.logger, "warning", lambda msg, *a, **kw: warnings.append(msg))
    holder["lookup_error"] = PyMongoError("mongodb://user:secret@host")
    root = _origin(base)
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{root}{path.format(hash='a' * 20)}") as response:
            body = await response.text()
            assert response.status == 503
            assert response.headers["Retry-After"] == str(sr.OVERLOAD_RETRY_AFTER_SECONDS)
            assert response.headers["Access-Control-Allow-Origin"] == "*"
            assert "Retry-After" in response.headers["Access-Control-Expose-Headers"]
            assert "secret" not in body
    assert any("PyMongoError" in msg for msg, _ in logged)
    assert all("secret" not in msg for msg, _ in logged)
    assert all(kw.get("exc_info") is not True for _, kw in logged)
    assert warnings == []
    assert work_loads[0] == 0


async def test_canonical_record_decode_error_returns_500(server, monkeypatch):
    base, holder = server
    logged = []
    warnings = []
    monkeypatch.setattr(sr.logger, "error", lambda msg, *a, **kw: logged.append((msg, kw)))
    monkeypatch.setattr(sr.logger, "warning", lambda msg, *a, **kw: warnings.append(msg))
    holder["lookup_error"] = InvalidBSON("corrupt record")
    root = _origin(base)
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{root}/f/{'a' * 20}/video.mp4") as response:
            body = await response.text()
            assert response.status == 500
            assert "corrupt record" not in body
    assert any("InvalidBSON" in msg for msg, _ in logged)
    assert all("corrupt record" not in msg for msg, _ in logged)
    assert warnings == []
    assert work_loads[0] == 0


async def test_canonical_preview_missing_record_returns_404(server, monkeypatch):
    base, holder = server
    holder["canonical_record"] = None
    warnings = []
    monkeypatch.setattr(sr.logger, "warning", lambda msg, *a, **kw: warnings.append(msg))
    root = _origin(base)
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{root}/watch/f/{'a' * 20}/video.mp4") as response:
            assert response.status == 404
            await response.read()
        async with session.get(f"{root}/f/{'a' * 20}/video.mp4") as response:
            assert response.status == 404
            await response.read()
    assert warnings == []


async def test_conditional_get_returns_304_without_opening_a_stream(server):
    base, holder = server
    root = _origin(base)
    canonical = f"{root}/f/{'a' * 20}/video.mp4"
    async with aiohttp.ClientSession() as session:
        async with session.get(canonical) as response:
            etag = response.headers["ETag"]
            await response.read()

        # A non-matching validator must fall through to the full response.
        async with session.get(canonical, headers={"If-None-Match": '"other"'}) as response:
            assert response.status == 200
            await response.read()

        holder["streamer"].stream_calls.clear()
        async with session.get(canonical, headers={"If-None-Match": etag}) as response:
            assert response.status == 304
            assert response.headers["ETag"] == etag
            assert "ETag" in response.headers["Access-Control-Expose-Headers"]
            assert "Content-Range" not in response.headers
            assert "Content-Disposition" not in response.headers
            assert "Content-Type" not in response.headers
            assert await response.read() == b""

        async with session.head(canonical, headers={"If-None-Match": etag}) as response:
            assert response.status == 304

        # If-None-Match uses weak comparison and * matches any representation.
        async with session.get(canonical, headers={"If-None-Match": f"W/{etag}"}) as response:
            assert response.status == 304
        async with session.get(canonical, headers={"If-None-Match": "*"}) as response:
            assert response.status == 304

        # Conditional evaluation precedes Range: no 400 for a malformed Range.
        async with session.get(
            canonical, headers={"If-None-Match": etag, "Range": "bytes=abc-def"}
        ) as response:
            assert response.status == 304

    assert holder["streamer"].stream_calls == []
    await wait_for_release()
    assert work_loads[0] == 0


async def test_conditional_get_respects_capacity(server):
    """A 304 is only valid when the unconditioned response would be 2xx."""
    base, _ = server
    root = _origin(base)
    canonical = f"{root}/f/{'a' * 20}/video.mp4"
    async with aiohttp.ClientSession() as session:
        async with session.get(canonical) as response:
            etag = response.headers["ETag"]
            await response.read()
    await wait_for_release()

    work_loads[0] = sr.MAX_CONCURRENT_PER_CLIENT
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(canonical, headers={"If-None-Match": etag}) as response:
                assert response.status == 503
                await response.read()
    finally:
        work_loads[0] = 0


async def test_disposition_is_part_of_the_etag(server):
    base, holder = server
    holder["canonical_record"]["mime_type"] = "video/mp4"
    root = _origin(base)
    canonical = f"{root}/f/{'a' * 20}/video.mp4"
    async with aiohttp.ClientSession() as session:
        async with session.get(canonical) as response:
            attachment_etag = response.headers["ETag"]
            assert response.headers["Content-Disposition"].startswith("attachment;")
            assert "Content-Security-Policy" not in response.headers
            await response.read()
        async with session.get(f"{canonical}?disposition=inline") as response:
            inline_etag = response.headers["ETag"]
            assert response.headers["Content-Disposition"].startswith("inline;")
            # default-src 'none' breaks Chromium's native MediaDocument playback.
            assert response.headers["Content-Security-Policy"] == "sandbox"
            await response.read()
        # An attachment validator must not revalidate the inline representation.
        async with session.get(
            f"{canonical}?disposition=inline",
            headers={"If-None-Match": attachment_etag},
        ) as response:
            assert response.status == 200
            assert response.headers["Content-Security-Policy"] == sr.INLINE_MEDIA_CSP
            await response.read()
    assert attachment_etag != inline_etag
    await wait_for_release()


@pytest.mark.parametrize(
    "mime_type",
    [
        "video/mp4",
        "audio/mpeg",
        "image/png",
        "VIDEO/MP4 ; codecs=avc1",
    ],
)
async def test_safe_inline_media_sets_csp_on_all_responses(server, mime_type):
    base, holder = server
    holder["canonical_record"]["mime_type"] = mime_type
    root = _origin(base)
    canonical = f"{root}/f/{'a' * 20}/video.mp4?disposition=inline"
    async with aiohttp.ClientSession() as session:
        async with session.get(canonical) as response:
            assert response.status == 200
            assert response.headers["Content-Type"] == mime_type
            assert response.headers["Content-Disposition"].startswith("inline;")
            assert response.headers["Content-Security-Policy"] == sr.INLINE_MEDIA_CSP
            etag = response.headers["ETag"]
            await response.read()

        async with session.get(canonical, headers={"Range": "bytes=0-99"}) as response:
            assert response.status == 206
            assert response.headers["Content-Range"] == f"bytes 0-99/{FILE_SIZE}"
            assert response.headers["Content-Disposition"].startswith("inline;")
            assert response.headers["Content-Security-Policy"] == sr.INLINE_MEDIA_CSP
            assert len(await response.read()) == 100

        async with session.head(canonical, headers={"Range": "bytes=0-99"}) as response:
            assert response.status == 200
            assert "Content-Range" not in response.headers
            assert response.headers["Content-Length"] == str(FILE_SIZE)
            assert response.headers["Content-Disposition"].startswith("inline;")
            assert response.headers["Content-Security-Policy"] == sr.INLINE_MEDIA_CSP

        for method in ("GET", "HEAD"):
            async with session.request(method, canonical, headers={"If-None-Match": etag}) as response:
                assert response.status == 304
                assert response.headers["ETag"] == etag
                assert response.headers["Content-Security-Policy"] == sr.INLINE_MEDIA_CSP
                assert "Content-Disposition" not in response.headers
                assert "Content-Type" not in response.headers
                assert "Content-Range" not in response.headers
                assert await response.read() == b""
    await wait_for_release()


@pytest.mark.parametrize(
    "mime_type",
    [
        "image/svg+xml",
        "IMAGE/SVG+XML; charset=utf-8",
        "image/x-svg+xml",
        "video/foo+xml",
        "text/html",
        "application/xhtml+xml",
        "text/xml",
        "application/javascript",
        "application/pdf",
        "application/octet-stream",
        "",
        "   ",
        "; charset=utf-8",
        ";video/mp4",
        None,
        "video/",
        "video/*",
        "image/png/extra",
        "notamime",
    ],
)
async def test_unsafe_inline_request_falls_back_to_attachment(server, mime_type):
    base, holder = server
    holder["canonical_record"]["mime_type"] = mime_type
    root = _origin(base)
    canonical = f"{root}/f/{'a' * 20}/file"
    async with aiohttp.ClientSession() as session:
        async with session.get(canonical) as default_resp:
            default_etag = default_resp.headers["ETag"]
            assert default_resp.headers["Content-Disposition"].startswith("attachment;")
            assert "Content-Security-Policy" not in default_resp.headers
            if mime_type in ("", "   ", "; charset=utf-8", ";video/mp4", None):
                assert default_resp.headers["Content-Type"] == "application/octet-stream"
            await default_resp.read()

        async with session.get(f"{canonical}?disposition=inline") as inline_resp:
            assert inline_resp.headers["ETag"] == default_etag
            assert inline_resp.headers["Content-Disposition"].startswith("attachment;")
            assert "Content-Security-Policy" not in inline_resp.headers
            await inline_resp.read()

        async with session.get(
            f"{canonical}?disposition=inline",
            headers={"If-None-Match": default_etag},
        ) as cached_resp:
            assert cached_resp.status == 304
            assert cached_resp.headers["ETag"] == default_etag
            assert "Content-Security-Policy" not in cached_resp.headers
            assert await cached_resp.read() == b""
    await wait_for_release()


async def test_forced_attachment_head_and_range(server):
    base, holder = server
    holder["canonical_record"]["mime_type"] = "text/html"
    root = _origin(base)
    canonical = f"{root}/f/{'a' * 20}/page.html?disposition=inline"
    async with aiohttp.ClientSession() as session:
        async with session.head(canonical) as response:
            assert response.status == 200
            assert response.headers["Content-Disposition"].startswith("attachment;")
            assert "Content-Security-Policy" not in response.headers
            assert response.headers["Content-Length"] == str(FILE_SIZE)

        async with session.get(canonical, headers={"Range": "bytes=0-63"}) as response:
            assert response.status == 206
            assert response.headers["Content-Range"] == f"bytes 0-63/{FILE_SIZE}"
            assert response.headers["Content-Disposition"].startswith("attachment;")
            assert "Content-Security-Policy" not in response.headers
            assert len(await response.read()) == 64
    await wait_for_release()


async def test_legacy_routes_return_404(server):
    base, _ = server
    root = _origin(base)
    async with aiohttp.ClientSession() as session:
        for path in (
            "/abcdef1",
            "/abcdef1/video.mp4",
            "/watch/abcdef1",
            "/watch/abcdef1/video.mp4",
            f"/d/{'a' * 20}",
            f"/d/{'a' * 20}/",
            f"/s/{'a' * 20}",
            f"/w/{'a' * 20}",
        ):
            async with session.get(f"{root}{path}") as response:
                assert response.status == 404
                await response.read()


async def test_new_routes_separate_disposition_by_path(server, monkeypatch):
    base, holder = server
    holder["canonical_record"]["mime_type"] = "video/mp4"
    root = _origin(base)
    canonical_hash = "a" * 20
    monkeypatch.setattr(Var, "URL", "https://example.invalid/", raising=False)
    async with aiohttp.ClientSession() as session:
        # /d/ always forces attachment even when ?disposition=inline is supplied.
        async with session.get(f"{root}/d/{canonical_hash}/video.mp4?disposition=inline") as resp:
            assert resp.status == 200
            assert resp.headers["Content-Disposition"].startswith("attachment;")
            assert "Content-Security-Policy" not in resp.headers
            d_etag = resp.headers["ETag"]
            await resp.read()

        # /s/ serves inline for safe passive media even when ?disposition=attachment is supplied.
        async with session.get(f"{root}/s/{canonical_hash}/video.mp4?disposition=attachment") as resp:
            assert resp.status == 200
            assert resp.headers["Content-Disposition"].startswith("inline;")
            assert resp.headers["Content-Security-Policy"] == sr.INLINE_MEDIA_CSP
            s_etag = resp.headers["ETag"]
            await resp.read()

        # Compatibility /f/ matches /d/ and /s/ ETags without redirecting.
        async with session.get(f"{root}/f/{canonical_hash}/video.mp4") as resp:
            assert resp.status == 200
            assert resp.headers["ETag"] == d_etag
            await resp.read()
        async with session.get(f"{root}/f/{canonical_hash}/video.mp4?disposition=inline") as resp:
            assert resp.status == 200
            assert resp.headers["ETag"] == s_etag
            await resp.read()

        # Unsafe MIME types stay attachment even on /s/.
        holder["canonical_record"]["mime_type"] = "image/svg+xml"
        async with session.get(f"{root}/s/{canonical_hash}/icon.svg") as resp:
            assert resp.status == 200
            assert resp.headers["Content-Disposition"].startswith("attachment;")
            assert "Content-Security-Policy" not in resp.headers
            await resp.read()

        # /w/ embeds /d/ for download and /s/ (no query) for stream.
        holder["canonical_record"]["mime_type"] = "video/mp4"
        async with session.get(f"{root}/w/{canonical_hash}/video.mp4") as resp:
            assert resp.status == 200
            assert resp.headers["Cache-Control"] == "no-store"
            page = await resp.text()
        assert f"https://example.invalid/s/{canonical_hash}/video.mp4" in page.replace("&#x2f;", "/")
        assert f"https://example.invalid/d/{canonical_hash}/video.mp4" in page.replace("&#x2f;", "/")
        assert "disposition=inline" not in page
    await wait_for_release()


async def test_fallback_route_rejects_mismatched_tag(server):
    base, _ = server
    root = _origin(base)
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{root}/d/1-00000000/video.mp4") as resp:
            assert resp.status == 404
            await resp.read()
    await wait_for_release()


@pytest.mark.parametrize("bad_token", ["2147483648-deadbeef", f"{'9' * 100}-deadbeef"])
async def test_overflow_fallback_message_id_returns_404_without_error_log(server, monkeypatch, bad_token):
    base, _ = server
    root = _origin(base)
    errors = []
    monkeypatch.setattr(sr.logger, "error", lambda msg, *a, **kw: errors.append(msg))
    async with aiohttp.ClientSession() as session:
        for prefix in ("/d", "/s", "/w"):
            async with session.get(f"{root}{prefix}/{bad_token}/video.mp4") as resp:
                assert resp.status == 404
                await resp.read()
    assert errors == []


@pytest.mark.parametrize(
    "patch",
    [
        {"file_unique_id": None},
        {"canonical_message_id": None},
        {"canonical_message_id": 0},
        {"canonical_message_id": True},
        {"canonical_message_id": "bad"},
        {"canonical_message_id": sr.MAX_TELEGRAM_MESSAGE_ID + 1},
    ],
)
async def test_malformed_canonical_record_returns_404_on_all_routes(server, patch):
    base, holder = server
    root = _origin(base)
    canonical_hash = "a" * 20
    holder["canonical_record"] = {**holder["canonical_record"], **patch}
    async with aiohttp.ClientSession() as session:
        for path in (
            f"/d/{canonical_hash}/video.mp4",
            f"/s/{canonical_hash}/video.mp4",
            f"/w/{canonical_hash}/video.mp4",
            f"/f/{canonical_hash}/video.mp4",
            f"/watch/f/{canonical_hash}/video.mp4",
        ):
            async with session.get(f"{root}{path}") as resp:
                assert resp.status == 404
                await resp.read()


async def test_fallback_inline_route_preserves_content_type_and_normalizes_fallback_ext(server, monkeypatch):
    base, holder = server
    root = _origin(base)
    monkeypatch.setattr(
        holder["streamer"],
        "get_file_info_sync",
        lambda _msg: {
            "message_id": 1,
            "file_size": FILE_SIZE,
            "mime_type": "VIDEO/MP4; codecs=avc1",
            "file_unique_id": "abcdef123456",
        },
    )
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{root}/s/{FALLBACK_TOKEN}/video.mp4") as response:
            assert response.status == 200
            assert response.headers["Content-Type"] == "VIDEO/MP4; codecs=avc1"
            assert response.headers["Content-Disposition"].startswith("inline;")
            assert 'filename="file_abcdef12.mp4"' in response.headers["Content-Disposition"]
            assert response.headers["Content-Security-Policy"] == sr.INLINE_MEDIA_CSP
            await response.read()
    await wait_for_release()


@pytest.mark.parametrize(
    ("header_value", "expected_status"),
    [
        ("*", 304),
        (' "*" ', 200),
        ('W/"*"', 200),
        ('"a", "*"', 200),
    ],
)
async def test_if_none_match_handles_quoted_asterisk_strictly(server, header_value, expected_status):
    base, _ = server
    root = _origin(base)
    canonical = f"{root}/f/{'a' * 20}/video.mp4"
    async with aiohttp.ClientSession() as session:
        async with session.get(canonical, headers={"If-None-Match": header_value}) as response:
            assert response.status == expected_status
            await response.read()
    await wait_for_release()


@pytest.mark.parametrize(
    ("asset_name", "expected_type"),
    [
        ("player.js", "application/javascript; charset=utf-8"),
        ("player.css", "text/css; charset=utf-8"),
    ],
)
async def test_player_asset_negotiation_and_conditional_requests(server, asset_name, expected_type):
    base, _ = server
    root = _origin(base)
    asset_url = f"{root}/assets/{asset_name}"
    async with aiohttp.ClientSession(auto_decompress=False) as session:
        async with session.get(asset_url, headers={"Accept-Encoding": "identity"}) as id_resp:
            assert id_resp.status == 200
            identity_body = await id_resp.read()
            id_etag = id_resp.headers["ETag"]
            assert id_resp.headers["Content-Type"] == expected_type
            assert "Content-Encoding" not in id_resp.headers
            assert id_resp.headers["Cache-Control"] == sr.ASSET_CACHE_CONTROL
            assert id_resp.headers["Vary"] == "Accept-Encoding"
            assert id_resp.headers["X-Content-Type-Options"] == "nosniff"
            assert identity_body

        async with session.get(asset_url, headers={"Accept-Encoding": "gzip"}) as gz_resp:
            assert gz_resp.status == 200
            assert gz_resp.headers["Content-Type"] == expected_type
            assert gz_resp.headers["Content-Encoding"] == "gzip"
            gz_etag = gz_resp.headers["ETag"]
            assert gz_etag != id_etag
            assert gz_resp.headers["Vary"] == "Accept-Encoding"
            assert gz_resp.headers["X-Content-Type-Options"] == "nosniff"
            assert gzip.decompress(await gz_resp.read()) == identity_body

        for encoding in (
            "gzip;q=0",
            "gzip; q=0.000",
            "gzip;q=0, *;q=1",
            "gzip;q=0.5, identity;q=1",
            "identity;q=1, *;q=0",
            "notgzip",
            "br",
        ):
            async with session.get(asset_url, headers={"Accept-Encoding": encoding}) as resp:
                assert resp.status == 200
                assert "Content-Encoding" not in resp.headers
                assert resp.headers["ETag"] == id_etag
                assert await resp.read() == identity_body

        for encoding in (
            "x-gzip",
            "gzip;q=0.5, br;q=1",
            "*",
            "*;q=0.5",
            "gzip;q=0.5, *;q=0",
            "identity;q=0, *;q=1",
        ):
            async with session.get(asset_url, headers={"Accept-Encoding": encoding}) as resp:
                assert resp.status == 200
                assert resp.headers["Content-Encoding"] == "gzip"
                assert resp.headers["ETag"] == gz_etag
                assert gzip.decompress(await resp.read()) == identity_body

        for encoding in ("*;q=0", "identity;q=0", "gzip;q=0, identity;q=0"):
            async with session.get(asset_url, headers={"Accept-Encoding": encoding}) as resp:
                assert resp.status == 406
                assert resp.headers["Vary"] == "Accept-Encoding"
                await resp.read()

        async with session.get(
            asset_url,
            headers=[("Accept-Encoding", "deflate"), ("Accept-Encoding", "gzip;q=0")],
        ) as resp:
            assert resp.status == 200
            assert "Content-Encoding" not in resp.headers
            assert resp.headers["ETag"] == id_etag
            await resp.read()

        async with session.get(
            asset_url,
            headers=[("Accept-Encoding", "deflate"), ("Accept-Encoding", "gzip")],
        ) as resp:
            assert resp.status == 200
            assert resp.headers["Content-Encoding"] == "gzip"
            assert resp.headers["ETag"] == gz_etag
            await resp.read()

        async with session.head(asset_url, headers={"Accept-Encoding": "identity"}) as head_resp:
            assert head_resp.status == 200
            assert head_resp.headers["Content-Type"] == expected_type
            assert head_resp.headers["ETag"] == id_etag
            assert head_resp.headers["Cache-Control"] == sr.ASSET_CACHE_CONTROL
            assert head_resp.headers["Vary"] == "Accept-Encoding"
            assert head_resp.headers["X-Content-Type-Options"] == "nosniff"
            assert head_resp.headers["Content-Length"] == str(len(identity_body))
            assert await head_resp.read() == b""

        sr._asset_cache.clear()
        for cond_headers in (
            [("If-None-Match", gz_etag)],
            [("If-None-Match", f'"other", , {gz_etag}')],
            [("If-None-Match", f' , {gz_etag}')],
            [("If-None-Match", "*")],
            [("If-None-Match", f"W/{gz_etag}")],
            [("If-None-Match", '"other"'), ("If-None-Match", gz_etag)],
        ):
            async with session.get(
                asset_url,
                headers=[*cond_headers, ("Accept-Encoding", "gzip")],
            ) as resp:
                assert resp.status == 304
                assert resp.headers["ETag"] == gz_etag
                assert resp.headers["Cache-Control"] == sr.ASSET_CACHE_CONTROL
                assert resp.headers["Vary"] == "Accept-Encoding"
                assert resp.headers["X-Content-Type-Options"] == "nosniff"
                assert "Content-Length" not in resp.headers
                assert await resp.read() == b""
        assert sr._asset_cache == {}

        # Validators are encoding-specific: gzip ETag must not revalidate identity and vice versa.
        async with session.get(
            asset_url,
            headers={"If-None-Match": id_etag, "Accept-Encoding": "gzip"},
        ) as mismatch_gz:
            assert mismatch_gz.status == 200
            assert mismatch_gz.headers["ETag"] == gz_etag
            await mismatch_gz.read()

        async with session.get(
            asset_url,
            headers={"If-None-Match": gz_etag, "Accept-Encoding": "identity"},
        ) as mismatch_id:
            assert mismatch_id.status == 200
            assert mismatch_id.headers["ETag"] == id_etag
            await mismatch_id.read()

        async with session.head(
            asset_url,
            headers={"If-None-Match": id_etag, "Accept-Encoding": "identity"},
        ) as head_304:
            assert head_304.status == 304
            assert head_304.headers["ETag"] == id_etag
            assert head_304.headers["Cache-Control"] == sr.ASSET_CACHE_CONTROL
            assert head_304.headers["Vary"] == "Accept-Encoding"
            assert head_304.headers["X-Content-Type-Options"] == "nosniff"
            assert "Content-Length" not in head_304.headers
            assert await head_304.read() == b""

        for cond in ('"other"', '"*"', 'W/"*"', f"{id_etag}garbage", f"garbage{id_etag}garbage"):
            async with session.get(asset_url, headers={"If-None-Match": cond}) as miss_resp:
                assert miss_resp.status == 200
                await miss_resp.read()

        for blocked in ("missing.js", "req.html"):
            async with session.get(f"{root}/assets/{blocked}") as missing_resp:
                assert missing_resp.status == 404
                await missing_resp.read()


@pytest.fixture
def log(caplog):
    """Records of the application and web server loggers."""
    sr.logger.addHandler(caplog.handler)
    yield caplog
    sr.logger.removeHandler(caplog.handler)


@pytest.mark.parametrize(("range_header", "status"), [("bytes=x-", 400), (f"bytes={FILE_SIZE}-", 416)])
async def test_a_bad_range_is_not_a_warning(server, log, range_header, status):
    """Regression: any visitor could fill the log with bad range requests."""
    base, _ = server
    async with aiohttp.ClientSession() as session:
        async with session.get(base, headers={"Range": range_header}) as response:
            assert response.status == status
    await wait_for_release()
    assert [r for r in log.records if r.levelname != "DEBUG"] == []


async def test_a_short_transfer_is_logged_once(server, log):
    """Regression: aiohttp logged it again with a traceback."""
    base, holder = server
    holder["streamer"] = FakeStreamer("short")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.ClientPayloadError):
            async with session.get(base) as response:
                await response.read()
    await wait_for_release()
    messages = [r.getMessage() for r in log.records if r.levelname != "DEBUG"]
    assert len(messages) == 1
    assert "Short transfer" in messages[0]


async def test_a_mid_stream_failure_keeps_its_traceback(server, log):
    base, holder = server
    holder["streamer"] = FakeStreamer("fail_mid")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.ClientPayloadError):
            async with session.get(base) as response:
                await response.read()
    await wait_for_release()
    assert [r.levelname for r in log.records if r.name == "aiohttp.server" and r.exc_info] == ["ERROR"]


async def test_a_malformed_request_is_one_line(server, log):
    """Regression: each one logged a traceback."""
    address = urlsplit(server[0])
    reader, writer = await asyncio.open_connection(address.hostname, address.port)
    writer.write(b"GET / HTTP/1.1\r\nHost: a\r\nbad header\r\n\r\n")
    assert b" 400 " in await reader.readline()
    writer.close()
    [record] = [r for r in log.records if r.name == "aiohttp.server" and r.levelname != "DEBUG"]
    assert record.levelname == "WARNING"
    assert record.exc_info is None
    assert "malformed request" in record.getMessage()


def test_a_debug_record_is_not_promoted():
    """Regression: aiohttp logs non-HTTP traffic at debug level."""
    record = logging.LogRecord(
        "aiohttp.server", logging.DEBUG, "", 0, "Error", None, (BadHttpMethod, BadHttpMethod("x"), None))
    assert _trim_server_errors(record)
    assert record.levelno == logging.DEBUG


async def test_unsatisfiable_range_returns_416(server):
    base, _ = server
    async with aiohttp.ClientSession() as session:
        async with session.get(base, headers={"Range": f"bytes={FILE_SIZE}-"}) as response:
            assert response.status == 416
            assert response.headers["Content-Range"] == f"bytes */{FILE_SIZE}"
            await response.read()
    await wait_for_release()


async def test_if_range_controls_range_processing(server):
    base, holder = server
    root = _origin(base)
    canonical = f"{root}/f/{'a' * 20}/video.mp4"
    async with aiohttp.ClientSession() as session:
        async with session.get(canonical) as response:
            etag = response.headers["ETag"]
            await response.read()

        async with session.get(
            canonical, headers={"Range": "bytes=0-99", "If-Range": etag}
        ) as response:
            body = await response.read()
            assert response.status == 206
            assert response.headers["Content-Range"] == f"bytes 0-99/{FILE_SIZE}"
            assert len(body) == 100

        async with session.get(
            canonical, headers={"Range": "bytes=0-99", "If-Range": '"stale"'}
        ) as response:
            body = await response.read()
            assert response.status == 200
            assert "Content-Range" not in response.headers
            assert len(body) == FILE_SIZE

        # A weak validator must never satisfy If-Range's strong comparison.
        async with session.get(
            canonical, headers={"Range": "bytes=0-99", "If-Range": f"W/{etag}"}
        ) as response:
            body = await response.read()
            assert response.status == 200
            assert len(body) == FILE_SIZE

        for if_range_headers in (
            [("Range", "bytes=0-99"), ("If-Range", etag), ("If-Range", etag)],
            [("Range", "bytes=0-99"), ("If-Range", etag), ("If-Range", '"other"')],
        ):
            async with session.get(canonical, headers=if_range_headers) as response:
                body = await response.read()
                assert response.status == 200
                assert "Content-Range" not in response.headers
                assert len(body) == FILE_SIZE


async def test_multiple_range_headers_fall_back_to_full_response(server):
    base, _ = server
    async with aiohttp.ClientSession() as session:
        async with session.get(
            base,
            headers=[("Range", "bytes=0-10"), ("Range", "bytes=bad")],
        ) as response:
            body = await response.read()
            assert response.status == 200
            assert "Content-Range" not in response.headers
            assert len(body) == FILE_SIZE
    await wait_for_release()


async def test_status_is_not_cached(server):
    base, _ = server
    root = _origin(base)
    async with aiohttp.ClientSession() as session:
        for method in ("GET", "HEAD"):
            async with session.request(method, f"{root}/status") as response:
                assert response.status == 200
                assert response.headers["Cache-Control"] == "no-store"
                await response.read()


async def test_media_responses_omit_connection_keep_alive(server):
    base, _ = server
    root = _origin(base)
    canonical = f"{root}/f/{'a' * 20}/video.mp4"
    async with aiohttp.ClientSession() as session:
        for method, url, headers in (
            ("GET", base, {}),
            ("HEAD", base, {}),
            ("GET", canonical, {"Range": "bytes=0-99"}),
        ):
            async with session.request(method, url, headers=headers) as response:
                assert response.status in (200, 206)
                assert response.headers.get("Connection", "").lower() != "keep-alive"
                await response.read()
    await wait_for_release()


async def test_head_with_range_matches_plain_head_headers(server):
    base, _ = server
    ignored = {"Date", "Server", "Connection"}
    async with aiohttp.ClientSession() as session:
        async with session.head(base) as plain:
            assert plain.status == 200
            plain_headers = {k: v for k, v in plain.headers.items() if k not in ignored}
        async with session.head(base, headers={"Range": "bytes=0-99"}) as ranged:
            assert ranged.status == 200
            assert "Content-Range" not in ranged.headers
            ranged_headers = {k: v for k, v in ranged.headers.items() if k not in ignored}
    assert ranged_headers == plain_headers
    await wait_for_release()


async def test_etag_is_stable_across_canonical_and_legacy_routes(server):
    base, _ = server
    root = _origin(base)
    canonical = f"{root}/f/{'a' * 20}/video.mp4"
    async with aiohttp.ClientSession() as session:
        async with session.get(base) as response:
            legacy_etag = response.headers["ETag"]
            await response.read()
        async with session.get(canonical) as response:
            canonical_etag = response.headers["ETag"]
            await response.read()
    assert legacy_etag == canonical_etag
    await wait_for_release()


async def test_content_disposition_has_ascii_and_utf8_filenames(server):
    base, holder = server
    holder["canonical_record"]["file_name"] = 'naïve "clip"\r\n.mp4'
    root = _origin(base)
    canonical = f"{root}/f/{'a' * 20}/video.mp4"
    async with aiohttp.ClientSession() as session:
        async with session.get(canonical) as response:
            header = response.headers["Content-Disposition"]
            await response.read()

    assert header.startswith("attachment; filename=")
    assert "filename*=UTF-8''" in header
    assert "\r" not in header
    assert "\n" not in header
    assert '"clip"' not in header


async def test_options_advertises_conditional_headers(server):
    base, _ = server
    async with aiohttp.ClientSession() as session:
        async with session.options(base) as response:
            assert response.status == 200
            allowed = response.headers["Access-Control-Allow-Headers"]
            assert "If-None-Match" in allowed
            assert "If-Range" in allowed


async def test_a_stalled_first_chunk_is_bounded_and_returns_503(server, monkeypatch):
    base, holder = server
    monkeypatch.setattr(Var, "OPERATION_SETUP_DEADLINE", 1)
    holder["streamer"] = FakeStreamer("stall")
    async with aiohttp.ClientSession() as session:
        async with session.get(base) as response:
            assert response.status == 503
            assert "Retry-After" in response.headers
            await response.read()
    await wait_for_release()
    assert holder["streamer"].closed is True


async def test_a_stalled_stream_after_the_first_chunk_aborts_the_connection(server, monkeypatch):
    base, holder = server
    monkeypatch.setattr(Var, "STREAM_IDLE_TIMEOUT", 0.3)
    holder["streamer"] = FakeStreamer("stall_after_one")
    async with aiohttp.ClientSession() as session:
        async with session.get(base) as response:
            assert response.status == 200
            with pytest.raises((aiohttp.ClientPayloadError, aiohttp.ServerDisconnectedError,
                                ConnectionResetError)):
                await response.read()
    await wait_for_release()
    assert holder["streamer"].closed is True


async def test_a_raising_stream_close_does_not_break_the_response(server):
    base, holder = server
    holder["streamer"] = FakeStreamer("raise_on_close")
    async with aiohttp.ClientSession() as session:
        async with session.get(base) as response:
            assert response.status == 200
            assert len(await response.read()) == FILE_SIZE
    await wait_for_release()


async def test_a_hanging_stream_close_is_bounded(server, monkeypatch):
    base, holder = server
    monkeypatch.setattr(sr, "STREAM_CLOSE_TIMEOUT_SECONDS", 0.1)
    holder["streamer"] = FakeStreamer("hang_on_close")
    async with aiohttp.ClientSession() as session:
        async with session.get(base) as response:
            assert response.status == 200
            assert len(await response.read()) == FILE_SIZE
    await wait_for_release()


async def test_a_watch_page_flood_returns_503_with_retry_after(server, monkeypatch):
    base, _ = server
    root = _origin(base)

    async def throttled(*_args, **_kwargs):
        raise FloodWait(value=42)

    monkeypatch.setattr(sr, "render_fallback_page", throttled)
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{root}/w/{FALLBACK_TOKEN}/video.mp4") as response:
            assert response.status == 503
            assert response.headers["Retry-After"] == "42"
            await response.read()


async def test_a_watch_page_timeout_returns_503(server, monkeypatch):
    base, _ = server
    root = _origin(base)

    async def timed_out(*_args, **_kwargs):
        raise TimeoutError

    monkeypatch.setattr(sr, "render_fallback_page", timed_out)
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{root}/w/{FALLBACK_TOKEN}/video.mp4") as response:
            assert response.status == 503
            await response.read()


async def test_preview_pages_are_not_cached(server, monkeypatch):
    base, _ = server
    root = _origin(base)

    async def fake_render_fallback(message_id, tag):
        return "<html>preview</html>"

    monkeypatch.setattr(sr, "render_fallback_page", fake_render_fallback)

    async with aiohttp.ClientSession() as session:
        for path in (
            f"/watch/f/{'a' * 20}/video.mp4",
            f"/w/{'a' * 20}/video.mp4",
            f"/w/{FALLBACK_TOKEN}/video.mp4",
        ):
            async with session.get(f"{root}{path}") as response:
                assert response.status == 200
                assert response.headers["Cache-Control"] == "no-store"
                await response.read()


async def test_missing_file_name_gets_a_deterministic_fallback(server):
    base, holder = server
    del holder["canonical_record"]["file_name"]
    root = _origin(base)
    canonical = f"{root}/f/{'a' * 20}/video.mp4"
    names = []
    async with aiohttp.ClientSession() as session:
        for _ in range(2):
            async with session.get(canonical) as response:
                names.append(response.headers["Content-Disposition"])
                await response.read()
    assert names[0] == names[1]
    await wait_for_release()


async def test_canonical_media_needs_no_bot_token(server, monkeypatch):
    """Contract guard: TOKEN_* gates bot link generation, never media delivery."""
    base, _ = server
    monkeypatch.setattr(Var, "TOKEN_ENABLED", True, raising=False)
    root = _origin(base)
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{root}/f/{'a' * 20}/video.mp4") as response:
            assert response.status == 200
            body = await response.read()
    assert len(body) == FILE_SIZE
    await wait_for_release()


async def test_zero_byte_stream_before_headers_returns_500_with_cors(server):
    base, holder = server
    holder["streamer"] = FakeStreamer("empty")
    async with aiohttp.ClientSession() as session:
        async with session.get(base) as response:
            await response.read()
            assert response.status == 500
            assert response.headers["Access-Control-Allow-Origin"] == "*"
    await wait_for_release()
    assert work_loads[0] == 0


async def test_mid_stream_throttle_aborts_and_releases_slot(server):
    base, holder = server
    holder["streamer"] = FakeStreamer("throttled_mid")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.ClientPayloadError):
            async with session.get(base) as response:
                await response.read()
    await wait_for_release()
    assert work_loads[0] == 0


async def test_client_disconnect_releases_slot(server):
    """handler_cancellation turns a disconnect into CancelledError, which
    except-Exception never sees; the slot must still come back."""
    base, _ = server
    async with aiohttp.ClientSession() as session:
        response = await session.get(base)
        received = 0
        async for chunk in response.content.iter_chunked(CHUNK):
            received += len(chunk)
            if received >= 2 * CHUNK:
                break
        response.close()
    await wait_for_release()
    assert work_loads[0] == 0


async def test_write_disconnect_does_not_log_a_server_error(server, monkeypatch, caplog):
    base, _ = server

    async def resetting_write(self, data, *, drain=True):
        raise ConnectionResetError("Cannot write to closing transport")

    monkeypatch.setattr(web.StreamResponse, "write", resetting_write)
    caplog.set_level("ERROR")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.ClientError):
            async with session.get(base) as response:
                await response.read()
    await wait_for_release()
    assert work_loads[0] == 0
    assert not [record for record in caplog.records
                if record.levelno >= 40 and "Error handling request" in record.getMessage()]


@pytest.mark.parametrize("method_name", ["prepare", "write"])
async def test_client_write_timeout_does_not_return_503(server, monkeypatch, caplog, method_name):
    base, _ = server
    statuses = []

    async def timed_out_op(self, *args, **kwargs):
        raise TimeoutError("slow client")

    monkeypatch.setattr(web.StreamResponse, method_name, timed_out_op)
    caplog.set_level("WARNING")
    async with aiohttp.ClientSession() as session:
        async def fetch():
            async with session.get(base) as response:
                statuses.append(response.status)
                await response.read()

        with pytest.raises(aiohttp.ClientError):
            await fetch()
    await wait_for_release()
    assert 503 not in statuses
    assert work_loads[0] == 0
    assert not any("timed out during setup" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(
    ("method", "op_name"),
    [("GET", "prepare"), ("HEAD", "prepare"), ("HEAD", "write_eof")],
)
async def test_first_header_write_timeout_aborts_without_truncated_200(
    server, monkeypatch, caplog, method, op_name
):
    base, _ = server
    original = getattr(web.StreamResponse, op_name)
    calls = 0

    async def fail_first(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError("slow client")
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(web.StreamResponse, op_name, fail_first)
    caplog.set_level("WARNING")
    host_port, path = base.removeprefix("http://").split("/", 1)
    host, port = host_port.rsplit(":", 1)
    reader, writer = await asyncio.open_connection(host, int(port))
    try:
        writer.write(
            f"{method} /{path} HTTP/1.1\r\nHost: {host_port}\r\nConnection: close\r\n\r\n".encode()
        )
        await writer.drain()
        try:
            raw = await asyncio.wait_for(reader.read(), timeout=2)
        except ConnectionResetError:
            raw = b""
    finally:
        writer.close()
        await writer.wait_closed()
    await wait_for_release()
    assert calls == 1
    if op_name == "prepare":
        assert raw == b""
    else:
        # Real prepare() already wrote HEAD headers; aborting skips finish_response()'s retry.
        assert b" 500 " not in raw
        assert b" 503 " not in raw
    assert work_loads[0] == 0
    assert not any("Error handling request" in record.getMessage() for record in caplog.records)
    assert not any("timed out during setup" in record.getMessage() for record in caplog.records)


async def test_replaced_streamer_does_not_decrement_new_workload(server):
    base, holder = server
    streamer = FakeStreamer("hold")
    holder["streamer"] = streamer
    sr.streamers[0] = streamer

    async def fetch(session):
        async with session.get(base) as response:
            return response.status, len(await response.read())

    async with aiohttp.ClientSession() as session:
        task = asyncio.create_task(fetch(session))
        try:
            await asyncio.wait_for(streamer.entered.wait(), 2)
            assert work_loads[0] == 1
            sr.streamers[0] = FakeStreamer("ok")
            streamer.release.set()
            status, length = await asyncio.wait_for(task, 5)
            assert (status, length) == (200, FILE_SIZE)
            assert work_loads[0] == 1
        finally:
            streamer.release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            work_loads[0] = 0


async def test_short_transfer_aborts_and_releases_slot(server):
    """Content-Length is already promised, so ending early must abort rather
    than leave the client waiting for bytes that never arrive."""
    base, holder = server
    holder["streamer"] = FakeStreamer("short")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.ClientPayloadError):
            async with session.get(base) as response:
                await response.read()
    await wait_for_release()
    assert work_loads[0] == 0


async def test_mid_stream_failure_aborts_and_releases_slot(server):
    base, holder = server
    holder["streamer"] = FakeStreamer("fail_mid")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.ClientPayloadError):
            async with session.get(base) as response:
                await response.read()
    await wait_for_release()
    assert work_loads[0] == 0


async def test_metadata_failure_returns_500_and_releases_slot(server):
    """Failure before the headers are sent can still become a real response."""
    base, holder = server
    holder["streamer"] = FakeStreamer("fail_info")
    async with aiohttp.ClientSession() as session:
        async with session.get(base) as response:
            assert response.status == 500
    await wait_for_release()
    assert work_loads[0] == 0


async def test_capacity_limit_does_not_touch_counter(server):
    base, _ = server
    work_loads[0] = sr.MAX_CONCURRENT_PER_CLIENT
    async with aiohttp.ClientSession() as session:
        async with session.get(base) as response:
            assert response.status == 503
    assert work_loads[0] == sr.MAX_CONCURRENT_PER_CLIENT


async def test_global_cap_overflow_returns_429_with_headers_and_no_work(server, monkeypatch):
    base, holder = server
    monkeypatch.setattr(Var, "MAX_CONCURRENT_STREAMS_TOTAL", 1)
    work_loads[0] = 1
    warnings = []
    monkeypatch.setattr(sr.logger, "warning", lambda msg, *a, **kw: warnings.append(msg))
    async with aiohttp.ClientSession() as session:
        async with session.get(base) as response:
            body = await response.text()
            assert response.status == 429
            assert response.headers["Retry-After"] == str(sr.OVERLOAD_RETRY_AFTER_SECONDS)
            assert response.headers["Access-Control-Allow-Origin"] == "*"
            assert "Retry-After" in response.headers["Access-Control-Expose-Headers"]
            assert "1" in body
    assert holder["streamer"].get_message_calls == []
    assert holder["streamer"].stream_calls == []
    assert work_loads[0] == 1
    assert warnings == ["Stream refused: at the limit of 1 streams"]


async def test_per_client_saturation_returns_503_before_global_cap(server, monkeypatch, log):
    base, holder = server
    monkeypatch.setattr(Var, "MAX_CONCURRENT_STREAMS_TOTAL", 1)
    work_loads[0] = sr.MAX_CONCURRENT_PER_CLIENT
    async with aiohttp.ClientSession() as session:
        async with session.get(base) as response:
            assert response.status == 503
            assert response.headers["Retry-After"] == str(sr.OVERLOAD_RETRY_AFTER_SECONDS)
            await response.read()
    assert holder["streamer"].get_message_calls == []
    assert work_loads[0] == sr.MAX_CONCURRENT_PER_CLIENT
    assert [r.getMessage() for r in log.records if r.levelname == "WARNING"] == [
        "Stream refused: all bots are at capacity"]


async def test_global_cap_zero_disables_check_on_the_route(server, monkeypatch):
    base, _ = server
    monkeypatch.setattr(Var, "MAX_CONCURRENT_STREAMS_TOTAL", 0)
    work_loads[0] = sr.MAX_CONCURRENT_PER_CLIENT
    work_loads[1] = sr.MAX_CONCURRENT_PER_CLIENT
    work_loads[2] = 1
    async with aiohttp.ClientSession() as session:
        async with session.get(base) as response:
            body = await response.read()
            assert response.status == 200
            assert len(body) == FILE_SIZE

    for _ in range(400):
        if work_loads.get(2, 0) == 1:
            break
        await asyncio.sleep(0.02)
    assert work_loads[2] == 1


async def test_canonical_overflow_returns_429_before_database_lookup(server, monkeypatch):
    base, _ = server
    monkeypatch.setattr(Var, "MAX_CONCURRENT_STREAMS_TOTAL", 1)
    work_loads[0] = 1
    lookups = []

    async def fail_lookup(secure_hash):
        lookups.append(secure_hash)
        raise AssertionError("overflow must not query the database")

    monkeypatch.setattr(sr, "get_file_by_hash", fail_lookup)
    root = _origin(base)
    async with aiohttp.ClientSession() as session:
        for path in (
            f"/f/{'a' * 20}/video.mp4",
            f"/d/{'a' * 20}/video.mp4",
            f"/s/{'a' * 20}/video.mp4",
        ):
            async with session.get(f"{root}{path}") as response:
                await response.read()
                assert response.status == 429
                assert response.headers["Retry-After"] == str(sr.OVERLOAD_RETRY_AFTER_SECONDS)
                assert response.headers["Access-Control-Allow-Origin"] == "*"
    assert lookups == []
    assert work_loads[0] == 1


async def test_new_routes_reject_invalid_token_before_global_cap(server, monkeypatch):
    base, _ = server
    monkeypatch.setattr(Var, "MAX_CONCURRENT_STREAMS_TOTAL", 1)
    work_loads[0] = 1
    lookups = []

    async def record_lookup(secure_hash):
        lookups.append(secure_hash)
        return None

    monkeypatch.setattr(sr, "get_file_by_hash", record_lookup)
    root = _origin(base)
    async with aiohttp.ClientSession() as session:
        for path in ("/d/bad/video.mp4", "/s/bad/video.mp4"):
            async with session.get(f"{root}{path}") as response:
                await response.read()
                assert response.status == 404
    assert lookups == []
    assert work_loads[0] == 1


async def test_canonical_invalid_hash_is_rejected_before_global_cap(server, monkeypatch):
    base, _ = server
    monkeypatch.setattr(Var, "MAX_CONCURRENT_STREAMS_TOTAL", 1)
    work_loads[0] = 1
    lookups = []

    def reject_hash(_secure_hash):
        raise InvalidHash("Invalid canonical file hash")

    async def record_lookup(secure_hash):
        lookups.append(secure_hash)
        return None

    monkeypatch.setattr(sr, "validate_public_hash", reject_hash)
    monkeypatch.setattr(sr, "get_file_by_hash", record_lookup)
    root = _origin(base)
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{root}/f/bad/video.mp4") as response:
            await response.read()
            assert response.status == 404
    assert lookups == []
    assert work_loads[0] == 1


@pytest.mark.parametrize(
    ("cap", "load", "expected_status"),
    [(1, 1, 429), (0, sr.MAX_CONCURRENT_PER_CLIENT, 503)],
)
async def test_canonical_lookup_runs_outside_slot_and_rechecks_capacity(
    server, monkeypatch, cap, load, expected_status
):
    base, holder = server
    lookup_started = asyncio.Event()
    release_lookup = asyncio.Event()

    async def gated_lookup(_secure_hash):
        lookup_started.set()
        await release_lookup.wait()
        return holder["canonical_record"]

    monkeypatch.setattr(sr, "get_file_by_hash", gated_lookup)
    monkeypatch.setattr(Var, "MAX_CONCURRENT_STREAMS_TOTAL", cap)
    root = _origin(base)
    canonical = f"{root}/f/{'a' * 20}/video.mp4"

    async def fetch(session):
        async with session.get(canonical) as response:
            await response.read()
            return response.status, response.headers.get("Retry-After")

    async with aiohttp.ClientSession() as session:
        task = asyncio.create_task(fetch(session))
        try:
            await asyncio.wait_for(lookup_started.wait(), 1)
            assert work_loads[0] == 0
            work_loads[0] = load
            release_lookup.set()
            status, retry_after = await asyncio.wait_for(task, 2)
        finally:
            release_lookup.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            work_loads[0] = 0
    assert status == expected_status
    assert retry_after == str(sr.OVERLOAD_RETRY_AFTER_SECONDS)
    assert holder["streamer"].get_message_calls == []
    assert holder["streamer"].stream_calls == []


async def test_concurrent_burst_respects_global_cap(server, monkeypatch):
    base, holder = server
    monkeypatch.setattr(Var, "MAX_CONCURRENT_STREAMS_TOTAL", 2)
    streamer = FakeStreamer("hold")
    holder["streamer"] = streamer

    async def fetch(session):
        async with session.get(base) as response:
            body = await response.read()
            return response.status, len(body)

    async with aiohttp.ClientSession() as session:
        tasks = [asyncio.create_task(fetch(session)) for _ in range(5)]
        try:
            for _ in range(400):
                assert work_loads.get(0, 0) <= 2
                if sum(task.done() for task in tasks) >= 3 and work_loads.get(0, 0) == 2:
                    break
                await asyncio.sleep(0.01)
            assert work_loads[0] == 2
            done_results = [task.result() for task in tasks if task.done()]
            assert len(done_results) == 3
            assert all(status == 429 for status, _ in done_results)
            streamer.release.set()
            results = await asyncio.wait_for(asyncio.gather(*tasks), 5)
        finally:
            streamer.release.set()
            pending = [task for task in tasks if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
    statuses = sorted(status for status, _ in results)
    assert statuses == [200, 200, 429, 429, 429]
    assert [length for status, length in results if status == 200] == [FILE_SIZE, FILE_SIZE]
    await wait_for_release()
    assert work_loads[0] == 0


async def test_head_and_conditional_get_respect_global_cap(server, monkeypatch):
    base, holder = server
    root = _origin(base)
    canonical = f"{root}/f/{'a' * 20}/video.mp4"
    async with aiohttp.ClientSession() as session:
        async with session.get(canonical) as response:
            etag = response.headers["ETag"]
            await response.read()
    await wait_for_release()
    stream_calls = len(holder["streamer"].stream_calls)
    monkeypatch.setattr(Var, "MAX_CONCURRENT_STREAMS_TOTAL", 1)
    work_loads[0] = 1
    try:
        async with aiohttp.ClientSession() as session:
            cases = (
                (canonical, "GET", {"If-None-Match": etag}),
                (canonical, "HEAD", {"If-None-Match": etag}),
                (canonical, "HEAD", {}),
                (base, "HEAD", {}),
            )
            for url, method, headers in cases:
                async with session.request(method, url, headers=headers) as response:
                    assert response.status == 429
                    assert response.headers["Retry-After"] == str(sr.OVERLOAD_RETRY_AFTER_SECONDS)
                    await response.read()
    finally:
        work_loads[0] = 0
    assert len(holder["streamer"].stream_calls) == stream_calls


async def test_control_and_preview_routes_ignore_overload(server, monkeypatch):
    base, _ = server
    root = _origin(base)

    async def render_html(*_args, **_kwargs):
        return "<html>ok</html>"

    monkeypatch.setattr(sr, "render_media_page", render_html)
    monkeypatch.setattr(sr, "render_fallback_page", render_html)
    monkeypatch.setattr(Var, "MAX_CONCURRENT_STREAMS_TOTAL", 1)
    work_loads[0] = sr.MAX_CONCURRENT_PER_CLIENT
    try:
        async with aiohttp.ClientSession() as session:
            for method, url in (
                ("GET", f"{root}/status"),
                ("OPTIONS", f"{root}/status"),
                ("OPTIONS", f"{root}/f/{'a' * 20}/video.mp4"),
                ("OPTIONS", f"{root}/watch/f/{'a' * 20}/video.mp4"),
                ("OPTIONS", base),
                ("OPTIONS", f"{root}/s/{FALLBACK_TOKEN}/video.mp4"),
                ("OPTIONS", f"{root}/w/{FALLBACK_TOKEN}/video.mp4"),
                ("HEAD", f"{root}/w/{'a' * 20}/video.mp4"),
                ("GET", f"{root}/watch/f/{'a' * 20}/video.mp4"),
                ("GET", f"{root}/w/{'a' * 20}/video.mp4"),
                ("GET", f"{root}/w/{FALLBACK_TOKEN}/video.mp4"),
            ):
                async with session.request(method, url) as response:
                    assert response.status == 200
                    await response.read()
    finally:
        work_loads[0] = 0


async def test_repeat_ranges_for_one_file_stay_on_one_client(server, monkeypatch):
    base, holder = server
    root = _origin(base)
    canonical = f"{root}/f/{'a' * 20}/video.mp4"
    per_client = {cid: FakeStreamer() for cid in range(3)}
    monkeypatch.setattr(sr, "get_streamer", lambda client_id: per_client[client_id])
    work_loads.clear()
    work_loads.update({0: 0, 1: 0, 2: 0})

    async with aiohttp.ClientSession() as session:
        for start in (0, CHUNK, 2 * CHUNK):
            headers = {"Range": f"bytes={start}-{start + CHUNK - 1}"}
            async with session.get(canonical, headers=headers) as response:
                await response.read()
                assert response.status == 206
        assert [len(per_client[cid].stream_calls) for cid in range(3)] == [3, 0, 0]

        holder["canonical_record"] = {**holder["canonical_record"], "canonical_message_id": 2}
        async with session.get(canonical, headers={"Range": "bytes=0-99"}) as response:
            await response.read()
            assert response.status == 206
        assert [len(per_client[cid].stream_calls) for cid in range(3)] == [3, 1, 0]

        # The fallback token names BIN message 1, the first canonical file's message.
        for _ in range(2):
            async with session.get(base, headers={"Range": "bytes=0-99"}) as response:
                await response.read()
                assert response.status == 206
        assert [len(per_client[cid].get_message_calls) for cid in range(3)] == [2, 0, 0]
    await wait_for_release()


class PatternStreamer:
    """Serves position-dependent bytes and fails in a chosen way after `good_chunks`."""

    def __init__(self, data, chunk_size, good_chunks=None, failure=None):
        self.data = data
        self.chunk_size = chunk_size
        self.good_chunks = good_chunks
        self.failure = failure
        self.calls = []
        self.closed = 0
        self.resets = 0
        self.reset_task = None
        self.reopened_during_reset = False

    def reset_connections(self):
        self.resets += 1
        self.reset_task = asyncio.create_task(asyncio.sleep(0.01))
        return self.reset_task

    async def stream_file(self, media_ref, offset=0, limit=0, budget=None, max_flood_wait=None,
                          deadline=None, expected_unique_id=None):
        self.calls.append((media_ref, offset, limit, expected_unique_id))
        self.reopened_during_reset = self.reset_task is not None and not self.reset_task.done()
        try:
            position = offset // self.chunk_size * self.chunk_size
            sent = 0
            while position < offset + limit:
                if self.good_chunks is not None and sent == self.good_chunks:
                    if self.failure == "stall":
                        await asyncio.Event().wait()
                    if self.failure == "short":
                        return
                    assert isinstance(self.failure, BaseException)
                    raise self.failure
                yield self.data[position:position + self.chunk_size]
                position += self.chunk_size
                sent += 1
        finally:
            self.closed += 1


SWITCH_DATA = bytes(i * 31 % 251 for i in range(FILE_SIZE))


@pytest.fixture
def bots(server, monkeypatch):
    base, _ = server
    monkeypatch.setattr(sr, "CHUNK_SIZE", CHUNK)
    monkeypatch.setattr(sr, "STALL_SWITCH_SECONDS", 0.2)
    monkeypatch.setattr(sr, "NEXT_STALL_SWITCH_SECONDS", 0.2)

    def install(*streamers):
        monkeypatch.setattr(sr, "get_streamer", lambda client_id: streamers[client_id])
        work_loads.clear()
        work_loads.update(dict.fromkeys(range(len(streamers)), 0))
        return f"{_origin(base)}/d/{'a' * 20}/video.mp4"

    return install


def _bot(*args, **kwargs):
    return PatternStreamer(SWITCH_DATA, CHUNK, *args, **kwargs)


@pytest.mark.parametrize("failure", [
    "stall", "short", StreamThrottled(40), StreamRetryable(2, "expired"), ConnectionResetError("lost"),
    FloodWait(value=40), AuthKeyUnregistered(),
], ids=["stall", "short", "throttled", "retryable", "connection", "flood", "token-revoked"])
@pytest.mark.parametrize("good_chunks", [0, 2])
async def test_stream_continues_on_another_client(bots, good_chunks, failure):
    """Regression: one bot losing its Telegram connections stalled or broke the download."""
    broken, healthy = _bot(good_chunks, failure), _bot()
    url = bots(broken, healthy)
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers={"Range": f"bytes=100-{FILE_SIZE - 50}"}) as response:
            assert response.status == 206
            assert await response.read() == SWITCH_DATA[100:FILE_SIZE - 49]
        await wait_for_release()
        resumed_at = good_chunks * CHUNK or 100
        assert healthy.calls == [(1, resumed_at, FILE_SIZE - 49 - resumed_at, "abcdef123456")]
        assert broken.closed == 1

        async with session.get(url, headers={"Range": "bytes=0-9"}) as response:
            assert await response.read() == SWITCH_DATA[:10]
    assert len(broken.calls) == 1, "later requests for the file stay on the healthy client"
    assert broken.resets == (failure == "stall"), "a silent bot's connections are replaced"
    await wait_for_release()
    assert work_loads == {0: 0, 1: 0}


async def test_all_clients_failing_before_the_first_byte_returns_503(bots):
    clients = [_bot(0, StreamThrottled(30 + i)) for i in range(3)]
    url = bots(*clients)
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert response.status == 503
            assert response.headers["Retry-After"] == "32"
    assert [len(client.calls) for client in clients] == [1, 1, 1]
    await wait_for_release()


async def test_progress_makes_failed_clients_eligible_again(bots):
    clients = [_bot(1, "short"), _bot(1, "short")]
    url = bots(*clients)
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert await response.read() == SWITCH_DATA
    assert [len(client.calls) for client in clients] == [2, 2]
    await wait_for_release()


async def test_switch_never_uses_a_full_client(bots):
    broken, full = _bot(0, StreamThrottled(30)), _bot()
    url = bots(broken, full)
    work_loads[1] = sr.MAX_CONCURRENT_PER_CLIENT
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert response.status == 503
    assert full.calls == []
    assert work_loads == {0: 0, 1: sr.MAX_CONCURRENT_PER_CLIENT}


async def test_single_client_keeps_the_full_idle_timeout(bots, monkeypatch):
    class SlowStreamer(PatternStreamer):
        async def stream_file(self, *args, **kwargs):
            async for chunk in super().stream_file(*args, **kwargs):
                await asyncio.sleep(0.3)
                yield chunk

    url = bots(SlowStreamer(SWITCH_DATA, CHUNK))
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert await response.read() == SWITCH_DATA
    await wait_for_release()


async def test_failed_client_rests_for_every_file_then_returns(bots, monkeypatch):
    """Regression: only the stalled file avoided a bad bot; the next file waited on it too."""
    clock = [1000.0]
    monkeypatch.setattr(sr.time, "monotonic", lambda: clock[0])
    broken, healthy = _bot(0, StreamThrottled(30)), _bot()
    url = bots(broken, healthy)
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert await response.read() == SWITCH_DATA
        async with session.get(f"{_origin(url)}/status") as response:
            assert (await response.json())["resources"]["stream_failures"] == {"0": 1, "1": 0}
    await wait_for_release()

    other_file = 99
    assert sr.select_optimal_client(other_file)[0] == 1
    work_loads[1] = sr.MAX_CONCURRENT_PER_CLIENT
    assert sr.select_optimal_client(other_file)[0] == 0, "a resting client still serves when the rest are full"
    work_loads[1] = 0
    assert sr.select_optimal_client(other_file)[0] == 1, "affinity does not hold a file on a resting client"
    clock[0] += sr.CLIENT_REST_SECONDS
    assert sr.select_optimal_client(7)[0] == 0


async def test_failures_are_counted_without_another_client(bots):
    url = bots(_bot(0, StreamThrottled(30)))
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert response.status == 503
        async with session.get(f"{_origin(url)}/status") as response:
            assert (await response.json())["resources"]["stream_failures"] == {"0": 1}


@pytest.mark.parametrize("mode", ["throttled_fetch", "stall"])
async def test_fallback_lookup_moves_to_another_client(server, monkeypatch, mode):
    """Regression: a fallback link failed when the one client looking up its message did."""
    class StalledLookup(FakeStreamer):
        async def get_message(self, *args, **kwargs):
            self.get_message_calls.append(args)
            await asyncio.Event().wait()

    base, _ = server
    broken = StalledLookup() if mode == "stall" else FakeStreamer(mode)
    healthy = FakeStreamer()
    monkeypatch.setattr(sr, "STALL_SWITCH_SECONDS", 0.2)
    monkeypatch.setattr(sr, "get_streamer", lambda client_id: [broken, healthy][client_id])
    work_loads.update({0: 0, 1: 0})
    async with aiohttp.ClientSession() as session:
        async with session.get(base) as response:
            assert response.status == 200
            assert len(await response.read()) == FILE_SIZE
    assert (len(broken.get_message_calls), len(healthy.stream_calls)) == (1, 1)
    await wait_for_release()


async def test_removed_client_leaves_no_failure_record(bots):
    bots(_bot(), _bot())
    lease = sr._ClientLease(1)
    removed = lease.client_id
    work_loads.pop(removed)
    sr.forget_client(removed)
    assert lease.recover(Deadline(60))
    assert sr._client_failures == {}
    lease.release()


async def test_single_client_stall_is_counted(bots, monkeypatch):
    monkeypatch.setattr(Var, "STREAM_IDLE_TIMEOUT", 1)
    url = bots(_bot(1, "stall"))
    async with aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.ClientPayloadError):
            async with session.get(url) as response:
                await response.read()
    await wait_for_release()
    assert sr._client_failures[0][0] == 1


async def test_resting_clients_do_not_break_affinity(bots):
    """Regression: an idle resting client, or all of them resting, scattered one file's requests."""
    bots(_bot(), _bot(), _bot())
    rested = (1, sr.time.monotonic() + 60)
    work_loads.update({0: 0, 1: 2, 2: 2})
    sr._client_failures[0] = rested
    sr._remember_affinity(7, 2)
    assert sr.select_optimal_client(7)[0] == 2

    work_loads.update({0: 0, 1: 0, 2: 0})
    sr._client_failures.update({0: rested, 1: rested, 2: rested})
    assert [sr.select_optimal_client(7)[0] for _ in range(4)] == [2, 2, 2, 2]


async def test_first_stream_checks_the_stored_file_identity(bots):
    bot = _bot()
    url = bots(bot)
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            await response.read()
    assert bot.calls[0][3] == "abcdef123456"
    await wait_for_release()


async def _silent(lease, window=5.0):
    """Seconds the lease waited on a reply that never comes."""
    started = asyncio.get_running_loop().time()
    with pytest.raises(TimeoutError):
        await lease.fetch(asyncio.Event().wait(), Deadline(window))
    return asyncio.get_running_loop().time() - started


async def test_silence_is_judged_sooner_for_a_replacement(bots, monkeypatch):
    bots(_bot(), _bot(), _bot())
    monkeypatch.setattr(sr, "STALL_SWITCH_SECONDS", 0.8)
    monkeypatch.setattr(sr, "NEXT_STALL_SWITCH_SECONDS", 0.1)
    lease = sr._ClientLease(1)
    assert 0.75 <= await _silent(lease)
    assert lease.recover(Deadline(5))
    assert await _silent(lease) < 0.7
    assert lease.recover(Deadline(5))
    assert 0.95 <= await _silent(lease, 1), "the last client gets all the time left"
    lease.release()
    assert not sr._leases


@pytest.mark.parametrize("evidence", ["silent", "late"])
async def test_slow_link_does_not_switch_or_blame_clients(bots, evidence):
    """Regression: on a slow link every bot looked silent, and switching made downloads fail."""
    bots(_bot(), _bot(), _bot())
    now = asyncio.get_running_loop().time()
    mine, *others = [sr._ClientLease(i) for i in range(3)]
    for other in others:
        if evidence == "silent":
            other._silent_since = now - 60
        else:
            sr._late_replies[other.client_id] = now + 60
    assert await _silent(mine, 0.6) == pytest.approx(0.6, abs=0.1)
    assert not mine.recover(Deadline(0))
    assert sr._client_failures == {}
    for lease in (mine, *others):
        lease.release()


async def test_patience_scales_with_the_measured_speed(bots, monkeypatch):
    """Regression: on a full but fast link a broken bot was never replaced."""
    monkeypatch.setattr(sr, "SLOW_LINK_BYTES_PER_STREAM", 100)
    monkeypatch.setattr(sr, "RATE_WINDOW_SECONDS", 10)
    bots(_bot(), _bot(), _bot())
    mine, *others = [sr._ClientLease(i) for i in range(3)]
    for other in others:
        other._silent_since = asyncio.get_running_loop().time() - 60
    others[0].progressed(6000)
    assert mine._patience() == pytest.approx(0.5), "3 streams x 100 bytes at 600 bytes/s"
    assert 0.45 <= await _silent(mine)
    assert mine.recover(Deadline(5))
    assert set(sr._client_failures) == {0}
    for lease in (mine, *others):
        lease.release()


async def test_one_silent_client_is_replaced_while_the_others_deliver(bots):
    bots(_bot(), _bot(), _bot(), _bot())
    leases = [sr._ClientLease(i) for i in range(4)]
    leases[1]._silent_since = asyncio.get_running_loop().time() - 60
    assert await _silent(leases[0]) < 1, "one other silent bot of three is no slow link"
    assert leases[0].recover(Deadline(5))
    assert set(sr._client_failures) == {0}
    for lease in leases:
        lease.release()


async def test_late_reply_is_kept_and_remembered_as_a_slow_link(bots):
    bots(_bot(), _bot())
    lease = sr._ClientLease(1)
    work_loads[1] = sr.MAX_CONCURRENT_PER_CLIENT
    assert await lease.fetch(asyncio.sleep(0.3, "reply"), Deadline(5)) == "reply"
    assert lease.client_id in sr._late_replies
    lease.release()


async def test_window_end_is_final_and_blames_no_client_cut_short(bots):
    bots(_bot(), _bot(), _bot())
    lease = sr._ClientLease(1)
    first = lease.client_id
    lease.stalled_for = 0.2
    assert lease.recover(Deadline(5))
    lease.stalled_for = 0.05
    assert not lease.recover(Deadline(0.05)), "uvloop can fire the window's timer slightly early"
    assert set(sr._client_failures) == {first}, "a client cut short by the window is not blamed"
    lease.release()


async def test_impatient_viewer_is_not_sent_back_to_a_dead_client(bots, monkeypatch):
    """Regression: a player leaving before the stall limit got the same dead bot on every retry."""
    monkeypatch.setattr(sr, "STALL_SWITCH_SECONDS", 15)
    monkeypatch.setattr(sr, "ABANDONED_SECONDS", 0.2)
    dead, healthy = _bot(0, "stall"), _bot()
    url = bots(dead, healthy)
    timeout = aiohttp.ClientTimeout(total=0.5)
    async with aiohttp.ClientSession() as session:
        with pytest.raises(TimeoutError):
            await session.get(url, timeout=timeout)
        await wait_for_release()
        async with session.get(url, timeout=timeout) as response:
            assert await response.read() == SWITCH_DATA
    assert (len(dead.calls), len(healthy.calls)) == (1, 1)
    assert sr._client_failures[0][0] == 0, "leaving is no proof of a failure"


@pytest.mark.parametrize("reason", ["quick", "slow link"])
async def test_leaving_viewer_does_not_rest_a_healthy_client(bots, monkeypatch, reason):
    monkeypatch.setattr(sr, "ABANDONED_SECONDS", 5 if reason == "quick" else 0.05)
    bots(_bot(), _bot())
    mine, other = sr._ClientLease(1), sr._ClientLease(2)
    if reason == "slow link":
        other._silent_since = asyncio.get_running_loop().time() - 60
    waiting = asyncio.create_task(mine.fetch(asyncio.Event().wait(), Deadline(5)))
    await asyncio.sleep(0.1)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert sr._client_failures == {}
    mine.release()
    other.release()


async def test_patience_is_bounded_with_many_streams_or_no_traffic(bots):
    """Regression: a dead bot outlasted the idle timeout with 6 streams per bot, or when all were silent."""
    bots(*[_bot() for _ in range(8)])
    leases = [sr._ClientLease(i) for i in range(16)] + [object.__new__(sr._ClientLease) for _ in range(32)]
    now = asyncio.get_running_loop().time()
    for index, lease in enumerate(leases):
        lease.client_id, lease._silent_since = index % 8, now - 60
        sr._leases.add(lease)
    assert leases[0]._patience() == sr.DEAD_LINK_SECONDS
    leases[1].progressed(15 * 1024 * 1024 * sr.RATE_WINDOW_SECONDS)
    assert leases[0]._patience() == pytest.approx(20 * 24 / 15)


async def test_connections_are_kept_while_another_stream_uses_the_client(bots):
    broken, healthy = _bot(1, "stall"), _bot()
    url = bots(broken, healthy)
    work_loads.update({0: 1, 1: 1})
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert await response.read() == SWITCH_DATA
    assert (len(broken.calls), broken.resets) == (1, 0)


async def test_impatient_viewer_leaves_a_dead_client_even_when_the_link_seems_slow(bots, monkeypatch):
    """Regression: another client's late reply kept every retry on the same dead bot."""
    monkeypatch.setattr(sr, "ABANDONED_SECONDS", 0.05)
    bots(*[_bot() for _ in range(4)])
    other = sr._ClientLease(2)
    sr._late_replies[other.client_id] = asyncio.get_running_loop().time() + 60
    other.progressed(1024)
    used = []
    for _ in range(3):
        lease = sr._ClientLease(1)
        used.append(lease.client_id)
        waiting = asyncio.create_task(lease.fetch(asyncio.Event().wait(), Deadline(5)))
        await asyncio.sleep(0.1)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        lease.release()
    other.release()
    assert len(set(used)) == 3
    assert sr._client_failures == {}


async def test_file_shorter_than_stored_blames_no_client(bots):
    """Regression: a wrong stored size rested every bot for a minute."""
    clients = [_bot(0, "short") for _ in range(3)]
    url = bots(*clients)
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert response.status == 500
    assert [len(client.calls) for client in clients] == [1, 1, 1]
    assert sr._client_failures == {}


async def test_lone_stalled_client_gets_new_connections_when_the_others_fill_up(bots, monkeypatch):
    stalled, other = _bot(1, "stall"), _bot()
    url = bots(stalled, other)
    recover = sr._ClientLease.recover

    def filled_up(self, window, **kwargs):
        work_loads[1] = sr.MAX_CONCURRENT_PER_CLIENT
        return recover(self, window, **kwargs)

    monkeypatch.setattr(sr._ClientLease, "recover", filled_up)
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            work_loads[1] = 0
            stalled.good_chunks = None
            assert await response.read() == SWITCH_DATA
    assert (len(stalled.calls), stalled.resets, other.calls) == (2, 1, [])
    assert not stalled.reopened_during_reset, "wzgram keeps the dead sessions of a pool in use"
    work_loads[1] = 0


@pytest.mark.parametrize("cause", ["missing", "wrong-tag"])
async def test_a_dead_fallback_link_costs_one_telegram_lookup(server, monkeypatch, cause):
    """Regression: every request for a dead link asked Telegram again."""
    base, holder = server
    streamer = holder["streamer"]
    url = base
    if cause == "missing":
        async def missing(message_id, *_args, **_kwargs):
            streamer.get_message_calls.append(message_id)
            raise FileNotFound("Message 1 not found")

        monkeypatch.setattr(streamer, "get_message", missing)
    else:
        url = base.replace(FALLBACK_TOKEN, "1-deadbeef")
    async with aiohttp.ClientSession() as session:
        for _ in range(5):
            async with session.get(url) as response:
                assert response.status == 404
        work_loads[0] = sr.MAX_CONCURRENT_PER_CLIENT
        async with session.get(url) as response:
            assert response.status == 404, "a known dead link needs no stream slot"
        work_loads[0] = 0
    assert len(streamer.get_message_calls) == 1


async def test_a_throttled_fallback_link_is_not_treated_as_dead(server):
    base, holder = server
    healthy = holder["streamer"]
    holder["streamer"] = FakeStreamer("throttled_fetch")
    async with aiohttp.ClientSession() as session:
        async with session.get(base) as response:
            assert response.status == 503
        holder["streamer"] = healthy
        async with session.get(base) as response:
            assert response.status == 200
