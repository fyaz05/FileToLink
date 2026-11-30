"""Verify update.py preconditions and rollback in isolated project copies."""
import errno
import importlib.util
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from update_helpers import (BASE_ENV, force_rmtree, make_sandbox, make_upstream,
                            run_update)


def _load_update():
    """Import update.py so its helpers can be called directly."""
    repo = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("_update_under_test", repo / "update.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
    module = _load_update()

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
    module = _load_update()

    _write_session(session_dir / "old.session", 4)
    found = module._stale_sessions()

    assert any("old.session" in entry for entry in found)


def test_an_uncheckpointed_session_is_not_reported_as_unreadable(tmp_path, monkeypatch):
    """A session whose pages are still in the -wal sidecar must survive the check."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SESSION_DIR", raising=False)
    module = _load_update()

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

        assert not any("unclean.session" in entry for entry in found), (
            "a session readable through its WAL was reported as unreadable; the "
            "snapshot must include committed WAL content, not just the main file"
        )
    finally:
        connection.close()


def test_process_environment_wins_over_updater_config(tmp_path, monkeypatch):
    (tmp_path / "config.env").write_text(
        "UPSTREAM_REPO=https://file.invalid/repo.git\nUPSTREAM_BRANCH=file-branch\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("UPSTREAM_REPO", "https://process.invalid/repo.git")
    monkeypatch.setenv("UPSTREAM_BRANCH", "process-branch")

    module = _load_update()

    assert module.UPSTREAM_REPO == "https://process.invalid/repo.git"
    assert module.UPSTREAM_BRANCH == "process-branch"


def test_importing_update_has_no_recovery_side_effects(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    backup = tmp_path / ".config.env.thunder.tmp"
    backup.write_text("KEEP=1\n", encoding="utf-8")
    monkeypatch.chdir(app)

    module = _load_update()

    assert backup.exists()
    assert not (app / "config.env").exists()

    module._recover_config_env()
    assert not backup.exists()
    assert (app / "config.env").read_text(encoding="utf-8") == "KEEP=1\n"


def test_no_checkout_is_rejected_before_probing_git(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    module = _load_update()
    monkeypatch.delenv("SELF_UPDATE_ENABLED", raising=False)
    monkeypatch.delenv("DYNO", raising=False)

    def unexpected_git(*args, **kwargs):
        pytest.fail("git must not be invoked when there is no checkout")

    monkeypatch.setattr(module, "srun", unexpected_git)

    assert module._preflight("https://example.invalid/repo.git", "main") is None


def test_remote_probe_timeout_is_reported(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    module = _load_update()
    (tmp_path / ".git").mkdir()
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


@pytest.mark.parametrize("name,value", [
    ("SELF_UPDATE_ENABLED", "0"),
    ("SELF_UPDATE_ENABLED", "false"),
    ("SELF_UPDATE_ENABLED", "garbage"),
    ("DYNO", "web.1"),
])
def test_container_update_explains_redeploy(tmp_path, monkeypatch, name, value):
    monkeypatch.chdir(tmp_path)
    module = _load_update()
    monkeypatch.delenv("SELF_UPDATE_ENABLED", raising=False)
    monkeypatch.delenv("DYNO", raising=False)
    monkeypatch.setenv(name, value)
    messages = []
    monkeypatch.setattr(module.logger, "info", messages.append)

    assert module._preflight("https://example.invalid/repo.git", "main") is None
    assert any("rebuild and redeploy" in message.lower() for message in messages)


def test_self_update_enabled_strips_outer_whitespace_and_quotes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    module = _load_update()
    monkeypatch.delenv("DYNO", raising=False)
    monkeypatch.setenv("SELF_UPDATE_ENABLED", ' "true" ')
    assert module._preflight("https://example.invalid/repo.git", "main") is None
    # With .git present and srun stubbed, preflight proceeds past the gate.
    (tmp_path / ".git").mkdir()

    class Completed:
        returncode = 0
        stdout = b""
        stderr = b""

    monkeypatch.setattr(module, "srun", lambda *args, **kwargs: Completed())
    assert module._preflight("https://example.invalid/repo.git", "main") is True


def test_snapshot_excludes_env_files_archives_and_virtualenvs(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.chdir(app)
    module = _load_update()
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
    module = _load_update()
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
    module = _load_update()
    src = tmp_path / "config.env"
    dst = tmp_path / "backup.env"
    src.write_text("TOKEN=1\n", encoding="utf-8")

    def raise_exdev(_src, _dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(module, "replace", raise_exdev)
    module._move_file(str(src), str(dst))

    assert not src.exists()
    assert dst.read_text(encoding="utf-8") == "TOKEN=1\n"


def test_dependency_install_failure_aborts_the_update(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    module = _load_update()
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
    module = _load_update()
    (tmp_path / "requirements.txt").write_text("example-package\n", encoding="utf-8")

    def missing(*args, **kwargs):
        raise FileNotFoundError("no such binary")

    monkeypatch.setattr(module, "srun", missing)

    assert module._install_requirements() is False


def test_main_returns_unsafe_status_after_dependency_failure(monkeypatch):
    module = _load_update()
    monkeypatch.setattr(module, "UPSTREAM_REPO", "https://example.invalid/repo.git")

    def fail(*args, **kwargs):
        raise module.DependencyUpdateError("dependency installation failed")

    monkeypatch.setattr(module, "_run_update", fail)

    assert module.main() == 2


def test_refuses_when_upstream_unset():
    sandbox = make_sandbox()
    try:
        result = run_update(sandbox, upstream="")
        assert result.returncode == 0
        assert (sandbox / ".git" / "CANARY").exists()
    finally:
        force_rmtree(sandbox)


def test_refuses_when_git_is_missing():
    sandbox = make_sandbox()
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
        force_rmtree(sandbox)


def test_no_git_and_no_checkout_is_not_an_error():
    """In container environments without git, update is skipped without error."""
    sandbox = make_sandbox()
    try:
        force_rmtree(sandbox / ".git")
        assert not (sandbox / ".git").exists()

        env = dict(BASE_ENV)
        env["UPSTREAM_REPO"] = "https://example.invalid/x.git"
        env["PATH"] = "/nonexistent"
        result = subprocess.run([sys.executable, "update.py"], cwd=sandbox,
                                env=env, capture_output=True, text=True,
                                timeout=180)
        assert result.returncode == 0, result.stderr[-500:]
        assert (sandbox / "config.env").exists(), "nothing may be touched"
        assert (sandbox / "update.py").exists(), "code must be left intact"
    finally:
        force_rmtree(sandbox)


def test_refuses_unreachable_remote(tmp_path):
    sandbox = make_sandbox()
    try:
        missing = (tmp_path / "missing.git").as_uri()
        result = run_update(sandbox, upstream=missing)
        assert result.returncode == 1
        assert (sandbox / ".git" / "CANARY").exists(), "history must survive"
    finally:
        force_rmtree(sandbox)


def test_refuses_missing_branch():
    root, bare = make_upstream()
    sandbox = make_sandbox()
    try:
        result = run_update(sandbox, upstream=str(bare), branch="does-not-exist")
        assert result.returncode == 1
        assert (sandbox / ".git" / "CANARY").exists()
    finally:
        force_rmtree(sandbox)
        force_rmtree(root)


def test_successful_update_applies_upstream_and_keeps_config_and_history():
    root, bare = make_upstream()
    sandbox = make_sandbox()
    try:
        result = run_update(sandbox, upstream=str(bare))
        assert result.returncode == 0, result.stderr[-500:]
        assert (sandbox / "UPSTREAM_MARKER.txt").exists()
        assert (sandbox / "config.env").read_text().startswith("KEEP_ME")

        assert (sandbox / ".git" / "CANARY").exists(), \
            "a successful update must not replace the user's repository"
        remotes = subprocess.run(["git", "remote", "-v"], cwd=sandbox,
                                 capture_output=True, text=True, timeout=120)
        assert not remotes.stdout.strip(), "the updater must not add or change remotes"
    finally:
        force_rmtree(sandbox)
        force_rmtree(root)


def test_update_is_idempotent():
    root, bare = make_upstream()
    sandbox = make_sandbox()
    try:
        assert run_update(sandbox, upstream=str(bare)).returncode == 0
        assert run_update(sandbox, upstream=str(bare)).returncode == 0
        assert (sandbox / "config.env").exists()
    finally:
        force_rmtree(sandbox)
        force_rmtree(root)


def test_broken_upstream_rolls_back():
    """A broken upstream that fails bytecode compilation is rolled back."""
    root, bare = make_upstream(broken=True)
    sandbox = make_sandbox()
    try:
        result = run_update(sandbox, upstream=str(bare))
        assert result.returncode == 1
        assert not (sandbox / "Thunder" / "broken_syntax.py").exists(), \
            "the file the failed update added must be removed"
        assert (sandbox / "config.env").exists()
        assert (sandbox / "update.py").exists(), "original code restored"
    finally:
        force_rmtree(sandbox)
        force_rmtree(root)
