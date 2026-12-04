"""Client cleanup stops live clients and skips inactive ones."""
import asyncio

import pytest
from pyrogram.errors import FloodWait

from Thunder.bot import cleanup_registry, multi_clients
from Thunder.bot.clients import cleanup_clients
from Thunder.utils import flood_wait


class FakeClient:

    def __init__(self, initialized, connected=None):
        self.is_initialized = initialized
        self.is_connected = connected
        self.stop_calls = 0

    async def stop(self, block=True):
        self.stop_calls += 1
        self.is_initialized = False
        self.is_connected = False
        return self


@pytest.fixture(autouse=True)
def clear_clients():
    multi_clients.clear()
    cleanup_registry.clear()
    yield
    multi_clients.clear()
    cleanup_registry.clear()


async def test_skips_a_client_that_never_started():
    client = FakeClient(initialized=None)
    multi_clients[0] = client
    await cleanup_clients()
    assert client.stop_calls == 0


async def test_skips_an_already_terminated_client():
    client = FakeClient(initialized=False)
    multi_clients[0] = client
    await cleanup_clients()
    assert client.stop_calls == 0


async def test_stops_a_connected_client_whose_start_did_not_finish():
    client = FakeClient(initialized=False, connected=True)
    multi_clients[0] = client
    await cleanup_clients()
    assert client.stop_calls == 1


async def test_stops_an_initialized_client():
    client = FakeClient(initialized=True)
    multi_clients[0] = client
    await cleanup_clients()
    assert client.stop_calls == 1


async def test_stops_only_the_initialized_clients():
    live = FakeClient(initialized=True)
    dead = FakeClient(initialized=False)
    fresh = FakeClient(initialized=None)
    multi_clients[0] = live
    multi_clients[1] = dead
    multi_clients[2] = fresh

    await cleanup_clients()

    assert live.stop_calls == 1
    assert dead.stop_calls == 0
    assert fresh.stop_calls == 0


async def test_a_cancelled_stop_does_not_prevent_the_rest():
    class Cancelled(FakeClient):
        async def stop(self, block=True):
            raise asyncio.CancelledError

    cancelled = Cancelled(initialized=True)
    good = FakeClient(initialized=True)
    multi_clients[0] = cancelled
    multi_clients[1] = good
    await cleanup_clients()
    assert good.stop_calls == 1


async def test_a_transient_stop_failure_is_retried():
    class Flaky(FakeClient):
        async def stop(self, block=True):
            if self.stop_calls == 0:
                self.stop_calls += 1
                raise RuntimeError("transient stop failure")
            await super().stop(block=block)

    client = Flaky(initialized=True)
    multi_clients[0] = client
    await cleanup_clients()
    assert client.stop_calls == 2
    assert not client.is_initialized
    assert not client.is_connected


async def test_a_failing_stop_does_not_prevent_the_rest():
    class Exploding(FakeClient):
        async def stop(self, block=True):
            raise RuntimeError("stop failed")

    bad = Exploding(initialized=True)
    good = FakeClient(initialized=True)
    multi_clients[0] = bad
    multi_clients[1] = good

    await cleanup_clients()

    assert good.stop_calls == 1, "a failure must not abort the loop"


async def test_a_client_that_stays_active_is_reported(monkeypatch):
    class Stuck(FakeClient):
        async def stop(self, block=True):
            self.stop_calls += 1
            return self

    client = Stuck(initialized=True, connected=True)
    multi_clients[4] = client
    errors = []
    monkeypatch.setattr(
        "Thunder.bot.clients.logger.error",
        lambda message, *args, **kwargs: errors.append(message),
    )

    await cleanup_clients()

    assert client.stop_calls == 2
    assert any("Client 4" in message and "remained active" in message for message in errors)


async def test_cleanup_clients_propagates_timeout_cancellation():
    calls = 0

    class Hanging(FakeClient):
        async def stop(self, block=True):
            nonlocal calls
            calls += 1
            await asyncio.sleep(10)

    multi_clients[0] = Hanging(initialized=True)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(cleanup_clients(), timeout=0.05)
    assert calls == 1


async def test_cleanup_clients_does_not_nest_flood_wait_retries(monkeypatch):
    class AlwaysFlood(FakeClient):
        async def stop(self, block=True):
            self.stop_calls += 1
            raise FloodWait(value=0)

    async def no_sleep(_delay):
        pass

    monkeypatch.setattr(flood_wait.asyncio, "sleep", no_sleep)
    flooding = AlwaysFlood(initialized=True)
    good = FakeClient(initialized=True)
    multi_clients[0] = flooding
    multi_clients[1] = good

    await cleanup_clients()

    assert flooding.stop_calls == 2
    assert good.stop_calls == 1


async def test_closes_unconnected_client_storage():
    class Storage:
        def __init__(self):
            self.conn = object()
            self.close_calls = 0

        async def close(self):
            self.close_calls += 1
            self.conn = None

    class StoredClient(FakeClient):
        def __init__(self):
            super().__init__(initialized=False, connected=False)
            self.storage = Storage()

    client = StoredClient()
    cleanup_registry[1] = client

    await cleanup_clients()

    assert client.stop_calls == 0
    assert client.storage.close_calls == 1
    assert client.storage.conn is None
    assert 1 not in cleanup_registry
