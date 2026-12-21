# Capacity and startup benchmarks

## Live streaming capacity

Run from the repository root with a configured `config.env`:

```bash
python bench/capacity.py --message-id <id from BIN_CHANNEL> --chunks 4 --warmup --warmup-clients 8 \
  --pairs "1:1,1:8,1:16,4:4,4:8,4:16,4:32,8:8,8:16,8:32,8:64"
```

`capacity.py` drives the real aiohttp routes (`/<hash><id>/bench`) and Telegram clients against one streamable message with `sock_read=30` (total `60s`). It records RSS, `GetFile` RPCs, read-ahead slots/waiters, setup queue, p50/p95/p99 latency, statuses, errors, `Retry-After`, FloodWait counts/seconds and leftover slots. Logs and sessions use a temp directory; secrets are redacted.

Current defaults: `MAX_CONCURRENT_STREAMS_TOTAL=max(16, N)`, `WZGRAM_MAX_READ_AHEAD=max(64, 16 × N)`, `MAX_CONCURRENT_CLIENT_STARTUPS=4`. `MAX_CONCURRENT_STREAMS_TOTAL=0` disables the global cap; wzgram `rate_limits` stays unset (`None`). Overflow returns `429 + Retry-After: 2`; per-client saturation (8 streams) returns `503 + Retry-After: 2`.

Each run logs every bot in again. Pass `--session-dir <private dir>` to keep the sessions and skip that on later runs; the directory then holds credentials, so keep it private and use it from one process at a time.

### Capacity at the 16-stream floor

Python 3.15.2, wzgram 3.1.7, aiohttp 3.14.5, message 83833 (104,281,184 bytes), 4 chunks/stream, 8 clients available, 8-client warmup. `status 0` means the client request ended without an HTTP status (60 s timeout/disconnect).

| clients | streams | 2xx | statuses | Retry-After | RSS peak MB | RSS +MB | GetFile RPC peak | RA held peak | RA waiters peak | setup queue peak | TTFB p50 s | TTFB p95 s | TTFB p99 s | total p95 s | total p99 s | flood errors | flood log waits |
| ---: | ---: | ---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 1 | 206:1 | - | 114.6 | 7.5 | 4 | 4 | 1 | 1 | 0.72 | 0.72 | 0.72 | 0.89 | 0.89 | 0 | 0 |
| 1 | 8 | 8 | 206:8 | - | 118.3 | 8.1 | 15 | 16 | 1 | 8 | 1.13 | 4.00 | 4.00 | 10.83 | 10.83 | 0 | 0 |
| 1 | 16 | 8 | 206:8, 503:8 | 503:2 | 114.8 | 11.2 | 32 | 25 | 1 | 8 | 0.92 | 2.31 | 2.31 | 5.03 | 5.03 | 0 | 0 |
| 4 | 4 | 4 | 206:4 | - | 121.6 | 17.7 | 16 | 13 | 1 | 4 | 1.84 | 2.42 | 2.42 | 2.92 | 2.92 | 0 | 0 |
| 4 | 8 | 8 | 206:8 | - | 133.5 | 18.6 | 23 | 16 | 1 | 8 | 2.67 | 3.69 | 3.69 | 6.92 | 6.92 | 0 | 0 |
| 4 | 16 | 16 | 206:16 | - | 132.4 | 21.6 | 40 | 28 | 1 | 13 | 3.98 | 9.04 | 9.04 | 18.72 | 18.72 | 0 | 0 |
| 4 | 32 | 16 | 206:16, 429:16 | 429:2 | 139.7 | 30.1 | 64 | 49 | 1 | 16 | 6.05 | 12.39 | 12.39 | 12.39 | 12.39 | 0 | 0 |
| 8 | 8 | 8 | 206:8 | - | 142.7 | 40.3 | 32 | 25 | 1 | 8 | 1.69 | 2.18 | 2.18 | 4.74 | 4.74 | 0 | 0 |
| 8 | 16 | 16 | 206:16 | - | 152.2 | 44.7 | 52 | 37 | 1 | 16 | 2.43 | 3.52 | 3.52 | 8.24 | 8.24 | 0 | 0 |
| 8 | 32 | 16 | 206:16, 429:16 | 429:2 | 157.8 | 55.1 | 64 | 49 | 1 | 16 | 3.22 | 4.53 | 4.53 | 7.94 | 7.94 | 0 | 0 |
| 8 | 64 | 16 | 206:16, 429:48 | 429:2 | 156.1 | 54.9 | 64 | 49 | 1 | 16 | 3.88 | 5.94 | 5.94 | 13.31 | 13.31 | 0 | 0 |

With 16 admitted streams: read-ahead peaks at 49 (<64), setup at 16, GetFile RPCs at 64, no timeouts, all slots released, no FloodWait. `RA waiters peak` shows 1 because the sample-point check runs before acquiring an uncontested lock under `asyncio.Semaphore` race windows; actual throughput stayed unblocked. TTFB p95 at 16 streams is 3.52-12.39 s (single-run network variance).

### Player pattern

`--player` replays movi-player 0.4.1's request pattern per viewer: `HEAD`, a 4 MiB range, then 8 MiB ranges with the next one requested halfway through the current one (two in flight at most), and `--seeks` restarts at evenly spaced offsets. In `--pairs`, the second number counts viewers. Each run drops message caches and idle media sessions first, so it measures a cold start; `--affinity both` (default) runs affinity off, then on.

```bash
python bench/capacity.py --message-id <id> --player --player-mib 32 --seeks 3 --pairs "4:1,8:1,8:4"
```

It reports start, seek, and continuation TTFB, `GetMessages` RPCs, and the number of clients used.

## Secondary startup simulation

`startup.py` simulates unbounded all-at-once startup vs bounded connect pipelines (`limit` concurrent starts; verify/publish begin per client). Latencies: connect 0.20 ±0.03 s, membership 0.12 ±0.02 s, history 0.11 ±0.02 s, 200 trials, seed 20261216. `--verify serial|overlap|both` (default `both`): `serial` = member + history, `overlap` = max(member, history).

```bash
python bench/startup.py --tokens 7,16 --limits 4
```

Current default `MAX_CONCURRENT_CLIENT_STARTUPS=4` (`0` disables the bound):

| tokens | verify | first secondary ready p95 s | all clients ready p95 s | peak concurrent starts | peak concurrent verifications |
| ---: | :--- | ---: | ---: | ---: | ---: |
| 7 | serial | 0.430 | 0.687 | 4 | 7 |
| 7 | overlap | 0.323 | 0.572 | 4 | 4 |
| 16 | serial | 0.428 | 1.115 | 4 | 8 |
| 16 | overlap | 0.322 | 0.994 | 4 | 4 |

Overlap cuts first-secondary-ready p95 ~25% in this model.

## Tuning measurements

8 real clients against message 83833 (104,281,184 bytes), Python 3.15.x, wzgram 3.1.7, aiohttp 3.14.5:

- Sustained throughput is ~15 MiB/s per token; 32 MiB took 1.56 s (~20.5 MiB/s average).
- Short 4-chunk streams use ~3 read-ahead slots; long streams use ~15 (5 sessions × 3 workers). 8 long streams held ~121 slots: RA 64 → 97 waiters, RA 96 → 69, RA 128+ → 0.
- At 8 clients, 64 offered streams, 4 chunks, RA 64: cap 16/20/24 gave ~65/65/70 MiB/s with 0 waiters; cap 32/48/0 gave ~70/66/59 MiB/s with 40/102/135 waiters.
- 16+ concurrent long streams saw temporary FloodWait/`ClientPayloadError`; cap 8 stayed clean (not a Telegram per-IP limit).
- Short 4-chunk sweeps produced zero FloodWait errors and zero flood log waits, whereas 16+ concurrent long streams saw temporary FloodWait/`ClientPayloadError` (not a Telegram per-IP limit); wzgram client-side `rate_limits` stays unset (`None`).

Defaults scale with configured token count `N`: `MAX_CONCURRENT_STREAMS_TOTAL=max(16, N)` and `WZGRAM_MAX_READ_AHEAD=max(64, 16 × N)`, keeping the measured `16`/`64` floor for small deployments and using all tokens above 16.
