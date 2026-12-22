"""HTTP downloads, Range streaming, and player pages."""

import asyncio
import gzip
import hashlib
import hmac
import math
import os
import re
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Literal, NamedTuple, NoReturn
from urllib.parse import quote

from aiohttp import web
from bson.errors import BSONError
from pymongo.errors import PyMongoError
from pyrogram.errors import Flood, MessageIdInvalid
from pyrogram.types import Message

from Thunder import __version__, uptime_seconds
from Thunder.bot import StreamBot, multi_clients, work_loads
from Thunder.server.exceptions import FileNotFound, InvalidHash, StreamRetryable, StreamThrottled
from Thunder.utils.bot_utils import (
    FALLBACK_HASH_LENGTH,
    build_fallback_tag,
    build_media_paths,
)
from Thunder.utils.canonical_files import (
    PUBLIC_HASH_LENGTH,
    get_file_by_hash,
)
from Thunder.utils.custom_dl import CHUNK_SIZE, RETRYABLE_STREAM_ERRORS, ByteStreamer
from Thunder.utils.file_properties import default_media_name, normalize_mime_type
from Thunder.utils.flood_wait import (
    FLOOD_WAIT_ERRORS,
    Deadline,
    FloodBudget,
    flood_wait_seconds,
)
from Thunder.utils.logger import logger
from Thunder.utils.render_template import render_fallback_page, render_media_page
from Thunder.utils.time_format import get_readable_time
from Thunder.vars import Var

routes = web.RouteTableDef()

MAX_CONCURRENT_PER_CLIENT = 8
OVERLOAD_RETRY_AFTER_SECONDS = 2
STREAM_CLOSE_TIMEOUT_SECONDS = 5
# A bot silent for this long, or longer on a slow link, hands its stream to another. The total
# pause should stay under players' ~30s timeout.
STALL_SWITCH_SECONDS = 15
# The viewer has already waited once, so a replacement that is silent too gets less time.
NEXT_STALL_SWITCH_SECONDS = 8
# wzgram fetches 15 MiB in parallel, so on a full link that much per stream can pass before the
# first piece is complete. With some margin, this is what a healthy bot may need to deliver.
SLOW_LINK_BYTES_PER_STREAM = 20 * 1024 * 1024
RATE_WINDOW_SECONDS = 30
# Beyond this many streams per bot, wzgram's request limits keep a healthy bot's silence from growing.
MAX_SLOW_STREAMS_PER_CLIENT = 3
# Patience when no viewer receives anything, so the speed is unknown.
DEAD_LINK_SECONDS = 45
# Some players give up after about 8s. Silence this long before a viewer leaves rests the client,
# so the retry goes to another one.
ABANDONED_SECONDS = 5
# Any bot can fail and recover, so a failing one is only picked last, and only this long.
CLIENT_REST_SECONDS = 60
_SWITCH_ERRORS = (StreamRetryable, *RETRYABLE_STREAM_ERRORS)
MAX_TELEGRAM_MESSAGE_ID = 2_147_483_647
RANGE_SPEC_REGEX = re.compile(r"^(?P<start>[0-9]*)-(?P<end>[0-9]*)$")
VALID_PUBLIC_HASH_REGEX = re.compile(rf"^[0-9a-f]{{{PUBLIC_HASH_LENGTH}}}\Z")
VALID_FALLBACK_TOKEN_REGEX = re.compile(
    rf"^([1-9][0-9]{{0,9}})-([0-9a-f]{{{FALLBACK_HASH_LENGTH}}})\Z"
)
VALID_DISPOSITIONS = {"inline", "attachment"}
# Passive media token grammar without '*'; +xml subtypes are rejected in resolve_media_disposition().
_SAFE_INLINE_MEDIA_TYPE_RE = re.compile(r"^(?:video|audio|image)/[!#$%&'+\-.^_`|~0-9a-z]+$")
# Use sandbox alone: default-src 'none' blocks native Chromium MediaDocument playback.
INLINE_MEDIA_CSP = "sandbox"

MEDIA_CACHE_CONTROL = "public, max-age=31536000"
MEDIA_ALLOW_HEADERS = "Range, Content-Type, If-None-Match, If-Range"
MEDIA_EXPOSE_HEADERS = (
    "Content-Length, Content-Range, Content-Disposition, ETag, Accept-Ranges, Retry-After")

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": MEDIA_ALLOW_HEADERS,
    "Access-Control-Expose-Headers": MEDIA_EXPOSE_HEADERS,
}

# Repeat requests for one file stay on the client that has its message and media
# sessions warm, unless that client is this many streams above the least loaded.
AFFINITY_LOAD_SLACK = 1
MAX_AFFINITY_ENTRIES = 4096

streamers = {}
_client_last_used: dict[int, int] = {}
_selection_sequence = 0
_file_affinity: OrderedDict[int, int] = OrderedDict()
# client ID -> (failed streams since start, monotonic end of its rest)
_client_failures: dict[int, tuple[int, float]] = {}
# client ID -> loop time until which a reply that came late counts as evidence of a slow link
_late_replies: dict[int, float] = {}
# (loop time, bytes) recently sent to viewers
_delivered: deque[tuple[float, int]] = deque()

HEADERS_SENT_KEY = web.RequestKey("thunder_media_headers_sent", bool)


def reset_selection_state() -> None:
    global _selection_sequence
    _client_last_used.clear()
    _file_affinity.clear()
    _client_failures.clear()
    _late_replies.clear()
    _delivered.clear()
    _selection_sequence = 0


def forget_client(client_id: int) -> None:
    """Drop cached streamer and selection state for a removed client."""
    streamers.pop(client_id, None)
    _client_last_used.pop(client_id, None)
    _client_failures.pop(client_id, None)
    _late_replies.pop(client_id, None)
    for key in [key for key, cid in _file_affinity.items() if cid == client_id]:
        del _file_affinity[key]


def get_streamer(client_id: int) -> ByteStreamer:
    client = multi_clients[client_id]
    streamer = streamers.get(client_id)
    if streamer is None or streamer.client is not client:
        streamer = ByteStreamer(client)
        streamers[client_id] = streamer
    return streamer


class CanonicalToken(NamedTuple):
    value: str
    kind: Literal["canonical"] = "canonical"


class FallbackToken(NamedTuple):
    value: str
    message_id: int
    tag: str
    kind: Literal["fallback"] = "fallback"


MediaToken = CanonicalToken | FallbackToken


def parse_media_token(token: str) -> MediaToken:
    normalized = token.lower()
    if VALID_PUBLIC_HASH_REGEX.match(normalized):
        return CanonicalToken(normalized)
    match = VALID_FALLBACK_TOKEN_REGEX.match(normalized)
    if match:
        message_id = int(match.group(1))
        if message_id <= MAX_TELEGRAM_MESSAGE_ID:
            return FallbackToken(normalized, message_id, match.group(2))
    raise InvalidHash("Invalid media token")


def validate_public_hash(public_hash: str) -> str:
    secure_hash = public_hash.strip().lower()
    if len(secure_hash) != PUBLIC_HASH_LENGTH or not VALID_PUBLIC_HASH_REGEX.match(secure_hash):
        raise InvalidHash("Invalid canonical file hash")
    return secure_hash


def _overload_headers(retry_after: int | float = OVERLOAD_RETRY_AFTER_SECONDS) -> dict[str, str]:
    delay = retry_after if math.isfinite(retry_after) else OVERLOAD_RETRY_AFTER_SECONDS
    return {**CORS_HEADERS, "Retry-After": str(max(1, math.ceil(delay)))}


def _unavailable(
    text: str,
    retry_after: int | float = OVERLOAD_RETRY_AFTER_SECONDS,
) -> web.HTTPServiceUnavailable:
    return web.HTTPServiceUnavailable(text=text, headers=_overload_headers(retry_after))


def _too_many_requests(
    text: str,
    retry_after: int | float = OVERLOAD_RETRY_AFTER_SECONDS,
) -> web.HTTPTooManyRequests:
    return web.HTTPTooManyRequests(text=text, headers=_overload_headers(retry_after))


async def _load_canonical_record(secure_hash: str) -> dict:
    """Look up a canonical record, keeping outages distinct from true misses."""
    try:
        record = await get_file_by_hash(secure_hash)
    except PyMongoError as e:
        # pymongo messages can embed URI credentials; log the type only.
        logger.error(f"Canonical lookup failed for {secure_hash}: {type(e).__name__}")
        raise _unavailable(
            "File index is temporarily unavailable. Please retry shortly.") from e
    except BSONError as e:
        # A corrupt stored record is not retryable, and its message may embed data.
        logger.error(f"Canonical record decode failed for {secure_hash}: {type(e).__name__}")
        raise web.HTTPInternalServerError(
            text="Stored file record is invalid.", headers=CORS_HEADERS) from e
    if not record:
        raise FileNotFound("Canonical file not found")
    return record


def _failure_state(cid: int) -> tuple[int, float]:
    return _client_failures.get(cid, (0, 0.0))


def _is_resting(cid: int) -> bool:
    return time.monotonic() < _failure_state(cid)[1]


def _selection_key(cid: int, load: int) -> tuple[bool, int, int]:
    return _is_resting(cid), load, _client_last_used.get(cid, 0)


def _inspect_work_loads() -> tuple[int, int, int, int | None]:
    """Single-pass scan returning (total, min_load, max_load, best_client_id)."""
    total = 0
    min_load = 0
    max_load = 0
    first = True
    best_cid: int | None = None
    best_key: tuple[bool, int, int] | None = None
    for cid, load in work_loads.items():
        total += load
        if first:
            min_load = max_load = load
            first = False
        else:
            if load < min_load:
                min_load = load
            if load > max_load:
                max_load = load
        if load < MAX_CONCURRENT_PER_CLIENT:
            key = _selection_key(cid, load)
            if best_key is None or key < best_key:
                best_key = key
                best_cid = cid
    return total, min_load, max_load, best_cid


def _raise_for_work_loads(total: int, min_load: int, max_load: int, best_cid: int | None) -> None:
    if not work_loads:
        # Transient, like the saturated case below: a 500 implies a broken
        # origin when the right answer is to retry.
        raise _unavailable(
            "No available clients to handle the request. Please try again later.")
    if best_cid is None:
        load_range = f"~{min_load}–{max_load}" if min_load != max_load else f"~{min_load}"
        raise _unavailable(
            "All Telegram clients are currently at capacity "
            f"({load_range} active streams). Please retry shortly."
        )
    cap = Var.MAX_CONCURRENT_STREAMS_TOTAL
    if cap > 0 and total >= cap:
        raise _too_many_requests(
            f"Server is handling the maximum of {cap} concurrent streams. Please retry shortly."
        )


def _raise_if_overloaded() -> None:
    _raise_for_work_loads(*_inspect_work_loads())


def _affine_client(affinity_key: int | None, best_cid: int) -> int | None:
    """The file's last client, unless `best_cid` is clearly better: less loaded or not resting."""
    if affinity_key is None:
        return None
    cid = _file_affinity.get(affinity_key)
    if cid is None:
        return None
    load = work_loads.get(cid)
    if (load is None or load >= MAX_CONCURRENT_PER_CLIENT
            or load > work_loads[best_cid] + AFFINITY_LOAD_SLACK
            or (_is_resting(cid) and not _is_resting(best_cid))):
        return None
    return cid


def _remember_affinity(affinity_key: int, cid: int) -> None:
    _file_affinity[affinity_key] = cid
    _file_affinity.move_to_end(affinity_key)
    while len(_file_affinity) > MAX_AFFINITY_ENTRIES:
        _file_affinity.popitem(last=False)


def select_optimal_client(affinity_key: int | None = None) -> tuple[int, ByteStreamer]:
    """Pick the least-loaded client; `affinity_key` (a BIN message ID) prefers its last client."""
    total, min_load, max_load, best_cid = _inspect_work_loads()
    _raise_for_work_loads(total, min_load, max_load, best_cid)
    assert best_cid is not None
    chosen = _affine_client(affinity_key, best_cid)
    if chosen is None:
        chosen = best_cid
    global _selection_sequence
    streamer = get_streamer(chosen)
    _selection_sequence += 1
    _client_last_used[chosen] = _selection_sequence
    if affinity_key is not None:
        _remember_affinity(affinity_key, chosen)
    return chosen, streamer


class _ClientLease:
    """One request's stream slot, movable to another client when its bot stops delivering."""

    __slots__ = ("message_id", "client_id", "streamer", "stalled_for", "_silent_since", "_slot", "_tried")

    def __init__(self, message_id: int) -> None:
        self.message_id = message_id
        self.stalled_for: float | None = None
        self._silent_since: float | None = None
        self._take(*select_optimal_client(message_id))
        self._tried = {self.client_id}

    def _take(self, client_id: int, streamer: ByteStreamer) -> None:
        self.client_id = client_id
        self.streamer = streamer
        self._slot = streamers.get(client_id)
        work_loads[client_id] += 1
        _leases.add(self)

    def _alternate(self) -> int | None:
        candidates = [
            (_selection_key(cid, load), cid) for cid, load in work_loads.items()
            if cid not in self._tried and load < MAX_CONCURRENT_PER_CLIENT
        ]
        return min(candidates)[1] if candidates else None

    def _patience(self) -> float:
        """Seconds of silence that show this client is broken rather than its link slow."""
        patience = STALL_SWITCH_SECONDS if len(self._tried) == 1 else NEXT_STALL_SWITCH_SECONDS
        now = asyncio.get_running_loop().time()
        others = [lease for lease in _leases if lease.client_id != self.client_id]
        # Slow links deliver in bursts, so a late reply counts for a while after it arrives.
        slow = {lease.client_id for lease in others
                if now < _late_replies.get(lease.client_id, 0)
                or (lease._silent_since is not None
                    and now - lease._silent_since >= NEXT_STALL_SWITCH_SECONDS)}
        if not slow or 2 * len(slow) < len({lease.client_id for lease in others}):
            return patience
        sent = sum(size for when, size in _delivered if now - when <= RATE_WINDOW_SECONDS)
        if not sent:
            return DEAD_LINK_SECONDS
        streams = min(len(_leases), MAX_SLOW_STREAMS_PER_CLIENT * len(work_loads))
        return max(patience, SLOW_LINK_BYTES_PER_STREAM * streams * RATE_WINDOW_SECONDS / sent)

    def _rest(self, failures: int) -> None:
        if self.client_id in work_loads:
            _client_failures[self.client_id] = (
                _failure_state(self.client_id)[0] + failures, time.monotonic() + CLIENT_REST_SECONDS)

    async def fetch[T](self, call: Awaitable[T], window: Deadline) -> T:
        """Await one Telegram reply within `window`, giving up early on a broken client.

        A reply that is only slow must not be cancelled: Telegram sends it anyway, so asking
        another client for it would load a slow link twice.
        """
        loop = asyncio.get_running_loop()
        started = self._silent_since = loop.time()
        self.stalled_for = None
        timer = asyncio.timeout(window.remaining())

        def check() -> None:
            nonlocal handle
            left = started + self._patience() - loop.time()
            # Timers can fire slightly early.
            if left > 0.01 or self._alternate() is None:
                handle = loop.call_later(min(left, 1) if left > 0.01 else 1, check)
            else:
                timer.reschedule(loop.time())

        handle = loop.call_later(
            STALL_SWITCH_SECONDS if len(self._tried) == 1 else NEXT_STALL_SWITCH_SECONDS, check)
        try:
            async with timer:
                reply = await call
            if loop.time() - started >= NEXT_STALL_SWITCH_SECONDS:
                _late_replies[self.client_id] = loop.time() + CLIENT_REST_SECONDS
            return reply
        except asyncio.CancelledError:
            # The viewer left. A slow link may be to blame, so then only the retry goes elsewhere.
            if loop.time() - started >= ABANDONED_SECONDS:
                if self._patience() <= STALL_SWITCH_SECONDS:
                    self._rest(failures=0)
                else:
                    _file_affinity.pop(self.message_id, None)
            raise
        finally:
            handle.cancel()
            self._silent_since = None
            if timer.expired():
                self.stalled_for = loop.time() - started

    def recover(self, window: Deadline, *, blame: bool = True) -> bool:
        """Rest the failed client; True when the request can go on, here or on another client."""
        # Out of time is not broken: the link may be slow, or the window nearly over.
        if blame and (self.stalled_for is None or self.stalled_for >= self._patience() - 0.1):
            self._rest(failures=1)
        # uvloop timers can fire early, so a sliver of time left still means the window ended.
        if window.remaining() <= 0.1:
            return False
        # The others may have filled up since the timer fired; go on here then.
        return self._switch() or self.stalled_for is not None

    def _switch(self) -> bool:
        client_id = self._alternate()
        if client_id is None:
            return False
        streamer = get_streamer(client_id)
        self.release()
        self._take(client_id, streamer)
        self._tried.add(client_id)
        _remember_affinity(self.message_id, client_id)
        return True

    def progressed(self, size: int) -> None:
        self._tried = {self.client_id}
        now = asyncio.get_running_loop().time()
        _delivered.append((now, size))
        while now - _delivered[0][0] > RATE_WINDOW_SECONDS:
            _delivered.popleft()

    def release(self) -> None:
        _leases.discard(self)
        # A replaced or removed client's load was reset with it.
        if self.client_id in work_loads and streamers.get(self.client_id) is self._slot:
            work_loads[self.client_id] = max(0, work_loads[self.client_id] - 1)


_leases: set[_ClientLease] = set()


def get_content_disposition(query: Mapping[str, str]) -> str:
    disposition = query.get("disposition", "attachment").strip().lower()
    return disposition if disposition in VALID_DISPOSITIONS else "attachment"


def _is_safe_inline_mime(normalized: str) -> bool:
    return bool(
        _SAFE_INLINE_MEDIA_TYPE_RE.fullmatch(normalized)
        and not normalized.endswith("+xml")
    )


def resolve_media_disposition(
    query: Mapping[str, str],
    mime_type: str | None,
    *,
    forced: Literal["inline", "attachment"] | None = None,
) -> str:
    """Honor inline only for safe passive media types; force everything else to attachment."""
    requested = forced if forced is not None else get_content_disposition(query)
    if requested != "inline":
        return "attachment"
    return "inline" if _is_safe_inline_mime(normalize_mime_type(mime_type)) else "attachment"


class RangeSelection(NamedTuple):
    """Resolved byte range; partial is True only when a Range was honored (206)."""

    start: int
    end: int
    partial: bool


def _unsatisfiable_range(file_size: int) -> web.HTTPRequestRangeNotSatisfiable:
    return web.HTTPRequestRangeNotSatisfiable(
        headers={**CORS_HEADERS, "Content-Range": f"bytes */{file_size}"})


def parse_range_header(range_header: str, file_size: int) -> RangeSelection:
    """Resolve Range; end is clamped, unknown units/multi-ranges/oversized numbers are ignored."""
    full = RangeSelection(0, file_size - 1, False)
    if not range_header:
        return full

    unit, separator, spec = range_header.partition("=")
    if not separator or unit.strip().lower() != "bytes":
        return full

    if "," in spec:
        members = [part.strip() for part in spec.split(",") if part.strip()]
        if not members:
            raise web.HTTPBadRequest(
                text=f"Invalid range header: {range_header}",
                headers={**CORS_HEADERS, "X-Content-Type-Options": "nosniff"},
            )
        for member in members:
            match = RANGE_SPEC_REGEX.fullmatch(member)
            if not match or not any(match.groups()):
                raise web.HTTPBadRequest(
                    text=f"Invalid range header: {range_header}",
                    headers={**CORS_HEADERS, "X-Content-Type-Options": "nosniff"},
                )
        return full

    match = RANGE_SPEC_REGEX.fullmatch(spec.strip())
    if not match or not any(match.groups()):
        raise web.HTTPBadRequest(
            text=f"Invalid range header: {range_header}",
            headers={**CORS_HEADERS, "X-Content-Type-Options": "nosniff"},
        )

    start_str = match.group("start")
    end_str = match.group("end")

    if start_str:
        try:
            start = int(start_str)
            end = min(int(end_str), file_size - 1) if end_str else file_size - 1
        except ValueError:
            # CPython caps decimal int() at 4300 digits; ignore rather than 500.
            return full
        if start >= file_size or start > end:
            raise _unsatisfiable_range(file_size)
        return RangeSelection(start, end, True)

    try:
        suffix_len = int(end_str)
    except ValueError:
        return full
    if suffix_len <= 0:
        raise _unsatisfiable_range(file_size)
    return RangeSelection(max(file_size - suffix_len, 0), file_size - 1, True)


def _retryable(e: StreamRetryable, text: str) -> web.HTTPServiceUnavailable:
    return _unavailable(text, e.retry_after)


def _resolve_unique_id(file_info: dict) -> str:
    unique_id = file_info.get("unique_id") or file_info.get("file_unique_id")
    if not unique_id:
        raise FileNotFound("File unique ID not found in info.")
    return unique_id


def _resolve_filename(file_info: dict, mime_type: str, unique_id: str) -> str:
    return default_media_name(file_info.get("file_name"), mime_type, unique_id)


def _media_etag(unique_id: str, disposition: str) -> tuple[str, str]:
    """Return the opaque ETag value and its quoted header form.

    The content-scoped unique ID (not the message ID) keeps the validator
    stable across routes and BIN re-copies; the disposition is part of the
    selected representation because it changes Content-Disposition.
    """
    value = hashlib.sha256(f"{unique_id}:{disposition}".encode()).hexdigest()
    return value, f'"{value}"'


_ENTITY_TAG_RE = re.compile(r'(?:W/)?"([!\x23-\x7E\x80-\xff]*)"')
_QVALUE_RE = re.compile(r"^(?:0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)$")


def _if_none_match_matches(request: web.Request, etag_value: str) -> bool:
    """Weak comparison across all If-None-Match lines per RFC 9110 §13.1.2."""
    raw_headers = request.headers.getall("If-None-Match", ())
    if not raw_headers:
        return False
    combined = ", ".join(raw_headers).strip(" \t")
    if not combined:
        return False
    if combined == "*":
        return True

    length = len(combined)
    pos = 0
    matched = False
    while pos < length:
        while pos < length and combined[pos] in " \t,":
            pos += 1
        if pos >= length:
            break
        match = _ENTITY_TAG_RE.match(combined, pos)
        if match is None:
            return False
        candidate = match.group(1)
        pos = match.end()
        while pos < length and combined[pos] in " \t":
            pos += 1
        if pos < length:
            if combined[pos] != ",":
                return False
            pos += 1
        if candidate == etag_value:
            matched = True
    return matched


def _merge_qvalue(current: float | None, value: float) -> float:
    if current == 0.0 or value == 0.0:
        return 0.0
    return value if current is None else max(current, value)


def _negotiate_asset_encoding(header_values: Sequence[str]) -> Literal["gzip", "identity"] | None:
    """Choose 'gzip' or 'identity' from Accept-Encoding, or None if both are excluded."""
    gzip_q: float | None = None
    identity_q: float | None = None
    wildcard_q: float | None = None
    for raw in header_values:
        for item in raw.split(","):
            parts = item.split(";")
            coding = parts[0].strip(" \t").lower()
            if coding not in ("gzip", "x-gzip", "identity", "*"):
                continue
            q = 1.0
            seen_q = False
            valid = True
            for param in parts[1:]:
                key, sep, val = param.partition("=")
                if not sep or key.strip(" \t").lower() != "q":
                    continue
                if seen_q:
                    valid = False
                    break
                q_str = val.strip(" \t")
                if not _QVALUE_RE.fullmatch(q_str):
                    valid = False
                    break
                seen_q = True
                q = float(q_str)
            if not valid:
                continue
            if coding == "*":
                wildcard_q = _merge_qvalue(wildcard_q, q)
            elif coding == "identity":
                identity_q = _merge_qvalue(identity_q, q)
            else:
                gzip_q = _merge_qvalue(gzip_q, q)

    eff_gzip = gzip_q if gzip_q is not None else (wildcard_q if wildcard_q is not None else 0.0)
    identity_explicit = identity_q is not None or wildcard_q is not None
    eff_identity = (
        identity_q if identity_q is not None else (wildcard_q if wildcard_q is not None else 1.0)
    )
    if eff_gzip == 0.0 and eff_identity == 0.0:
        return None
    if eff_gzip > 0.0:
        return "identity" if identity_explicit and eff_identity > eff_gzip else "gzip"
    return "identity"


def _read_and_compress_asset(path: Path) -> tuple[str, bytes, bytes]:
    with path.open("rb") as handle:
        st = os.fstat(handle.fileno())
        raw = handle.read()
    return f"{st.st_mtime_ns:x}-{st.st_size:x}", raw, gzip.compress(raw, 6)


def _not_modified_response(etag: str, *, csp: str | None = None) -> web.Response:
    # No body and no representation headers: aiohttp keeps whatever is set
    # explicitly on a 304, so do not reuse the media header dict.
    headers = {
        "ETag": etag,
        "Cache-Control": MEDIA_CACHE_CONTROL,
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": MEDIA_EXPOSE_HEADERS,
    }
    if csp:
        headers["Content-Security-Policy"] = csp
    return web.Response(status=304, headers=headers)


_DISPOSITION_BLOCKED_CHARS = frozenset(
    (*range(0x20), 0x7F, *range(0x80, 0xA0), *range(0x202A, 0x202F), *range(0x2066, 0x206A))
)


def build_content_disposition(disposition: str, filename: str) -> str:
    """Emit both the ASCII fallback and the RFC 5987 UTF-8 form."""
    safe_filename = filename if isinstance(filename, str) else "file"
    clean = "".join(ch for ch in safe_filename if ord(ch) not in _DISPOSITION_BLOCKED_CHARS)
    clean = clean.replace("\\", "_").replace("/", "_") or "file"
    ascii_name = clean.encode("ascii", "replace").decode("ascii").replace('"', "'").strip()
    if not ascii_name:
        ascii_name = "file"
    return (f'{disposition}; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(clean, safe='')}")


class _PreparedMedia(NamedTuple):
    file_size: int
    start: int
    end: int
    content_length: int
    headers: dict[str, str]
    partial: bool
    early_response: web.StreamResponse | None = None


def _response_content_type(raw_mime: object, normalized_mime: str) -> str:
    safe_fallback = (
        normalized_mime
        if not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in normalized_mime)
        else "application/octet-stream"
    )
    if isinstance(raw_mime, str):
        cleaned = raw_mime.strip()
        if (
            cleaned
            and not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned)
            and cleaned.split(";", 1)[0].strip().lower() == safe_fallback
        ):
            return cleaned
    return safe_fallback


def _prepare_media_request(
    request: web.Request,
    file_info: dict,
    unique_id: str,
    *,
    forced_disposition: Literal["inline", "attachment"] | None = None,
) -> _PreparedMedia:
    file_size = int(file_info.get('file_size', 0) or 0)
    if file_size <= 0:
        raise FileNotFound("File size is reported as zero or unavailable.")

    raw_mime = file_info.get("mime_type")
    normalized_mime = normalize_mime_type(raw_mime)
    content_type = _response_content_type(raw_mime, normalized_mime)
    disposition = resolve_media_disposition(request.query, raw_mime, forced=forced_disposition)
    etag_value, etag = _media_etag(unique_id, disposition)
    csp = INLINE_MEDIA_CSP if disposition == "inline" else None

    # If-None-Match is evaluated before Range (RFC 9110 §13.2.2), so a
    # matching validator wins even over a malformed or unsatisfiable Range.
    if _if_none_match_matches(request, etag_value):
        return _PreparedMedia(0, 0, 0, 0, {}, False, _not_modified_response(etag, csp=csp))

    filename = _resolve_filename(file_info, normalized_mime, unique_id)
    # Range handling is GET-only (RFC 9110 §14.2): HEAD always describes the
    # full representation and never carries Content-Range.
    range_header = ""
    if request.method != "HEAD":
        range_values = request.headers.getall("Range", ())
        if len(range_values) == 1:
            range_header = range_values[0]
    if range_header:
        if_range_values = request.headers.getall("If-Range", ())
        # Strong comparison only; weak, date-form, or multiple If-Range headers never match.
        if len(if_range_values) > 1 or (
            if_range_values and if_range_values[0].strip(" \t") != etag
        ):
            range_header = ""
    selection = parse_range_header(range_header, file_size)
    start, end = selection.start, selection.end
    content_length = end - start + 1

    headers = {
        "Content-Type": content_type,
        "Content-Length": str(content_length),
        "Content-Disposition": build_content_disposition(disposition, filename),
        "Accept-Ranges": "bytes",
        "Cache-Control": MEDIA_CACHE_CONTROL,
        "ETag": etag,
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Headers": MEDIA_ALLOW_HEADERS,
        "Access-Control-Expose-Headers": MEDIA_EXPOSE_HEADERS,
        "X-Content-Type-Options": "nosniff"
    }
    if csp:
        headers["Content-Security-Policy"] = csp
    if selection.partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    return _PreparedMedia(file_size, start, end, content_length, headers, selection.partial)


class _ClientWriteAborted(Exception):
    pass


def _abort_client_write(request: web.Request, response: web.StreamResponse) -> NoReturn:
    response.force_close()
    transport = request.transport
    if transport is not None:
        if hasattr(transport, "abort"):
            transport.abort()
        else:
            transport.close()
    raise _ClientWriteAborted


async def _serve_head_response(request: web.Request, prepared: _PreparedMedia) -> web.StreamResponse:
    response = web.StreamResponse(status=200, headers=prepared.headers)
    idle_timeout = float(Var.STREAM_IDLE_TIMEOUT)
    try:
        async with asyncio.timeout(idle_timeout):
            await response.prepare(request)
            request[HEADERS_SENT_KEY] = True
            await response.write_eof()
    except (ConnectionError, TimeoutError):
        _abort_client_write(request, response)
    return response


async def _close_media_stream(stream: AsyncGenerator[bytes]) -> None:
    try:
        async with asyncio.timeout(STREAM_CLOSE_TIMEOUT_SECONDS):
            await stream.aclose()
    except Exception as e:
        # Never mask the error that unwound the stream.
        logger.error(f"Media stream close failed: {type(e).__name__}", exc_info=True)


async def _serve_media_response(
    request: web.Request,
    *,
    file_info: dict,
    lease: _ClientLease,
    media_ref: int | Message,
    unique_id: str,
    deadline: Deadline,
    budget: FloodBudget | None = None,
    forced_disposition: Literal["inline", "attachment"] | None = None,
):
    prepared = _prepare_media_request(
        request, file_info, unique_id, forced_disposition=forced_disposition
    )
    if prepared.early_response is not None:
        return prepared.early_response
    if request.method == 'HEAD':
        return await _serve_head_response(request, prepared)

    content_length = prepared.content_length
    response = web.StreamResponse(
        status=206 if prepared.partial else 200,
        headers=prepared.headers,
    )

    bytes_sent = 0
    idle_timeout = float(Var.STREAM_IDLE_TIMEOUT)
    client_disconnected = False
    client_timed_out = False

    def open_stream(source: int | Message, flood_budget: FloodBudget | None = None) -> AsyncGenerator[bytes]:
        return lease.streamer.stream_file(
            source,
            offset=prepared.start + bytes_sent,
            limit=content_length - bytes_sent,
            budget=flood_budget,
            max_flood_wait=idle_timeout,
            deadline=None if bytes_sent else deadline,
            expected_unique_id=unique_id,
        )

    # Prepare only when the first payload bytes are ready so a throttled or
    # missing Telegram source still surfaces as 503/404 instead of an aborted 200.
    stream = open_stream(media_ref, budget)
    bytes_to_skip = prepared.start % CHUNK_SIZE
    # Only the source fetch may use the setup budget. Every client write gets the idle
    # budget, so a slow reader cannot hold a slot for the whole setup deadline.
    window = deadline
    try:
        while True:
            if window.remaining() <= 0:
                raise TimeoutError("no media chunk arrived in time")

            old_client, old_streamer = lease.client_id, lease.streamer
            try:
                chunk = await lease.fetch(anext(stream), window)
            except StopAsyncIteration:
                # The stored size may be wrong, which is no client's fault.
                if not lease.recover(window, blame=False):
                    break
                failure = "ended early"
            except _SWITCH_ERRORS as e:
                if not lease.recover(window):
                    raise
                failure = "stalled" if lease.stalled_for is not None else type(e).__name__
            else:
                failure = None

            if failure is not None:
                logger.warning(
                    f"Client {old_client} {failure} for message {lease.message_id} after "
                    f"{bytes_sent} bytes; continuing on client {lease.client_id}")
                await _close_media_stream(stream)
                own_slot = lease.client_id == old_client
                if lease.stalled_for is not None and work_loads.get(old_client, 0) <= own_slot:
                    reset = old_streamer.reset_connections()
                    if own_slot:
                        # wzgram keeps the sessions of a pool in use, so finish before reopening.
                        await asyncio.wait((reset,), timeout=STREAM_CLOSE_TIMEOUT_SECONDS)
                stream = open_stream(lease.message_id)
                bytes_to_skip = (prepared.start + bytes_sent) % CHUNK_SIZE
                continue

            view = memoryview(chunk)
            if bytes_to_skip > 0:
                if len(view) <= bytes_to_skip:
                    bytes_to_skip -= len(view)
                    continue
                view = view[bytes_to_skip:]
                bytes_to_skip = 0

            view = view[:content_length - bytes_sent]

            if len(view):
                try:
                    async with asyncio.timeout(idle_timeout):
                        if not request.get(HEADERS_SENT_KEY):
                            await response.prepare(request)
                            # After prepare(), an HTTPException wedges the connection instead of aborting it.
                            request[HEADERS_SENT_KEY] = True
                        await response.write(view)
                except ConnectionError as e:
                    logger.debug(f"Client disconnected: {type(e).__name__}")
                    client_disconnected = True
                    break
                except TimeoutError:
                    logger.debug("Client write timed out")
                    client_timed_out = True
                    break
                bytes_sent += len(view)
                lease.progressed(len(view))
                window = Deadline(idle_timeout)

            if bytes_sent >= content_length:
                break
    finally:
        await _close_media_stream(stream)

    if client_disconnected or client_timed_out:
        if not request.get(HEADERS_SENT_KEY):
            _abort_client_write(request, response)
        response.force_close()
        return response

    if bytes_sent < content_length:
        media_label = media_ref.id if isinstance(media_ref, Message) else media_ref
        if not request.get(HEADERS_SENT_KEY):
            raise RuntimeError(
                f"Stream ended before any bytes were sent for media {media_label}"
            )
        logger.warning(
            f"Short transfer: sent {bytes_sent} of {content_length} promised "
            f"bytes for media {media_label}; aborting the connection"
        )
        response.force_close()
        raise ConnectionResetError(
            f"stream ended after {bytes_sent} of {content_length} bytes")

    try:
        async with asyncio.timeout(idle_timeout):
            await response.write_eof()
    except (ConnectionError, TimeoutError):
        _abort_client_write(request, response)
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
_asset_locks: dict[str, asyncio.Lock] = {}


@routes.get("/assets/{name}", allow_head=True)
async def player_asset(request: web.Request):
    asset = PLAYER_ASSETS.get(request.match_info["name"])
    if asset is None:
        raise web.HTTPNotFound(text="Asset not found")
    file_name, content_type = asset

    encoding = _negotiate_asset_encoding(request.headers.getall("Accept-Encoding", ()))
    if encoding is None:
        raise web.HTTPNotAcceptable(
            text="Not Acceptable",
            headers={"Vary": "Accept-Encoding"},
        )
    use_gzip = encoding == "gzip"

    path = PLAYER_ASSET_DIR / file_name
    try:
        stat = await asyncio.to_thread(path.stat)
    except OSError as e:
        logger.error(f"Player asset missing: {file_name} - {e}", exc_info=True)
        raise web.HTTPNotFound(text="Asset not found") from e

    # Distinct strong ETags per encoding (RFC 9110 §8.8.3.3); cache stays keyed by source version.
    base_etag = f"{stat.st_mtime_ns:x}-{stat.st_size:x}"
    etag_value = f"{base_etag}-gz" if use_gzip else base_etag
    common = {
        "Cache-Control": ASSET_CACHE_CONTROL,
        "ETag": f'"{etag_value}"',
        "X-Content-Type-Options": "nosniff",
        # Gzip is negotiated per response, so the caches must not mix the two.
        "Vary": "Accept-Encoding",
    }
    if _if_none_match_matches(request, etag_value):
        return web.Response(status=304, headers=common)

    cached = _asset_cache.get(file_name)
    if cached is None or cached[0] != base_etag:
        lock = _asset_locks.setdefault(file_name, asyncio.Lock())
        async with lock:
            cached = _asset_cache.get(file_name)
            if cached is None or cached[0] != base_etag:
                try:
                    loaded_etag, raw, compressed = await asyncio.to_thread(_read_and_compress_asset, path)
                except OSError as e:
                    logger.error(f"Player asset missing: {file_name} - {e}", exc_info=True)
                    raise web.HTTPNotFound(text="Asset not found") from e
                cached = (loaded_etag, raw, compressed)
                _asset_cache[file_name] = cached
    base_etag, body, compressed = cached
    etag_value = f"{base_etag}-gz" if use_gzip else base_etag
    common["ETag"] = f'"{etag_value}"'
    if _if_none_match_matches(request, etag_value):
        return web.Response(status=304, headers=common)

    headers = {**common, "Content-Encoding": "gzip"} if use_gzip else common
    return web.Response(
        body=compressed if use_gzip else body,
        # charset= is passed separately, so the media type must not carry it.
        content_type=content_type.split(";", 1)[0],
        charset="utf-8",
        headers=headers,
    )


@routes.get("/", allow_head=True)
async def root_redirect(request):
    raise web.HTTPFound("https://github.com/fyaz05/FileToLink")


@routes.get("/status", allow_head=True)
async def status_endpoint(request):
    uptime = uptime_seconds()
    total_load = sum(work_loads.values())
    bot_username = StreamBot.me.username if StreamBot.me else None

    workload_distribution = {str(k): v for k, v in sorted(work_loads.items())}

    # Cached counts only: frequent public probes must not run checks or expose IDs/hosts.
    configuration = request.app.get(CONFIGURATION_STATUS_KEY)
    ready = bool(configuration is not None and configuration.get("ready"))

    payload = {
        "server": {
            "status": "ready" if ready else "degraded",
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
            "workload_distribution": workload_distribution,
            "stream_failures": {str(cid): _failure_state(cid)[0] for cid in sorted(work_loads)},
        }
    }
    if configuration is not None:
        payload["configuration"] = configuration

    return web.json_response(
        payload,
        headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"},
    )


CONFIGURATION_STATUS_KEY = web.AppKey("configuration_status", dict)


def _mark_readiness(target: dict) -> None:
    ready = (
        target.get("warnings", 0) == 0
        and target.get("failures", 0) == 0
        and target.get("indexes_ok") is not False
    )
    target["ready"] = ready
    target["degraded"] = not ready


def configuration_summary(report, *, indexes_ok: bool | None = None) -> dict:
    summary = {
        "passed": len(report.passed) if report else 0,
        "warnings": len(report.warnings) if report else 0,
        "failures": len(report.failures) if report else 0,
        "indexes_ok": indexes_ok,
    }
    _mark_readiness(summary)
    return summary


def refresh_configuration_summary(target: dict, report) -> None:
    """Mutate in place; replacing app state after startup is deprecated."""
    indexes_ok = target.get("indexes_ok")
    target.clear()
    target.update(configuration_summary(report, indexes_ok=indexes_ok))


def set_indexes_ok(target: dict, ok: bool) -> None:
    """Record the background index build result in the live summary."""
    target["indexes_ok"] = ok
    _mark_readiness(target)


def _cors_options_response() -> web.Response:
    return web.Response(headers={
        **CORS_HEADERS,
        "Access-Control-Max-Age": "86400"
    })


@routes.options("/status")
async def status_options(request: web.Request):
    return _cors_options_response()


# Explicit route list so removed legacy paths return 404 instead of 405.
@routes.options(r"/d/{token}/{name:.+}")
@routes.options(r"/s/{token}/{name:.+}")
@routes.options(r"/w/{token}/{name:.+}")
@routes.options(r"/f/{secure_hash}/{name:.+}")
@routes.options(r"/watch/f/{secure_hash}/{name:.+}")
async def media_options(request: web.Request):
    return _cors_options_response()


def _render_preview_html(rendered_page: str) -> web.Response:
    response = web.Response(
        text=rendered_page,
        content_type="text/html",
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": MEDIA_ALLOW_HEADERS,
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
    response.enable_compression()
    return response


def _validate_canonical_record(file_record: dict) -> tuple[str, int]:
    unique_id = _resolve_unique_id(file_record)
    raw_message_id = file_record.get("canonical_message_id")
    if isinstance(raw_message_id, bool) or not isinstance(raw_message_id, (int, str)):
        raise FileNotFound("Canonical message ID missing or invalid.")
    try:
        message_id = int(raw_message_id)
    except ValueError as e:
        raise FileNotFound("Canonical message ID missing or invalid.") from e
    if not 1 <= message_id <= MAX_TELEGRAM_MESSAGE_ID:
        raise FileNotFound("Canonical message ID out of range.")
    return unique_id, message_id


async def _render_canonical_preview(secure_hash: str) -> web.Response:
    file_record = await _load_canonical_record(secure_hash)
    unique_id, _ = _validate_canonical_record(file_record)
    raw_mime = file_record.get("mime_type") or "application/octet-stream"
    file_name = default_media_name(file_record.get("file_name"), raw_mime, unique_id)
    download_path, stream_path, _ = build_media_paths(secure_hash, file_name)
    base_url = Var.URL.rstrip("/")
    rendered_page = await render_media_page(
        file_name,
        f"{base_url}{stream_path}",
        download_url=f"{base_url}{download_path}",
        mime_type=raw_mime,
        file_size=int(file_record.get("file_size") or 0),
    )
    return _render_preview_html(rendered_page)


@routes.get(r"/w/{token}/{name:.+}", allow_head=True)
async def media_preview_page(request: web.Request):
    try:
        parsed = parse_media_token(request.match_info["token"])
        if isinstance(parsed, CanonicalToken):
            return await _render_canonical_preview(parsed.value)
        return _render_preview_html(await render_fallback_page(parsed.message_id, parsed.tag))
    except (InvalidHash, FileNotFound, MessageIdInvalid) as e:
        logger.debug(f"Preview client error: {type(e).__name__} - {e}")
        raise web.HTTPNotFound(text="Resource not found", headers=CORS_HEADERS) from e
    except Flood as e:
        logger.warning(f"Preview throttled by Telegram; retry after {flood_wait_seconds(e)}s")
        raise _unavailable(
            "Telegram is throttling this request. Please retry shortly.",
            flood_wait_seconds(e)) from e
    except TimeoutError as e:
        logger.warning("Preview timed out waiting for Telegram")
        raise _unavailable("Telegram did not answer in time. Please retry shortly.") from e
    except web.HTTPException:
        raise
    except Exception as e:
        error_id = secrets.token_hex(6)
        logger.error(f"Preview error {error_id}: {e}", exc_info=True)
        raise web.HTTPInternalServerError(
            text=f"Server error occurred: {error_id}", headers=CORS_HEADERS) from e


async def _deliver_canonical_media(
    request: web.Request,
    secure_hash: str,
    *,
    forced_disposition: Literal["inline", "attachment"] | None = None,
) -> web.StreamResponse:
    try:
        _raise_if_overloaded()
        file_record = await _load_canonical_record(secure_hash)
        unique_id, media_ref = _validate_canonical_record(file_record)
    except (InvalidHash, FileNotFound) as e:
        logger.debug(f"Canonical client error: {type(e).__name__} - {e}", exc_info=True)
        raise web.HTTPNotFound(text="Resource not found", headers=CORS_HEADERS) from e
    except web.HTTPException:
        raise
    except Exception as e:
        error_id = secrets.token_hex(6)
        logger.error(f"Canonical server error {error_id}: {e}", exc_info=True)
        raise web.HTTPInternalServerError(
            text=f"An unexpected server error occurred: {error_id}",
            headers=CORS_HEADERS) from e

    async def serve(lease: _ClientLease, deadline: Deadline) -> web.StreamResponse:
        return await _serve_media_response(
            request,
            file_info=file_record,
            lease=lease,
            media_ref=media_ref,
            unique_id=unique_id,
            deadline=deadline,
            forced_disposition=forced_disposition,
        )

    return await _deliver_media(request, "canonical", serve, media_ref)


async def _deliver_fallback_media(
    request: web.Request,
    message_id: int,
    tag: str,
    *,
    forced_disposition: Literal["inline", "attachment"],
) -> web.StreamResponse:
    async def serve(lease: _ClientLease, deadline: Deadline) -> web.StreamResponse:
        while True:
            budget = FloodBudget()
            # resolve_peer() has no flood threshold of its own; the deadline is the
            # only wall-clock bound when the peer is not cached yet.
            if deadline.remaining() <= 0:
                raise TimeoutError("the setup deadline expired before the metadata fetch")
            old_client = lease.client_id
            try:
                target = await lease.fetch(lease.streamer.get_message(
                    message_id,
                    budget,
                    max_flood_wait=float(Var.STREAM_IDLE_TIMEOUT),
                    deadline=deadline,
                ), deadline)
                break
            except _SWITCH_ERRORS as e:
                if not lease.recover(deadline):
                    raise
                failure = "stalled" if lease.stalled_for is not None else type(e).__name__
                logger.warning(
                    f"Client {old_client} {failure} looking up message {message_id}; "
                    f"trying client {lease.client_id}")
        file_info = lease.streamer.get_file_info_sync(target)
        unique_id = _resolve_unique_id(file_info)

        if not hmac.compare_digest(build_fallback_tag(message_id, unique_id), tag):
            raise InvalidHash("Fallback token does not match file's unique ID.")
        return await _serve_media_response(
            request,
            file_info=file_info,
            lease=lease,
            media_ref=target,
            unique_id=unique_id,
            budget=budget,
            deadline=deadline,
            forced_disposition=forced_disposition,
        )

    return await _deliver_media(request, "fallback", serve, message_id)


async def _deliver_token_media(
    request: web.Request,
    *,
    forced_disposition: Literal["inline", "attachment"],
) -> web.StreamResponse:
    try:
        parsed = parse_media_token(request.match_info["token"])
    except InvalidHash as e:
        logger.debug(f"Client error: {type(e).__name__} - {e}", exc_info=True)
        raise web.HTTPNotFound(text="Resource not found", headers=CORS_HEADERS) from e
    if isinstance(parsed, CanonicalToken):
        return await _deliver_canonical_media(
            request, parsed.value, forced_disposition=forced_disposition
        )
    return await _deliver_fallback_media(
        request, parsed.message_id, parsed.tag, forced_disposition=forced_disposition
    )


@routes.get(r"/d/{token}/{name:.+}", allow_head=True)
async def media_download(request: web.Request):
    return await _deliver_token_media(request, forced_disposition="attachment")


@routes.get(r"/s/{token}/{name:.+}", allow_head=True)
async def media_stream(request: web.Request):
    return await _deliver_token_media(request, forced_disposition="inline")


# Compatibility routes for previously generated canonical links.
@routes.get(r"/watch/f/{secure_hash}/{name:.+}", allow_head=True)
async def canonical_media_preview(request: web.Request):
    try:
        secure_hash = validate_public_hash(request.match_info["secure_hash"])
        return await _render_canonical_preview(secure_hash)
    except (InvalidHash, FileNotFound) as e:
        logger.debug(f"Canonical preview error: {type(e).__name__} - {e}", exc_info=True)
        raise web.HTTPNotFound(text="Resource not found", headers=CORS_HEADERS) from e
    except web.HTTPException:
        raise
    except Exception as e:
        error_id = secrets.token_hex(6)
        logger.error(f"Canonical preview error {error_id}: {e}", exc_info=True)
        raise web.HTTPInternalServerError(
            text=f"Server error occurred: {error_id}", headers=CORS_HEADERS) from e


async def _deliver_media(
    request: web.Request,
    label: str,
    serve: Callable[[_ClientLease, Deadline], Awaitable[web.StreamResponse]],
    message_id: int,
) -> web.StreamResponse:
    lease: _ClientLease | None = None
    deadline = Deadline(Var.OPERATION_SETUP_DEADLINE)
    try:
        lease = _ClientLease(message_id)
        return await serve(lease, deadline)
    except _ClientWriteAborted:
        logger.debug(f"{label} stream aborted before response finished")
        raise asyncio.CancelledError from None
    except StreamThrottled as e:
        if request.get(HEADERS_SENT_KEY):
            logger.debug(f"{label} stream throttled after headers sent: {e}")
            raise
        logger.warning(f"Telegram throttle in {label} stream: {e}")
        raise _retryable(e, "Telegram is throttling this file; retry shortly.") from e
    except StreamRetryable as e:
        if request.get(HEADERS_SENT_KEY):
            logger.debug(f"{label} stream unavailable after headers sent: {e}")
            raise
        logger.warning(f"Telegram stream unavailable in {label} stream: {e}")
        raise _retryable(e, "Telegram could not prepare this file; retry shortly.") from e
    except FLOOD_WAIT_ERRORS as e:
        if request.get(HEADERS_SENT_KEY):
            logger.debug(f"{label} flood wait after headers sent: {type(e).__name__}")
            raise
        wait = flood_wait_seconds(e)
        logger.warning(f"Telegram flood wait in {label} stream; retry after {wait}s")
        raise _unavailable(
            "Telegram is throttling this file; retry shortly.", wait) from e
    except (InvalidHash, FileNotFound) as e:
        if request.get(HEADERS_SENT_KEY):
            logger.debug(f"{label} stream raised {type(e).__name__} after headers sent: {e}")
            raise
        logger.debug(f"{label} client error: {type(e).__name__} - {e}", exc_info=True)
        raise web.HTTPNotFound(text="Resource not found", headers=CORS_HEADERS) from e
    except web.HTTPException as e:
        if request.get(HEADERS_SENT_KEY):
            # aiohttp appends an HTTPException body to the already-prepared
            # response; a non-HTTP error aborts the connection instead.
            logger.debug(f"{label} HTTP error after headers sent: {e}")
            raise ConnectionResetError(f"{label} stream failed after headers were sent") from e
        if lease is None and e.status in (429, 503):
            logger.debug(f"{label} admission rejected: {e}")
            raise
        if e.status == 404 or e.status >= 500:
            # Canonical lookup/extraction errors are already logged by the route.
            logger.debug(f"{label} HTTP error: {e}")
            raise
        logger.warning(f"HTTP exception in {label} stream: {e}")
        raise
    except TimeoutError as e:
        if request.get(HEADERS_SENT_KEY):
            logger.debug(f"{label} stream timed out after headers sent: {e}")
            raise
        logger.warning(f"{label} stream timed out during setup: {e}")
        raise _unavailable("Telegram did not prepare this file in time. Please retry shortly.") from e
    except Exception as e:
        if request.get(HEADERS_SENT_KEY):
            logger.debug(f"{label} stream failed after headers sent: {type(e).__name__} - {e}")
            raise
        error_id = secrets.token_hex(6)
        logger.error(f"{label} stream error {error_id}: {e}", exc_info=True)
        raise web.HTTPInternalServerError(
            text=f"Server error during streaming: {error_id}",
            headers=CORS_HEADERS) from e
    finally:
        if lease is not None:
            lease.release()


@routes.get(r"/f/{secure_hash}/{name:.+}", allow_head=True)
async def canonical_media_delivery(request: web.Request):
    try:
        secure_hash = validate_public_hash(request.match_info["secure_hash"])
    except InvalidHash as e:
        logger.debug(f"Canonical client error: {type(e).__name__} - {e}", exc_info=True)
        raise web.HTTPNotFound(text="Resource not found", headers=CORS_HEADERS) from e
    return await _deliver_canonical_media(request, secure_hash)
