"""Shared isolated repositories and subprocess fixtures for update.py tests."""
import atexit
import importlib.util
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

# Fixed metadata gives fixtures a shared base commit.
GIT_ENV = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
GIT_ENV.update({
    "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
})

PLATFORM_VARIABLES = {
    "KOYEB_PUBLIC_DOMAIN", "RENDER_EXTERNAL_URL", "RAILWAY_PUBLIC_DOMAIN",
    "HEROKU_APP_DEFAULT_DOMAIN_NAME", "FLY_APP_NAME", "WEBSITE_HOSTNAME",
    "CONFIG_FILE", "CONFIG_ENV_B64",
}
CONFIG_VARIABLES = PLATFORM_VARIABLES | {
    line.partition("=")[0].strip()
    for line in (REPO / "config_sample.env").read_text(encoding="utf-8").splitlines()
    if line.strip() and not line.lstrip().startswith("#") and "=" in line
}

BASE_ENV = {
    key: value for key, value in os.environ.items()
    if not key.startswith(("UPSTREAM", "GIT_"))
    and key not in CONFIG_VARIABLES
    and key not in {"SELF_UPDATE_ENABLED", "DYNO", "LOG_DIR", "SESSION_DIR", "PYTHONPATH",
                    "THUNDER_DRY_ARGS"}
}
BASE_ENV.update({
    "SELF_UPDATE_ENABLED": "1",
    "API_ID": "123456",
    "API_HASH": "0" * 32,
    "BOT_TOKEN": "123456:AA" + "x" * 30,
    "BIN_CHANNEL": "-1001234567890",
    "OWNER_ID": "1",
    "DATABASE_URL": "mongodb://localhost:27017/t",
})

# Every test copies the project into a sandbox. Virtualenvs and tool caches are
# excluded: a .venv here is ~75 MB across thousands of files and irrelevant to
# what is tested, and without this a run copies it once per test.
SKIP = shutil.ignore_patterns("__pycache__", "logs", "*.session*", "*.env", "*.tar.gz",
                              ".git", ".venv", "venv", ".pytest_cache", ".ruff_cache",
                              "log.text", "VPS.md", "PLAN.md")


def load_update():
    """Import update.py so its helpers can be called directly."""
    spec = importlib.util.spec_from_file_location("_update_under_test", REPO / "update.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def stub_installers(monkeypatch, module, *, pip=True, uv=True):
    """Control the availability probes _install_requirements consults."""
    monkeypatch.setattr(
        module.importlib.util, "find_spec",
        lambda name, package=None: object() if pip and name == "pip" else None)
    monkeypatch.setattr(module, "which", lambda name: "uv" if uv and name == "uv" else None)


def require_bash():
    """Return a bash path for POSIX scripts, or skip."""
    if os.name != "nt":
        bash = shutil.which("bash")
    else:
        candidates: list[str | None] = [
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files (x86)\Git\bin\bash.exe",
        ]
        git = shutil.which("git")
        if git:
            bin_dir = Path(git).resolve().parent
            for root in (bin_dir.parent, bin_dir.parent.parent):
                candidates.append(str(root / "bin" / "bash.exe"))
        candidates.append(shutil.which("bash"))
        bad_parts = {"system32", "windowsapps", "wsl"}
        bash = next(
            (
                c for c in candidates
                if c and Path(c).is_file()
                and not bad_parts & set(Path(c).as_posix().lower().split("/"))
            ),
            None,
        )
    if bash is None:
        pytest.skip("bash is required")
    return bash


def git_path_entries():
    """Directories needed to run git from an isolated PATH."""
    git = shutil.which("git")
    if not git:
        return []
    bin_dir = Path(git).resolve().parent
    entries = [bin_dir]
    if os.name == "nt":
        for root in (bin_dir.parent, bin_dir.parent.parent):
            usr_bin = root / "usr" / "bin"
            if usr_bin.is_dir():
                entries.append(usr_bin)
                break
        system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
        if system_root:
            entries.append(Path(system_root) / "System32")
    return entries


def force_rmtree(target):
    """Remove a tree or directory link, handling read-only files."""
    target = Path(target)
    if target.is_junction():
        try:
            os.rmdir(target)
        except FileNotFoundError:
            pass
        return
    if target.is_symlink():
        target.unlink(missing_ok=True)
        return
    try:
        resolved = target.resolve()
        cwd = Path.cwd().resolve()
    except OSError:
        resolved = cwd = None
    if resolved is not None and cwd is not None and (
            cwd == resolved or resolved in cwd.parents):
        os.chdir(resolved.parent)

    def on_error(func, path_, _exc):
        try:
            os.chmod(path_, os.stat(path_).st_mode | stat.S_IWRITE)
        except OSError:
            pass
        try:
            func(path_)
        except OSError:
            pass

    shutil.rmtree(resolved if resolved is not None else target, onexc=on_error)


def run_update(cwd, upstream="", branch="main", timeout=400):
    """Run update.py in `cwd` against `upstream`, with offline placeholders and stubbed pip."""
    with tempfile.TemporaryDirectory(prefix="thunder_stub_pip_") as stub_pip:
        (Path(stub_pip) / "pip.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
        env = dict(BASE_ENV)
        env["UPSTREAM_REPO"] = str(upstream)
        env["UPSTREAM_BRANCH"] = branch
        env["PYTHONPATH"] = stub_pip
        return subprocess.run(
            [sys.executable, "update.py"],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )


def _git_commit_all(target, message):
    git = _git_in(target)
    git("add", "-A")
    git("commit", "-qm", message)


def _git_init(target, *, remote=None):
    git = _git_in(target)
    git("init", "-q")
    git("config", "user.email", "deploy@example.invalid")
    git("config", "user.name", "Deploy")
    _git_commit_all(target, "deployment state")
    git("branch", "-M", "main")
    if remote:
        git("remote", "add", "origin", remote)


def _template_dir(prefix):
    root = Path(tempfile.mkdtemp(prefix=prefix))
    atexit.register(force_rmtree, root)
    return root


_TEMPLATES = {}


def _upstream_template(broken):
    broken = bool(broken)
    key = ("upstream", broken)
    if key in _TEMPLATES:
        return _TEMPLATES[key]
    root = _template_dir("thunder_tpl_src_")
    src, bare = root / "src", root / "up.git"
    shutil.copytree(REPO, src, ignore=SKIP)
    _git_init(src)
    (src / "UPSTREAM_MARKER.txt").write_text("from upstream\n", encoding="utf-8")
    if broken:
        (src / "Thunder" / "broken_syntax.py").write_text("def oops(:\n    pass\n", encoding="utf-8")
    _git_commit_all(src, "upstream update")
    _git_in(root)("clone", "-q", "--bare", str(src), str(bare))
    _TEMPLATES[key] = (src, bare)
    return _TEMPLATES[key]


def make_upstream(broken=False):
    """A real bare repository to update from.

    `broken=True` adds a file that fails bytecode compilation, so the update
    applies and then fails validation -- which is what exercises the rollback.
    """
    tpl_src, tpl_bare = _upstream_template(broken)
    root = Path(tempfile.mkdtemp(prefix="thunder_src_"))
    src, bare = root / "src", root / "up.git"
    shutil.copytree(tpl_src, src)
    shutil.copytree(tpl_bare, bare)
    return root, bare


def _app_template(key, tpl_prefix, *, logs=False, history=True, remote=None, canary=None):
    if key in _TEMPLATES:
        return _TEMPLATES[key]
    root = _template_dir(tpl_prefix)
    app = root / "app"
    shutil.copytree(REPO, app, ignore=SKIP)
    (app / "config.env").write_text("KEEP_ME=1\n", encoding="utf-8")
    if logs:
        (app / "Thunder" / "logs").mkdir(parents=True, exist_ok=True)
        (app / "Thunder" / "logs" / "bot.txt").write_text("live log\n", encoding="utf-8")
    if history:
        _git_init(app, remote=remote)
        if canary:
            (app / ".git" / "CANARY").write_text(canary, encoding="utf-8")
    _TEMPLATES[key] = app
    return app


def _copy_template(template, prefix):
    root = Path(tempfile.mkdtemp(prefix=prefix))
    app = root / "app"
    shutil.copytree(template, app)
    return root, app


def make_sandbox():
    """A copy of the project with a real git repository and a config.env to protect."""
    tpl = _app_template(
        ("sandbox",), "thunder_tpl_sandbox_",
        canary="history that must survive\n",
    )
    return _copy_template(tpl, "thunder_upd_")


def make_source_deployment():
    """A source-only deployment: no .git, but generated local state to protect."""
    tpl = _app_template(("deployment", False), "thunder_tpl_deploy_", logs=True, history=False)
    return _copy_template(tpl, "thunder_source_")


def make_deployment(history: bool = True):
    """make_sandbox plus a log directory and a user remote."""
    history = bool(history)
    tpl = _app_template(
        ("deployment", history), "thunder_tpl_deploy_",
        logs=True, history=history,
        remote="https://example.invalid/deploy.git" if history else None,
        canary="private history that must survive\n" if history else None,
    )
    return _copy_template(tpl, "thunder_deploy_")


def _git_in(target):
    def git(*args):
        return subprocess.run(
            ["git", *args],
            cwd=target,
            env=GIT_ENV,
            check=True,
            capture_output=True,
            timeout=120,
        )
    return git
