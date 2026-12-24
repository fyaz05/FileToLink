"""FloodWait policy: sleep the integer wait, retry once by default, re-raise after `attempts`."""
import os
import pathlib
import subprocess
import sys
from typing import cast

import pytest
from pyrogram.errors import FloodPremiumWait, FloodWait

from Thunder.utils import flood_wait

REPO = pathlib.Path(__file__).resolve().parent.parent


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


def test_a_non_numeric_wait_falls_back_instead_of_crashing_the_check(caplog):
    """raise_it() can hand over "[420 FLOOD_WAIT_X]"; that must not break diagnostics."""
    bool_wait = FloodWait(value=0)
    bool_wait.value = True
    unknown_kind = FloodWait(value=0)
    unknown_kind.value = "[420 FLOOD_WAIT_X]"
    with caplog.at_level("WARNING"):
        assert flood_wait.flood_wait_seconds(FloodWait(value="abc")) == flood_wait.UNKNOWN_WAIT
        assert flood_wait.flood_wait_seconds(FloodWait(value=None)) == flood_wait.UNKNOWN_WAIT
        assert flood_wait.flood_wait_seconds(bool_wait) == flood_wait.UNKNOWN_WAIT
        assert flood_wait.flood_wait_seconds(unknown_kind) == flood_wait.UNKNOWN_WAIT
    assert len(caplog.records) == 4


def test_a_negative_wait_is_clamped_and_never_slept_as_negative():
    assert flood_wait.flood_wait_seconds(FloodWait(value=-5)) == 0


def test_a_non_finite_wait_falls_back_instead_of_poisoning_retry_after():
    """inf would overflow round() in the route's Retry-After; nan would sleep 0 forever."""
    for bad in (float("inf"), float("-inf"), float("nan")):
        err = FloodWait(value=0)
        err.value = bad
        assert flood_wait.flood_wait_seconds(err) == flood_wait.UNKNOWN_WAIT


def test_the_budget_refuses_what_it_did_not_charge():
    budget = flood_wait.FloodBudget()
    assert (budget.retries, budget.total_wait) == (0, 0.0)
    assert budget.claim(200) is True
    assert budget.claim(200) is False, "cumulative wait over the cap"
    assert (budget.retries, budget.total_wait) == (1, 200), "a refused claim must not be charged"
    assert budget.claim(100) is True


def test_the_budget_caps_the_number_of_retries():
    budget = flood_wait.FloodBudget(max_retries=2, max_seconds=10_000)
    assert [budget.claim(0) for _ in range(3)] == [True, True, False]


async def test_a_premium_wait_is_slept_like_a_regular_one(sleeps):
    """FLOOD_PREMIUM_WAIT_X is a sibling of FLOOD_WAIT_X, not a subclass."""
    assert issubclass(FloodPremiumWait, FloodWait) is False
    await flood_wait.sleep_flood_wait(FloodPremiumWait(value=9))
    assert sleeps == [9]


async def test_with_flood_retry_also_sleeps_out_a_premium_wait(sleeps):
    calls = []

    async def call():
        calls.append(1)
        if len(calls) == 1:
            raise FloodPremiumWait(value=4)
        return "ok"

    assert await flood_wait.with_flood_retry(call) == "ok"
    assert calls == [1, 1]
    assert sleeps == [4]


async def test_a_wait_over_the_budget_is_raised_instead_of_slept(sleeps):
    calls = []

    async def call():
        calls.append(1)
        raise FloodWait(value=3600)

    with pytest.raises(FloodWait):
        await flood_wait.with_flood_retry(call, max_wait=300)
    assert calls == [1], "no retry after an unbounded wait"
    assert sleeps == [], "a wait over the budget must never be slept"


async def test_a_flood_that_consumes_the_deadline_keeps_its_value(sleeps):
    """Regression: after sleeping, do not retry with an already-expired deadline."""
    calls = []

    async def call():
        calls.append(1)
        raise FloodWait(value=5)

    class Expiring:
        def __init__(self):
            self.values = [20, 0]

        def remaining(self):
            return self.values.pop(0)

        def capped(self, max_wait):
            remaining = self.remaining()
            return remaining if max_wait is None else min(max_wait, remaining)

    deadline = cast(flood_wait.Deadline, Expiring())
    with pytest.raises(FloodWait) as caught:
        await flood_wait.with_flood_retry(call, deadline=deadline)
    assert caught.value.value == 5
    assert calls == [1], "the flood is re-raised instead of retried into a timeout"
    assert sleeps == [5]


async def test_a_deadline_counts_down():
    deadline = flood_wait.Deadline(30)
    assert 0 < deadline.remaining() <= 30


async def test_a_wait_within_the_budget_is_slept(sleeps):
    calls = []

    async def call():
        calls.append(1)
        if len(calls) == 1:
            raise FloodWait(value=5)
        return "ok"

    assert await flood_wait.with_flood_retry(call, max_wait=5) == "ok"
    assert sleeps == [5]


async def test_with_flood_retry_rejects_non_positive_attempts():
    async def noop():
        return None

    with pytest.raises(ValueError, match="at least 1"):
        await flood_wait.with_flood_retry(noop, attempts=0)


def test_numeric_strings_and_floats_are_accepted():
    err = FloodWait(value=0)
    err.value = "7"
    assert flood_wait.flood_wait_seconds(err) == 7
    err.value = "1.5"
    assert flood_wait.flood_wait_seconds(err) == 1.5
    err.value = 1.5
    assert flood_wait.flood_wait_seconds(err) == 1.5


def test_huge_finite_wait_is_capped():
    for huge in (
        flood_wait.MAX_FLOOD_WAIT_SECONDS + 100,
        10**20,
        float(flood_wait.MAX_FLOOD_WAIT_SECONDS * 2),
    ):
        err = FloodWait(value=0)
        err.value = huge
        assert flood_wait.flood_wait_seconds(err) == flood_wait.MAX_FLOOD_WAIT_SECONDS


def test_missing_value_attribute_falls_back_to_unknown_wait(caplog):
    err = FloodWait(value=5)
    del err.value
    with caplog.at_level("WARNING"):
        assert flood_wait.flood_wait_seconds(err) == flood_wait.UNKNOWN_WAIT
    assert len(caplog.records) == 1


def test_huge_digit_string_warns_truncated_and_falls_back(caplog):
    huge = "9" * 5000
    with caplog.at_level("WARNING"):
        assert flood_wait.flood_wait_seconds(FloodWait(value=huge)) == flood_wait.UNKNOWN_WAIT
    assert len(caplog.records) == 1
    assert "9" * 100 not in caplog.text
    assert "..." in caplog.text


def test_the_budget_rejects_non_finite_and_clamps_negative_waits():
    budget = flood_wait.FloodBudget(max_retries=2, max_seconds=10)
    for bad in (float("nan"), float("inf"), float("-inf"), 10**400):
        assert budget.claim(bad) is False
    assert (budget.retries, budget.total_wait) == (0, 0.0)

    assert budget.claim(-15) is True
    assert (budget.retries, budget.total_wait) == (1, 0.0)


async def test_long_waits_are_refused_by_default(sleeps):
    """Regression: calls without a limit could hold a worker for as long as Telegram asked."""
    async def call():
        raise FloodWait(value=3600)

    with pytest.raises(FloodWait):
        await flood_wait.with_flood_retry(call)
    assert sleeps == []


def test_the_library_leaves_long_waits_to_the_bot():
    """Regression: at 600 the library slept out every wait the 300 s limit was meant to refuse."""
    env = {key: value for key, value in os.environ.items() if key != "SLEEP_THRESHOLD"}
    result = subprocess.run(
        [sys.executable, "-c", "from Thunder.vars import Var; print(Var.SLEEP_THRESHOLD)"],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert int(result.stdout) < flood_wait.DEFAULT_MAX_FLOOD_WAIT_SECONDS
