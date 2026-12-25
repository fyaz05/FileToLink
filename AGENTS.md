# AGENTS.md — Thunder File-to-Link Bot

Telegram file-to-link bot using Python 3.15, wzgram, aiohttp, and MongoDB.

## Run

```bash
python -m Thunder
python -m Thunder --check
bash thunder.sh
python3 update.py
```

Add `--verbose` to either Python command for full check output. Logs go to `Thunder/logs/bot.txt` (`$TMPDIR/thunder/logs/bot.txt` fallback); `/status` serves cached startup counts and monotonic uptime (`server.status` is `ready` or `degraded`; `configuration` exposes `passed`, `warnings`, `failures`, `indexes_ok`, `ready`, `degraded`).

`update.py` exit codes: `0` updated/skipped; `1` safe abort (dependencies untouched); `2` install/validation failed after an installer ran; `3` another updater holds the lock. `thunder.sh` passes `--if-changed`, which skips a commit that is already verified; a manual run always reinstalls and rechecks. `thunder.sh` refuses to start on `2`/`3`.

## Structure

```text
Thunder/
├── __main__.py        # entry point and service lifecycle
├── vars.py            # config; raises one ConfigError
├── bot/               # StreamBot, multi_clients, plugins/
├── server/            # aiohttp routes
├── utils/             # helpers
└── template/          # player page and assets
```

Plugins: `admin.py`, `common.py`, `stream.py`, `callbacks.py`.

## Startup validation

1. `utils/config_values.py` records every parse problem; `vars.py` raises one `ConfigError`.
2. `utils/preflight.py` checks Telegram bot token, channel rights, DB connection/writes, owner, force channel, and shortener (definite failures stop startup; transient failures warn). `$PORT` binds before secondary clients start in a background task, then checks the public URL.
3. `utils/channel_watch.py` reports access transitions every `CHANNEL_WATCH_INTERVAL` seconds (`0` disables).

`utils/public_host.py` resolves `FQDN` or platform variables and flags missing-host/port drift. Independent checks run concurrently (`gather(..., return_exceptions=True)`); only the channel check waits for a stored message ID. `/doctor` reruns stage 2, public URL, and secondary checks; `--check` skips public URL. Any preflight WARN or failed index build degrades `/status` (`ready: false`) even while serving.

## Gotchas

- Create `LOOP` before importing `Thunder.bot`; wzgram binds clients at creation.
- Load plugins before `StreamBot.start()`; updates received without handlers are dropped.
- `/restart` requests a normal shutdown (`utils/restart.py`); `__main__` replaces the process afterwards.
- Keep `SLEEP_THRESHOLD` well below `DEFAULT_MAX_FLOOD_WAIT_SECONDS`; wzgram sleeps out shorter waits before `with_flood_retry()` can refuse them.
- Clean up sessions (`close_client_storage`) on failed/cancelled starts; `load_session()`/`connect()` can leave `SQLiteStorage`'s thread open.
- Never raise wzgram log levels to quiet them: `custom_dl.py` reads its flood warnings as they are logged. Group bulk repeats in `Thunder/utils/log_groups.py`.
- `db` is a `Database` wrapper, not the raw Mongo client.
- `is_admin()` (bot admin/owner in a chat) and `owner_only()` (callback owner) are async helpers, not filters; use `filters.user(Var.OWNER_ID)` on owner handlers.
- A failed channel probe is not proof of lost access.
- Never log or expose secrets (`BOT_TOKEN`, `API_HASH`, `MULTI_TOKEN*`, `DATABASE_URL`) in logs, exceptions, reports, or `/status` (`pymongo` errors can include URI credentials).
- With `DYNO` set, cleanup caps steps and global budget (~25s with reserved DB-close time); Heroku kills dynos not bound within 60s (R10), so keep slow/optional work post-bind.

## Docker

Container runs use uid `10001` without a build toolchain; `.dockerignore` excludes env files and tests.

- Config comes from process env, `CONFIG_ENV_B64`, or mounted `config.env` (`CONFIG_FILE` / `/etc/secrets/config.env`, readable by uid `10001`, avoid non-private modes).
- Heroku injects `$PORT` (`Var.PORT`), ignores `EXPOSE`/`USER`, and clears `/tmp/thunder` across restarts.
- Self-update is off in containers/dynos; source-only deploys bootstrap from `UPSTREAM_REPO` (preserving generated files, replacing `.py` edits).

## Conventions

- Lint, formatting, import sort, and async/typing rules live in `pyproject.toml`.
- Keep the event loop non-blocking: use async I/O (or `asyncio.to_thread()` for sync libraries) and `asyncio.sleep()`.
- Wrap Telegram calls in `with_flood_retry(lambda: ...)` (or `functools.partial(...)` in loops; `Thunder/utils/flood_wait.py`), never a pre-built coroutine object; use `sleep_flood_wait(e)` only without retries.
- Send to the storage channel through `send_to_storage()` (`Thunder/utils/bot_utils.py`), which allows one message at a time.
- Start slow handlers with `run_in_background()` (`Thunder/utils/bot_utils.py`), so commands keep their update workers.
- Route user/media handlers through `handle_rate_limited_request()` (`Thunder/utils/rate_limiter.py`).
- Log exceptions with `logger.error(..., exc_info=True)`.
- Keep all text lean and to the point: comments, docstrings, docs, logs, errors, test names/messages, and config comments must state only what is necessary; remove the rest.

## Testing & CI Gates

```bash
pip install -r requirements-dev.txt
python -m ruff check .
python -m ty check
python -m pytest -q -n auto
```

- Run fast static checks first and iterate with targeted `pytest <file>` runs; save full `pytest -q -n auto` for pre-push.
- All three gate CI (`ruff` + `pytest` on Linux/Windows; `ty` on Linux with `python-platform = "all"`). Locally on Windows run `ty` via `--python .venv`.
- No `uv.lock` by design; floating requirements plus the weekly CI schedule catch broken releases.
- `tests/test_ci_workflow.py` enforces those gates (no suppressions, standalone configs, or extra `[tool.ty]` keys) and checks command/version parity across `.python-version`, `Dockerfile`, CI, and `pyproject.toml`.
- Write behavioral tests (avoid mocking away the unit under test) and include a regression test for each bug fix that fails before it and passes after.
