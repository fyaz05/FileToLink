"""Regression tests for the update.py defects found in review."""
import os
import pathlib
import subprocess
import sys

import pytest

from update_helpers import (
    BASE_ENV,
    GIT_ENV,
    force_rmtree,
    git_path_entries,
    load_update,
    make_deployment,
    make_source_deployment,
    make_upstream,
    run_update,
)


def test_source_only_deployment_bootstraps_and_keeps_generated_state():
    """No .git checkout: the updater creates one and still applies upstream."""
    upstream_root, bare = make_upstream()
    deploy_root, app = make_source_deployment()
    try:
        result = run_update(app, bare)

        assert result.returncode == 0, (result.stdout + result.stderr)[-800:]
        assert (app / ".git").is_dir(), "a checkout should now exist for future updates"
        assert (app / "UPSTREAM_MARKER.txt").is_file(), "upstream code was not applied"
        assert (app / "config.env").read_text(encoding="utf-8") == "KEEP_ME=1\n"
        assert (app / "Thunder" / "logs" / "bot.txt").read_text(encoding="utf-8").startswith("live log\n")
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_empty_checkout_left_by_a_killed_bootstrap_is_repaired():
    """An empty .git must not permanently block updates."""
    upstream_root, bare = make_upstream()
    deploy_root, app = make_source_deployment()
    try:
        subprocess.run(["git", "init", "-q"], cwd=app, env=GIT_ENV, check=True,
                       capture_output=True, timeout=60)
        (deploy_root / ".thunder-bootstrap").write_text("interrupted\n", encoding="utf-8")
        assert (app / ".git").is_dir()

        result = run_update(app, bare)

        assert result.returncode == 0, (result.stdout + result.stderr)[-800:]
        assert (app / "UPSTREAM_MARKER.txt").is_file()
        assert (app / "config.env").read_text(encoding="utf-8") == "KEEP_ME=1\n"
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_empty_checkout_without_a_bootstrap_marker_is_left_alone():
    """An orphan/unknown repo must never be silently destroyed."""
    upstream_root, bare = make_upstream()
    deploy_root, app = make_source_deployment()
    try:
        subprocess.run(["git", "init", "-q"], cwd=app, env=GIT_ENV, check=True,
                       capture_output=True, timeout=60)
        before = (app / "update.py").read_bytes()

        result = run_update(app, bare)

        assert result.returncode == 1
        assert (app / ".git").is_dir(), "an unmarked checkout belongs to the user"
        assert (app / "update.py").read_bytes() == before
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_bootstrap_failure_removes_the_partial_checkout(tmp_path, monkeypatch):
    """A failed fetch must not leave a half-initialised repository behind."""
    module = load_update()
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.chdir(app)
    (app / "config.env").write_text("KEEP_ME=1\n", encoding="utf-8")
    (app / "app.py").write_text("old code\n", encoding="utf-8")

    class Result:
        def __init__(self, returncode=0):
            self.returncode = returncode
            self.stdout = b""
            self.stderr = b""

    def fake_git(*args, **kwargs):
        if "init" in args:
            (app / ".git").mkdir(exist_ok=True)
            return Result()
        return Result(1)

    monkeypatch.setattr(module, "_git", fake_git)

    assert module._bootstrap_checkout("https://example.invalid/repo.git", "main") is False
    assert not (app / ".git").exists()
    assert not (tmp_path / ".thunder-bootstrap").exists()
    assert (app / "app.py").read_text(encoding="utf-8") == "old code\n"


def test_bootstrap_validation_failure_restores_source_only_tree():
    """A bad upstream after bootstrap must roll back to the original source tree."""
    upstream_root, bare = make_upstream(broken=True)
    deploy_root, app = make_source_deployment()
    try:
        result = run_update(app, bare)

        assert result.returncode == 2, (result.stdout + result.stderr)[-800:]
        assert not (app / ".git").exists(), "the failed bootstrap must be removed"
        assert not (app / "Thunder" / "broken_syntax.py").exists()
        assert (app / "config.env").read_text(encoding="utf-8") == "KEEP_ME=1\n"
        assert (app / "Thunder" / "logs" / "bot.txt").read_text(encoding="utf-8").startswith("live log\n")
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_a_failed_update_restores_the_original_git_history():
    """A failed update must leave the user's git history intact."""
    upstream_root, bare = make_upstream(broken=True)
    deploy_root, app = make_deployment()
    try:
        before = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=app).strip()
        result = run_update(app, bare)
        # Installer ran: exit 2.
        assert result.returncode == 2, "a broken upstream must fail"
        after = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=app).strip()
        assert after == before, "rollback must move the branch tip back to its original commit"
        assert (app / ".git" / "CANARY").exists(), \
            "the original .git must be intact after a rollback"
        assert (app / ".git" / "refs" / "heads" / "main").exists(), \
            "branches must survive too, not just a placeholder repository"
        config = (app / ".git" / "config").read_text(encoding="utf-8", errors="replace")
        assert "example.invalid/deploy.git" in config, \
            "the user's own remote must be untouched"
        assert "thunder@update.local" not in config, \
            "no throwaway repository may be created"
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_update_refuses_uncommitted_changes_without_touching_them():
    upstream_root, bare = make_upstream()
    deploy_root, app = make_deployment()
    try:
        target = app / "README.md"
        target.write_text("local work in progress\n", encoding="utf-8")
        result = run_update(app, bare)

        assert result.returncode == 1
        assert target.read_text(encoding="utf-8") == "local work in progress\n"
        assert not (app / "UPSTREAM_MARKER.txt").exists()
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_update_refuses_to_discard_local_commits():
    upstream_root, bare = make_upstream()
    deploy_root, app = make_deployment()
    try:
        (app / "LOCAL_COMMIT.txt").write_text("keep this commit\n", encoding="utf-8")
        for command in (
            ["git", "add", "LOCAL_COMMIT.txt"],
            ["git", "commit", "-qm", "local work"],
        ):
            subprocess.run(command, cwd=app, check=True, capture_output=True, timeout=120)
        before = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=app).strip()

        result = run_update(app, bare)

        assert result.returncode == 1
        after = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=app).strip()
        assert after == before, "a non-fast-forward update must not move HEAD"
        assert (app / "LOCAL_COMMIT.txt").is_file()
        assert not (app / "UPSTREAM_MARKER.txt").exists()
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_update_refuses_tracked_local_secret_collisions():
    upstream_root, bare = make_upstream()
    deploy_root, app = make_deployment()
    try:
        src = upstream_root / "src"
        (src / ".env").write_text("upstream must not track this\n", encoding="utf-8")
        for command in (
            ["git", "add", "-f", ".env"],
            ["git", "commit", "-qm", "bad tracked secret"],
            ["git", "push", "-q", str(bare), "HEAD:main"],
        ):
            subprocess.run(command, cwd=src, check=True, capture_output=True, timeout=120)
        secret = app / ".env"
        secret.write_text("local secret\n", encoding="utf-8")
        before = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=app).strip()

        result = run_update(app, bare)

        assert result.returncode == 1
        assert secret.read_text(encoding="utf-8") == "local secret\n"
        after = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=app).strip()
        assert after == before
        assert not (app / "UPSTREAM_MARKER.txt").exists()
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_dependency_failure_rolls_back_and_blocks_startup(tmp_path):
    upstream_root, bare = make_upstream()
    deploy_root, app = make_deployment()
    try:
        fakebin = tmp_path / "bin"
        fakebin.mkdir()
        uv = fakebin / "uv"
        uv.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        uv.chmod(0o755)
        (fakebin / "uv.cmd").write_text("@exit /b 1\n", encoding="utf-8")
        fakepip = tmp_path / "fakepip"
        fakepip.mkdir()
        (fakepip / "pip.py").write_text("raise SystemExit(1)\n", encoding="utf-8")

        path_parts = [str(fakebin), *(str(entry) for entry in git_path_entries()), os.defpath]

        env = {
            **BASE_ENV,
            "PATH": os.pathsep.join(path_parts),
            "PYTHONPATH": str(fakepip),
            "UPSTREAM_REPO": str(bare),
            "UPSTREAM_BRANCH": "main",
        }
        before = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=app).strip()
        config = (app / "config.env").read_bytes()

        result = subprocess.run([sys.executable, "update.py"], cwd=app, env=env,
                                capture_output=True, text=True, timeout=180)

        assert result.returncode == 2, result.stderr[-800:]
        after = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=app).strip()
        assert after == before
        assert (app / "config.env").read_bytes() == config
        assert not (app / "UPSTREAM_MARKER.txt").exists()
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_validation_failure_after_installer_ran_rolls_back_once(monkeypatch):
    """A failed validation after an installer ran is unsafe: exit 2, one rollback."""
    upstream_root, bare = make_upstream()
    deploy_root, app = make_deployment()
    try:
        src = upstream_root / "src"
        (src / "requirements.txt").write_text("bumped-dependency\n", encoding="utf-8")
        for command in (
            ["git", "add", "requirements.txt"],
            ["git", "commit", "-qm", "requirements bump"],
            ["git", "push", "-q", str(bare), "HEAD:main"],
        ):
            subprocess.run(command, cwd=src, check=True, capture_output=True, timeout=120)

        before = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=app).strip()
        config = (app / "config.env").read_bytes()
        module = load_update()
        messages = []
        monkeypatch.setattr(module.logger, "error", messages.append)
        monkeypatch.setattr(module, "_install_requirements", lambda: (True, True))
        monkeypatch.setattr(module, "_validate", lambda: False)
        monkeypatch.chdir(app)
        monkeypatch.setenv("SELF_UPDATE_ENABLED", "1")
        monkeypatch.setenv("UPSTREAM_REPO", str(bare))
        monkeypatch.setenv("UPSTREAM_BRANCH", "main")

        with pytest.raises(module.DependencyUpdateError):
            module._run_update(str(bare), "main")

        rolled_back = [message for message in messages if "rolled back" in message]
        assert len(rolled_back) == 1, rolled_back
        after = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=app).strip()
        assert after == before
        assert (app / "config.env").read_bytes() == config
        assert not (app / "UPSTREAM_MARKER.txt").exists()
        assert (app / "update.py").exists(), "original code restored"
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_a_successful_update_preserves_branches_stash_and_remotes():
    """The user's local git work must survive an update that succeeds.

    A rollback test cannot cover this: the damage happened when nothing failed.
    """
    upstream_root, bare = make_upstream()
    deploy_root, app = make_deployment()
    try:
        def git(*args):
            return subprocess.run(["git", *args], cwd=app, capture_output=True,
                                  text=True, timeout=120).stdout.strip()

        git("checkout", "-qb", "my-local-branch")
        (app / "NOTES.md").write_text("local work\n")
        git("add", "NOTES.md")
        git("commit", "-qm", "local work")
        (app / "stashme.txt").write_text("stash content\n")
        git("add", "stashme.txt")
        git("stash", "push", "-qm", "my stash")
        git("checkout", "-q", "main")

        assert run_update(app, bare).returncode == 0

        assert "my-local-branch" in git("branch"), "a local branch was lost"
        assert "my stash" in git("stash", "list"), "the stash was lost"
        assert "example.invalid/deploy.git" in git("remote", "-v"), "the remote was lost"
        assert (app / "UPSTREAM_MARKER.txt").exists(), "the update still applied"
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_a_successful_update_leaves_a_workable_checkout():
    """After a successful update the deployment must be a usable git checkout."""
    upstream_root, bare = make_upstream()
    deploy_root, app = make_deployment()
    try:
        result = run_update(app, bare)
        assert result.returncode == 0, result.stderr[-400:]
        assert (app / "UPSTREAM_MARKER.txt").exists()
        assert (app / "config.env").read_text().startswith("KEEP_ME")

        status = subprocess.run(["git", "status", "--porcelain"], cwd=app,
                                capture_output=True, timeout=120)
        assert status.returncode == 0, "the remaining .git must be a valid repository"
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=app,
                              capture_output=True, text=True, timeout=120)
        assert head.returncode == 0, "the checkout must resolve to a commit"
        assert len(head.stdout.strip()) == 40, "the checkout must resolve to a commit"

        assert (app / ".git" / "CANARY").exists(), \
            "the update replaced the user's repository"
        remotes = subprocess.run(["git", "remote", "-v"], cwd=app, capture_output=True,
                                 text=True, timeout=120).stdout
        assert "example.invalid/deploy.git" in remotes, \
            "the user's remote was replaced"
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_config_recovered_when_a_previous_update_was_killed():
    """config.env must not be left stranded by a run that died mid-update."""
    upstream_root, bare = make_upstream()
    deploy_root, app = make_deployment()
    try:
        (app / "config.env").unlink()
        (deploy_root / ".config.env.thunder.tmp").write_text("KEEP_ME=1\n")

        result = run_update(app, bare)

        assert result.returncode == 0, result.stderr[-400:]
        assert (app / "config.env").read_text().startswith("KEEP_ME"), \
            "the stranded config must be recovered, or the bot cannot start"
        assert not (deploy_root / ".config.env.thunder.tmp").exists()
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_disabled_self_update_leaves_source_only_deployment_alone():
    """With self-update disabled, even a source-only tree must not be touched."""
    upstream_root, bare = make_upstream()
    deploy_root, app = make_deployment()
    try:
        force_rmtree(app / ".git")
        env = dict(BASE_ENV)
        env.update({
            "UPSTREAM_REPO": str(bare),
            "UPSTREAM_BRANCH": "main",
            "SELF_UPDATE_ENABLED": "0",
        })
        result = subprocess.run([sys.executable, "update.py"], cwd=app, env=env,
                                capture_output=True, text=True, timeout=180)

        assert result.returncode == 0, result.stderr[-400:]
        assert not (app / ".git").exists(), "no repository may be created here"
        assert (app / "config.env").read_text().startswith("KEEP_ME")
        assert not (app / "UPSTREAM_MARKER.txt").exists(), "nothing may be applied"
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_rollback_keeps_the_open_log_file():
    """Thunder/logs is written to while the update runs."""
    upstream_root, bare = make_upstream(broken=True)
    deploy_root, app = make_deployment()
    try:
        result = run_update(app, bare)
        assert result.returncode == 2, "the stub installer ran before validation failed"

        assert (app / "Thunder" / "logs" / "bot.txt").exists(), \
            "the live log directory must survive a rollback"
        assert "live log" in (app / "Thunder" / "logs" / "bot.txt").read_text(
            encoding="utf-8", errors="replace")
        combined = (result.stderr or "") + (result.stdout or "")
        assert "Could not clear" not in combined, (
            f"the rollback must skip the live log, not fail on it:\n{combined[-600:]}"
        )
        assert "Could not remove" not in combined, (
            f"the rollback must skip the live log, not fail on it:\n{combined[-600:]}"
        )
        assert (app / "Thunder" / "utils" / "logger.py").exists()
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_an_unusable_rollback_location_is_reported_not_crashed():
    """If the snapshot cannot be written, nothing must be changed."""
    if os.name == "nt":
        pytest.skip("making a directory unwritable is not reliable on Windows")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root bypasses directory permission checks")

    upstream_root, bare = make_upstream()
    deploy_root, app = make_deployment()
    try:
        assert (app / ".git").exists(), "this case is about a real checkout"
        before = sorted(p.name for p in app.iterdir())
        rollback = deploy_root / "thunder_rollback"
        rollback.mkdir()
        (rollback / "locked").write_text("keep\n", encoding="utf-8")
        os.chmod(rollback, 0o500)
        try:
            result = run_update(app, bare)
        finally:
            os.chmod(rollback, 0o700)

        assert result.returncode == 1, "an unsafe update must be refused"
        assert "Could not create a rollback copy" in (result.stdout + result.stderr)
        assert "Traceback" not in (result.stderr or ""), \
            "an unusable rollback location must be reported, not crash"
        assert sorted(p.name for p in app.iterdir()) == before, \
            "nothing may be changed when the update cannot be made safe"
        assert (app / "config.env").read_text().startswith("KEEP_ME")
        assert not (app / "UPSTREAM_MARKER.txt").exists(), "nothing may be applied"
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_a_stale_file_where_the_rollback_copy_goes_does_not_stop_the_update():
    """A stray file left by an earlier run must not be treated as a hard failure."""
    upstream_root, bare = make_upstream()
    deploy_root, app = make_deployment()
    try:
        (deploy_root / "thunder_rollback").write_text("stale file from an older run\n")

        result = run_update(app, bare)

        assert result.returncode == 0, result.stderr[-400:]
        assert (app / "UPSTREAM_MARKER.txt").exists(), "the update should still apply"
        assert (deploy_root / "thunder_rollback").is_dir(), \
            "the rollback copy must be a directory afterwards"
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_bootstrap_checkout_appeared_skips_rollback_and_drop(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.chdir(app)
    module = load_update()
    (app / ".git").mkdir()
    calls = []
    monkeypatch.setattr(module, "_preflight", lambda _repo, _branch: module._BOOTSTRAP)
    monkeypatch.setattr(module, "_take_snapshot", lambda: True)
    monkeypatch.setattr(module, "_rollback", lambda *args: calls.append("rollback"))
    monkeypatch.setattr(module, "_drop_checkout", lambda: calls.append("drop"))

    assert module._run_update("https://example.invalid/repo.git", "main") is False
    assert calls == []
    assert (app / ".git").is_dir()


def test_bootstrap_success_skips_redundant_apply_upstream(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    (app / "config.env").write_text("KEEP=1\n", encoding="utf-8")
    monkeypatch.chdir(app)
    module = load_update()
    apply_calls = []

    class Head:
        returncode = 0
        stdout = b"a" * 40 + b"\n"
        stderr = b""

    monkeypatch.setattr(module, "_preflight", lambda _repo, _branch: module._BOOTSTRAP)
    monkeypatch.setattr(module, "_take_snapshot", lambda: True)
    monkeypatch.setattr(module, "_bootstrap_checkout", lambda _repo, _branch: True)
    monkeypatch.setattr(module, "_git", lambda *args, **kwargs: Head())
    monkeypatch.setattr(module, "_apply_upstream", lambda *args: apply_calls.append(args))
    monkeypatch.setattr(module, "_install_requirements", lambda: (True, False))
    monkeypatch.setattr(module, "_validate", lambda: True)
    monkeypatch.setattr(module, "_clear_bootstrap_marker", lambda: True)
    monkeypatch.setattr(module, "_stale_sessions", list)

    assert module._run_update("https://example.invalid/repo.git", "main") is True
    assert apply_calls == []
    assert (app / "config.env").read_text(encoding="utf-8") == "KEEP=1\n"


def test_apply_upstream_unmutated_failure_skips_rollback(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    (app / "config.env").write_text("KEEP=1\n", encoding="utf-8")
    monkeypatch.chdir(app)
    module = load_update()
    rollback_calls = []

    class Head:
        returncode = 0
        stdout = b"a" * 40 + b"\n"
        stderr = b""

    monkeypatch.setattr(module, "_preflight", lambda _repo, _branch: True)
    monkeypatch.setattr(module, "_git", lambda *args, **kwargs: Head())
    monkeypatch.setattr(module, "_take_snapshot", lambda: True)
    monkeypatch.setattr(module, "_apply_upstream", lambda _repo, _branch, **_kwargs: (False, False))
    monkeypatch.setattr(module, "_rollback", lambda *args: rollback_calls.append(args))

    assert module._run_update("https://example.invalid/repo.git", "main") is False
    assert rollback_calls == []
    assert (app / "config.env").read_text(encoding="utf-8") == "KEEP=1\n"
    assert not (tmp_path / ".config.env.thunder.tmp").exists()


@pytest.mark.parametrize("tracked_path", ["config.env", "config.env/sub"])
def test_update_refuses_tracked_config_env_while_backed_up(tracked_path):
    upstream_root, bare = make_upstream()
    deploy_root, app = make_deployment()
    try:
        src = upstream_root / "src"
        target = src / tracked_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("upstream config\n", encoding="utf-8")
        for command in (
            ["git", "add", "-f", tracked_path],
            ["git", "commit", "-qm", "track config.env"],
            ["git", "push", "-q", str(bare), "HEAD:main"],
        ):
            subprocess.run(command, cwd=src, check=True, capture_output=True, timeout=120)
        before = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=app).strip()

        result = run_update(app, bare)

        assert result.returncode == 1, (result.stdout + result.stderr)[-800:]
        assert "local-only path config.env" in result.stdout + result.stderr
        assert (app / "config.env").read_text(encoding="utf-8") == "KEEP_ME=1\n"
        after = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=app).strip()
        assert after == before
        assert not (app / "UPSTREAM_MARKER.txt").exists()
    finally:
        force_rmtree(deploy_root)
        force_rmtree(upstream_root)


def test_clear_bootstrap_marker_failure_keeps_healthy_checkout(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    (app / ".git").mkdir()
    (app / "config.env").write_text("KEEP=1\n", encoding="utf-8")
    marker = tmp_path / ".thunder-bootstrap"
    marker.write_text("pending\n", encoding="utf-8")
    monkeypatch.chdir(app)
    module = load_update()
    monkeypatch.delenv("SELF_UPDATE_ENABLED", raising=False)
    monkeypatch.delenv("DYNO", raising=False)
    errors = []
    monkeypatch.setattr(module.logger, "error", errors.append)

    class Head:
        returncode = 0
        stdout = b"a" * 40 + b"\n"
        stderr = b""

    monkeypatch.setattr(module, "_preflight", lambda _repo, _branch: module._BOOTSTRAP)
    monkeypatch.setattr(module, "_take_snapshot", lambda: True)
    monkeypatch.setattr(module, "_bootstrap_checkout", lambda _repo, _branch: True)
    monkeypatch.setattr(module, "_git", lambda *args, **kwargs: Head())
    monkeypatch.setattr(module, "_install_requirements", lambda: (True, False))
    monkeypatch.setattr(module, "_validate", lambda: True)
    monkeypatch.setattr(module, "_clear_bootstrap_marker", lambda: False)
    monkeypatch.setattr(module, "_stale_sessions", list)

    assert module._run_update("https://example.invalid/repo.git", "main") is True
    assert any("bootstrap marker" in msg for msg in errors)


def test_preflight_keeps_healthy_checkout_with_stale_bootstrap_marker(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    (app / ".git").mkdir()
    (tmp_path / ".thunder-bootstrap").write_text("pending\n", encoding="utf-8")
    monkeypatch.chdir(app)
    module = load_update()
    monkeypatch.delenv("SELF_UPDATE_ENABLED", raising=False)
    monkeypatch.delenv("DYNO", raising=False)
    dropped = []
    monkeypatch.setattr(module, "_drop_checkout", lambda: dropped.append(True))
    monkeypatch.setattr(module, "_clear_bootstrap_marker", lambda: False)

    class OK:
        returncode = 0
        stdout = b""
        stderr = b""

    monkeypatch.setattr(module, "_git", lambda *args, **kwargs: OK())
    assert module._preflight("https://example.invalid/repo.git", "main") is True
    assert dropped == []
    assert (app / ".git").is_dir()


def test_an_unchanged_upstream_skips_the_work_only_after_a_verified_update(tmp_path, monkeypatch):
    """Regression: every restart took a backup, ran pip and re-checked the app for nothing."""
    def git(*args, cwd):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       cwd=cwd, env=GIT_ENV, check=True, capture_output=True)

    upstream, app = tmp_path / "upstream", tmp_path / "work" / "app"
    upstream.mkdir()
    app.parent.mkdir()
    git("init", "-q", "-b", "main", cwd=upstream)
    (upstream / "a.txt").write_text("1", encoding="utf-8")
    git("add", ".", cwd=upstream)
    git("commit", "-qm", "1", cwd=upstream)
    git("clone", "-q", str(upstream), str(app), cwd=tmp_path)
    monkeypatch.chdir(app)
    module = load_update()
    installs, valid = [], [False]

    def install():
        installs.append(1)
        return True, True

    monkeypatch.setattr(module, "_install_requirements", install)
    monkeypatch.setattr(module, "_validate", lambda: valid[0])
    monkeypatch.setattr(module, "_stale_sessions", list)

    def update():
        return module._run_update(str(upstream), "main", if_changed=True)

    with pytest.raises(module.DependencyUpdateError):
        update()
    valid[0] = True
    assert update() is True, "a failed check must not be remembered as verified"
    assert len(installs) == 2
    assert update() is True
    assert len(installs) == 2, "nothing changed since the verified update"

    git("branch", "backup/main", cwd=upstream)
    (upstream / "a.txt").write_text("2", encoding="utf-8")
    git("commit", "-qam", "2", cwd=upstream)
    assert update() is True
    assert len(installs) == 3
    assert (app / "a.txt").read_text(encoding="utf-8") == "2", "backup/main must not be mistaken for main"
    assert update() is True
    assert len(installs) == 3

    assert module._run_update(str(upstream), "main") is True
    assert len(installs) == 4, "a manual run repairs the environment"

    git("branch", "stable", cwd=upstream)
    (upstream / "a.txt").write_text("3", encoding="utf-8")
    git("commit", "-qam", "3", cwd=upstream)
    valid[0] = False
    with pytest.raises(module.DependencyUpdateError):
        update()
    valid[0] = True
    git("reset", "-q", "--hard", "stable", cwd=upstream)
    assert update() is True
    assert len(installs) == 6, "the failed update changed the environment, so the old check no longer counts"

    monkeypatch.setattr(module, "sys_version", "another interpreter")
    assert update() is True
    assert len(installs) == 7, "a new interpreter needs its own check"

    # A record that cannot be cleared would outlive a failed install, so nothing may be installed.
    (upstream / "a.txt").write_text("3", encoding="utf-8")
    git("commit", "-qam", "3", cwd=upstream)
    real_unlink = pathlib.Path.unlink

    def unlink(self, *args, **kwargs):
        if self == pathlib.Path(module._VERIFIED):
            raise PermissionError("in use")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "unlink", unlink)
    assert module._run_update(str(upstream), "main") is False
    assert len(installs) == 7
    assert (app / "a.txt").read_text(encoding="utf-8") == "2", "the code change must be undone"
