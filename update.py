import errno
import importlib.util
import os

try:
    import fcntl
except ImportError:
    fcntl = None
from fnmatch import fnmatch
from os import chdir, chmod, environ, listdir, path, remove, replace, rmdir, stat
from pathlib import Path, PurePath
from shutil import copy2, copytree, ignore_patterns, rmtree, which
from sqlite3 import connect as sqlite_connect
from stat import S_IWRITE
from subprocess import DEVNULL, TimeoutExpired, run as srun
from sys import executable, exit
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit, urlunsplit

from Thunder.utils.config_values import clean_env_str, load_config_env, parse_bool_env
from Thunder.utils.logger import logger

# Rollback state lives beside the tree, so replacing the tree cannot overwrite it.
_BOOTSTRAP = "bootstrap"
_BACKUP = path.join("..", "thunder_rollback")
_REBOOTSTRAP = path.join("..", ".thunder-rebootstrap")
_BOOTSTRAP_MARKER = path.join("..", ".thunder-bootstrap")
_LOCK = path.join("..", ".thunder-update.lock")
_CONFIG_BACKUP = path.join("..", ".config.env.thunder.tmp")
_GIT_NETWORK_TIMEOUT = 30
_INSTALL_TIMEOUT = 300
_VALIDATE_TIMEOUT = 120


class DependencyUpdateError(RuntimeError):
    pass


class UpdateBusyError(RuntimeError):
    pass


_GIT_LOCATION_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX",
)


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
    env = {key: value for key, value in environ.items() if key not in _GIT_LOCATION_VARS}
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GCM_INTERACTIVE", "never")
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    return env


def _git(*args: str, timeout: int | None = None, capture_output: bool = True):
    return srun(["git", *args], capture_output=capture_output, stdin=DEVNULL, env=_git_env(), timeout=timeout)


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


def _preflight(repo: str, branch: str) -> bool | str | None:
    """Decide whether this deployment can self-update at all.

    Returns True to proceed, None when the deployment structurally cannot update
    (container image or dyno), _BOOTSTRAP when a checkout must be created, and
    False when something is wrong.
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

    if not path.lexists(".git"):
        _clear_bootstrap_marker()
        try:
            remove(_REBOOTSTRAP)
        except OSError:
            pass
        # A source-only deployment gets a checkout created in _run_update.
        return _BOOTSTRAP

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

    if path.exists(_REBOOTSTRAP):
        _drop_checkout()
        if path.lexists(".git"):
            logger.error("Could not remove the stale checkout; retry on the next start.")
            return False
        try:
            remove(_REBOOTSTRAP)
        except OSError:
            pass
        return _BOOTSTRAP

    if path.exists(_BOOTSTRAP_MARKER):
        logger.warning("Rebuilding the checkout left by an interrupted bootstrap.")
        _drop_checkout()
        if path.lexists(".git"):
            logger.error("Could not remove the interrupted checkout; retry on the next start.")
            return False
        return _BOOTSTRAP

    try:
        head = _git("rev-parse", "--verify", "--quiet", "HEAD")
    except OSError as e:
        logger.error(f"Could not inspect the checkout: {e}.")
        return False
    if head.returncode != 0:
        logger.error("The checkout has no commits and no bootstrap was in progress; refusing to replace it.")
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
        tracked = _git("ls-tree", "-r", "-z", "--name-only", "FETCH_HEAD",
                       timeout=_GIT_NETWORK_TIMEOUT)
    except TimeoutExpired:
        logger.error(f"Could not inspect the upstream tree (timed out after {_GIT_NETWORK_TIMEOUT}s).")
        return None
    except OSError as e:
        logger.error(f"Could not inspect the upstream tree: {e}.")
        return None
    if tracked.returncode != 0:
        logger.error("Could not inspect the upstream tree.")
        return None
    for raw in (tracked.stdout or b"").split(b"\0"):
        if not raw:
            continue
        relative = os.fsdecode(raw)
        if relative == "config_sample.env" or not path.lexists(relative):
            continue
        if _generated_relative(relative):
            return relative
        # An upstream file can replace a local directory holding generated state.
        if path.isdir(relative) and not path.islink(relative):
            for root, _dirs, files in os.walk(relative):
                for name in files + _dirs:
                    candidate = path.join(root, name)
                    if _generated_relative(path.relpath(candidate)):
                        return candidate
    return ""


def _apply_upstream(repo: str, branch: str) -> bool:
    """Fast-forward the current branch without replacing history or local state."""
    safe_repo = _redact_url(repo)
    try:
        fetched = _git("fetch", "--quiet", "--", repo, branch,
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


def _clear_bootstrap_marker() -> None:
    try:
        remove(_BOOTSTRAP_MARKER)
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.error(f"Could not clear the bootstrap marker: {e}")


def _drop_checkout() -> None:
    if not path.lexists(".git"):
        _clear_bootstrap_marker()
        return
    try:
        if path.isdir(".git") and not path.islink(".git"):
            rmtree(".git", onexc=_on_rmtree_error)
        else:
            remove(".git")
    except OSError as e:
        logger.error(f"Could not remove the bootstrap checkout: {e}")
        # Marker lets the next run recover a stale index.
        try:
            with open(_REBOOTSTRAP, "w", encoding="utf-8"):
                pass
        except OSError:
            pass
        return
    _clear_bootstrap_marker()


def _bootstrap_checkout(repo: str, branch: str) -> bool:
    """Give a source-only deployment a git checkout at the upstream commit."""
    marked = False
    ok = False
    try:
        if path.lexists(".git"):
            logger.error("A git checkout appeared during bootstrap; refusing to replace it.")
            return False
        try:
            with open(_BOOTSTRAP_MARKER, "w", encoding="utf-8"):
                pass
        except OSError as e:
            logger.error(f"Could not record the bootstrap state: {e}")
            return False
        marked = True
        if _git("init", "--quiet").returncode != 0:
            logger.error("Could not initialise a git checkout for self-update.")
            return False
        if _git("fetch", "--quiet", "--", repo, branch,
                timeout=_GIT_NETWORK_TIMEOUT).returncode != 0:
            logger.error(f"Could not fetch {_redact_url(repo)} during bootstrap.")
            return False
        collision = _local_state_collision()
        if collision is None:
            return False
        if collision:
            logger.error(
                f"Upstream tracks local-only path {collision}; refusing to overwrite it.")
            return False
        if _git("reset", "--hard", "--quiet", "FETCH_HEAD").returncode != 0:
            logger.error("Could not apply upstream files during bootstrap.")
            return False
        ok = True
        logger.warning(
            "Initialised a git checkout from upstream; local code edits were replaced, "
            "generated files were kept.")
        return True
    except TimeoutExpired:
        logger.error(f"Bootstrap timed out after {_GIT_NETWORK_TIMEOUT}s fetching {_redact_url(repo)}.")
        return False
    except OSError as e:
        logger.error(f"Could not bootstrap a git checkout: {e}")
        return False
    finally:
        if marked and not ok:
            _drop_checkout()


def _take_snapshot() -> bool:
    try:
        _snapshot()
    except OSError as e:
        logger.error(
            f"Could not create a rollback copy in {path.dirname(_BACKUP)} ({e}). "
            f"That directory must be writable for an update to be safe. "
            f"Nothing has been changed.")
        return False
    return True


def _install_requirements() -> tuple[bool, bool]:
    """Return (success, environment_touched) after trying pip, then uv pip."""
    if not path.exists("requirements.txt"):
        return True, False

    try:
        pip_available = importlib.util.find_spec("pip") is not None
    except (ImportError, ValueError, OSError):
        pip_available = False
    uv_available = which("uv") is not None
    if not pip_available and not uv_available:
        logger.error(
            "No package installer is available (pip module and uv are both missing); "
            "update aborted. Nothing in the environment was changed.")
        return False, False

    # A running command may have changed packages; the digest cannot see that.
    attempts = (
        [executable, "-m", "pip", "install", "-q", "-r", "requirements.txt"],
        ["uv", "pip", "install", "--python", executable, "-q", "-r", "requirements.txt"],
    )
    last_error = ""
    command_ran = False
    for command in attempts:
        if command[0] == "uv" and not uv_available:
            continue
        if command[0] != "uv" and not pip_available:
            continue
        try:
            result = srun(command, capture_output=True, stdin=DEVNULL, timeout=_INSTALL_TIMEOUT)
        except OSError as e:
            last_error = f"could not run {command[0]}: {e}"
            continue
        except TimeoutExpired:
            command_ran = True
            last_error = f"{command[0]} timed out after {_INSTALL_TIMEOUT}s"
            continue
        detail = (result.stderr or b"").decode("utf-8", "replace")
        command_ran = True
        if result.returncode == 0:
            return True, True
        tail = detail.strip().splitlines()
        last_error = tail[-1] if tail else f"{command[0]} exited {result.returncode}"

    if not command_ran:
        logger.error(
            f"No package installer could run ({last_error}); update aborted. "
            "Nothing in the environment was changed.")
        return False, False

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
            timeout=_VALIDATE_TIMEOUT,
        )
    except TimeoutExpired:
        logger.error(f"Bytecode compilation timed out after {_VALIDATE_TIMEOUT}s.")
        return False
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
            timeout=_VALIDATE_TIMEOUT,
        )
    except TimeoutExpired:
        logger.error(f"The application import probe timed out after {_VALIDATE_TIMEOUT}s.")
        return False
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
    session_dir, _ = clean_env_str(environ.get("SESSION_DIR"), ".")
    if not path.isdir(session_dir):
        return []
    try:
        entries = listdir(session_dir)
    except OSError:
        return []

    sqlite_candidates: list[str] = []
    for name in entries:
        if not name.endswith(".session"):
            continue
        session_path = path.join(session_dir, name) if session_dir != "." else name
        if not path.isfile(session_path):
            continue
        try:
            with open(session_path, "rb") as handle:
                if handle.read(15) == b"SQLite format 3":
                    sqlite_candidates.append(session_path)
        except Exception:
            continue
    if not sqlite_candidates:
        return []

    try:
        import asyncio

        from pyrogram.storage import FileStorage
    except Exception:
        return []

    def snapshot(source: str, destination: str) -> None:
        """Write a consistent copy of a SQLite database, WAL included.

        Copying the file alone loses committed pages still in the -wal sidecar,
        which an unclean stop leaves behind: the copy then looks corrupt when it is
        only uncheckpointed. The backup API reads through the WAL.
        """
        origin = sqlite_connect(f"{Path(source).resolve().as_uri()}?mode=ro", uri=True)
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
                    if storage.conn is not None:
                        await storage.conn.close()
                except Exception:
                    pass

    async def collect_stale() -> list[str]:
        stale: list[str] = []
        for session_path in sqlite_candidates:
            try:
                if await unreadable(session_path):
                    stale.append(session_path)
            except Exception:
                continue
        return stale

    return asyncio.run(collect_stale())


def _acquire_lock() -> int | None:
    """Hold an OS-backed lock for the whole update; never unlink a held lock."""
    try:
        fd = os.open(_LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as e:
        logger.error(f"Could not create the update lock: {e}")
        return None
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            if not os.fstat(fd).st_size:
                os.write(fd, b"0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError:
        os.close(fd)
        logger.error("Another update is already running; skipping this one.")
        raise UpdateBusyError from None
    return fd


def _release_lock(fd: int) -> None:
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
        else:
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError as e:
        logger.error(f"Could not release the update lock: {e}", exc_info=True)
    finally:
        os.close(fd)


def _run_update(repo: str, branch: str) -> bool | str | None:
    preflight = _preflight(repo, branch)
    bootstrapped = False
    if preflight == _BOOTSTRAP:
        if not _take_snapshot():
            return False
        if not _bootstrap_checkout(repo, branch):
            _rollback("")
            _drop_checkout()
            return False
        bootstrapped = True
        preflight = True
    if preflight is not True:
        # False: preconditions failed. None: self-update does not apply here.
        return preflight

    try:
        original = _git("rev-parse", "HEAD")
    except OSError as e:
        logger.error(f"Could not record the current Git commit: {e}.")
        if bootstrapped:
            _rollback("")
            _drop_checkout()
        return False
    head = (original.stdout or b"").decode("utf-8", "replace").strip()
    if original.returncode != 0 or not head:
        logger.error("Could not record the current Git commit.")
        if bootstrapped:
            _rollback("")
            _drop_checkout()
        return False

    if not bootstrapped and not _take_snapshot():
        return False

    # Move config aside: the reset below replaces tracked files, and config.env
    # is untracked in a user's checkout. The name is fixed, not per-process, so a
    # leftover from a killed run can be recovered later.
    if path.exists(_CONFIG_BACKUP) and not path.islink(_CONFIG_BACKUP):
        remove(_CONFIG_BACKUP)
    if path.islink("config.env"):
        logger.error("config.env is a symlink; refusing to replace it with a backup.")
        if bootstrapped:
            _rollback("")
            _drop_checkout()
        return False
    if path.exists("config.env"):
        try:
            _move_file("config.env", _CONFIG_BACKUP)
        except OSError as e:
            logger.error(f"Could not protect config.env before update ({e}).")
            if bootstrapped:
                _rollback("")
                _drop_checkout()
            return False

    def restore():
        # After bootstrap the snapshot is the only rollback source.
        _rollback("" if bootstrapped else head)
        # The next run re-bootstraps from the source-only tree.
        if bootstrapped:
            _drop_checkout()

    installed = False
    try:
        ok = _apply_upstream(repo, branch)
        if ok:
            ok, installed = _install_requirements()
        if ok:
            ok = _validate()
        if not ok:
            if installed:
                # The except below owns the only rollback, so this cannot run twice.
                raise DependencyUpdateError("validation failed after dependency changes")
            restore()
            return False

        if bootstrapped:
            _clear_bootstrap_marker()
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
        try:
            restore()
        except OSError as e:
            logger.error(f"Rollback failed after an unsafe update: {e}", exc_info=True)
        raise
    finally:
        if path.exists(_CONFIG_BACKUP) and not path.islink(_CONFIG_BACKUP):
            try:
                _move_file(_CONFIG_BACKUP, "config.env")
            except OSError as e:
                logger.error(
                    f"Could not restore config.env; backup kept at {_CONFIG_BACKUP}: {e}",
                    exc_info=True,
                )


def main() -> int:
    app_dir = Path(__file__).resolve().parent
    if Path.cwd().resolve() != app_dir:
        chdir(app_dir)
    try:
        lock = _acquire_lock()
    except UpdateBusyError:
        return 3
    if lock is None:
        return 1
    try:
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
    finally:
        _release_lock(lock)


if __name__ == "__main__":
    exit(main())
