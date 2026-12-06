"""Reads the fields the app needs out of a Pyrogram message.

Every media type nests its metadata differently, so these helpers give the rest
of the code one shape to work with.
"""

from collections.abc import Sequence
from datetime import datetime as dt
from typing import Any

from pyrogram import raw, utils
from pyrogram.client import Client
from pyrogram.file_id import FileId
from pyrogram.raw.core import TLObject
from pyrogram.types import Message

from Thunder.server.exceptions import FileNotFound
from Thunder.utils.flood_wait import with_flood_retry
from Thunder.utils.logger import logger


def as_messages(result: Message | Sequence[Message | None] | None) -> list[Message]:
    """get_messages returns a bare Message for one id and a list for several."""
    if isinstance(result, Message):
        return [result]
    if isinstance(result, Sequence):
        return [item for item in result if isinstance(item, Message)]
    return []


def first_message(result: Message | Sequence[Message | None] | None) -> Message | None:
    return next(iter(as_messages(result)), None)


async def fetch_message(client: Client, chat_id: int, message_id: int) -> Message | None:
    """Fetch one message with sleep_threshold=0 so callers' flood budgets see every wait."""
    peer = await client.resolve_peer(chat_id)
    msg_id = raw.types.InputMessageID(id=message_id)
    if isinstance(peer, raw.types.InputPeerChannel):
        channel = raw.types.InputChannel(channel_id=peer.channel_id, access_hash=peer.access_hash)
        rpc: TLObject = raw.functions.channels.GetMessages(channel=channel, id=[msg_id])
    elif isinstance(peer, raw.base.InputChannel):
        rpc = raw.functions.channels.GetMessages(channel=peer, id=[msg_id])
    else:
        rpc = raw.functions.messages.GetMessages(id=[msg_id])

    # Client.get_messages passes sleep_threshold=-1, absorbing waits inside wzgram.
    raw_result = await client.invoke(rpc, sleep_threshold=0)
    messages = await utils.parse_messages(client, raw_result, replies=0)
    return first_message(messages)


def get_media(message: Message) -> Any | None:
    for attr in ("audio", "document", "photo", "sticker", "animation", "video", "voice", "video_note"):
        media = getattr(message, attr, None)
        if media:
            return media
    return None


def get_uniqid(message: Message) -> str | None:
    media = get_media(message)
    return getattr(media, 'file_unique_id', None)


def get_hash(media_msg: Message) -> str:
    uniq_id = get_uniqid(media_msg)
    return uniq_id[:6] if uniq_id else ''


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
_MESSAGE_EXTENSION_ATTRS = ("photo", "audio", "voice", "video", "animation", "video_note", "sticker")


def extension_from_media_name(name: str) -> str:
    return _FALLBACK_EXTENSIONS.get(name.lower(), "bin")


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
    fname = getattr(media, 'file_name', None) if media else None

    if not fname:
        ext = "bin"
        if media:
            for attr in _MESSAGE_EXTENSION_ATTRS:
                if getattr(msg, attr, None) is not None:
                    ext = extension_from_media_name(attr)
                    break
            else:
                ext = extension_from_media_name(type(media).__name__)

        timestamp = dt.now().strftime("%Y%m%d%H%M%S")
        fname = f"Thunder File To Link_{timestamp}.{ext}"

    return fname


async def get_fids(client: Client, chat_id: int, message_id: int) -> FileId:
    try:
        msg = first_message(await with_flood_retry(lambda: client.get_messages(chat_id, message_id)))

        if not msg or getattr(msg, 'empty', False):
            raise FileNotFound("Message not found")

        media = get_media(msg)
        if media:
            if not hasattr(media, 'file_id') or not hasattr(media, 'file_unique_id'):
                raise FileNotFound("Media metadata incomplete")
            return FileId.decode(media.file_id)

        raise FileNotFound("No media in message")

    except Exception as e:
        logger.error(f"Error in get_fids: {e}", exc_info=True)
        raise FileNotFound(str(e)) from e
