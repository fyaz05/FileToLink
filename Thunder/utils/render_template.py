"""Renders the HTML player page from a stored file record."""

import hashlib
import hmac
import time
from collections import OrderedDict
from pathlib import Path

import minijinja
from pyrogram.errors import FloodPremiumWait, FloodWait, MessageIdInvalid

from Thunder.bot import StreamBot
from Thunder.server.exceptions import InvalidHash
from Thunder.utils.bot_utils import (
    build_fallback_tag,
    build_media_paths,
)
from Thunder.utils.file_properties import (
    fetch_message,
    get_fname,
    get_fsize,
    get_media,
    mime_from_media,
    normalize_mime_type,
)
from Thunder.utils.flood_wait import (
    DEFAULT_MAX_FLOOD_WAIT_SECONDS,
    Deadline,
    with_flood_retry,
)
from Thunder.utils.human_readable import humanbytes
from Thunder.utils.logger import logger
from Thunder.vars import Var

SITE_NAME = "Thunder"
REPO_URL = "https://github.com/fyaz05/FileToLink"
LOGO_URL = "https://cdn.jsdelivr.net/gh/fyaz05/Resources@main/ThunderGo/logo.png"

# Module-relative: the bot may start from any working directory.
TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "template"


def _asset_version() -> str:
    """Content hash of the player assets, for cache-busting query strings."""
    digest = hashlib.sha256()
    for name in ("player.css", "player.js"):
        try:
            digest.update((TEMPLATE_DIR / name).read_bytes())
        except OSError:
            continue
    return digest.hexdigest()[:12]


ASSET_VERSION = _asset_version()

# movi-player demuxes the container itself, so these decide only which surface
# to show, never whether playback works.
_VIDEO_EXTENSIONS = frozenset({
    "3g2", "3gp", "asf", "avi", "divx", "f4v", "flv", "m2ts", "m2v", "m4v",
    "mkv", "mov", "mp4", "mpeg", "mpg", "mts", "mxf", "ogv", "rm", "rmvb",
    "ts", "vob", "webm", "wmv",
})
_AUDIO_EXTENSIONS = frozenset({
    "aac", "ac3", "aif", "aiff", "alac", "ape", "dts", "flac", "m4a", "mka",
    "mp3", "ogg", "opus", "wav", "wma",
})
_IMAGE_EXTENSIONS = frozenset({
    "avif", "bmp", "gif", "heic", "heif", "ico", "jpeg", "jpg", "png",
    "tif", "tiff", "webp",
})

_MEDIA_KINDS = (
    ("video", _VIDEO_EXTENSIONS),
    ("audio", _AUDIO_EXTENSIONS),
    ("image", _IMAGE_EXTENSIONS),
)


def _extension_of(file_name: str) -> str:
    _, dot, ext = (file_name or "").rpartition(".")
    if not dot or "/" in ext or "\\" in ext:
        return ""
    return ext.strip().lower()


def classify_media(file_name: str, mime_type: str) -> str:
    """Classify by extension first; Telegram may label MKV as octet-stream."""
    extension = _extension_of(file_name)
    for kind, extensions in _MEDIA_KINDS:
        if extension in extensions:
            return kind

    media_type = normalize_mime_type(mime_type)
    if (
        any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in media_type)
        or media_type.count("/") != 1
        or media_type.endswith("+xml")
    ):
        return "other"
    prefix = media_type.split("/", 1)[0]
    return prefix if prefix in {"video", "audio", "image"} else "other"


# Unknown variables must raise: no contextual autoescaping to fall back on.
template_env = minijinja.Environment(
    loader=minijinja.load_from_path([str(TEMPLATE_DIR)]),
    undefined_behavior="strict",
    keep_trailing_newline=True,
)


async def render_media_page(
    file_name: str,
    stream_url: str,
    *,
    download_url: str | None = None,
    mime_type: str = "application/octet-stream",
    file_size: int = 0,
) -> str:
    """Render one player page; pass download_url explicitly when stream_url has no query."""
    normalized = (mime_type or "application/octet-stream").strip().lower()
    resolved_download = download_url if download_url is not None else stream_url.split("?", 1)[0]
    kind = classify_media(file_name, normalized)

    return template_env.render_template(
        "req.html",
        file_name=file_name,
        stream_url=stream_url,
        download_url=resolved_download,
        mime_type=normalized,
        size_formatted=humanbytes(file_size) if file_size else "Unknown",
        is_video=kind == "video",
        is_audio=kind == "audio",
        is_image=kind == "image",
        site_name=SITE_NAME,
        repo_url=REPO_URL,
        logo_url=LOGO_URL,
        asset_version=ASSET_VERSION,
    )


# Each fallback preview view fetched the BIN message through the primary bot;
# reloads within this window reuse the page (only verified renders are kept).
FALLBACK_PAGE_CACHE_TTL_SECONDS = 60
FALLBACK_PAGE_CACHE_MAX_ITEMS = 256
_fallback_pages: OrderedDict[tuple[int, str], tuple[float, str]] = OrderedDict()


def _cached_fallback_page(key: tuple[int, str]) -> str | None:
    cached = _fallback_pages.get(key)
    if cached is None:
        return None
    if time.monotonic() >= cached[0]:
        _fallback_pages.pop(key, None)
        return None
    _fallback_pages.move_to_end(key)
    return cached[1]


def _remember_fallback_page(key: tuple[int, str], page: str) -> None:
    _fallback_pages[key] = (time.monotonic() + FALLBACK_PAGE_CACHE_TTL_SECONDS, page)
    _fallback_pages.move_to_end(key)
    while len(_fallback_pages) > FALLBACK_PAGE_CACHE_MAX_ITEMS:
        _fallback_pages.popitem(last=False)


async def render_fallback_page(message_id: int, tag: str) -> str:
    key = (message_id, tag)
    cached = _cached_fallback_page(key)
    if cached is not None:
        return cached
    try:
        deadline = Deadline(Var.OPERATION_SETUP_DEADLINE)
        message = await with_flood_retry(
            lambda: fetch_message(
                StreamBot, int(Var.BIN_CHANNEL), message_id, deadline=deadline),
            max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
            deadline=deadline,
        )

        if not message or getattr(message, "empty", False):
            raise InvalidHash("Message not found")

        media = get_media(message)
        file_unique_id = getattr(media, "file_unique_id", None) if media else None
        if not file_unique_id or not hmac.compare_digest(
            build_fallback_tag(message_id, file_unique_id), tag
        ):
            raise InvalidHash("Fallback token does not match file unique ID.")

        mime_type = mime_from_media(media)
        file_name = get_fname(message)
        token = f"{message_id}-{tag}"
        download_path, stream_path, _ = build_media_paths(token, file_name)
        base_url = Var.URL.rstrip("/")
        page = await render_media_page(
            file_name,
            f"{base_url}{stream_path}",
            download_url=f"{base_url}{download_path}",
            mime_type=mime_type,
            file_size=get_fsize(message),
        )
        _remember_fallback_page(key, page)
        return page
    except (InvalidHash, FloodWait, FloodPremiumWait, TimeoutError, MessageIdInvalid):
        # Expected outcomes: the route logs once and maps them to 404/503.
        raise
    except Exception as e:
        logger.error(
            f"Error in render_fallback_page for message_id {message_id}: {e}",
            exc_info=True
        )
        raise
