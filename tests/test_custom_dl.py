"""Mid-stream FloodWait resume behaviour of ByteStreamer.stream_file."""
from typing import cast

import pytest
from pyrogram.client import Client
from pyrogram.errors import FloodWait
from pyrogram.types import Message

from Thunder.utils import custom_dl
from Thunder.utils.custom_dl import ByteStreamer

MB = 1024 * 1024
FLOOD_SECONDS = 7


class FloodingClient:
    """Yields labelled chunks; each index stands for one 1 MiB Telegram chunk."""

    def __init__(self, total_chunks, floods_after=(), flood_after_limit=False):
        self.total_chunks = total_chunks
        self.floods_after = list(floods_after)
        self.flood_after_limit = flood_after_limit
        self.limit_flooded = False
        self.calls = []

    async def stream_media(self, target, offset=0, limit=0):
        self.calls.append((offset, limit))
        end = self.total_chunks if limit == 0 else min(self.total_chunks, offset + limit)
        delivered = 0
        for index in range(offset, end):
            if self.floods_after and delivered == self.floods_after[0]:
                self.floods_after.pop(0)
                raise FloodWait(value=FLOOD_SECONDS)
            delivered += 1
            yield f"chunk-{index}"
        if self.flood_after_limit and not self.limit_flooded:
            self.limit_flooded = True
            raise FloodWait(value=FLOOD_SECONDS)


@pytest.fixture
def sleeps(monkeypatch):
    recorded = []

    async def fake_sleep(e):
        recorded.append(e.value)

    monkeypatch.setattr(custom_dl, "sleep_flood_wait", fake_sleep)
    return recorded


def streamer_for(client):
    return ByteStreamer(cast(Client, client))


def media():
    return cast(Message, object())


@pytest.mark.parametrize(
    ("floods_after", "expected_calls", "expected_sleeps"),
    [
        ([2], [(0, 0), (2, 0)], [FLOOD_SECONDS]),
        ([0], [(0, 0), (0, 0)], [FLOOD_SECONDS]),
        ([1, 2], [(0, 0), (1, 0), (3, 0)], [FLOOD_SECONDS, FLOOD_SECONDS]),
    ],
    ids=["mid-stream", "before-first-chunk", "consecutive"],
)
async def test_floodwait_resumes_at_the_last_yielded_chunk(
    sleeps, floods_after, expected_calls, expected_sleeps
):
    client = FloodingClient(6, floods_after=floods_after)

    got = [chunk async for chunk in streamer_for(client).stream_file(media())]

    assert got == [f"chunk-{i}" for i in range(6)]
    assert client.calls == expected_calls
    assert sleeps == expected_sleeps


async def test_limited_range_advances_offset_and_decrements_the_remaining_limit(sleeps):
    client = FloodingClient(8, floods_after=[1])

    got = [
        chunk
        async for chunk in streamer_for(client).stream_file(
            media(), offset=2 * MB + MB // 2, limit=3 * MB + MB // 4
        )
    ]

    assert got == [f"chunk-{i}" for i in range(2, 7)]
    assert client.calls == [(2, 5), (3, 4)]
    assert sleeps == [FLOOD_SECONDS]


async def test_flood_after_the_limit_is_exhausted_returns_without_resuming(sleeps):
    client = FloodingClient(8, flood_after_limit=True)

    got = [
        chunk
        async for chunk in streamer_for(client).stream_file(media(), offset=0, limit=2 * MB)
    ]

    assert got == ["chunk-0", "chunk-1", "chunk-2"]
    assert client.calls == [(0, 3)]
    assert sleeps == []
