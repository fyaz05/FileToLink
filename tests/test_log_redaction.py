"""DATABASE_URL credentials must never reach a log line, message or traceback."""
import logging
import sys

from Thunder.utils.logger import RedactingFormatter, redact_secrets

URI = "mongodb://alice:s3cretpass@db.example:27017/thunder"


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
