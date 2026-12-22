"""Request parsing, hash validation and range arithmetic."""
import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from multidict import CIMultiDict

from Thunder.bot import work_loads
from Thunder.server import stream_routes as sr
from Thunder.server.exceptions import InvalidHash
from Thunder.server.stream_routes import (
    MAX_CONCURRENT_PER_CLIENT,
    build_content_disposition,
    get_content_disposition,
    normalize_mime_type,
    parse_media_token,
    parse_range_header,
    resolve_media_disposition,
    select_optimal_client,
    validate_public_hash,
)
from Thunder.utils.bot_utils import build_fallback_token, build_media_paths, format_url_filename
from Thunder.vars import Var


class TestParseMediaToken:
    def test_accepts_canonical_20_hex(self):
        token = "a" * 20
        parsed = parse_media_token(token)
        assert parsed.kind == "canonical"
        assert parsed.value == token

    def test_lowercases_canonical_hex(self):
        parsed = parse_media_token("A" * 20)
        assert parsed.kind == "canonical"
        assert parsed.value == "a" * 20

    def test_accepts_fallback_token(self):
        token = build_fallback_token(4821, "unique-file-id")
        parsed = parse_media_token(token)
        assert parsed.kind == "fallback"
        assert parsed.message_id == 4821
        assert parsed.tag == token.split("-", 1)[1]

    def test_accepts_max_int32_fallback_message_id(self):
        parsed = parse_media_token("2147483647-deadbeef")
        assert parsed.kind == "fallback"
        assert parsed.message_id == 2_147_483_647
        assert parsed.tag == "deadbeef"

    @pytest.mark.parametrize(
        "bad_token",
        [
            "12345",
            "AbCdEf12345",
            "0-deadbeef",
            "2147483648-deadbeef",
            "99999999999-deadbeef",
            "4821-deadbee",
            "4821-deadbeef1",
            "4821-zzzzzzzz",
            f"{'a' * 20}\n",
            "4821-deadbeef\n",
            f" {'a' * 20}",
            "4821-dead beef",
            f"{'9' * 5000}-deadbeef",
        ],
    )
    def test_rejects_invalid_tokens(self, bad_token):
        with pytest.raises(InvalidHash):
            parse_media_token(bad_token)

    def test_build_media_paths_returns_matching_slugs(self):
        download, stream, preview = build_media_paths("tok", "My Clip (HD).mp4")
        assert download == "/d/tok/My-Clip-HD.mp4"
        assert stream == "/s/tok/My-Clip-HD.mp4"
        assert preview == "/w/tok/My-Clip-HD.mp4"


class TestFormatUrlFilename:
    def test_cleans_spaces_and_brackets_preserving_case_and_ext(self):
        assert (
            format_url_filename("Inception (2010) [1080p] Dual Audio.MKV")
            == "Inception-2010-1080p-Dual-Audio.mkv"
        )

    def test_preserves_compound_archive_extension(self):
        assert format_url_filename("Python 3.15.0 (src).tar.gz") == "Python-3.15.0-src.tar.gz"

    def test_collapses_dots_and_blocks_dot_segments(self):
        assert format_url_filename("a..b.mp4") == "a.b.mp4"
        assert format_url_filename("a-.-b.mp4") == "a.b.mp4"
        assert format_url_filename("a-.-.b.mp4") == "a.b.mp4"
        assert format_url_filename("movie/../../etc/passwd") == "movie.etc-passwd"
        assert format_url_filename("a\u202ebcd.mp4") == "abcd.mp4"
        assert format_url_filename("a\u200bbcd.mp4") == "abcd.mp4"
        assert format_url_filename("a\u0301 (1).mp4") == "%C3%A1-1.mp4"
        assert format_url_filename("file%20name.mp4") == "file-20name.mp4"
        assert format_url_filename("Archive.TAR.GZ") == "Archive.tar.gz"
        assert format_url_filename(".") == "file"
        assert format_url_filename("..") == "file"
        assert format_url_filename("().mp4") == "file.mp4"
        assert format_url_filename("().tar.gz") == "file.tar.gz"

    def test_preserves_unicode_and_bounds_encoded_length(self):
        hindi = format_url_filename("फिल्म 2026 (HD).mp4")
        assert hindi.endswith(".mp4")
        assert "2026-HD.mp4" in hindi
        assert "%" in hindi

        long_name = format_url_filename("a" * 200 + ".mkv")
        assert long_name.endswith(".mkv")
        assert len(long_name) <= 180

        long_unicode = format_url_filename("फ" * 80 + ".mp4")
        assert long_unicode.endswith(".mp4")
        assert len(long_unicode) <= 180

    def test_fallback_token_binds_message_id(self):
        assert build_fallback_token(10, "same") != build_fallback_token(11, "same")
        assert build_fallback_token(10, "same") == build_fallback_token(10, "same")


class TestValidatePublicHash:
    def test_accepts_20_hex(self):
        value = "a" * 20
        assert validate_public_hash(value) == value

    def test_rejects_wrong_length(self):
        with pytest.raises(InvalidHash):
            validate_public_hash("a" * 19)

    def test_rejects_non_hex(self):
        with pytest.raises(InvalidHash):
            validate_public_hash("z" * 20)


class TestParseRangeHeader:
    def test_no_range_returns_whole_file(self):
        assert parse_range_header("", 1000) == (0, 999, False)

    def test_explicit_range(self):
        assert parse_range_header("bytes=100-199", 1000) == (100, 199, True)

    def test_open_ended_range(self):
        assert parse_range_header("bytes=500-", 1000) == (500, 999, True)

    def test_suffix_range(self):
        assert parse_range_header("bytes=-100", 1000) == (900, 999, True)

    def test_suffix_longer_than_file_covers_it(self):
        assert parse_range_header("bytes=-5000", 1000) == (0, 999, True)

    def test_end_past_file_size_is_clamped(self):
        assert parse_range_header("bytes=0-999", 5) == (0, 4, True)

    def test_unit_is_case_insensitive(self):
        assert parse_range_header("BYTES=0-1", 1000) == (0, 1, True)

    def test_rejects_start_past_end_of_file(self):
        with pytest.raises(web.HTTPRequestRangeNotSatisfiable):
            parse_range_header("bytes=2000-3000", 1000)

    def test_rejects_start_at_end_of_file(self):
        with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as exc:
            parse_range_header("bytes=5-", 5)
        assert exc.value.headers["Content-Range"] == "bytes */5"

    def test_rejects_reversed_range(self):
        with pytest.raises(web.HTTPRequestRangeNotSatisfiable):
            parse_range_header("bytes=3-1", 5)

    def test_rejects_zero_length_suffix(self):
        with pytest.raises(web.HTTPRequestRangeNotSatisfiable):
            parse_range_header("bytes=-0", 1000)

    def test_unknown_unit_is_ignored(self):
        assert parse_range_header("items=0-10", 1000) == (0, 999, False)

    def test_multi_range_is_ignored(self):
        assert parse_range_header("bytes=0-1,3-4", 1000) == (0, 999, False)

    def test_oversized_numbers_are_ignored(self):
        assert parse_range_header(f"bytes={'9' * 5000}-", 1000) == (0, 999, False)

    def test_twenty_digit_start_still_gets_range_semantics(self):
        with pytest.raises(web.HTTPRequestRangeNotSatisfiable):
            parse_range_header(f"bytes={'9' * 20}-", 1000)

    def test_missing_equals_is_ignored(self):
        assert parse_range_header("bytes0-1", 1000) == (0, 999, False)

    def test_rejects_malformed_spec(self):
        with pytest.raises(web.HTTPBadRequest):
            parse_range_header("bytes=abc-def", 1000)

    def test_rejects_empty_spec(self):
        with pytest.raises(web.HTTPBadRequest):
            parse_range_header("bytes=-", 1000)

    @pytest.mark.parametrize(
        "header",
        ["bytes=0-1,abc-def", "bytes=0-1,-", "bytes=, ", "bytes=bad,0-1"],
    )
    def test_rejects_malformed_multi_range_parts(self, header):
        with pytest.raises(web.HTTPBadRequest) as exc:
            parse_range_header(header, 1000)
        assert exc.value.status == 400
        assert exc.value.headers["X-Content-Type-Options"] == "nosniff"

    def test_ignores_empty_range_list_members(self):
        assert parse_range_header("bytes=0-1, ", 1000) == sr.RangeSelection(0, 999, False)


class TestBuildContentDisposition:
    def test_ascii_name_appears_in_both_forms(self):
        assert build_content_disposition("attachment", "clip.mp4") == (
            "attachment; filename=\"clip.mp4\"; filename*=UTF-8''clip.mp4")

    def test_non_ascii_keeps_the_utf8_form(self):
        header = build_content_disposition("inline", "naïve.mp4")
        assert 'filename="na?ve.mp4"' in header
        assert "filename*=UTF-8''na%C3%AFve.mp4" in header

    def test_controls_and_path_separators_are_removed(self):
        header = build_content_disposition("attachment", 'a"b\\c/d\r\n.mp4')
        assert "\r" not in header
        assert "\n" not in header
        assert "a'b_c_d.mp4" in header

    def test_empty_name_falls_back(self):
        header = build_content_disposition("attachment", "\r\n")
        assert 'filename="file"' in header
        assert "filename*=UTF-8''file" in header

    def test_strips_ascii_c1_and_bidi_controls(self):
        blocked = "".join(
            chr(cp)
            for cp in (*range(0x20), 0x7F, *range(0x80, 0xA0), *range(0x202A, 0x202F), *range(0x2066, 0x206A))
        )
        header = build_content_disposition("attachment", f"a{blocked}.mp4")
        assert 'filename="a.mp4"' in header
        assert "filename*=UTF-8''a.mp4" in header

    @pytest.mark.parametrize("bad_name", [None, 123, b"clip.mp4"])
    def test_non_string_name_falls_back(self, bad_name):
        header = build_content_disposition("attachment", bad_name)
        assert 'filename="file"' in header
        assert "filename*=UTF-8''file" in header


class TestContentDisposition:
    def test_defaults_to_attachment(self):
        assert get_content_disposition({}) == "attachment"

    def test_accepts_inline(self):
        assert get_content_disposition({"disposition": "inline"}) == "inline"

    def test_rejects_unknown_value(self):
        assert get_content_disposition({"disposition": "evil"}) == "attachment"


class TestInlineMimePolicy:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, "application/octet-stream"),
            ("", "application/octet-stream"),
            ("   ", "application/octet-stream"),
            ("; charset=utf-8", "application/octet-stream"),
            ("VIDEO/MP4 ; codecs=avc1", "video/mp4"),
            ("Image/SVG+XML; charset=utf-8", "image/svg+xml"),
            ("text/html; charset=utf-8", "text/html"),
        ],
    )
    def test_normalize_mime_type(self, raw, expected):
        assert normalize_mime_type(raw) == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("VIDEO/MP4; codecs=avc1", "VIDEO/MP4; codecs=avc1"),
            ("video/mp4\r\nX-Injected: 1", "application/octet-stream"),
            ("video/mp4; codecs=\r\navc1", "video/mp4"),
            ("video/mp4\x7f; codecs=avc1", "application/octet-stream"),
            (None, "application/octet-stream"),
        ],
    )
    def test_response_content_type_preserves_params_and_rejects_controls(
        self, raw, expected
    ):
        normalized = normalize_mime_type(raw)
        assert sr._response_content_type(raw, normalized) == expected

    @pytest.mark.parametrize(
        "mime_type",
        [
            "video/mp4",
            "audio/mpeg",
            "image/png",
            "VIDEO/MP4; codecs=avc1",
            "video/mp4 ; codecs=avc1",
            "image/jpeg",
            "audio/ogg",
            "video/x-matroska",
        ],
    )
    def test_allows_safe_inline_media(self, mime_type):
        assert resolve_media_disposition({"disposition": "inline"}, mime_type) == "inline"

    @pytest.mark.parametrize(
        "mime_type",
        [
            "image/svg+xml",
            "IMAGE/SVG+XML; charset=utf-8",
            "image/x-svg+xml",
            "video/foo+xml",
            "audio/foo+xml",
            "text/html",
            "application/xhtml+xml",
            "text/xml",
            "application/javascript",
            "application/pdf",
            "application/octet-stream",
            None,
            "",
            "   ",
            "video/",
            "video/*",
            "image/*",
            "video/mp4/extra",
            "video/mp4 evil",
            "video/mp4\n",
            "notamime",
        ],
    )
    def test_forces_unsafe_and_malformed_types_to_attachment(self, mime_type):
        assert resolve_media_disposition({"disposition": "inline"}, mime_type) == "attachment"

    @pytest.mark.parametrize(
        "query",
        [{}, {"disposition": "attachment"}, {"disposition": "evil"}],
    )
    def test_respects_non_inline_requests(self, query):
        assert resolve_media_disposition(query, "video/mp4") == "attachment"


class TestConditionalAndEncodingParsing:
    @pytest.mark.parametrize(
        ("headers", "expected"),
        [
            ([], "identity"),
            (["gzip"], "gzip"),
            (["x-gzip"], "gzip"),
            (["deflate, gzip;q=0.5"], "gzip"),
            (["gzip;q=1.000"], "gzip"),
            (["gzip;q=0.5, identity;q=1"], "identity"),
            (["gzip;q=0.5, identity;q=0.5"], "gzip"),
            (["gzip;q=0.5, *;q=1"], "identity"),
            (["gzip;q=0"], "identity"),
            (["gzip; q=0.000"], "identity"),
            (["gzip;q=0, *;q=1"], "identity"),
            (["gzip;q=0.5, *;q=0"], "gzip"),
            (["gzip;q=1, identity;q=0"], "gzip"),
            (["identity;q=0, *;q=1"], "gzip"),
            (["identity;q=1, *;q=0"], "identity"),
            (["*"], "gzip"),
            (["*;q=0.5"], "gzip"),
            (["*;q=0"], None),
            (["*, *;q=0"], None),
            (["identity;q=0"], None),
            (["gzip;q=0, identity;q=0"], None),
            (["gzip;q=0, identity;q=0, *;q=1"], None),
            (["identity;q=0, identity;q=1"], None),
            (["br, *;q=0"], None),
            (["*;q=invalid"], "identity"),
            (["gzip;q=0, gzip;q=1"], "identity"),
            (["gzip;q=1, gzip;q=0"], "identity"),
            (["gzip;q=1.5"], "identity"),
            (["gzip;q=0.0001"], "identity"),
            (["gzip;q=0.5;q=1"], "identity"),
            (["gzip;q=1;q=0"], "identity"),
            (["gzip;q=0.5;q=0.5"], "identity"),
            (["*;q=0;q=1"], "identity"),
            (["identity;q=0;q=0.5"], "identity"),
            (["notgzip"], "identity"),
            (["br, deflate"], "identity"),
            (["deflate", "gzip;q=0"], "identity"),
            (["deflate", "gzip"], "gzip"),
        ],
    )
    def test_negotiate_asset_encoding(self, headers, expected):
        assert sr._negotiate_asset_encoding(headers) == expected

    @pytest.mark.parametrize(
        ("pairs", "expected"),
        [
            ([("If-None-Match", "*")], True),
            ([("If-None-Match", " \t*\t ")], True),
            ([("If-None-Match", '"abc"')], True),
            ([("If-None-Match", 'W/"abc"')], True),
            ([("If-None-Match", '"other", , "abc"')], True),
            ([("If-None-Match", ' , "abc"')], True),
            ([("If-None-Match", '"", "abc"')], True),
            ([("If-None-Match", '"other"'), ("If-None-Match", '"abc"')], True),
            ([("If-None-Match", "*"), ("If-None-Match", '"abc"')], False),
            ([("If-None-Match", '"*"')], False),
            ([("If-None-Match", 'W/"*"')], False),
            ([("If-None-Match", '"a", "*"')], False),
            ([("If-None-Match", '"abc"garbage')], False),
            ([("If-None-Match", '"abc", garbage')], False),
            ([("If-None-Match", 'garbage, "abc"')], False),
            ([("If-None-Match", '"other" "abc"')], False),
            ([("If-None-Match", '"a,b"')], False),
            ([("If-None-Match", ", ,")], False),
        ],
    )
    def test_if_none_match_matches(self, pairs, expected):
        req = make_mocked_request("GET", "/", headers=CIMultiDict(pairs))
        assert sr._if_none_match_matches(req, "abc") is expected

    def test_if_none_match_preserves_comma_inside_opaque_tag(self):
        req = make_mocked_request("GET", "/", headers=CIMultiDict([("If-None-Match", '"a,b", "c"')]))
        assert sr._if_none_match_matches(req, "a,b") is True


class TestSelectOptimalClient:
    @pytest.fixture(autouse=True)
    def reset_cursor(self):
        sr.reset_selection_state()

    def test_picks_least_loaded(self, monkeypatch):
        work_loads.clear()
        work_loads[0] = 5
        work_loads[1] = 1
        monkeypatch.setattr(
            "Thunder.server.stream_routes.get_streamer", lambda cid: object())
        client_id, _ = select_optimal_client()
        assert client_id == 1

    def test_rotates_tied_clients(self, monkeypatch):
        work_loads.clear()
        work_loads[0] = 0
        work_loads[1] = 0
        work_loads[2] = 0
        monkeypatch.setattr(sr, "get_streamer", lambda cid: object())
        picks = [select_optimal_client()[0] for _ in range(6)]
        assert picks == [0, 1, 2, 0, 1, 2]
        assert sr._selection_sequence == 6
        assert sr._client_last_used == {0: 4, 1: 5, 2: 6}

    def test_single_client_is_reselected(self, monkeypatch):
        work_loads.clear()
        work_loads[5] = 0
        monkeypatch.setattr(sr, "get_streamer", lambda cid: object())
        assert [select_optimal_client()[0] for _ in range(3)] == [5, 5, 5]
        assert sr._client_last_used == {5: 3}

    def test_staggered_ties_rotate_fairly(self, monkeypatch):
        work_loads.clear()
        work_loads.update({0: 0, 1: 1, 2: 1})
        monkeypatch.setattr(sr, "get_streamer", lambda cid: object())
        loads_sequence = (
            {0: 0, 1: 1, 2: 1},
            {0: 1, 1: 0, 2: 0},
            {0: 0, 1: 1, 2: 1},
            {0: 1, 1: 0, 2: 0},
        )
        picks = []
        for loads in loads_sequence:
            work_loads.clear()
            work_loads.update(loads)
            picks.append(select_optimal_client()[0])
        assert picks == [0, 1, 0, 2]

    def test_reset_selection_state_restarts_tie_break(self, monkeypatch):
        work_loads.clear()
        work_loads[0] = 0
        work_loads[1] = 0
        monkeypatch.setattr(sr, "get_streamer", lambda cid: object())
        assert select_optimal_client()[0] == 0
        assert select_optimal_client()[0] == 1
        sr.reset_selection_state()
        assert sr._client_last_used == {}
        assert sr._selection_sequence == 0
        assert select_optimal_client()[0] == 0

    def test_lower_load_beats_rotation(self, monkeypatch):
        work_loads.clear()
        work_loads[0] = 2
        work_loads[1] = 2
        work_loads[2] = 1
        monkeypatch.setattr(sr, "get_streamer", lambda cid: object())
        assert select_optimal_client()[0] == 2
        work_loads[2] = 3
        assert select_optimal_client()[0] == 0
        assert select_optimal_client()[0] == 1

    def test_cursor_falls_back_when_client_is_removed(self, monkeypatch):
        work_loads.clear()
        work_loads[0] = 0
        work_loads[1] = 0
        monkeypatch.setattr(sr, "get_streamer", lambda cid: object())
        assert select_optimal_client()[0] == 0
        work_loads.pop(0)
        sr.forget_client(0)
        work_loads[2] = 0
        assert select_optimal_client()[0] == 1
        assert sr._client_last_used == {1: 2}
        assert select_optimal_client()[0] == 2
        assert sr._client_last_used == {1: 2, 2: 3}

    def test_selection_never_changes_primary_load_or_rejected_state(self, monkeypatch):
        work_loads.clear()
        work_loads[0] = 3
        work_loads[1] = 3
        monkeypatch.setattr(sr, "get_streamer", lambda cid: object())
        assert select_optimal_client()[0] == 0
        assert work_loads[0] == 3
        assert select_optimal_client()[0] == 1
        assert work_loads[0] == 3

        work_loads[0] = MAX_CONCURRENT_PER_CLIENT
        work_loads[1] = MAX_CONCURRENT_PER_CLIENT
        with pytest.raises(web.HTTPServiceUnavailable):
            select_optimal_client()
        assert work_loads[0] == MAX_CONCURRENT_PER_CLIENT
        assert sr._client_last_used == {0: 1, 1: 2}
        assert sr._selection_sequence == 2

    def test_raises_when_all_clients_saturated(self):
        work_loads.clear()
        work_loads[0] = MAX_CONCURRENT_PER_CLIENT
        with pytest.raises(web.HTTPServiceUnavailable) as exc:
            select_optimal_client()
        assert exc.value.status == 503
        assert work_loads[0] == MAX_CONCURRENT_PER_CLIENT

    def test_raises_when_no_clients(self):
        work_loads.clear()
        with pytest.raises(web.HTTPServiceUnavailable) as exc:
            select_optimal_client()
        assert exc.value.status == 503

    def test_global_cap_returns_429_without_changing_state(self, monkeypatch):
        monkeypatch.setattr(Var, "MAX_CONCURRENT_STREAMS_TOTAL", 3)
        work_loads.clear()
        work_loads[0] = 1
        work_loads[1] = 2
        monkeypatch.setattr(sr, "get_streamer", lambda _cid: pytest.fail("must not select a client"))
        with pytest.raises(web.HTTPTooManyRequests) as exc:
            select_optimal_client()
        assert exc.value.status == 429
        assert exc.value.headers["Retry-After"] == str(sr.OVERLOAD_RETRY_AFTER_SECONDS)
        assert exc.value.headers["Access-Control-Allow-Origin"] == "*"
        assert "Retry-After" in exc.value.headers["Access-Control-Expose-Headers"]
        assert "3" in (exc.value.text or "")
        assert work_loads == {0: 1, 1: 2}
        assert sr._client_last_used == {}
        assert sr._selection_sequence == 0

    def test_global_cap_allows_streams_below_the_limit(self, monkeypatch):
        monkeypatch.setattr(Var, "MAX_CONCURRENT_STREAMS_TOTAL", 3)
        work_loads.clear()
        work_loads[0] = 1
        work_loads[1] = 1
        monkeypatch.setattr(sr, "get_streamer", lambda cid: cid)
        client_id, streamer = select_optimal_client()
        assert client_id == 0
        assert streamer == 0
        assert sum(work_loads.values()) == 2

    def test_global_cap_zero_disables_the_limit(self, monkeypatch):
        monkeypatch.setattr(Var, "MAX_CONCURRENT_STREAMS_TOTAL", 0)
        work_loads.clear()
        work_loads[0] = MAX_CONCURRENT_PER_CLIENT
        work_loads[1] = MAX_CONCURRENT_PER_CLIENT
        work_loads[2] = 1
        work_loads[3] = 1
        monkeypatch.setattr(sr, "get_streamer", lambda cid: cid)
        client_id, _streamer = select_optimal_client()
        assert client_id == 2
        assert work_loads[2] == 1

    def test_same_file_stays_on_its_client_while_others_rotate(self, monkeypatch):
        work_loads.clear()
        work_loads.update({0: 0, 1: 0, 2: 0})
        monkeypatch.setattr(sr, "get_streamer", lambda cid: object())
        assert [select_optimal_client(42)[0] for _ in range(3)] == [0, 0, 0]
        assert [select_optimal_client()[0] for _ in range(2)] == [1, 2]
        assert select_optimal_client(42)[0] == 0
        assert select_optimal_client(7)[0] == 1

    def test_affinity_holds_within_load_slack(self, monkeypatch):
        work_loads.clear()
        work_loads.update({0: 0, 1: 0})
        monkeypatch.setattr(sr, "get_streamer", lambda cid: object())
        assert select_optimal_client(42)[0] == 0
        work_loads[0] = sr.AFFINITY_LOAD_SLACK
        assert select_optimal_client(42)[0] == 0

    def test_affinity_moves_when_client_exceeds_slack(self, monkeypatch):
        work_loads.clear()
        work_loads.update({0: 0, 1: 0})
        monkeypatch.setattr(sr, "get_streamer", lambda cid: object())
        assert select_optimal_client(42)[0] == 0
        work_loads[0] = sr.AFFINITY_LOAD_SLACK + 1
        assert select_optimal_client(42)[0] == 1
        work_loads[0] = 0
        assert select_optimal_client(42)[0] == 1
        assert sr._file_affinity[42] == 1

    def test_affinity_never_exceeds_per_client_cap(self, monkeypatch):
        monkeypatch.setattr(Var, "MAX_CONCURRENT_STREAMS_TOTAL", 0)
        work_loads.clear()
        work_loads.update({0: 0, 1: 0})
        monkeypatch.setattr(sr, "get_streamer", lambda cid: object())
        assert select_optimal_client(42)[0] == 0
        work_loads.update({0: MAX_CONCURRENT_PER_CLIENT, 1: MAX_CONCURRENT_PER_CLIENT - 1})
        assert select_optimal_client(42)[0] == 1

    def test_affinity_ignores_removed_client(self, monkeypatch):
        work_loads.clear()
        work_loads.update({0: 0, 1: 0})
        monkeypatch.setattr(sr, "get_streamer", lambda cid: object())
        assert select_optimal_client(42)[0] == 0
        work_loads.pop(0)
        assert select_optimal_client(42)[0] == 1

    def test_affinity_entries_are_bounded(self, monkeypatch):
        monkeypatch.setattr(sr, "MAX_AFFINITY_ENTRIES", 2)
        work_loads.clear()
        work_loads[0] = 0
        monkeypatch.setattr(sr, "get_streamer", lambda cid: object())
        for key in (1, 2, 3):
            select_optimal_client(key)
        assert list(sr._file_affinity) == [2, 3]

    def test_affinity_does_not_bypass_global_cap(self, monkeypatch):
        monkeypatch.setattr(Var, "MAX_CONCURRENT_STREAMS_TOTAL", 1)
        work_loads.clear()
        work_loads.update({0: 0, 1: 0})
        monkeypatch.setattr(sr, "get_streamer", lambda cid: object())
        assert select_optimal_client(42)[0] == 0
        work_loads[0] = 1
        with pytest.raises(web.HTTPTooManyRequests):
            select_optimal_client(42)

    def test_reset_selection_state_clears_affinity(self, monkeypatch):
        work_loads.clear()
        work_loads.update({0: 0, 1: 0})
        monkeypatch.setattr(sr, "get_streamer", lambda cid: object())
        select_optimal_client(42)
        sr.reset_selection_state()
        assert sr._file_affinity == {}

    def test_per_client_saturation_takes_precedence_over_global_cap(self, monkeypatch):
        monkeypatch.setattr(Var, "MAX_CONCURRENT_STREAMS_TOTAL", 1)
        work_loads.clear()
        work_loads[0] = MAX_CONCURRENT_PER_CLIENT
        with pytest.raises(web.HTTPServiceUnavailable) as exc:
            select_optimal_client()
        assert not isinstance(exc.value, web.HTTPTooManyRequests)
        assert exc.value.status == 503
        assert exc.value.headers["Retry-After"] == str(sr.OVERLOAD_RETRY_AFTER_SECONDS)
        assert work_loads == {0: MAX_CONCURRENT_PER_CLIENT}
        assert sr._client_last_used == {}
        assert sr._selection_sequence == 0


class TestGetStreamer:
    def test_reuses_streamer_for_unchanged_client(self):
        from Thunder.bot import multi_clients

        client = object()
        multi_clients[1] = client
        streamer = sr.get_streamer(1)
        assert streamer.client is client
        assert sr.get_streamer(1) is streamer

    def test_rebuilds_streamer_when_client_is_replaced(self):
        from Thunder.bot import multi_clients

        first = object()
        second = object()
        multi_clients[1] = first
        streamer = sr.get_streamer(1)
        multi_clients[1] = second
        replacement = sr.get_streamer(1)
        assert replacement is not streamer
        assert replacement.client is second
        assert sr.streamers[1] is replacement

    def test_forget_client_drops_streamer_and_selection_state(self):
        from Thunder.bot import multi_clients

        client = object()
        multi_clients[1] = client
        streamer = sr.get_streamer(1)
        sr._client_last_used[1] = 7
        sr._file_affinity.update({10: 1, 11: 2, 12: 1})
        sr._client_failures[1] = (3, 0.0)
        sr.forget_client(1)
        assert 1 not in sr.streamers
        assert 1 not in sr._client_last_used
        assert sr._file_affinity == {11: 2}
        assert 1 not in sr._client_failures
        assert sr.get_streamer(1) is not streamer
        assert sr.get_streamer(1).client is client
