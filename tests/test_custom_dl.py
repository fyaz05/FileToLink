"""Mid-stream FloodWait/FloodPremiumWait resume and windowing behaviour of ByteStreamer."""
from typing import cast

import pytest
from pyrogram.client import Client
from pyrogram.enums import MessageMediaType
from pyrogram.errors import FileReferenceExpired, FloodPremiumWait, FloodWait
from pyrogram.types import Document, Message

from Thunder.server.exceptions import StreamRetryable, StreamThrottled
from Thunder.utils import custom_dl
from Thunder.utils.custom_dl import ByteStreamer
from Thunder.utils.flood_wait import FloodBudget

MB = 1024 * 1024
FLOOD_SECONDS = 7


def make_media_message(message_id: int = 42, file_ref: str = "ref-1") -> Message:
    return Message(
        id=message_id,
        media=MessageMediaType.DOCUMENT,
        document=Document(file_id=file_ref, file_unique_id=f"uid-{message_id}"),
    )


class FloodingClient:
    """Yields labelled chunks; each index stands for one 1 MiB Telegram chunk."""

    def __init__(
        self,
        total_chunks,
        floods_after=(),
        flood_after_limit=False,
        *,
        error_factory=None,
        fetch_errors=(),
        stream_errors=(),
    ):
        self.total_chunks = total_chunks
        self.floods_after = list(floods_after)
        self.flood_after_limit = flood_after_limit
        self.error_factory = error_factory or (lambda: FloodWait(value=FLOOD_SECONDS))
        self.fetch_errors = list(fetch_errors)
        self.stream_errors = list(stream_errors)
        self.limit_flooded = False
        self.closed = False
        self.calls = []
        self.get_message_calls = []
        self.stream_targets = []
        self.fetch_count = 0

    async def get_messages(self, chat_id, message_id):
        self.get_message_calls.append((chat_id, message_id))
        self.fetch_count += 1
        if self.fetch_errors:
            err = self.fetch_errors.pop(0)
            if err is not None:
                raise err
        return make_media_message(message_id, file_ref=f"ref-{self.fetch_count}")

    async def stream_media(self, target, offset=0, limit=0):
        self.calls.append((offset, limit))
        self.stream_targets.append(target)
        try:
            async for chunk in self._chunks(target, offset, limit):
                yield chunk
        finally:
            self.closed = True

    async def _chunks(self, target, offset, limit):
        end = self.total_chunks if limit == 0 else min(self.total_chunks, offset + limit)
        delivered = 0
        for index in range(offset, end):
            if self.stream_errors and delivered == self.stream_errors[0][0]:
                _, err = self.stream_errors.pop(0)
                raise err
            if self.floods_after and delivered == self.floods_after[0]:
                self.floods_after.pop(0)
                raise self.error_factory()
            delivered += 1
            yield f"chunk-{index}"
        if self.flood_after_limit and not self.limit_flooded:
            self.limit_flooded = True
            raise self.error_factory()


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


async def test_flood_premium_wait_resumes_and_fetches_int_ref_once(sleeps):
    client = FloodingClient(
        4,
        floods_after=[2],
        error_factory=lambda: FloodPremiumWait(value=FLOOD_SECONDS),
    )

    got = [chunk async for chunk in streamer_for(client).stream_file(42)]

    assert got == ["chunk-0", "chunk-1", "chunk-2", "chunk-3"]
    assert len(client.get_message_calls) == 1
    assert client.calls == [(0, 0), (2, 0)]
    assert sleeps == [FLOOD_SECONDS]


async def test_limited_range_advances_offset_and_decrements_the_remaining_limit(sleeps):
    client = FloodingClient(8, floods_after=[1])

    got = [
        chunk
        async for chunk in streamer_for(client).stream_file(
            media(), offset=2 * MB + MB // 2, limit=3 * MB + MB // 4
        )
    ]

    assert got == [f"chunk-{i}" for i in range(2, 6)]
    assert client.calls == [(2, 4), (3, 3)]
    assert sleeps == [FLOOD_SECONDS]


@pytest.mark.parametrize(
    ("offset", "limit", "expected_call"),
    [
        (0, 65536, (0, 1)),
        (MB - 10, 20, (0, 2)),
    ],
    ids=["probe-64k", "cross-chunk-boundary"],
)
async def test_limited_range_computes_exact_chunk_limit(offset, limit, expected_call):
    client = FloodingClient(4)

    got = [chunk async for chunk in streamer_for(client).stream_file(media(), offset=offset, limit=limit)]

    assert client.calls == [expected_call]
    assert len(got) == expected_call[1]


async def test_flood_after_the_limit_is_exhausted_returns_without_resuming(sleeps):
    client = FloodingClient(8, flood_after_limit=True)

    got = [
        chunk
        async for chunk in streamer_for(client).stream_file(media(), offset=0, limit=2 * MB)
    ]

    assert got == ["chunk-0", "chunk-1"]
    assert client.calls == [(0, 2)]
    assert sleeps == []


async def test_flood_retries_stop_after_cap(sleeps):
    client = FloodingClient(4, floods_after=[0] * 4)

    with pytest.raises(StreamThrottled):
        async for _ in streamer_for(client).stream_file(media()):
            pass

    assert len(client.calls) == 4, "the first try plus three retries"
    assert sleeps == [FLOOD_SECONDS] * 3, "the fourth flood is refused, not slept"


async def test_cumulative_flood_wait_aborts_before_exceeding_budget(sleeps):
    remaining = [200, 200]
    client = FloodingClient(
        4,
        floods_after=[0, 0],
        error_factory=lambda: FloodWait(value=remaining.pop(0)),
    )

    with pytest.raises(StreamThrottled) as caught:
        async for _ in streamer_for(client).stream_file(media()):
            pass

    assert len(client.calls) == 2
    assert sleeps == [200]
    assert caught.value.retry_after == 200, "the caller needs the wait for Retry-After"


async def test_file_reference_expired_refreshes_message_and_resumes(sleeps):
    client = FloodingClient(4, stream_errors=[(2, FileReferenceExpired())])

    got = [chunk async for chunk in streamer_for(client).stream_file(42)]

    assert got == ["chunk-0", "chunk-1", "chunk-2", "chunk-3"]
    assert len(client.get_message_calls) == 2
    assert client.calls == [(0, 0), (2, 0)]
    assert client.stream_targets[0].document.file_id == "ref-1"
    assert client.stream_targets[1].document.file_id == "ref-2"


async def test_a_refresh_cannot_multiply_the_flood_budget(sleeps):
    """Regression: a per-fetch budget let the refresh sleep past the per-operation cap."""
    client = FloodingClient(
        4,
        floods_after=[0, 0],
        error_factory=lambda: FloodWait(value=150),
        fetch_errors=[None, FloodWait(value=150)],
        stream_errors=[(1, FileReferenceExpired())],
    )

    with pytest.raises(StreamThrottled):
        async for _ in streamer_for(client).stream_file(42):
            pass

    assert len(client.get_message_calls) == 2, "the refresh fetch is the third flood"
    assert sleeps == [150, 150]
    assert sum(sleeps) <= 300, f"one stream_file may sleep at most its budget, slept {sum(sleeps)}"


async def test_the_initial_fetch_shares_the_stream_flood_budget(sleeps):
    """Regression: the initial fetch had its own budget, so one stream could sleep 600s."""
    client = FloodingClient(
        4,
        floods_after=[0],
        error_factory=lambda: FloodWait(value=200),
        fetch_errors=[FloodWait(value=200)],
    )

    with pytest.raises(StreamThrottled):
        async for _ in streamer_for(client).stream_file(42):
            pass

    assert sleeps == [200], "only the initial fetch may sleep"
    assert len(client.calls) == 1, "the stream flood is refused, not slept"
    assert sum(sleeps) <= 300


async def test_caller_resolved_message_shares_budget_and_refreshes_by_id(sleeps):
    """Routes resolve Message once, pass it with the spent budget, and still refresh on expiry."""
    budget = FloodBudget()
    client = FloodingClient(
        6,
        fetch_errors=[FloodWait(value=200)],
        floods_after=[2],
        error_factory=lambda: FloodWait(value=150),
        stream_errors=[(2, FileReferenceExpired())],
    )
    streamer = streamer_for(client)
    target = await streamer.get_message(42, budget)

    # Refresh succeeds, then the 150s flood (200 + 150 > 300) is refused by the shared budget.
    with pytest.raises(StreamThrottled):
        [chunk async for chunk in streamer.stream_file(target, budget=budget)]

    assert len(client.get_message_calls) == 3, "initial fetch + retry + refresh via target.id"
    assert sleeps == [200]
    assert client.stream_targets[1].document.file_id == "ref-3"


async def test_file_reference_exhaustion_is_retryable_not_missing(sleeps):
    """Regression: a still-expired reference after refreshes was served as a 404."""
    client = FloodingClient(
        4,
        stream_errors=[(0, FileReferenceExpired()) for _ in range(3)],
    )

    with pytest.raises(StreamRetryable) as caught:
        async for _ in streamer_for(client).stream_file(42):
            pass

    assert caught.value.retry_after >= 1
    assert len(client.get_message_calls) == 3, "the initial fetch plus two refreshes"
    assert len(client.calls) == 3


async def test_exhausted_budget_is_not_reported_as_a_missing_file(sleeps):
    """Regression: FileNotFound here would be served as a 404 for a file that exists."""
    client = FloodingClient(4)
    client.get_messages = _flooding_fetch

    with pytest.raises(StreamThrottled):
        async for _ in streamer_for(client).stream_file(42):
            pass


async def _flooding_fetch(chat_id, message_id):
    raise FloodWait(value=400)


async def test_closing_the_stream_early_closes_the_inner_one(sleeps):
    """A suspended stream_media generator keeps its read-ahead slots and pool lease."""
    client = FloodingClient(64)
    stream = streamer_for(client).stream_file(media())
    async for _ in stream:
        break
    assert client.closed is False, "the inner stream is still suspended at this point"

    await stream.aclose()

    assert client.closed is True


async def test_throttling_is_not_swallowed_into_an_error_dict(sleeps):
    """get_file_info() reports failures as dicts; the route reads that as a missing file."""
    client = FloodingClient(4)
    client.get_messages = _flooding_fetch

    with pytest.raises(StreamThrottled):
        await streamer_for(client).get_file_info(42)
