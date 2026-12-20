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
from update_helpers import CONFIG_VARIABLES, REPO, load_update, require_bash, stub_installers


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

    def test_sanitizer_output_is_always_legal(self, tmp_path):
        env = runtime_env(LOG_DIR=str(tmp_path / "logs"))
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
        previous = StreamBot.me
        StreamBot.me = None
        try:
            app = web.Application()
            app.add_routes(sr.routes)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            port = site.port
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(f"http://127.0.0.1:{port}/status") as r:
                        assert r.status == 200
                        payload = await r.json()
                        assert payload["telegram_bot"]["username"] is None
                        assert payload["server"]["status"] == "degraded"
            finally:
                await runner.cleanup()
        finally:
            StreamBot.me = previous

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
        port = site.port
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"http://127.0.0.1:{port}/status") as r:
                    assert r.status == 200, "a healthcheck must not see a failure"
                    payload = await r.json()
        finally:
            await runner.cleanup()

        configuration = payload["configuration"]
        assert configuration == {
            "ready": False,
            "degraded": True,
            "passed": 3,
            "warnings": 1,
            "failures": 0,
            "indexes_ok": None,
        }
        assert payload["server"]["status"] == "degraded"
        for leak in ("BIN_CHANNEL", "mongodb", "@", "-100"):
            assert leak not in str(configuration), f"/status leaks {leak}"

    asyncio.run(run())


def test_status_reports_ready_and_degraded_readiness():
    import aiohttp
    from aiohttp import web

    from Thunder.server import stream_routes as sr
    from Thunder.utils import preflight

    async def run():
        report = preflight.Report()
        report.add(preflight.OK, "fine")
        summary = sr.configuration_summary(report)
        assert summary["ready"] is True
        assert summary["degraded"] is False
        assert summary["indexes_ok"] is None

        sr.set_indexes_ok(summary, False)
        assert summary["ready"] is False
        assert summary["degraded"] is True
        assert summary["indexes_ok"] is False

        sr.set_indexes_ok(summary, True)
        assert summary["ready"] is True
        assert summary["degraded"] is False

        app = web.Application()
        app.add_routes(sr.routes)
        app[sr.CONFIGURATION_STATUS_KEY] = summary
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"http://127.0.0.1:{site.port}/status") as response:
                    payload = await response.json()
        finally:
            await runner.cleanup()

        assert payload["server"]["status"] == "ready"
        assert payload["configuration"]["ready"] is True
        assert payload["configuration"]["degraded"] is False
        assert payload["configuration"]["indexes_ok"] is True

    asyncio.run(run())


def test_status_reports_degraded_for_warnings_and_preserves_index_state():
    from Thunder.server import stream_routes as sr
    from Thunder.utils import preflight

    report = preflight.Report()
    report.add(preflight.OK, "fine")
    summary = sr.configuration_summary(report)
    sr.set_indexes_ok(summary, False)
    sr.refresh_configuration_summary(summary, report)
    assert summary["indexes_ok"] is False
    assert summary["ready"] is False
    assert summary["degraded"] is True

    report.add(preflight.WARN, "⚠ optional provider unavailable")
    sr.refresh_configuration_summary(summary, report)
    assert summary["warnings"] == 1
    assert summary["ready"] is False
    assert summary["degraded"] is True


def test_uptime_uses_the_monotonic_clock(monkeypatch):
    import Thunder

    monkeypatch.setattr(Thunder, "StartMonotonic", 100.0)
    monkeypatch.setattr(Thunder.time, "monotonic", lambda: 112.5)
    monkeypatch.setattr(Thunder.time, "time", lambda: 9_999_999.0)
    assert Thunder.uptime_seconds() == 12.5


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
    assert commands[1][0] == "uv"
    assert "--python" in commands[1]


def _sandbox_skip(module_name="update_helpers"):
    path = REPO / "tests" / f"{module_name}.py"
    spec = importlib.util.spec_from_file_location(f"_sandbox_skip_{module_name}", path)
    assert spec is not None
    assert spec.loader is not None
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


def test_thunder_script_resolves_python_from_its_own_directory(tmp_path):
    bash = require_bash()
    app_dir = tmp_path / "app"
    other_cwd = tmp_path / "elsewhere"
    app_dir.mkdir()
    other_cwd.mkdir()
    script = app_dir / "thunder.sh"
    script.write_text((REPO / "thunder.sh").read_text(encoding="utf-8"),
                      encoding="utf-8", newline="\n")

    call_log = tmp_path / "calls.txt"
    fake_python = app_dir / ".venv" / "bin" / "python"
    fake_python.parent.mkdir(parents=True)
    pwd_flag = " -W" if os.name == "nt" else ""
    fake_python.write_text(
        f'#!/usr/bin/env bash\npwd{pwd_flag} > "$PWD_LOG"\nprintf \'%s\\n\' "$*" > "$CALL_LOG"\n',
        encoding="utf-8",
        newline="\n",
    )
    fake_python.chmod(0o755)
    env = runtime_env(CALL_LOG=str(call_log), PWD_LOG=str(tmp_path / "pwd.txt"),
                      SELF_UPDATE_ENABLED="0")

    result = subprocess.run([bash, str(script), "--check"], cwd=other_cwd, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr[-400:]
    assert call_log.read_text(encoding="utf-8").strip() == "-m Thunder --check"
    assert pathlib.Path((tmp_path / "pwd.txt").read_text(encoding="utf-8").strip()).resolve() == app_dir.resolve()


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


def test_conftest_overrides_host_log_and_session_dirs(tmp_path):
    host_logs = tmp_path / "host_logs"
    host_sessions = tmp_path / "host_sessions"
    env = runtime_env(LOG_DIR=str(host_logs), SESSION_DIR=str(host_sessions))
    env = {key: value for key, value in env.items() if not key.startswith("PYTEST_")}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "tests/test_runtime_safety.py::test_server_package_exports_routes_lazily"],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-600:]
    assert not host_logs.exists(), "host LOG_DIR leaked into the test suite"
    assert not host_sessions.exists(), "host SESSION_DIR leaked into the test suite"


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
@pytest.mark.parametrize("umask", [None, 0o002])
def test_logger_and_session_dir_fall_back_when_unwritable(tmp_path, umask):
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
        prefix = f"import os; os.umask({umask:#o}); " if umask is not None else ""
        code = (
            prefix
            + "from Thunder.utils.logger import LOG_DIR, listener; "
            + "from Thunder.bot import SESSION_DIR; "
            + "listener.stop(); "
            + "print(f'LOG={LOG_DIR}'); print(f'SES={SESSION_DIR}')"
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
    from Thunder.utils import logger as logger_mod

    monkeypatch.setattr(logger_mod.tempfile, "gettempdir", lambda: str(tmp_path))
    target = tmp_path / "thunder" / "sessions"
    logger_mod.prepare_private_fallback_dir(target)
    assert target.is_dir()

    not_a_dir = tmp_path / "file_parent"
    not_a_dir.write_text("x", encoding="utf-8")
    with pytest.raises(OSError, match="not a directory"):
        logger_mod.prepare_private_fallback_dir(not_a_dir / "sessions")


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory modes")
def test_session_fallback_validates_parent_and_target_modes(tmp_path, monkeypatch):
    from Thunder.utils import logger as logger_mod

    base = tmp_path / "tmp"
    base.mkdir()
    monkeypatch.setattr(logger_mod.tempfile, "gettempdir", lambda: str(base))

    writable_parent = base / "thunder"
    writable_parent.mkdir()
    os.chmod(writable_parent, 0o777)
    with pytest.raises(OSError, match="not private"):
        logger_mod.prepare_private_fallback_dir(writable_parent / "sessions")
    assert not (writable_parent / "sessions").exists()

    real_dir = tmp_path / "real"
    real_dir.mkdir(mode=0o700)
    os.chmod(real_dir, 0o700)
    writable_parent.rmdir()
    writable_parent.symlink_to(real_dir)
    with pytest.raises(OSError, match="not a directory"):
        logger_mod.prepare_private_fallback_dir(writable_parent / "sessions")
    writable_parent.unlink()

    # logger.py can create the parent with 0o755 under default umask; sessions still requires 0o700.
    writable_parent.mkdir()
    os.chmod(writable_parent, 0o755)
    sessions = writable_parent / "sessions"
    sessions.mkdir()
    os.chmod(sessions, 0o755)
    with pytest.raises(OSError, match="not private"):
        logger_mod.prepare_private_fallback_dir(sessions)

    sessions.rmdir()
    logger_mod.prepare_private_fallback_dir(sessions)
    assert stat.S_IMODE(sessions.lstat().st_mode) == 0o700


def test_bot_honors_runtime_session_dir(tmp_path):
    session_dir = tmp_path / "sessions"
    env = runtime_env(SESSION_DIR=str(session_dir), LOG_DIR=str(tmp_path / "logs"))
    result = subprocess.run(
        [sys.executable, "-c", "from Thunder.bot import StreamBot; print(StreamBot.workdir)"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr[-500:]
    assert result.stdout.strip() == str(session_dir)
    assert session_dir.is_dir()


def test_empty_session_dir_falls_back_to_current_directory(tmp_path):
    env = runtime_env(SESSION_DIR="   ", LOG_DIR=str(tmp_path / "logs"))
    result = subprocess.run(
        [sys.executable, "-c", "from Thunder.bot import SESSION_DIR; print(SESSION_DIR)"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr[-500:]
    assert result.stdout.strip() == "."


def test_docker_entrypoint_forwards_zero_args_flags_and_replacement_commands(tmp_path):
    bash = require_bash()
    wrapper = tmp_path / "docker-entrypoint.sh"
    wrapper.write_text((REPO / "docker-entrypoint.sh").read_text(encoding="utf-8"),
                       encoding="utf-8", newline="\n")
    calls = tmp_path / "thunder-calls.txt"
    thunder = tmp_path / "thunder.sh"
    thunder.write_text(
        '#!/usr/bin/env bash\nprintf \'%s|%s\\n\' "$(umask)" "$*" >> "$CALL_LOG"\n',
        encoding="utf-8",
        newline="\n",
    )
    env = runtime_env(CALL_LOG=str(calls))

    zero_args = subprocess.run([bash, str(wrapper)], cwd=tmp_path, env=env,
                               capture_output=True, text=True, timeout=30)
    flagged = subprocess.run([bash, str(wrapper), "--check"], cwd=tmp_path, env=env,
                             capture_output=True, text=True, timeout=30)
    replacement = subprocess.run([bash, str(wrapper), "printf", "replacement"], cwd=tmp_path,
                                 env=env, capture_output=True, text=True, timeout=30)

    assert zero_args.returncode == 0, zero_args.stderr[-500:]
    assert flagged.returncode == 0, flagged.stderr[-500:]
    assert calls.read_text(encoding="utf-8").splitlines() == ["0077|", "0077|--check"]
    assert replacement.returncode == 0, replacement.stderr[-500:]
    assert replacement.stdout == "replacement"


@pytest.mark.parametrize(("self_update", "has_checkout", "expect_update"), [
    (None, True, True),
    ("1", True, True),
    ("true", True, True),
    ("on", True, True),
    (' "yes" ', True, True),
    (' "enabled" ', True, True),
    ("   ", True, True),
    ("'  '", True, False),
    ("0", True, False),
    ("off", True, False),
    ("garbage", True, False),
    (None, False, True),
])
def test_startup_update_gate(tmp_path, self_update, has_checkout, expect_update):
    bash = require_bash()
    script = tmp_path / "thunder.sh"
    script.write_text((REPO / "thunder.sh").read_text(encoding="utf-8"),
                      encoding="utf-8", newline="\n")
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(
        '#!/usr/bin/env bash\nprintf \'%s\\n\' "$*" >> "$CALL_LOG"\n',
        encoding="utf-8",
        newline="\n",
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

    result = subprocess.run([bash, str(script), "--check"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, result.stderr[-500:]
    expected = ["update.py", "-m Thunder --check"] if expect_update else ["-m Thunder --check"]
    assert call_log.read_text(encoding="utf-8").splitlines() == expected


def test_dependency_failure_does_not_start_the_bot(tmp_path):
    bash = require_bash()
    script = tmp_path / "thunder.sh"
    script.write_text((REPO / "thunder.sh").read_text(encoding="utf-8"),
                      encoding="utf-8", newline="\n")
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(
        '#!/usr/bin/env bash\n'
        'if [ "$1" = "update.py" ]; then exit 2; fi\n'
        'printf \'%s\\n\' "$*" >> "$CALL_LOG"\n',
        encoding="utf-8",
        newline="\n",
    )
    python.chmod(0o755)
    (tmp_path / ".git").mkdir()
    call_log = tmp_path / "python-calls.txt"
    env = runtime_env(CALL_LOG=str(call_log), SELF_UPDATE_ENABLED="1")

    result = subprocess.run([bash, str(script)], cwd=tmp_path, env=env,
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
    ("args", "is_long"),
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
    result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path,
                            env=runtime_env(DYNO="web.1", LOG_DIR=str(tmp_path / "logs")),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SIGTERM_OK" in result.stdout


@pytest.mark.parametrize(("dyno", "expected_budget"), [("web.1", 25), (None, 120)])
def test_cleanup_budget_scales_with_host(tmp_path, dyno, expected_budget):
    pytest.importorskip("pyrogram")
    pytest.importorskip("warpcrypto")
    code = (
        "import Thunder.__main__ as entry; "
        "print(entry.CLEANUP_BUDGET_SECONDS, entry.REQUEST_DRAIN_SECONDS, "
        "entry.WEB_SHUTDOWN_TIMEOUT, entry.SHUTDOWN_STEP_TIMEOUT)"
    )
    env = runtime_env(LOG_DIR=str(tmp_path / "logs"), **({"DYNO": dyno} if dyno else {}))
    result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr[-500:]
    budget, drain, web, step_timeout = (int(value) for value in result.stdout.split())
    assert budget == expected_budget
    assert step_timeout == (1 if dyno else 30)
    assert 0 < drain < budget
    assert 0 < web < budget
    if dyno:
        assert drain < 25
        assert web < 25
        assert budget + 2 * step_timeout < 30
    else:
        assert drain == 25
        # aiohttp waits shutdown_timeout for graceful completion and again after cancellation.
        assert web == 12
        assert 2 * web < budget


def test_cleanup_services_respects_global_deadline(tmp_path):
    pytest.importorskip("pyrogram")
    pytest.importorskip("warpcrypto")
    code = r'''
import asyncio, time
import Thunder.__main__ as entry
from Thunder.utils import shortener

entry.CLEANUP_BUDGET_SECONDS = 4
entry.DB_CLOSE_RESERVE_SECONDS = 0.5
entry.SHORTENER_CLOSE_SECONDS = 0.5
closed = []
guard_calls = []
class GuardPlugin:
    async def shorten(self, url, api_key):
        guard_calls.append(url)
        return "https://short.example/never"

shortener._system.ready = True
shortener._system.plugin = GuardPlugin()

async def slow():
    await asyncio.sleep(30)

async def close():
    closed.append("database")

async def slow_shortener():
    closed.append("shortener_ran")
    await asyncio.sleep(30)

entry.rate_limiter.shutdown = slow
entry.cleanup_clients = slow
entry.db.close = close
entry.close_shortener = slow_shortener
entry.drain_background_touch_tasks = lambda: asyncio.sleep(0)

async def run():
    started = time.monotonic()
    await entry._cleanup_services({"app_runner": None, "background_tasks": []})
    assert await shortener.shorten("https://example.com/a") == "https://example.com/a"
    assert guard_calls == []
    return time.monotonic() - started

elapsed = entry.LOOP.run_until_complete(run())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print(f"ELAPSED={elapsed:.3f}")
print(f"CLOSED={','.join(closed)}")
'''
    result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path,
                            env=runtime_env(LOG_DIR=str(tmp_path / "logs")),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr[-500:]
    elapsed = [line for line in result.stdout.splitlines() if line.startswith("ELAPSED=")]
    assert elapsed, result.stdout
    assert float(elapsed[0].split("=", 1)[1]) < 6
    assert "CLOSED=shortener_ran,database" in result.stdout, result.stdout


def test_cleanup_cancels_shortener_close_after_slot(tmp_path):
    pytest.importorskip("pyrogram")
    pytest.importorskip("warpcrypto")
    code = r'''
import asyncio
import Thunder.__main__ as entry
from Thunder.utils import shortener

entry.CLEANUP_BUDGET_SECONDS = 0.6
entry.DB_CLOSE_RESERVE_SECONDS = 0.1
entry.SHORTENER_CLOSE_SECONDS = 0.2

class Session:
    async def close(self):
        await asyncio.Event().wait()

class Plugin:
    async def shorten(self, url, api_key):
        return url

shortener._system.ready = True
shortener._system.session = Session()
shortener._system.plugin = Plugin()

async def noop():
    return None

entry.rate_limiter.shutdown = noop
entry.cleanup_clients = noop
entry.drain_background_touch_tasks = noop
entry.db.close = noop

async def run():
    await entry._cleanup_services({"app_runner": None, "background_tasks": []})
    task = shortener._system._close_task
    assert task is not None and task.done() and task.cancelled()

entry.LOOP.run_until_complete(run())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("SHORTENER_CLEANUP_OK")
'''
    result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path,
                            env=runtime_env(LOG_DIR=str(tmp_path / "logs")),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr[-500:]
    assert "SHORTENER_CLEANUP_OK" in result.stdout, result.stdout


def test_close_loop_joins_default_executor(tmp_path):
    pytest.importorskip("pyrogram")
    pytest.importorskip("warpcrypto")
    code = r'''
import asyncio, threading, time
from concurrent.futures import ThreadPoolExecutor
import Thunder.__main__ as entry
from Thunder.utils.logger import listener

finished = threading.Event()
release_hang = threading.Event()
worker_done = threading.Event()
thread_errors = []
threading.excepthook = lambda args: thread_errors.append(args.exc_type)

def quick_work():
    time.sleep(0.05)
    finished.set()

async def run_quick():
    entry.LOOP.run_in_executor(None, quick_work)
    await asyncio.sleep(0)

entry.LOOP.run_until_complete(run_quick())
entry._close_loop(entry.LOOP)
assert finished.is_set(), "default executor work must finish before loop close"
assert entry.LOOP.is_closed()

# A stalled executor thread must not block loop close past one timeout.
bounded_loop = (getattr(entry, "_LOOP_BACKEND", None) or asyncio).new_event_loop()
bounded_executor = ThreadPoolExecutor(thread_name_prefix="test")
bounded_loop.set_default_executor(bounded_executor)
entry.SHUTDOWN_STEP_TIMEOUT = 0.3

def hung_work():
    release_hang.wait(timeout=10)
    worker_done.set()

async def run_hung():
    bounded_loop.run_in_executor(None, hung_work)
    await asyncio.sleep(0)

bounded_loop.run_until_complete(run_hung())
started = time.monotonic()
entry._close_loop(bounded_loop, bounded_executor)
elapsed = time.monotonic() - started
assert elapsed < 0.5, f"_close_loop exceeded one timeout: {elapsed:.2f}s"
assert bounded_loop.is_closed()

# A worker released after loop.close() must not touch the closed loop.
release_hang.set()
assert worker_done.wait(timeout=2)
time.sleep(0.1)
assert not thread_errors, f"worker thread raised {thread_errors}"

# A failing step must not skip loop.close().
broken_loop = asyncio.new_event_loop()
async def boom():
    raise RuntimeError("asyncgen boom")
broken_loop.shutdown_asyncgens = boom
entry._close_loop(broken_loop)
assert broken_loop.is_closed()

# A stalled async generator must not block close.
gen_holder = []
async def hanging_gen():
    try:
        yield 1
    finally:
        await asyncio.Event().wait()

async def run_gen():
    gen = hanging_gen()
    gen_holder.append(gen)
    await gen.__anext__()

gen_loop = (getattr(entry, "_LOOP_BACKEND", None) or asyncio).new_event_loop()
gen_loop.run_until_complete(run_gen())
started = time.monotonic()
entry._close_loop(gen_loop)
elapsed = time.monotonic() - started
assert elapsed < 3, f"asyncgen shutdown blocked {elapsed:.2f}s"
assert gen_loop.is_closed()

listener.stop()
print("LOOP_CLOSE_OK")
'''
    result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path,
                            env=runtime_env(LOG_DIR=str(tmp_path / "logs")),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr[-500:]
    assert "LOOP_CLOSE_OK" in result.stdout, result.stdout


def test_loop_backend_selection_and_fallback(tmp_path):
    pytest.importorskip("pyrogram")
    pytest.importorskip("warpcrypto")
    select_code = (
        "import sys; import Thunder.__main__ as entry; "
        "from Thunder.utils.logger import listener; "
        "expected = 'winloop' if sys.platform == 'win32' "
        "else ('uvloop' if sys.platform != 'cygwin' else None); "
        "actual = entry._LOOP_BACKEND.__name__ if entry._LOOP_BACKEND is not None else None; "
        "assert actual == expected, (actual, expected); "
        "assert expected is None or type(entry.LOOP).__module__.startswith(expected), "
        "(entry.LOOP, expected); "
        "listener.stop(); entry._close_loop(entry.LOOP)"
    )
    selected = subprocess.run(
        [sys.executable, "-c", select_code],
        cwd=tmp_path,
        env=runtime_env(LOG_DIR=str(tmp_path / "logs")),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert selected.returncode == 0, selected.stderr[-500:]

    stub = tmp_path / "broken_backends"
    stub.mkdir()
    for name in ("uvloop.py", "winloop.py"):
        (stub / name).write_text(
            "def new_event_loop():\n    raise OSError('loop init failed')\n",
            encoding="utf-8",
        )
    fallback_code = (
        "import asyncio; import Thunder.__main__ as entry; "
        "from Thunder.utils.logger import listener; "
        "assert entry._LOOP_BACKEND is None; "
        "assert isinstance(entry.LOOP, asyncio.AbstractEventLoop); "
        "assert asyncio.get_event_loop() is entry.LOOP; "
        "listener.stop(); entry._close_loop(entry.LOOP)"
    )
    env = runtime_env(LOG_DIR=str(tmp_path / "logs2"))
    env["PYTHONPATH"] = f"{stub}{os.pathsep}{REPO}"
    fallback = subprocess.run(
        [sys.executable, "-c", fallback_code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert fallback.returncode == 0, fallback.stderr[-500:]

    next_stub = tmp_path / "next_backend"
    next_stub.mkdir()
    (next_stub / "uvloop.py").write_text(
        "def new_event_loop():\n    raise ImportError('lazy backend failure')\n",
        encoding="utf-8",
    )
    (next_stub / "winloop.py").write_text(
        "import asyncio\n\ndef new_event_loop():\n    return asyncio.new_event_loop()\n",
        encoding="utf-8",
    )
    next_code = (
        "import asyncio; import Thunder.__main__ as entry; "
        "from Thunder.utils.logger import listener; "
        "assert entry._LOOP_BACKEND is not None; "
        "assert entry._LOOP_BACKEND.__name__ == 'winloop'; "
        "assert isinstance(entry.LOOP, asyncio.AbstractEventLoop); "
        "assert asyncio.get_event_loop() is entry.LOOP; "
        "listener.stop(); entry._close_loop(entry.LOOP)"
    )
    env = runtime_env(LOG_DIR=str(tmp_path / "logs3"))
    env["PYTHONPATH"] = f"{next_stub}{os.pathsep}{REPO}"
    next_run = subprocess.run(
        [sys.executable, "-c", next_code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert next_run.returncode == 0, next_run.stderr[-500:]


async def test_send_with_flood_retry_stops_after_three_attempts(monkeypatch):
    from pyrogram.errors import FloodWait

    admin = pytest.importorskip("Thunder.bot.plugins.admin")
    flood_wait = pytest.importorskip("Thunder.utils.flood_wait")

    async def no_sleep(_delay):
        pass

    attempts = []

    async def operation():
        attempts.append(1)
        raise FloodWait(value=0)

    monkeypatch.setattr(flood_wait.asyncio, "sleep", no_sleep)
    with pytest.raises(FloodWait):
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
    assert "PORT" not in env
    assert "FQDN" not in env


async def test_send_logs_reports_missing_empty_and_present_files(tmp_path, monkeypatch):
    from Thunder.bot.plugins import admin
    from Thunder.utils.messages import MSG_ERROR_GENERIC, MSG_LOG_FILE_CAPTION, MSG_LOG_FILE_EMPTY, MSG_LOG_FILE_MISSING

    missing = tmp_path / "missing.txt"
    replies = []
    documents = []

    async def fake_reply(_message, *, text):
        replies.append(text)

    class FakeLogMsg:
        async def reply_document(self, doc, caption=None):
            documents.append((doc, caption))

    monkeypatch.setattr(admin, "reply", fake_reply)
    monkeypatch.setattr(admin, "LOG_FILE", str(missing))

    await admin.send_logs(None, FakeLogMsg())
    assert replies == [MSG_LOG_FILE_MISSING]
    assert documents == []

    log_dir = tmp_path / "dir.txt"
    log_dir.mkdir()
    monkeypatch.setattr(admin, "LOG_FILE", str(log_dir))
    await admin.send_logs(None, FakeLogMsg())
    assert replies == [MSG_LOG_FILE_MISSING, MSG_LOG_FILE_MISSING]
    assert documents == []

    with monkeypatch.context() as m:
        m.setattr(admin.os, "stat", lambda _path: (_ for _ in ()).throw(PermissionError("denied")))
        await admin.send_logs(None, FakeLogMsg())
    assert replies == [MSG_LOG_FILE_MISSING, MSG_LOG_FILE_MISSING, MSG_ERROR_GENERIC]
    assert documents == []

    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setattr(admin, "LOG_FILE", str(empty))
    await admin.send_logs(None, FakeLogMsg())
    assert replies[-1] == MSG_LOG_FILE_EMPTY
    assert documents == []

    nonempty = tmp_path / "bot.txt"
    nonempty.write_text("line\n", encoding="utf-8")
    monkeypatch.setattr(admin, "LOG_FILE", str(nonempty))
    await admin.send_logs(None, FakeLogMsg())
    assert documents == [(str(nonempty), MSG_LOG_FILE_CAPTION)]


async def test_restart_bot_skips_listener_restart_when_already_running(monkeypatch):
    from Thunder.bot.plugins import admin
    from Thunder.utils.messages import MSG_ERROR_GENERIC

    replies = []
    start_calls = []

    async def fake_reply(_message, *, text):
        replies.append(text)
        return SimpleNamespace(id=1)

    async def fake_add_restart(_msg_id, _chat_id):
        return None

    class RunningListener:
        _thread = object()

        def start(self):
            start_calls.append(1)

    monkeypatch.setattr(admin, "reply", fake_reply)
    monkeypatch.setattr(admin.db, "add_restart_message", fake_add_restart)
    monkeypatch.setattr(admin, "listener", RunningListener())
    monkeypatch.setattr(admin, "_exec_restart", lambda: (_ for _ in ()).throw(OSError("chdir failed")))

    await admin.restart_bot(None, SimpleNamespace(chat=SimpleNamespace(id=999)))
    assert start_calls == []
    assert replies[-1] == MSG_ERROR_GENERIC


async def test_show_stats_batches_psutil_in_one_thread_call(monkeypatch):
    from Thunder.bot.plugins import admin

    thread_calls = []
    replies = []

    async def spy_to_thread(func, *args, **kwargs):
        thread_calls.append(func.__name__)
        return func(*args, **kwargs)

    async def fake_reply(_message, *, text, **_kwargs):
        replies.append(text)

    monkeypatch.setattr(admin.asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(admin, "reply", fake_reply)
    monkeypatch.setattr(admin.psutil, "boot_time", lambda: 100.0)
    monkeypatch.setattr(admin.psutil, "net_io_counters", lambda: SimpleNamespace(bytes_sent=10, bytes_recv=20))
    monkeypatch.setattr(admin.psutil, "cpu_percent", lambda interval=None: 12.5)
    monkeypatch.setattr(admin.psutil, "cpu_count", lambda logical=True: 4)
    monkeypatch.setattr(admin.psutil, "cpu_freq", lambda: SimpleNamespace(current=2400.0))
    monkeypatch.setattr(admin.psutil, "virtual_memory", lambda: SimpleNamespace(total=100, used=40, free=60))
    monkeypatch.setattr(
        admin.psutil,
        "disk_usage",
        lambda _path: SimpleNamespace(percent=50.0, total=200, used=100, free=100),
    )

    await admin.show_stats(None, object())
    assert thread_calls == ["_collect_system_stats"]
    assert len(replies) == 1


def test_exec_restart_restores_cwd_when_execv_raises(monkeypatch):
    from Thunder.bot.plugins import admin

    chdirs = []
    monkeypatch.setattr(admin, "_flush_for_exec", lambda: None)
    monkeypatch.setattr(admin.os, "getcwd", lambda: "/original/cwd")
    monkeypatch.setattr(admin.os, "chdir", lambda path: chdirs.append(str(path)))
    monkeypatch.setattr(admin.os, "execv", lambda _exe, _argv: (_ for _ in ()).throw(OSError("exec failed")))

    with pytest.raises(OSError, match="exec failed"):
        admin._exec_restart()
    assert chdirs[-1] == "/original/cwd"


def test_thunder_skips_update_when_dyno_set(tmp_path):
    bash = require_bash()
    script = tmp_path / "thunder.sh"
    script.write_text((REPO / "thunder.sh").read_text(encoding="utf-8"),
                      encoding="utf-8", newline="\n")
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(
        '#!/usr/bin/env bash\nprintf \'%s\\n\' "$*" >> "$CALL_LOG"\n',
        encoding="utf-8",
        newline="\n",
    )
    python.chmod(0o755)
    (tmp_path / ".git").mkdir()
    call_log = tmp_path / "python-calls.txt"
    env = runtime_env(
        CALL_LOG=str(call_log),
        SELF_UPDATE_ENABLED="1",
        DYNO="web.1",
        UPSTREAM_REPO="https://example.invalid/repo.git",
    )

    result = subprocess.run([bash, str(script), "--check"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, result.stderr[-500:]
    assert call_log.read_text(encoding="utf-8").splitlines() == ["-m Thunder --check"]


async def test_shell_command_preserves_command_whitespace(monkeypatch):
    from Thunder.bot.plugins import admin

    captured = []

    class FakeStatus:
        async def delete(self):
            return None

    async def fake_reply(_msg, *, text, **_kwargs):
        captured.append(("reply", text))
        return FakeStatus()

    class FakeProc:
        async def communicate(self):
            return (b"ok", b"")

    async def fake_subprocess(cmd, **_kwargs):
        captured.append(("cmd", cmd))
        return FakeProc()

    msg = SimpleNamespace(
        text="/shell printf   'a\\tb'   end",
        command=["shell", "printf", "'a\\tb'", "end"],
    )
    monkeypatch.setattr(admin, "reply", fake_reply)
    monkeypatch.setattr(admin.asyncio, "create_subprocess_shell", fake_subprocess)

    await admin.run_shell_command(None, msg)

    assert ("cmd", "printf   'a\\tb'   end") in captured


async def test_shell_command_timeout_kills_and_waits(monkeypatch):
    from Thunder.bot.plugins import admin

    events = []
    edits = []

    class FakeStatus:
        async def edit_text(self, text, **_kwargs):
            edits.append(text)

        async def delete(self):
            return None

    async def fake_reply(_msg, **_kwargs):
        return FakeStatus()

    class FakeProc:
        def __init__(self):
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()

        def kill(self):
            events.append("kill")
            self.stdout.feed_eof()
            self.stderr.feed_eof()

        async def wait(self):
            events.append("wait")
            return -9

    async def fake_subprocess(_cmd, **_kwargs):
        return FakeProc()

    msg = SimpleNamespace(text="/shell sleep 10", command=["shell", "sleep", "10"])
    monkeypatch.setattr(admin, "_SHELL_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(admin, "reply", fake_reply)
    monkeypatch.setattr(admin.asyncio, "create_subprocess_shell", fake_subprocess)

    await admin.run_shell_command(None, msg)

    assert events == ["kill", "wait"]
    assert edits
    assert "timed out after 0.05s" in edits[0]


async def test_shell_command_caps_output_and_drains_pipes(monkeypatch):
    from Thunder.bot.plugins import admin

    replies = []

    class FakeStatus:
        async def delete(self):
            return None

    async def fake_reply(_msg, *, text, **_kwargs):
        replies.append(text)
        return FakeStatus()

    stdout_reader = asyncio.StreamReader()
    stdout_reader.feed_data(b"a" * 70000 + b"c" * 70000)
    stdout_reader.feed_eof()
    stderr_reader = asyncio.StreamReader()
    stderr_reader.feed_data(b"b" * 32)
    stderr_reader.feed_eof()

    class FakeProc:
        stdout = stdout_reader
        stderr = stderr_reader

        async def wait(self):
            return 0

    async def fake_subprocess(_cmd, **_kwargs):
        return FakeProc()

    msg = SimpleNamespace(text="/shell noisy", command=["shell", "noisy"])
    monkeypatch.setattr(admin, "_SHELL_MAX_OUTPUT_BYTES", 8)
    monkeypatch.setattr(admin, "reply", fake_reply)
    monkeypatch.setattr(admin.asyncio, "create_subprocess_shell", fake_subprocess)

    await admin.run_shell_command(None, msg)

    assert stdout_reader.at_eof()
    assert stderr_reader.at_eof()
    assert await stdout_reader.read() == b""
    assert await stderr_reader.read() == b""
    assert "a" * 8 in replies[-1]
    assert "a" * 9 not in replies[-1]
    assert "b" * 8 in replies[-1]
    assert "b" * 9 not in replies[-1]



async def test_terminate_shell_process_propagates_cancellation():
    from Thunder.bot.plugins import admin

    started = asyncio.Event()
    cancelled = asyncio.Event()

    class HangingProc:
        def kill(self):
            return None

        async def wait(self):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

    task = asyncio.create_task(admin._terminate_shell_process(HangingProc()))
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)
    assert cancelled.is_set()
