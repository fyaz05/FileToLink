"""Benchmark helpers and lazy-startup checks."""

import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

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
