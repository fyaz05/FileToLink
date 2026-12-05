"""FloodWait policy: sleep the integer wait, retry once by default, re-raise after `attempts`."""
import pytest
from pyrogram.errors import FloodWait

from Thunder.utils import flood_wait


@pytest.fixture
def sleeps(monkeypatch):
    recorded = []

    async def fake_sleep(delay):
        recorded.append(delay)

    monkeypatch.setattr(flood_wait.asyncio, "sleep", fake_sleep)
    return recorded


async def test_a_clean_call_runs_once_and_sleeps_nothing(sleeps):
    calls = []

    async def call():
        calls.append(1)
        return "ok"

    assert await flood_wait.with_flood_retry(call) == "ok"
    assert calls == [1]
    assert sleeps == []


async def test_one_flood_wait_sleeps_then_retries_once(sleeps):
    calls = []

    async def call():
        calls.append(1)
        if len(calls) == 1:
            raise FloodWait(value=7)
        return "second"

    assert await flood_wait.with_flood_retry(call) == "second"
    assert calls == [1, 1]
    assert sleeps == [7], "the helper must sleep the integer Telegram sent"


async def test_a_second_flood_wait_is_not_swallowed(sleeps):
    calls = []

    async def call():
        calls.append(1)
        raise FloodWait(value=3)

    with pytest.raises(FloodWait):
        await flood_wait.with_flood_retry(call)
    assert calls == [1, 1], "the default is one retry"
    assert sleeps == [3]


async def test_a_retry_is_logged_before_it_sleeps(sleeps, monkeypatch):
    logged = []

    class FakeLogger:
        def debug(self, message):
            logged.append(message)

    monkeypatch.setattr(flood_wait, "logger", FakeLogger())
    calls = []

    async def call():
        calls.append(1)
        if len(calls) == 1:
            raise FloodWait(value=7)
        return "ok"

    assert await flood_wait.with_flood_retry(call) == "ok"
    assert len(logged) == 1, "one log per retry"
    assert "7s" in logged[0]


async def test_attempts_counts_total_tries(sleeps):
    calls = []

    async def call():
        calls.append(1)
        raise FloodWait(value=0)

    with pytest.raises(FloodWait):
        await flood_wait.with_flood_retry(call, attempts=3)
    assert len(calls) == 3
    assert sleeps == [0, 0]


async def test_other_exceptions_propagate_without_a_retry(sleeps):
    calls = []

    async def call():
        calls.append(1)
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        await flood_wait.with_flood_retry(call)
    assert calls == [1]
    assert sleeps == []


async def test_arguments_are_re_evaluated_on_retry(sleeps):
    """The lambda form must rebuild its arguments on every try."""
    seen = []
    state = {"value": 1}

    async def call(value):
        seen.append(value)
        if len(seen) == 1:
            state["value"] = 2
            raise FloodWait(value=0)
        return value

    assert await flood_wait.with_flood_retry(lambda: call(state["value"])) == 2
    assert seen == [1, 2]


async def test_sleep_flood_wait_sleeps_the_integer_value(sleeps):
    await flood_wait.sleep_flood_wait(FloodWait(value=12))
    assert sleeps == [12]


def test_flood_wait_seconds_returns_the_integer():
    assert flood_wait.flood_wait_seconds(FloodWait(value=5)) == 5


def test_a_non_numeric_wait_is_rejected_instead_of_silently_slept():
    """wzgram keeps a non-numeric value as-is; sleeping on it is a bug, not a wait."""
    with pytest.raises(TypeError):
        flood_wait.flood_wait_seconds(FloodWait(value="abc"))
    with pytest.raises(TypeError):
        flood_wait.flood_wait_seconds(FloodWait(value=None))
    bool_wait = FloodWait(value=0)
    bool_wait.value = True
    with pytest.raises(TypeError):
        flood_wait.flood_wait_seconds(bool_wait)


async def test_with_flood_retry_rejects_non_positive_attempts():
    async def noop():
        return None

    with pytest.raises(ValueError, match="at least 1"):
        await flood_wait.with_flood_retry(noop, attempts=0)


def test_numeric_strings_and_floats_are_accepted():
    err = FloodWait(value=0)
    err.value = "7"
    assert flood_wait.flood_wait_seconds(err) == 7
    err.value = 1.5
    assert flood_wait.flood_wait_seconds(err) == 1.5
