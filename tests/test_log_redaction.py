"""Credentials and access tokens must never reach a log line, message or traceback."""
import datetime
import logging
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from pymongo.asynchronous.collection import AsyncCollection

from Thunder.utils import database, logger as logger_mod
from Thunder.utils.logger import RedactingFormatter, redact_secrets

URI = "mongodb://alice:s3cretpass@db.example:27017/thunder"


def clear_secret_env(monkeypatch):
    for key in ("DATABASE_URL", "BOT_TOKEN", "API_HASH", "URL_SHORTENER_API_KEY", "CONFIG_ENV_B64"):
        monkeypatch.delenv(key, raising=False)
    for key in list(logger_mod.os.environ):
        if key.startswith("MULTI_TOKEN"):
            monkeypatch.delenv(key, raising=False)


def test_redacts_credentials_from_plain_text(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", URI)
    text = redact_secrets(f"connection failed: {URI}")
    assert "s3cretpass" not in text
    assert "alice" not in text
    assert "db.example" in text


def test_redacts_a_standalone_password(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", URI)
    assert "s3cretpass" not in redact_secrets("auth failed for s3cretpass")


def test_leaves_text_alone_without_a_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert redact_secrets("plain text") == "plain text"


def test_leaves_text_alone_when_the_uri_has_no_credentials(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "mongodb://localhost:27017/thunder")
    assert redact_secrets("plain text") == "plain text"


def test_a_bare_username_is_not_treated_as_a_secret(monkeypatch):
    """Redacting a username would mangle ordinary words such as "admin"."""
    monkeypatch.setenv("DATABASE_URL", "mongodb://admin@db.example:27017/thunder")
    text = "admin user updated admin settings"
    assert redact_secrets(text) == text


def test_an_at_sign_outside_the_authority_is_not_mistaken_for_credentials(monkeypatch):
    monkeypatch.setenv(
        "DATABASE_URL", "mongodb://alice:s3cretpass@db.example:27017/thunder?appName=bot@prod")
    text = redact_secrets(
        "failed for mongodb://alice:s3cretpass@db.example:27017/thunder?appName=bot@prod")
    assert "s3cretpass" not in text
    assert "bot@prod" in text, "a query value is not part of the authority"


def test_the_percent_decoded_password_is_redacted_too(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "mongodb://alice:s3cret%40pass@db.example:27017/thunder")
    assert "s3cret@pass" not in redact_secrets("auth failed for s3cret@pass")


def test_a_raw_hash_in_the_password_is_preserved(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "mongodb://alice:pa#ss@db.example:27017/thunder")
    text = redact_secrets("failed for mongodb://alice:pa#ss@db.example:27017/thunder")
    assert "pa#ss" not in text
    assert "alice" not in text


def test_the_plus_decoded_password_is_redacted_too(monkeypatch):
    """PyMongo decodes userinfo with unquote_plus, so a space may arrive as +."""
    monkeypatch.setenv("DATABASE_URL", "mongodb://alice:long+pass@db.example:27017/thunder")
    assert "long pass" not in redact_secrets("auth failed for long pass")


def test_a_short_password_is_redacted_as_a_token(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "mongodb://alice:ab@db.example:27017/thunder")
    assert redact_secrets("auth failed for ab") == "auth failed for ***"
    assert redact_secrets("about this") == "about this", "do not mangle words containing it"


def test_formatter_redacts_credentials_from_tracebacks(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", URI)
    formatter = RedactingFormatter("%(message)s")
    try:
        raise RuntimeError(f"could not connect to {URI}")
    except RuntimeError:
        record = logging.LogRecord(
            "test", logging.ERROR, __file__, 1, "database failed", (), sys.exc_info()
        )
    text = formatter.format(record)
    assert "s3cretpass" not in text
    assert "RuntimeError" in text


@pytest.mark.parametrize("password", ["pa/ssword", "pa?ssword"])
def test_redacts_password_with_unescaped_delimiter_before_at(monkeypatch, password):
    clear_secret_env(monkeypatch)
    uri = f"mongodb://alice:{password}@db.example:27017/thunder"
    monkeypatch.setenv("DATABASE_URL", uri)
    text = redact_secrets(f"failed: {uri} ({password})")
    assert password not in text
    assert "alice" not in text
    assert "db.example" in text


@pytest.mark.parametrize(
    ("param", "raw_value", "decoded_value"),
    [
        ("session_token", "sess%2Btok%2F1", "sess+tok/1"),
        ("aws_session_token", "aws+tok%3D2", "aws tok=2"),
        ("tlscertificatekeyfilepassword", "key%40pass%21", "key@pass!"),
    ],
)
def test_redacts_sensitive_query_params_raw_and_decoded(monkeypatch, param, raw_value, decoded_value):
    clear_secret_env(monkeypatch)
    uri = f"mongodb://db.example:27017/thunder?{param}={raw_value}&appName=thunder"
    monkeypatch.setenv("DATABASE_URL", uri)
    text = redact_secrets(f"uri={uri} decoded={decoded_value}")
    assert raw_value not in text
    assert decoded_value not in text
    assert "appName=thunder" in text


@pytest.mark.parametrize(
    ("env_key", "raw_value", "cleaned_value"),
    [
        ("BOT_TOKEN", '"123456:AA' + "x" * 20 + '" # note', "123456:AA" + "x" * 20),
        ("API_HASH", '"0123456789abcdef"', "0123456789abcdef"),
        ("MULTI_TOKEN1", '"654321:BB' + "y" * 20 + '"', "654321:BB" + "y" * 20),
        ("URL_SHORTENER_API_KEY", '"short-key-value"', "short-key-value"),
        ("CONFIG_ENV_B64", '"Y29uZmlnLXNlY3JldA=="', "Y29uZmlnLXNlY3JldA=="),
    ],
)
def test_redacts_non_database_secrets(monkeypatch, env_key, raw_value, cleaned_value):
    clear_secret_env(monkeypatch)
    monkeypatch.setenv(env_key, raw_value)
    text = redact_secrets(f"raw={raw_value} cleaned={cleaned_value}")
    assert raw_value not in text
    assert cleaned_value not in text


def test_short_non_database_secret_is_token_bounded(monkeypatch):
    clear_secret_env(monkeypatch)
    monkeypatch.setenv("URL_SHORTENER_API_KEY", "x9z")
    assert redact_secrets("key x9z here") == "key *** here"
    assert redact_secrets("key=x9z;") == "key=***;"
    assert redact_secrets("prefixx9zsuffix") == "prefixx9zsuffix"


@pytest.mark.parametrize(
    "uri",
    [
        "mongodb://db.example:27017/thunder?appName=bot@prod",
        "mongodb://host/db?appName=foo:1@bar",
        "mongodb://db.example:27017/thunder?appName=foo:1@bar.example",
    ],
)
def test_credential_less_uri_with_at_in_query_is_not_redacted(monkeypatch, uri):
    clear_secret_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", uri)
    assert redact_secrets(f"failed for {uri}") == f"failed for {uri}"


def test_ensure_private_dir_tree_creates_missing_without_chmodding_existing(tmp_path, monkeypatch):
    existing = tmp_path / "existing"
    existing.mkdir()
    child = existing / "child"
    leaf = child / "leaf"
    chmod_calls: list[tuple[Path, int]] = []
    monkeypatch.setattr(
        logger_mod,
        "os",
        SimpleNamespace(
            name="posix",
            chmod=lambda path, mode: chmod_calls.append((Path(path), mode)),
            lstat=lambda _path: SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=1000),
            getuid=lambda: 1000,
        ),
    )

    logger_mod._ensure_private_dir_tree(leaf)
    assert leaf.is_dir()
    assert chmod_calls == [(child, 0o700), (leaf, 0o700)]

    logger_mod._ensure_private_dir_tree(existing)
    assert chmod_calls == [(child, 0o700), (leaf, 0o700)]


def test_ensure_private_dir_tree_rejects_dangling_symlink(tmp_path):
    dangling = tmp_path / "dangling"
    try:
        dangling.symlink_to(tmp_path / "missing-target")
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    with pytest.raises(OSError, match="dangling symlink"):
        logger_mod._ensure_private_dir_tree(dangling)
    with pytest.raises(OSError, match="dangling symlink"):
        logger_mod._ensure_private_dir_tree(dangling / "nested")


def test_ensure_private_dir_tree_rejects_foreign_or_symlink_dir_before_chmod(tmp_path, monkeypatch):
    for mode, uid in (
        (stat.S_IFLNK | 0o777, 1000),
        (stat.S_IFDIR | 0o700, 999),
    ):
        target = tmp_path / f"dir-{uid}-{stat.S_IFMT(mode)}"
        chmod_calls: list[tuple[Path, int]] = []
        monkeypatch.setattr(
            logger_mod,
            "os",
            SimpleNamespace(
                name="posix",
                chmod=lambda path, m, calls=chmod_calls: calls.append((Path(path), m)),
                lstat=lambda _path, m=mode, u=uid: SimpleNamespace(st_mode=m, st_uid=u),
                getuid=lambda: 1000,
            ),
        )
        with pytest.raises(OSError, match="not a directory owned by current user"):
            logger_mod._ensure_private_dir_tree(target)
        assert chmod_calls == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not enforced on Windows")
def test_ensure_private_dir_tree_sets_0700_on_created_dirs_only(tmp_path):
    existing = tmp_path / "existing"
    existing.mkdir(mode=0o755)
    os.chmod(existing, 0o755)
    child = existing / "child"
    leaf = child / "leaf"

    logger_mod._ensure_private_dir_tree(leaf)
    assert stat.S_IMODE(existing.stat().st_mode) == 0o755
    assert stat.S_IMODE(child.stat().st_mode) == 0o700
    assert stat.S_IMODE(leaf.stat().st_mode) == 0o700


def test_database_secrets_handles_at_in_path_and_comma_in_tls_password():
    uri = (
        "mongodb://alice:my_secret_pw@db.example:27017/db@tenant"
        "?tlsCertificateKeyFilePassword=left,right&retryWrites=true"
    )
    secrets = logger_mod._database_secrets(uri)
    assert "my_secret_pw" in secrets
    assert "my_secret_pw@db.example:27017/db" not in secrets
    assert "left,right" in secrets


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not enforced on Windows")
def test_logger_bot_file_mode_is_0600(tmp_path):
    import subprocess
    import sys

    log_dir = tmp_path / "logs"
    code = (
        "import os, stat\n"
        f"os.environ['LOG_DIR'] = {str(log_dir)!r}\n"
        "from Thunder.utils import logger as lg\n"
        "lg.logger.info('probe')\n"
        "lg.listener.stop()\n"
        f"print(oct(stat.S_IMODE(os.stat({str(log_dir / 'bot.txt')!r}).st_mode)))\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "0o600"


def test_database_secrets_recovers_dotted_password_before_raw_hash():
    uri = "mongodb://alice:pa.ss#word@db.example:27017/thunder"
    secrets = logger_mod._database_secrets(uri)
    assert "pa.ss#word" in secrets


def test_file_handler_discarded_when_post_open_setup_fails(tmp_path):
    import subprocess
    import sys

    log_dir = tmp_path / "logs"
    missing_tmp = tmp_path / "missing_parent" / "tmp"
    code = (
        "import os, tempfile\n"
        "from logging.handlers import RotatingFileHandler\n"
        f"os.environ['LOG_DIR'] = {str(log_dir)!r}\n"
        f"tempfile.gettempdir = lambda: {str(missing_tmp)!r}\n"
        "closed = []\n"
        "orig_close = RotatingFileHandler.close\n"
        "def spy_close(self):\n"
        "    closed.append(self)\n"
        "    return orig_close(self)\n"
        "def fail_set_formatter(self, _fmt):\n"
        "    raise OSError('formatter setup failed')\n"
        "RotatingFileHandler.close = spy_close\n"
        "RotatingFileHandler.setFormatter = fail_set_formatter\n"
        "import Thunder.utils.logger as lg\n"
        "assert lg.file_handler is None\n"
        "assert len(closed) >= 1\n"
        "lg.listener.stop()\n"
        "print('OK')\n"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "OK" in res.stdout


async def test_saving_a_token_does_not_log_it(caplog):
    """Regression: the debug line contained the full access token."""
    async def update_one(*_args, **_kwargs):
        return None

    db = database.Database.__new__(database.Database)
    db.token_col = cast(AsyncCollection, SimpleNamespace(update_one=update_one))
    now = datetime.datetime(2026, 1, 1)
    database.logger.addHandler(caplog.handler)
    try:
        with caplog.at_level("DEBUG", logger=database.logger.name):
            await db.save_main_token(42, "secret-access-token", now, now, False)
    finally:
        database.logger.removeHandler(caplog.handler)
    assert "Saved main token for user 42" in caplog.text
    assert "secret-access-token" not in caplog.text


def test_library_errors_reach_the_log_file_without_secrets(tmp_path):
    """Regression: wzgram and aiohttp errors skipped bot.txt and printed secrets to stderr."""
    token = "123456:AA" + "s" * 30
    code = (
        "import logging\n"
        "import Thunder.utils.logger as lg\n"
        f"logging.getLogger('pyrogram.dispatcher').error('handler failed for %s', {token!r})\n"
        "logging.getLogger('pyrogram.session').info('routine detail')\n"
        "lg.listener.stop()\n"
    )
    env = {**os.environ, "BOT_TOKEN": token, "LOG_DIR": str(tmp_path / "logs")}
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    log_text = (tmp_path / "logs" / "bot.txt").read_text(encoding="utf-8")
    assert "pyrogram.dispatcher - ERROR - handler failed for ***" in log_text
    assert "routine detail" not in log_text + result.stdout
    assert token not in log_text + result.stdout + result.stderr
