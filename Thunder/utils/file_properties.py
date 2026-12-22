"""Reads the fields the app needs out of a Pyrogram message.

Every media type nests its metadata differently, so these helpers give the rest
of the code one shape to work with.
"""

import asyncio
import re
from collections.abc import Sequence
from typing import Any

from pyrogram import raw, utils
from pyrogram.client import Client
from pyrogram.file_id import FileId
from pyrogram.raw.core import TLObject
from pyrogram.types import Message

from Thunder.utils.flood_wait import Deadline


def as_messages(result: Message | Sequence[Message | None] | None) -> list[Message]:
    """Normalize parse_messages output: a bare Message or a list, dropping non-messages."""
    if isinstance(result, Message):
        return [result]
    if isinstance(result, Sequence):
        return [item for item in result if isinstance(item, Message)]
    return []


def first_message(result: Message | Sequence[Message | None] | None) -> Message | None:
    return next(iter(as_messages(result)), None)


_MAX_GET_MESSAGES_IDS = 200
# wzgram reconnects a silent session when this ends, so it must be shorter than the 15s after
# which a stream moves to another bot.
_LOOKUP_TIMEOUT_SECONDS = 10


async def _fetch_messages_chunk(
    client: Client,
    peer: Any,
    ids: Sequence[int],
    *,
    deadline: Deadline | None = None,
) -> list[Message]:
    input_ids = [raw.types.InputMessageID(id=message_id) for message_id in ids]
    if isinstance(peer, raw.types.InputPeerChannel):
        channel = raw.types.InputChannel(channel_id=peer.channel_id, access_hash=peer.access_hash)
        rpc: TLObject = raw.functions.channels.GetMessages(channel=channel, id=input_ids)
    elif isinstance(peer, raw.base.InputChannel):
        rpc = raw.functions.channels.GetMessages(channel=peer, id=input_ids)
    else:
        rpc = raw.functions.messages.GetMessages(id=input_ids)

    if deadline is None:
        raw_result = await client.invoke(rpc, sleep_threshold=0)
        return as_messages(await utils.parse_messages(client, raw_result, replies=0))
    remaining = deadline.remaining()
    if remaining <= 0:
        raise TimeoutError("deadline expired before message fetch")
    async with asyncio.timeout(remaining):
        raw_result = await client.invoke(rpc, sleep_threshold=0, timeout=_LOOKUP_TIMEOUT_SECONDS)
        # Parsing can still resolve peers for incomplete service messages.
        parsed = await utils.parse_messages(client, raw_result, replies=0)
    return as_messages(parsed)


async def fetch_messages(
    client: Client,
    chat_id: int,
    message_ids: int | Sequence[int],
    *,
    deadline: Deadline | None = None,
) -> list[Message]:
    """Fetch messages with a raw invoke so callers see every flood wait.

    Client.get_messages passes sleep_threshold=-1, which lets the library
    absorb FloodWaits without a bound. resolve_peer() has no threshold
    parameter, so callers without their own deadline pass one here to bound
    cache misses too.
    """
    ids = [message_ids] if isinstance(message_ids, int) else list(message_ids)
    if not ids:
        return []
    if deadline is None:
        peer = await client.resolve_peer(chat_id)
    else:
        remaining = deadline.remaining()
        if remaining <= 0:
            raise TimeoutError("deadline expired before peer resolution")
        async with asyncio.timeout(remaining):
            peer = await client.resolve_peer(chat_id)
    results: list[Message] = []
    for start in range(0, len(ids), _MAX_GET_MESSAGES_IDS):
        results.extend(await _fetch_messages_chunk(
            client,
            peer,
            ids[start:start + _MAX_GET_MESSAGES_IDS],
            deadline=deadline,
        ))
    return results


async def fetch_message(
    client: Client,
    chat_id: int,
    message_id: int,
    *,
    deadline: Deadline | None = None,
) -> Message | None:
    """Fetch one message without letting the library hide flood waits."""
    return first_message(await fetch_messages(client, chat_id, [message_id], deadline=deadline))


def get_media(message: Message) -> Any | None:
    for attr in ("audio", "document", "photo", "sticker", "animation", "video", "voice", "video_note"):
        media = getattr(message, attr, None)
        if media:
            return media
    return None


def get_uniqid(message: Message) -> str | None:
    media = get_media(message)
    return getattr(media, 'file_unique_id', None)


def get_fsize(message: Message) -> int:
    media = get_media(message)
    return getattr(media, 'file_size', 0) if media else 0


# Media types that do not carry their own MIME type or filename extension.
_FALLBACK_MIME_TYPES = {
    "photo": "image/jpeg",
    "voice": "audio/ogg",
    "videonote": "video/mp4",
}
_FALLBACK_EXTENSIONS = {
    "photo": "jpg",
    "audio": "mp3",
    "voice": "ogg",
    "video": "mp4",
    "animation": "mp4",
    "video_note": "mp4",
    "videonote": "mp4",
    "sticker": "webp",
}
_MIME_EXT_MAP = {
    "image/jpeg": "jpg",
    "image/svg+xml": "svg",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
    "audio/x-matroska": "mka",
    "video/mpeg": "mpg",
    "video/x-matroska": "mkv",
    "video/quicktime": "mov",
    "video/x-msvideo": "avi",
    "video/3gpp": "3gp",
    "text/plain": "txt",
    "application/octet-stream": "bin",
}
_SAFE_MIME_SUBTYPE_RE = re.compile(r"^[0-9a-z][0-9a-z.\-+]{0,31}\Z")
_MESSAGE_EXTENSION_ATTRS = ("photo", "audio", "voice", "video", "animation", "video_note", "sticker")


def extension_from_media_name(name: str) -> str:
    return _FALLBACK_EXTENSIONS.get(name.lower(), "bin")


def normalize_mime_type(mime_type: str | None) -> str:
    """Return lowercased type/subtype without parameters, defaulting to octet-stream."""
    if not isinstance(mime_type, str):
        return "application/octet-stream"
    return mime_type.split(";", 1)[0].strip(" \t").lower() or "application/octet-stream"


def default_media_name(
    file_name: str | None,
    mime_type: str | None,
    unique_id: str | None,
    *,
    message_id: int | None = None,
    fallback_ext: str | None = None,
) -> str:
    """Return file_name if present, otherwise a deterministic ETag-safe fallback."""
    if isinstance(file_name, str) and file_name.strip():
        return file_name
    normalized = normalize_mime_type(mime_type)
    if normalized in _MIME_EXT_MAP:
        ext = _MIME_EXT_MAP[normalized]
    elif (
        not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in normalized)
        and normalized.count("/") == 1
    ):
        subtype = normalized.split("/", 1)[1]
        ext = subtype if _SAFE_MIME_SUBTYPE_RE.fullmatch(subtype) else "bin"
    else:
        ext = "bin"
    if normalized == "application/octet-stream" and fallback_ext:
        ext = fallback_ext
    if unique_id:
        stem = f"file_{unique_id[:8]}"
    elif message_id is not None:
        stem = f"Thunder_{message_id}"
    else:
        stem = "file"
    return f"{stem}.{ext}"


def optional_mime_from_media(media: Any) -> str | None:
    """MIME type of a media object if present or inferable, else None."""
    if not media:
        return None
    mime_type = getattr(media, "mime_type", None)
    if mime_type:
        return mime_type
    return _FALLBACK_MIME_TYPES.get(type(media).__name__.lower())


def mime_from_media(media: Any) -> str:
    """MIME type of a media object, with a fallback for types that omit it."""
    return optional_mime_from_media(media) or "application/octet-stream"


def get_mime_type(message: Message) -> str:
    return mime_from_media(get_media(message))


def parse_fid(message: Message) -> FileId | None:
    media = get_media(message)
    if media and hasattr(media, 'file_id'):
        try:
            return FileId.decode(media.file_id)
        except Exception:
            return None
    return None


def get_fname(msg: Message) -> str:
    media = get_media(msg)
    fallback_ext = "bin"
    if media:
        for attr in _MESSAGE_EXTENSION_ATTRS:
            if getattr(msg, attr, None) is not None:
                fallback_ext = extension_from_media_name(attr)
                break
        else:
            fallback_ext = extension_from_media_name(type(media).__name__)

    return default_media_name(
        getattr(media, "file_name", None) if media else None,
        mime_from_media(media),
        getattr(media, "file_unique_id", None) if media else None,
        message_id=getattr(msg, "id", None),
        fallback_ext=fallback_ext,
    )
