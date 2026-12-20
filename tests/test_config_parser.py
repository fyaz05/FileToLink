"""MULTI_TOKEN values pasted with quotes or trailing text still parse."""
import os

from Thunder.utils.config_parser import TokenParser
from Thunder.utils.preflight import token_bot_id


def parse(monkeypatch, values):
    monkeypatch.setenv("BOT_TOKEN", "999000:ZZ" + "p" * 30)
    for key in list(os.environ):
        if key.startswith("MULTI_TOKEN"):
            monkeypatch.delenv(key, raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    parser = TokenParser()
    return parser.parse_from_env(), parser.warnings


def test_quoted_tokens_are_unwrapped(monkeypatch):
    tokens, warnings = parse(monkeypatch, {
        "MULTI_TOKEN1": '"' + "123456:AA" + "x" * 30 + '"',
        "MULTI_TOKEN2": "  '" + "654321:BB" + "y" * 30 + "'  ",
    })
    assert tokens[1] == ("MULTI_TOKEN1", "123456:AA" + "x" * 30)
    assert tokens[2] == ("MULTI_TOKEN2", "654321:BB" + "y" * 30)
    assert warnings == []


def test_trailing_comment_junk_is_dropped(monkeypatch):
    bare1 = "123456:AA" + "x" * 30
    bare2 = "654321:BB" + "y" * 30
    bare3 = "777777:CC" + "z" * 30
    bare4 = "888888:DD" + "w" * 30
    bare5 = "999999:EE" + "v" * 30
    bare6 = "111111:FF" + "u" * 30
    bare7 = "222222:GG" + "t" * 30
    tokens, warnings = parse(monkeypatch, {
        "MULTI_TOKEN1": f'"{bare1}" # worker bot',
        "MULTI_TOKEN2": f"{bare2} # worker bot",
        "MULTI_TOKEN3": f"{bare3}#note",
        "MULTI_TOKEN4": f"{bare4} extra junk",
        "MULTI_TOKEN5": f'"{bare5}" extra junk',
        "MULTI_TOKEN6": f'"{bare6} # "worker""',
        "MULTI_TOKEN7": f'"{bare7}#inner"#outer',
    })
    assert tokens[1] == ("MULTI_TOKEN1", bare1)
    assert tokens[2] == ("MULTI_TOKEN2", bare2)
    assert tokens[3] == ("MULTI_TOKEN3", bare3)
    assert tokens[4] == ("MULTI_TOKEN4", bare4)
    assert tokens[5] == ("MULTI_TOKEN5", bare5)
    assert tokens[6] == ("MULTI_TOKEN6", bare6)
    assert tokens[7] == ("MULTI_TOKEN7", bare7)
    assert token_bot_id(tokens[1][1]) == 123456
    assert warnings == [
        "MULTI_TOKEN1 had extra text around its value; set the bare token.",
        "MULTI_TOKEN2 had extra text around its value; set the bare token.",
        "MULTI_TOKEN3 had extra text around its value; set the bare token.",
        "MULTI_TOKEN4 had extra text around its value; set the bare token.",
        "MULTI_TOKEN5 had extra text around its value; set the bare token.",
        "MULTI_TOKEN6 had extra text around its value; set the bare token.",
        "MULTI_TOKEN7 had extra text around its value; set the bare token.",
    ]


def test_numeric_order_and_invalid_key_names(monkeypatch):
    bare2 = "123456:AA" + "x" * 30
    bare10 = "654321:BB" + "y" * 30
    tokens, warnings = parse(monkeypatch, {
        "MULTI_TOKEN10": bare10,
        "MULTI_TOKEN2": bare2,
        "MULTI_TOKEN_1": "# todo",
        "MULTI_TOKEN_3": '""',
    })
    assert tokens == {1: ("MULTI_TOKEN2", bare2), 2: ("MULTI_TOKEN10", bare10)}
    assert warnings == ["MULTI_TOKEN_1 is invalid and ignored. Rename it to MULTI_TOKEN1."]


def test_duplicates_are_detected_after_cleaning(monkeypatch):
    bare = "123456:AA" + "x" * 30
    tokens, warnings = parse(monkeypatch, {
        "MULTI_TOKEN1": f'"{bare}"',
        "MULTI_TOKEN2": f"{bare} # worker bot",
    })
    assert tokens[1][1] == tokens[2][1] == bare
    assert any("Duplicate MULTI_TOKEN values" in warning for warning in warnings)


def test_a_token_in_a_comment_cannot_replace_the_value(monkeypatch):
    other = "654321:BB" + "y" * 30
    tokens, warnings = parse(monkeypatch, {
        "MULTI_TOKEN1": f"123:abc # note {other}",
        "MULTI_TOKEN2": f'"123:abc # note {other}"',
    })
    assert tokens[1][1] == tokens[2][1] == "123:abc"
    assert 654321 not in {token_bot_id(token) for _key, token in tokens.values()}
    assert sum("extra text" in warning for warning in warnings) == 2


def test_an_empty_quoted_token_is_ignored(monkeypatch):
    tokens, warnings = parse(monkeypatch, {"MULTI_TOKEN1": '""'})
    assert tokens == {}
    assert warnings == []


def test_a_comment_only_value_is_reported(monkeypatch):
    for value in ("# todo", '"# todo"', '"" # "todo"'):
        tokens, warnings = parse(monkeypatch, {"MULTI_TOKEN1": value})
        assert tokens == {}, value
        assert warnings == ["MULTI_TOKEN1 had no token after cleanup; set the bare token."], value


def test_unicode_digits_are_ignored_in_suggested_key_names(monkeypatch):
    bare = "123456:AA" + "x" * 30
    tokens, warnings = parse(monkeypatch, {
        "MULTI_TOKEN_²": bare,
        "MULTI_TOKEN_٢": bare,
        "MULTI_TOKEN_²3": bare,
    })
    assert tokens == {}
    assert sorted(warnings) == [
        "MULTI_TOKEN_² is invalid and ignored. Rename it to MULTI_TOKEN1.",
        "MULTI_TOKEN_²3 is invalid and ignored. Rename it to MULTI_TOKEN3.",
        "MULTI_TOKEN_٢ is invalid and ignored. Rename it to MULTI_TOKEN1.",
    ]


def test_huge_slot_digit_count_warns_without_crashing(monkeypatch):
    huge_key = "MULTI_TOKEN" + "1" * 5000
    valid = "123456:AA" + "x" * 30
    tokens, warnings = parse(monkeypatch, {
        huge_key: valid,
        "MULTI_TOKEN1": valid,
    })
    assert tokens == {1: ("MULTI_TOKEN1", valid)}
    assert warnings == [f"{huge_key} is invalid and ignored. Rename it to MULTI_TOKEN1."]


def test_duplicate_warning_fires_when_multi_token_matches_cleaned_bot_token(monkeypatch):
    shared = "123456:AA" + "x" * 30
    for key in list(os.environ):
        if key.startswith("MULTI_TOKEN"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BOT_TOKEN", f'"{shared}" # primary bot')
    monkeypatch.setenv("MULTI_TOKEN1", f"'{shared}'")
    parser = TokenParser()
    tokens = parser.parse_from_env()
    assert tokens == {1: ("MULTI_TOKEN1", shared)}
    assert parser.warnings == ["Duplicate MULTI_TOKEN values count one bot twice. Remove the duplicate."]
