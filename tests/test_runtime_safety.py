"""Verify import hygiene, runtime config dirs, update/shell/restart safety, and /status."""
import asyncio
import base64
import html
import importlib.util
import os
import pathlib
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from Thunder.vars import Var
from update_helpers import CONFIG_VARIABLES, load_update, stub_installers

REPO = pathlib.Path(__file__).resolve().parent.parent


def runtime_env(**overrides):
    """Placeholder config for subprocesses; host config and DYNO must not leak in."""
    env = {
        key: value for key, value in os.environ.items()
        if key not in CONFIG_VARIABLES | {"DYNO", "LOG_DIR", "SESSION_DIR"}
    }
    env["PYTHONPATH"] = str(REPO)
    env.update({
        "API_ID": "123456",
        "API_HASH": "0" * 32,
        "BOT_TOKEN": "123456:AA" + "x" * 30,
        "BIN_CHANNEL": "-1001234567890",
        "DATABASE_URL": "mongodb://localhost:27017/test",
    })
    env.update(overrides)
    return env


def test_file_properties_importable_first():
    code = "from Thunder.utils.file_properties import get_media; print('ok')"
    result = subprocess.run([sys.executable, "-c", code], cwd=REPO,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-500:]


def test_server_package_exports_routes_lazily():
    from Thunder.server import routes
    assert len(list(routes)) > 0


def test_server_package_builds_an_app():
    from Thunder.server import web_server

    app = asyncio.run(web_server())
    assert len(list(app.router.routes())) > 0


class TestDatabaseName:
    def test_derived_name_has_no_spaces(self):
        assert " " not in Var.DATABASE_NAME

    def test_pymongo_accepts_derived_name(self):
        from pymongo.database_shared import _check_name

        _check_name(Var.DATABASE_NAME)

    def test_database_is_constructed_with_the_derived_name(self):
        from Thunder.utils import database as database_module

        assert database_module.db.db.name == Var.DATABASE_NAME

    def test_sanitizer_output_is_always_legal(self):
        env = runtime_env()
        code = r'''
import importlib, os
from pymongo.database_shared import _check_name
import Thunder.vars as vars_mod

for raw in ("Thunder test", "My Bot / v2", "bot.final", 'weird"name',
            "$dollar$", "a*b<c>d:e|f?g", "   ", ""):
    os.environ["NAME"] = raw
    importlib.reload(vars_mod)
    _check_name(vars_mod.Var.DATABASE_NAME)
    assert vars_mod.Var.DATABASE_NAME
print("SANITIZED_OK")
'''
        result = subprocess.run([sys.executable, "-c", code], cwd=REPO, env=env,
                                capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr[-400:]
        assert "SANITIZED_OK" in result.stdout


def test_status_reports_null_username_before_startup():
    import aiohttp
    from aiohttp import web

    from Thunder.bot import StreamBot
    from Thunder.server import stream_routes as sr

    async def run():
        had = hasattr(StreamBot, "username")
        previous = getattr(StreamBot, "username", None)
        if had:
            del StreamBot.username
        try:
            app = web.Application()
            app.add_routes(sr.routes)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            port = site._server.sockets[0].getsockname()[1]
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(f"http://127.0.0.1:{port}/status") as r:
                        assert r.status == 200
                        payload = await r.json()
                        assert payload["telegram_bot"]["username"] is None
            finally:
                await runner.cleanup()
        finally:
            if had:
                StreamBot.username = previous

    asyncio.run(run())


def test_status_exposes_the_startup_check_counts():
    """/status exposes cached counts only: no live checks or config identifiers."""
    import aiohttp
    from aiohttp import web

    from Thunder.server.stream_routes import (
        CONFIGURATION_STATUS_KEY,
        configuration_summary,
        routes,
    )

    class FakeReport:
        failures = []
        passed = [1, 2, 3]
        warnings = [1]
        skipped = []

    async def run():
        app = web.Application()
        app.add_routes(routes)
        app[CONFIGURATION_STATUS_KEY] = configuration_summary(FakeReport())
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"http://127.0.0.1:{port}/status") as r:
                    assert r.status == 200, "a healthcheck must not see a failure"
                    payload = await r.json()
        finally:
            await runner.cleanup()

        configuration = payload["configuration"]
        assert configuration == {"startup": True, "passed": 3, "warnings": 1, "failures": 0}
        for leak in ("BIN_CHANNEL", "mongodb", "@", "-100"):
            assert leak not in str(configuration), f"/status leaks {leak}"

    asyncio.run(run())


def test_install_requirements_falls_back_from_pip_to_uv(tmp_path, monkeypatch):
    module = load_update()
    stub_installers(monkeypatch, module)

    monkeypatch.chdir(tmp_path)
    (tmp_path / "requirements.txt").write_text("pytest\n", encoding="utf-8")
    commands = []

    class OK:
        returncode = 0
        stdout = b""
        stderr = b""

    def fake_run(command, **kwargs):
        commands.append(command)
        if "-m" in command and "pip" in command:
            raise FileNotFoundError("no pip module")
        return OK()

    monkeypatch.setattr(module, "srun", fake_run)
    assert module._install_requirements() == (True, True)
    assert len(commands) == 2
    assert commands[1][0] == "uv" and "--python" in commands[1]


def _sandbox_skip(module_name="update_helpers"):
    path = REPO / "tests" / f"{module_name}.py"
    spec = importlib.util.spec_from_file_location(f"_sandbox_skip_{module_name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.SKIP


def test_sandbox_copies_exclude_generated_state_and_nothing_else():
    """Exercise SKIP itself; source checks can match non-excluding patterns."""
    names = ["Thunder", "tests", "update.py", "requirements.txt", "config.env",
             ".venv", "venv", ".pytest_cache", ".ruff_cache", "logs", "log.text",
             "VPS.md", "PLAN.md", "__pycache__"]
    ignored = set(_sandbox_skip()(str(REPO), list(names)))

    for generated in (".venv", "venv", ".pytest_cache", ".ruff_cache",
                      "log.text", "VPS.md", "PLAN.md"):
        assert generated in ignored, f"{generated}/ is copied into every sandbox"
    for real in ("Thunder", "tests", "update.py", "requirements.txt"):
        assert real not in ignored, f"real content would be excluded: {real}"

    for name in ("test_update_safety", "test_update_recovery"):
        source = (REPO / "tests" / f"{name}.py").read_text(encoding="utf-8")
        assert "from update_helpers import" in source, \
            f"{name} no longer copies a sandbox using the shared patterns"


@pytest.mark.skipif(sys.platform == "win32", reason="thunder.sh requires bash")
def test_thunder_script_resolves_python_from_its_own_directory(tmp_path):
    app_dir = tmp_path / "app"
    other_cwd = tmp_path / "elsewhere"
    app_dir.mkdir()
    other_cwd.mkdir()
    script = app_dir / "thunder.sh"
    script.write_text((REPO / "thunder.sh").read_text(encoding="utf-8"), encoding="utf-8")

    call_log = tmp_path / "calls.txt"
    fake_python = app_dir / ".venv" / "bin" / "python"
    fake_python.parent.mkdir(parents=True)
    fake_python.write_text(
        '#!/usr/bin/env bash\npwd > "$PWD_LOG"\nprintf \'%s\\n\' "$*" > "$CALL_LOG"\n',
        encoding="utf-8",
    )
    fake_python.chmod(0o755)
    env = runtime_env(CALL_LOG=str(call_log), PWD_LOG=str(tmp_path / "pwd.txt"),
                      SELF_UPDATE_ENABLED="0")

    result = subprocess.run(["bash", str(script), "--check"], cwd=other_cwd, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr[-400:]
    assert call_log.read_text(encoding="utf-8").strip() == "-m Thunder --check"
    assert pathlib.Path((tmp_path / "pwd.txt").read_text(encoding="utf-8").strip()) == app_dir


def test_logger_honors_runtime_log_dir(tmp_path):
    log_dir = tmp_path / "logs"
    env = runtime_env(LOG_DIR=str(log_dir))
    result = subprocess.run(
        [sys.executable, "-c", "from Thunder.utils.logger import LOG_FILE; print(LOG_FILE)"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr[-500:]
    assert result.stdout.strip() == str(log_dir / "bot.txt")
    assert (log_dir / "bot.txt").is_file()


def test_logger_honors_config_env_log_dir_and_stringio_stream(tmp_path):
    log_dir = tmp_path / "from_cfg"
    (tmp_path / "config.env").write_text(f"LOG_DIR={log_dir}\n", encoding="utf-8")
    env = {
        key: value for key, value in os.environ.items()
        if key not in {"LOG_DIR", "CONFIG_FILE", "CONFIG_ENV_B64"}
    }
    env["PYTHONPATH"] = str(REPO)
    code = (
        "import io, sys; "
        "sys.__stdout__ = io.StringIO(); "
        "from Thunder.utils.logger import LOG_FILE; "
        "print(LOG_FILE)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr[-500:]
    assert result.stdout.strip() == str(log_dir / "bot.txt")
    assert (log_dir / "bot.txt").is_file()


def test_logger_and_bot_honor_config_env_b64(tmp_path):
    log_dir = tmp_path / "b64_logs"
    session_dir = tmp_path / "b64_sessions"
    payload = (
        f"LOG_DIR={log_dir}\n"
        f"SESSION_DIR={session_dir}\n"
        "API_ID=123456\n"
        "API_HASH=" + "0" * 32 + "\n"
        "BOT_TOKEN=123456:AA" + "x" * 30 + "\n"
        "BIN_CHANNEL=-1001234567890\n"
        "DATABASE_URL=mongodb://localhost:27017/test\n"
    )
    env = runtime_env(CONFIG_ENV_B64=base64.b64encode(payload.encode("utf-8")).decode("ascii"))
    code = (
        "from Thunder.utils.logger import LOG_FILE; "
        "from Thunder.bot import StreamBot; "
        "print(f'LOG={LOG_FILE}'); print(f'SES={StreamBot.workdir}')"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr[-500:]
    lines = result.stdout.strip().splitlines()
    assert f"LOG={log_dir / 'bot.txt'}" in lines
    assert f"SES={session_dir}" in lines
    assert (log_dir / "bot.txt").is_file()
    assert session_dir.is_dir()


@pytest.mark.skipif(os.name == "nt", reason="chmod does not block directory writes on Windows")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root bypasses chmod 0o500")
def test_logger_and_session_dir_fall_back_when_unwritable(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    temp_root = tmp_path / "tmp"
    temp_root.mkdir()
    try:
        env = runtime_env(
            LOG_DIR=str(locked / "logs"),
            SESSION_DIR=str(locked / "sessions"),
            TMPDIR=str(temp_root), TEMP=str(temp_root), TMP=str(temp_root),
        )
        code = (
            "from Thunder.utils.logger import LOG_DIR, listener; "
            "from Thunder.bot import SESSION_DIR; "
            "listener.stop(); "
            "print(f'LOG={LOG_DIR}'); print(f'SES={SESSION_DIR}')"
        )
        result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env,
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr[-500:]
        lines = result.stdout.strip().splitlines()
        assert f"LOG={temp_root / 'thunder' / 'logs'}" in lines
        assert f"SES={temp_root / 'thunder' / 'sessions'}" in lines
    finally:
        locked.chmod(0o700)


def test_private_fallback_dir_creates_target_and_rejects_file_parent(tmp_path, monkeypatch):
    import Thunder.bot as bot

    monkeypatch.setattr(bot.tempfile, "gettempdir", lambda: str(tmp_path))
    target = tmp_path / "thunder" / "sessions"
    bot._private_fallback_dir(target)
    assert target.is_dir()

    not_a_dir = tmp_path / "file_parent"
    not_a_dir.write_text("x", encoding="utf-8")
    with pytest.raises(OSError):
        bot._private_fallback_dir(not_a_dir / "sessions")


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory modes")
def test_session_fallback_validates_parent_and_target_modes(tmp_path, monkeypatch):
    import Thunder.bot as bot

    base = tmp_path / "tmp"
    base.mkdir()
    monkeypatch.setattr(bot.tempfile, "gettempdir", lambda: str(base))

    writable_parent = base / "thunder"
    writable_parent.mkdir()
    os.chmod(writable_parent, 0o777)
    with pytest.raises(OSError, match="not private"):
        bot._private_fallback_dir(writable_parent / "sessions")
    assert not (writable_parent / "sessions").exists()

    real_dir = tmp_path / "real"
    real_dir.mkdir(mode=0o700)
    os.chmod(real_dir, 0o700)
    writable_parent.rmdir()
    writable_parent.symlink_to(real_dir)
    with pytest.raises(OSError, match="not a directory"):
        bot._private_fallback_dir(writable_parent / "sessions")
    writable_parent.unlink()

    # logger.py can create the parent with 0o755 under default umask; sessions still requires 0o700.
    writable_parent.mkdir()
    os.chmod(writable_parent, 0o755)
    sessions = writable_parent / "sessions"
    sessions.mkdir()
    os.chmod(sessions, 0o755)
    with pytest.raises(OSError, match="not private"):
        bot._private_fallback_dir(sessions)

    sessions.rmdir()
    bot._private_fallback_dir(sessions)
    assert stat.S_IMODE(sessions.lstat().st_mode) == 0o700


def test_bot_honors_runtime_session_dir(tmp_path):
    session_dir = tmp_path / "sessions"
    env = runtime_env(SESSION_DIR=str(session_dir))
    result = subprocess.run(
        [sys.executable, "-c", "from Thunder.bot import StreamBot; print(StreamBot.workdir)"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr[-500:]
    assert result.stdout.strip() == str(session_dir)
    assert session_dir.is_dir()


def test_empty_session_dir_falls_back_to_current_directory(tmp_path):
    env = runtime_env(SESSION_DIR="   ")
    result = subprocess.run(
        [sys.executable, "-c", "from Thunder.bot import SESSION_DIR; print(SESSION_DIR)"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr[-500:]
    assert result.stdout.strip() == "."


@pytest.mark.skipif(sys.platform == "win32", reason="docker-entrypoint.sh requires bash")
def test_docker_entrypoint_forwards_zero_args_flags_and_replacement_commands(tmp_path):
    wrapper = tmp_path / "docker-entrypoint.sh"
    wrapper.write_text((REPO / "docker-entrypoint.sh").read_text(encoding="utf-8"), encoding="utf-8")
    calls = tmp_path / "thunder-calls.txt"
    thunder = tmp_path / "thunder.sh"
    thunder.write_text(
        '#!/usr/bin/env bash\nprintf \'%s|%s\\n\' "$(umask)" "$*" >> "$CALL_LOG"\n',
        encoding="utf-8",
    )
    env = runtime_env(CALL_LOG=str(calls))

    zero_args = subprocess.run(["bash", str(wrapper)], cwd=tmp_path, env=env,
                               capture_output=True, text=True, timeout=30)
    flagged = subprocess.run(["bash", str(wrapper), "--check"], cwd=tmp_path, env=env,
                             capture_output=True, text=True, timeout=30)
    replacement = subprocess.run(["bash", str(wrapper), "printf", "replacement"], cwd=tmp_path,
                                 env=env, capture_output=True, text=True, timeout=30)

    assert zero_args.returncode == 0, zero_args.stderr[-500:]
    assert flagged.returncode == 0, flagged.stderr[-500:]
    assert calls.read_text(encoding="utf-8").splitlines() == ["0077|", "0077|--check"]
    assert replacement.returncode == 0, replacement.stderr[-500:]
    assert replacement.stdout == "replacement"


@pytest.mark.skipif(sys.platform == "win32", reason="thunder.sh requires bash")
@pytest.mark.parametrize("self_update,has_checkout,expect_update", [
    (None, True, True),
    ("1", True, True),
    ("true", True, True),
    ("on", True, True),
    (' "yes" ', True, True),
    (' "enabled" ', True, True),
    ("0", True, False),
    ("off", True, False),
    ("garbage", True, False),
    (None, False, True),
])
def test_startup_update_gate(tmp_path, self_update, has_checkout, expect_update):
    script = tmp_path / "thunder.sh"
    script.write_text((REPO / "thunder.sh").read_text(encoding="utf-8"), encoding="utf-8")
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(
        '#!/usr/bin/env bash\nprintf \'%s\\n\' "$*" >> "$CALL_LOG"\n',
        encoding="utf-8",
    )
    python.chmod(0o755)
    if has_checkout:
        (tmp_path / ".git").mkdir()
    call_log = tmp_path / "python-calls.txt"
    env = runtime_env()
    env["CALL_LOG"] = str(call_log)
    env["UPSTREAM_REPO"] = "https://example.invalid/repo.git"
    if self_update is None:
        env.pop("SELF_UPDATE_ENABLED", None)
    else:
        env["SELF_UPDATE_ENABLED"] = self_update

    result = subprocess.run(["bash", str(script), "--check"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, result.stderr[-500:]
    expected = ["update.py", "-m Thunder --check"] if expect_update else ["-m Thunder --check"]
    assert call_log.read_text(encoding="utf-8").splitlines() == expected


@pytest.mark.skipif(sys.platform == "win32", reason="thunder.sh requires bash")
def test_dependency_failure_does_not_start_the_bot(tmp_path):
    script = tmp_path / "thunder.sh"
    script.write_text((REPO / "thunder.sh").read_text(encoding="utf-8"), encoding="utf-8")
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(
        '#!/usr/bin/env bash\n'
        'if [ "$1" = "update.py" ]; then exit 2; fi\n'
        'printf \'%s\\n\' "$*" >> "$CALL_LOG"\n',
        encoding="utf-8",
    )
    python.chmod(0o755)
    (tmp_path / ".git").mkdir()
    call_log = tmp_path / "python-calls.txt"
    env = runtime_env(CALL_LOG=str(call_log), SELF_UPDATE_ENABLED="1")

    result = subprocess.run(["bash", str(script)], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=30)

    assert result.returncode == 2
    assert "repair the environment" in result.stderr
    assert not call_log.exists(), "the bot must not start against partially changed dependencies"


async def test_restart_bot_execs_resolved_script_and_preserves_flags(monkeypatch):
    from Thunder.bot.plugins import admin

    status_msg = SimpleNamespace(id=77)
    calls = []

    async def fake_reply(_message, **_kwargs):
        return status_msg

    async def fake_add_restart(msg_id, chat_id):
        calls.append(("db", msg_id, chat_id))

    monkeypatch.setattr(admin, "reply", fake_reply)
    monkeypatch.setattr(admin.db, "add_restart_message", fake_add_restart)
    monkeypatch.setattr(admin, "_flush_for_exec", lambda: calls.append(("flush",)))
    monkeypatch.setattr(admin.os, "chdir", lambda path: calls.append(("chdir", pathlib.Path(path))))
    monkeypatch.setattr(admin.os, "execv", lambda exe, argv: calls.append(("execv", exe, argv)))
    monkeypatch.setattr(admin.sys, "argv", ["Thunder", "--verbose"])
    monkeypatch.setattr(admin.shutil, "which", lambda _name: "/bin/bash")

    msg = SimpleNamespace(chat=SimpleNamespace(id=999))
    await admin.restart_bot(None, msg)

    assert ("db", 77, 999) in calls
    assert ("flush",) in calls
    assert ("chdir", REPO) in calls
    exec_call = next(c for c in calls if c[0] == "execv")
    if os.name == "nt":
        assert exec_call == ("execv", sys.executable, [sys.executable, "-m", "Thunder", "--verbose"])
    else:
        assert exec_call == ("execv", "/bin/bash", ["bash", str(REPO / "thunder.sh"), "--verbose"])

    calls.clear()
    monkeypatch.setattr(admin.shutil, "which", lambda _name: None)
    await admin.restart_bot(None, msg)
    assert next(c for c in calls if c[0] == "execv") == (
        "execv", sys.executable, [sys.executable, "-m", "Thunder", "--verbose"]
    )


@pytest.mark.parametrize(
    "args,is_long",
    [
        (["echo", "<hi>"], False),
        (["<" * 600, "echo"], True),
    ],
)
async def test_shell_command_large_output_attaches_document_without_keyerror(monkeypatch, args, is_long):
    from pyrogram.enums import ParseMode
    from Thunder.bot.plugins import admin

    sent = []

    class FakeStatus:
        async def delete(self):
            return None

    async def fake_reply(_msg, **_kwargs):
        return FakeStatus()

    class FakeProc:
        async def communicate(self):
            return (b"x" * 5000, b"")

    async def fake_subprocess(*_args, **_kwargs):
        return FakeProc()

    class FakeMessage:
        command = ["shell", *args]

        async def reply_document(self, doc, caption=None, parse_mode=None):
            sent.append((doc.name, caption, parse_mode))

    monkeypatch.setattr(admin, "reply", fake_reply)
    monkeypatch.setattr(admin.asyncio, "create_subprocess_shell", fake_subprocess)

    await admin.run_shell_command(None, FakeMessage())

    assert len(sent) == 1
    assert sent[0][0] == "shell_output.txt"
    assert len(sent[0][1]) <= 1024
    if is_long:
        assert sent[0][1].endswith("...</pre>")
    else:
        assert html.escape("echo <hi>") in sent[0][1]
    assert sent[0][2] == ParseMode.HTML


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM semantics are POSIX-specific")
def test_sigterm_handler_and_heroku_drain_cap(tmp_path):
    code = r'''
import asyncio, signal
import Thunder.__main__ as entry

assert entry.REQUEST_DRAIN_SECONDS < 25
assert entry.WEB_SHUTDOWN_TIMEOUT < 25
assert entry.CLEANUP_BUDGET_SECONDS == 25

async def run():
    cancelled = False
    async def wait_forever():
        nonlocal cancelled
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled = True
            raise

    task = asyncio.create_task(wait_forever())
    await asyncio.sleep(0)
    prev = entry._install_sigterm_handler(asyncio.get_running_loop(), task)
    try:
        signal.raise_signal(signal.SIGTERM)
        signal.raise_signal(signal.SIGTERM)
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert cancelled and entry._SIGTERM_RECEIVED
    finally:
        if prev is not None:
            signal.signal(signal.SIGTERM, prev)

entry.LOOP.run_until_complete(run())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("SIGTERM_OK")
'''
    if not hasattr(__import__("signal"), "SIGTERM"):
        pytest.skip("SIGTERM unavailable on this platform")
    result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=runtime_env(DYNO="web.1"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SIGTERM_OK" in result.stdout


@pytest.mark.parametrize("dyno,expected_budget", [("web.1", 25), (None, 120)])
def test_cleanup_budget_scales_with_host(tmp_path, dyno, expected_budget):
    pytest.importorskip("pyrogram")
    pytest.importorskip("warpcrypto")
    code = (
        "import Thunder.__main__ as entry; "
        "print(entry.CLEANUP_BUDGET_SECONDS, entry.REQUEST_DRAIN_SECONDS, entry.WEB_SHUTDOWN_TIMEOUT)"
    )
    env = runtime_env(**({"DYNO": dyno} if dyno else {}))
    result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr[-500:]
    budget, drain, web = (int(value) for value in result.stdout.split())
    assert budget == expected_budget
    assert 0 < drain < budget and 0 < web < budget
    if dyno:
        assert drain < 25 and web < 25
    else:
        assert drain == 25 and web == 25


def test_cleanup_services_respects_global_deadline(tmp_path):
    pytest.importorskip("pyrogram")
    pytest.importorskip("warpcrypto")
    code = r'''
import asyncio, time
import Thunder.__main__ as entry

entry.CLEANUP_BUDGET_SECONDS = 4
closed = []

async def slow():
    await asyncio.sleep(30)

async def close():
    closed.append("database")

entry.rate_limiter.shutdown = slow
entry.cleanup_clients = slow
entry.db.close = close
entry.drain_background_touch_tasks = lambda: asyncio.sleep(0)

async def run():
    started = time.monotonic()
    await entry._cleanup_services({"app_runner": None, "background_tasks": []})
    return time.monotonic() - started

elapsed = entry.LOOP.run_until_complete(run())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print(f"ELAPSED={elapsed:.3f}")
print(f"CLOSED={','.join(closed)}")
'''
    result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=runtime_env(),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr[-500:]
    elapsed = [line for line in result.stdout.splitlines() if line.startswith("ELAPSED=")]
    assert elapsed, result.stdout
    assert float(elapsed[0].split("=", 1)[1]) < 6
    assert "CLOSED=database" in result.stdout, result.stdout


async def test_send_with_flood_retry_stops_after_three_attempts(monkeypatch):
    admin = pytest.importorskip("Thunder.bot.plugins.admin")
    flood_wait = pytest.importorskip("Thunder.utils.flood_wait")

    class FakeFloodWait(Exception):
        def __init__(self, value):
            self.value = value

    attempts = []

    async def operation():
        attempts.append(1)
        raise FakeFloodWait(0)

    # The retry policy lives in Thunder.utils.flood_wait; admin only wraps it.
    monkeypatch.setattr(flood_wait, "FloodWait", FakeFloodWait)
    with pytest.raises(FakeFloodWait):
        await asyncio.wait_for(admin._send_with_flood_retry(operation), timeout=2)
    assert len(attempts) == 3


def test_update_validation_imports_the_startup_chain_even_with_bad_host_env(monkeypatch):
    module = load_update()

    monkeypatch.setenv("PORT", "bad-host-port")
    monkeypatch.setenv("FQDN", "bad.host/with/path")

    calls = []

    class FakeCompleted:
        returncode = 0
        stderr = b""
        stdout = b""

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return FakeCompleted()

    monkeypatch.setattr(module, "srun", fake_run)
    assert module._validate() is True

    probe_calls = [(cmd, kw) for cmd, kw in calls if "-c" in cmd]
    assert probe_calls
    probe_cmd, kwargs = probe_calls[0]
    probe = " ".join(str(a) for a in probe_cmd)
    for needed in ("from pyrogram import", "Client", "warpcrypto", "Thunder.__main__", "Thunder.bot"):
        assert needed in probe

    env = kwargs.get("env") or {}
    for needed in ("API_ID", "API_HASH", "BOT_TOKEN", "BIN_CHANNEL", "DATABASE_URL"):
        assert env.get(needed)
    assert "PORT" not in env and "FQDN" not in env
