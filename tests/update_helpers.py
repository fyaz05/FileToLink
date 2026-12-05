"""Shared isolated repositories and subprocess fixtures for update.py tests."""
import importlib.util
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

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
    "HEROKU_APP_NAME", "FLY_APP_NAME", "WEBSITE_HOSTNAME",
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


def bash_executable():
    """A POSIX shell that can run thunder.sh."""
    for candidate in (
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files (x86)\Git\bin\bash.exe",
        shutil.which("bash"),
    ):
        if candidate and Path(candidate).is_file() and "system32" not in candidate.lower():
            return candidate
    return None


def force_rmtree(target):
    """Remove a tree that may contain read-only files.

    A real git repository keeps its loose objects and pack files read-only, and
    Windows refuses to delete those, so the tests need the same retry update.py
    applies to itself.
    """
    def on_error(func, path_, _exc):
        try:
            os.chmod(path_, os.stat(path_).st_mode | stat.S_IWRITE)
        except OSError:
            pass
        try:
            func(path_)
        except OSError:
            pass

    shutil.rmtree(target, onexc=on_error)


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


def make_upstream(broken=False):
    """A real bare repository to update from.

    `broken=True` adds a file that fails bytecode compilation, so the update
    applies and then fails validation -- which is what exercises the rollback.
    """
    root = Path(tempfile.mkdtemp(prefix="thunder_src_"))
    src, bare = root / "src", root / "up.git"
    shutil.copytree(REPO, src, ignore=SKIP)
    for command in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "deploy@example.invalid"],
        ["git", "config", "user.name", "Deploy"],
        ["git", "add", "."],
        ["git", "commit", "-qm", "deployment state"],
        ["git", "branch", "-M", "main"],
    ):
        subprocess.run(command, cwd=src, env=GIT_ENV, check=True, capture_output=True, timeout=120)
    (src / "UPSTREAM_MARKER.txt").write_text("from upstream\n", encoding="utf-8")
    if broken:
        (src / "Thunder" / "broken_syntax.py").write_text("def oops(:\n    pass\n", encoding="utf-8")
    for command in (
        ["git", "add", "."],
        ["git", "commit", "-qm", "upstream update"],
    ):
        subprocess.run(command, cwd=src, env=GIT_ENV, check=True, capture_output=True, timeout=120)
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(src), str(bare)],
        cwd=root,
        env=GIT_ENV,
        check=True,
        capture_output=True,
        timeout=120,
    )
    return root, bare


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


def make_sandbox():
    """A copy of the project with a real git repository and a config.env to protect."""
    root = Path(tempfile.mkdtemp(prefix="thunder_upd_"))
    target = root / "app"
    shutil.copytree(REPO, target, ignore=SKIP)
    force_rmtree(target / ".git")
    (target / "config.env").write_text("KEEP_ME=1\n", encoding="utf-8")

    git = _git_in(target)
    git("init", "-q")
    git("config", "user.email", "deploy@example.invalid")
    git("config", "user.name", "Deploy")
    git("add", "-A")
    git("commit", "-qm", "deployment state")
    git("branch", "-M", "main")
    (target / ".git" / "CANARY").write_text("history that must survive\n", encoding="utf-8")
    return root, target


def make_source_deployment():
    """A source-only deployment: no .git, but generated local state to protect."""
    root = Path(tempfile.mkdtemp(prefix="thunder_source_"))
    app = root / "app"
    shutil.copytree(REPO, app, ignore=SKIP)
    (app / "config.env").write_text("KEEP_ME=1\n", encoding="utf-8")
    (app / "Thunder" / "logs").mkdir(parents=True, exist_ok=True)
    (app / "Thunder" / "logs" / "bot.txt").write_text("live log\n", encoding="utf-8")
    return root, app


def make_deployment(history: bool = True):
    """make_sandbox plus a log directory and a user remote."""
    root = Path(tempfile.mkdtemp(prefix="thunder_deploy_"))
    app = root / "app"
    shutil.copytree(REPO, app, ignore=SKIP)
    force_rmtree(app / ".git")
    (app / "config.env").write_text("KEEP_ME=1\n", encoding="utf-8")
    (app / "Thunder" / "logs").mkdir(parents=True, exist_ok=True)
    (app / "Thunder" / "logs" / "bot.txt").write_text("live log\n", encoding="utf-8")

    if history:
        git = _git_in(app)
        git("init", "-q")
        git("config", "user.email", "deploy@example.invalid")
        git("config", "user.name", "Deploy")
        git("add", "-A")
        git("commit", "-qm", "deployment state")
        git("branch", "-M", "main")
        git("remote", "add", "origin", "https://example.invalid/deploy.git")
        (app / ".git" / "CANARY").write_text("private history that must survive\n", encoding="utf-8")
    return root, app
