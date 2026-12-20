"""CI publishing, smoke-test, and dependency invariants."""
import re
import shlex
import tomllib
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"
PINNED_ACTION = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
PUSH_EVENT = "github.event_name == 'push'"
_IGNORED_DIRS = {"__pycache__", ".git", ".venv", "venv", "node_modules"}

# Read from .python-version so a version bump has one place to change.
PRIMARY_PYTHON = (REPO / ".python-version").read_text(encoding="utf-8").strip()


def load(path: Path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def workflow():
    return load(WORKFLOWS / "tests.yml")


def triggers(doc):
    # PyYAML implements YAML 1.1, where the bare key `on` parses as boolean True.
    return doc.get("on", doc.get(True, {})) or {}


def uses_of(doc, job, prefix):
    return [step for step in doc["jobs"][job]["steps"]
            if str(step.get("uses", "")).startswith(prefix)]


def test_no_other_workflow_can_publish_an_image():
    others = [entry for entry in WORKFLOWS.iterdir() if entry.name != "tests.yml"]
    publishers = [
        entry.name for entry in others
        if any(marker in entry.read_text(encoding="utf-8")
               for marker in ("docker/build-push-action", "docker push"))
    ]
    assert publishers == [], f"{publishers} can publish an image outside the gated workflow"


def test_nothing_publishes_before_the_tests_pass():
    doc = workflow()
    needs = doc["jobs"]["build"].get("needs") or []
    needs = [needs] if isinstance(needs, str) else needs
    assert "test" in needs, "the image must not build unless the tests passed"

    logins = uses_of(doc, "build", "docker/login-action")
    assert logins, "pushing needs a login step"
    for step in logins:
        assert PUSH_EVENT in step.get("if", ""), "no secret may be requested on a pull request"

    pushes = [step for step in doc["jobs"]["build"]["steps"]
              if "docker push" in str(step.get("run", ""))]
    assert pushes, "nothing publishes the tested image"
    for step in pushes:
        assert PUSH_EVENT in step.get("if", ""), "no push may happen on a pull request"

    builds = uses_of(doc, "build", "docker/build-push-action")
    assert builds, "the build job must build something"
    for step in builds:
        push = step.get("with", {}).get("push")
        if push in (None, "false", False):
            continue
        gated = (
            str(step.get("if", "")).strip() == PUSH_EVENT
            or str(push).strip() == f"${{{{ {PUSH_EVENT} }}}}"
        )
        assert gated, f"a publish is not gated on a push event: {step.get('name')}"


def test_a_publish_is_reached_only_after_the_image_has_been_run():
    steps = workflow()["jobs"]["build"]["steps"]

    smoke = [i for i, step in enumerate(steps)
             if "docker run" in str(step.get("run", ""))]
    assert smoke, "the image is never run, so nothing is tested"
    first_smoke = min(smoke)

    for i, step in enumerate(steps):
        publishes = (step.get("with") or {}).get("push") in (True, "true") or \
            "docker push" in str(step.get("run", ""))
        if publishes:
            assert i > first_smoke, (
                f"step {i} ({step.get('name')}) publishes before the smoke test at "
                f"{first_smoke}, so a broken image can reach latest"
            )


def test_the_image_is_built_only_once():
    builds = uses_of(workflow(), "build", "docker/build-push-action")
    assert len(builds) == 1, (
        "publish must push the tested image instead of rebuilding it"
    )


def test_publish_pushes_the_tested_image():
    steps = workflow()["jobs"]["build"]["steps"]
    publishes = [step for step in steps if "docker push" in str(step.get("run", ""))]
    assert len(publishes) == 1, "publish must be a single docker push of the tested image"

    run = str(publishes[0].get("run", ""))
    assert re.search(r"docker tag\s+fyaz05/thunder:test\s+fyaz05/thunder:latest\b", run), (
        "publish must tag the smoke-tested image"
    )
    assert re.search(r"docker push\s+fyaz05/thunder:latest\b", run), (
        "publish must push fyaz05/thunder:latest"
    )
    assert PUSH_EVENT in publishes[0].get("if", ""), "publish must be gated on a push event"


def test_flag_forwarding_is_asserted_with_the_dry_run_sentinel():
    runs = [str(step.get("run", "")) for step in workflow()["jobs"]["build"]["steps"]
            if "docker run" in str(step.get("run", ""))]
    raw = "\n".join(runs)
    assert "THUNDER_DRY_ARGS=1" in raw, (
        "the smoke test must set the dry-run sentinel to see forwarded arguments"
    )
    assert 'test "$output" = "--check"' in raw, (
        "an exit code alone cannot prove that --check reached Thunder"
    )


def test_actions_are_pinned_to_commits():
    text = (WORKFLOWS / "tests.yml").read_text(encoding="utf-8")
    for reference in re.findall(r"uses:\s*(\S+)", text):
        assert PINNED_ACTION.match(reference), f"{reference} can be repointed; pin a commit SHA"


def test_jobs_are_bounded_and_read_only():
    doc = workflow()
    assert doc["permissions"] == {"contents": "read"}
    for name, job in doc["jobs"].items():
        assert "github.repository ==" in job.get("if", ""), f"{name} would also run in forks"
        assert job.get("timeout-minutes"), f"{name} can hang until the 6-hour limit"


def test_the_suite_runs_on_both_operating_systems():
    matrix = workflow()["jobs"]["test"]["strategy"]["matrix"]
    assert any(os_name.startswith("ubuntu") for os_name in matrix["os"]), matrix["os"]
    assert any(os_name.startswith("windows") for os_name in matrix["os"]), (
        "winloop and update.py's chmod fallback require Windows"
    )
    assert PRIMARY_PYTHON in [str(value) for value in matrix["python-version"]]


def test_the_tested_python_is_the_one_the_project_ships():
    matrix = workflow()["jobs"]["test"]["strategy"]["matrix"]
    tested = {str(value) for value in matrix["python-version"]}
    tested |= {str(entry["python-version"]) for entry in matrix.get("include", [])}

    stated = (REPO / ".python-version").read_text(encoding="utf-8").strip()

    assert stated in tested, \
        f".python-version says {stated!r} but CI tests {sorted(tested)}"

    # Parse FROM so directives/comments cannot satisfy the version check.
    base_images = re.findall(r"^FROM\s+(\S+)", (REPO / "Dockerfile").read_text(encoding="utf-8"),
                             flags=re.MULTILINE | re.IGNORECASE)
    assert base_images, "the Dockerfile has no FROM line"
    minor = ".".join(stated.split(".")[:2])
    assert any(re.fullmatch(rf"python:{re.escape(minor)}(\.\d+)?-\w+", image)
               for image in base_images), \
        f"the Dockerfile builds from {base_images}, not {minor}"


def test_a_weekly_run_guards_the_floating_dependencies():
    schedule = triggers(workflow()).get("schedule")
    assert schedule, (
        "requirements.txt floats, so a weekly run on fresh dependencies is the "
        "only guard against a bad release"
    )
    assert schedule[0].get("cron"), (
        "requirements.txt floats, so a weekly run on fresh dependencies is the "
        "only guard against a bad release"
    )


def test_duplicate_pull_request_runs_are_cancelled():
    concurrency = workflow()["concurrency"]
    assert "pull_request" in str(concurrency["cancel-in-progress"]), (
        "cancelling a run that is mid-publish is worse than waiting for it"
    )


def test_attestations_are_built_with_a_driver_that_supports_them():
    """provenance: mode=max requires the containerd driver."""
    doc = workflow()
    steps = doc["jobs"]["build"]["steps"]
    names = [str(step.get("uses", "")) for step in steps]

    asserted = [step for step in steps
                if step.get("with", {}).get("provenance") not in (None, "false", False)]
    if not asserted:
        return  # opted out of attestations; nothing to support

    assert any(name.startswith("docker/setup-buildx-action@") for name in names), (
        "an explicit provenance attestation requires a container-driver builder"
    )


def test_the_built_image_is_actually_run():
    steps = workflow()["jobs"]["build"]["steps"]
    smoke = [step for step in steps if "docker run" in str(step.get("run", ""))]
    assert smoke, "the image is built and pushed without ever being started"

    build = [step for step in steps
             if str(step.get("uses", "")).startswith("docker/build-push-action")]
    assert build, "the smoke test needs an image to run"
    with_ = build[0].get("with", {})

    # The image has no config.env; supply required placeholders.
    smoke_run = " ".join(str(step.get("run", "")) for step in smoke)
    smoke_env = {}
    for step in smoke:
        smoke_env.update(step.get("env", {}) or {})
    supplied = " ".join(smoke_env.values()) + smoke_run
    for required in ("API_ID", "API_HASH", "BOT_TOKEN", "BIN_CHANNEL", "DATABASE_URL"):
        assert required in supplied, (
            f"smoke test never sets {required}; Thunder.vars raises without it, "
            "failing a good image"
        )

    # Test the locally loaded image, not a registry pull.
    assert with_.get("load") in (True, "true"), (
        "the image under test must be loaded into the daemon, or `docker run` "
        "finds nothing before any pull"
    )
    assert with_.get("push") in (None, "false", False), \
        "the build that gets tested must not also be the one that publishes"

    # Interpolated step outputs must declare matching IDs.
    id_values = {step.get("id") for step in steps}
    referenced = set()
    for step in smoke:
        for value in [*list(step.get("env", {}).values()), str(step.get("run", ""))]:
            referenced |= set(re.findall(r"steps\.([A-Za-z0-9_-]+)\.", str(value)))
    assert referenced <= id_values, (
        f"interpolates steps.{sorted(referenced - id_values)} but no such id exists"
    )


def test_every_advertised_command_has_a_handler():
    import ast

    commands_src = (REPO / "Thunder" / "utils" / "commands.py").read_text(encoding="utf-8")
    advertised = set()
    for node in ast.walk(ast.parse(commands_src)):
        if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict) and any(
                getattr(t, "id", "") == "command_descriptions" for t in node.targets)):
            advertised = {
                k.value for k in node.value.keys
                if isinstance(k, ast.Constant) and isinstance(k.value, str)
            }
    assert advertised, "the command table could not be read"

    plugins = (REPO / "Thunder" / "bot" / "plugins").glob("*.py")
    registered = set()
    for plugin in plugins:
        for match in re.findall(r'command\(\s*"([^"]+)"', plugin.read_text(encoding="utf-8")):
            registered.add(match)

    assert advertised <= registered, \
        f"advertised to Telegram but never registered: {sorted(advertised - registered)}"


def _pyproject() -> dict:
    return tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))


def _assert_no_standalone_config(*names: str) -> None:
    found = [
        p.relative_to(REPO)
        for name in names
        for p in sorted(REPO.rglob(name))
        if not (_IGNORED_DIRS & set(p.parts))
    ]
    assert found == [], f"standalone config overrides pyproject.toml: {found}"


def _assert_blocking_gate_commands(
    doc: dict, job_name: str, pattern: str, prefix: list[str], disallowed: set[str]
) -> None:
    job = doc["jobs"][job_name]
    assert job.get("continue-on-error") in (None, False), f"{job_name} cannot be advisory"
    for step in job["steps"]:
        assert step.get("continue-on-error") in (None, False), (
            f"{job_name} step {step.get('name')!r} cannot be allowed to fail"
        )
    runs = [str(step.get("run", "")).strip() for step in job["steps"]
            if re.search(pattern, str(step.get("run", "")))]
    assert runs, f"{job_name} no longer runs {' '.join(prefix)}"
    for run in runs:
        assert not any(op in run for op in ("||", "&&", ";")), f"{run!r} must not chain or fall back"
        tokens = shlex.split(run)
        assert tokens[:len(prefix)] == prefix, f"{run!r} must invoke `{' '.join(prefix)}`"
        bad_flags = [tok for tok in tokens[len(prefix):] if tok.split("=", 1)[0] in disallowed]
        assert not bad_flags, f"{run!r} uses disallowed flag(s): {bad_flags}"


def test_the_type_check_is_a_blocking_gate():
    doc = workflow()
    _assert_blocking_gate_commands(
        doc,
        "typecheck",
        r"\bty\s+check\b",
        ["python", "-m", "ty", "check"],
        {
            "--exit-zero", "--exit-zero-on-warning", "--ignore", "--warn",
            "--exclude", "--baseline", "--add-ignore", "-c", "--config",
            "--config-file", "--no-respect-ignore-files", "--no-force-exclude",
            "--python-version", "--python-platform",
        },
    )
    needs = doc["jobs"]["build"].get("needs") or []
    needs = [needs] if isinstance(needs, str) else needs
    assert "typecheck" in needs, "the image must not build unless the type check passed"


def test_ty_checks_the_python_the_project_ships_on_every_platform():
    ty_config = _pyproject()["tool"]["ty"]
    assert ty_config["environment"]["python-version"] == PRIMARY_PYTHON
    assert ty_config["environment"]["python-platform"] == "all", (
        "update.py uses fcntl and msvcrt, so one gate has to see both platforms"
    )
    setup_steps = uses_of(workflow(), "typecheck", "actions/setup-python@")
    assert setup_steps, "typecheck job must configure Python"
    for step in setup_steps:
        assert str(step.get("with", {}).get("python-version")) == PRIMARY_PYTHON


def test_ty_floats_and_has_no_escape_hatch():
    reqs = (REPO / "requirements-dev.txt").read_text(encoding="utf-8")
    entries = [line.strip() for line in reqs.splitlines()
               if line.strip() and not line.lstrip().startswith("#")]
    ty_entries = [entry for entry in entries
                  if re.split(r"[<>=!~;\[ (]", entry, maxsplit=1)[0].lower() == "ty"]
    assert ty_entries == ["ty"], f"ty must float unpinned, once: {ty_entries}"

    _assert_no_standalone_config("ty.toml")
    ty_config = _pyproject()["tool"]["ty"]
    assert set(ty_config) == {"environment"}, (
        f"unexpected [tool.ty] keys can silence findings: {sorted(set(ty_config) - {'environment'})}"
    )
    assert set(ty_config["environment"]) == {"python-version", "python-platform"}, (
        "unexpected [tool.ty.environment] keys: "
        f"{sorted(set(ty_config['environment']) - {'python-version', 'python-platform'})}"
    )

    # The patterns do not match their own source text.
    ignore = re.compile(r"#\s*(?:ty|type)\s*:\s*ignore|\bno_" + r"type_check\b")
    offenders = []
    for path in sorted(REPO.rglob("*.py")):
        if _IGNORED_DIRS & set(path.parts):
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if ignore.search(line):
                offenders.append(f"{path.relative_to(REPO)}:{number}")
    assert offenders == [], f"suppressions are not allowed: {offenders}"


def test_dependabot_only_tracks_actions():
    doc = load(REPO / ".github" / "dependabot.yml")
    ecosystems = {update["package-ecosystem"] for update in doc["updates"]}
    assert ecosystems == {"github-actions"}, (
        "app dependencies float by policy, so only the pinned actions need updates"
    )


def test_the_archived_library_stays_out_of_the_requirements():
    def package_name(entry: str) -> str:
        # PEP 503 normalizes case and -/_/. separators.
        raw = re.split(r"[<>=!~;\[ (]", entry.strip(), maxsplit=1)[0]
        return re.sub(r"[-_.]+", "-", raw).lower()

    entries = [
        line.strip() for line in
        (REPO / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    names = {package_name(entry) for entry in entries}

    for retired in ("pyrofork", "tgcrypto-pyrofork"):
        assert retired not in names, f"{retired} is retired; wzgram replaces it"

    assert "wzgram" in names, "wzgram is what the `pyrogram` imports resolve through"


def test_the_crypto_backend_is_checked_in_the_image():
    steps = workflow()["jobs"]["build"]["steps"]
    runs = [step for step in steps if "docker run" in str(step.get("run", ""))]
    assert runs, "the image is never run, so nothing proves it starts"

    # Inspect executed run values, not commented-out text.
    commands = " ".join(str(step["run"]) for step in runs)
    imports = [line for line in commands.splitlines() if "import Thunder" in line]
    assert imports, "the smoke test no longer imports the app"

    assert any("warpcrypto" in line for line in imports), \
        "the smoke test does not import warpcrypto, so nothing proves the backend shipped"
    assert not any("tgcrypto" in line for line in imports), \
        "tgcrypto is no longer a dependency; importing it would fail the gate"


def test_dev_install_requires_pyyaml_with_cp315_wheel_without_libyaml_workaround():
    reqs = (REPO / "requirements-dev.txt").read_text(encoding="utf-8")
    assert re.search(r"^pyyaml\s*>=\s*6\.0\.4\b", reqs, re.MULTILINE), (
        "requirements-dev.txt must require pyyaml>=6.0.4 so Python 3.15 uses prebuilt wheels"
    )
    for relative in ("requirements-dev.txt", "AGENTS.md", "README.md", ".github/workflows/tests.yml"):
        text = (REPO / relative).read_text(encoding="utf-8")
        assert "PYYAML_FORCE_LIBYAML" not in text, (
            f"{relative} still carries the obsolete PYYAML_FORCE_LIBYAML workaround"
        )


def test_the_image_defaults_self_update_off():
    dockerfile = (REPO / "Dockerfile").read_text(encoding="utf-8")
    active = "\n".join(
        line for line in dockerfile.splitlines()
        if not line.lstrip().startswith("#")
    )
    assert re.search(r"SELF_UPDATE_ENABLED\s*=\s*0\b", active), (
        "the image must default to skipping the updater on every start"
    )
    assert "LOG_DIR=/tmp/thunder/logs" in active
    assert "SESSION_DIR=/tmp/thunder/sessions" in active


def test_the_image_has_a_default_command_and_forwards_thunder_flags():
    dockerfile = (REPO / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r'^ENTRYPOINT\s+\[\s*"bash"\s*,\s*"/app/docker-entrypoint\.sh"\s*\]',
                     dockerfile, re.MULTILINE), (
        "the wrapper must forward Thunder flags and replacement commands"
    )
    assert re.search(r'^CMD\s+\[\s*"bash"\s*,\s*"/app/thunder\.sh"\s*\]',
                     dockerfile, re.MULTILINE), (
        "Heroku registry deployments need a non-empty default CMD"
    )


def test_smoke_step_runs_through_the_entrypoint_as_an_arbitrary_uid():
    steps = workflow()["jobs"]["build"]["steps"]
    runs = [str(step["run"]) for step in steps if "docker run" in str(step.get("run", ""))]
    assert runs, "the image is never run, so there is no smoke test to check"
    raw = "\n".join(runs)
    invocations = [
        " ".join(chunk.split())
        for chunk in re.split(r"(?=\bdocker run\b)", raw.replace("\\\n", " "))
        if chunk.lstrip().startswith("docker run")
    ]
    assert invocations, "could not locate docker run invocations"

    build = [step for step in steps
             if str(step.get("uses", "")).startswith("docker/build-push-action")]
    tags = str(build[0].get("with", {}).get("tags", "")).split()
    assert tags, "the build step declares no tag; cannot locate the trailing args"

    trailings = []
    for inv in invocations:
        assert "--user 12345:12345" in inv, (
            "Heroku ignores Dockerfile USER, so every smoke run must use another non-root UID"
        )
        assert not re.search(r"--entrypoint(?:=|\s+\S)", inv), (
            "the wrapper should execute commands itself"
        )
        trailings.append(re.split(re.escape(tags[0]), inv, maxsplit=1)[-1].strip())

    assert any(re.match(r"python[\d.]*\s+-c\b", t) for t in trailings), (
        "the replacement command must reach Python through docker-entrypoint.sh"
    )
    assert any(t.startswith("--check") for t in trailings), (
        "the smoke test should also exercise flag forwarding through docker-entrypoint.sh"
    )


def test_ruff_is_a_blocking_gate_targeting_the_shipped_python():
    _assert_no_standalone_config("ruff.toml", ".ruff.toml")
    ruff_config = _pyproject()["tool"]["ruff"]
    expected_target = f"py{''.join(PRIMARY_PYTHON.split('.')[:2])}"
    assert ruff_config.get("target-version") == expected_target, (
        f"[tool.ruff].target-version is {ruff_config.get('target-version')!r}, expected {expected_target!r}"
    )

    _assert_blocking_gate_commands(
        workflow(),
        "test",
        r"\bruff\s+check\b",
        ["python", "-m", "ruff", "check"],
        {
            "--exit-zero", "--ignore", "--select", "--extend-ignore",
            "--extend-select", "--config", "-c", "--no-cache",
            "--exclude", "--isolated", "--no-force-exclude",
        },
    )


def test_pytest_is_a_blocking_gate_with_no_filter():
    doc = workflow()
    _assert_blocking_gate_commands(
        doc,
        "test",
        r"\bpytest\b",
        ["python", "-m", "pytest"],
        {
            "-k", "--ignore", "--ignore-glob", "--deselect",
            "-x", "--exitfirst", "--maxfail", "--continue-on-collection-errors",
        },
    )
    runs = [
        str(step.get("run", "")).strip()
        for step in doc["jobs"]["test"]["steps"]
        if re.search(r"\bpytest\b", str(step.get("run", "")))
    ]
    assert all(shlex.split(run)[-2:] == ["-n", "auto"] for run in runs), (
        f"the test gate must run with `-n auto`: {runs}"
    )
    reqs = (REPO / "requirements-dev.txt").read_text(encoding="utf-8")
    entries = [line.strip() for line in reqs.splitlines()
               if line.strip() and not line.lstrip().startswith("#")]
    assert any(re.match(r"^pytest-xdist\b", entry) for entry in entries), (
        "requirements-dev.txt must install pytest-xdist for `-n auto`"
    )
    for relative in ("AGENTS.md", "README.md"):
        text = (REPO / relative).read_text(encoding="utf-8")
        assert "python -m pytest -q -n auto" in text, (
            f"{relative} must document the parallel test command"
        )

    pytest_cfg = _pyproject()["tool"]["pytest"]["ini_options"]
    assert pytest_cfg.get("testpaths") == ["tests"]
    assert pytest_cfg.get("asyncio_mode") == "auto"
    raw_addopts = pytest_cfg.get("addopts", "")
    addopts = list(raw_addopts) if isinstance(raw_addopts, list) else shlex.split(str(raw_addopts))
    assert "--strict-markers" in addopts
    assert "--strict-config" in addopts

