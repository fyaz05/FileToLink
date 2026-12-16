"""Live streaming capacity benchmark.

Drives the real aiohttp routes with real Telegram clients and records peak RSS,
in-flight upload.GetFile RPCs, read-ahead occupancy, queue depth and latency.
Run from the repository root with a configured config.env:

    python bench/capacity.py --message-id <id from BIN_CHANNEL>
"""

import argparse
import asyncio
import contextlib
import importlib
import io
import json
import logging
import os
import re
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
import psutil

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Keep sessions and logs out of the checkout before Thunder imports them.
_BENCH_STATE = Path(tempfile.mkdtemp(prefix="thunder_capacity_"))
os.environ.setdefault("LOG_DIR", str(_BENCH_STATE / "logs"))
os.environ.setdefault("SESSION_DIR", str(_BENCH_STATE / "sessions"))


def _new_loop() -> asyncio.AbstractEventLoop:
    for name in ("uvloop", "winloop"):
        try:
            backend = importlib.import_module(name)
        except (ImportError, OSError, RuntimeError):
            continue
        return backend.new_event_loop()
    return asyncio.new_event_loop()


LOOP = _new_loop()
asyncio.set_event_loop(LOOP)

import pyrogram  # noqa: E402
from aiohttp import web  # noqa: E402
from pyrogram import (  # noqa: E402
    client as pg_client,
    raw,
)
from pyrogram.errors import FloodPremiumWait, FloodWait  # noqa: E402
from pyrogram.session.session import Session  # noqa: E402

from Thunder.bot import StreamBot, multi_clients, work_loads  # noqa: E402
from Thunder.bot.clients import cleanup_clients, initialize_clients  # noqa: E402
from Thunder.server import stream_routes as sr  # noqa: E402
from Thunder.utils import preflight  # noqa: E402
from Thunder.utils.custom_dl import CHUNK_SIZE, ByteStreamer  # noqa: E402
from Thunder.utils.flood_wait import with_flood_retry  # noqa: E402

_SECRET_ENV_KEYS = {
    "API_HASH", "BOT_TOKEN", "DATABASE_URL", "CONFIG_ENV_B64", "URL_SHORTENER_API_KEY",
}


def _secret_values() -> list[str]:
    secrets = []
    for key, value in os.environ.items():
        if key in _SECRET_ENV_KEYS or key.startswith("MULTI_TOKEN"):
            value = value.strip()
            if len(value) >= 4:
                secrets.append(value)
    return sorted(set(secrets), key=len, reverse=True)


def safe_text(text: str) -> str:
    for secret in _secret_values():
        text = text.replace(secret, "***")
    return text


@dataclass
class Metrics:
    rpc_active: int = 0
    rpc_peak: int = 0
    flood_errors: int = 0
    flood_wait_seconds: float = 0.0
    flood_log_waits: int = 0
    flood_log_seconds: float = 0.0
    ra_held: int = 0
    ra_held_peak: int = 0
    ra_waiters: int = 0
    ra_waiters_peak: int = 0
    setup_waiters: int = 0
    setup_waiters_peak: int = 0
    rss_baseline_mb: float = 0.0
    rss_peak_mb: float = 0.0
    status_counts: Counter[int] = field(default_factory=Counter)

    def reset_run(self, baseline_mb: float) -> None:
        self.rpc_peak = 0
        self.flood_errors = 0
        self.flood_wait_seconds = 0.0
        self.flood_log_waits = 0
        self.flood_log_seconds = 0.0
        self.ra_held_peak = self.ra_held
        self.ra_waiters_peak = 0
        self.setup_waiters_peak = 0
        self.rss_baseline_mb = baseline_mb
        self.rss_peak_mb = baseline_mb
        self.status_counts = Counter()


METRICS = Metrics()
_ORIG_READ_AHEAD_ACQUIRE = pg_client.ReadAhead.acquire
_ORIG_READ_AHEAD_RELEASE = pg_client.ReadAhead.release
_ORIG_SESSION_INVOKE = Session.invoke
_ORIG_STREAM_FILE = ByteStreamer.stream_file


async def _tracked_read_ahead_acquire(self):
    METRICS.ra_waiters += 1
    METRICS.ra_waiters_peak = max(METRICS.ra_waiters_peak, METRICS.ra_waiters)
    try:
        await _ORIG_READ_AHEAD_ACQUIRE(self)
    finally:
        METRICS.ra_waiters -= 1
    METRICS.ra_held += 1
    METRICS.ra_held_peak = max(METRICS.ra_held_peak, METRICS.ra_held)


def _tracked_read_ahead_release(self):
    before = self._held
    _ORIG_READ_AHEAD_RELEASE(self)
    if before and self._held < before:
        METRICS.ra_held -= 1


async def _tracked_session_invoke(self, query, *args, **kwargs):
    if not isinstance(query, raw.functions.upload.GetFile):
        return await _ORIG_SESSION_INVOKE(self, query, *args, **kwargs)
    METRICS.rpc_active += 1
    METRICS.rpc_peak = max(METRICS.rpc_peak, METRICS.rpc_active)
    try:
        return await _ORIG_SESSION_INVOKE(self, query, *args, **kwargs)
    except (FloodWait, FloodPremiumWait) as exc:
        METRICS.flood_errors += 1
        try:
            METRICS.flood_wait_seconds += float(getattr(exc, "value", 0) or 0)
        except (TypeError, ValueError):
            pass
        raise
    finally:
        METRICS.rpc_active -= 1


class _TrackedStream:
    """Counts a stream in the setup queue until its first chunk or close."""

    __slots__ = ("_inner", "_setup_open")

    def __init__(self, inner):
        self._inner = inner
        self._setup_open = True
        METRICS.setup_waiters += 1
        METRICS.setup_waiters_peak = max(METRICS.setup_waiters_peak, METRICS.setup_waiters)

    def _leave_setup(self) -> None:
        if self._setup_open:
            self._setup_open = False
            METRICS.setup_waiters -= 1

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            chunk = await self._inner.__anext__()
        except BaseException:
            self._leave_setup()
            raise
        self._leave_setup()
        return chunk

    async def aclose(self) -> None:
        self._leave_setup()
        aclose = getattr(self._inner, "aclose", None)
        if aclose is not None:
            await aclose()


def _tracked_stream_file(self, media_ref, offset=0, limit=0, budget=None,
                         max_flood_wait=None, deadline=None):
    return _TrackedStream(_ORIG_STREAM_FILE(
        self, media_ref, offset=offset, limit=limit, budget=budget,
        max_flood_wait=max_flood_wait, deadline=deadline,
    ))


class _FloodLogHandler(logging.Handler):
    _wait = re.compile(r"waiting for\s+([0-9.]+)\s+seconds", re.IGNORECASE)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except (IndexError, KeyError, TypeError, ValueError):
            return
        lowered = message.lower()
        if "upload.getfile" not in lowered or "waiting for" not in lowered:
            return
        METRICS.flood_log_waits += 1
        match = self._wait.search(message)
        if match:
            try:
                METRICS.flood_log_seconds += float(match.group(1))
            except ValueError:
                pass


def install_instrumentation() -> logging.Handler:
    pg_client.ReadAhead.acquire = _tracked_read_ahead_acquire
    pg_client.ReadAhead.release = _tracked_read_ahead_release
    Session.invoke = _tracked_session_invoke
    ByteStreamer.stream_file = _tracked_stream_file
    handler = _FloodLogHandler()
    logging.getLogger(pg_client.Client.get_file.__module__).addHandler(handler)
    return handler


def remove_instrumentation(handler: logging.Handler) -> None:
    pg_client.ReadAhead.acquire = _ORIG_READ_AHEAD_ACQUIRE
    pg_client.ReadAhead.release = _ORIG_READ_AHEAD_RELEASE
    Session.invoke = _ORIG_SESSION_INVOKE
    ByteStreamer.stream_file = _ORIG_STREAM_FILE
    logging.getLogger(pg_client.Client.get_file.__module__).removeHandler(handler)


async def sample_memory(stop: asyncio.Event) -> None:
    process = psutil.Process()
    while not stop.is_set():
        rss = process.memory_info().rss / (1024 * 1024)
        METRICS.rss_peak_mb = max(METRICS.rss_peak_mb, rss)
        try:
            await asyncio.wait_for(stop.wait(), timeout=0.05)
        except TimeoutError:
            pass


async def wait_for_slots_released(wait_limit: float = 5.0) -> dict[str, int]:
    deadline = time.monotonic() + wait_limit
    while time.monotonic() < deadline:
        if (sum(work_loads.values()) == 0 and METRICS.ra_held == 0
                and METRICS.rpc_active == 0 and METRICS.setup_waiters == 0):
            break
        await asyncio.sleep(0.02)
    return {
        "work": sum(work_loads.values()),
        "ra": METRICS.ra_held,
        "rpc": METRICS.rpc_active,
        "setup": METRICS.setup_waiters,
    }


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, int(len(ordered) * pct / 100 + 0.999999999) - 1)
    return ordered[min(rank, len(ordered) - 1)]


async def fetch_target(message_id: int) -> dict[str, Any]:
    streamer = sr.get_streamer(0)
    message = await streamer.get_message(message_id)
    info = streamer.get_file_info_sync(message)
    unique_id = info.get("unique_id")
    if not unique_id:
        raise RuntimeError(f"Message {message_id} has no unique ID")
    return {
        "secure_hash": str(unique_id)[:6],
        "file_size": int(info.get("file_size") or 0),
    }


async def request_stream(session, url: str, byte_range: str, start_barrier: asyncio.Event):
    await start_barrier.wait()
    started = time.monotonic()
    status = 0
    received = 0
    first_byte_at: float | None = None
    try:
        async with session.get(url, headers={"Range": byte_range}) as response:
            status = response.status
            if status not in (200, 206):
                retry_after = response.headers.get("Retry-After")
                await response.read()
                return status, 0, None, time.monotonic() - started, None, retry_after
            async for chunk in response.content.iter_chunked(65536):
                if chunk:
                    if first_byte_at is None:
                        first_byte_at = time.monotonic() - started
                    received += len(chunk)
            total = time.monotonic() - started
            return status, received, first_byte_at, total, None, None
    except Exception as exc:
        return status, received, first_byte_at, time.monotonic() - started, type(exc).__name__, None


async def run_scenario(base_url: str, message_id: int, target: dict[str, Any],
                       active_ids: list[int], streams: int,
                       chunks: int) -> dict[str, Any]:
    work_loads.clear()
    for client_id in active_ids:
        work_loads[client_id] = 0
    sr._last_selected_client_id = None

    total_chunks = max(1, (target["file_size"] + CHUNK_SIZE - 1) // CHUNK_SIZE)
    chunks = max(1, min(chunks, total_chunks))
    max_start = max(0, total_chunks - chunks)
    url = f"{base_url}/{target['secure_hash']}{message_id}/bench"

    process = psutil.Process()
    baseline_mb = process.memory_info().rss / (1024 * 1024)
    METRICS.reset_run(baseline_mb)
    stop_sampler = asyncio.Event()
    sampler = asyncio.create_task(sample_memory(stop_sampler), name="bench_memory_sampler")
    barrier = asyncio.Event()
    connector = aiohttp.TCPConnector(limit=0)
    timeout = aiohttp.ClientTimeout(total=60, sock_read=30)
    try:
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            tasks = []
            for index in range(streams):
                start_chunk = (index * chunks) % (max_start + 1) if max_start else 0
                start = start_chunk * CHUNK_SIZE
                end = min(target["file_size"] - 1, start + chunks * CHUNK_SIZE - 1)
                byte_range = f"bytes={start}-{end}"
                tasks.append(asyncio.create_task(
                    request_stream(session, url, byte_range, barrier),
                    name=f"bench_stream_{index}",
                ))
            barrier.set()
            outcomes = await asyncio.gather(*tasks)
    finally:
        stop_sampler.set()
        await sampler

    ttfb: list[float] = []
    total: list[float] = []
    statuses: Counter[int] = Counter()
    errors: Counter[str] = Counter()
    retry_after: dict[int, set[str]] = {}
    bytes_received = 0
    for status, received, first_byte, elapsed, error, retry_after_value in outcomes:
        statuses[status] += 1
        bytes_received += received
        if error:
            errors[error] += 1
        if retry_after_value:
            retry_after.setdefault(status, set()).add(retry_after_value)
        if status in (200, 206):
            ttfb.append(first_byte if first_byte is not None else elapsed)
            total.append(elapsed)
    METRICS.status_counts.update(statuses)
    leftovers = await wait_for_slots_released()
    if any(leftovers.values()):
        print(f"warning: slots not released after scenario: {leftovers}", file=sys.stderr)

    result: dict[str, Any] = {
        "clients": len(active_ids),
        "streams": streams,
        "chunks_per_stream": chunks,
        "statuses": dict(sorted(statuses.items())),
        "retry_after": {str(status): sorted(values) for status, values in sorted(retry_after.items())},
        "errors": dict(errors),
        "ok": sum(1 for status in statuses.elements() if status in (200, 206)),
        "bytes": bytes_received,
        "rss_baseline_mb": round(baseline_mb, 1),
        "rss_peak_mb": round(METRICS.rss_peak_mb, 1),
        "rss_delta_mb": round(max(0.0, METRICS.rss_peak_mb - baseline_mb), 1),
        "getfile_rpc_peak": METRICS.rpc_peak,
        "read_ahead_held_peak": METRICS.ra_held_peak,
        "read_ahead_waiters_peak": METRICS.ra_waiters_peak,
        "setup_queue_peak": METRICS.setup_waiters_peak,
        "ttfb_p50_s": percentile(ttfb, 50),
        "ttfb_p95_s": percentile(ttfb, 95),
        "ttfb_p99_s": percentile(ttfb, 99),
        "total_p50_s": percentile(total, 50),
        "total_p95_s": percentile(total, 95),
        "total_p99_s": percentile(total, 99),
        "flood_errors": METRICS.flood_errors,
        "flood_wait_seconds": round(METRICS.flood_wait_seconds, 1),
        "flood_log_waits": METRICS.flood_log_waits,
        "flood_log_seconds": round(METRICS.flood_log_seconds, 1),
        "slots_left": leftovers,
    }
    return result


def format_seconds(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def format_statuses(statuses: dict[int, int]) -> str:
    return ", ".join(f"{status}:{count}" for status, count in sorted(statuses.items())) or "-"


def format_retry_after(retry_after: dict[str, list[str]]) -> str:
    return ", ".join(
        f"{status}:{'/'.join(values)}" for status, values in retry_after.items()
    ) or "-"


def print_markdown(results: list[dict[str, Any]], meta: dict[str, Any]) -> None:
    print(f"# capacity benchmark — {meta['started_at']}")
    print(f"python {meta['python']}, wzgram {meta['wzgram']}, aiohttp {meta['aiohttp']}, "
          f"message {meta['message_id']} ({meta['file_size']} bytes), "
          f"{meta['chunks_per_stream']} chunk(s)/stream, clients available {meta['clients_available']}")
    print()
    print("| clients | streams | 2xx | statuses | Retry-After | RSS peak MB | RSS +MB | GetFile RPC peak | "
          "RA held peak | RA waiters peak | setup queue peak | TTFB p50 s | TTFB p95 s | "
          "TTFB p99 s | total p95 s | total p99 s | flood errors | flood log waits |")
    print("| ---: | ---: | ---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | "
          "---: | ---: | ---: | ---: | ---: |")
    for row in results:
        print(
            f"| {row['clients']} | {row['streams']} | {row['ok']} | "
            f"{format_statuses(row['statuses'])} | "
            f"{format_retry_after(row.get('retry_after', {}))} | {row['rss_peak_mb']:.1f} | "
            f"{row['rss_delta_mb']:.1f} | {row['getfile_rpc_peak']} | "
            f"{row['read_ahead_held_peak']} | {row['read_ahead_waiters_peak']} | "
            f"{row['setup_queue_peak']} | {format_seconds(row['ttfb_p50_s'])} | "
            f"{format_seconds(row['ttfb_p95_s'])} | {format_seconds(row['ttfb_p99_s'])} | "
            f"{format_seconds(row['total_p95_s'])} | {format_seconds(row['total_p99_s'])} | "
            f"{row['flood_errors']} | {row['flood_log_waits']} |"
        )


def parse_pairs(pairs_text: str) -> list[tuple[int, int]]:
    pairs = []
    for item in pairs_text.split(","):
        item = item.strip()
        if not item:
            continue
        left, _, right = item.partition(":")
        pairs.append((int(left), int(right)))
    return pairs


async def amain(args: argparse.Namespace) -> int:
    handler = install_instrumentation()
    started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    metadata: dict[str, Any] = {
        "started_at": started_at,
        "python": sys.version.split()[0],
        "wzgram": getattr(pyrogram, "__version__", "unknown"),
        "aiohttp": aiohttp.__version__,
        "message_id": args.message_id,
        "chunks_per_stream": args.chunks,
    }
    results: list[dict[str, Any]] = []
    runner = None
    try:
        startup_stdout = io.StringIO()
        with contextlib.redirect_stdout(startup_stdout):
            await with_flood_retry(lambda: StreamBot.start())
            report = preflight.Report()
            await initialize_clients(report)
        print(f"started clients: {len(multi_clients)} "
              f"(failures={len(report.failures)}, warnings={len(report.warnings)})")
        if report.failures:
            for _status, text in report.failures:
                print(f"startup failure: {safe_text(text.splitlines()[0])}")
        available_ids = sorted(multi_clients)
        metadata["clients_available"] = len(available_ids)
        if not available_ids or 0 not in multi_clients:
            print("no usable clients", file=sys.stderr)
            return 1

        target = await fetch_target(args.message_id)
        metadata["file_size"] = target["file_size"]
        if not target["secure_hash"] or target["file_size"] <= 0:
            print("message has no streamable media", file=sys.stderr)
            return 1

        app = web.Application()
        app.add_routes(sr.routes)
        runner = web.AppRunner(app, handler_cancellation=True, shutdown_timeout=5)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        base_url = f"http://127.0.0.1:{site.port}"

        if args.pairs:
            pairs = parse_pairs(args.pairs)
        else:
            client_counts = [int(v) for v in args.clients.split(",") if v.strip()]
            stream_counts = [int(v) for v in args.streams.split(",") if v.strip()]
            pairs = [(c, s) for c in client_counts for s in stream_counts]

        if args.warmup:
            warm_ids = available_ids[:max(1, min(len(available_ids), args.warmup_clients))]
            await run_scenario(base_url, args.message_id, target, warm_ids,
                               len(warm_ids), args.chunks)
            print(f"warmup: {len(warm_ids)} client(s), statuses {format_statuses(dict(METRICS.status_counts))}")

        for client_count, streams in pairs:
            if client_count > len(available_ids):
                print(f"skip {client_count} clients: only {len(available_ids)} available")
                continue
            active_ids = available_ids[:client_count]
            row = await run_scenario(base_url, args.message_id, target, active_ids,
                                     streams, args.chunks)
            results.append(row)
            print(f"done clients={client_count} streams={streams} "
                  f"statuses={format_statuses(row['statuses'])} "
                  f"ttfb_p95={format_seconds(row['ttfb_p95_s'])}s", flush=True)

        metadata["results"] = results
        if args.json:
            print(json.dumps(metadata, indent=2, sort_keys=True))
        else:
            print()
            print_markdown(results, metadata)
        return 0
    except Exception as exc:
        print(f"benchmark failed: {type(exc).__name__}: {safe_text(str(exc))}", file=sys.stderr)
        return 1
    finally:
        if runner is not None:
            with contextlib.suppress(Exception):
                await runner.cleanup()
        cleanup_stdout = io.StringIO()
        with contextlib.redirect_stdout(cleanup_stdout), contextlib.suppress(Exception):
            await cleanup_clients()
        if getattr(StreamBot, "is_initialized", False) or getattr(StreamBot, "is_connected", False):
            with contextlib.suppress(Exception):
                await with_flood_retry(lambda: StreamBot.stop())
        remove_instrumentation(handler)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--message-id", type=int,
                        default=int(os.getenv("BENCH_MESSAGE_ID", "0") or 0),
                        help="streamable media message ID in BIN_CHANNEL")
    parser.add_argument("--clients", default="1,4,8", help="comma-separated client counts")
    parser.add_argument("--streams", default="1,8,16,32",
                        help="comma-separated concurrent stream counts")
    parser.add_argument("--pairs", default="",
                        help="comma-separated clients:streams pairs instead of a cross product")
    parser.add_argument("--chunks", type=int, default=4,
                        help="1 MiB chunks to request per stream")
    parser.add_argument("--warmup", action="store_true", default=False,
                        help="run one throwaway round before measuring")
    parser.add_argument("--warmup-clients", type=int, default=8)
    parser.add_argument("--json", action="store_true", help="emit JSON instead of Markdown")
    return parser.parse_args(argv)


if __name__ == "__main__":
    arguments = parse_args()
    if arguments.message_id <= 0:
        print("pass --message-id or set BENCH_MESSAGE_ID", file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(LOOP.run_until_complete(amain(arguments)))
