"""Mid-stream FloodWait/FloodPremiumWait resume and windowing behaviour of ByteStreamer."""
import asyncio
import logging
from typing import cast

import pytest
from pyrogram import raw
from pyrogram.client import Client
from pyrogram.errors import (
    AuthKeyUnregistered,
    ChannelInvalid,
    ChannelPrivate,
    FileIdInvalid,
    FileReferenceEmpty,
    FileReferenceExpired,
    FileReferenceInvalid,
    FloodPremiumWait,
    FloodWait,
    LocationInvalid,
    MessageIdInvalid,
)
from pyrogram.file_id import FileId
from pyrogram.types import Message

from Thunder.server.exceptions import FileNotFound, StreamRetryable, StreamThrottled
from Thunder.utils import custom_dl, flood_wait
from Thunder.utils.custom_dl import ByteStreamer
from Thunder.utils.flood_wait import FloodBudget

MB = 1024 * 1024
FLOOD_SECONDS = 7


def make_raw_channel_messages(
    message_id: int = 42,
    file_ref: bytes = b"ref-1",
    doc_id: int = 100,
) -> raw.types.messages.ChannelMessages:
    raw_msg = raw.types.Message(
        id=message_id,
        date=1700000000,
        peer_id=raw.types.PeerChannel(channel_id=1963752582),
        message="",
        entities=[],
        restriction_reason=[],
        media=raw.types.MessageMediaDocument(
            document=raw.types.Document(
                id=doc_id,
                access_hash=200,
                file_reference=file_ref,
                date=1700000000,
                mime_type="application/octet-stream",
                size=1024,
                dc_id=2,
                attributes=[raw.types.DocumentAttributeFilename(file_name="test.bin")],
            )
        ),
    )
    return raw.types.messages.ChannelMessages(
        pts=1,
        count=1,
        messages=[raw_msg],
        chats=[
            raw.types.Channel(
                id=1963752582,
                title="BIN",
                photo=raw.types.ChatPhotoEmpty(),
                date=1700000000,
                usernames=[],
                restriction_reason=[],
            )
        ],
        topics=[],
        users=[],
    )


class FloodingClient:
    """Yields labelled chunks; each index stands for one 1 MiB Telegram chunk."""

    me = None
    is_bot = True

    def __init__(
        self,
        total_chunks,
        floods_after=(),
        flood_after_limit=False,
        *,
        error_factory=None,
        fetch_errors=(),
        fetch_doc_ids=(),
        stream_errors=(),
    ):
        self.total_chunks = total_chunks
        self.floods_after = list(floods_after)
        self.flood_after_limit = flood_after_limit
        self.error_factory = error_factory or (lambda: FloodWait(value=FLOOD_SECONDS))
        self.fetch_errors = list(fetch_errors)
        self.fetch_doc_ids = list(fetch_doc_ids)
        self.stream_errors = list(stream_errors)
        self.limit_flooded = False
        self.closed = False
        self.calls = []
        self.invoke_calls = []
        self.get_message_calls = []
        self.stream_targets = []
        self.fetch_count = 0
        self.message_cache = {}

    async def resolve_peer(self, chat_id):
        channel_id = abs(int(chat_id)) - 10**12 if int(chat_id) < -10**12 else abs(int(chat_id))
        return raw.types.InputPeerChannel(channel_id=channel_id, access_hash=12345)

    async def invoke(self, rpc, sleep_threshold=None):
        self.invoke_calls.append((rpc, sleep_threshold))
        msg_id = rpc.id[0].id
        self.get_message_calls.append((rpc.channel.channel_id, msg_id))
        self.fetch_count += 1
        if self.fetch_errors:
            err = self.fetch_errors.pop(0)
            if err is not None:
                raise err
        doc_id = self.fetch_doc_ids.pop(0) if self.fetch_doc_ids else 100
        return make_raw_channel_messages(
            msg_id,
            file_ref=f"ref-{self.fetch_count}".encode(),
            doc_id=doc_id,
        )

    async def get_messages(self, *_args, **_kwargs):
        raise AssertionError("ByteStreamer.get_message must call invoke(sleep_threshold=0), not get_messages()")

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

    async def fake_sleep(delay):
        recorded.append(delay)

    monkeypatch.setattr(flood_wait.asyncio, "sleep", fake_sleep)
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


async def test_a_wait_over_the_idle_budget_is_refused_with_its_value(sleeps):
    client = FloodingClient(4, floods_after=[0])

    with pytest.raises(StreamThrottled) as caught:
        async for _ in streamer_for(client).stream_file(media(), max_flood_wait=3):
            pass

    assert caught.value.retry_after == FLOOD_SECONDS
    assert sleeps == [], "a wait over the budget must not be slept"


async def test_wzgram_internal_wait_over_the_cap_is_refused_before_its_sleep(sleeps):
    logger = logging.getLogger("pyrogram.session.session")

    class WzgramLikeClient(FloodingClient):
        async def stream_media(self, target, offset=0, limit=0):
            async def hidden_retry(wait, *, alternate_format=False):
                if alternate_format:
                    logger.warning("WZGram waiting for %s seconds before upload.GetFile", wait)
                else:
                    logger.warning(
                        '[%s] Waiting for %s seconds before continuing (required by "upload.GetFile")',
                        "test",
                        wait,
                    )
                await asyncio.sleep(wait)

            await asyncio.create_task(hidden_retry(3))
            await asyncio.create_task(hidden_retry(5, alternate_format=True))
            yield b"chunk"

    client = WzgramLikeClient(1)

    with pytest.raises(StreamThrottled) as caught:
        async for _ in streamer_for(client).stream_file(media(), max_flood_wait=4):
            pass

    assert caught.value.retry_after == 5
    assert sleeps == [3], "the second hidden wait must be rejected before its sleep"


async def test_session_logger_filter_checks_get_file_waits_and_ignores_others(sleeps):
    session_logger = logging.getLogger("pyrogram.session.session")
    assert custom_dl._check_wzgram_internal_flood_wait in session_logger.filters

    class SessionLogClient(FloodingClient):
        async def stream_media(self, target, offset=0, limit=0):
            session_logger.warning("Waiting for 55 seconds before messages.GetMessages")
            session_logger.warning(
                'Waiting for 2 seconds before continuing (required by "upload.GetFile")'
            )
            session_logger.warning("Waiting for inf seconds before upload.GetFile")
            yield b"chunk"

    client = SessionLogClient(1)

    with pytest.raises(StreamThrottled) as caught:
        async for _ in streamer_for(client).stream_file(media(), max_flood_wait=50):
            pass

    assert caught.value.retry_after == flood_wait.UNKNOWN_WAIT


async def test_the_setup_deadline_caps_a_flood_before_the_first_chunk(sleeps):
    client = FloodingClient(4, floods_after=[0], error_factory=lambda: FloodWait(value=30))

    with pytest.raises(StreamThrottled) as caught:
        async for _ in streamer_for(client).stream_file(
                media(), max_flood_wait=60, deadline=flood_wait.Deadline(0.5)):
            pass

    assert caught.value.retry_after == 30
    assert sleeps == [], "the wait must be refused, not slept past the deadline"


async def test_deadline_exhausted_fetch_flood_is_retryable_with_the_wait_value(monkeypatch, sleeps):
    async def flooded_fetch(*_args, **_kwargs):
        raise FloodWait(value=7)

    class DeadlineExpiredByWait:
        def capped(self, max_wait):
            return 7 if max_wait is None else min(7, max_wait)

        def remaining(self):
            return 0

    monkeypatch.setattr(custom_dl, "fetch_message", flooded_fetch)
    streamer = streamer_for(FloodingClient(1))

    with pytest.raises(StreamThrottled) as caught:
        await streamer.get_message(42, FloodBudget(), deadline=DeadlineExpiredByWait())

    assert caught.value.retry_after == 7
    assert sleeps == [7]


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


@pytest.mark.parametrize(
    "ref_error_cls",
    [FileReferenceExpired, FileReferenceEmpty, FileReferenceInvalid],
)
async def test_file_reference_error_refreshes_message_and_resumes(sleeps, ref_error_cls):
    client = FloodingClient(4, stream_errors=[(2, ref_error_cls())])

    got = [chunk async for chunk in streamer_for(client).stream_file(42)]

    assert got == ["chunk-0", "chunk-1", "chunk-2", "chunk-3"]
    assert len(client.get_message_calls) == 2
    assert client.calls == [(0, 0), (2, 0)]
    assert FileId.decode(client.stream_targets[0].document.file_id).file_reference == b"ref-1"
    assert FileId.decode(client.stream_targets[1].document.file_id).file_reference == b"ref-2"


async def test_a_refresh_cannot_multiply_the_flood_budget(sleeps):
    """Regression: a per-fetch budget let the refresh sleep past the per-operation cap."""
    client = FloodingClient(
        4,
        floods_after=[0, 0],
        error_factory=lambda: FloodWait(value=150),
        fetch_errors=[None, FloodWait(value=150)],
        stream_errors=[(0, FileReferenceExpired())],
    )

    with pytest.raises(StreamThrottled):
        async for _ in streamer_for(client).stream_file(42):
            pass

    assert len(client.get_message_calls) == 3, "the initial fetch plus a flooded refresh"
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
        floods_after=[0],
        error_factory=lambda: FloodWait(value=150),
        stream_errors=[(0, FileReferenceExpired())],
    )
    streamer = streamer_for(client)
    target = await streamer.get_message(42, budget)

    # Refresh succeeds, then the 150s flood (200 + 150 > 300) is refused by the shared budget.
    with pytest.raises(StreamThrottled):
        [chunk async for chunk in streamer.stream_file(target, budget=budget)]

    assert len(client.get_message_calls) == 3, "initial fetch + retry + refresh via target.id"
    assert sleeps == [200]
    assert FileId.decode(client.stream_targets[1].document.file_id).file_reference == b"ref-3"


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


async def test_get_message_uses_raw_invoke_with_zero_sleep_threshold(sleeps):
    """Regression: Client.get_messages passes sleep_threshold=-1, hiding waits from FloodBudget."""
    client = FloodingClient(4, fetch_errors=[FloodWait(value=5)])

    msg = await streamer_for(client).get_message(42)

    assert msg.id == 42
    assert sleeps == [5]
    assert len(client.invoke_calls) == 2
    for rpc, threshold in client.invoke_calls:
        assert isinstance(rpc, raw.functions.channels.GetMessages)
        assert isinstance(rpc.channel, raw.types.InputChannel)
        assert threshold == 0


@pytest.mark.parametrize(
    ("fail_at", "expected_chunks"),
    [
        (0, []),
        (2, ["chunk-0", "chunk-1"]),
    ],
    ids=["before-first-chunk", "mid-stream"],
)
async def test_file_reference_refresh_rejects_swapped_media(sleeps, fail_at, expected_chunks):
    """Regression: a refreshed message with a different file_unique_id must not splice bytes."""
    client = FloodingClient(
        4,
        fetch_doc_ids=[100, 200],
        stream_errors=[(fail_at, FileReferenceExpired())],
    )
    got = []

    async def drain():
        async for chunk in streamer_for(client).stream_file(42):
            got.append(chunk)

    with pytest.raises(FileNotFound):
        await drain()

    assert got == expected_chunks
    assert len(client.calls) == 1


async def test_exhausted_budget_is_not_reported_as_a_missing_file(sleeps):
    """Regression: FileNotFound here would be served as a 404 for a file that exists."""
    client = FloodingClient(4, fetch_errors=[FloodWait(value=400)])

    with pytest.raises(StreamThrottled):
        async for _ in streamer_for(client).stream_file(42):
            pass


async def test_closing_the_stream_early_closes_the_inner_one(sleeps):
    """A suspended stream_media generator keeps its read-ahead slots and pool lease."""
    client = FloodingClient(64)
    stream = streamer_for(client).stream_file(media())
    async for _ in stream:
        break
    assert client.closed is False, "the inner stream is still suspended at this point"

    await stream.aclose()

    assert client.closed is True


async def test_repeated_stream_file_uses_the_cached_message(sleeps):
    client = FloodingClient(4)
    streamer = streamer_for(client)

    first = [chunk async for chunk in streamer.stream_file(42)]
    second = [chunk async for chunk in streamer.stream_file(42)]

    assert first == second == ["chunk-0", "chunk-1", "chunk-2", "chunk-3"]
    assert len(client.invoke_calls) == 1


async def test_repeated_get_message_hits_the_cache(sleeps):
    client = FloodingClient(4)
    streamer = streamer_for(client)

    first = await streamer.get_message(42)
    second = await streamer.get_message(42)

    assert second is first
    assert len(client.invoke_calls) == 1


async def test_cached_message_expires_after_the_ttl(monkeypatch, sleeps):
    class Clock:
        now = 100.0

        def monotonic(self):
            return self.now

    clock = Clock()
    monkeypatch.setattr(custom_dl, "time", clock)
    client = FloodingClient(4, fetch_doc_ids=[100, 200])
    streamer = streamer_for(client)

    first = await streamer.get_message(42)
    clock.now += custom_dl.MESSAGE_CACHE_TTL_SECONDS - 0.001
    assert await streamer.get_message(42) is first
    clock.now += 0.001
    second = await streamer.get_message(42)

    assert second is not first
    assert second.document.file_id != first.document.file_id
    assert len(client.invoke_calls) == 2


async def test_message_cache_evicts_the_least_recently_used_entry(monkeypatch, sleeps):
    monkeypatch.setattr(custom_dl, "MESSAGE_CACHE_MAX_ITEMS", 2)
    client = FloodingClient(4)
    streamer = streamer_for(client)

    await streamer.get_message(1)
    await streamer.get_message(2)
    await streamer.get_message(1)
    await streamer.get_message(3)

    assert set(streamer._message_cache) == {1, 3}


async def test_stream_refresh_evicts_the_cached_message_before_fetching(sleeps):
    client = FloodingClient(4, stream_errors=[(2, FileReferenceExpired())])
    streamer = streamer_for(client)
    cached = await streamer.get_message(42)
    assert len(client.invoke_calls) == 1

    got = [chunk async for chunk in streamer.stream_file(42)]

    assert got == ["chunk-0", "chunk-1", "chunk-2", "chunk-3"]
    assert len(client.invoke_calls) == 2
    assert FileId.decode(cached.document.file_id).file_reference == b"ref-1"
    assert FileId.decode(client.stream_targets[1].document.file_id).file_reference == b"ref-2"


async def test_invalid_message_evicts_a_re_cached_entry(sleeps):
    class ReCachingInvalidClient(FloodingClient):
        def __init__(self):
            super().__init__(4, stream_errors=[(0, FileReferenceExpired())])
            self.streamer = None
            self.stale = None
            self.fail = False

        async def invoke(self, rpc, sleep_threshold=None):
            if self.fail:
                assert self.streamer is not None
                self.streamer._remember_message(42, self.stale)
                raise MessageIdInvalid()
            return await super().invoke(rpc, sleep_threshold)

    client = ReCachingInvalidClient()
    streamer = streamer_for(client)
    client.streamer = streamer
    client.stale = await streamer.get_message(42)
    client.fail = True

    with pytest.raises(FileNotFound):
        async for _ in streamer.stream_file(42):
            pass

    assert 42 not in streamer._message_cache


async def test_swapped_media_refresh_is_evicted(sleeps):
    client = FloodingClient(4, fetch_doc_ids=[100, 200], stream_errors=[(0, FileReferenceExpired())])
    streamer = streamer_for(client)

    with pytest.raises(FileNotFound):
        async for _ in streamer.stream_file(42):
            pass

    assert 42 not in streamer._message_cache


async def test_pending_fetch_does_not_overwrite_a_newer_cache_entry(sleeps):
    class ConcurrentClient:
        me = None
        is_bot = True
        message_cache = {}

        def __init__(self):
            self.calls = 0
            self.first_started = asyncio.Event()
            self.release_first = asyncio.Event()

        async def resolve_peer(self, chat_id):
            return raw.types.InputPeerChannel(channel_id=1963752582, access_hash=1)

        async def invoke(self, rpc, sleep_threshold=None):
            self.calls += 1
            call = self.calls
            msg_id = rpc.id[0].id
            if call == 1:
                self.first_started.set()
                await self.release_first.wait()
                return make_raw_channel_messages(msg_id, file_ref=b"ref-1")
            return make_raw_channel_messages(msg_id, file_ref=b"ref-2")

    client = ConcurrentClient()
    streamer = streamer_for(client)
    pending = asyncio.create_task(streamer.get_message(42))
    await asyncio.wait_for(client.first_started.wait(), timeout=1)
    streamer._evict_message(42)
    fresh = await streamer.get_message(42)
    client.release_first.set()
    stale = await pending

    assert FileId.decode(stale.document.file_id).file_reference == b"ref-1"
    assert FileId.decode(fresh.document.file_id).file_reference == b"ref-2"
    cached = streamer._message_cache[42][1]
    assert FileId.decode(cached.document.file_id).file_reference == b"ref-2"


async def test_exhausted_file_reference_refresh_evicts_the_cached_message(sleeps):
    client = FloodingClient(4, stream_errors=[(0, FileReferenceExpired()) for _ in range(3)])
    streamer = streamer_for(client)

    with pytest.raises(StreamRetryable):
        async for _ in streamer.stream_file(42):
            pass

    assert 42 not in streamer._message_cache
    got = [chunk async for chunk in streamer.stream_file(42)]
    assert got == ["chunk-0", "chunk-1", "chunk-2", "chunk-3"]
    assert len(client.invoke_calls) == 4
    assert FileId.decode(client.stream_targets[-1].document.file_id).file_reference == b"ref-4"


async def test_evicting_one_id_does_not_block_caching_another_id(sleeps):
    class TwoIdClient:
        me = None
        is_bot = True
        message_cache = {}

        def __init__(self):
            self.started = {1: asyncio.Event(), 2: asyncio.Event()}
            self.release = asyncio.Event()

        async def resolve_peer(self, chat_id):
            return raw.types.InputPeerChannel(channel_id=1963752582, access_hash=1)

        async def invoke(self, rpc, sleep_threshold=None):
            msg_id = rpc.id[0].id
            self.started[msg_id].set()
            await self.release.wait()
            return make_raw_channel_messages(msg_id, file_ref=f"ref-{msg_id}".encode())

    client = TwoIdClient()
    streamer = streamer_for(client)
    first = asyncio.create_task(streamer.get_message(1, FloodBudget()))
    second = asyncio.create_task(streamer.get_message(2, FloodBudget()))
    await asyncio.wait_for(asyncio.gather(client.started[1].wait(), client.started[2].wait()), timeout=1)

    streamer._evict_message(1)
    client.release.set()
    await asyncio.gather(first, second)

    assert 1 not in streamer._message_cache
    assert 2 in streamer._message_cache


async def test_unbudgeted_get_message_deduplicates_concurrent_calls(sleeps):
    class GatedClient:
        me = None
        is_bot = True
        message_cache = {}

        def __init__(self):
            self.calls = 0
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def resolve_peer(self, chat_id):
            return raw.types.InputPeerChannel(channel_id=1963752582, access_hash=1)

        async def invoke(self, rpc, sleep_threshold=None):
            self.calls += 1
            self.started.set()
            await self.release.wait()
            return make_raw_channel_messages(rpc.id[0].id, file_ref=b"ref-1")

    client = GatedClient()
    streamer = streamer_for(client)
    first = asyncio.create_task(streamer.get_message(42))
    await asyncio.wait_for(client.started.wait(), timeout=1)
    second = asyncio.create_task(streamer.get_message(42))
    await asyncio.sleep(0)

    client.release.set()
    msg1, msg2 = await asyncio.gather(first, second)

    assert msg1 is msg2
    assert client.calls == 1
    assert 42 not in streamer._inflight_messages
    assert streamer._message_cache[42][1] is msg1


async def test_eviction_drops_stale_inflight_entry_without_clobbering_newer_fetch(sleeps):
    class SequencedClient:
        me = None
        is_bot = True
        message_cache = {}

        def __init__(self):
            self.calls = 0
            self.started = {1: asyncio.Event(), 2: asyncio.Event()}
            self.release = {1: asyncio.Event(), 2: asyncio.Event()}

        async def resolve_peer(self, chat_id):
            return raw.types.InputPeerChannel(channel_id=1963752582, access_hash=1)

        async def invoke(self, rpc, sleep_threshold=None):
            self.calls += 1
            call = self.calls
            self.started[call].set()
            await self.release[call].wait()
            return make_raw_channel_messages(rpc.id[0].id, file_ref=f"ref-{call}".encode())

    client = SequencedClient()
    streamer = streamer_for(client)
    stale_caller = asyncio.create_task(streamer.get_message(42))
    await asyncio.wait_for(client.started[1].wait(), timeout=1)

    streamer._evict_message(42)
    assert 42 not in streamer._inflight_messages

    fresh_caller = asyncio.create_task(streamer.get_message(42))
    await asyncio.wait_for(client.started[2].wait(), timeout=1)
    fresh_task = streamer._inflight_messages[42]

    client.release[1].set()
    stale_msg = await stale_caller
    assert streamer._inflight_messages.get(42) is fresh_task

    client.release[2].set()
    fresh_msg = await fresh_caller

    assert client.calls == 2
    assert FileId.decode(stale_msg.document.file_id).file_reference == b"ref-1"
    assert FileId.decode(fresh_msg.document.file_id).file_reference == b"ref-2"
    assert streamer._message_cache[42][1] is fresh_msg
    assert 42 not in streamer._inflight_messages


async def test_cache_generations_is_bounded_and_blocks_aba_after_floor_advance(monkeypatch, sleeps):
    monkeypatch.setattr(custom_dl, "MESSAGE_CACHE_MAX_ITEMS", 2)

    class GatedClient:
        me = None
        is_bot = True
        message_cache = {}

        def __init__(self):
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def resolve_peer(self, chat_id):
            return raw.types.InputPeerChannel(channel_id=1963752582, access_hash=1)

        async def invoke(self, rpc, sleep_threshold=None):
            msg_id = rpc.id[0].id
            if msg_id == 1:
                self.started.set()
                await self.release.wait()
            return make_raw_channel_messages(msg_id, file_ref=f"ref-{msg_id}".encode())

    client = GatedClient()
    streamer = streamer_for(client)

    for idle_id in range(100, 120):
        streamer._evict_message(idle_id)
    assert streamer._cache_generations == {}

    stale_task = asyncio.create_task(streamer.get_message(1))
    await asyncio.wait_for(client.started.wait(), timeout=1)
    streamer._evict_message(1)
    for msg_id in range(2, 20):
        await streamer.get_message(msg_id)
        streamer._evict_message(msg_id)

    assert len(streamer._cache_generations) <= custom_dl.MESSAGE_CACHE_MAX_ITEMS * 4
    assert 1 not in streamer._cache_generations
    assert streamer._evicted_floor >= 1

    client.release.set()
    await stale_task
    assert 1 not in streamer._message_cache


async def test_inflight_cleanup_retrieves_exception_after_caller_cancellation(sleeps):
    started = asyncio.Event()
    release = asyncio.Event()

    class FailingClient:
        me = None
        is_bot = True
        message_cache = {}

        async def resolve_peer(self, chat_id):
            return raw.types.InputPeerChannel(channel_id=1963752582, access_hash=1)

        async def invoke(self, rpc, sleep_threshold=None):
            started.set()
            await release.wait()
            raise MessageIdInvalid()

    streamer = streamer_for(FailingClient())
    caller = asyncio.create_task(streamer.get_message(42))
    await asyncio.wait_for(started.wait(), timeout=1)
    bg_task = streamer._inflight_messages[42]
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller

    release.set()
    await asyncio.wait({bg_task}, timeout=1)
    await asyncio.sleep(0)
    assert bg_task.done()
    assert not bg_task.cancelled()
    assert bg_task._log_traceback is False
    assert isinstance(bg_task.exception(), FileNotFound)
    assert 42 not in streamer._inflight_messages


async def test_stream_file_close_from_different_context_does_not_raise():
    import contextvars
    from types import SimpleNamespace

    class TwoChunkStreamer(custom_dl.ByteStreamer):
        async def _stream_file_with_policy(
            self,
            media_ref,
            offset,
            limit,
            budget,
            max_flood_wait,
            deadline,
            policy, expected_unique_id,
        ):
            assert custom_dl._active_stream_flood_policy.get() is policy
            yield b"chunk-1"
            yield b"chunk-2"

    streamer = TwoChunkStreamer(cast(Client, SimpleNamespace(is_bot=True)))
    gen = streamer.stream_file(1)
    assert await anext(gen) == b"chunk-1"
    assert custom_dl._active_stream_flood_policy.get() is None

    other_ctx = contextvars.copy_context()
    await asyncio.create_task(gen.aclose(), context=other_ctx)


@pytest.mark.parametrize("seconds", [1, 30])
@pytest.mark.parametrize("before_first_chunk", [True, False])
async def test_parallel_waits_do_not_abort_a_stream(sleeps, before_first_chunk, seconds):
    """Regression: one wait, reported by each of wzgram's parallel workers, was added up."""
    logger = logging.getLogger("pyrogram.client")

    class BusyClient(FloodingClient):
        async def stream_media(self, target, offset=0, limit=0):
            if not before_first_chunk:
                yield b"first"
            for _ in range(15):
                logger.warning(
                    '[%s] Waiting for %s seconds before continuing (required by "upload.GetFile")', "bot", seconds)
            yield b"last"

    got = [chunk async for chunk in streamer_for(BusyClient(1)).stream_file(media(), max_flood_wait=60)]

    assert got[-1] == b"last"


async def test_an_internal_wait_over_the_cap_still_aborts_a_started_stream(sleeps):
    logger = logging.getLogger("pyrogram.client")

    class ThrottledClient(FloodingClient):
        async def stream_media(self, target, offset=0, limit=0):
            yield b"first"
            logger.warning('Waiting for 61 seconds before continuing (required by "upload.GetFile")')
            yield b"never"

    with pytest.raises(StreamThrottled) as caught:
        async for _ in streamer_for(ThrottledClient(1)).stream_file(media(), max_flood_wait=60):
            pass
    assert caught.value.retry_after == 61


async def test_flood_and_reference_limits_reset_on_progress(sleeps):
    """Regression: a long download died after 3 floods or 2 reference refreshes in total."""
    floods = FloodingClient(8, floods_after=[1] * 6)
    got = [chunk async for chunk in streamer_for(floods).stream_file(media())]
    assert got == [f"chunk-{i}" for i in range(8)]
    assert len(sleeps) == 6

    expiring = FloodingClient(8, stream_errors=[(1, FileReferenceExpired()) for _ in range(6)])
    got = [chunk async for chunk in streamer_for(expiring).stream_file(42)]
    assert got == [f"chunk-{i}" for i in range(8)]


async def test_expected_unique_id_rejects_another_file(sleeps):
    streamer = streamer_for(FloodingClient(2))
    with pytest.raises(FileNotFound):
        async for _ in streamer.stream_file(42, expected_unique_id="another-file"):
            pass
    assert streamer.client.calls == []
    assert 42 not in streamer._message_cache


@pytest.mark.parametrize("error", [ChannelInvalid, ChannelPrivate, AuthKeyUnregistered])
async def test_bot_side_errors_are_retryable_not_missing(sleeps, error):
    """Regression: a bot without channel access answered 404 for files other bots could serve."""
    with pytest.raises(StreamRetryable):
        async for _ in streamer_for(FloodingClient(2, fetch_errors=[error()])).stream_file(42):
            pass
    with pytest.raises(StreamRetryable):
        async for _ in streamer_for(FloodingClient(2, stream_errors=[(0, error())])).stream_file(42):
            pass


@pytest.mark.parametrize("after", [0, 1])
@pytest.mark.parametrize("error", [MessageIdInvalid, FileIdInvalid, LocationInvalid])
async def test_unusable_file_is_not_found_instead_of_a_bot_failure(sleeps, error, after):
    with pytest.raises(FileNotFound):
        async for _ in streamer_for(FloodingClient(2, stream_errors=[(after, error())])).stream_file(42):
            pass


async def test_missing_message_is_not_found(sleeps):
    with pytest.raises(FileNotFound):
        async for _ in streamer_for(FloodingClient(2, fetch_errors=[MessageIdInvalid()])).stream_file(42):
            pass
