import errno
from fnmatch import fnmatch
from hashlib import sha256
from os import chdir, chmod, environ, listdir, path, remove, replace, rmdir, stat
from pathlib import Path, PurePath
from shutil import copy2, copytree, ignore_patterns, rmtree
from sqlite3 import connect as sqlite_connect
from stat import S_IWRITE
from subprocess import DEVNULL, TimeoutExpired, run as srun
from sys import executable, exit
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit, urlunsplit

from Thunder.utils.config_values import clean_env_str, load_config_env, parse_bool_env
from Thunder.utils.logger import logger

# Rollback state lives beside the tree, so replacing the tree cannot overwrite it.
_BACKUP = path.join("..", "thunder_rollback")
_CONFIG_BACKUP = path.join("..", ".config.env.thunder.tmp")
_GIT_NETWORK_TIMEOUT = 30
_INSTALL_TIMEOUT = 300


class DependencyUpdateError(RuntimeError):
    pass


# Regenerated or machine-specific, so never part of the code the update replaces.
# Matched against every path component, so a bare "logs" also covers the nested
# Thunder/logs, whose log file is open while this runs.
_SKIP = (
    ".git", ".venv", "venv", "*.env", "*.tar.gz", "logs", "log.text",
    "VPS.md", "PLAN.md", "__pycache__", "*.session", "*.session-journal",
    "*.session-shm", "*.session-wal",
)

load_config_env()

UPSTREAM_REPO, _ = clean_env_str(environ.get("UPSTREAM_REPO"), "")
UPSTREAM_BRANCH, _ = clean_env_str(environ.get("UPSTREAM_BRANCH"), "main")


def _redact_url(target: str) -> str:
    """Mask embedded credentials in remote URLs before logging."""
    try:
        parsed = urlsplit(target)
    except ValueError:
        return target
    if not parsed.scheme or "@" not in parsed.netloc:
        return target
    _auth, host = parsed.netloc.rsplit("@", 1)
    return urlunsplit((parsed.scheme, f"***@{host}", parsed.path, parsed.query, parsed.fragment))


def _git_env() -> dict[str, str]:
    env = dict(environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GCM_INTERACTIVE", "never")
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    return env


def _git(*args: str, timeout: int | None = None, capture_output: bool = True):
    kwargs = {
        "capture_output": capture_output,
        "stdin": DEVNULL,
        "env": _git_env(),
    }
    if timeout is not None:
        kwargs["timeout"] = timeout
    return srun(["git", *args], **kwargs)


def _reject_symlink(target: str) -> None:
    if path.islink(target):
        raise OSError(f"Refusing symlink target: {target}")


def _move_file(src: str, dst: str) -> None:
    _reject_symlink(dst)
    try:
        replace(src, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        copy2(src, dst)
        remove(src)


def _recover_config_env() -> None:
    """Restore config.env left behind if an earlier update was killed mid-swap."""
    if path.islink(_CONFIG_BACKUP) or path.islink("config.env"):
        logger.error(f"Refusing symlink path during config recovery ({_CONFIG_BACKUP}).")
        return
    if not path.exists("config.env") and path.exists(_CONFIG_BACKUP):
        try:
            _move_file(_CONFIG_BACKUP, "config.env")
            logger.warning(f"Recovered config.env from an interrupted update ({_CONFIG_BACKUP}).")
        except OSError as e:
            logger.error(f"Could not restore {_CONFIG_BACKUP}: {e}")


def _generated(name: str) -> bool:
    """True when a single path component is local state rather than deployed code."""
    return any(fnmatch(name, pattern) for pattern in _SKIP)


def _generated_relative(relative: str) -> bool:
    """True when any part of a relative path is local state rather than code."""
    return any(_generated(part) for part in PurePath(relative).parts)


def _on_rmtree_error(func, target, exc):
    # Windows refuses to delete a read-only file, and copytree preserves that bit,
    # so a read-only file anywhere in the tree blocks the rollback cleanup. Clear
    # the bit and retry once.
    try:
        chmod(target, stat(target).st_mode | S_IWRITE)
    except OSError:
        pass
    func(target)


def _preflight(repo: str, branch: str) -> bool | None:
    """Decide whether this deployment can self-update at all.

    Returns True to proceed, None when the deployment structurally cannot update
    (container image or no checkout), False when it should be able to but
    something is wrong.
    """
    enabled, _ = parse_bool_env(environ.get("SELF_UPDATE_ENABLED"), True)
    if enabled is not True:
        logger.info(
            "Self-update is disabled by SELF_UPDATE_ENABLED. In containers, "
            "rebuild and redeploy to update; nothing has been changed.")
        return None

    if environ.get("DYNO"):
        logger.info(
            "Heroku dynos run released images, so self-update is disabled. "
            "Rebuild and redeploy to update; nothing has been changed.")
        return None

    if not path.exists(".git"):
        # Without a checkout there is nothing to update in place, whether or not
        # git happens to be installed. A tarball unpacked onto a host with git is
        # the common case, and re-initialising a repository here would replace
        # the deployment instead of updating it.
        logger.info(
            "Self-update is not applicable in this deployment: no .git checkout "
            "to update. Redeploy from updated source to refresh this deployment; "
            "nothing has been changed.")
        return None

    try:
        probe = _git("--version")
    except OSError as e:
        detail = str(e)
    else:
        detail = "" if probe.returncode == 0 else "git returned a non-zero exit code"

    if detail:
        logger.error(
            f"git is not runnable ({detail}). Install git and put it on PATH "
            f"before updating; nothing has been changed.")
        return False

    try:
        status = _git("status", "--porcelain")
    except OSError as e:
        logger.error(f"Could not inspect the working tree: {e}. Nothing has been changed.")
        return False
    if status.returncode != 0 or status.stdout:
        logger.error(
            "The working tree or index has uncommitted changes. Commit or stash "
            "them before updating; nothing has been changed.")
        return False

    safe_repo = _redact_url(repo)
    try:
        check = _git(
            "ls-remote", "--exit-code", "--heads", "--", repo, branch,
            timeout=_GIT_NETWORK_TIMEOUT,
        )
    except TimeoutExpired:
        logger.error(
            f"Could not reach {safe_repo} (timed out after {_GIT_NETWORK_TIMEOUT}s). "
            "Nothing has been changed."
        )
        return False
    except OSError as e:
        logger.error(f"Could not reach {safe_repo}: {e}. Nothing has been changed.")
        return False
    if check.returncode != 0:
        logger.error(
            f"Cannot reach {safe_repo} branch {branch}. Check UPSTREAM_REPO and "
            f"UPSTREAM_BRANCH; nothing has been changed.")
        return False

    return True


def _prune(target: str) -> None:
    """Delete deployed code under `target`, leaving generated state in place.

    Recurses instead of calling rmtree on the directory as a whole, so a nested
    generated path survives. Thunder/logs is the one that matters: its log file
    is open while this runs, and rmtree("Thunder") would delete it.
    """
    if _generated_relative(path.relpath(target)):
        return
    if path.islink(target):
        try:
            remove(target)
        except OSError as e:
            logger.warning(f"Could not remove symlink {target} during rollback: {e}")
        return
    if path.isdir(target):
        for entry in listdir(target):
            _prune(path.join(target, entry))
        try:
            rmdir(target)
        except OSError:
            # Not empty: something generated is still inside, which is expected.
            pass
        return
    try:
        remove(target)
    except OSError as e:
        logger.warning(f"Could not remove {target} during rollback: {e}")


def _snapshot() -> None:
    _reject_symlink(_BACKUP)
    if path.isdir(_BACKUP):
        rmtree(_BACKUP, onexc=_on_rmtree_error)
    elif path.exists(_BACKUP):
        remove(_BACKUP)
    copytree(".", _BACKUP, ignore=ignore_patterns(*_SKIP), dirs_exist_ok=True)


def _rollback(head: str = "") -> None:
    if not path.exists(_BACKUP):
        logger.error("Update failed and no rollback copy exists; code is unchanged.")
        return

    # Generated state is neither deleted nor restored, so live files are left
    # untouched.
    for entry in listdir("."):
        if _generated(entry):
            continue
        _prune(path.join(".", entry))

    copytree(_BACKUP, ".", dirs_exist_ok=True)

    if head:
        try:
            restored = _git("reset", "--hard", "--quiet", head)
        except OSError as e:
            logger.error(f"Could not restore the previous Git commit: {e}")
        else:
            if restored.returncode != 0:
                logger.error("Could not restore the previous Git commit; check HEAD manually.")

    logger.error("Update failed; rolled back to the previous working code.")


def _local_state_collision() -> str | None:
    try:
        tracked = _git("ls-tree", "-r", "--name-only", "FETCH_HEAD", timeout=_GIT_NETWORK_TIMEOUT)
    except TimeoutExpired:
        logger.error(f"Could not inspect the upstream tree (timed out after {_GIT_NETWORK_TIMEOUT}s).")
        return None
    except OSError as e:
        logger.error(f"Could not inspect the upstream tree: {e}.")
        return None
    if tracked.returncode != 0:
        logger.error("Could not inspect the upstream tree.")
        return None
    for relative in (tracked.stdout or b"").decode("utf-8", "replace").splitlines():
        if relative != "config_sample.env" and _generated_relative(relative) and path.lexists(relative):
            return relative
    return ""


def _apply_upstream(repo: str, branch: str) -> bool:
    """Fast-forward the current branch without replacing history or local state."""
    safe_repo = _redact_url(repo)
    try:
        fetched = _git("fetch", "--prune", "--quiet", "--", repo, branch,
                       timeout=_GIT_NETWORK_TIMEOUT)
    except TimeoutExpired:
        logger.error(f"Could not fetch {safe_repo} (timed out after {_GIT_NETWORK_TIMEOUT}s).")
        return False
    except OSError as e:
        logger.error(f"Could not fetch {safe_repo}: {e}.")
        return False
    if fetched.returncode != 0:
        logger.error("git fetch failed.")
        return False

    try:
        ancestor = _git("merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD")
    except OSError as e:
        logger.error(f"Could not compare local and upstream history: {e}.")
        return False
    if ancestor.returncode != 0:
        logger.error(
            "Upstream would discard local commits or replace unrelated history. "
            "Rebase or merge those commits first; nothing has been changed.")
        return False

    collision = _local_state_collision()
    if collision is None:
        return False
    if collision:
        logger.error(
            f"Upstream tracks local-only path {collision}; refusing to overwrite "
            "local state. Nothing has been changed.")
        return False

    try:
        result = _git("reset", "--hard", "--quiet", "FETCH_HEAD")
    except OSError as e:
        logger.error(f"Could not run git: {e}.")
        return False
    if result.returncode != 0:
        logger.error("git reset failed.")
        return False

    return True


def _file_digest(filepath: str) -> bytes | None:
    if not path.isfile(filepath):
        return None
    try:
        with open(filepath, "rb") as handle:
            return sha256(handle.read()).digest()
    except OSError:
        return None


def _install_requirements() -> bool:
    # A failed install aborts the update instead of validating against a partial environment.
    if not path.exists("requirements.txt"):
        return True

    # uv venv may omit pip; try pip, then uv pip.
    attempts = (
        [executable, "-m", "pip", "install", "-q", "-r", "requirements.txt"],
        ["uv", "pip", "install", "--python", executable, "-q", "-r", "requirements.txt"],
    )
    last_error = ""
    ran_installer = False
    for command in attempts:
        try:
            result = srun(command, capture_output=True, stdin=DEVNULL, timeout=_INSTALL_TIMEOUT)
        except OSError as e:
            last_error = f"could not run {command[0]}: {e}"
            continue
        except TimeoutExpired:
            ran_installer = True
            last_error = f"{command[0]} timed out after {_INSTALL_TIMEOUT}s"
            continue
        ran_installer = True
        if result.returncode == 0:
            return True
        tail = (result.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        last_error = tail[-1] if tail else f"{command[0]} exited {result.returncode}"

    if not ran_installer:
        logger.error(
            f"No package installer could run ({last_error}); update rolled back. "
            "Nothing in the environment was changed."
        )
        return False

    logger.error(
        f"Dependencies could not be installed ({last_error}); update aborted and "
        "code rolled back. The environment may be partially changed; recreate it "
        "with `uv venv --seed` before retrying.")
    raise DependencyUpdateError("dependency installation failed")


# Placeholders for the probe below: Thunder.vars validates its configuration at
# import, and _run_update moves config.env aside before validating, so the child
# would otherwise fail on a good tree. The CI smoke test uses the same values.
_PROBE_ENV = {
    "API_ID": "123456",
    "API_HASH": "0123456789abcdef0123456789abcdef",
    "BOT_TOKEN": "123456:AA" + "x" * 30,
    "BIN_CHANNEL": "-1001234567890",
    "OWNER_ID": "123456",
    "DATABASE_URL": "mongodb://localhost:27017/probe",
}
_PROBE_PASS_ENV = (
    "PATH", "SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR", "TMP", "TEMP", "TMPDIR",
    "HOME", "USERPROFILE", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "VIRTUAL_ENV",
    "PYTHONPATH", "PYTHONHOME", "SSL_CERT_FILE", "SSL_CERT_DIR", "LOG_DIR",
    "SESSION_DIR",
)


def _probe_env() -> dict[str, str]:
    env = {key: environ[key] for key in _PROBE_PASS_ENV if key in environ}
    env.update(_PROBE_ENV)
    return env


def _validate() -> bool:
    """Confirm the tree compiles and can import what startup needs.

    compileall alone passes on an environment whose packages are broken, so the
    import probe is what catches it.
    """
    try:
        result = srun(
            [executable, "-m", "compileall", "-q", "Thunder", "update.py"],
            capture_output=True,
            stdin=DEVNULL,
        )
    except OSError as e:
        logger.error(f"Could not run compileall: {e}")
        return False
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or b"").decode("utf-8", "replace").strip()
        logger.error(f"Bytecode compilation failed: {detail or f'exited {result.returncode}'}")
        return False

    try:
        # The startup chain, not just the package: import __main__ before bot
        # to match production loop creation order.
        probe = srun(
            [executable, "-c",
             "from pyrogram import Client, filters, enums; "
             "import warpcrypto, Thunder, Thunder.__main__, Thunder.bot"],
            capture_output=True,
            stdin=DEVNULL,
            env=_probe_env(),
        )
    except OSError as e:
        logger.error(f"Could not import the application: {e}")
        return False
    if probe.returncode != 0:
        tail = (probe.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        logger.error(
            "The updated tree cannot import its dependencies: "
            f"{tail[-1] if tail else 'no output'}. Recreate the environment "
            "(`uv venv --seed .venv`) rather than installing over the old one."
        )
        return False
    return True


def _stale_sessions() -> list[str]:
    """*.session files the installed library refuses to open.

    Reported, never deleted: the file holds the bot's authorisation, so the
    operator removes it.

    Asked of the library rather than inferred from the stored schema version, which
    does not identify the format -- pyrofork's v4 layout fails to migrate while
    wzgram migrates v6 and v7. The library is tried on a snapshot, so the original
    is untouched.
    """
    try:
        import asyncio
        from pyrogram.storage import FileStorage
    except Exception:
        return []

    session_dir, _ = clean_env_str(environ.get("SESSION_DIR"), ".")
    if not path.isdir(session_dir):
        return []

    stale: list[str] = []

    def snapshot(source: str, destination: str) -> None:
        """Write a consistent copy of a SQLite database, WAL included.

        Copying the file alone loses committed pages still in the -wal sidecar,
        which an unclean stop leaves behind: the copy then looks corrupt when it is
        only uncheckpointed. The backup API reads through the WAL.
        """
        origin = sqlite_connect(f"file:{source}?mode=ro", uri=True)
        try:
            target = sqlite_connect(destination)
            try:
                origin.backup(target)
            finally:
                target.close()
        finally:
            origin.close()

    async def unreadable(source: str) -> bool:
        """Snapshot the session, open the copy, and report whether it failed."""
        with TemporaryDirectory(prefix="thunder-session-check-", ignore_cleanup_errors=True) as holder:
            copy = path.join(holder, "probe.session")
            try:
                snapshot(source, copy)
            except Exception:
                # Cannot snapshot it, so say nothing: an inconclusive answer must
                # not send the operator to delete a session that may be fine.
                return False
            storage = FileStorage("probe", Path(holder))
            try:
                await storage.open()
                return False
            except Exception:
                return True
            finally:
                try:
                    await storage.conn.close()
                except Exception:
                    pass

    for name in listdir(session_dir):
        if not name.endswith(".session"):
            continue
        session_path = path.join(session_dir, name) if session_dir != "." else name
        try:
            with open(session_path, "rb") as handle:
                if handle.read(15) != b"SQLite format 3":
                    continue
            if asyncio.run(unreadable(session_path)):
                stale.append(session_path)
        except Exception:
            continue
    return stale


def _run_update(repo: str, branch: str) -> bool | None:
    _recover_config_env()
    preflight = _preflight(repo, branch)
    if preflight is not True:
        # False: preconditions failed. None: self-update does not apply here.
        return preflight

    try:
        original = _git("rev-parse", "HEAD")
    except OSError as e:
        logger.error(f"Could not record the current Git commit: {e}. Nothing has been changed.")
        return False
    head = (original.stdout or b"").decode("utf-8", "replace").strip()
    if original.returncode != 0 or not head:
        logger.error("Could not record the current Git commit; nothing has been changed.")
        return False

    try:
        _snapshot()
    except OSError as e:
        # Nothing has been changed yet, so report rather than risk a half state.
        logger.error(
            f"Could not create a rollback copy in {path.dirname(_BACKUP)} ({e}). "
            f"That directory must be writable for an update to be safe. "
            f"Nothing has been changed.")
        return False

    # Move config aside: the reset below replaces tracked files, and config.env
    # is untracked in a user's checkout. The name is fixed, not per-process, so a
    # leftover from a killed run can be recovered later.
    if path.exists(_CONFIG_BACKUP) and not path.islink(_CONFIG_BACKUP):
        remove(_CONFIG_BACKUP)
    if path.exists("config.env"):
        try:
            _move_file("config.env", _CONFIG_BACKUP)
        except OSError as e:
            logger.error(f"Could not protect config.env before update ({e}); nothing has been changed.")
            return False

    reqs_before = _file_digest("requirements.txt")
    reqs_installed = False
    try:
        ok = _apply_upstream(repo, branch)
        if ok:
            reqs_after = _file_digest("requirements.txt")
            ok = _install_requirements()
            reqs_installed = ok and (reqs_before != reqs_after)
        if ok:
            ok = _validate()
        if not ok:
            _rollback(head)
            if reqs_installed:
                raise DependencyUpdateError("validation failed after dependency changes")
            return False

        logger.info("Successfully updated with Latest Updates!")

        # Advisory: never turns a good update into a failed one.
        try:
            for stale in _stale_sessions():
                logger.warning(
                    f"Session {stale} cannot be read by the installed library; "
                    "delete it and restart to re-authorise from BOT_TOKEN."
                )
        except Exception:
            logger.debug("Could not check session compatibility", exc_info=True)

        return True
    except DependencyUpdateError:
        _rollback(head)
        raise
    finally:
        if path.exists(_CONFIG_BACKUP) and not path.islink(_CONFIG_BACKUP):
            _move_file(_CONFIG_BACKUP, "config.env")


def main() -> int:
    app_dir = Path(__file__).resolve().parent
    if Path.cwd().resolve() != app_dir:
        chdir(app_dir)
    _recover_config_env()
    load_config_env()
    repo, _ = clean_env_str(environ.get("UPSTREAM_REPO"), UPSTREAM_REPO)
    branch, _ = clean_env_str(environ.get("UPSTREAM_BRANCH"), UPSTREAM_BRANCH or "main")
    if not repo:
        logger.info("No UPSTREAM_REPO set, skipping update")
        return 0
    try:
        result = _run_update(repo, branch)
    except DependencyUpdateError:
        return 2
    return 0 if result in (True, None) else 1


if __name__ == "__main__":
    exit(main())
