"""Every config problem is reported in one run.

Import-time Var/Database cases run in subprocesses because invalid config raises at import.
"""
import base64
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from Thunder.utils import config_values as cv
from Thunder.utils.public_host import resolve_public_host_source

REPO = Path(__file__).resolve().parent.parent

GOOD = {
    "API_ID": "123456",
    "API_HASH": "0123456789abcdef0123456789abcdef",
    "BOT_TOKEN": "123456:AA" + "x" * 30,
    "BIN_CHANNEL": "-1001234567890",
    "DATABASE_URL": "mongodb://localhost:27017/thunder_test",
    "OWNER_ID": "123456",
    # URL expectations use the default HAS_SSL=True.
    "HAS_SSL": "True",
}

PLATFORM_VARIABLES = {
    "KOYEB_PUBLIC_DOMAIN", "RENDER_EXTERNAL_URL", "RAILWAY_PUBLIC_DOMAIN",
    "HEROKU_APP_NAME", "FLY_APP_NAME", "WEBSITE_HOSTNAME",
    "CONFIG_FILE", "CONFIG_ENV_B64",
}
WZGRAM_VARIABLES = {
    "WZGRAM_DL_POOL_BOT", "WZGRAM_DL_WORKERS_BOT", "WZGRAM_DL_RATE_BOT",
    "WZGRAM_DL_BURST_BOT", "WZGRAM_MAX_READ_AHEAD",
}
TUNING_VARIABLES = WZGRAM_VARIABLES | {
    "MAX_CONCURRENT_STREAMS_TOTAL", "MAX_CONCURRENT_CLIENT_STARTUPS",
    "SLEEP_THRESHOLD", "OPERATION_SETUP_DEADLINE", "STREAM_IDLE_TIMEOUT", "WORKERS",
    "CHANNEL_WATCH_INTERVAL", "MAX_QUEUE_SIZE", "MAX_QUEUE_PER_USER", "BIND_ADDRESS",
}
OLD_NAMES = {"NAME", "CHANNEL", "NO_PORT", "SHORTEN_ENABLED"}
CONFIG_VARIABLES = set(GOOD) | PLATFORM_VARIABLES | TUNING_VARIABLES | OLD_NAMES | {
    line.partition("=")[0].strip()
    for line in (REPO / "config_sample.env").read_text(encoding="utf-8").splitlines()
    if line.strip() and not line.lstrip().startswith("#") and "=" in line
}


@pytest.fixture
def clean_cv_state(monkeypatch):
    monkeypatch.setattr(cv, "PROBLEMS", [])
    monkeypatch.setattr(cv, "CORRECTIONS", [])
    monkeypatch.setattr(cv, "CONFIG_SOURCE_NOTES", [])
    monkeypatch.setattr(cv, "_CONFIG_ENV_B64_SET", False)
    monkeypatch.setattr(cv, "_CONFIG_ENV_B64_LOADED", False)


def run(overrides, probe="import Thunder.vars; print('OK')", *, config_text=None,
        config_bytes=None, unreadable=False):
    env = {
        key: value for key, value in os.environ.items()
        if key not in CONFIG_VARIABLES and not key.startswith("MULTI_TOKEN")
    }
    env.update(GOOD)
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    env["PYTHONPATH"] = str(REPO)
    with tempfile.TemporaryDirectory() as cwd:
        config = Path(cwd, "config.env")
        if config_bytes is not None:
            config.write_bytes(config_bytes)
        elif config_text is not None:
            config.write_text(config_text, encoding="utf-8")
        if unreadable:
            config.chmod(0)
        try:
            return subprocess.run(
                [sys.executable, "-c", probe], cwd=cwd, env=env,
                capture_output=True, text=True, timeout=120,
            )
        finally:
            if unreadable and config.exists():
                config.chmod(0o600)


def problems(overrides):
    result = run(overrides, "import Thunder.vars")
    if result.returncode == 0:
        return ""
    combined = (result.stderr or "") + "\n" + (result.stdout or "")
    assert "ConfigError" in combined, result.stderr[-800:]
    marker = "ConfigError: "
    if marker not in result.stderr:
        return combined.strip().splitlines()[-1]
    text = result.stderr.split(marker, 1)[-1]
    return text.splitlines()[0]


def test_a_good_configuration_parses():
    result = run({})
    assert result.returncode == 0, result.stderr[-800:]
    assert "OK" in result.stdout


def test_vars_rejects_an_out_of_range_port():
    text = problems({"PORT": "70000"})
    assert "PORT" in text
    assert "65535" in text


def test_vars_enforces_the_workers_minimum():
    text = problems({"WORKERS": "0"})
    assert "WORKERS" in text
    assert "at least 1" in text


@pytest.mark.parametrize(("name", "default"), [
    ("MAX_CONCURRENT_STREAMS_TOTAL", "16"),
    ("MAX_CONCURRENT_CLIENT_STARTUPS", "4"),
])
def test_capacity_limits_have_defaults_and_accept_zero(name, default):
    probe = f"from Thunder.vars import Var; print('VALUE', Var.{name})"
    result = run({}, probe)
    assert result.returncode == 0, result.stderr[-800:]
    assert f"VALUE {default}" in result.stdout
    result = run({name: "0"}, probe)
    assert result.returncode == 0, result.stderr[-800:]
    assert "VALUE 0" in result.stdout


@pytest.mark.parametrize("name", ["MAX_CONCURRENT_STREAMS_TOTAL", "MAX_CONCURRENT_CLIENT_STARTUPS"])
def test_capacity_limits_reject_negative_values(name):
    text = problems({name: "-1"})
    assert name in text
    assert "at least 0" in text


def _multi_token_overrides(total_tokens: int) -> dict[str, str]:
    return {
        f"MULTI_TOKEN{index}": f"{1000 + index}:AA" + "x" * 30
        for index in range(1, total_tokens)
    }


@pytest.mark.parametrize(("total_tokens", "expected"), [
    (1, 16), (5, 16), (16, 16), (17, 17), (25, 25), (48, 48),
])
def test_stream_cap_default_scales_with_token_count(total_tokens, expected):
    probe = "from Thunder.vars import Var; print('VALUE', Var.MAX_CONCURRENT_STREAMS_TOTAL)"
    result = run(_multi_token_overrides(total_tokens), probe)
    assert result.returncode == 0, result.stderr[-800:]
    assert f"VALUE {expected}" in result.stdout


@pytest.mark.parametrize(("raw", "expected"), [("auto", 25), ("7", 7), ("0", 0)])
def test_stream_cap_accepts_auto_and_explicit_values(raw, expected):
    overrides = _multi_token_overrides(25)
    overrides["MAX_CONCURRENT_STREAMS_TOTAL"] = raw
    probe = "from Thunder.vars import Var; print('VALUE', Var.MAX_CONCURRENT_STREAMS_TOTAL)"
    result = run(overrides, probe)
    assert result.returncode == 0, result.stderr[-800:]
    assert f"VALUE {expected}" in result.stdout


def test_stream_cap_auto_rejects_negative_values():
    text = problems({"MAX_CONCURRENT_STREAMS_TOTAL": "-1"})
    assert "MAX_CONCURRENT_STREAMS_TOTAL" in text
    assert "at least 0" in text


@pytest.mark.parametrize("value", ["0", "-1", "abc"])
def test_read_ahead_rejects_invalid_values(value):
    text = problems({"WZGRAM_MAX_READ_AHEAD": value})
    assert "WZGRAM_MAX_READ_AHEAD" in text
    assert "positive" in text


def test_read_ahead_rejects_oversized_values():
    text = problems({"WZGRAM_MAX_READ_AHEAD": "9" * 5000})
    assert "WZGRAM_MAX_READ_AHEAD" in text
    assert "too large" in text


def test_oversized_read_ahead_falls_back_to_auto():
    result = run(
        {"WZGRAM_MAX_READ_AHEAD": "9" * 5000},
        "import os; from Thunder.utils import config_values as cv, tuning; "
        "tuning.apply_auto_read_ahead(); "
        "print('VALUE', os.environ.get('WZGRAM_MAX_READ_AHEAD')); "
        "print('PROBLEMS', cv.PROBLEMS)",
    )
    assert result.returncode == 0, result.stderr[-800:]
    assert "VALUE 64" in result.stdout
    assert "WZGRAM_MAX_READ_AHEAD is too large" in result.stdout


def test_configured_token_count_matches_client_slots(monkeypatch):
    from Thunder.utils import tuning

    for key in list(os.environ):
        if key.startswith("MULTI_TOKEN"):
            monkeypatch.delenv(key, raising=False)
    primary = "123456:AA" + "x" * 30
    monkeypatch.setenv("BOT_TOKEN", primary)
    for index in range(1, 5):
        monkeypatch.setenv(f"MULTI_TOKEN{index}", primary)
    monkeypatch.setenv("MULTI_TOKEN5", "654321:BB" + "y" * 30)
    monkeypatch.setenv("MULTI_TOKEN6", "")
    monkeypatch.setenv("MULTI_TOKENBAD", "789012:CC" + "z" * 30)
    assert tuning.configured_token_count() == 6
    assert tuning.auto_stream_cap() == 16
    assert tuning.auto_read_ahead() == 96
    assert tuning.auto_stream_cap(25) == 25
    assert tuning.auto_read_ahead(25) == 400


def test_explicit_read_ahead_is_not_overwritten_by_previous_auto(monkeypatch):
    from Thunder.utils import tuning

    monkeypatch.setattr(tuning, "_AUTO_READ_AHEAD", None)
    for key in list(os.environ):
        if key.startswith("MULTI_TOKEN"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("WZGRAM_MAX_READ_AHEAD", raising=False)
    monkeypatch.setenv("BOT_TOKEN", "123456:AA" + "x" * 30)
    tuning.apply_auto_read_ahead()
    assert os.environ["WZGRAM_MAX_READ_AHEAD"] == "64"
    monkeypatch.setenv("WZGRAM_MAX_READ_AHEAD", "128")
    for index in range(1, 6):
        monkeypatch.setenv(
            f"MULTI_TOKEN{index}", f"{1000 + index}:BB" + "y" * 30)
    tuning.apply_auto_read_ahead()
    assert os.environ["WZGRAM_MAX_READ_AHEAD"] == "128"
    tuning.apply_auto_read_ahead()
    assert os.environ["WZGRAM_MAX_READ_AHEAD"] == "128"


def test_auto_read_ahead_recomputes_after_token_count_change(monkeypatch):
    from Thunder.utils import tuning

    monkeypatch.setattr(tuning, "_AUTO_READ_AHEAD", None)
    for key in list(os.environ):
        if key.startswith("MULTI_TOKEN"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("WZGRAM_MAX_READ_AHEAD", raising=False)
    monkeypatch.setenv("BOT_TOKEN", "123456:AA" + "x" * 30)
    tuning.apply_auto_read_ahead()
    assert os.environ["WZGRAM_MAX_READ_AHEAD"] == "64"
    for index in range(1, 6):
        monkeypatch.setenv(
            f"MULTI_TOKEN{index}", f"{1000 + index}:BB" + "y" * 30)
    tuning.apply_auto_read_ahead()
    assert os.environ["WZGRAM_MAX_READ_AHEAD"] == "96"


def test_load_config_env_recomputes_auto_read_ahead_after_token_change():
    probe = (
        "import os\n"
        "from Thunder.utils import config_values as cv\n"
        "assert os.environ['WZGRAM_MAX_READ_AHEAD'] == '64'\n"
        "for i in range(1, 6):\n"
        "    os.environ[f'MULTI_TOKEN{i}'] = f'{1000 + i}:BB' + 'y' * 30\n"
        "cv.load_config_env()\n"
        "print('VALUE', os.environ['WZGRAM_MAX_READ_AHEAD'])\n"
    )
    result = run({"WZGRAM_MAX_READ_AHEAD": None}, probe)
    assert result.returncode == 0, result.stderr[-800:]
    assert "VALUE 96" in result.stdout


@pytest.mark.parametrize(("total_tokens", "expected"), [
    (1, 64), (4, 64), (5, 80), (10, 160), (25, 400), (48, 768),
])
def test_read_ahead_default_scales_with_token_count(tmp_path, total_tokens, expected):
    overrides = {
        "WZGRAM_MAX_READ_AHEAD": None,
        "LOG_DIR": str(tmp_path / "logs"),
        "SESSION_DIR": str(tmp_path / "sessions"),
        **_multi_token_overrides(total_tokens),
    }
    probe = (
        "import Thunder.bot; "
        "from pyrogram.client import Client; "
        "print('VALUE', Client.MAX_READ_AHEAD_CHUNKS); "
        "from Thunder.utils import logger as thunder_logger; "
        "thunder_logger.listener.stop(); "
        "getattr(thunder_logger.file_handler, 'close', lambda: None)()"
    )
    result = run(overrides, probe)
    assert result.returncode == 0, result.stderr[-800:]
    assert f"VALUE {expected}" in result.stdout


@pytest.mark.parametrize("module", ["Thunder.bot", "Thunder.__main__"])
def test_read_ahead_accepts_auto_keyword(tmp_path, module):
    overrides = {
        "WZGRAM_MAX_READ_AHEAD": "auto",
        "LOG_DIR": str(tmp_path / "logs"),
        "SESSION_DIR": str(tmp_path / "sessions"),
        **_multi_token_overrides(5),
    }
    probe = (
        "import importlib; "
        f"importlib.import_module({module!r}); "
        "from pyrogram.client import Client; "
        "print('VALUE', Client.MAX_READ_AHEAD_CHUNKS); "
        "from Thunder.utils import logger as thunder_logger; "
        "thunder_logger.listener.stop(); "
        "getattr(thunder_logger.file_handler, 'close', lambda: None)()"
    )
    result = run(overrides, probe)
    assert result.returncode == 0, result.stderr[-800:]
    assert "VALUE 80" in result.stdout


def test_direct_module_import_normalizes_read_ahead_before_wzgram(tmp_path):
    overrides = {
        "WZGRAM_MAX_READ_AHEAD": "auto",
        "LOG_DIR": str(tmp_path / "logs"),
        "SESSION_DIR": str(tmp_path / "sessions"),
        **_multi_token_overrides(5),
    }
    probe = (
        "from Thunder.utils.custom_dl import ByteStreamer; "
        "from pyrogram.client import Client; "
        "print('VALUE', Client.MAX_READ_AHEAD_CHUNKS); "
        "from Thunder.utils import logger as thunder_logger; "
        "thunder_logger.listener.stop(); "
        "getattr(thunder_logger.file_handler, 'close', lambda: None)()"
    )
    result = run(overrides, probe)
    assert result.returncode == 0, result.stderr[-800:]
    assert "VALUE 80" in result.stdout


def test_auto_tuning_sees_tokens_from_config_file(tmp_path):
    config_text = "".join(
        f"MULTI_TOKEN{index}=1000{index}:AA" + "x" * 30 + "\n"
        for index in range(1, 6)
    )
    overrides = {
        "WZGRAM_MAX_READ_AHEAD": None,
        "LOG_DIR": str(tmp_path / "logs"),
        "SESSION_DIR": str(tmp_path / "sessions"),
    }
    probe = (
        "import Thunder.bot; "
        "from pyrogram.client import Client; "
        "from Thunder.vars import Var; "
        "print('RA', Client.MAX_READ_AHEAD_CHUNKS); "
        "print('CAP', Var.MAX_CONCURRENT_STREAMS_TOTAL); "
        "from Thunder.utils import logger as thunder_logger; "
        "thunder_logger.listener.stop(); "
        "getattr(thunder_logger.file_handler, 'close', lambda: None)()"
    )
    result = run(overrides, probe, config_text=config_text)
    assert result.returncode == 0, result.stderr[-800:]
    assert "RA 96" in result.stdout
    assert "CAP 16" in result.stdout


def test_vars_rejects_a_non_channel_bin_channel():
    text = problems({"BIN_CHANNEL": "0"})
    assert "BIN_CHANNEL" in text
    assert "channel id" in text


def test_process_environment_wins_over_config_file():
    probe = "from Thunder.vars import Var; print('API_ID', Var.API_ID)"
    result = run({"API_ID": "123456"}, probe, config_text="API_ID=999999\n")
    assert result.returncode == 0, result.stderr[-800:]
    assert "API_ID 123456" in result.stdout


def test_invalid_config_encoding_does_not_break_environment_only_startup():
    result = run({}, config_bytes=b"API_ID=\xff\n")
    assert result.returncode == 0, result.stderr[-800:]
    assert "OK" in result.stdout
    assert "Ignoring config.env" in result.stderr


@pytest.mark.skipif(os.name == "nt", reason="chmod does not make files unreadable on Windows")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores chmod 0")
def test_unreadable_config_file_does_not_break_environment_only_startup():
    result = run({}, config_text="API_ID=999999\n", unreadable=True)
    assert result.returncode == 0, result.stderr[-800:]
    assert "OK" in result.stdout
    assert "Ignoring config.env" in result.stderr


def test_str_env_empty_quotes_falls_back_to_default(clean_cv_state, monkeypatch):
    monkeypatch.setenv("DATABASE_NAME", '""')
    assert cv.str_env("DATABASE_NAME", "ThunderF2L") == "ThunderF2L"
    assert cv.CORRECTIONS == []


def test_bot_token_env_unwraps_quotes_and_drops_comments(clean_cv_state, monkeypatch):
    bare = "123456:AA" + "x" * 30
    monkeypatch.setenv("BOT_TOKEN", f'"{bare}" # worker bot')
    assert cv.str_token_env("BOT_TOKEN") == bare
    assert cv.CORRECTIONS == ["BOT_TOKEN"]


def test_bot_token_env_quoted_only_records_correction(clean_cv_state, monkeypatch):
    bare = "123456:AA" + "x" * 30
    monkeypatch.setenv("BOT_TOKEN", f'"{bare}"')
    assert cv.str_token_env("BOT_TOKEN") == bare
    assert cv.CORRECTIONS == ["BOT_TOKEN"]


def test_bot_token_env_cannot_take_a_token_from_a_comment(clean_cv_state, monkeypatch):
    other = "654321:BB" + "y" * 30
    monkeypatch.setenv("BOT_TOKEN", f"123:abc # note {other}")
    assert cv.str_token_env("BOT_TOKEN") == "123:abc"
    assert "BOT_TOKEN" in cv.CORRECTIONS


def test_bot_token_quoted_comment_is_stripped(clean_cv_state, monkeypatch):
    bare = "123456:AA" + "x" * 30
    monkeypatch.setenv("BOT_TOKEN", f'"{bare} # note"')
    assert cv.str_token_env("BOT_TOKEN") == bare
    assert "BOT_TOKEN" in cv.CORRECTIONS


def test_bot_token_trailing_non_comment_text_is_stripped(clean_cv_state, monkeypatch):
    bare = "123456:AA" + "x" * 30
    for raw in (
        f"{bare} extra junk",
        f'"{bare} Use this token"',
        f'"{bare}" extra junk',
        f'"{bare}" extra "more"',
        f'"{bare}"#note',
        f'"{bare} # "worker""',
        f'"{bare} # "worker" note"',
        f'"{bare} # "worker""#outer',
        f'"{bare}#inner"#outer',
        f'"{bare}#inner" extra junk',
    ):
        cv.CORRECTIONS.clear()
        monkeypatch.setenv("BOT_TOKEN", raw)
        assert cv.str_token_env("BOT_TOKEN") == bare, raw
        assert cv.CORRECTIONS == ["BOT_TOKEN"], raw


@pytest.mark.parametrize(
    ("raw_value", "expected_value", "expected_correction"),
    [
        ("123456:AA" + "x" * 30 + "$bad", "123456:AA" + "x" * 30 + "$bad", []),
        ("123456:AA" + "x" * 30 + '"', "123456:AA" + "x" * 30 + '"', []),
        ('"' + "123456:AA" + "x" * 30 + '$bad" extra junk', '"' + "123456:AA" + "x" * 30 + '$bad" extra junk', []),
        ('"' + "123456:AA" + "x" * 30 + '"$bad', '"' + "123456:AA" + "x" * 30 + '"$bad', []),
        (
            '"' + "123456:AA" + "x" * 30 + '$bad#inner"#outer',
            "123456:AA" + "x" * 30 + "$bad",
            ["BOT_TOKEN"],
        ),
        (
            '"' + "123456:AA" + "x" * 30 + '$bad#inner" extra junk',
            '"' + "123456:AA" + "x" * 30 + '$bad" extra junk',
            ["BOT_TOKEN"],
        ),
        ('"' + "123456:AA" + "x" * 30 + ' # "worker" note', '"' + "123456:AA" + "x" * 30, ["BOT_TOKEN"]),
    ],
    ids=[
        "mid-token-symbol",
        "unmatched-trailing-quote",
        "quoted-symbol-with-extra",
        "attached-after-quote",
        "attached-symbol-with-inner-and-outer-comment",
        "attached-symbol-with-inner-comment-and-extra",
        "unclosed-quote-with-quoted-comment",
    ],
)
def test_bot_token_with_attached_invalid_chars_is_not_truncated(
    clean_cv_state, monkeypatch, raw_value, expected_value, expected_correction
):
    monkeypatch.setenv("BOT_TOKEN", raw_value)
    assert cv.str_token_env("BOT_TOKEN") == expected_value
    assert cv.CORRECTIONS == expected_correction


def test_bot_token_quotes_with_quoted_comment_do_not_leave_stray_quote(clean_cv_state, monkeypatch):
    for empty_raw in ('"" # "todo"', '""#todo'):
        cv.CORRECTIONS.clear()
        monkeypatch.setenv("BOT_TOKEN", empty_raw)
        assert cv.str_token_env("BOT_TOKEN") == "", empty_raw
        assert cv.CORRECTIONS == ["BOT_TOKEN"], empty_raw

    cv.CORRECTIONS.clear()
    monkeypatch.setenv("BOT_TOKEN", '"123:abc" # "q"')
    assert cv.str_token_env("BOT_TOKEN") == "123:abc"
    assert cv.CORRECTIONS == ["BOT_TOKEN"]


def test_clean_bot_token_does_not_mutate_default():
    assert cv.clean_bot_token('""', "fallback # note") == ("fallback # note", False)


def test_whitespace_only_bot_token_matches_str_env(clean_cv_state, monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "   ")
    assert cv.str_token_env("BOT_TOKEN") == ""
    assert cv.CORRECTIONS == []


def test_only_matching_quotes_are_stripped(clean_cv_state):
    assert cv.parse_bool_env(' " true " ', False) == (True, True)
    assert cv.clean_env_str("'foo'", "fallback") == ("foo", True)
    assert cv.clean_env_str('"foo\'', "fallback") == ('"foo\'', False)


def test_int_set_env_parses_and_records_problems(clean_cv_state, monkeypatch):
    monkeypatch.setenv("BANNED_CHANNELS", "-1001, -1002;bad -1003")
    parsed = cv.int_set_env("BANNED_CHANNELS")
    assert parsed == {-1001, -1002, -1003}
    assert any("bad" in p for p in cv.PROBLEMS)
    assert any("BANNED_CHANNELS" in c for c in cv.CORRECTIONS)


def test_parent_platform_variables_do_not_change_invalid_fqdn_results(monkeypatch):
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://real.onrender.com")
    text = problems({"FQDN": "::1"})
    assert "FQDN" in text


def test_an_extremely_large_integer_is_aggregated_with_other_problems():
    text = problems({"API_ID": "9" * 5000, "API_HASH": ""})
    assert "API_ID is too large to parse as a whole number" in text
    assert "9" * 100 not in text
    assert "API_HASH" in text


def test_every_problem_is_reported_in_one_run():
    text = problems({
        "API_ID": "abc",
        "API_HASH": "",
        "BOT_TOKEN": "",
        "BIN_CHANNEL": "not-an-id",
        "DATABASE_URL": "",
    })
    for expected in ("API_ID", "API_HASH", "BOT_TOKEN", "BIN_CHANNEL", "DATABASE_URL"):
        assert expected in text, f"{expected} was not reported: {text}"
    assert text.count(";") >= 4, text


@pytest.mark.parametrize(("name", "raw", "kwargs", "expected_msg"), [
    ("API_ID", "abc", {"required": True, "minimum": 1}, "API_ID must be a whole number"),
    ("PORT", "8080 # port", {"minimum": 1, "maximum": 65535}, "PORT must be a whole number"),
    ("WORKERS", "0", {"minimum": 1}, "WORKERS must be at least 1"),
    ("SLEEP_THRESHOLD", "-1", {"minimum": 0}, "SLEEP_THRESHOLD must be at least 0"),
    ("PING_INTERVAL", "0", {"minimum": 1}, "PING_INTERVAL must be at least 1"),
    ("PORT", "70000", {"minimum": 1, "maximum": 65535}, "PORT must be at most 65535"),
    ("BIN_CHANNEL", "123456", {"required": True, "maximum": -1,
                                "expectation": "must be a channel id such as -1001234567890"},
     "BIN_CHANNEL must be a channel id"),
    ("MAX_BATCH_FILES", "0", {"minimum": 1}, "MAX_BATCH_FILES must be at least 1"),
    ("TOKEN_TTL_HOURS", "0", {"minimum": 1}, "TOKEN_TTL_HOURS must be at least 1"),
])
def test_malformed_values_name_their_variable(clean_cv_state, monkeypatch, name, raw, kwargs, expected_msg):
    monkeypatch.setenv(name, raw)
    cv.int_env(name, 1, **kwargs)
    assert any(expected_msg in problem for problem in cv.PROBLEMS), cv.PROBLEMS


@pytest.mark.parametrize("uri", [
    "http://host",
    "mongodb://localhost:bad",
    "mongodb://[::1",
    "mongodb://user:pass@",
    "mongodb://",
])
def test_constructor_time_database_uri_errors_use_the_config_report(uri):
    result = run({"DATABASE_URL": uri}, "import Thunder.utils.database")
    assert result.returncode != 0
    assert "ConfigError: DATABASE_URL is malformed" in result.stderr, result.stderr[-800:]


def test_database_uri_errors_are_aggregated_with_other_parse_errors():
    text = problems({"FQDN": "example.com/base", "DATABASE_URL": "http://host"})
    assert "FQDN" in text
    assert "DATABASE_URL is malformed" in text


def test_unacknowledged_database_write_concern_is_rejected():
    uri = "mongodb://localhost:27017/thunder_test?w=0"
    problem = cv.mongo_uri_problem(uri)
    assert problem is not None
    assert "w=0" in problem
    assert "acknowledged" in problem

    text = problems({"DATABASE_URL": uri})
    assert "DATABASE_URL uses unacknowledged write concern (w=0)" in text


def test_an_unusable_force_channel_only_turns_the_feature_off():
    probe = (
        "import Thunder.vars as v;"
        "print('PROBLEM', bool(v.Var.FORCE_CHANNEL_PROBLEM));"
        "print('OFF', v.Var.FORCE_CHANNEL_ID is None)"
    )
    result = run({"FORCE_CHANNEL_ID": "@mychannel"}, probe)
    assert result.returncode == 0, "startup must not abort: " + result.stderr[-600:]
    assert "PROBLEM True" in result.stdout
    assert "OFF True" in result.stdout


@pytest.mark.parametrize("value", ["0", "5", "-0"])
def test_a_positive_or_zero_force_channel_id_is_flagged(value):
    probe = (
        "import Thunder.vars as v;"
        "print('PROBLEM', bool(v.Var.FORCE_CHANNEL_PROBLEM));"
        "print('OFF', v.Var.FORCE_CHANNEL_ID is None)"
    )
    result = run({"FORCE_CHANNEL_ID": value}, probe)
    assert result.returncode == 0, "the feature must stay optional: " + result.stderr[-600:]
    assert "PROBLEM True" in result.stdout, value
    assert "OFF True" in result.stdout


def test_a_valid_negative_force_channel_id_is_kept():
    probe = (
        "import Thunder.vars as v;"
        "print('PROBLEM', bool(v.Var.FORCE_CHANNEL_PROBLEM));"
        "print('ID', v.Var.FORCE_CHANNEL_ID)"
    )
    result = run({"FORCE_CHANNEL_ID": "-100123456789"}, probe)
    assert result.returncode == 0, result.stderr[-600:]
    assert "PROBLEM False" in result.stdout
    assert "ID -100123456789" in result.stdout


def test_a_bool_that_is_not_recognised_is_an_error_not_a_silent_false(clean_cv_state, monkeypatch):
    monkeypatch.setenv("HAS_SSL", "sometimes")
    assert cv.bool_env("HAS_SSL", True) is True
    assert any("HAS_SSL must be True or False" in p for p in cv.PROBLEMS)


def test_platform_hosts_are_normalised_like_any_other_value():
    cases = {
        ("RENDER_EXTERNAL_URL", "https://my-service.onrender.com"): "my-service.onrender.com",
        ("KOYEB_PUBLIC_DOMAIN", "my-app.herokuapp.com"): "my-app.herokuapp.com",
        ("RAILWAY_PUBLIC_DOMAIN", "https://my-app.up.railway.app/"): "my-app.up.railway.app",
        ("WEBSITE_HOSTNAME", "my-app.azurewebsites.net"): "my-app.azurewebsites.net",
        ("FLY_APP_NAME", "thunder-app"): "thunder-app.fly.dev",
        ("HEROKU_APP_NAME", "thunder"): "thunder.herokuapp.com",
    }
    for (variable, supplied), expected in cases.items():
        resolved = resolve_public_host_source("", None, "0.0.0.0", {variable: supplied})[0]
        assert resolved == expected, f"{variable}={supplied} -> {resolved}"
        assert "://" not in resolved, "a scheme must never reach the URL builder"


def test_a_configured_fqdn_beats_the_platform_value():
    resolved = resolve_public_host_source(
        "bot.example.com", None, "0.0.0.0", {"KOYEB_PUBLIC_DOMAIN": "other.koyeb.app"}
    )[0]
    assert resolved == "bot.example.com"


def test_a_port_in_fqdn_is_used_not_dropped():
    probe = "from Thunder.vars import Var; print('URL', Var.URL)"
    for overrides, expected in [
        ({"FQDN": "example.com:8443", "HIDE_PORT": "True"}, "https://example.com:8443/"),
        ({"FQDN": "example.com:8443", "HIDE_PORT": "False", "PORT": "8080"},
         "https://example.com:8443/"),
        ({"FQDN": "example.com", "HIDE_PORT": "False", "PORT": "8080"},
         "https://example.com:8080/"),
        ({"FQDN": "example.com", "HIDE_PORT": "True"}, "https://example.com/"),
    ]:
        result = run(overrides, probe)
        assert result.returncode == 0, result.stderr[-400:]
        assert f"URL {expected}" in result.stdout, f"{overrides} -> {result.stdout!r}"


@pytest.mark.parametrize("value", [
    "example.com:abc",
    "example.com:",
    "a:b:c",
    "example.com:8080:90",
    "::1",
    "example.com/base",
    "https://example.com/base",
    "user@example.com",
    "/",
    "https://",
    "[::1",
    "[::1]abc",
    "[::1]:abc",
    "[not-ipv6]",
    "example.com:²",
    "example.com:" + "9" * 5000,
    "example%zz.com",
    'exam"ple.com',
    "bad..example.com",
    "-bad.example.com",
    "bad-.example.com",
])
def test_an_fqdn_with_a_non_numeric_port_is_a_problem(value):
    host, port, _notes = cv.normalise_host(value)
    bad = not host or not cv.is_valid_host(host)
    assert bad, f"FQDN {value!r} unexpectedly parsed as ({host!r}, {port!r})"


def test_a_bind_address_fqdn_yields_to_the_platform_host():
    probe = "from Thunder.vars import Var; print('URL', Var.URL)"
    result = run({"FQDN": "::1", "RENDER_EXTERNAL_URL": "https://real.onrender.com",
                  "HIDE_PORT": "True"}, probe)
    assert result.returncode == 0, result.stderr[-400:]
    assert "URL https://real.onrender.com/" in result.stdout


@pytest.mark.parametrize("value", [
    "example.com:8080",
    "[::1]",
    "[::1]:8080",
    "example.com.",
    "bücher.de",
])
def test_an_fqdn_with_a_numeric_port_or_brackets_still_parses(value):
    host, _port, _notes = cv.normalise_host(value)
    assert host
    assert cv.is_valid_host(host)


def test_bracketed_ipv6_port_is_not_joined_to_the_bind_port():
    probe = "from Thunder.vars import Var; print('URL', Var.URL)"
    result = run({"FQDN": "[2001:db8::1]:8443", "HIDE_PORT": "False", "PORT": "8080"}, probe)
    assert result.returncode == 0, result.stderr[-400:]
    assert "URL https://[2001:db8::1]:8443/" in result.stdout


def test_a_discarded_bind_fqdn_does_not_leak_its_port_to_the_platform_host():
    probe = "from Thunder.vars import Var; print('URL', Var.URL)"
    result = run({
        "FQDN": "0.0.0.0:8080",
        "RENDER_EXTERNAL_URL": "https://real.onrender.com",
        "HIDE_PORT": "True",
    }, probe)
    assert result.returncode == 0, result.stderr[-400:]
    assert "URL https://real.onrender.com/" in result.stdout


def test_a_platform_url_keeps_its_explicit_public_port():
    probe = "from Thunder.vars import Var; print('URL', Var.URL)"
    result = run({
        "FQDN": "",
        "RENDER_EXTERNAL_URL": "https://real.onrender.com:8443",
        "HIDE_PORT": "True",
    }, probe)
    assert result.returncode == 0, result.stderr[-400:]
    assert "URL https://real.onrender.com:8443/" in result.stdout


@pytest.mark.parametrize("platform_url", [
    "https://real.onrender.com/base",
    "https://::1",
    "https://::",
])
def test_an_invalid_platform_url_is_rejected(platform_url):
    text = problems({
        "FQDN": "",
        "RENDER_EXTERNAL_URL": platform_url,
    })
    assert "RENDER_EXTERNAL_URL" in text
    assert "FQDN" not in text


def test_an_invalid_platform_url_names_the_platform_not_the_bind_fqdn():
    text = problems({
        "FQDN": "0.0.0.0",
        "RENDER_EXTERNAL_URL": "https://real.onrender.com/base",
    })
    assert "RENDER_EXTERNAL_URL" in text
    assert "FQDN '0.0.0.0'" not in text


def test_an_empty_platform_url_falls_back_to_the_bind_address():
    probe = "from Thunder.vars import Var; print('URL', Var.URL)"
    result = run({
        "FQDN": "",
        "RENDER_EXTERNAL_URL": "https://",
        "BIND_ADDRESS": "0.0.0.0",
        "HIDE_PORT": "True",
    }, probe)
    assert result.returncode == 0, result.stderr[-400:]
    assert "URL https://0.0.0.0/" in result.stdout


def test_the_placeholder_config_still_imports():
    """Load the sample with valid required overrides; check its remaining values."""
    sample = (REPO / "config_sample.env").read_text(encoding="utf-8")
    overrides = {}
    for line in sample.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        overrides[key.strip()] = value.strip()
    overrides.update({"API_ID": "123456", "API_HASH": "0" * 32,
                      "BOT_TOKEN": "1:AA" + "x" * 30,
                      "BIN_CHANNEL": "-1001234567890",
                      "DATABASE_URL": "mongodb://localhost:27017/t"})
    result = run(overrides)
    assert result.returncode == 0, result.stderr[-1200:]


@pytest.mark.parametrize(("overrides", "expected"), [
    ({"NAME": "old", "CHANNEL": "True", "NO_PORT": "False", "SHORTEN_ENABLED": "True"},
     "old True False True"),
    ({"NAME": "old", "DATABASE_NAME": "new", "CHANNEL": "True", "CHANNEL_LINKS": "False",
      "NO_PORT": "False", "HIDE_PORT": "True", "SHORTEN_ENABLED": "True", "SHORTEN_TOKEN_LINKS": "False"},
     "new False True False"),
    ({"NAME": "old", "DATABASE_NAME": '""'}, "old False True False"),
    ({}, "ThunderF2L False True False"),
])
def test_old_setting_names_work_until_the_new_ones_are_set(overrides, expected):
    result = run(overrides, "from Thunder.vars import Var as V; "
                 "print(V.DATABASE_NAME, V.CHANNEL_LINKS, V.HIDE_PORT, V.SHORTEN_TOKEN_LINKS)")
    assert result.returncode == 0, result.stderr[-400:]
    assert expected in result.stdout


def test_a_bad_value_is_reported_under_the_name_in_use():
    result = run({"NO_PORT": "maybe"})
    assert result.returncode != 0
    assert "NO_PORT must be True or False" in result.stderr


def test_the_sample_env_values_are_verbatim_safe():
    """Deploy tools copy sample values verbatim; keep them bare, comment-free."""
    sample = (REPO / "config_sample.env").read_text(encoding="utf-8")
    for raw_line in sample.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        assert "=" in line, raw_line
        value = raw_line.partition("=")[2]
        assert value == value.strip(), raw_line
        assert '"' not in value, raw_line
        assert "'" not in value, raw_line
        assert "#" not in value, raw_line


def test_sample_env_omits_advanced_tuning_vars():
    sample = (REPO / "config_sample.env").read_text(encoding="utf-8")
    for name in TUNING_VARIABLES:
        assert name not in sample, name


def test_config_sources_warn_once_across_imports(tmp_path):
    overrides = {
        "CONFIG_ENV_B64": "!!!not-base64!!!",
        "LOG_DIR": str(tmp_path / "logs"),
        "SESSION_DIR": str(tmp_path / "sessions"),
        "WZGRAM_MAX_READ_AHEAD": None,
    }
    probe = (
        "import importlib; "
        "importlib.import_module('Thunder.__main__'); "
        "from Thunder.utils import logger as thunder_logger; "
        "thunder_logger.listener.stop(); "
        "getattr(thunder_logger.file_handler, 'close', lambda: None)()"
    )
    result = run(overrides, probe)
    assert result.returncode == 0, result.stderr[-800:]
    assert result.stderr.count("Ignoring CONFIG_ENV_B64") == 1


@pytest.mark.parametrize("module", ["Thunder.bot", "Thunder.__main__"])
@pytest.mark.parametrize("source", ["config.env", "CONFIG_ENV_B64"])
def test_config_sources_load_before_wzgram_import(tmp_path, module, source):
    value = 17
    overrides = {
        "WZGRAM_MAX_READ_AHEAD": None,
        "LOG_DIR": str(tmp_path / "logs"),
        "SESSION_DIR": str(tmp_path / "sessions"),
    }
    config_text = None
    if source == "config.env":
        config_text = f"WZGRAM_MAX_READ_AHEAD={value}\n"
    else:
        encoded = base64.b64encode(f"WZGRAM_MAX_READ_AHEAD={value}\n".encode()).decode("ascii")
        overrides["CONFIG_ENV_B64"] = encoded
    probe = (
        "import importlib; "
        f"importlib.import_module({module!r}); "
        "from pyrogram.client import Client; "
        "print('VALUE', Client.MAX_READ_AHEAD_CHUNKS); "
        "from Thunder.utils import logger as thunder_logger; "
        "thunder_logger.listener.stop(); "
        "getattr(thunder_logger.file_handler, 'close', lambda: None)()"
    )
    result = run(overrides, probe, config_text=config_text)
    assert result.returncode == 0, result.stderr[-800:]
    assert f"VALUE {value}" in result.stdout


@pytest.mark.parametrize("source", ["config.env", "CONFIG_ENV_B64"])
def test_bench_capacity_loads_config_before_wzgram_import(tmp_path, source):
    value = 19
    overrides = {
        "WZGRAM_MAX_READ_AHEAD": None,
        "LOG_DIR": str(tmp_path / "logs"),
        "SESSION_DIR": str(tmp_path / "sessions"),
    }
    config_text = None
    if source == "config.env":
        config_text = f"WZGRAM_MAX_READ_AHEAD={value}\n"
    else:
        encoded = base64.b64encode(f"WZGRAM_MAX_READ_AHEAD={value}\n".encode()).decode("ascii")
        overrides["CONFIG_ENV_B64"] = encoded
    probe = (
        "import asyncio; "
        "from bench import capacity; "
        "loop = capacity._new_loop(); "
        "asyncio.set_event_loop(loop); "
        "rt = capacity._load_runtime(); "
        "from pyrogram.client import Client; "
        "print('VALUE', Client.MAX_READ_AHEAD_CHUNKS); "
        "loop.run_until_complete(rt.db.close()); "
        "loop.run_until_complete(loop.shutdown_asyncgens()); "
        "loop.close(); "
        "asyncio.set_event_loop(None); "
        "from Thunder.utils import logger as thunder_logger; "
        "thunder_logger.listener.stop(); "
        "getattr(thunder_logger.file_handler, 'close', lambda: None)()"
    )
    result = run(overrides, probe, config_text=config_text)
    assert result.returncode == 0, result.stderr[-800:]
    assert f"VALUE {value}" in result.stdout


def test_config_env_b64_loads_config_with_direct_env_precedence():
    raw_cfg = (
        "\ufeff"
        "API_ID=123456 # from b64\n"
        "API_HASH=0123456789abcdef0123456789abcdef\n"
        "BOT_TOKEN=123456:AA" + "x" * 30 + "\n"
        "BIN_CHANNEL=-1001234567890\n"
        "DATABASE_URL=mongodb+srv://u:p&q@cluster.example.com/db\n"
        "OWNER_ID=222222\n"
        "PORT=8080 # default in sample\n"
    )
    encoded = base64.b64encode(raw_cfg.encode("utf-8")).decode("ascii")
    wrapped = "\n".join(encoded[i:i + 40] for i in range(0, len(encoded), 40))
    probe = (
        "from Thunder.vars import Var; "
        "print('PORT', Var.PORT); "
        "print('OWNER_ID', Var.OWNER_ID); "
        "print('DB', Var.DATABASE_URL)"
    )
    result = run(
        {
            "API_ID": None,
            "API_HASH": None,
            "BOT_TOKEN": None,
            "BIN_CHANNEL": None,
            "DATABASE_URL": None,
            "OWNER_ID": "999999",
            "PORT": "43210",
            "CONFIG_ENV_B64": wrapped,
        },
        probe,
        config_text="OWNER_ID=111111\n",
    )
    assert result.returncode == 0, result.stderr[-800:]
    assert "PORT 43210" in result.stdout
    assert "OWNER_ID 999999" in result.stdout
    assert "DB mongodb+srv://u:p&q@cluster.example.com/db" in result.stdout


def test_bom_in_config_file_does_not_hide_the_first_key(tmp_path, monkeypatch):
    config = tmp_path / "config.env"
    config.write_text("\ufeffAPI_ID=424242\n", encoding="utf-8")
    monkeypatch.setenv("CONFIG_FILE", str(config))
    monkeypatch.delenv("API_ID", raising=False)
    try:
        cv.load_config_env()
        assert os.getenv("API_ID") == "424242"
    finally:
        os.environ.pop("API_ID", None)


def test_config_file_supplied_by_b64_is_loaded(tmp_path):
    config = tmp_path / "from-b64.env"
    config.write_text("FROM_B64_FILE=888888\n", encoding="utf-8")
    encoded = base64.b64encode(
        f'CONFIG_FILE="{config.as_posix()}"\n'.encode()
    ).decode("ascii")
    probe = (
        "from Thunder.utils.config_values import load_config_env; "
        "import os; load_config_env(); print('VALUE', os.getenv('FROM_B64_FILE'))"
    )
    result = run({"CONFIG_ENV_B64": encoded}, probe)
    assert result.returncode == 0, result.stderr[-800:]
    assert "VALUE 888888" in result.stdout


def test_config_env_b64_beats_config_file():
    encoded = base64.b64encode(b"OWNER_ID=777777\n").decode("ascii").rstrip("=")
    probe = "from Thunder.vars import Var; print('OWNER_ID', Var.OWNER_ID)"
    result = run(
        {"OWNER_ID": None, "CONFIG_ENV_B64": encoded},
        probe,
        config_text="OWNER_ID=111111\n",
    )
    assert result.returncode == 0, result.stderr[-800:]
    assert "OWNER_ID 777777" in result.stdout


@pytest.mark.parametrize("bad_b64", ["!!!not-base64!!!", "A==="])
def test_invalid_config_env_b64_warns_without_breaking_startup(bad_b64):
    result = run({"CONFIG_ENV_B64": bad_b64})
    assert result.returncode == 0, result.stderr[-800:]
    assert "OK" in result.stdout
    assert "Ignoring CONFIG_ENV_B64" in result.stderr


def test_custom_config_file_env_override_loads_and_reports_errors(tmp_path):
    custom = tmp_path / "custom.env"
    custom.write_text("OWNER_ID=555555\n", encoding="utf-8")
    probe = "from Thunder.vars import Var; print('OWNER_ID', Var.OWNER_ID)"
    result = run(
        {"OWNER_ID": None, "CONFIG_FILE": str(custom)},
        probe,
        config_text="OWNER_ID=111111\n",
    )
    assert result.returncode == 0, result.stderr[-800:]
    assert "OWNER_ID 555555" in result.stdout


def test_resolve_config_file_checks_secret_path_when_local_absent(tmp_path, monkeypatch):
    secret = tmp_path / "secret.env"
    secret.write_text("API_ID=1\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CONFIG_FILE", raising=False)
    monkeypatch.setattr(cv, "_SECRET_CONFIG_FILE", str(secret))
    if os.name == "nt":
        assert cv.resolve_config_file() == "config.env"
    else:
        assert cv.resolve_config_file() == str(secret)
        (tmp_path / "config.env").write_text("API_ID=2\n", encoding="utf-8")
        assert cv.resolve_config_file() == "config.env"


def test_malformed_b64_and_missing_file_are_both_reported(tmp_path, monkeypatch):
    missing = tmp_path / "missing.env"
    monkeypatch.setenv("CONFIG_ENV_B64", "!!!not-base64!!!")
    monkeypatch.setenv("CONFIG_FILE", str(missing))
    cv.load_config_env()
    rendered = cv.render_config_error(cv.ConfigError(["API_ID is not set"]), False, str(missing))
    assert "CONFIG_ENV_B64: set but could not be decoded; ignored" in rendered
    assert "could not be decoded" in rendered
    assert "missing.env: NOT FOUND" in rendered
    assert "Looked in:" in rendered
    assert str(missing) in rendered


def test_render_config_error_reports_actual_b64_and_file_state(tmp_path, monkeypatch):
    err = cv.ConfigError(["API_ID is not set"])
    missing = tmp_path / "config.env"
    monkeypatch.setenv("CONFIG_FILE", str(missing))

    previous_api_id = os.environ.get("API_ID")
    monkeypatch.setenv("CONFIG_ENV_B64", "QVBJX0lEPTEK")
    cv.load_config_env()
    loaded = cv.render_config_error(err, False, str(missing))
    assert "CONFIG_ENV_B64: loaded" in loaded
    assert "config.env: NOT FOUND" in loaded
    assert "Looked in:" in loaded
    assert "set but could not be decoded" not in loaded

    monkeypatch.setenv("CONFIG_ENV_B64", "!!!not-base64!!!")
    cv.load_config_env()
    failed = cv.render_config_error(err, False, str(missing))
    assert "CONFIG_ENV_B64: set but could not be decoded" in failed
    assert "NOT FOUND" in failed

    monkeypatch.delenv("CONFIG_ENV_B64")
    cv.load_config_env()
    custom = tmp_path / "secret.env"
    rendered_custom = cv.render_config_error(err, True, str(custom))
    assert str(custom) in rendered_custom
    assert "secret.env:" in rendered_custom
    assert "CONFIG_ENV_B64" not in rendered_custom
    # load_dotenv mutates os.environ directly; monkeypatch cannot undo that.
    if previous_api_id is None:
        os.environ.pop("API_ID", None)
    else:
        os.environ["API_ID"] = previous_api_id


def test_token_quote_helper_skips_apostrophe_in_comment():
    token = "123456:AA" + "z" * 30
    cleaned, extra = cv.clean_bot_token(f"'{token} # it's a comment' extra", "")
    assert cleaned == token
    assert extra is True


def test_int_set_env_strips_outer_quotes_and_rejects_invalid(clean_cv_state, monkeypatch):
    monkeypatch.setenv("TEST_INT_SET", '"-1001, -1002"')
    assert cv.int_set_env("TEST_INT_SET") == {-1001, -1002}
    assert cv.PROBLEMS == []
    assert cv.CORRECTIONS == ["TEST_INT_SET (commas and semicolons read as separators)"]

    cv.PROBLEMS.clear()
    cv.CORRECTIONS.clear()
    monkeypatch.setenv("TEST_INT_SET", '"-1001, bad"')
    assert cv.int_set_env("TEST_INT_SET") == {-1001}
    assert cv.PROBLEMS


def test_auto_env_int_parses_quoted_and_reports_invalid(clean_cv_state, monkeypatch):
    from Thunder.utils import tuning

    monkeypatch.setenv("MAX_CONCURRENT_STREAMS_TOTAL", '"32"')
    assert tuning.auto_env_int("MAX_CONCURRENT_STREAMS_TOTAL", 16, minimum=0) == 32
    assert cv.PROBLEMS == []

    monkeypatch.setenv("MAX_CONCURRENT_STREAMS_TOTAL", "-1")
    assert tuning.auto_env_int("MAX_CONCURRENT_STREAMS_TOTAL", 16, minimum=0) == 16
    assert any("must be at least 0" in p for p in cv.PROBLEMS)

    cv.PROBLEMS.clear()
    monkeypatch.setenv("MAX_CONCURRENT_STREAMS_TOTAL", "9" * 5000)
    assert tuning.auto_env_int("MAX_CONCURRENT_STREAMS_TOTAL", 16, minimum=0) == 16
    assert cv.PROBLEMS == ["MAX_CONCURRENT_STREAMS_TOTAL is too large to parse as a whole number"]


def test_host_validation_rejects_invalid_ipv4_zone_id_and_stacked_schemes():
    assert cv.is_valid_host("123.456.789.012") is False
    assert cv.is_valid_host("127.0.0.1.") is False
    assert cv.is_valid_host("[fe80::1%eth0]") is False
    assert cv.normalise_host("http://https://example.com")[0] == "https://example.com"


def test_sanitize_host_for_error_redacts_scheme_like_userinfo():
    probe = (
        "from Thunder.vars import _sanitize_host_for_error as s; "
        "assert s('user:secret@http://example.com') == '***@http://example.com'; "
        "assert s('secret@a://b') == '***@a://b'; "
        "assert s('https://user:secret@example.com/path') == 'https://***@example.com/path'; "
        "print('OK')"
    )
    res = run({}, probe)
    assert res.returncode == 0, res.stderr[-800:]
    assert "OK" in res.stdout


def test_vars_bind_address_and_database_name_validation(tmp_path):
    ok_env = {
        "API_ID": "123456",
        "API_HASH": "0" * 32,
        "BOT_TOKEN": "123456:AA" + "x" * 30,
        "BIN_CHANNEL": "-1001234567890",
        "DATABASE_URL": "mongodb://localhost:27017/t",
        "BIND_ADDRESS": "::",
        "LOG_DIR": str(tmp_path / "logs"),
        "SESSION_DIR": str(tmp_path / "sessions"),
    }
    res = run(ok_env, "from Thunder.vars import Var; print('URL', Var.URL)")
    assert res.returncode == 0
    assert "URL https://[::]/" in res.stdout

    for bad_bind in ("0.0.0.0:8080", "fe80::1%eth0", "http://127.0.0.1"):
        res = run({**ok_env, "BIND_ADDRESS": bad_bind})
        assert res.returncode != 0
        assert "BIND_ADDRESS" in res.stderr

    res = run({**ok_env, "BIND_ADDRESS": "user:secret@example.com"})
    assert res.returncode != 0
    assert "BIND_ADDRESS" in res.stderr
    assert "secret" not in res.stderr

    res = run({**ok_env, "DATABASE_NAME": "é" * 35})
    assert res.returncode != 0
    assert "64 UTF-8 bytes" in res.stderr


def test_public_host_avoids_double_suffix_and_detects_ipv4_mapped_bind(monkeypatch):
    from Thunder.utils import public_host

    for key in (
        "KOYEB_PUBLIC_DOMAIN", "RENDER_EXTERNAL_URL", "RAILWAY_PUBLIC_DOMAIN",
        "HEROKU_APP_NAME", "FLY_APP_NAME", "WEBSITE_HOSTNAME",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HEROKU_APP_NAME", ' "my-app.herokuapp.com" ')
    assert public_host.platform_host_source() == ("HEROKU_APP_NAME", "my-app.herokuapp.com")
    monkeypatch.setenv("HEROKU_APP_NAME", "my-app.herokuapp.com/")
    assert public_host.platform_host_source() == ("HEROKU_APP_NAME", "my-app.herokuapp.com/")
    assert public_host.resolve_public_host_source("", None, "0.0.0.0")[0] == "my-app.herokuapp.com"
    monkeypatch.setenv("HEROKU_APP_NAME", "my-app.herokuapp.com.")
    assert public_host.platform_host_source() == ("HEROKU_APP_NAME", "my-app.herokuapp.com.")
    monkeypatch.delenv("HEROKU_APP_NAME")
    monkeypatch.setenv("FLY_APP_NAME", "my-fly.fly.dev")
    assert public_host.platform_host_source() == ("FLY_APP_NAME", "my-fly.fly.dev")
    monkeypatch.setenv("FLY_APP_NAME", "my-fly.fly.dev/")
    assert public_host.platform_host_source() == ("FLY_APP_NAME", "my-fly.fly.dev/")
    assert public_host.resolve_public_host_source("", None, "0.0.0.0")[0] == "my-fly.fly.dev"
    monkeypatch.setenv("FLY_APP_NAME", "my-fly.fly.dev.")
    assert public_host.platform_host_source() == ("FLY_APP_NAME", "my-fly.fly.dev.")

    assert public_host.is_bind_address("::ffff:127.0.0.1") is True
    assert public_host.is_bind_address("::ffff:0.0.0.0") is True
    assert public_host.is_bind_address("LOCALHOST.") is True


def test_int_helpers_report_over_limit_integers_distinctly(monkeypatch):
    from Thunder.utils import tuning

    huge = "9" * (sys.get_int_max_str_digits() + 10)
    monkeypatch.setattr(cv, "PROBLEMS", [])
    monkeypatch.setenv("TEST_INT_SET", f"1, {huge}, abc")
    monkeypatch.setenv("TEST_INT_ENV", huge)
    monkeypatch.setenv("TEST_AUTO_INT", huge)
    monkeypatch.setenv("WZGRAM_MAX_READ_AHEAD", huge)

    assert cv.int_set_env("TEST_INT_SET") == {1}
    assert cv.int_env("TEST_INT_ENV", 7) == 7
    assert tuning.auto_env_int("TEST_AUTO_INT", 5, minimum=1) == 5
    tuning.apply_auto_read_ahead()

    assert "TEST_INT_SET has entries that are not numbers: abc" in cv.PROBLEMS
    assert "TEST_INT_SET has 1 entry too large to parse as whole numbers" in cv.PROBLEMS
    assert "TEST_INT_ENV is too large to parse as a whole number" in cv.PROBLEMS
    assert "TEST_AUTO_INT is too large to parse as a whole number" in cv.PROBLEMS
    assert "WZGRAM_MAX_READ_AHEAD is too large to parse as a whole number" in cv.PROBLEMS


def test_bind_address_error_redacts_configured_secret(tmp_path):
    token = "123456:AA" + "s" * 30
    env = {
        **GOOD,
        "BOT_TOKEN": token,
        "BIND_ADDRESS": token,
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "LOG_DIR": str(tmp_path / "logs"),
        "SESSION_DIR": str(tmp_path / "sessions"),
        "CONFIG_FILE": str(tmp_path / "missing.env"),
    }
    res = subprocess.run(
        [sys.executable, "-c", "from Thunder.vars import Var"],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode != 0
    assert "BIND_ADDRESS" in res.stderr
    assert token not in res.stderr
