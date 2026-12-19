"""Rejected secondary tokens fail startup; transient failures only warn."""
import asyncio
import os
from typing import cast

import pytest
from pyrogram.enums import ChatMemberStatus
from pyrogram.errors import AccessTokenExpired, AccessTokenInvalid, ApiIdInvalid, BotInvalid, FloodWait, Unauthorized
from pyrogram.types import ChatMember, ChatPrivileges, User

from Thunder.bot import clients as clients_module
from Thunder.utils import preflight
from Thunder.utils.preflight import WARN


def admin_member():
    return ChatMember(
        status=ChatMemberStatus.ADMINISTRATOR,
        privileges=ChatPrivileges(can_post_messages=True, can_delete_messages=True))


class ThrottledClient:

    def __init__(self, **kwargs):
        pass

    async def start(self):
        raise OSError("network unreachable")


class HealthyClient:

    def __init__(self, **kwargs):
        pass

    async def start(self):
        return None

    async def stop(self, block=True):
        return None

    async def get_me(self):
        return User(id=123456, first_name="Secondary", username="secondary_bot", is_bot=True)

    async def get_chat_member(self, chat_id, user_id):
        return admin_member()

    async def get_messages(self, chat_id, message_ids=None):
        return None


class FakeParser:
    def __init__(self, tokens):
        self._tokens = tokens
        self.warnings = []

    def parse_from_env(self):
        return self._tokens


async def instant_sleep(_seconds):
    return None


def install(monkeypatch, client_cls, tokens):
    report = preflight.Report()
    monkeypatch.setattr(clients_module, "Client", client_cls)
    monkeypatch.setattr(clients_module, "TokenParser", lambda: FakeParser(tokens))
    monkeypatch.setattr(clients_module.Var, "MULTI_CLIENT", False)
    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    return report


@pytest.mark.parametrize(
    "error_cls",
    [Unauthorized, AccessTokenInvalid, AccessTokenExpired],
    ids=["unauthorized", "invalid", "expired"],
)
async def test_a_rejected_secondary_token_is_a_failure(monkeypatch, caplog, error_cls):
    class RejectedTokenClient:
        def __init__(self, **kwargs):
            pass

        async def start(self):
            raise error_cls()

    report = install(monkeypatch, RejectedTokenClient, {1: ("MULTI_TOKEN1", "123456:bad")})
    # ThunderBot sets propagate=False, so attach caplog directly to observe its records.
    clients_module.logger.addHandler(caplog.handler)
    try:
        with caplog.at_level("ERROR", logger=clients_module.logger.name):
            await clients_module.initialize_clients(report)
    finally:
        clients_module.logger.removeHandler(caplog.handler)
    assert report.failures, "a rejected token must be flagged"
    assert not report.warnings
    _status, text = report.failures[0]
    assert "MULTI_TOKEN1" in text
    assert "rejected" in text
    assert 1 not in clients_module.multi_clients
    assert not caplog.records


async def test_non_token_bad_request_on_secondary_logs_to_application_logger(monkeypatch, caplog):
    class OtherBadRequestClient:
        def __init__(self, **kwargs):
            pass

        async def start(self):
            raise BotInvalid()

    report = install(monkeypatch, OtherBadRequestClient, {1: ("MULTI_TOKEN1", "123456:ok")})
    clients_module.logger.addHandler(caplog.handler)
    try:
        with caplog.at_level("ERROR", logger=clients_module.logger.name):
            await clients_module.initialize_clients(report)
    finally:
        clients_module.logger.removeHandler(caplog.handler)
    assert not report.failures
    assert any(status == WARN and "BotInvalid" in text for status, text in report.warnings)
    assert any("Failed to start Client ID 1" in rec.getMessage() for rec in caplog.records)


async def test_rejected_sibling_token_is_reported_when_another_client_aborts(monkeypatch):
    class SiblingClient:
        def __init__(self, bot_token, **_kwargs):
            self.bot_token = bot_token
            self.is_initialized = False
            self.is_connected = False

        async def start(self):
            if "bad" in self.bot_token:
                raise AccessTokenInvalid()
            self.is_connected = True
            raise OSError("network unreachable")

        async def stop(self, block=True):
            raise RuntimeError("stop failed")

    report = install(
        monkeypatch,
        SiblingClient,
        {1: ("MULTI_TOKEN1", "123456:bad"), 2: ("MULTI_TOKEN2", "654321:hang")},
    )
    with pytest.raises(RuntimeError, match="could not be started or stopped"):
        await clients_module.initialize_clients(report)
    assert any("MULTI_TOKEN1" in text and "rejected" in text for _s, text in report.failures)


async def test_api_id_rejection_on_secondary_fails_without_blaming_token(monkeypatch):
    class ApiErrorClient:
        def __init__(self, **kwargs):
            pass

        async def start(self):
            raise ApiIdInvalid()

    report = install(monkeypatch, ApiErrorClient, {1: ("MULTI_TOKEN1", "123456:ok")})
    await clients_module.initialize_clients(report)
    assert report.failures
    _status, text = report.failures[0]
    assert "API_ID/API_HASH" in text
    assert "BotFather" not in text
    assert 1 not in clients_module.multi_clients


async def test_a_transient_start_error_stays_a_warning(monkeypatch):
    report = install(monkeypatch, ThrottledClient, {1: ("MULTI_TOKEN1", "123456:ok")})
    await clients_module.initialize_clients(report)
    assert not report.failures
    assert any(status == WARN and "OSError: network unreachable" in text
               for status, text in report.warnings)


async def test_a_started_secondary_is_kept(monkeypatch):
    report = install(monkeypatch, HealthyClient, {1: ("MULTI_TOKEN1", "123456:ok")})
    await clients_module.initialize_clients(report)
    assert not report.failures
    assert clients_module.multi_clients.get(1) is not None
    assert clients_module.Var.MULTI_CLIENT is True


async def test_started_secondary_reuses_the_me_from_start(monkeypatch):
    class MeClient(HealthyClient):
        def __init__(self, **kwargs):
            self.me = None
            self.get_me_calls = 0

        async def start(self):
            # Mirrors Client.start(): one internal get_me() sets self.me.
            self.me = await self.get_me()

        async def get_me(self):
            self.get_me_calls += 1
            return User(id=123456, first_name="Secondary", username="secondary_bot", is_bot=True)

    report = install(monkeypatch, MeClient, {1: ("MULTI_TOKEN1", "123456:ok")})
    await clients_module.initialize_clients(report)
    assert not report.failures
    assert clients_module.multi_clients[1].get_me_calls == 1


async def test_token_parser_warnings_reach_the_startup_report(monkeypatch):
    for key in list(os.environ):
        if key.startswith("MULTI_TOKEN"):
            monkeypatch.delenv(key, raising=False)
    bare = "123456:AA" + "x" * 30
    monkeypatch.setenv("MULTI_TOKEN1", '"" # "todo"')
    monkeypatch.setenv("MULTI_TOKEN2", f'"{bare}" # worker')

    report = preflight.Report()
    monkeypatch.setattr(clients_module, "Client", HealthyClient)
    monkeypatch.setattr(clients_module.Var, "MULTI_CLIENT", False)
    await clients_module.initialize_clients(report)

    assert not report.failures
    assert clients_module.multi_clients.get(1) is not None
    assert any("MULTI_TOKEN1 had no token after cleanup" in text for _s, text in report.warnings)
    assert any("MULTI_TOKEN2 had extra text around its value" in text for _s, text in report.warnings)


async def test_a_cancelled_secondary_check_remains_visible_to_common_cleanup(monkeypatch):
    class BlockingHealthyClient(HealthyClient):
        is_initialized = True
        instances = []

        def __init__(self, **kwargs):
            self.stopped = False
            self.instances.append(self)

        async def stop(self, block=True):
            self.stopped = True
            self.is_initialized = False

    check_started = asyncio.Event()

    async def blocking_check(*args, **kwargs):
        check_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(clients_module, "check_secondary_client", blocking_check)
    install(monkeypatch, BlockingHealthyClient, {1: ("MULTI_TOKEN1", "123456:ok")})
    task = asyncio.create_task(clients_module.initialize_clients(preflight.Report()))
    check_task = asyncio.create_task(check_started.wait())
    done, _pending = await asyncio.wait(
        {task, check_task}, timeout=1, return_when=asyncio.FIRST_COMPLETED
    )
    if task in done:
        check_task.cancel()
        await asyncio.gather(check_task, return_exceptions=True)
        await task
        raise AssertionError("initialize_clients finished before the secondary check started")
    if check_task not in done:
        task.cancel()
        check_task.cancel()
        await asyncio.gather(task, check_task, return_exceptions=True)
        raise AssertionError("secondary check did not start within one second")
    check_task.cancel()
    await asyncio.gather(check_task, return_exceptions=True)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    client = BlockingHealthyClient.instances[0]
    assert clients_module.cleanup_registry.get(1) is client
    assert 1 not in clients_module.multi_clients
    await clients_module.cleanup_clients()
    assert client.stopped
    assert 1 not in clients_module.cleanup_registry


async def test_a_failed_start_that_cannot_stop_aborts_and_remains_cleanable(monkeypatch):
    class FailedStartStopClient:
        is_initialized = False
        is_connected = True
        instances = []

        def __init__(self, **kwargs):
            self.stop_calls = 0
            self.instances.append(self)

        async def start(self):
            raise OSError("network unreachable")

        async def stop(self, block=True):
            self.stop_calls += 1
            if self.stop_calls == 1:
                raise RuntimeError("stop failed")
            self.is_connected = False

    install(monkeypatch, FailedStartStopClient, {1: ("MULTI_TOKEN1", "123456:ok")})
    with pytest.raises(RuntimeError, match="could not be started or stopped"):
        await clients_module.initialize_clients(preflight.Report())

    client = FailedStartStopClient.instances[0]
    assert 1 not in clients_module.multi_clients
    assert clients_module.cleanup_registry.get(1) is client
    await clients_module.cleanup_clients()
    assert client.stop_calls == 2
    assert not client.is_connected
    assert 1 not in clients_module.cleanup_registry


async def test_a_failed_start_retries_flood_wait_while_stopping(monkeypatch):
    class FloodStopClient:
        is_initialized = False
        is_connected = True
        instances = []

        def __init__(self, **kwargs):
            self.stop_calls = 0
            self.instances.append(self)

        async def start(self):
            raise OSError("network unreachable")

        async def stop(self, block=True):
            self.stop_calls += 1
            if self.stop_calls == 1:
                raise FloodWait(value=0)
            self.is_connected = False

    install(monkeypatch, FloodStopClient, {1: ("MULTI_TOKEN1", "123456:ok")})
    report = preflight.Report()
    await clients_module.initialize_clients(report)
    client = FloodStopClient.instances[0]
    assert client.stop_calls == 2
    assert not client.is_connected
    assert 1 not in clients_module.cleanup_registry
    assert any(status == WARN for status, _text in report.warnings)


async def test_a_cancelled_failed_client_stop_keeps_it_available_for_cleanup(monkeypatch):
    class CancelStopClient(HealthyClient):
        is_initialized = True
        is_connected = True
        instances = []

        def __init__(self, **kwargs):
            self.stop_calls = 0
            self.instances.append(self)

        async def stop(self, block=True):
            self.stop_calls += 1
            if self.stop_calls == 1:
                raise asyncio.CancelledError
            self.is_initialized = False
            self.is_connected = False

    async def failed_check(*args, **kwargs):
        return [(preflight.FAIL, "unusable")]

    monkeypatch.setattr(clients_module, "check_secondary_client", failed_check)
    install(monkeypatch, CancelStopClient, {1: ("MULTI_TOKEN1", "123456:ok")})
    with pytest.raises(RuntimeError, match="remained connected"):
        await clients_module.initialize_clients(preflight.Report())

    client = CancelStopClient.instances[0]
    assert client.stop_calls == 1
    assert 1 not in clients_module.multi_clients
    assert clients_module.cleanup_registry.get(1) is client
    await clients_module.cleanup_clients()
    assert client.stop_calls == 2
    assert not client.is_initialized
    assert not client.is_connected
    assert 1 not in clients_module.cleanup_registry


async def test_a_rejected_client_is_removed_from_routing_when_stop_raises(monkeypatch):
    class Rejected:
        is_initialized = True
        is_connected = True
        instances = []

        def __init__(self, **kwargs):
            self.instances.append(self)

        async def start(self):
            return None

        async def stop(self, block=True):
            raise RuntimeError("stop failed")

    async def failed_check(*args, **kwargs):
        return [(preflight.FAIL, "unusable")]

    monkeypatch.setattr(clients_module, "check_secondary_client", failed_check)
    install(monkeypatch, Rejected, {1: ("MULTI_TOKEN1", "123456:ok")})
    with pytest.raises(RuntimeError, match="remained connected"):
        await clients_module.initialize_clients(preflight.Report())

    client = Rejected.instances[0]
    assert 1 not in clients_module.multi_clients
    assert 1 not in clients_module.work_loads
    assert clients_module.cleanup_registry.get(1) is client
    assert 1 not in clients_module.client_keys
    assert 1 not in clients_module.client_bot_ids


async def test_no_secondary_tokens_reset_the_multi_client_flag(monkeypatch):
    install(monkeypatch, HealthyClient, {})
    clients_module.Var.MULTI_CLIENT = True
    await clients_module.initialize_clients(preflight.Report())
    assert clients_module.Var.MULTI_CLIENT is False


async def test_keyboard_interrupt_during_rejected_client_stop_keeps_cleanup_visibility(monkeypatch):
    class Interrupted:
        is_initialized = True
        is_connected = True
        instances = []

        def __init__(self, **kwargs):
            self.instances.append(self)

        async def start(self):
            return None

        async def stop(self, block=True):
            raise KeyboardInterrupt

    async def failed_check(*args, **kwargs):
        return [(preflight.FAIL, "unusable")]

    monkeypatch.setattr(clients_module, "check_secondary_client", failed_check)
    install(monkeypatch, Interrupted, {1: ("MULTI_TOKEN1", "123456:ok")})
    with pytest.raises(KeyboardInterrupt):
        await clients_module.initialize_clients(preflight.Report())

    client = Interrupted.instances[0]
    assert 1 not in clients_module.multi_clients
    assert clients_module.cleanup_registry.get(1) is client


async def test_a_starting_or_unverified_secondary_is_not_routable_until_verified(monkeypatch):
    start_entered = asyncio.Event()
    release_start = asyncio.Event()
    check_entered = asyncio.Event()
    release_check = asyncio.Event()

    class SlowClient(HealthyClient):
        is_initialized = True

        async def start(self):
            start_entered.set()
            await release_start.wait()

    async def slow_check(*args, **kwargs):
        check_entered.set()
        await release_check.wait()
        return [(preflight.OK, "MULTI_TOKEN1 ok")]

    monkeypatch.setattr(clients_module, "check_secondary_client", slow_check)
    install(monkeypatch, SlowClient, {1: ("MULTI_TOKEN1", "123456:ok")})
    task = asyncio.create_task(clients_module.initialize_clients(preflight.Report()))

    await start_entered.wait()
    assert 1 not in clients_module.work_loads, "half-started client must not receive traffic"
    assert 1 not in clients_module.multi_clients
    assert 1 in clients_module.cleanup_registry

    release_start.set()
    await check_entered.wait()
    assert 1 not in clients_module.work_loads, "unverified client must not receive traffic"
    assert 1 not in clients_module.multi_clients

    release_check.set()
    await task
    assert clients_module.work_loads.get(1) == 0
    assert 1 in clients_module.multi_clients
    assert 1 not in clients_module.cleanup_registry


async def test_primary_workload_is_preserved_during_secondary_init(monkeypatch):
    install(monkeypatch, HealthyClient, {1: ("MULTI_TOKEN1", "123456:ok")})
    clients_module.work_loads[0] = 3
    await clients_module.initialize_clients(preflight.Report())
    assert clients_module.work_loads[0] == 3
    assert clients_module.work_loads[1] == 0


async def test_secondary_starts_run_concurrently(monkeypatch):
    real_sleep = asyncio.sleep
    state = {"active": 0, "peak": 0}
    sleeps = []

    class CountingClient(HealthyClient):
        async def start(self):
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            await real_sleep(0.01)
            state["active"] -= 1

    async def yielding_sleep(seconds):
        sleeps.append(seconds)
        await real_sleep(0)

    tokens = {index: (f"MULTI_TOKEN{index}", "123456:AA" + "x" * 30) for index in range(1, 7)}
    install(monkeypatch, CountingClient, tokens)
    monkeypatch.setattr(clients_module.Var, "MAX_CONCURRENT_CLIENT_STARTUPS", 0)
    monkeypatch.setattr(asyncio, "sleep", yielding_sleep)

    await clients_module.initialize_clients(preflight.Report())
    assert state["peak"] == len(tokens), "0 disables the startup bound"
    assert sleeps == [], "concurrent starts need no pacing sleeps"
    assert sorted(clients_module.multi_clients) == [0, 1, 2, 3, 4, 5, 6]


async def test_secondary_startups_are_bounded(monkeypatch):
    real_sleep = asyncio.sleep
    state = {"active": 0, "peak": 0}

    class CountingClient(HealthyClient):
        async def start(self):
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            await real_sleep(0.01)
            state["active"] -= 1

    tokens = {index: (f"MULTI_TOKEN{index}", "123456:AA" + "x" * 30) for index in range(1, 6)}
    install(monkeypatch, CountingClient, tokens)
    monkeypatch.setattr(clients_module.Var, "MAX_CONCURRENT_CLIENT_STARTUPS", 2)

    await clients_module.initialize_clients(preflight.Report())
    assert state["peak"] == 2
    assert sorted(clients_module.multi_clients) == [0, 1, 2, 3, 4, 5]


async def test_a_failed_start_releases_its_startup_slot_before_cleanup(monkeypatch):
    stop_entered = asyncio.Event()
    release_stop = asyncio.Event()
    second_started = asyncio.Event()

    class SlowCleanupClient:
        def __init__(self, bot_token, **_kwargs):
            self.bot_token = bot_token
            self.is_initialized = False
            self.is_connected = False

        async def start(self):
            if "first" in self.bot_token:
                self.is_connected = True
                raise OSError("network unreachable")
            self.is_connected = True
            second_started.set()

        async def stop(self, block=True):
            stop_entered.set()
            await release_stop.wait()
            self.is_connected = False

        async def get_me(self):
            return User(id=123456, first_name="Secondary", username="secondary_bot", is_bot=True)

        async def get_chat_member(self, chat_id, user_id):
            return admin_member()

        async def get_messages(self, chat_id, message_ids=None):
            return None

    tokens = {
        1: ("MULTI_TOKEN1", "123456:first"),
        2: ("MULTI_TOKEN2", "123456:second"),
    }
    install(monkeypatch, SlowCleanupClient, tokens)
    monkeypatch.setattr(clients_module.Var, "MAX_CONCURRENT_CLIENT_STARTUPS", 1)
    task = asyncio.create_task(clients_module.initialize_clients(preflight.Report()))
    await asyncio.wait_for(stop_entered.wait(), 1)
    await asyncio.wait_for(second_started.wait(), 1)
    release_stop.set()
    await task

    assert 1 not in clients_module.multi_clients
    assert 2 in clients_module.multi_clients
    assert 1 not in clients_module.cleanup_registry


async def test_a_verified_client_is_published_before_a_blocked_sibling_starts(monkeypatch):
    real_sleep = asyncio.sleep
    first_check_entered = asyncio.Event()
    release_first_check = asyncio.Event()
    second_start = asyncio.Event()
    release_second = asyncio.Event()

    class BlockingSiblingClient(HealthyClient):
        def __init__(self, bot_token, **kwargs):
            super().__init__(**kwargs)
            self.bot_token = bot_token
            self.is_initialized = True

        async def start(self):
            if "second" in self.bot_token:
                second_start.set()
                await release_second.wait()

    async def fake_check(client, key, *_args, **_kwargs):
        if key == "MULTI_TOKEN1":
            first_check_entered.set()
            await release_first_check.wait()
        return [(preflight.OK, f"{key} ok")]

    tokens = {
        1: ("MULTI_TOKEN1", "123456:first"),
        2: ("MULTI_TOKEN2", "654321:second"),
    }
    monkeypatch.setattr(clients_module, "check_secondary_client", fake_check)
    install(monkeypatch, BlockingSiblingClient, tokens)
    monkeypatch.setattr(clients_module.Var, "MAX_CONCURRENT_CLIENT_STARTUPS", 1)
    task = asyncio.create_task(clients_module.initialize_clients(preflight.Report()))
    try:
        await asyncio.wait_for(first_check_entered.wait(), 1)
        # Verification must not hold the startup permit.
        await asyncio.wait_for(second_start.wait(), 1)
        assert 1 not in clients_module.multi_clients
        assert 2 not in clients_module.multi_clients
        release_first_check.set()
        for _ in range(100):
            if 1 in clients_module.multi_clients:
                break
            await real_sleep(0.01)
        assert clients_module.multi_clients.get(1) is not None
        assert 2 not in clients_module.multi_clients
        assert not task.done()
        release_second.set()
        await task
    finally:
        release_first_check.set()
        release_second.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert sorted(clients_module.multi_clients) == [0, 1, 2]


async def test_check_report_entries_follow_token_order(monkeypatch):
    token2_checked = asyncio.Event()

    async def fake_check(client, key, *_args, **_kwargs):
        if key == "MULTI_TOKEN1":
            await token2_checked.wait()
        else:
            token2_checked.set()
        return [(preflight.OK, f"{key} ok")]

    tokens = {
        1: ("MULTI_TOKEN1", "123456:first"),
        2: ("MULTI_TOKEN2", "654321:second"),
    }
    monkeypatch.setattr(clients_module, "check_secondary_client", fake_check)
    report = install(monkeypatch, HealthyClient, tokens)
    monkeypatch.setattr(clients_module.Var, "MAX_CONCURRENT_CLIENT_STARTUPS", 2)
    await clients_module.initialize_clients(report)
    assert [text for status, text in report.results if status == preflight.OK] == [
        "MULTI_TOKEN1 ok",
        "MULTI_TOKEN2 ok",
    ]


def test_remove_routing_forgets_streamer_and_cursor():
    from Thunder.server import stream_routes as sr

    clients_module.multi_clients[1] = object()
    clients_module.work_loads[1] = 0
    sr.get_streamer(1)
    sr._client_last_used[1] = 1
    clients_module._remove_routing(1)
    assert 1 not in clients_module.multi_clients
    assert 1 not in clients_module.work_loads
    assert 1 not in sr.streamers
    assert 1 not in sr._client_last_used


def test_remove_routing_keeps_multi_client_flag_consistent(monkeypatch):
    monkeypatch.setattr(clients_module.Var, "MULTI_CLIENT", True)
    clients_module.multi_clients[0] = object()
    clients_module.multi_clients[1] = object()
    clients_module.work_loads[1] = 0

    clients_module._remove_routing(1)

    assert clients_module.Var.MULTI_CLIENT is False


async def test_reportless_startup_skips_verification_and_publishes(monkeypatch):
    async def fail_check(*_args, **_kwargs):
        raise AssertionError("verification should be skipped without a report")

    tokens = {1: ("MULTI_TOKEN1", "123456:first")}
    monkeypatch.setattr(clients_module, "check_secondary_client", fail_check)
    install(monkeypatch, HealthyClient, tokens)
    await clients_module.initialize_clients()
    assert clients_module.multi_clients.get(1) is not None
    assert clients_module.client_keys[1] == "MULTI_TOKEN1"
    assert 1 not in clients_module.cleanup_registry


async def test_cancelling_startup_joins_workers_and_keeps_started_clients_cleanable(monkeypatch):
    check_entered = asyncio.Event()
    second_start = asyncio.Event()

    class BlockingClient(HealthyClient):
        is_initialized = True
        instances = []

        def __init__(self, bot_token, **kwargs):
            super().__init__(**kwargs)
            self.bot_token = bot_token
            self.instances.append(self)

        async def start(self):
            if "second" in self.bot_token:
                second_start.set()
                await asyncio.Event().wait()

    async def blocking_check(*_args, **_kwargs):
        check_entered.set()
        await asyncio.Event().wait()

    tokens = {
        1: ("MULTI_TOKEN1", "123456:first"),
        2: ("MULTI_TOKEN2", "654321:second"),
        3: ("MULTI_TOKEN3", "789012:third"),
    }
    monkeypatch.setattr(clients_module, "check_secondary_client", blocking_check)
    install(monkeypatch, BlockingClient, tokens)
    monkeypatch.setattr(clients_module.Var, "MAX_CONCURRENT_CLIENT_STARTUPS", 1)
    task = asyncio.create_task(clients_module.initialize_clients(preflight.Report()))
    await asyncio.wait_for(check_entered.wait(), 1)
    await asyncio.wait_for(second_start.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)

    assert 1 not in clients_module.multi_clients
    assert 2 not in clients_module.multi_clients
    assert 3 not in clients_module.multi_clients
    assert 1 in clients_module.cleanup_registry
    assert 2 in clients_module.cleanup_registry
    assert 3 not in clients_module.cleanup_registry


async def test_a_check_error_leaves_earlier_published_clients_routed(monkeypatch):
    class CheckError(RuntimeError):
        pass

    class ActiveHealthyClient(HealthyClient):
        is_initialized = True
        is_connected = True

    async def fake_check(client, key, *_args, **_kwargs):
        if key == "MULTI_TOKEN2":
            raise CheckError("check failed")
        return [(preflight.OK, f"{key} ok")]

    tokens = {
        1: ("MULTI_TOKEN1", "123456:first"),
        2: ("MULTI_TOKEN2", "654321:second"),
    }
    monkeypatch.setattr(clients_module, "check_secondary_client", fake_check)
    report = install(monkeypatch, ActiveHealthyClient, tokens)
    with pytest.raises(CheckError):
        await clients_module.initialize_clients(report)

    assert report.passed
    assert clients_module.multi_clients.get(1) is not None
    assert 2 not in clients_module.multi_clients
    assert 1 not in clients_module.cleanup_registry
    assert 2 in clients_module.cleanup_registry


async def test_start_report_entries_follow_token_order(monkeypatch):
    class MixedStartClient:
        def __init__(self, bot_token, **_kwargs):
            self.bot_token = bot_token
            self.is_initialized = False
            self.is_connected = False

        async def start(self):
            if "bad" in self.bot_token:
                raise AccessTokenInvalid()
            if "flaky" in self.bot_token:
                raise OSError("network unreachable")

        async def stop(self, block=True):
            return None

    tokens = {
        1: ("MULTI_TOKEN1", "123456:bad"),
        2: ("MULTI_TOKEN2", "654321:flaky"),
    }
    report = install(monkeypatch, MixedStartClient, tokens)
    await clients_module.initialize_clients(report)
    assert [status for status, _text in report.results] == [preflight.FAIL, WARN]
    assert "MULTI_TOKEN1" in report.results[0][1]
    assert "MULTI_TOKEN2" in report.results[1][1]


async def test_cancelled_and_failed_secondary_start_closes_open_storage(monkeypatch):
    entered = asyncio.Event()

    class Storage:
        def __init__(self):
            self.conn = None
            self.close_calls = 0

        async def close(self):
            self.close_calls += 1
            self.conn = None

    class BlockingUnconnectedClient:
        def __init__(self, **_kwargs):
            self.is_initialized = False
            self.is_connected = False
            self.storage = Storage()

        async def start(self):
            self.storage.conn = object()
            entered.set()
            await asyncio.Event().wait()

    install(monkeypatch, BlockingUnconnectedClient, {1: ("MULTI_TOKEN1", "123456:ok")})
    task = asyncio.create_task(clients_module.initialize_clients(preflight.Report()))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    retained = clients_module.cleanup_registry[1]
    await clients_module.cleanup_clients()
    assert retained.storage.close_calls == 1
    assert retained.storage.conn is None
    assert 1 not in clients_module.cleanup_registry

    created = []

    class FailingUnconnectedClient(BlockingUnconnectedClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            created.append(self)

        async def start(self):
            self.storage.conn = object()
            raise OSError("network unreachable")

    install(monkeypatch, FailingUnconnectedClient, {1: ("MULTI_TOKEN1", "123456:ok")})
    await clients_module.initialize_clients(preflight.Report())
    assert created[0].storage.close_calls == 1
    assert created[0].storage.conn is None
    assert 1 not in clients_module.cleanup_registry

async def test_unrequested_cancel_during_start_is_reported_not_raised(monkeypatch, caplog):
    class CancelStartClient:
        is_initialized = False
        instances = []

        def __init__(self, **kwargs):
            self.is_connected = False
            self.stop_calls = 0
            self.instances.append(self)

        async def start(self):
            self.is_connected = True
            raise asyncio.CancelledError

        async def stop(self, block=True):
            self.stop_calls += 1
            self.is_connected = False

    report = install(monkeypatch, CancelStartClient, {1: ("MULTI_TOKEN1", "123456:ok")})
    clients_module.logger.addHandler(caplog.handler)
    try:
        with caplog.at_level("ERROR", logger=clients_module.logger.name):
            await clients_module.initialize_clients(report)
    finally:
        clients_module.logger.removeHandler(caplog.handler)
    assert not report.failures
    assert any(status == WARN and "start was cancelled unexpectedly" in text
               for status, text in report.warnings)
    client = CancelStartClient.instances[0]
    assert client.stop_calls == 1
    assert not client.is_connected
    assert 1 not in clients_module.multi_clients
    assert 1 not in clients_module.cleanup_registry
    assert any("start was cancelled unexpectedly" in rec.getMessage() for rec in caplog.records)


async def test_unrequested_cancel_during_check_is_retained_and_raised(monkeypatch):
    class CheckCancelClient(HealthyClient):
        is_initialized = True
        is_connected = True
        instances = []

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.stop_calls = 0
            self.instances.append(self)

        async def stop(self, block=True):
            self.stop_calls += 1
            self.is_connected = False
            self.is_initialized = False

    async def cancelling_check(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(clients_module, "check_secondary_client", cancelling_check)
    install(monkeypatch, CheckCancelClient, {1: ("MULTI_TOKEN1", "123456:ok")})
    with pytest.raises(RuntimeError, match="check was cancelled unexpectedly"):
        await clients_module.initialize_clients(preflight.Report())

    client = CheckCancelClient.instances[0]
    assert 1 not in clients_module.multi_clients
    assert clients_module.cleanup_registry.get(1) is client
    assert client.stop_calls == 0
    await clients_module.cleanup_clients()
    assert client.stop_calls == 1
    assert 1 not in clients_module.cleanup_registry


async def test_unrequested_cancel_during_failed_start_stop_is_normalized(monkeypatch):
    class CancelStopAfterStartFailure:
        is_initialized = False
        is_connected = False
        instances = []

        def __init__(self, **kwargs):
            self.stop_calls = 0
            self.instances.append(self)

        async def start(self):
            self.is_connected = True
            raise OSError("network unreachable")

        async def stop(self, block=True):
            self.stop_calls += 1
            if self.stop_calls == 1:
                raise asyncio.CancelledError
            self.is_connected = False

    install(monkeypatch, CancelStopAfterStartFailure, {1: ("MULTI_TOKEN1", "123456:ok")})
    with pytest.raises(RuntimeError, match="could not be started or stopped"):
        await clients_module.initialize_clients(preflight.Report())

    client = CancelStopAfterStartFailure.instances[0]
    assert client.stop_calls == 1
    assert clients_module.cleanup_registry.get(1) is client
    assert 1 not in clients_module.multi_clients
    await clients_module.cleanup_clients()
    assert client.stop_calls == 2
    assert not client.is_connected
    assert 1 not in clients_module.cleanup_registry


@pytest.mark.parametrize("exc_cls", [KeyboardInterrupt, SystemExit])
async def test_close_failed_client_propagates_interrupts_and_retains(exc_cls):
    class InterruptStop:
        is_initialized = True
        is_connected = True

        async def stop(self, block=True):
            raise exc_cls()

    client = InterruptStop()
    clients_module.cleanup_registry[1] = client
    with pytest.raises(exc_cls):
        await clients_module._close_failed_client(1, client)
    assert 1 not in clients_module.multi_clients
    assert clients_module.cleanup_registry.get(1) is client


async def test_cancel_and_join_survives_repeat_cancellation_and_retrieves_errors():
    from Thunder.utils.task_utils import cancel_and_join

    caught = asyncio.Event()

    async def stubborn():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            caught.set()
            await asyncio.Event().wait()
            raise

    task = asyncio.create_task(stubborn())
    await asyncio.sleep(0)
    joiner = asyncio.create_task(cancel_and_join([task]))
    await caught.wait()
    joiner.cancel()
    await asyncio.wait_for(joiner, 1)
    assert task.cancelled()

    class DoneTask:
        def __init__(self):
            self.exception_calls = 0

        def done(self):
            return True

        def cancelled(self):
            return False

        def exception(self):
            self.exception_calls += 1
            return RuntimeError("boom")

    done = DoneTask()
    await cancel_and_join([cast("asyncio.Task", done)])
    assert done.exception_calls == 1


@pytest.mark.parametrize(
    "fatal_cls",
    [KeyboardInterrupt, SystemExit, type("FatalBase", (BaseException,), {})],
    ids=["keyboard-interrupt", "system-exit", "custom-base"],
)
async def test_fatal_start_base_exception_waits_for_sibling_processing(monkeypatch, fatal_cls):
    class FatalStartClient:
        is_initialized = True
        instances = []

        def __init__(self, bot_token, **kwargs):
            self.bot_token = bot_token
            self.is_connected = False
            self.stops = 0
            self.instances.append(self)

        async def start(self):
            if "fatal" in self.bot_token:
                self.is_connected = True
                raise fatal_cls("boom")

        async def stop(self, block=True):
            self.stops += 1
            self.is_connected = False
            self.is_initialized = False

    async def failed_check(client, key, *args, **kwargs):
        return [(preflight.FAIL, f"{key} unusable")]

    monkeypatch.setattr(clients_module, "check_secondary_client", failed_check)
    tokens = {
        1: ("MULTI_TOKEN1", "123456:fatal"),
        2: ("MULTI_TOKEN2", "654321:ok"),
    }
    report = install(monkeypatch, FatalStartClient, tokens)
    with pytest.raises(fatal_cls):
        await clients_module.initialize_clients(report)

    fatal_client = next(c for c in FatalStartClient.instances if "fatal" in c.bot_token)
    sibling = next(c for c in FatalStartClient.instances if "fatal" not in c.bot_token)
    assert any(status == preflight.FAIL and "MULTI_TOKEN2" in text
               for status, text in report.results)
    assert sibling.stops == 1
    assert 2 not in clients_module.multi_clients
    assert 2 not in clients_module.cleanup_registry
    assert clients_module.cleanup_registry.get(1) is fatal_client
    await clients_module.cleanup_clients()
    assert fatal_client.stops == 1
    assert 1 not in clients_module.cleanup_registry


async def test_fatal_check_base_exception_waits_for_sibling(monkeypatch):
    class FatalCheckBase(BaseException):
        pass

    class ActiveClient(HealthyClient):
        is_initialized = True
        is_connected = True
        instances = []

        def __init__(self, bot_token, **kwargs):
            super().__init__(**kwargs)
            self.bot_token = bot_token
            self.stops = 0
            self.instances.append(self)

        async def stop(self, block=True):
            self.stops += 1
            self.is_connected = False
            self.is_initialized = False

    async def fatal_check(client, key, *args, **kwargs):
        if key == "MULTI_TOKEN1":
            raise FatalCheckBase("check boom")
        return [(preflight.OK, f"{key} ok")]

    monkeypatch.setattr(clients_module, "check_secondary_client", fatal_check)
    tokens = {
        1: ("MULTI_TOKEN1", "123456:first"),
        2: ("MULTI_TOKEN2", "654321:second"),
    }
    report = install(monkeypatch, ActiveClient, tokens)
    with pytest.raises(FatalCheckBase):
        await clients_module.initialize_clients(report)

    assert report.passed
    assert clients_module.multi_clients.get(2) is not None
    assert 1 not in clients_module.multi_clients
    assert 1 in clients_module.cleanup_registry
    await clients_module.cleanup_clients()
    assert 1 not in clients_module.cleanup_registry


async def test_failed_check_stop_retries_flood_wait_and_closes_storage(monkeypatch):
    class Storage:
        def __init__(self):
            self.conn = object()
            self.close_calls = 0

        async def close(self):
            self.close_calls += 1
            self.conn = None

    class ActiveFloodClient:
        is_initialized = True
        is_connected = True
        instances = []

        def __init__(self, **kwargs):
            self.stops = 0
            self.storage = Storage()
            self.instances.append(self)

        async def start(self):
            return None

        async def stop(self, block=True):
            self.stops += 1
            if self.stops == 1:
                raise FloodWait(value=0)
            self.is_initialized = False
            self.is_connected = False

    async def failed_check(*args, **kwargs):
        return [(preflight.FAIL, "unusable")]

    monkeypatch.setattr(clients_module, "check_secondary_client", failed_check)
    report = install(monkeypatch, ActiveFloodClient, {1: ("MULTI_TOKEN1", "123456:ok")})
    await clients_module.initialize_clients(report)

    client = ActiveFloodClient.instances[0]
    assert client.stops == 2
    assert client.storage.close_calls == 1
    assert client.storage.conn is None
    assert 1 not in clients_module.multi_clients
    assert 1 not in clients_module.cleanup_registry
    assert any(status == preflight.FAIL for status, _ in report.results)


async def test_reportless_fatal_start_error_aborts_after_publishing_sibling(monkeypatch):
    class MixedClient:
        is_initialized = True

        def __init__(self, bot_token, **kwargs):
            self.bot_token = bot_token
            self.is_connected = False
            self.stops = 0

        async def start(self):
            if "broken" in self.bot_token:
                self.is_connected = True
                raise OSError("network unreachable")

        async def stop(self, block=True):
            self.stops += 1
            if "broken" in self.bot_token and self.stops == 1:
                raise RuntimeError("stop failed")
            self.is_connected = False
            self.is_initialized = False

    tokens = {
        1: ("MULTI_TOKEN1", "123456:broken"),
        2: ("MULTI_TOKEN2", "654321:ok"),
    }
    install(monkeypatch, MixedClient, tokens)
    with pytest.raises(RuntimeError, match="could not be started or stopped"):
        await clients_module.initialize_clients()

    assert 2 in clients_module.multi_clients
    assert 1 not in clients_module.multi_clients
    assert 1 in clients_module.cleanup_registry


async def test_unrequested_cancel_in_storage_close_does_not_escape():
    class Storage:
        conn = object()

        async def close(self):
            raise asyncio.CancelledError

    class StoredClient:
        is_initialized = False
        is_connected = False
        storage = Storage()

    client = StoredClient()
    clients_module.cleanup_registry[1] = client
    await clients_module.cleanup_clients()
    assert clients_module.cleanup_registry.get(1) is client


async def test_check_error_is_logged_when_a_fatal_error_wins(monkeypatch, caplog):
    class CheckError(RuntimeError):
        pass

    class MixedClient:
        is_initialized = True

        def __init__(self, bot_token, **kwargs):
            self.bot_token = bot_token
            self.is_connected = False

        async def start(self):
            self.is_connected = True
            if "fatal" in self.bot_token:
                raise OSError("network unreachable")

        async def stop(self, block=True):
            if "fatal" in self.bot_token:
                raise RuntimeError("stop failed")
            self.is_connected = False
            self.is_initialized = False

    async def fake_check(client, key, *args, **kwargs):
        if key == "MULTI_TOKEN1":
            raise CheckError("check boom")
        return [(preflight.OK, f"{key} ok")]

    tokens = {
        1: ("MULTI_TOKEN1", "123456:first"),
        2: ("MULTI_TOKEN2", "654321:fatal"),
    }
    monkeypatch.setattr(clients_module, "check_secondary_client", fake_check)
    report = install(monkeypatch, MixedClient, tokens)
    clients_module.logger.addHandler(caplog.handler)
    try:
        with caplog.at_level("ERROR", logger=clients_module.logger.name):
            with pytest.raises(RuntimeError, match="could not be started or stopped"):
                await clients_module.initialize_clients(report)
    finally:
        clients_module.logger.removeHandler(caplog.handler)
    assert any("check boom" in rec.getMessage() for rec in caplog.records)
    assert 1 not in clients_module.multi_clients
    assert 2 not in clients_module.multi_clients
    assert clients_module.cleanup_registry.get(2) is not None


async def test_cleanup_clients_joins_children_on_cancellation():
    started = asyncio.Event()
    finished = asyncio.Event()

    class SlowStopClient:
        is_initialized = True
        is_connected = True

        async def stop(self, block=True):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0)
                finished.set()
                raise

    clients_module.multi_clients.clear()
    clients_module.cleanup_registry.clear()
    clients_module.cleanup_registry[1] = SlowStopClient()
    task = asyncio.create_task(clients_module.cleanup_clients())
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert finished.is_set()


async def test_cleanup_clients_deduplicates_and_logs_secondary_errors(caplog):
    class FirstErr(BaseException):
        pass

    class SecondErr(BaseException):
        pass

    class SharedClient:
        is_initialized = True
        is_connected = True

        def __init__(self):
            self.stops = 0

        async def stop(self, block=True):
            self.stops += 1
            self.is_initialized = False
            self.is_connected = False

    class FailingClient:
        is_initialized = True
        is_connected = True

        def __init__(self, exc):
            self.exc = exc

        async def stop(self, block=True):
            raise self.exc

    shared = SharedClient()
    clients_module.multi_clients.clear()
    clients_module.cleanup_registry.clear()
    clients_module.multi_clients[1] = shared
    clients_module.cleanup_registry[1] = shared
    clients_module.cleanup_registry[2] = FailingClient(FirstErr("first"))
    clients_module.cleanup_registry[3] = FailingClient(SecondErr("second"))

    clients_module.logger.addHandler(caplog.handler)
    try:
        with caplog.at_level("ERROR", logger=clients_module.logger.name):
            with pytest.raises(FirstErr, match="first"):
                await clients_module.cleanup_clients()
    finally:
        clients_module.logger.removeHandler(caplog.handler)

    assert shared.stops == 1
    assert any("second" in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize("interrupt_attempts", [1, 2])
async def test_cleanup_one_client_reraises_keyboard_interrupt_only_on_both_attempts(interrupt_attempts):
    class Storage:
        def __init__(self):
            self.conn = object()
            self.closed = False

        async def close(self):
            self.closed = True
            self.conn = None

    class InterruptClient:
        is_initialized = True
        is_connected = True

        def __init__(self):
            self.stops = 0
            self.storage = Storage()

        async def stop(self, block=True):
            self.stops += 1
            if self.stops <= interrupt_attempts:
                raise KeyboardInterrupt
            self.is_initialized = False
            self.is_connected = False

    client = InterruptClient()
    if interrupt_attempts == 2:
        with pytest.raises(KeyboardInterrupt):
            await clients_module._cleanup_one_client(1, client)
    else:
        await clients_module._cleanup_one_client(1, client)
    assert client.stops == 2
    assert client.storage.closed is True
