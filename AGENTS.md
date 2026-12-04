# AGENTS.md — Thunder File-to-Link Bot

Telegram file-to-link bot using Python 3.15, wzgram, aiohttp, and MongoDB.

## Run

```bash
python -m Thunder
python -m Thunder --check
bash thunder.sh
python3 update.py
```

Add `--verbose` to either Python command for full check output.

`update.py` exit codes: `0` updated/skipped; `1` safe abort (no installer included); `2` install/validation failed after an installer ran; `3` another updater holds the lock. `thunder.sh` refuses to start on `2`/`3`.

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
2. `utils/preflight.py` checks Telegram/Mongo token, channel rights, database writes, owner, force channel, and shortener. Definite failures stop startup; transient failures warn. The port binds after these checks and before the secondary clients, which start in a background task and never stop a serving bot. The public URL is checked after the server binds.
3. `utils/channel_watch.py` reports access transitions every `CHANNEL_WATCH_INTERVAL` seconds; `0` disables it.

`utils/public_host.py` resolves `FQDN` or platform variables and reports missing-host/port drift.

Independent checks must stay concurrent. Only the channel check waits for a stored message ID. Use `gather(..., return_exceptions=True)` so one failure does not discard other results.

`/doctor` reruns stage 2, the public-URL probe, and secondary-client checks. `--check` skips the public-URL probe because it serves nothing. `/status` only reads cached counts.

## Gotchas

- Create the event loop before importing `Thunder.bot`; wzgram binds clients at creation.
- `db` is a `Database` wrapper, not the raw Mongo client.
- `is_admin()` and `owner_only()` are async functions. Use `filters.user(Var.OWNER_ID)` on handlers.
- A failed channel probe is not proof of lost access.
- With `DYNO` set, cleanup is capped per step and globally (~25s + up to 1s for DB close); R12 risk drops but is not eliminated.
- Heroku kills a web dyno that has not bound `$PORT` within 60s (R10): keep slow or optional work after the bind.

## Docker

Local runs use uid `10001` without a toolchain. `.dockerignore` excludes env files and tests.

- Container/Heroku config: process env, `CONFIG_ENV_B64`, or mounted `config.env` (`CONFIG_FILE` / `/etc/secrets/config.env`; uid `10001` readable, never world-readable).
- Heroku injects `$PORT` (bound via `Var.PORT`), uses its own non-root UID, ignores `EXPOSE`/`USER`; `/tmp/thunder` is ephemeral.
- Self-update is off in images/dynos. Source-only installs bootstrap from `UPSTREAM_REPO` (generated files kept, local `.py` edits replaced); images/dynos need redeploy.

## Conventions

- PEP 8, 4 spaces, 120 columns; stdlib → third-party → local imports.
- Async I/O only; use `asyncio.sleep()`.
- Wrap Telegram calls in `with_flood_retry(lambda: ...)` (`Thunder/utils/flood_wait.py`); it sleeps out one `FloodWait` and retries. Use `sleep_flood_wait(e)` only where a retry does not apply.
- Log exceptions with `logger.error(..., exc_info=True)`.
- Keep comments, docstrings, logs, errors, and docs lean: explain only non-obvious constraints and actionable fixes; omit narration, history, and restatements of code.
- Owners bypass rate limits; authorized users use `priority_queue`, others `request_queue`.

## Testing

```bash
pip install -r requirements-dev.txt
python -m pytest -q
python -m ruff check .
python -m ty check
```

`ty` resolves imports from the active environment (`VIRTUAL_ENV`, then `.venv`, then `python` on `PATH`), not the interpreter running it: activate the venv or pass `--python <path>`; otherwise it reports bogus `import-not-found` findings.

There is intentionally no `uv.lock`; floating requirements let CI catch bad releases. `ty` is a Linux-only gate because `requirements.txt` excludes `uvloop` on Windows (causing `import-not-found` in `Thunder/__main__.py`); Windows/3.15 without `wzgram`/`warpcrypto` also fails `pytest` environmentally.

All three commands are blocking CI gates. Type suppressions (`# ty: ignore`, `# type: ignore`, `no_type_check`), `ty.toml`, and `[tool.ty]` keys other than `environment` (which allows only `python-version` and `python-platform`) are forbidden by tests.

Regression tests should fail against the old code. Logs: `Thunder/logs/bot.txt`. Health: `/status`.
