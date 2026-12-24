"""Rate limiter: priority, queue accounting and the per-user/global windows.

The limiter is disabled by default in production, so these tests drive it
directly with an enabled instance rather than through the bot.
"""
import asyncio
import time
from collections import OrderedDict, deque
from types import SimpleNamespace
from typing import cast

import pytest
from pyrogram.client import Client
from pyrogram.errors import FloodPremiumWait
from pyrogram.types import Message

from Thunder.utils import bot_utils
from Thunder.utils.rate_limiter import (
    QueueFullError,
    RateLimiter,
    UserQueueFullError,
    handle_rate_limited_request,
)
from Thunder.vars import Var

NON_OWNER_ID = Var.OWNER_ID + 1
OTHER_NON_OWNER_ID = Var.OWNER_ID + 2


async def not_authorized(_user_id):
    return False


@pytest.fixture
def limiter(monkeypatch):
    """An enabled limiter with a small, predictable configuration."""
    instance = RateLimiter()
    instance.enabled = True
    instance.global_rate_limit_enabled = False
    instance.max_requests_per_period = 2
    instance.rate_limit_period_seconds = 60
    instance.max_queue_size = 3
    instance.max_global_requests_per_minute = 2
    instance._initialization_error = False
    instance.auth_cache.clear()
    instance.user_requests.clear()
    instance.global_requests.clear()
    instance.user_queue_counts.clear()
    return instance


class TestOwnershipAndPriority:
    def test_owner_is_recognised(self):
        assert RateLimiter().is_owner(Var.OWNER_ID) is True

    def test_non_owner_is_not(self):
        assert RateLimiter().is_owner(Var.OWNER_ID + 1) is False

    async def test_owner_priority(self, limiter):
        assert await limiter.get_user_priority(Var.OWNER_ID) == "owner"

    async def test_authorized_user_priority(self, limiter, monkeypatch):
        async def fake_find_one(query, *args):
            return {"user_id": query["user_id"]}

        monkeypatch.setattr(
            "Thunder.utils.rate_limiter.db.authorized_users_col.find_one",
            fake_find_one)
        assert await limiter.get_user_priority(NON_OWNER_ID) == "authorized"

    async def test_regular_user_priority(self, limiter, monkeypatch):
        async def fake_find_one(query, *args):
            return None

        monkeypatch.setattr(
            "Thunder.utils.rate_limiter.db.authorized_users_col.find_one",
            fake_find_one)
        assert await limiter.get_user_priority(NON_OWNER_ID) == "regular"


class TestCheckLimits:
    async def test_owner_bypasses_limits(self, limiter):
        for _ in range(10):
            assert await limiter.check_limits(Var.OWNER_ID) is True

    async def test_disabled_limiter_always_allows(self, limiter):
        limiter.enabled = False
        for _ in range(10):
            assert await limiter.check_limits(NON_OWNER_ID) is True

    async def test_allows_up_to_the_period_limit(self, limiter):
        assert await limiter.check_limits(NON_OWNER_ID) is True
        assert await limiter.check_limits(NON_OWNER_ID) is True
        assert await limiter.check_limits(NON_OWNER_ID) is False

    async def test_window_expiry_frees_capacity(self, limiter, monkeypatch):
        assert await limiter.check_limits(NON_OWNER_ID) is True
        assert await limiter.check_limits(NON_OWNER_ID) is True
        assert await limiter.check_limits(NON_OWNER_ID) is False

        import Thunder.utils.rate_limiter as rl
        real_time = rl.time.time
        monkeypatch.setattr(rl.time, "time", lambda: real_time() + 61)
        assert await limiter.check_limits(NON_OWNER_ID) is True

    async def test_record_false_does_not_consume_quota(self, limiter):
        for _ in range(5):
            assert await limiter.check_limits(NON_OWNER_ID, record=False) is True
        # Nothing was recorded, so a full allowance is still available.
        assert await limiter.check_limits(NON_OWNER_ID) is True
        assert await limiter.check_limits(NON_OWNER_ID) is True
        assert await limiter.check_limits(NON_OWNER_ID) is False

    async def test_global_limit_applies_across_users(self, limiter):
        limiter.global_rate_limit_enabled = True
        assert await limiter.check_limits(1) is True
        assert await limiter.check_limits(2) is True
        assert await limiter.check_limits(3) is False

    async def test_per_user_limit_is_independent(self, limiter):
        assert await limiter.check_limits(1) is True
        assert await limiter.check_limits(1) is True
        assert await limiter.check_limits(1) is False
        # A different user still has their own allowance.
        assert await limiter.check_limits(2) is True


class TestQueueing:
    async def test_disabled_limiter_runs_immediately(self, limiter):
        limiter.enabled = False
        called = []

        async def work():
            called.append(True)

        await limiter.add_to_queue(work, NON_OWNER_ID)
        assert called == [True]

    async def test_owner_and_regular_land_in_separate_queues(self, limiter, monkeypatch):
        async def fake_find_one(query, *args):
            return None

        monkeypatch.setattr(
            "Thunder.utils.rate_limiter.db.authorized_users_col.find_one",
            fake_find_one)

        async def work():
            pass

        await limiter.add_to_queue(work, Var.OWNER_ID)
        await limiter.add_to_queue(work, NON_OWNER_ID)
        assert len(limiter.request_queue) == 2
        assert len(limiter.priority_queue) == 0

    async def test_authorized_user_gets_priority_queue(self, limiter, monkeypatch):
        async def fake_find_one(query, *args):
            return {"user_id": query["user_id"]}

        monkeypatch.setattr(
            "Thunder.utils.rate_limiter.db.authorized_users_col.find_one",
            fake_find_one)

        async def work():
            pass

        await limiter.add_to_queue(work, NON_OWNER_ID)
        assert len(limiter.priority_queue) == 1
        assert len(limiter.request_queue) == 0

    async def test_queue_full_raises(self, limiter, monkeypatch):
        async def fake_find_one(query, *args):
            return None

        monkeypatch.setattr(
            "Thunder.utils.rate_limiter.db.authorized_users_col.find_one",
            fake_find_one)

        async def work():
            pass

        for offset in range(limiter.max_queue_size):
            await limiter.add_to_queue(work, NON_OWNER_ID + offset)
        with pytest.raises(QueueFullError):
            await limiter.add_to_queue(work, NON_OWNER_ID + limiter.max_queue_size)

    async def test_shutdown_clears_queues(self, limiter, monkeypatch):
        async def fake_find_one(query, *args):
            return None

        monkeypatch.setattr(
            "Thunder.utils.rate_limiter.db.authorized_users_col.find_one",
            fake_find_one)

        async def work():
            pass

        await limiter.add_to_queue(work, NON_OWNER_ID)
        await limiter.shutdown()
        assert len(limiter.request_queue) == 0
        assert len(limiter.priority_queue) == 0
        assert limiter.user_queue_counts == {}

    async def test_shutdown_during_priority_lookup_does_not_enqueue(self, limiter, monkeypatch):
        started = asyncio.Event()
        release = asyncio.Event()

        async def priority(user_id):
            started.set()
            await release.wait()
            return "regular"

        async def work():
            pass

        monkeypatch.setattr(limiter, "get_user_priority", priority)
        task = asyncio.create_task(limiter.add_to_queue(work, NON_OWNER_ID))
        await started.wait()
        await limiter.shutdown()
        release.set()
        with pytest.raises(RuntimeError, match="shut down"):
            await task
        assert not limiter.request_queue
        assert not limiter.priority_queue
        assert limiter.user_queue_counts == {}

    async def test_direct_handlers_do_not_run_after_shutdown(self, limiter, monkeypatch):
        import Thunder.utils.rate_limiter as module

        called = []

        async def work(*args, **kwargs):
            called.append(True)

        message = SimpleNamespace(
            from_user=SimpleNamespace(id=Var.OWNER_ID),
            document=None,
        )
        monkeypatch.setattr(module, "rate_limiter", limiter)
        await limiter.shutdown()
        await handle_rate_limited_request(cast(Client, object()), cast(Message, message), work)
        assert called == []

    async def test_shutdown_during_queue_notification_does_not_send_queue_full(
        self, limiter, monkeypatch
    ):
        import Thunder.utils.rate_limiter as module

        notification_started = asyncio.Event()
        release_notification = asyncio.Event()
        queue_full_calls = []

        async def no_limit(user_id, record=True):
            return False

        async def priority(user_id):
            return "regular"

        async def notify(*args, **kwargs):
            notification_started.set()
            await release_notification.wait()
            return object()

        async def queue_full(*args, **kwargs):
            queue_full_calls.append(True)

        async def work(*args, **kwargs):
            pass

        message = SimpleNamespace(
            from_user=SimpleNamespace(id=NON_OWNER_ID),
            document=None,
        )
        monkeypatch.setattr(module, "rate_limiter", limiter)
        monkeypatch.setattr(limiter, "check_limits", no_limit)
        monkeypatch.setattr(limiter, "get_user_priority", priority)
        monkeypatch.setattr(module, "send_queue_notification", notify)
        monkeypatch.setattr(module, "send_queue_full_message", queue_full)
        task = asyncio.create_task(
            handle_rate_limited_request(cast(Client, object()), cast(Message, message), work))
        await notification_started.wait()
        await limiter.shutdown()
        release_notification.set()
        await task
        assert queue_full_calls == []
        assert not limiter.request_queue
        assert not limiter.priority_queue


class TestExecutor:
    async def test_shutdown_lets_in_flight_work_finish(self, limiter):
        started = asyncio.Event()
        release = asyncio.Event()
        completed = []

        async def work():
            started.set()
            await release.wait()
            completed.append(True)

        await limiter.add_to_queue(work, Var.OWNER_ID)
        task = asyncio.create_task(limiter.request_executor())
        await started.wait()
        await limiter.shutdown()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        await asyncio.wait_for(task, timeout=1)
        assert completed == [True]

    async def test_priority_queue_drains_before_regular(self, limiter, monkeypatch):
        order = []

        async def fake_find_one(query, *args):
            return {"user_id": query["user_id"]}

        monkeypatch.setattr(
            "Thunder.utils.rate_limiter.db.authorized_users_col.find_one",
            fake_find_one)

        async def regular():
            order.append("regular")

        async def priority():
            order.append("priority")

        # Bypass the priority lookup for the regular one.
        async def no_auth(query, *args):
            return None

        monkeypatch.setattr(
            "Thunder.utils.rate_limiter.db.authorized_users_col.find_one",
            no_auth)
        await limiter.add_to_queue(regular, NON_OWNER_ID)

        monkeypatch.setattr(
            "Thunder.utils.rate_limiter.db.authorized_users_col.find_one",
            fake_find_one)
        await limiter.add_to_queue(priority, OTHER_NON_OWNER_ID)

        task = asyncio.create_task(limiter.request_executor())
        for _ in range(80):
            await asyncio.sleep(0.05)
            if len(order) >= 2:
                break
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        assert order == ["priority", "regular"], order


async def test_executor_requeues_after_a_premium_flood(limiter):
    """Regression: the executor only caught FloodWait, so a premium flood
    fell into the generic handler and silently dropped the request."""
    counts = []

    async def flaky():
        counts.append(dict(limiter.user_queue_counts))
        if len(counts) == 1:
            raise FloodPremiumWait(value=0)

    await limiter.add_to_queue(flaky, Var.OWNER_ID)
    await run_executor(limiter, lambda: not limiter.user_queue_counts)
    assert counts == [{Var.OWNER_ID: 1}] * 2


async def test_a_flooded_request_waits_in_the_queue_without_holding_a_slot(limiter, monkeypatch):
    """Regression: requests sleeping out a flood wait blocked everyone else."""
    from Thunder.utils import rate_limiter as module

    monkeypatch.setattr(module, "MAX_CONCURRENT_REQUESTS", 1)
    ran = []

    async def flooded():
        ran.append("flooded")
        raise FloodPremiumWait(value=100)

    async def job(name):
        ran.append(name)

    monkeypatch.setattr(limiter, "is_authorized_user", not_authorized)
    clock = [1000.0]
    monkeypatch.setattr(module.time, "time", lambda: clock[0])
    await limiter.add_to_queue(flooded, NON_OWNER_ID)
    await limiter.add_to_queue(job, NON_OWNER_ID, "same user")
    await limiter.add_to_queue(job, OTHER_NON_OWNER_ID, "other user")
    await run_executor(limiter, lambda: "other user" in ran)
    assert ran == ["flooded", "other user"], "the same user's next request keeps its place"
    assert limiter._pop_next_eligible() is None

    clock[0] += 101
    picked = limiter._pop_next_eligible()
    assert picked is not None
    assert picked[0]["func"] is flooded


async def test_a_flood_during_shutdown_frees_the_queue_place(limiter):
    async def flaky():
        limiter._shutdown = True
        raise FloodPremiumWait(value=2)

    await limiter.add_to_queue(flaky, Var.OWNER_ID)
    await asyncio.wait_for(limiter.request_executor(), timeout=2.0)
    assert limiter.user_queue_counts == {}


async def test_executor_does_not_replay_batch_when_final_status_edit_floods(limiter, monkeypatch):
    """Regression: FloodPremiumWait on the post-delivery status edit re-ran process_batch."""
    from types import SimpleNamespace
    from typing import cast

    from pyrogram.client import Client
    from pyrogram.enums import ChatType
    from pyrogram.types import Message

    from Thunder.bot.plugins import stream
    from Thunder.utils import flood_wait
    from Thunder.utils.messages import MSG_PROCESSING_RESULT

    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    class BatchMessage:
        id = 10
        chat = SimpleNamespace(id=50, type=ChatType.PRIVATE, title=None)
        from_user = SimpleNamespace(id=Var.OWNER_ID, first_name="Owner")

        def __init__(self):
            self.replies = []

        async def reply_text(self, text=None, **_kwargs):
            self.replies.append(text)
            return self

    class FlakyStatus:
        id = 99

        def __init__(self):
            self.final_attempts = 0

        async def edit_text(self, text, **_kwargs):
            if text == MSG_PROCESSING_RESULT.format(processed=1, total=1, failed=0):
                self.final_attempts += 1
                raise FloodPremiumWait(value=2)

    async def fake_fetch_messages(_bot, _chat_id, batch_ids, *, deadline=None):
        return [SimpleNamespace(id=mid, document=object()) for mid in batch_ids]

    monkeypatch.setattr(stream, "fetch_messages", fake_fetch_messages)

    class BatchBot:
        pass

    async def fake_process_single(*_args, **_kwargs):
        return {"online_link": "https://example.invalid/file"}

    real_sleep = asyncio.sleep
    monkeypatch.setattr(stream, "process_single", fake_process_single)
    monkeypatch.setattr(flood_wait.asyncio, "sleep", fake_sleep)

    msg = BatchMessage()
    status = FlakyStatus()
    done = asyncio.Event()

    async def run_batch():
        await stream.process_batch(
            cast(Client, BatchBot()),
            cast(Message, msg),
            100,
            1,
            cast(Message, status),
            False,
        )
        done.set()

    await limiter.add_to_queue(run_batch, Var.OWNER_ID)
    task = asyncio.create_task(limiter.request_executor())
    try:
        await asyncio.wait_for(done.wait(), timeout=2.0)
        await real_sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    assert len(msg.replies) == 1
    assert status.final_attempts == 2
    assert sleeps == [2]
    assert limiter.user_queue_counts == {}


async def test_invalidate_auth_cache_targeted_and_full(limiter, monkeypatch):
    auth_state = {1: True, 2: True}
    queries = []

    async def fake_find_one(query, *args):
        uid = query["user_id"]
        queries.append(uid)
        return {"user_id": uid} if auth_state[uid] else None

    monkeypatch.setattr("Thunder.utils.rate_limiter.db.authorized_users_col.find_one", fake_find_one)
    assert await limiter.is_authorized_user(1) is True
    assert await limiter.is_authorized_user(2) is True
    assert queries == [1, 2]

    auth_state[1] = False
    auth_state[2] = False
    limiter.invalidate_auth_cache(999)
    limiter.invalidate_auth_cache(1)
    assert await limiter.is_authorized_user(2) is True
    assert await limiter.is_authorized_user(1) is False
    assert queries == [1, 2, 1]

    limiter.invalidate_auth_cache(None)
    assert 2 not in limiter.auth_cache
    assert await limiter.is_authorized_user(2) is False
    assert queries == [1, 2, 1, 2]


async def test_user_requests_bounds_tracked_keys_and_prefers_stale_eviction(limiter, monkeypatch):
    limiter.max_tracked_keys = 3
    limiter.rate_limit_period_seconds = 60
    now = 1000.0
    monkeypatch.setattr("Thunder.utils.rate_limiter.time.time", lambda: now)

    assert await limiter.check_limits(1) is True
    now = 1050.0
    assert await limiter.check_limits(2) is True
    now = 1055.0
    assert await limiter.check_limits(3) is True
    now = 1056.0
    assert await limiter.check_limits(4) is False
    assert list(limiter.user_requests) == [1, 2, 3]

    limiter.user_requests = OrderedDict({
        10: deque([1050.0]),
        20: deque([1000.0]),
        30: deque([1055.0]),
    })
    now = 1061.0
    assert await limiter.check_limits(40) is True
    assert list(limiter.user_requests) == [10, 30, 40]


async def test_executor_skips_queued_func_when_shutdown_happens_during_limit_check(limiter, monkeypatch):
    called = []

    async def fake_priority(_uid):
        return "regular"

    async def shutdown_during_check(_uid, record=True):
        await limiter.shutdown()
        return True

    async def work():
        called.append(True)

    monkeypatch.setattr(limiter, "get_user_priority", fake_priority)
    monkeypatch.setattr(limiter, "check_limits", shutdown_during_check)
    await limiter.add_to_queue(work, NON_OWNER_ID)
    await asyncio.wait_for(limiter.request_executor(), timeout=2.0)

    assert called == []
    assert limiter.user_queue_counts == {}


async def test_user_requests_keeps_live_users_when_full(limiter, monkeypatch):
    limiter.max_tracked_keys = 2
    limiter.max_requests_per_period = 5
    now = 1000.0
    monkeypatch.setattr("Thunder.utils.rate_limiter.time.time", lambda: now)

    assert await limiter.check_limits(1) is True
    now = 1001.0
    assert await limiter.check_limits(2) is True
    now = 1002.0
    assert await limiter.check_limits(1) is True
    now = 1003.0
    assert await limiter.check_limits(3) is False
    assert list(limiter.user_requests) == [2, 1]


async def test_max_tracked_keys_rejection_does_not_consume_global_quota(limiter, monkeypatch):
    limiter.max_tracked_keys = 2
    limiter.max_requests_per_period = 5
    limiter.global_rate_limit_enabled = True
    limiter.max_global_requests_per_minute = 3
    now = 1000.0
    monkeypatch.setattr("Thunder.utils.rate_limiter.time.time", lambda: now)

    assert await limiter.check_limits(1) is True
    now = 1001.0
    assert await limiter.check_limits(2) is True
    now = 1002.0
    assert await limiter.check_limits(3) is False
    assert len(limiter.global_requests) == 2
    now = 1003.0
    assert await limiter.check_limits(1) is True
    assert len(limiter.global_requests) == 3


async def test_max_tracked_keys_zero_skips_tracking_without_error(limiter):
    limiter.max_tracked_keys = 0
    assert await limiter.check_limits(NON_OWNER_ID) is True
    assert limiter.user_requests == {}

    done = asyncio.Event()

    async def work():
        done.set()

    await limiter.add_to_queue(work, Var.OWNER_ID)
    task = asyncio.create_task(limiter.request_executor())
    try:
        await asyncio.wait_for(done.wait(), timeout=2.0)
        await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def test_invalidate_auth_cache_prevents_in_flight_stale_repopulate(limiter, monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def fake_find_one(query, *args):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            return None
        return {"user_id": query["user_id"]}

    monkeypatch.setattr("Thunder.utils.rate_limiter.db.authorized_users_col.find_one", fake_find_one)
    task = asyncio.create_task(limiter.is_authorized_user(1))
    await started.wait()
    limiter.invalidate_auth_cache(1)
    release.set()
    assert await task is False
    assert 1 not in limiter.auth_cache
    assert await limiter.is_authorized_user(1) is True
    assert limiter.auth_cache.get(1, None) is True
    assert calls == 2


async def test_executor_drops_request_after_three_flood_retries_and_updates_notification(limiter):
    attempts = 0
    edits = []

    class Notification:
        async def edit_text(self, text):
            edits.append(text)

    async def always_flood(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        raise FloodPremiumWait(value=0)

    await limiter.add_to_queue(always_flood, Var.OWNER_ID, notification_msg=Notification())
    await run_executor(limiter, lambda: not limiter.user_queue_counts)
    assert attempts == 4
    assert len(edits) == 1
    assert "rate limits" in edits[0].lower()


async def test_executor_drops_request_when_flood_wait_exceeds_cap(limiter, monkeypatch):
    from Thunder.utils.flood_wait import DEFAULT_MAX_FLOOD_WAIT_SECONDS

    slept = []
    edits = []
    dropped = asyncio.Event()

    class Notification:
        async def edit_text(self, text):
            edits.append(text)
            dropped.set()

    async def huge_flood(*_args, **_kwargs):
        raise FloodPremiumWait(value=int(DEFAULT_MAX_FLOOD_WAIT_SECONDS) + 10)

    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        slept.append(delay)

    monkeypatch.setattr("Thunder.utils.flood_wait.asyncio.sleep", fake_sleep)
    await limiter.add_to_queue(huge_flood, Var.OWNER_ID, notification_msg=Notification())
    task = asyncio.create_task(limiter.request_executor())
    try:
        await asyncio.wait_for(dropped.wait(), timeout=2.0)
        await real_sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    assert slept == []
    assert len(edits) == 1
    assert limiter.user_queue_counts == {}


async def test_send_notification_caps_flood_wait(monkeypatch):
    from Thunder.utils import rate_limiter as rl
    from Thunder.utils.flood_wait import DEFAULT_MAX_FLOOD_WAIT_SECONDS

    class Bot:
        async def send_message(self, **_kwargs):
            raise FloodPremiumWait(value=int(DEFAULT_MAX_FLOOD_WAIT_SECONDS) + 10)

    class Msg:
        id = 42
        from_user = type("User", (), {"id": Var.OWNER_ID})()
        chat = type("Chat", (), {"id": Var.OWNER_ID})()

    async def no_sleep(_delay):
        pytest.fail("flood wait exceeding cap must not sleep")

    monkeypatch.setattr("Thunder.utils.flood_wait.asyncio.sleep", no_sleep)
    result = await rl._send_notification(
        cast(Client, Bot()), cast(Message, Msg()), "{wait_estimate}{s}"
    )
    assert result is None


async def test_notify_dropped_request_retries_flood_wait(limiter, monkeypatch):
    attempts = 0
    edits = []
    slept = []

    class Notification:
        async def edit_text(self, text):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise FloodPremiumWait(value=1)
            edits.append(text)

    async def fake_sleep(delay):
        slept.append(delay)

    monkeypatch.setattr("Thunder.utils.flood_wait.asyncio.sleep", fake_sleep)
    await limiter._notify_dropped_request({"kwargs": {"notification_msg": Notification()}}, Var.OWNER_ID)
    assert attempts == 2
    assert slept == [1]
    assert len(edits) == 1


async def test_over_limit_head_does_not_block_eligible_users_behind_it(limiter, monkeypatch):
    async def no_auth(query, *args):
        return None

    monkeypatch.setattr("Thunder.utils.rate_limiter.db.authorized_users_col.find_one", no_auth)
    for _ in range(limiter.max_requests_per_period):
        assert await limiter.check_limits(NON_OWNER_ID, record=True)
    ran = []
    done = asyncio.Event()

    async def blocked():
        ran.append("blocked")

    async def eligible():
        ran.append("eligible")
        done.set()

    await limiter.add_to_queue(blocked, NON_OWNER_ID)
    await limiter.add_to_queue(eligible, OTHER_NON_OWNER_ID)
    task = asyncio.create_task(limiter.request_executor())
    try:
        await asyncio.wait_for(done.wait(), timeout=1.0)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    assert ran == ["eligible"]
    assert [r["user_id"] for r in limiter.request_queue] == [NON_OWNER_ID]


async def test_eligible_priority_request_still_runs_before_regular(limiter, monkeypatch):
    async def auth_for_other(query, *args):
        return {"user_id": query["user_id"]} if query["user_id"] == OTHER_NON_OWNER_ID else None

    monkeypatch.setattr(
        "Thunder.utils.rate_limiter.db.authorized_users_col.find_one", auth_for_other)
    order = []
    done = asyncio.Event()

    async def regular():
        order.append("regular")
        done.set()

    async def priority():
        order.append("priority")

    await limiter.add_to_queue(regular, NON_OWNER_ID)
    await limiter.add_to_queue(priority, OTHER_NON_OWNER_ID)
    task = asyncio.create_task(limiter.request_executor())
    try:
        await asyncio.wait_for(done.wait(), timeout=1.0)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    assert order == ["priority", "regular"]


async def test_untrackable_head_does_not_block_tracked_users_behind_it(limiter, monkeypatch):
    async def no_auth(query, *args):
        return None

    monkeypatch.setattr("Thunder.utils.rate_limiter.db.authorized_users_col.find_one", no_auth)
    limiter.max_tracked_keys = 1
    assert await limiter.check_limits(OTHER_NON_OWNER_ID, record=True)
    ran = []
    done = asyncio.Event()

    async def untrackable():
        ran.append("untrackable")

    async def tracked():
        ran.append("tracked")
        done.set()

    await limiter.add_to_queue(untrackable, NON_OWNER_ID)
    await limiter.add_to_queue(tracked, OTHER_NON_OWNER_ID)
    task = asyncio.create_task(limiter.request_executor())
    try:
        await asyncio.wait_for(done.wait(), timeout=1.0)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    assert ran == ["tracked"]
    assert [r["user_id"] for r in limiter.request_queue] == [NON_OWNER_ID]


def test_queue_pass_scans_a_full_table_once(limiter):
    """Regression: each queued request rescanned the table, blocking the event loop."""
    scans = []

    class CountingTable(OrderedDict):
        def items(self):
            scans.append(1)
            return super().items()

    limiter.max_tracked_keys = 2
    now = time.time()
    limiter.user_requests = CountingTable({900: deque([now]), 901: deque([now])})
    limiter.request_queue.extend({"user_id": NON_OWNER_ID + i} for i in range(5))
    assert limiter._pop_next_eligible() is None
    assert len(scans) == 1

    limiter.user_requests[901] = deque([now - 2 * limiter.rate_limit_period_seconds])
    picked = limiter._pop_next_eligible()
    assert picked is not None, "a stale user makes room"
    assert picked[0]["user_id"] == NON_OWNER_ID


async def send_link_command(limiter, monkeypatch, *, user_id, count, error=None):
    """Send `/link <count>` through the real handler and limiter; return the batch sizes run."""
    from pyrogram.enums import ChatType

    from Thunder.bot.plugins import stream
    from Thunder.utils import rate_limiter as rate_limiter_module

    batches = []

    async def not_shortened(*_args):
        return False

    async def yes(*_args):
        return True

    async def fake_process_batch(_bot, _msg, _start_id, num_files, *_args, **_kwargs):
        batches.append(num_files)
        if error is not None:
            raise error

    async def reply_text(*_args, **_kwargs):
        return SimpleNamespace(id=99)

    monkeypatch.setattr(rate_limiter_module, "rate_limiter", limiter)
    monkeypatch.setattr(stream, "rate_limiter", limiter)
    monkeypatch.setattr(stream, "validate_request_common", not_shortened)
    monkeypatch.setattr(stream, "db", SimpleNamespace(is_user_exist=yes))
    monkeypatch.setattr(stream, "is_admin", yes)
    monkeypatch.setattr(stream, "process_batch", fake_process_batch)

    message = SimpleNamespace(
        id=10, text=f"/link {count}", document=None, reply_text=reply_text,
        chat=SimpleNamespace(id=-100123, type=ChatType.SUPERGROUP, title="Group"),
        from_user=SimpleNamespace(id=user_id),
        reply_to_message=SimpleNamespace(id=5, document=object()))
    await stream.link_handler(cast(Client, SimpleNamespace()), cast(Message, message))
    await asyncio.gather(*bot_utils.background_tasks)
    return batches


async def test_every_batch_file_counts_toward_the_user_limit(limiter, monkeypatch):
    """Regression: `/link 5` used one slot, so a batch bypassed MAX_FILES_PER_PERIOD."""
    clock = [1000.0]
    monkeypatch.setattr("Thunder.utils.rate_limiter.time.time", lambda: clock[0])

    assert await send_link_command(limiter, monkeypatch, user_id=NON_OWNER_ID, count=5) == [5]

    monkeypatch.setattr(limiter, "is_authorized_user", not_authorized)
    # Five files at two per minute leave the next slot two minutes after the batch.
    assert await limiter.estimate_wait_time(NON_OWNER_ID) == pytest.approx(120.0)
    clock[0] = 1119.0
    assert await limiter.check_limits(NON_OWNER_ID) is False
    assert await limiter.check_limits(OTHER_NON_OWNER_ID) is True
    clock[0] = 1120.0
    assert await limiter.check_limits(NON_OWNER_ID) is True
    assert await limiter.check_limits(NON_OWNER_ID) is False


async def test_a_batch_within_the_limit_leaves_the_remaining_slots(limiter, monkeypatch):
    limiter.max_requests_per_period = 5
    await send_link_command(limiter, monkeypatch, user_id=NON_OWNER_ID, count=3)
    assert [await limiter.check_limits(NON_OWNER_ID) for _ in range(3)] == [True, True, False]


def test_a_batch_is_not_charged_to_slots_already_past(limiter, monkeypatch):
    """The user's earlier requests can expire between the limit check and the charge."""
    monkeypatch.setattr("Thunder.utils.rate_limiter.time.time", lambda: 1070.0)
    limiter.user_requests[NON_OWNER_ID] = deque([1000.0, 1000.0])
    limiter.charge_extra_files(NON_OWNER_ID, 1)
    assert limiter.user_requests[NON_OWNER_ID][-1] == 1070.0


async def test_a_flooded_batch_stays_charged(limiter, monkeypatch):
    """Regression: a refund on FloodWait let batches that are never replayed run for free."""
    with pytest.raises(FloodPremiumWait):
        await send_link_command(
            limiter, monkeypatch, user_id=NON_OWNER_ID, count=5, error=FloodPremiumWait(value=2))
    assert len(limiter.user_requests[NON_OWNER_ID]) == 5


@pytest.mark.parametrize(("limit", "wait", "expected"), [
    (1, 180.0, ("~3 minutes`", "`1 file per 1 minute`")),
    (2, 60.0, ("~1 minute`", "`2 files per 1 minute`")),
])
async def test_queue_notification_pluralizes_each_number(limiter, monkeypatch, limit, wait, expected):
    """Regression: the wait's plural followed the file limit."""
    from Thunder.utils import rate_limiter as rate_limiter_module

    sent = []

    async def send_message(**kwargs):
        sent.append(kwargs["text"])

    async def fake_estimate(*_args):
        return wait

    limiter.max_requests_per_period = limit
    monkeypatch.setattr(limiter, "estimate_wait_time", fake_estimate)
    monkeypatch.setattr(rate_limiter_module, "rate_limiter", limiter)
    message = SimpleNamespace(id=1, from_user=SimpleNamespace(id=NON_OWNER_ID), chat=SimpleNamespace(id=1))
    await rate_limiter_module.send_queue_notification(
        cast(Client, SimpleNamespace(send_message=send_message)), cast(Message, message),
        is_priority=False)
    assert all(part in sent[0] for part in expected), sent[0]


@pytest.mark.parametrize(("user_id", "enabled"), [(Var.OWNER_ID, True), (NON_OWNER_ID, False)])
async def test_batches_are_not_charged_for_the_owner_or_when_disabled(limiter, monkeypatch, user_id, enabled):
    limiter.enabled = enabled
    assert await send_link_command(limiter, monkeypatch, user_id=user_id, count=5) == [5]
    assert not limiter.user_requests


@pytest.fixture
def capped_limiter(limiter, monkeypatch):
    """Two queued requests per user; nobody is authorized."""
    monkeypatch.setattr(limiter, "is_authorized_user", not_authorized)
    limiter.max_queue_size = 10
    limiter.max_queue_per_user = 2
    return limiter


async def noop(*_args, **_kwargs):
    pass


@pytest.mark.parametrize("authorized", [False, True])
async def test_a_user_at_the_queue_limit_does_not_block_others(capped_limiter, monkeypatch, authorized):
    """Regression: one user could fill the shared queue."""
    async def is_authorized(_user_id):
        await asyncio.sleep(0)  # Interleave the requests before the locked check.
        return authorized

    monkeypatch.setattr(capped_limiter, "is_authorized_user", is_authorized)
    results = await asyncio.gather(
        *(capped_limiter.add_to_queue(noop, NON_OWNER_ID) for _ in range(12)), return_exceptions=True)
    assert [type(r) for r in results if r is not None] == [UserQueueFullError] * 10

    await capped_limiter.add_to_queue(noop, OTHER_NON_OWNER_ID)
    assert capped_limiter.user_queue_counts == {NON_OWNER_ID: 2, OTHER_NON_OWNER_ID: 1}


@pytest.mark.parametrize(("per_user", "queue_size", "expected"), [(10, 100, 10), (10, 8, 7), (10, 1, 1)])
def test_the_user_limit_leaves_a_place_for_others(limiter, per_user, queue_size, expected):
    limiter.max_queue_per_user = per_user
    limiter.max_queue_size = queue_size
    assert limiter.user_queue_limit == expected


async def test_channel_posts_are_exempt_from_the_user_limit(capped_limiter):
    for _ in range(capped_limiter.max_queue_size):
        await capped_limiter.add_to_queue(noop, -100123)
    with pytest.raises(QueueFullError):
        await capped_limiter.add_to_queue(noop, -100123)


async def test_a_signed_channel_post_counts_as_the_channel(capped_limiter, monkeypatch):
    """Regression: a post carrying its author was capped as that user, losing its links."""
    from Thunder.bot.plugins import stream
    from Thunder.utils import rate_limiter as rate_limiter_module

    monkeypatch.setattr(rate_limiter_module, "rate_limiter", capped_limiter)
    monkeypatch.setattr(Var, "CHANNEL", True)
    for _ in range(2):
        await capped_limiter.check_limits(-100123)
    post = SimpleNamespace(
        id=10, document=None, sender_chat=None, from_user=SimpleNamespace(id=NON_OWNER_ID),
        chat=SimpleNamespace(id=-100123))
    for _ in range(3):
        await stream.channel_receive_handler(cast(Client, SimpleNamespace()), cast(Message, post))
        await asyncio.gather(*bot_utils.background_tasks)
    assert capped_limiter.user_queue_counts == {-100123: 3}


@pytest.mark.parametrize("outcome", ["success", "error", "flood_retry"])
async def test_a_finished_request_frees_its_place(capped_limiter, outcome):
    calls = []
    counts_while_running = []

    async def job():
        calls.append(1)
        counts_while_running.append(capped_limiter.user_queue_counts[NON_OWNER_ID])
        with pytest.raises(UserQueueFullError):
            await capped_limiter.add_to_queue(noop, NON_OWNER_ID)
        if outcome == "error":
            raise RuntimeError("failed")
        if outcome == "flood_retry" and len(calls) == 1:
            raise FloodPremiumWait(value=0)

    done = asyncio.Event()

    async def last():
        done.set()

    capped_limiter.max_requests_per_period = 10
    await capped_limiter.add_to_queue(job, NON_OWNER_ID)
    await capped_limiter.add_to_queue(noop, NON_OWNER_ID)
    await capped_limiter.add_to_queue(last, OTHER_NON_OWNER_ID)
    task = asyncio.create_task(capped_limiter.request_executor())
    try:
        await asyncio.wait_for(done.wait(), timeout=2.0)
        # The two users' jobs overlap, so let the first user's finish too.
        for _ in range(100):
            if NON_OWNER_ID not in capped_limiter.user_queue_counts:
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await task

    assert counts_while_running == [2] * (2 if outcome == "flood_retry" else 1)
    assert NON_OWNER_ID not in capped_limiter.user_queue_counts
    await capped_limiter.add_to_queue(noop, NON_OWNER_ID)


async def test_a_burst_sends_only_the_notices_it_can_queue(capped_limiter, monkeypatch):
    """Regression: every file got an "In Queue" notice, then most were edited to "queue full"."""
    from Thunder.utils import rate_limiter as rate_limiter_module

    sent = []

    async def edit_text(_text):
        pytest.fail("no notice should have to be corrected")

    async def send_message(*, text, **_kwargs):
        sent.append(text)
        await asyncio.sleep(0.01)
        return SimpleNamespace(id=11, edit_text=edit_text)

    monkeypatch.setattr(rate_limiter_module, "rate_limiter", capped_limiter)
    for _ in range(2):
        await capped_limiter.check_limits(NON_OWNER_ID)
    message = SimpleNamespace(
        id=10, from_user=SimpleNamespace(id=NON_OWNER_ID), chat=SimpleNamespace(id=NON_OWNER_ID))
    await asyncio.gather(*(handle_rate_limited_request(
        cast(Client, SimpleNamespace(send_message=send_message)), cast(Message, message), noop)
        for _ in range(12)))
    assert sum("In Queue" in text for text in sent) == 2
    assert sum("2 queued requests per user" in text for text in sent) == 10
    assert capped_limiter.user_queue_counts == {NON_OWNER_ID: 2}


async def test_a_refused_request_gives_its_place_back(limiter, monkeypatch):
    limiter.max_queue_size = 1
    limiter.request_queue.append({"user_id": OTHER_NON_OWNER_ID})
    monkeypatch.setattr(limiter, "is_authorized_user", not_authorized)
    assert limiter.reserve_place(NON_OWNER_ID)
    with pytest.raises(QueueFullError):
        await limiter.add_to_queue(noop, NON_OWNER_ID, reserved=True)
    assert limiter.user_queue_counts == {}


async def run_executor(limiter, until):
    """Run the executor until `until()` holds."""
    task = asyncio.create_task(limiter.request_executor())
    try:
        async with asyncio.timeout(2):
            while not until():  # noqa: ASYNC110
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await task


async def test_a_slow_request_does_not_block_other_users(capped_limiter):
    """Regression: queued requests ran strictly one at a time."""
    release = asyncio.Event()
    finished = []

    async def slow():
        await release.wait()

    async def fast():
        finished.append("fast")

    await capped_limiter.add_to_queue(slow, NON_OWNER_ID)
    await capped_limiter.add_to_queue(fast, OTHER_NON_OWNER_ID)
    await run_executor(capped_limiter, lambda: finished)
    assert finished == ["fast"]


async def test_one_users_requests_run_in_order_and_never_overlap(capped_limiter):
    events = []

    def job(name):
        async def run():
            events.append(f"{name} start")
            await asyncio.sleep(0.02)
            events.append(f"{name} end")
        return run

    capped_limiter.max_requests_per_period = 10
    await capped_limiter.add_to_queue(job("a"), NON_OWNER_ID)
    await capped_limiter.add_to_queue(job("b"), NON_OWNER_ID)
    await run_executor(capped_limiter, lambda: len(events) == 4)
    assert events == ["a start", "a end", "b start", "b end"]


async def test_running_requests_are_bounded(limiter, monkeypatch):
    from Thunder.utils import rate_limiter as module

    limiter.max_queue_size = 20
    running = peak = done = 0

    async def job():
        nonlocal running, peak, done
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1
        done += 1

    monkeypatch.setattr(limiter, "is_authorized_user", not_authorized)
    for offset in range(1, 11):
        await limiter.add_to_queue(job, Var.OWNER_ID + offset)
    started = time.monotonic()
    await run_executor(limiter, lambda: done == 10)
    assert peak == module.MAX_CONCURRENT_REQUESTS
    assert time.monotonic() - started < module.QUEUE_RECHECK_SECONDS, "a freed slot is refilled at once"


async def test_cancelling_the_executor_cancels_running_requests(limiter):
    started = asyncio.Event()
    cancelled = []

    async def job():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    await limiter.add_to_queue(job, Var.OWNER_ID)
    task = asyncio.create_task(limiter.request_executor())
    await started.wait()
    task.cancel()
    await asyncio.wait_for(task, 1)
    assert cancelled == [True]


class TestWaitEstimate:
    @pytest.fixture(autouse=True)
    def clock(self, limiter, monkeypatch):
        monkeypatch.setattr(limiter, "is_authorized_user", not_authorized)
        monkeypatch.setattr("Thunder.utils.rate_limiter.time.time", lambda: 1000.0)

    async def test_other_users_limits_do_not_add_to_the_wait(self, limiter):
        """Regression: 20 other queued users predicted 10 minutes for a request that ran at once."""
        limiter.request_queue.extend({"user_id": NON_OWNER_ID + i} for i in range(1, 21))
        assert await limiter.estimate_wait_time(NON_OWNER_ID) < 60

    async def test_the_users_own_queued_requests_do(self, limiter):
        limiter.user_requests[NON_OWNER_ID] = deque([990.0, 995.0])
        assert await limiter.estimate_wait_time(NON_OWNER_ID) == pytest.approx(50.0)
        limiter.request_queue.extend([{"user_id": NON_OWNER_ID}] * 2)
        assert await limiter.estimate_wait_time(NON_OWNER_ID) == pytest.approx(110.0)

    async def test_the_global_limit_counts_everyone_ahead(self, limiter):
        limiter.global_rate_limit_enabled = True
        limiter.global_requests.extend([1000.0, 1000.0])
        limiter.request_queue.extend({"user_id": NON_OWNER_ID + i} for i in range(1, 3))
        assert await limiter.estimate_wait_time(NON_OWNER_ID) == pytest.approx(120.0)


async def test_a_full_queue_replaces_the_in_queue_notice(limiter, monkeypatch):
    """Regression: the user kept an "In Queue" notice for a request that was refused."""
    from Thunder.utils import rate_limiter as module

    edits, sent = [], []

    async def edit_text(text):
        edits.append(text)
        return True

    async def send_message(*, text, **_kwargs):
        sent.append(text)
        limiter.request_queue.extend({"user_id": NON_OWNER_ID + i} for i in range(5, 5 + limiter.max_queue_size))
        return SimpleNamespace(id=11, edit_text=edit_text)

    monkeypatch.setattr(module, "rate_limiter", limiter)
    monkeypatch.setattr(limiter, "is_authorized_user", not_authorized)
    for _ in range(2):
        await limiter.check_limits(NON_OWNER_ID)
    message = SimpleNamespace(
        id=10, from_user=SimpleNamespace(id=NON_OWNER_ID), chat=SimpleNamespace(id=NON_OWNER_ID))
    await handle_rate_limited_request(
        cast(Client, SimpleNamespace(send_message=send_message)), cast(Message, message), noop)
    assert len(sent) == 1
    assert len(edits) == 1
    assert "queue is currently full" in edits[0]


async def test_a_notice_without_a_wait_does_not_estimate_one(limiter, monkeypatch):
    from Thunder.utils import rate_limiter as module

    async def estimate(_user_id):
        pytest.fail("the notice shows no wait")

    monkeypatch.setattr(module, "rate_limiter", limiter)
    monkeypatch.setattr(limiter, "estimate_wait_time", estimate)
    sent = []

    async def send_message(*, text, **_kwargs):
        sent.append(text)

    message = SimpleNamespace(id=1, from_user=SimpleNamespace(id=NON_OWNER_ID), chat=SimpleNamespace(id=1))
    await module.send_user_queue_full_message(
        cast(Client, SimpleNamespace(send_message=send_message)), cast(Message, message))
    assert len(sent) == 1


async def test_waiting_requests_do_not_hold_the_update_worker(limiter, monkeypatch):
    """Regression: a burst of files kept every worker, so /ping waited until the uploads were done."""
    from Thunder.bot.plugins import stream
    from Thunder.utils import rate_limiter as module

    limiter.enabled = False
    release = asyncio.Event()
    running = peak = 0

    async def validate(*_args):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await release.wait()
        running -= 1

    monkeypatch.setattr(module, "rate_limiter", limiter)
    monkeypatch.setattr(module, "_direct_slots", asyncio.Semaphore(module.MAX_CONCURRENT_DIRECT_REQUESTS))
    monkeypatch.setattr(stream, "validate_request_common", validate)
    message = SimpleNamespace(id=1, from_user=SimpleNamespace(id=NON_OWNER_ID), chat=SimpleNamespace(id=1))
    async with asyncio.timeout(1):
        for _ in range(20):
            await stream.private_receive_handler(cast(Client, None), cast(Message, message))
    await asyncio.sleep(0.05)
    assert peak == module.MAX_CONCURRENT_DIRECT_REQUESTS
    release.set()
    await asyncio.gather(*bot_utils.background_tasks)
    assert running == 0


async def test_shutdown_lets_background_work_finish_then_cancels_the_rest():
    finished = []

    async def work(name, seconds):
        await asyncio.sleep(seconds)
        finished.append(name)

    bot_utils.run_in_background(work("short", 0.01))
    bot_utils.run_in_background(work("long", 30))
    await asyncio.wait_for(bot_utils.drain_background_tasks(0.2), 2)
    assert finished == ["short"]
    assert not bot_utils.background_tasks


async def test_shutdown_waits_for_work_that_finishing_work_starts():
    """Regression: the log entry of a request that finished during shutdown was dropped."""
    logged = []

    async def log():
        await asyncio.sleep(0.01)
        logged.append(True)

    async def request():
        await asyncio.sleep(0.01)
        bot_utils.run_in_background(log())

    bot_utils.run_in_background(request())
    await bot_utils.drain_background_tasks(2)
    assert logged == [True]
