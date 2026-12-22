"""Benchmark helpers and lazy-startup checks."""

import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from bench import capacity, startup

REPO = Path(__file__).resolve().parent.parent


def _clear_config_env(tmp_path: Path) -> dict[str, str]:
    sample_keys = {
        line.partition("=")[0].strip()
        for line in (REPO / "config_sample.env").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#") and "=" in line
    }
    blocked = sample_keys | {
        "CONFIG_FILE", "CONFIG_ENV_B64", "LOG_DIR", "SESSION_DIR", "BENCH_MESSAGE_ID",
        "WZGRAM_DL_POOL_BOT", "WZGRAM_DL_WORKERS_BOT", "WZGRAM_DL_RATE_BOT",
        "WZGRAM_DL_BURST_BOT", "WZGRAM_MAX_READ_AHEAD",
    }
    env = {key: value for key, value in os.environ.items() if key not in blocked}
    env = {key: value for key, value in env.items() if not key.startswith("MULTI_TOKEN")}
    temp_root = tmp_path / "tmp"
    temp_root.mkdir()
    env["TMP"] = str(temp_root)
    env["TEMP"] = str(temp_root)
    env["TMPDIR"] = str(temp_root)
    return env


@pytest.mark.parametrize("script", ["bench/capacity.py", "bench/startup.py"])
def test_bench_script_help_runs_without_config(tmp_path, script):
    env = _clear_config_env(tmp_path)
    result = subprocess.run(
        [sys.executable, str(REPO / script), "--help"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr[-800:]
    assert "usage:" in result.stdout
    assert "ConfigError" not in result.stderr
    assert list((tmp_path / "tmp").iterdir()) == []


@pytest.mark.parametrize("args", [["--tokens", "0"], ["--tokens", "-1"], ["--trials", "0"]])
def test_startup_cli_rejects_nonpositive_counts(tmp_path, args):
    result = subprocess.run(
        [sys.executable, str(REPO / "bench/startup.py"), *args],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 2
    assert "positive" in result.stderr


def test_startup_cli_allows_unbounded_limit(tmp_path):
    result = subprocess.run(
        [sys.executable, str(REPO / "bench/startup.py"),
         "--tokens", "1", "--limits", "0", "--trials", "2"],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr[-800:]


def test_capacity_rejects_missing_message_id_before_runtime_setup(tmp_path):
    env = _clear_config_env(tmp_path)
    result = subprocess.run(
        [sys.executable, str(REPO / "bench/capacity.py")],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 2
    assert "pass --message-id" in result.stderr
    assert list((tmp_path / "tmp").iterdir()) == []


def test_capacity_rejects_non_numeric_message_id_env(tmp_path):
    env = _clear_config_env(tmp_path)
    env["BENCH_MESSAGE_ID"] = "not-a-number"
    result = subprocess.run(
        [sys.executable, str(REPO / "bench/capacity.py")],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 2
    assert "BENCH_MESSAGE_ID" in result.stderr
    assert "Traceback" not in result.stderr
    assert list((tmp_path / "tmp").iterdir()) == []


async def test_cleanup_logs_failures_and_continues(monkeypatch, capsys):
    calls = []
    secret_uri = "mongodb://user:secret@example.test/db"

    async def record(label):
        calls.append(label)

    async def failing():
        calls.append("database")
        raise RuntimeError(f"{secret_uri} boom")

    monkeypatch.setenv("DATABASE_URL", secret_uri)
    rt = SimpleNamespace(
        StreamBot=SimpleNamespace(is_initialized=False, is_connected=False),
        cleanup_clients=lambda: record("clients"),
        close_client_storage=lambda _bot: record("storage"),
        drain_background_touch_tasks=lambda: record("touches"),
        db=SimpleNamespace(close=failing),
        close_shortener=lambda: record("shortener"),
        ReadAhead=SimpleNamespace(acquire=None, release=None),
        Session=SimpleNamespace(invoke=None),
        ByteStreamer=SimpleNamespace(stream_file=None),
    )
    active = capacity._Instrumentation(
        handler=logging.NullHandler(),
        logger_names=(),
        read_ahead_acquire=object(),
        read_ahead_release=object(),
        session_invoke=object(),
        stream_file=object(),
        runtime=rt,
    )
    monkeypatch.setattr(capacity, "_ACTIVE", active)
    await capacity._cleanup_benchmark(rt, None, active)
    captured = capsys.readouterr()
    assert calls == ["clients", "storage", "touches", "database", "shortener"]
    assert "cleanup database failed: RuntimeError" in captured.err
    assert secret_uri not in captured.err
    assert "*** boom" in captured.err
    assert rt.ReadAhead.acquire is active.read_ahead_acquire


def test_capacity_percentile_is_nearest_rank():
    values = [0.5, 0.1, 0.4, 0.2, 0.3]
    assert capacity.percentile(values, 50) == 0.3
    assert capacity.percentile(values, 95) == 0.5
    assert capacity.percentile(values, 99) == 0.5
    assert capacity.percentile(values, 0) == 0.1
    assert capacity.percentile(values, 100) == 0.5
    assert capacity.percentile([0.7], 95) == 0.7
    assert capacity.percentile([], 95) is None


def test_startup_percentile_is_nearest_rank():
    values = [10.0, 20.0, 30.0, 40.0]
    assert startup.percentile(values, 95) == 40.0
    assert startup.percentile(values, 50) == 20.0
    assert startup.percentile(values, 25) == 10.0
    assert startup.percentile(values, 100) == 40.0


def test_startup_markdown_header_lists_all_token_counts(capsys):
    rows = startup.run_tokens(7, [0], trials=2, seed=1)
    startup.print_markdown(trials=2, seed=1, limits=[0], by_tokens=[(7, rows), (16, rows)])
    header = capsys.readouterr().out.splitlines()[0]
    assert "tokens=7,16" in header


def test_parse_pairs_skips_empty_items():
    assert capacity.parse_pairs("1:1, 4:8 , ,8:64") == [(1, 1), (4, 8), (8, 64)]
    assert capacity.parse_pairs("") == []


def test_format_helpers():
    assert capacity.format_seconds(None) == "-"
    assert capacity.format_seconds(1.234) == "1.23"
    assert capacity.format_statuses({503: 8, 206: 8}) == "206:8, 503:8"
    assert capacity.format_statuses({}) == "-"
    assert capacity.format_retry_after({"429": ["2"], "503": ["2"]}) == "429:2, 503:2"
    assert capacity.format_retry_after({}) == "-"


def test_safe_text_redacts_longest_secrets_first(monkeypatch):
    monkeypatch.setenv("API_HASH", "abcd")
    monkeypatch.setenv("MULTI_TOKEN1", "abcdefgh")
    monkeypatch.setenv("BOT_TOKEN", "123456:AA" + "x" * 30)
    monkeypatch.setenv("DATABASE_URL", "mongodb://user:secret@example.test/db")
    monkeypatch.setenv("URL_SHORTENER_API_KEY", "shortener-key")
    monkeypatch.setenv("CONFIG_ENV_B64", "encoded-config")
    monkeypatch.setenv("MULTI_TOKEN2", "abc")
    text = "abcdefgh abcd abc 123456:AA" + "x" * 30
    text += " mongodb://user:secret@example.test/db shortener-key encoded-config"
    redacted = capacity.safe_text(text)
    for secret in (
        "abcdefgh", "abcd", "123456:AA" + "x" * 30,
        "mongodb://user:secret@example.test/db", "shortener-key", "encoded-config",
    ):
        assert secret not in redacted
    assert "*** *** abc" in redacted
    assert "*** ***" in redacted


def test_aggregate_outcomes_excludes_errored_2xx_from_success_and_latency():
    outcomes = [
        (206, 100, 0.10, 0.20, None, None),
        (200, 50, 0.30, 0.40, "TimeoutError", None),
        (200, 25, None, 0.55, None, None),
        (0, 0, None, 1.00, "TimeoutError", None),
        (429, 0, None, 0.01, None, "2"),
        (503, 0, None, 0.02, None, "2"),
        (503, 0, None, 0.03, None, "2"),
    ]
    summary = capacity._aggregate_outcomes(outcomes)
    assert summary["statuses"] == {0: 1, 200: 2, 206: 1, 429: 1, 503: 2}
    assert summary["errors"] == {"TimeoutError": 2}
    assert summary["retry_after"] == {"429": ["2"], "503": ["2"]}
    assert summary["ok"] == 2
    assert summary["bytes"] == 175
    assert summary["ttfb"] == [0.10, 0.55]
    assert summary["total"] == [0.20, 0.55]


def test_clamp_chunks_limits_to_file_size():
    mib = 1024 * 1024
    assert capacity.clamp_chunks(4, 4 * mib, mib) == 4
    assert capacity.clamp_chunks(8, 2 * mib, mib) == 2
    assert capacity.clamp_chunks(8, mib - 1, mib) == 1
    assert capacity.clamp_chunks(0, 4 * mib, mib) == 1
    assert capacity.clamp_chunks(4, 0, mib) == 1


def test_warmup_stream_count_respects_global_cap():
    assert capacity.warmup_stream_count(8, 4) == 4
    assert capacity.warmup_stream_count(4, 8) == 4
    assert capacity.warmup_stream_count(8, 0) == 8
    assert capacity.warmup_stream_count(0, 4) == 1


@pytest.mark.parametrize(("locked", "expected_peak"), [(False, 0), (True, 1)])
async def test_read_ahead_waiter_counts_only_when_budget_is_locked(
    monkeypatch, locked, expected_peak
):
    observed = []

    async def acquire(instance):
        observed.append(capacity.METRICS.ra_waiters)
        instance._held += 1

    def release(instance):
        instance._held -= 1

    metrics = capacity.Metrics()
    monkeypatch.setattr(capacity, "METRICS", metrics)
    active = capacity._Instrumentation(
        handler=logging.NullHandler(),
        logger_names=(),
        read_ahead_acquire=acquire,
        read_ahead_release=release,
        session_invoke=None,
        stream_file=None,
        runtime=SimpleNamespace(),
    )
    monkeypatch.setattr(capacity, "_ACTIVE", active)

    class Budget:
        def locked(self):
            return locked

    instance = SimpleNamespace(_budget=Budget(), _held=0)
    await capacity._tracked_read_ahead_acquire(instance)
    assert observed == [1 if locked else 0]
    assert metrics.ra_waiters == 0
    assert metrics.ra_waiters_peak == expected_peak
    assert metrics.ra_held == 1
    assert instance._held == 1
    capacity._tracked_read_ahead_release(instance)
    assert metrics.ra_held == 0
    assert instance._held == 0


def test_flood_log_handler_matches_upload_getfile_wait(monkeypatch):
    metrics = capacity.Metrics()
    monkeypatch.setattr(capacity, "METRICS", metrics)
    handler = capacity._FloodLogHandler()
    record = logging.LogRecord(
        "pyrogram.session.session", logging.WARNING, __file__, 1,
        '[bot] Waiting for %s seconds before continuing (required by "upload.GetFile")',
        (5,), None,
    )
    handler.emit(record)
    handler.emit(logging.LogRecord(
        "pyrogram.session.session", logging.WARNING, __file__, 2,
        "Waiting for 7 seconds on something else", (), None,
    ))
    assert metrics.flood_log_waits == 1
    assert metrics.flood_log_seconds == 5.0


def test_capacity_safe_text_redacts_database_url_parts(monkeypatch):
    monkeypatch.setenv(
        "DATABASE_URL",
        "mongodb://my%20user:s3cr%2Bt@example.test/db"
        "?session_token=tok%2B123;aws%5Fsession_token=aws%2F456"
        "&tlscertificatekeyfilepassword=tlspw%3D7&retryWrites=true",
    )
    text = (
        "my%20user my user s3cr%2Bt s3cr+t "
        "tok%2B123 tok+123 aws%2F456 aws/456 tlspw%3D7 tlspw=7 retryWrites=true"
    )
    redacted = capacity.safe_text(text)
    for secret in (
        "my%20user", "my user", "s3cr%2Bt", "s3cr+t",
        "tok%2B123", "tok+123", "aws%2F456", "aws/456", "tlspw%3D7", "tlspw=7",
    ):
        assert secret not in redacted
    assert "retryWrites=true" in redacted


async def test_capacity_request_stream_flags_short_read_and_retry_after():
    class FakeContent:
        def __init__(self, chunks):
            self._chunks = chunks

        async def iter_chunked(self, _size):
            for chunk in self._chunks:
                yield chunk

    class FakeResponse:
        def __init__(self, status, headers, chunks=()):
            self.status = status
            self.headers = headers
            self.content = FakeContent(chunks)
            self.read_called = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def read(self):
            self.read_called = True
            return b""

    class FakeSession:
        def __init__(self, response):
            self._response = response

        def get(self, _url, headers=None):
            return self._response

    barrier = capacity.asyncio.Event()
    barrier.set()

    short_resp = FakeResponse(206, {}, [b"ab", b"c"])
    status, received, first_byte, _total, error, retry_after = await capacity.request_stream(
        FakeSession(short_resp), "http://example.test/f", "bytes=0-9", barrier, expected_bytes=10
    )
    assert (status, received, error, retry_after) == (206, 3, "ShortRead:3/10", None)
    assert first_byte is not None

    exact_resp = FakeResponse(206, {}, [b"abc"])
    status, received, _first, _total, error, retry_after = await capacity.request_stream(
        FakeSession(exact_resp), "http://example.test/f", "bytes=0-2", barrier, expected_bytes=3
    )
    assert (status, received, error, retry_after) == (206, 3, None, None)

    over_resp = FakeResponse(200, {}, [b"abcdef"])
    status, received, _first, _total, error, retry_after = await capacity.request_stream(
        FakeSession(over_resp), "http://example.test/f", "bytes=0-2", barrier, expected_bytes=3
    )
    assert (status, received, error, retry_after) == (200, 6, "LengthMismatch:6/3", None)

    err_resp = FakeResponse(429, {"Retry-After": "7"})
    status, received, first_byte, _total, error, retry_after = await capacity.request_stream(
        FakeSession(err_resp), "http://example.test/f", "bytes=0-9", barrier, expected_bytes=10
    )
    assert (status, received, first_byte, error, retry_after) == (429, 0, None, None, "7")
    assert err_resp.read_called is True


def test_capacity_flood_log_handler_parses_scientific_notation(monkeypatch):
    metrics = capacity.Metrics()
    monkeypatch.setattr(capacity, "METRICS", metrics)
    handler = capacity._FloodLogHandler()
    handler.emit(logging.LogRecord(
        "pyrogram.session.session", logging.WARNING, __file__, 1,
        '[bot] Waiting for %s seconds before continuing (required by "upload.GetFile")',
        ("1.5e2",), None,
    ))
    handler.emit(logging.LogRecord(
        "pyrogram.session.session", logging.WARNING, __file__, 2,
        '[bot] Waiting for %s seconds before continuing (required by "upload.GetFile")',
        ("2.5e-1",), None,
    ))
    assert metrics.flood_log_waits == 2
    assert metrics.flood_log_seconds == pytest.approx(150.25)


@pytest.mark.parametrize("argv", [
    ["--chunks", "0"],
    ["--warmup-clients", "0"],
    ["--pairs", "bad"],
    ["--pairs", "0:4"],
    ["--pairs", "1:0"],
    ["--pairs", " , "],
    ["--clients", "bad"],
    ["--clients", "0"],
    ["--clients", " , "],
    ["--streams", "bad"],
    ["--streams", "0"],
    ["--streams", " , "],
])
def test_capacity_parse_args_rejects_invalid_values(argv):
    with pytest.raises(SystemExit) as exc_info:
        capacity.parse_args(argv)
    assert exc_info.value.code == 2


def test_capacity_parse_args_attaches_pair_list():
    args_pairs = capacity.parse_args(["--message-id", "1", "--pairs", "1:2, 4:8"])
    assert args_pairs.pair_list == [(1, 2), (4, 8)]

    args_cross = capacity.parse_args(["--message-id", "1", "--clients", "1,2", "--streams", "3,4"])
    assert args_cross.pair_list == [(1, 3), (1, 4), (2, 3), (2, 4)]


def test_capacity_reset_run_resets_peaks_from_active_counts():
    metrics = capacity.Metrics(
        rpc_active=2,
        rpc_peak=9,
        flood_errors=5,
        flood_wait_seconds=12.0,
        flood_log_waits=3,
        flood_log_seconds=6.0,
        ra_held=3,
        ra_held_peak=8,
        ra_waiters=1,
        ra_waiters_peak=7,
        setup_waiters=4,
        setup_waiters_peak=10,
        rss_peak_mb=500.0,
    )
    metrics.status_counts[206] = 2

    metrics.reset_run(123.4)

    assert metrics.rpc_peak == 2
    assert metrics.ra_held_peak == 3
    assert metrics.ra_waiters_peak == 1
    assert metrics.setup_waiters_peak == 4
    assert metrics.flood_errors == 0
    assert metrics.flood_wait_seconds == 0.0
    assert metrics.flood_log_waits == 0
    assert metrics.flood_log_seconds == 0.0
    assert metrics.rss_peak_mb == 123.4
    assert not metrics.status_counts


def test_capacity_print_markdown_includes_diagnostic_columns(capsys):
    row = {
        "clients": 2,
        "streams": 4,
        "ok": 3,
        "statuses": {206: 4},
        "errors": {"ShortRead:3/10": 1},
        "retry_after": {},
        "rss_peak_mb": 100.5,
        "rss_delta_mb": 12.0,
        "getfile_rpc_peak": 5,
        "read_ahead_held_peak": 2,
        "read_ahead_waiters_peak": 1,
        "setup_queue_peak": 1,
        "ttfb_p50_s": 0.1,
        "ttfb_p95_s": 0.2,
        "ttfb_p99_s": 0.3,
        "total_p95_s": 0.4,
        "total_p99_s": 0.5,
        "flood_errors": 2,
        "flood_wait_seconds": 12.5,
        "flood_log_waits": 1,
        "flood_log_seconds": 4.2,
        "slots_left": {"work": 0, "ra": 1},
    }
    meta = {
        "started_at": "2026-01-01T00:00:00Z",
        "python": "3.15.0",
        "wzgram": "1.0",
        "aiohttp": "3.12",
        "message_id": 42,
        "file_size": 1024,
        "chunks_per_stream": 1,
        "clients_available": 2,
    }

    capacity.print_markdown([row], meta)
    out = capsys.readouterr().out
    lines = out.splitlines()
    for column in ("errors", "flood s", "flood log s", "slots left"):
        assert column in lines[3]
    for value in ("ShortRead:3/10:1", "12.5", "4.2", "ra:1"):
        assert value in lines[5]


@pytest.mark.parametrize("limits", ["-1", "abc", " , "])
def test_startup_parse_args_rejects_invalid_limits(limits):
    with pytest.raises(SystemExit) as exc_info:
        startup.parse_args(["--limits", limits])
    assert exc_info.value.code == 2


def test_startup_run_tokens_labels_barrier_and_pipelined_unbounded():
    rows = startup.run_tokens(4, [2, 0], trials=2, seed=1, verify_modes=("overlap",))
    assert [row["label"] for row in rows] == ["barrier", "limit=2", "pipelined/unbounded"]



async def test_cleanup_benchmark_closes_secondary_storage_after_cleanup_timeout(monkeypatch):
    closed = []

    class FakeStorage:
        conn = object()

    primary = SimpleNamespace(is_initialized=False, is_connected=False, storage=None)
    secondary = SimpleNamespace(is_initialized=True, is_connected=True, storage=FakeStorage())

    async def failing_cleanup_clients():
        raise TimeoutError("timed out")

    async def close_storage(client):
        closed.append(client)

    async def noop():
        return None

    rt = SimpleNamespace(
        StreamBot=primary,
        multi_clients={0: primary, 1: secondary},
        cleanup_registry={1: secondary},
        cleanup_clients=failing_cleanup_clients,
        close_client_storage=close_storage,
        drain_background_touch_tasks=noop,
        db=SimpleNamespace(close=noop),
        close_shortener=noop,
    )
    active = SimpleNamespace(orig_get_file=None, orig_read_ahead=None, orig_setup_acquire=None, handler=None)
    monkeypatch.setattr(capacity, "remove_instrumentation", lambda *_args: None)
    await capacity._cleanup_benchmark(rt, None, cast(Any, active))
    assert closed == [secondary, primary]


async def test_amain_prints_results_before_returning_nonzero_on_unreleased_slots(monkeypatch, capsys):
    leaked_row = {
        "clients": 1,
        "streams": 2,
        "ok": 2,
        "statuses": {206: 2},
        "errors": {},
        "retry_after": {},
        "rss_peak_mb": 100.0,
        "rss_delta_mb": 1.0,
        "getfile_rpc_peak": 1,
        "read_ahead_held_peak": 0,
        "read_ahead_waiters_peak": 0,
        "setup_queue_peak": 0,
        "ttfb_p50_s": 0.1,
        "ttfb_p95_s": 0.2,
        "ttfb_p99_s": 0.2,
        "total_p95_s": 0.3,
        "total_p99_s": 0.3,
        "flood_errors": 0,
        "flood_wait_seconds": 0.0,
        "flood_log_waits": 0,
        "flood_log_seconds": 0.0,
        "slots_left": {"work": 1, "ra": 0},
    }
    calls = []

    async def fake_run_scenario(*_args, **_kwargs):
        calls.append(1)
        return leaked_row

    async def fake_noop(*_args, **_kwargs):
        return None

    async def fake_with_flood_retry(call, **_kwargs):
        return await call()

    class FakeSite:
        port = 1

        def __init__(self, _runner, _host, _port):
            pass

        async def start(self):
            return None

    class FakeRunner:
        def __init__(self, _app, **_kwargs):
            pass

        async def setup(self):
            return None

    class FakeApp:
        def add_routes(self, _routes):
            return None

    class FakeReport:
        failures = ()
        warnings = ()

    async def fake_fetch_target(_rt, _message_id):
        return {"token": "1-abcdef12", "file_size": 1024}

    monkeypatch.setattr(capacity, "install_instrumentation", lambda _rt: SimpleNamespace())
    monkeypatch.setattr(capacity, "remove_instrumentation", lambda *_args: None)
    monkeypatch.setattr(capacity, "fetch_target", fake_fetch_target)
    monkeypatch.setattr(capacity, "run_scenario", fake_run_scenario)
    monkeypatch.setattr(capacity, "_cleanup_benchmark", fake_noop)

    rt = SimpleNamespace(
        pyrogram=SimpleNamespace(__version__="3.1.7"),
        aiohttp=SimpleNamespace(__version__="3.14.5"),
        multi_clients={0: object()},
        StreamBot=SimpleNamespace(start=fake_noop),
        with_flood_retry=fake_with_flood_retry,
        preflight=SimpleNamespace(Report=FakeReport),
        initialize_clients=fake_noop,
        CHUNK_SIZE=1024,
        sr=SimpleNamespace(routes=()),
        web=SimpleNamespace(Application=FakeApp, AppRunner=FakeRunner, TCPSite=FakeSite),
        Var=SimpleNamespace(BIN_CHANNEL=-1001, WORKERS=1),
    )
    args = capacity.parse_args(["--message-id", "1", "--pairs", "1:2, 1:4", "--json"])
    rc = await capacity.amain(rt, args)
    out = capsys.readouterr().out
    assert rc == 1
    assert len(calls) == 1
    assert '"work": 1' in out


def test_plan_player_ranges_follows_movi_sizes():
    mib = 1024 * 1024
    assert capacity.plan_player_ranges(100 * mib, 0, 20 * mib, capacity.PLAYER_FIRST_RANGE) == [
        (0, 4 * mib - 1), (4 * mib, 12 * mib - 1), (12 * mib, 20 * mib - 1)]
    assert capacity.plan_player_ranges(10 * mib, 6 * mib, 20 * mib, capacity.PLAYER_RANGE) == [
        (6 * mib, 10 * mib - 1)]
    assert capacity.plan_player_ranges(10 * mib, 10 * mib, mib, capacity.PLAYER_RANGE) == []


def test_seek_offsets_are_aligned_distinct_and_inside_the_file():
    assert capacity.seek_offsets(100, 3, 10) == [20, 50, 70]
    assert capacity.seek_offsets(5, 3, 10) == []
    assert capacity.seek_offsets(100, 0, 10) == []


@pytest.mark.parametrize("argv", [
    ["--player-mib", "0"], ["--seeks", "-1"],
])
def test_capacity_parse_args_rejects_invalid_player_values(argv):
    with pytest.raises(SystemExit) as exc_info:
        capacity.parse_args(["--message-id", "1", *argv])
    assert exc_info.value.code == 2


async def test_player_viewer_follows_movi_ranges_and_caps_in_flight_at_two():
    from aiohttp import web

    size = 40 * 1024 * 1024
    seen: list[tuple[str, str]] = []
    active = 0
    peak = 0

    async def media(request):
        nonlocal active, peak
        if request.method == "HEAD":
            seen.append(("HEAD", ""))
            return web.Response(headers={"Content-Length": str(size)})
        byte_range = request.headers["Range"]
        seen.append(("GET", byte_range))
        start, end = (int(v) for v in byte_range.removeprefix("bytes=").split("-"))
        active += 1
        peak = max(peak, active)
        try:
            response = web.StreamResponse(status=206)
            response.content_length = end - start + 1
            await response.prepare(request)
            block = b"x" * (256 * 1024)
            remaining = end - start + 1
            while remaining:
                piece = block[:min(len(block), remaining)]
                await response.write(piece)
                remaining -= len(piece)
                await capacity.asyncio.sleep(0)
            return response
        finally:
            active -= 1

    app = web.Application()
    app.router.add_route("*", "/media", media)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    barrier = capacity.asyncio.Event()
    barrier.set()
    mib = 1024 * 1024
    try:
        import aiohttp

        async with aiohttp.ClientSession() as session:
            results = await capacity.player_viewer(
                session, f"http://127.0.0.1:{site.port}/media", size, 20 * mib, [32 * mib], barrier)
    finally:
        await runner.cleanup()

    assert [kind for kind, _ in results] == ["head", "start", "cont", "cont", "seek"]
    assert all(outcome[0] in (200, 206) and outcome[4] is None for _, outcome in results)
    assert seen == [
        ("HEAD", ""),
        ("GET", f"bytes=0-{4 * mib - 1}"),
        ("GET", f"bytes={4 * mib}-{12 * mib - 1}"),
        ("GET", f"bytes={12 * mib}-{20 * mib - 1}"),
        ("GET", f"bytes={32 * mib}-{40 * mib - 1}"),
    ]
    assert peak <= 2


async def test_session_invoke_counts_wrapped_get_messages(monkeypatch):
    class GetFile:
        pass

    class GetMessages:
        pass

    class Wrapper:
        def __init__(self, query):
            self.query = query

    async def real_invoke(self, query, *args, **kwargs):
        return "ok"

    rt = SimpleNamespace(raw=SimpleNamespace(functions=SimpleNamespace(
        upload=SimpleNamespace(GetFile=GetFile),
        channels=SimpleNamespace(GetMessages=GetMessages),
        messages=SimpleNamespace(GetMessages=GetMessages),
    )))
    active = SimpleNamespace(runtime=rt, session_invoke=real_invoke)
    monkeypatch.setattr(capacity, "_ACTIVE", active)
    monkeypatch.setattr(capacity, "METRICS", capacity.Metrics())
    assert await capacity._tracked_session_invoke(None, Wrapper(GetMessages())) == "ok"
    assert await capacity._tracked_session_invoke(None, GetMessages()) == "ok"
    assert await capacity._tracked_session_invoke(None, Wrapper(object())) == "ok"
    assert capacity.METRICS.get_messages == 2


def test_persist_secondary_sessions_stores_each_bot_on_disk():
    created = []
    clients = SimpleNamespace(Client=lambda **kwargs: created.append(kwargs))
    capacity.persist_secondary_sessions(clients, "/sessions")
    clients.Client(name="1", bot_token="t", in_memory=True)
    assert created == [
        {"name": "client-1", "bot_token": "t", "in_memory": False, "workdir": "/sessions"}]


@pytest.mark.parametrize("exists", [True, False])
def test_session_dir_is_created_but_an_existing_one_keeps_its_mode(tmp_path, monkeypatch, exists):
    """Regression: --session-dir made an existing directory private."""
    target = tmp_path / "sessions"
    if exists:
        target.mkdir(mode=0o755)
    mode = target.stat().st_mode if exists else None

    def stop():
        target.mkdir(exist_ok=True)
        raise RuntimeError("runtime not needed")

    changed = []
    monkeypatch.setattr(Path, "chmod", lambda self, mode: changed.append(self))
    monkeypatch.setattr(capacity, "_load_runtime", stop)
    monkeypatch.setattr(capacity, "_stop_logger", lambda _module: None)
    assert capacity.main(["--message-id", "1", "--session-dir", str(target)]) == 1
    assert target.is_dir()
    assert changed == []
    if exists:
        assert target.stat().st_mode == mode
    elif os.name != "nt":
        assert target.stat().st_mode & 0o777 == 0o700
