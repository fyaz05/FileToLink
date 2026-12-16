"""Rejected secondary tokens fail startup; transient failures only warn."""
import asyncio
import os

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
    with pytest.raises(asyncio.CancelledError):
        await clients_module.initialize_clients(preflight.Report())

    client = CancelStopClient.instances[0]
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
    monkeypatch.setattr(asyncio, "sleep", yielding_sleep)

    await clients_module.initialize_clients(preflight.Report())
    assert state["peak"] == len(tokens), "all secondary starts must overlap"
    assert sleeps == [], "concurrent starts need no pacing sleeps"
    assert sorted(clients_module.multi_clients) == [0, 1, 2, 3, 4, 5, 6]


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
