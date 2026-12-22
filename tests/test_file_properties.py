"""Message fetching helpers: raw invokes that surface flood waits."""
import ast
import asyncio
from pathlib import Path
from typing import Any, cast

import pytest
from pyrogram import raw
from pyrogram.client import Client
from pyrogram.errors import FloodWait
from pyrogram.types import Message

from Thunder.utils import file_properties
from Thunder.utils.file_properties import (
    as_messages,
    fetch_message,
    fetch_messages,
    first_message,
)


def message(message_id):
    return Message(id=message_id)


def test_first_message_passes_a_single_message_through():
    msg = message(1)
    assert first_message(msg) is msg


def test_first_message_takes_the_first_of_a_list():
    first, second = message(1), message(2)
    assert first_message([first, second]) is first
    assert first_message([None, second]) is second


def test_first_message_is_none_without_a_message():
    assert first_message([]) is None
    assert first_message(None) is None


def test_as_messages_wraps_a_single_message():
    msg = message(1)
    assert as_messages(msg) == [msg]


def test_as_messages_keeps_a_list_and_drops_non_messages():
    first, second = message(1), message(2)
    assert as_messages([first, None, second]) == [first, second]
    assert as_messages([]) == []
    assert as_messages(None) == []


class RecordingClient:
    """Only what fetch_messages touches: peer resolution and a raw invoke."""

    is_bot = True

    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.invokes = []

    async def resolve_peer(self, chat_id):
        return raw.types.InputPeerChannel(channel_id=abs(chat_id), access_hash=1)

    async def invoke(self, rpc, sleep_threshold=None, **_kwargs):
        self.invokes.append((rpc, sleep_threshold))
        if self.error:
            raise self.error
        return self.result


def channel_messages(count=0):
    return raw.types.messages.ChannelMessages(
        pts=1,
        count=count,
        messages=[raw.types.MessageEmpty(id=i) for i in range(count)],
        chats=[],
        topics=[],
        users=[],
    )


async def test_fetch_messages_uses_one_multi_id_invoke_with_threshold_zero():
    fake = RecordingClient(channel_messages(2))
    messages = await fetch_messages(cast(Client, fake), -100123, [1, 2])
    rpc, threshold = fake.invokes[0]
    assert isinstance(rpc, raw.functions.channels.GetMessages)
    assert [m.id for m in rpc.id] == [1, 2]
    assert threshold == 0
    assert [message.empty for message in messages] == [True, True]


async def test_fetch_message_surfaces_a_flood_wait():
    fake = RecordingClient(error=FloodWait(value=42))
    with pytest.raises(FloodWait):
        await fetch_message(cast(Client, fake), -100123, 5)
    assert fake.invokes[0][1] == 0


async def test_a_slow_peer_resolution_is_bounded_by_the_deadline():
    """Cache misses must not hide an unbounded sleep inside resolve_peer."""
    from Thunder.utils.flood_wait import Deadline

    class SlowPeer:
        async def resolve_peer(self, chat_id):
            await asyncio.sleep(10)

        async def invoke(self, rpc, sleep_threshold=None, **_kwargs):
            raise AssertionError("must not reach the invoke after a peer timeout")

    with pytest.raises(TimeoutError):
        await fetch_messages(
            cast(Client, SlowPeer()), -100123, [1], deadline=Deadline(0.01))


async def test_fetch_messages_with_no_ids_does_not_touch_the_client():
    class Untouchable:
        async def resolve_peer(self, chat_id):
            raise AssertionError("must not resolve a peer for an empty id list")

    assert await fetch_messages(cast(Client, Untouchable()), -100123, []) == []


def test_no_runtime_code_still_calls_client_get_messages():
    """get_messages hardcodes sleep_threshold=-1; use fetch_messages instead."""
    root = Path(__file__).resolve().parent.parent / "Thunder"
    offenders = []
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "get_messages"):
                offenders.append(f"{path}:{node.lineno}")
    assert offenders == []


async def test_fetch_messages_fails_fast_when_deadline_expired():
    from Thunder.utils.flood_wait import Deadline

    class Untouchable:
        async def resolve_peer(self, chat_id):
            raise AssertionError("must not resolve a peer after deadline expired")

        async def invoke(self, rpc, sleep_threshold=None, **_kwargs):
            raise AssertionError("must not invoke after deadline expired")

    with pytest.raises(TimeoutError):
        await fetch_messages(
            cast(Client, Untouchable()), -100123, [1], deadline=Deadline(0.0))


async def test_fetch_messages_chunks_requests_at_200_ids():
    fake = RecordingClient(channel_messages(1))
    ids = list(range(1, 406))
    messages = await fetch_messages(cast(Client, fake), -100123, ids)
    assert len(fake.invokes) == 3
    assert [[m.id for m in rpc.id] for rpc, _ in fake.invokes] == [
        ids[:200],
        ids[200:400],
        ids[400:],
    ]
    assert len(messages) == 3


async def test_stream_lookup_times_out_before_the_stall_switch():
    """Regression: the switch cancelled lookups before wzgram's timeout could reconnect a dead session."""
    from Thunder.server.stream_routes import STALL_SWITCH_SECONDS
    from Thunder.utils.flood_wait import Deadline

    timeouts = []

    class Recorder:
        me = None

        async def resolve_peer(self, _chat_id):
            return raw.types.InputPeerChannel(channel_id=1, access_hash=1)

        async def invoke(self, _rpc, sleep_threshold=None, **kwargs):
            timeouts.append(kwargs["timeout"])
            raise ConnectionResetError

    with pytest.raises(ConnectionResetError):
        await file_properties.fetch_message(cast(Any, Recorder()), -1001, 1, deadline=Deadline(60))
    assert timeouts[0] < STALL_SWITCH_SECONDS
