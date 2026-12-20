"""Verify update.py preconditions and rollback in isolated project copies."""
import errno
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from update_helpers import (
    BASE_ENV,
    GIT_ENV,
    REPO,
    force_rmtree,
    git_path_entries,
    load_update,
    make_sandbox,
    make_upstream,
    require_bash,
    run_update,
    stub_installers,
)

SESSIONS_COLS = ("dc_id INTEGER PRIMARY KEY, api_id INTEGER, test_mode INTEGER, "
                 "auth_key BLOB, date INTEGER, user_id INTEGER, is_bot INTEGER")
SESSIONS_COLS_V7 = SESSIONS_COLS + ", server_address TEXT, port INTEGER"


def _write_session(path, version, columns=SESSIONS_COLS, update_state=True,
                   username_peer_id=False, extra_columns=0):
    """Write a session shaped like the claimed version."""
    connection = sqlite3.connect(str(path))
    connection.execute(f"CREATE TABLE sessions ({columns})")
    connection.execute(
        "CREATE TABLE peers (id INTEGER PRIMARY KEY, access_hash INTEGER, "
        "type INTEGER NOT NULL, phone_number TEXT, last_update_on INTEGER)")
    connection.execute(
        "CREATE TABLE usernames (id INTEGER, username TEXT"
        f"{', peer_id INTEGER' if username_peer_id else ''})")
    if update_state:
        connection.execute(
            "CREATE TABLE update_state (id INTEGER PRIMARY KEY, pts INTEGER, "
            "qts INTEGER, date INTEGER, seq INTEGER)")
    connection.execute("CREATE TABLE version (number INTEGER)")
    connection.execute("INSERT INTO version VALUES (?)", (version,))
    placeholders = ", ".join(["2", "123456", "0", "?", "0", "1", "1"] + ["NULL"] * extra_columns)
    connection.execute(f"INSERT INTO sessions VALUES ({placeholders})", (b"x" * 256,))
    connection.commit()
    connection.close()


def test_only_sessions_the_library_cannot_open_are_reported(tmp_path, monkeypatch):
    """Report the files the library refuses, not every schema difference."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SESSION_DIR", raising=False)
    module = load_update()

    _write_session(tmp_path / "pyrofork.session", 4)
    _write_session(tmp_path / "migratable.session", 7, SESSIONS_COLS_V7,
                   username_peer_id=True, extra_columns=2)
    _write_session(tmp_path / "current.session", 8, SESSIONS_COLS_V7,
                   username_peer_id=True, extra_columns=2)
    (tmp_path / "garbage.session").write_bytes(b"not a database at all")
    (tmp_path / "notes.txt").write_text("ignore me")

    found = module._stale_sessions()

    assert any("pyrofork.session" in entry for entry in found), \
        "a session the library cannot open must be reported"
    assert not any("migratable.session" in entry for entry in found), \
        "a session the library migrates must not be reported; deleting it logs the bot out"
    assert not any("current.session" in entry for entry in found), \
        "the current session must not be reported"
    assert not any("garbage" in entry for entry in found), \
        "a file that is not a session database must be skipped, not crash the update"
    assert not any("notes" in entry for entry in found), "only *.session files are sessions"


def test_stale_sessions_honors_session_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setenv("SESSION_DIR", str(session_dir))
    module = load_update()

    _write_session(session_dir / "old.session", 4)
    found = module._stale_sessions()

    assert any("old.session" in entry for entry in found)


def test_stale_sessions_handles_uri_special_characters(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    session_dir = tmp_path / "sessions#1"
    session_dir.mkdir()
    monkeypatch.setenv("SESSION_DIR", str(session_dir))
    module = load_update()

    _write_session(session_dir / "old#v4.session", 4)
    found = module._stale_sessions()

    assert any("old#v4.session" in entry for entry in found)


def test_an_uncheckpointed_session_is_not_reported_as_unreadable(tmp_path, monkeypatch):
    """A session whose pages are still in the -wal sidecar must survive the check."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SESSION_DIR", raising=False)
    module = load_update()

    _write_session(tmp_path / "control.session", 4)
    connection = sqlite3.connect(str(tmp_path / "unclean.session"))
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute(f"CREATE TABLE sessions ({SESSIONS_COLS_V7})")
    connection.execute(
        "CREATE TABLE peers (id INTEGER PRIMARY KEY, access_hash INTEGER, "
        "type INTEGER NOT NULL, phone_number TEXT, last_update_on INTEGER)")
    connection.execute("CREATE TABLE usernames (id INTEGER, username TEXT, peer_id INTEGER)")
    connection.execute(
        "CREATE TABLE update_state (id INTEGER PRIMARY KEY, pts INTEGER, "
        "qts INTEGER, date INTEGER, seq INTEGER)")
    connection.execute("CREATE TABLE version (number INTEGER)")
    connection.execute("INSERT INTO version VALUES (8)")
    connection.execute(
        "INSERT INTO sessions VALUES (2, 123456, 0, ?, 0, 1, 1, NULL, NULL)",
        (b"x" * 256,))
    connection.commit()
    try:
        assert (tmp_path / "unclean.session-wal").exists(), \
            "the fixture needs a WAL sidecar to be meaningful"

        found = module._stale_sessions()

        assert any("control.session" in entry for entry in found), (
            "known-unreadable control.session was not reported"
        )
        assert not any("unclean.session" in entry for entry in found), (
            "a session readable through its WAL was reported as unreadable; the "
            "snapshot must include committed WAL content, not just the main file"
        )
    finally:
        connection.close()


def test_stale_sessions_ignores_non_files(tmp_path):
    (tmp_path / "dir.session").mkdir()
    (tmp_path / "notes.session").write_text("not sqlite", encoding="utf-8")
    code = (
        "import sys; sys.path.insert(0, 'tests'); "
        "from update_helpers import load_update; "
        "module = load_update(); "
        "assert module._stale_sessions() == []; "
        "assert 'pyrogram' not in sys.modules"
    )
    env = {**BASE_ENV, "SESSION_DIR": str(tmp_path), "LOG_DIR": str(tmp_path / "logs")}
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO, env=env,
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr[-500:]


@pytest.mark.skipif(os.name == "nt", reason="chmod does not block listdir on Windows")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root bypasses chmod 0o000")
def test_stale_sessions_unreadable_dir(tmp_path, monkeypatch):
    locked = tmp_path / "locked"
    locked.mkdir()
    os.chmod(locked, 0o000)
    try:
        monkeypatch.setenv("SESSION_DIR", str(locked))
        assert load_update()._stale_sessions() == []
    finally:
        os.chmod(locked, 0o700)


def test_process_environment_wins_over_updater_config(tmp_path, monkeypatch):
    (tmp_path / "config.env").write_text(
        "UPSTREAM_REPO=https://file.invalid/repo.git\nUPSTREAM_BRANCH=file-branch\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("UPSTREAM_REPO", "https://process.invalid/repo.git")
    monkeypatch.setenv("UPSTREAM_BRANCH", "process-branch")

    module = load_update()

    assert module.UPSTREAM_REPO == "https://process.invalid/repo.git"
    assert module.UPSTREAM_BRANCH == "process-branch"


def test_importing_update_has_no_recovery_side_effects(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    backup = tmp_path / ".config.env.thunder.tmp"
    backup.write_text("KEEP=1\n", encoding="utf-8")
    monkeypatch.chdir(app)

    module = load_update()

    assert backup.exists()
    assert not (app / "config.env").exists()

    module._recover_config_env()
    assert not backup.exists()
    assert (app / "config.env").read_text(encoding="utf-8") == "KEEP=1\n"


def test_no_checkout_requests_bootstrap_without_probing_git(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.chdir(app)
    module = load_update()
    monkeypatch.delenv("SELF_UPDATE_ENABLED", raising=False)
    monkeypatch.delenv("DYNO", raising=False)

    def unexpected_git(*args, **kwargs):
        pytest.fail("preflight must not invoke git when there is no checkout")

    monkeypatch.setattr(module, "srun", unexpected_git)

    assert module._preflight("https://example.invalid/repo.git", "main") == module._BOOTSTRAP


def test_rebootstrap_marker_recovers_a_stale_checkout(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.chdir(app)
    module = load_update()
    monkeypatch.delenv("SELF_UPDATE_ENABLED", raising=False)
    monkeypatch.delenv("DYNO", raising=False)
    (app / ".git").mkdir()
    (tmp_path / ".thunder-rebootstrap").write_text("stale\n", encoding="utf-8")

    class Completed:
        returncode = 0
        stdout = b""
        stderr = b""

    def fake_run(command, **kwargs):
        if "--version" in command:
            return Completed()
        pytest.fail("after stale-checkout recovery no git command may run")

    monkeypatch.setattr(module, "srun", fake_run)

    assert module._preflight("https://example.invalid/repo.git", "main") == module._BOOTSTRAP
    assert not (app / ".git").exists()
    assert not (tmp_path / ".thunder-rebootstrap").exists()


def test_local_state_collision_detects_generated_descendants(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    module = load_update()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "local.env").write_text("secret\n", encoding="utf-8")

    class Tracked:
        returncode = 0
        stdout = b"data\0"
        stderr = b""

    monkeypatch.setattr(module, "_git", lambda *args, **kwargs: Tracked())

    assert module._local_state_collision() == str(Path("data") / "local.env")


def test_validation_timeout_is_a_failed_validation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    module = load_update()

    def timeout(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs.get("timeout", 1))

    monkeypatch.setattr(module, "srun", timeout)

    assert module._validate() is False


def test_bootstrap_timeout_does_not_log_upstream_credentials(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.chdir(app)
    module = load_update()
    messages = []
    monkeypatch.setattr(module.logger, "error", messages.append)

    def timeout(*command, **kwargs):
        if "init" in command:
            return type("Done", (), {"returncode": 0})()
        raise subprocess.TimeoutExpired(command, kwargs.get("timeout", 1))

    monkeypatch.setattr(module, "_git", timeout)

    assert module._bootstrap_checkout("https://user:secret-token@example.invalid/repo.git", "main") is False
    assert "secret-token" not in " ".join(messages)


def test_git_env_strips_repository_selectors(monkeypatch):
    module = load_update()
    for key in module._GIT_LOCATION_VARS:
        monkeypatch.setenv(key, "/other/repository")
    env = module._git_env()
    assert not any(key in env for key in module._GIT_LOCATION_VARS)
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_lock_creation_failure_is_a_safe_abort(tmp_path, monkeypatch):
    root = tmp_path / "app"
    root.mkdir()
    monkeypatch.chdir(root)
    module = load_update()
    monkeypatch.setattr(module, "__file__", str(root / "update.py"))
    monkeypatch.setenv("UPSTREAM_REPO", "https://example.invalid/repo.git")

    def fail_open(*args, **kwargs):
        raise OSError("read-only parent")

    monkeypatch.setattr(module.os, "open", fail_open)
    assert module._acquire_lock() is None
    assert module.main() == 1


def test_lock_contention_is_busy(tmp_path, monkeypatch):
    root = tmp_path / "app"
    root.mkdir()
    monkeypatch.chdir(root)
    module = load_update()
    if module.fcntl is None:
        pytest.skip("POSIX flock required")

    def fail_flock(*args):
        raise OSError("locked")

    monkeypatch.setattr(module.fcntl, "flock", fail_flock)
    with pytest.raises(module.UpdateBusyError):
        module._acquire_lock()


def test_windows_lock_contention_is_busy(tmp_path, monkeypatch):
    if os.name != "nt":
        pytest.skip("Windows msvcrt locking path")
    root = tmp_path / "app"
    root.mkdir()
    monkeypatch.chdir(root)
    module = load_update()

    lock_fd = module._acquire_lock()
    assert lock_fd is not None
    try:
        with pytest.raises(module.UpdateBusyError):
            module._acquire_lock()
    finally:
        module._release_lock(lock_fd)


def test_bootstrap_marker_cleared_when_checkout_is_absent(tmp_path, monkeypatch):
    root = tmp_path / "app"
    root.mkdir()
    monkeypatch.chdir(root)
    module = load_update()
    monkeypatch.delenv("SELF_UPDATE_ENABLED", raising=False)
    monkeypatch.delenv("DYNO", raising=False)
    marker = tmp_path / ".thunder-bootstrap"
    marker.write_text("stale\n", encoding="utf-8")

    module._drop_checkout()
    assert not marker.exists()

    marker.write_text("stale\n", encoding="utf-8")
    rebootstrap = tmp_path / ".thunder-rebootstrap"
    rebootstrap.write_text("stale\n", encoding="utf-8")
    assert module._preflight("https://example.invalid/repo.git", "main") == module._BOOTSTRAP
    assert not marker.exists()
    assert not rebootstrap.exists()


def test_remote_probe_timeout_is_reported(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.chdir(app)
    module = load_update()
    (app / ".git").mkdir()
    monkeypatch.delenv("SELF_UPDATE_ENABLED", raising=False)
    monkeypatch.delenv("DYNO", raising=False)
    messages = []
    monkeypatch.setattr(module.logger, "error", messages.append)

    class Completed:
        returncode = 0
        stdout = b""
        stderr = b""

    def fake_run(command, **kwargs):
        if command[:2] == ["git", "ls-remote"]:
            raise subprocess.TimeoutExpired(command, 30)
        return Completed()

    monkeypatch.setattr(module, "srun", fake_run)

    assert module._preflight("https://user:secret-token@example.invalid/repo.git", "main") is False
    assert any("Could not reach" in message for message in messages)
    assert all("secret-token" not in message for message in messages)


@pytest.mark.parametrize(("name", "value"), [
    ("SELF_UPDATE_ENABLED", "0"),
    ("SELF_UPDATE_ENABLED", "false"),
    ("SELF_UPDATE_ENABLED", "garbage"),
    ("DYNO", "web.1"),
])
def test_container_update_explains_redeploy(tmp_path, monkeypatch, name, value):
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.chdir(app)
    module = load_update()
    monkeypatch.delenv("SELF_UPDATE_ENABLED", raising=False)
    monkeypatch.delenv("DYNO", raising=False)
    monkeypatch.setenv(name, value)
    messages = []
    monkeypatch.setattr(module.logger, "info", messages.append)

    assert module._preflight("https://example.invalid/repo.git", "main") is None
    assert any("rebuild and redeploy" in message.lower() for message in messages)


def test_self_update_enabled_strips_outer_whitespace_and_quotes(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.chdir(app)
    module = load_update()
    monkeypatch.delenv("DYNO", raising=False)
    # A checkout must not override a quoted "false": no git or installer call is safe here.
    (app / ".git").mkdir()
    monkeypatch.setenv("SELF_UPDATE_ENABLED", ' "false" ')

    def reject_command(*args, **kwargs):
        pytest.fail("a disabled self-update must not invoke git or an installer")

    monkeypatch.setattr(module, "srun", reject_command)

    assert module._preflight("https://example.invalid/repo.git", "main") is None


def test_self_update_enabled_accepts_a_quoted_true(tmp_path, monkeypatch):
    """The same quote normalization must still enable updates when asked to."""
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.chdir(app)
    module = load_update()
    monkeypatch.delenv("DYNO", raising=False)
    (app / ".git").mkdir()
    monkeypatch.setenv("SELF_UPDATE_ENABLED", ' "true" ')

    class OK:
        returncode = 0
        stdout = b""
        stderr = b""

    monkeypatch.setattr(module, "srun", lambda *args, **kwargs: OK())

    assert module._preflight("https://example.invalid/repo.git", "main") is True


def test_snapshot_excludes_env_files_archives_and_virtualenvs(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.chdir(app)
    module = load_update()
    secrets = [".env", "config.env", "docker.env", "deploy/prod.env", "source.tar.gz",
               ".venv/pyvenv.cfg", "venv/bin/python"]
    for relative in secrets:
        target = app / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("secret\n", encoding="utf-8")

    module._snapshot()

    backup = tmp_path / "thunder_rollback"
    for relative in secrets:
        assert not (backup / relative).exists(), f"{relative} must not enter the rollback copy"


@pytest.mark.skipif(os.name == "nt", reason="symlinks may require elevated privileges on Windows")
def test_prune_removes_symlinks_without_following_targets(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    module = load_update()
    external = tmp_path / "external"
    external.mkdir()
    keep = external / "important.txt"
    keep.write_text("untouched\n", encoding="utf-8")

    link = tmp_path / "app_link"
    link.symlink_to(external, target_is_directory=True)

    module._prune(str(link))

    assert not link.is_symlink()
    assert keep.is_file()


def test_move_file_handles_cross_device_exdev(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    module = load_update()
    src = tmp_path / "config.env"
    dst = tmp_path / "backup.env"
    src.write_text("TOKEN=1\n", encoding="utf-8")
    pid_collision = tmp_path / f".{dst.name}.tmp.{os.getpid()}"
    pid_collision.write_text("OTHER=1\n", encoding="utf-8")

    real_replace = module.replace

    def raise_exdev(_src, _dst):
        if _src == str(src):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_replace(_src, _dst)

    monkeypatch.setattr(module, "replace", raise_exdev)
    module._move_file(str(src), str(dst))

    assert not src.exists()
    assert dst.read_text(encoding="utf-8") == "TOKEN=1\n"
    assert pid_collision.read_text(encoding="utf-8") == "OTHER=1\n"


def test_move_file_exdev_cleans_temp_file_on_failure(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    module = load_update()
    src = tmp_path / "config.env"
    dst = tmp_path / "backup.env"
    src.write_text("TOKEN=1\n", encoding="utf-8")

    def fail_replace(_src, _dst):
        if _src == str(src):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        raise OSError(errno.EIO, "disk error")

    monkeypatch.setattr(module, "replace", fail_replace)
    with pytest.raises(OSError, match="disk error"):
        module._move_file(str(src), str(dst))

    assert src.read_text(encoding="utf-8") == "TOKEN=1\n"
    assert not dst.exists()
    assert list(tmp_path.glob(f".{dst.name}.tmp.*")) == []


def test_on_rmtree_error_skips_chmod_for_links(tmp_path, monkeypatch):
    module = load_update()
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                       check=True, capture_output=True, text=True)
    else:
        link.symlink_to(target, target_is_directory=True)

    chmod_calls = []
    monkeypatch.setattr(module, "chmod", lambda p, mode: chmod_calls.append((p, mode)))
    retried = []
    try:
        module._on_rmtree_error(retried.append, str(link), PermissionError("denied"))
        assert chmod_calls == []
        assert retried == [str(link)]
    finally:
        force_rmtree(link)


def test_dependency_install_failure_aborts_the_update(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    module = load_update()
    stub_installers(monkeypatch, module)
    (tmp_path / "requirements.txt").write_text("example-package\n", encoding="utf-8")
    messages = []
    monkeypatch.setattr(module.logger, "error", messages.append)

    class Failed:
        returncode = 1
        stderr = b"install failed"
        stdout = b""

    monkeypatch.setattr(module, "srun", lambda *args, **kwargs: Failed())

    with pytest.raises(module.DependencyUpdateError):
        module._install_requirements()
    assert any("update aborted" in message for message in messages)


def test_missing_installers_do_not_raise_dependency_update_error(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    module = load_update()
    stub_installers(monkeypatch, module, pip=False, uv=False)
    (tmp_path / "requirements.txt").write_text("example-package\n", encoding="utf-8")

    def reject_command(*args, **kwargs):
        pytest.fail("no installer was reported as available")

    monkeypatch.setattr(module, "srun", reject_command)

    assert module._install_requirements() == (False, False)


def test_failed_pip_without_uv_is_treated_as_unsafe(tmp_path, monkeypatch):
    """A failed pip invocation is assumed to have touched packages."""
    monkeypatch.chdir(tmp_path)
    module = load_update()
    stub_installers(monkeypatch, module, pip=True, uv=False)
    (tmp_path / "requirements.txt").write_text("example-package\n", encoding="utf-8")

    class MissingPip:
        returncode = 1
        stdout = b""
        stderr = b"/usr/bin/python: No module named pip\n"

    monkeypatch.setattr(module, "srun", lambda *args, **kwargs: MissingPip())

    with pytest.raises(module.DependencyUpdateError):
        module._install_requirements()


def test_failed_pip_and_uv_that_cannot_launch_is_treated_as_unsafe(tmp_path, monkeypatch):
    """Only the availability probes can prove nothing was installed."""
    monkeypatch.chdir(tmp_path)
    module = load_update()
    stub_installers(monkeypatch, module)
    (tmp_path / "requirements.txt").write_text("example-package\n", encoding="utf-8")

    class MissingPip:
        returncode = 1
        stdout = b""
        stderr = b"/usr/bin/python: No module named pip\n"

    def fake_run(command, **kwargs):
        if "-m" in command and "pip" in command:
            return MissingPip()
        raise OSError("uv vanished")

    monkeypatch.setattr(module, "srun", fake_run)

    with pytest.raises(module.DependencyUpdateError):
        module._install_requirements()


def test_no_module_named_pip_falls_back_to_uv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    module = load_update()
    stub_installers(monkeypatch, module)
    (tmp_path / "requirements.txt").write_text("example-package\n", encoding="utf-8")
    commands = []

    class OK:
        returncode = 0
        stdout = b""
        stderr = b""

    class MissingPip:
        returncode = 1
        stdout = b""
        stderr = b"No module named pip"

    def fake_run(command, **kwargs):
        commands.append(command)
        return MissingPip() if "-m" in command and "pip" in command else OK()

    monkeypatch.setattr(module, "srun", fake_run)

    assert module._install_requirements() == (True, True)
    assert len(commands) == 2
    assert commands[1][0] == "uv"


def test_no_installer_exits_one_and_thunder_starts_the_bot(tmp_path):
    """An unavailable installer aborts safely; thunder.sh then starts the bot on rc 1."""
    upstream_root, bare = make_upstream()
    root, sandbox = make_sandbox()
    try:
        # Hide pip from find_spec and make -m pip fail; uv stays off PATH.
        stub = tmp_path / "pythonpath"
        stub.mkdir()
        (stub / "pip.py").write_text(
            "import sys\nsys.stderr.write('No module named pip\\n')\nraise SystemExit(1)\n",
            encoding="utf-8")
        (stub / "sitecustomize.py").write_text(
            "import importlib.util\n"
            "_find_spec = importlib.util.find_spec\n"
            "def _no_pip(name, package=None):\n"
            "    return None if name == 'pip' else _find_spec(name, package)\n"
            "importlib.util.find_spec = _no_pip\n",
            encoding="utf-8")
        if os.name == "nt":
            entries = git_path_entries()
            assert entries, "git is required to reach the upstream"
            isolated_path = os.pathsep.join(str(entry) for entry in entries)
        else:
            git_bin = shutil.which("git")
            assert git_bin, "git is required to reach the upstream"
            git_only = tmp_path / "git_bin"
            git_only.mkdir()
            (git_only / "git").symlink_to(git_bin)
            isolated_path = str(git_only)
        env = dict(BASE_ENV)
        env.update({
            "UPSTREAM_REPO": str(bare),
            "UPSTREAM_BRANCH": "main",
            "PYTHONPATH": str(stub),
            "PATH": isolated_path,
        })
        assert shutil.which("uv", path=env["PATH"]) is None

        result = subprocess.run([sys.executable, "update.py"], cwd=sandbox, env=env,
                                capture_output=True, text=True, timeout=300)

        assert result.returncode == 1, (result.stdout + result.stderr)[-800:]
        assert not (sandbox / "UPSTREAM_MARKER.txt").exists(), "nothing may be applied"
        assert (sandbox / "config.env").read_text(encoding="utf-8").startswith("KEEP_ME")
        assert "Nothing in the environment was changed" in result.stdout + result.stderr
    finally:
        force_rmtree(root)
        force_rmtree(upstream_root)

    bash = require_bash()
    launch = tmp_path / "launch"
    launch.mkdir()
    shutil.copyfile(REPO / "thunder.sh", launch / "thunder.sh")
    (launch / ".git").mkdir()
    fake_python = launch / ".venv" / "bin" / "python"
    fake_python.parent.mkdir(parents=True)
    fake_python.write_text(
        "#!/bin/sh\n"
        "printf 'FAKE PYTHON: %s\\n' \"$*\"\n"
        "if [ \"$1\" = update.py ]; then exit \"${FAKE_UPDATE_RC:-1}\"; fi\n"
        "exit 0\n",
        encoding="utf-8")
    fake_python.chmod(0o755)
    launch_env = dict(BASE_ENV)
    launch_env["FAKE_UPDATE_RC"] = "1"

    launched = subprocess.run([bash, "thunder.sh", "--verbose"], cwd=launch, env=launch_env,
                              capture_output=True, text=True, timeout=60)

    assert launched.returncode == 0, launched.stderr[-500:]
    assert "FAKE PYTHON: update.py" in launched.stdout
    assert "starting with current code" in launched.stdout
    assert "FAKE PYTHON: -m Thunder --verbose" in launched.stdout, \
        "rc 1 must fall through to starting the bot"

    launch_env["FAKE_UPDATE_RC"] = "3"
    busy = subprocess.run([bash, "thunder.sh", "--verbose"], cwd=launch, env=launch_env,
                          capture_output=True, text=True, timeout=60)
    assert busy.returncode == 3, busy.stderr[-500:]
    assert "another update is running" in busy.stderr
    assert "FAKE PYTHON: -m Thunder" not in busy.stdout


def test_main_returns_unsafe_status_after_dependency_failure(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    module = load_update()
    monkeypatch.chdir(app)
    monkeypatch.setattr(module, "__file__", str(app / "update.py"))
    monkeypatch.delenv("UPSTREAM_REPO", raising=False)
    monkeypatch.setattr(module, "UPSTREAM_REPO", "https://example.invalid/repo.git")

    def fail(*args, **kwargs):
        raise module.DependencyUpdateError("dependency installation failed")

    monkeypatch.setattr(module, "_run_update", fail)

    assert module.main() == 2


def test_refuses_when_upstream_unset():
    root, sandbox = make_sandbox()
    try:
        result = run_update(sandbox, upstream="")
        assert result.returncode == 0
        assert (sandbox / ".git" / "CANARY").exists()
    finally:
        force_rmtree(root)


def test_refuses_when_git_is_missing():
    root, sandbox = make_sandbox()
    try:
        env = dict(BASE_ENV)
        env["UPSTREAM_REPO"] = "https://example.invalid/x.git"
        env["PATH"] = "/nonexistent"
        result = subprocess.run([sys.executable, "update.py"], cwd=sandbox,
                                env=env, capture_output=True, text=True,
                                timeout=180)
        assert result.returncode == 1
        assert (sandbox / ".git" / "CANARY").exists(), "history must survive"
    finally:
        force_rmtree(root)


def test_concurrent_update_is_skipped_without_touching_the_tree(monkeypatch):
    root, sandbox = make_sandbox()
    monkeypatch.chdir(sandbox)
    module = load_update()
    lock_fd = module._acquire_lock()
    assert lock_fd is not None
    try:
        env = dict(BASE_ENV)
        env["UPSTREAM_REPO"] = "https://example.invalid/x.git"
        result = subprocess.run([sys.executable, "update.py"], cwd=sandbox, env=env,
                                capture_output=True, text=True, timeout=180)

        assert result.returncode == 3, result.stderr[-500:]
        assert "already running" in (result.stdout + result.stderr)
        assert (sandbox / "config.env").read_text(encoding="utf-8") == "KEEP_ME=1\n"
        assert not (sandbox / "UPSTREAM_MARKER.txt").exists()
    finally:
        module._release_lock(lock_fd)
        force_rmtree(root)


def test_bootstrap_without_git_fails_safely():
    """A bootstrap that cannot run git leaves a source-only deployment untouched."""
    root, sandbox = make_sandbox()
    try:
        force_rmtree(sandbox / ".git")
        assert not (sandbox / ".git").exists()

        env = dict(BASE_ENV)
        env["UPSTREAM_REPO"] = "https://example.invalid/x.git"
        env["PATH"] = "/nonexistent"
        result = subprocess.run([sys.executable, "update.py"], cwd=sandbox,
                                env=env, capture_output=True, text=True,
                                timeout=180)
        assert result.returncode == 1, result.stderr[-500:]
        assert not (sandbox / ".git").exists(), "a failed bootstrap must not leave a repo"
        assert not (root / ".thunder-bootstrap").exists(), "a failed bootstrap must clear its marker"
        assert (sandbox / "config.env").exists(), "nothing may be touched"
        assert (sandbox / "update.py").exists(), "code must be left intact"
    finally:
        force_rmtree(root)


def test_refuses_unreachable_remote(tmp_path):
    root, sandbox = make_sandbox()
    try:
        missing = (tmp_path / "missing.git").as_uri()
        result = run_update(sandbox, upstream=missing)
        assert result.returncode == 1
        assert (sandbox / ".git" / "CANARY").exists(), "history must survive"
    finally:
        force_rmtree(root)


def test_refuses_missing_branch():
    upstream_root, bare = make_upstream()
    root, sandbox = make_sandbox()
    try:
        result = run_update(sandbox, upstream=str(bare), branch="does-not-exist")
        assert result.returncode == 1
        assert (sandbox / ".git" / "CANARY").exists()
    finally:
        force_rmtree(root)
        force_rmtree(upstream_root)


def test_successful_update_applies_upstream_and_keeps_config_and_history():
    upstream_root, bare = make_upstream()
    root, sandbox = make_sandbox()
    try:
        result = run_update(sandbox, upstream=str(bare))
        assert result.returncode == 0, result.stderr[-500:]
        assert (sandbox / "UPSTREAM_MARKER.txt").exists()
        assert (sandbox / "config.env").read_text().startswith("KEEP_ME")

        assert (sandbox / ".git" / "CANARY").exists(), \
            "a successful update must not replace the user's repository"
        remotes = subprocess.run(["git", "remote", "-v"], cwd=sandbox, env=GIT_ENV,
                                 capture_output=True, text=True, check=True, timeout=120)
        assert not remotes.stdout.strip(), "the updater must not add or change remotes"
    finally:
        force_rmtree(root)
        force_rmtree(upstream_root)


def test_update_is_idempotent():
    upstream_root, bare = make_upstream()
    root, sandbox = make_sandbox()
    try:
        assert run_update(sandbox, upstream=str(bare)).returncode == 0
        assert run_update(sandbox, upstream=str(bare)).returncode == 0
        assert (sandbox / "config.env").exists()
    finally:
        force_rmtree(root)
        force_rmtree(upstream_root)


def test_broken_upstream_rolls_back():
    """A broken upstream that fails bytecode compilation is rolled back."""
    upstream_root, bare = make_upstream(broken=True)
    root, sandbox = make_sandbox()
    try:
        result = run_update(sandbox, upstream=str(bare))
        # Installer ran: exit 2.
        assert result.returncode == 2
        assert not (sandbox / "Thunder" / "broken_syntax.py").exists(), \
            "the file the failed update added must be removed"
        assert (sandbox / "config.env").exists()
        assert (sandbox / "update.py").exists(), "original code restored"
    finally:
        force_rmtree(root)
        force_rmtree(upstream_root)


def test_force_rmtree_removes_directory_links_without_following(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    keep = target / "keep.txt"
    keep.write_text("keep\n", encoding="utf-8")
    link = tmp_path / "link"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                       check=True, capture_output=True, text=True)
    else:
        link.symlink_to(target, target_is_directory=True)

    try:
        force_rmtree(link)
        assert not link.exists()
        assert not link.is_symlink()
        assert not link.is_junction()
        assert keep.read_text(encoding="utf-8") == "keep\n"
    finally:
        if link.is_symlink() or link.is_junction():
            force_rmtree(link)


def test_redact_url_masks_credentials_queries_and_invalid_urls():
    module = load_update()

    assert module._redact_url("http://[invalid") == "<redacted-url>"
    redacted = module._redact_url(
        "https://user:s3cr3t@example.test/repo.git?token=t1&api_key=k1&ok=1#password=p1&keep=2"
    )
    for secret in ("user", "s3cr3t", "t1", "k1", "p1"):
        assert secret not in redacted
    for expected in ("token=%2A%2A%2A", "api_key=%2A%2A%2A", "password=%2A%2A%2A", "ok=1", "keep=2"):
        assert expected in redacted
    assert "***@example.test" in redacted
    assert module._redact_url(
        "https://example.test/repo.git?ok=1;token=s3cr3t#keep=2;password=p2"
    ) == "https://example.test/repo.git?ok=1;token=%2A%2A%2A#keep=2;password=%2A%2A%2A"
    assert module._redact_url("user:pass@github.com:org/repo.git") == "***@github.com:org/repo.git"
    assert module._redact_url("user:p@ss@github.com:org/repo.git") == "***@github.com:org/repo.git"
    assert module._redact_url("user:p:a@s@s@github.com:org/repo.git") == "***@github.com:org/repo.git"
    assert module._redact_url("user:p@ss@[::1]:org/repo.git") == "***@[::1]:org/repo.git"
    assert module._redact_url("user:p@ss@github.com:org/repo@v1") == "***@github.com:org/repo@v1"
    assert module._redact_url(
        "user:p@ss@github.com:org/repo.git?token=t1;ok=1&next=https://example.test#password=p1"
    ) == "***@github.com:org/repo.git?token=%2A%2A%2A;ok=1&next=https://example.test#password=%2A%2A%2A"
    assert module._redact_url("https:user:pass@github.com/org/repo.git") == "***@github.com/org/repo.git"
    assert module._redact_url("user:pass@github.com/org/repo.git") == "***@github.com/org/repo.git"
    assert module._redact_url("user:pass@[invalid") == "<redacted-url>"
    assert module._redact_url("git@github.com:org/repo.git") == "git@github.com:org/repo.git"
    assert module._redact_url("git@github.com:repo@v1") == "git@github.com:repo@v1"
    assert module._redact_url(
        "git@github.com:org/repo.git?token=t1#secret=s1"
    ) == "git@github.com:org/repo.git?token=%2A%2A%2A#secret=%2A%2A%2A"
    assert module._redact_url(
        "https://example.com/r#?access_token=s1"
    ) == "https://example.com/r#?access_token=%2A%2A%2A"
    assert module._redact_url(
        "https://example.com/r#foo?token=s1&keep=2"
    ) == "https://example.com/r#foo?token=%2A%2A%2A&keep=2"
    assert module._redact_url(
        "https://example.com/r#?token=abc?def"
    ) == "https://example.com/r#?token=%2A%2A%2A"
    assert module._redact_url(
        "https://example.com/r?token=abc?def"
    ) == "https://example.com/r?token=%2A%2A%2A"
    assert module._redact_url(
        "https://example.test/repo.git#token=prefix?private-suffix"
    ) == "https://example.test/repo.git#token=%2A%2A%2A"
    assert module._redact_url(
        "https://example.com/r#route?next=/x?token=s1"
    ) == "https://example.com/r#route?next=/x?token=%2A%2A%2A"
    assert module._redact_url(
        "https://example.com/r#a=1?b=2#token=s1"
    ) == "https://example.com/r#a=1?b=2#token=%2A%2A%2A"
    assert module._redact_url(
        "https://example.com/r#a=1#token=s1?suf"
    ) == "https://example.com/r#a=1#token=%2A%2A%2A"
    assert module._redact_url(
        "https://example.com/r?next=https://evil.test/?token=s1"
    ) == "https://example.com/r?next=https://evil.test/?token=%2A%2A%2A"
    assert module._redact_url("https://example.com/r?" + "route?" * 1000 + "token=value") == "<redacted-url>"


def test_local_state_collision_detects_generated_ancestor(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    module = load_update()
    (tmp_path / "config.env").write_text("SECRET=1\n", encoding="utf-8")

    class Tracked:
        returncode = 0
        stdout = b"config.env/sub\0"
        stderr = b""

    monkeypatch.setattr(module, "_git", lambda *args, **kwargs: Tracked())

    assert module._local_state_collision() == "config.env"


def test_clear_bootstrap_marker_returns_false_on_oserror(tmp_path, monkeypatch):
    root = tmp_path / "app"
    root.mkdir()
    monkeypatch.chdir(root)
    module = load_update()
    messages = []
    monkeypatch.setattr(module.logger, "error", messages.append)

    def fail_remove(_path):
        raise OSError("permission denied")

    monkeypatch.setattr(module, "remove", fail_remove)

    assert module._clear_bootstrap_marker() is False
    assert any("bootstrap marker" in msg for msg in messages)


@pytest.mark.parametrize(("name", "value"), [
    ("SELF_UPDATE_ENABLED", "0"),
    ("DYNO", "web.1"),
])
def test_main_skips_lock_when_disabled_or_dyno_without_recovery(tmp_path, monkeypatch, name, value):
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.chdir(app)
    module = load_update()
    monkeypatch.setattr(module, "__file__", str(app / "update.py"))
    monkeypatch.delenv("SELF_UPDATE_ENABLED", raising=False)
    monkeypatch.delenv("DYNO", raising=False)
    monkeypatch.setenv(name, value)
    lock_calls = []
    monkeypatch.setattr(module, "_acquire_lock", lambda: lock_calls.append(1))

    assert module.main() == 0
    assert lock_calls == []


def test_main_skips_lock_only_without_pending_config_recovery(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    backup = tmp_path / ".config.env.thunder.tmp"
    backup.write_text("KEEP=1\n", encoding="utf-8")
    monkeypatch.chdir(app)
    module = load_update()
    monkeypatch.setattr(module, "__file__", str(app / "update.py"))
    monkeypatch.setenv("SELF_UPDATE_ENABLED", "0")
    monkeypatch.delenv("UPSTREAM_REPO", raising=False)
    monkeypatch.setattr(module, "UPSTREAM_REPO", "")
    lock_calls = []
    real_acquire = module._acquire_lock

    def spy_acquire():
        lock_calls.append(1)
        return real_acquire()

    monkeypatch.setattr(module, "_acquire_lock", spy_acquire)

    assert module.main() == 0
    assert lock_calls == [1]
    assert (app / "config.env").read_text(encoding="utf-8") == "KEEP=1\n"
    assert not backup.exists()


def test_main_skips_lock_for_dangling_config_symlink(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    backup = tmp_path / ".config.env.thunder.tmp"
    backup.write_text("KEEP=1\n", encoding="utf-8")
    link = app / "config.env"
    try:
        link.symlink_to(tmp_path / "missing.env")
    except OSError:
        pytest.skip("symlinks unavailable in this environment")
    monkeypatch.chdir(app)
    module = load_update()
    monkeypatch.setattr(module, "__file__", str(app / "update.py"))
    monkeypatch.setenv("SELF_UPDATE_ENABLED", "0")
    lock_calls = []
    monkeypatch.setattr(module, "_acquire_lock", lambda: lock_calls.append(1))

    assert module._pending_config_recovery() is False
    assert module.main() == 0
    assert lock_calls == []
    assert backup.exists()


def test_validate_uses_temporary_log_and_session_dirs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    module = load_update()
    prod_logs = tmp_path / "prod_logs"
    prod_sessions = tmp_path / "prod_sessions"
    monkeypatch.setenv("LOG_DIR", str(prod_logs))
    monkeypatch.setenv("SESSION_DIR", str(prod_sessions))
    captured = {}

    class OK:
        returncode = 0
        stdout = b""
        stderr = b""

    def fake_run(command, **kwargs):
        if "-c" in command:
            env = kwargs["env"]
            captured["log_dir"] = Path(env["LOG_DIR"])
            captured["session_dir"] = Path(env["SESSION_DIR"])
            captured["existed_during_probe"] = captured["log_dir"].parent.exists()
        return OK()

    monkeypatch.setattr(module, "srun", fake_run)

    assert module._validate() is True
    assert captured["log_dir"] != prod_logs
    assert captured["session_dir"] != prod_sessions
    assert captured["log_dir"].name == "logs"
    assert captured["session_dir"].name == "sessions"
    assert captured["log_dir"].parent == captured["session_dir"].parent
    assert captured["existed_during_probe"] is True
    assert not captured["log_dir"].parent.exists()
    assert not prod_logs.exists()
    assert not prod_sessions.exists()


def test_stale_sessions_requires_exact_sqlite_header(tmp_path):
    (tmp_path / "short.session").write_bytes(b"SQLite format 3")
    (tmp_path / "wrong_nul.session").write_bytes(b"SQLite format 3X")
    code = (
        "import sys; sys.path.insert(0, 'tests'); "
        "from update_helpers import load_update; "
        "module = load_update(); "
        "assert module._stale_sessions() == []; "
        "assert 'pyrogram' not in sys.modules"
    )
    env = {**BASE_ENV, "SESSION_DIR": str(tmp_path), "LOG_DIR": str(tmp_path / "logs")}
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO, env=env,
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr[-500:]



def test_run_update_handles_stale_config_backup_remove_oserror(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    backup = tmp_path / ".config.env.thunder.tmp"
    backup.write_text("STALE=1\n", encoding="utf-8")
    monkeypatch.chdir(app)
    module = load_update()
    errors = []
    monkeypatch.setattr(module.logger, "error", errors.append)

    class Head:
        returncode = 0
        stdout = b"a" * 40 + b"\n"
        stderr = b""

    monkeypatch.setattr(module, "_preflight", lambda _repo, _branch: True)
    monkeypatch.setattr(module, "_take_snapshot", lambda: True)
    monkeypatch.setattr(module, "_git", lambda *args, **kwargs: Head())

    def fail_remove(_target):
        raise OSError("busy")

    monkeypatch.setattr(module, "remove", fail_remove)

    assert module._run_update("https://example.invalid/repo.git", "main") is False
    assert any("stale config backup" in msg for msg in errors)


def test_run_update_handles_rollback_oserror_before_install(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    (app / "config.env").write_text("KEEP=1\n", encoding="utf-8")
    monkeypatch.chdir(app)
    module = load_update()
    errors = []
    monkeypatch.setattr(module.logger, "error", lambda msg, **_kwargs: errors.append(msg))

    class Head:
        returncode = 0
        stdout = b"a" * 40 + b"\n"
        stderr = b""

    monkeypatch.setattr(module, "_preflight", lambda _repo, _branch: True)
    monkeypatch.setattr(module, "_take_snapshot", lambda: True)
    monkeypatch.setattr(module, "_git", lambda *args, **kwargs: Head())
    monkeypatch.setattr(module, "_apply_upstream", lambda _repo, _branch, protected=None: (False, True))

    def fail_rollback(_head):
        raise OSError("disk full")

    monkeypatch.setattr(module, "_rollback", fail_rollback)

    assert module._run_update("https://example.invalid/repo.git", "main") is False
    assert any("Rollback failed" in msg for msg in errors)
    assert (app / "config.env").read_text(encoding="utf-8") == "KEEP=1\n"


def test_move_file_exdev_syncs_dir_before_removing_source_and_fails_closed(tmp_path, monkeypatch):
    import errno
    from types import SimpleNamespace

    src = tmp_path / "src.env"
    dst = tmp_path / "dst.env"
    src.write_text("KEEP=1\n", encoding="utf-8")
    module = load_update()
    real_replace = module.replace
    events = []

    def fake_replace(a, b):
        if a == str(src):
            raise OSError(errno.EXDEV, "cross-device link")
        events.append("replace")
        return real_replace(a, b)

    def fake_remove(target):
        events.append(("remove", target))
        raise AssertionError("remove must not run when dir fsync fails")

    def fake_open(target, _flags):
        events.append(("open", target))
        return 123

    def fake_fsync(fd):
        if fd == 123:
            events.append(("fsync", fd))
            raise OSError(errno.EIO, "io error")
        return os.fsync(fd)

    def fake_close(fd):
        events.append(("close", fd))

    monkeypatch.setattr(module, "replace", fake_replace)
    monkeypatch.setattr(module, "remove", fake_remove)
    monkeypatch.setattr(
        module,
        "os",
        SimpleNamespace(
            name="posix",
            fdopen=os.fdopen,
            fsync=fake_fsync,
            open=fake_open,
            close=fake_close,
            O_RDONLY=0,
            O_DIRECTORY=0,
        ),
    )

    with pytest.raises(OSError, match="io error"):
        module._move_file(str(src), str(dst))
    assert src.read_text(encoding="utf-8") == "KEEP=1\n"
    assert events == ["replace", ("open", str(tmp_path)), ("fsync", 123), ("close", 123)]
