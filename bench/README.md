# Capacity and startup benchmarks

## Live streaming capacity

Run from the repository root with a configured `config.env`:

```bash
python bench/capacity.py --message-id <id from BIN_CHANNEL> --chunks 4 --warmup --warmup-clients 8 \
  --pairs "1:1,1:8,1:16,4:4,4:8,4:16,4:32,8:8,8:16,8:32,8:64"
```

`capacity.py` drives the real aiohttp routes and Telegram clients against one streamable message. It records RSS, `GetFile` RPCs, read-ahead slots/waiters, setup queue, p50/p95/p99 latency, statuses, `Retry-After`, FloodWait counts and leftover slots. Logs and sessions use a temp directory; secrets are redacted.

### Recorded table semantics

The tables below were recorded with an earlier harness. Waiter counts are upper bounds (non-blocking acquires were counted too), errored 2xx responses were counted as `ok`, FloodWait logs missed the session logger, percentile rounding differed only at exact boundaries, and warmup was not capped. Current runs fix these; both sweeps had zero errors and zero FloodWaits.

### Pre-cap sweep

Recorded 2026-12-16 before adding any admission limit: Python 3.15.2, wzgram 3.1.7, aiohttp 3.14.5, message 83833 (104,281,184 bytes), 4 chunks/stream, 8 clients available, 8-client warmup. `status 0` means the client request ended without an HTTP status (60 s client total timeout/disconnect; the JSON `errors` field records the exception class).

| clients | streams | 2xx | statuses | RSS peak MB | RSS +MB | GetFile RPC peak | RA held peak | RA waiters peak | setup queue peak | TTFB p50 s | TTFB p95 s | TTFB p99 s | total p95 s | total p99 s | flood errors | flood log waits |
| ---: | ---: | ---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 1 | 206:1 | 108.0 | 7.6 | 4 | 4 | 1 | 1 | 0.71 | 0.71 | 0.71 | 3.22 | 3.22 | 0 | 0 |
| 1 | 8 | 8 | 206:8 | 116.5 | 11.8 | 18 | 19 | 1 | 8 | 1.20 | 2.01 | 2.01 | 11.75 | 11.75 | 0 | 0 |
| 1 | 16 | 8 | 206:8, 503:8 | 120.3 | 17.6 | 32 | 25 | 1 | 8 | 1.13 | 2.11 | 2.11 | 7.96 | 7.96 | 0 | 0 |
| 4 | 4 | 4 | 206:4 | 122.1 | 17.8 | 16 | 13 | 1 | 4 | 0.79 | 0.84 | 0.84 | 4.54 | 4.54 | 0 | 0 |
| 4 | 8 | 8 | 206:8 | 123.0 | 21.5 | 23 | 16 | 1 | 8 | 2.56 | 2.93 | 2.93 | 11.04 | 11.04 | 0 | 0 |
| 4 | 16 | 16 | 206:16 | 132.3 | 31.3 | 42 | 30 | 1 | 15 | 5.82 | 9.93 | 9.93 | 15.72 | 15.72 | 0 | 0 |
| 4 | 32 | 32 | 206:32 | 149.3 | 42.6 | 95 | 64 | 48 | 31 | 9.78 | 21.11 | 21.16 | 24.98 | 25.47 | 0 | 0 |
| 8 | 8 | 8 | 206:8 | 127.6 | 22.8 | 32 | 25 | 1 | 8 | 6.87 | 7.36 | 7.36 | 36.88 | 36.88 | 0 | 0 |
| 8 | 16 | 16 | 206:16 | 162.4 | 57.7 | 51 | 37 | 1 | 15 | 3.61 | 11.45 | 11.45 | 45.77 | 45.77 | 0 | 0 |
| 8 | 32 | 32 | 206:32 | 180.7 | 75.2 | 96 | 64 | 24 | 32 | 6.16 | 25.07 | 25.79 | 40.93 | 44.87 | 0 | 0 |
| 8 | 64 | 50 | 0:14, 206:50 | 186.7 | 75.6 | 128 | 64 | 143 | 64 | 10.83 | 26.18 | 27.00 | 56.85 | 60.86 | 0 | 0 |

- No FloodWait errors/log waits, even at 128 peak `GetFile` RPCs.
- At 16 streams read-ahead stays below the 64-slot budget (30-37 held, 1 waiter), GetFile peaks at 42-51, RSS rises 31-58 MB, TTFB p95 is 9.93-11.45 s, no timeouts.
- At 32 streams read-ahead saturates at 64 with 24-48 waiters, TTFB p95 is 21.11-25.07 s, total p95 is 24.98-40.93 s.
- At 64 streams waiters reach 143 and 14 requests time out; RSS growth stops near +75 MB.
- Single live run; low-stream totals vary with network (e.g. 8 x 8), while saturation at 32+ streams appears with both 4 and 8 clients.

Decision: default `MAX_CONCURRENT_STREAMS_TOTAL=16`. Overflow returns `429 + Retry-After: 2`; per-client saturation returns `503 + Retry-After: 2`; `0` disables the cap.

### Post-cap verification sweep

Same command and versions on 2026-12-16 after enabling `MAX_CONCURRENT_STREAMS_TOTAL=16` and `MAX_CONCURRENT_CLIENT_STARTUPS=4`. `Retry-After` was captured for every non-2xx response.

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

- Global overflow returns `429 + Retry-After: 2`; per-client saturation returns `503 + Retry-After: 2`.
- With 16 admitted streams: read-ahead peaks at 49 (<64), setup at 16, GetFile RPCs at 64, no timeouts, all slots released, no FloodWait. TTFB p95 at 16 streams is 3.52-12.39 s (single-run network variance).

## Secondary startup simulation

`startup.py` compares all-at-once startup with a bounded connect pipeline (`limit` concurrent starts; verify/publish begin per client). Uses PR-04 latencies (connect 0.20 ±0.03 s, membership 0.12 ±0.02 s, history 0.11 ±0.02 s; membership/history serial), 200 trials, seed 20261216.

`python bench/startup.py --tokens 7,16 --limits 1,2,3,4,7,0`

### tokens = 7

| scenario | first secondary ready p95 s | all clients ready p95 s | peak concurrent starts | peak concurrent verifications |
| :--- | ---: | ---: | ---: | ---: |
| main (current) | 0.490 | 0.490 | 7 | 7 |
| candidate limit=1 | 0.470 | 1.712 | 1 | 2 |
| candidate limit=2 | 0.447 | 1.070 | 2 | 4 |
| candidate limit=3 | 0.437 | 0.859 | 3 | 6 |
| candidate limit=4 | 0.430 | 0.680 | 4 | 7 |
| candidate limit=unbounded | 0.419 | 0.481 | 7 | 7 |

### tokens = 16

| scenario | first secondary ready p95 s | all clients ready p95 s | peak concurrent starts | peak concurrent verifications |
| :--- | ---: | ---: | ---: | ---: |
| main (current) | 0.494 | 0.494 | 16 | 16 |
| candidate limit=1 | 0.465 | 3.537 | 1 | 2 |
| candidate limit=2 | 0.449 | 1.922 | 2 | 4 |
| candidate limit=3 | 0.436 | 1.450 | 3 | 6 |
| candidate limit=4 | 0.427 | 1.119 | 4 | 8 |
| candidate limit=7 | 0.416 | 0.856 | 7 | 14 |
| candidate limit=unbounded | 0.404 | 0.487 | 16 | 16 |

Decision: default `MAX_CONCURRENT_CLIENT_STARTUPS=4`. First-secondary p95 improves from 0.490/0.494 s to 0.430/0.427 s; all-ready p95 rises to 0.680/1.119 s. `0` disables the bound.

## wzgram rate limits

The live sweep produced zero FloodWait errors and zero flood log waits, so there is no measured reason to enable wzgram's client-side `rate_limits`; leave it unset (`None`). Re-evaluate only if FloodWait measurements appear, with benchmarked category settings.

## Live verification and tuning (2026-12-17)

Two VPS runs with 8 real clients against message 83833 (104,281,184 bytes), Python 3.15.3 / 3.15.0rc3, wzgram 3.1.7, aiohttp 3.14.5.

- **End-to-end PR vs main:** identical canonical/short downloads, Range, HEAD, ETag/304, preview, 404 and 416. 20×4 MiB burst: PR `206:16, 429:4` with `Retry-After: 2`, main `206:20`. First secondary ready 7.20 s vs 9.10 s; all clients 11.61 s vs 9.10 s.
- **Single token:** 16 MiB in 0.48 s (~33 MiB/s burst), 32 MiB in 1.56 s (~20.5 MiB/s avg, marginal ≈15 MiB/s); 48 MiB hit a 2 s FloodWait. Sustained ceiling ≈15 MiB/s per token.
- **Token scaling (16 MiB streams):** 4 tokens ~62.8 MiB/s (~15.7 MiB/s each). With RA 64, 6/8 tokens fell to ~60.9/53.2 MiB/s with 57/94 waiters.
- **Read-ahead:** short 4-chunk requests use ~3 slots/stream; long streams ~15 (5 sessions × 3 workers). 8 long streams held ~121 slots: RA 64 → 97 waiters, RA 96 → 69, RA 128+ → 0.
- **Cap sweep (8 clients, 64 offered, 4 chunks, RA 64):** cap 16/20/24 gave ~65/65/70 MiB/s with 0 waiters; cap 32/48/0 gave ~70/66/59 MiB/s with 40/102/135 waiters.
- **Long streams:** 16+ concurrent long streams on the WARP test path saw temporary FloodWait/`ClientPayloadError`; cap 8 stayed clean (not a Telegram per-IP limit).

Decision: defaults now auto-scale with configured token count `N`: `MAX_CONCURRENT_STREAMS_TOTAL=max(16, N)` and `WZGRAM_MAX_READ_AHEAD=max(64, 16 × N)`. This keeps the measured `16`/`64` floor for small deployments and uses all tokens above 16; numeric config values still override, and `MAX_CONCURRENT_STREAMS_TOTAL=0` disables the cap.
