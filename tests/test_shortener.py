"""URL shortener: provider selection, transport safety, session ownership.

The shortener ships disabled and depends on an external service, so the
session is stubbed. The behaviour that matters is that a failure of any kind
returns the original URL rather than breaking the link.
"""
import asyncio
from typing import Any, cast
from urllib.parse import quote

import pytest

from Thunder.utils import bot_utils, shortener
from Thunder.utils.shortener import (
    BitlyPlugin,
    CuttLyPlugin,
    GenericShortenerPlugin,
    LinkvertisePlugin,
    OuoIoPlugin,
    ShortenerSystem,
)
from Thunder.vars import Var

ORIGINAL = "https://example.com/f/abcdef/name.bin"
TARGET = "https://example.com/a b?c=d&e#f"


class FakeResponse:
    def __init__(self, status_code=200, text="", payload=None, headers=None, json_error=False):
        self.status_code = status_code
        self.text = text
        self._payload = payload if payload is not None else {}
        self.headers = headers or {}
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise ValueError("not JSON")
        return self._payload


class FakeSession:
    """Records calls and returns a prepared response (or raises)."""

    def __init__(self, response=None, raises=None, close_raises=None, kwargs=None):
        self.response = response or FakeResponse()
        self.raises = raises
        self.close_raises = close_raises
        self.calls = []
        self.close_count = 0
        self.kwargs = kwargs or {}

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.raises:
            raise self.raises
        return self.response

    async def close(self):
        self.close_count += 1
        if self.close_raises:
            raise self.close_raises


def install_session(monkeypatch, **session_kwargs):
    """Replace the real curl_cffi session with a recording fake."""
    created = []

    def factory(**kwargs):
        session = FakeSession(kwargs=kwargs, **session_kwargs)
        created.append(session)
        return session

    monkeypatch.setattr(shortener, "AsyncSession", factory)
    return created


def enable_shortener(monkeypatch):
    monkeypatch.setattr(Var, "SHORTEN_ENABLED", True, raising=False)
    monkeypatch.setattr(Var, "SHORTEN_MEDIA_LINKS", False, raising=False)
    monkeypatch.setattr(Var, "URL_SHORTENER_SITE", "https://cutt.ly/", raising=False)
    monkeypatch.setattr(Var, "URL_SHORTENER_API_KEY", "key", raising=False)


def provider_response(plugin_class, link="https://s.example/x"):
    if plugin_class is OuoIoPlugin:
        return FakeResponse(text=link)
    if plugin_class is CuttLyPlugin:
        return FakeResponse(payload={"url": {"status": 7, "shortLink": link}})
    if plugin_class is BitlyPlugin:
        return FakeResponse(payload={"link": link})
    return FakeResponse(payload={"shortenedUrl": link})


def make_system(plugin_class, response):
    system = ShortenerSystem()
    session = FakeSession(response)
    system.session = cast(Any, session)
    system.ready = True
    system.plugin = plugin_class()
    system.plugin.session = session
    system.plugin.domain = "sh.example"
    return system, session


class TestPluginSelection:
    @pytest.mark.parametrize(("domain", "expected"), [
        ("https://linkvertise.com/x", LinkvertisePlugin),
        ("https://bitly.com/", BitlyPlugin),
        ("https://ouo.io/", OuoIoPlugin),
        ("https://cutt.ly/", CuttLyPlugin),
        ("https://something-else.example/", GenericShortenerPlugin),
    ])
    def test_domain_picks_the_matching_plugin(self, domain, expected):
        system = ShortenerSystem()
        assert system._get_plugin_class(domain) is expected

    @pytest.mark.parametrize(("domain", "expected"), [
        ("https://Cutt.ly/", CuttLyPlugin),
        ("https://sub.cutt.ly/", CuttLyPlugin),
        ("https://mycutt.ly/", GenericShortenerPlugin),
        ("https://cutt.ly.evil.example/", GenericShortenerPlugin),
    ])
    def test_provider_matching_is_host_exact_and_case_insensitive(self, domain, expected):
        system = ShortenerSystem()
        assert system._get_plugin_class(domain) is expected


class TestInitialize:
    async def test_the_real_session_constructs_and_closes(self):
        from curl_cffi.requests import AsyncSession

        session = AsyncSession(impersonate="chrome")
        await session.close()

    async def test_disabled_system_stays_unready(self, monkeypatch):
        # Credentials AND a known plugin are supplied, so if the flag check
        # were removed the system would initialise; only the flag can stop it.
        monkeypatch.setattr(Var, "SHORTEN_ENABLED", False, raising=False)
        monkeypatch.setattr(Var, "SHORTEN_MEDIA_LINKS", False, raising=False)
        monkeypatch.setattr(Var, "URL_SHORTENER_SITE", "cutt.ly", raising=False)
        monkeypatch.setattr(Var, "URL_SHORTENER_API_KEY", "key", raising=False)
        created = install_session(monkeypatch)
        system = ShortenerSystem()
        assert await system.initialize() is False
        assert system.ready is False
        assert created == [], "no session may be created while disabled"

    async def test_missing_site_or_key_stays_unready(self, monkeypatch):
        monkeypatch.setattr(Var, "SHORTEN_ENABLED", True, raising=False)
        monkeypatch.setattr(Var, "SHORTEN_MEDIA_LINKS", False, raising=False)
        monkeypatch.setattr(Var, "URL_SHORTENER_SITE", "", raising=False)
        monkeypatch.setattr(Var, "URL_SHORTENER_API_KEY", "", raising=False)
        created = install_session(monkeypatch)
        system = ShortenerSystem()
        assert await system.initialize() is False
        assert created == []

    async def test_enabled_with_credentials_becomes_ready(self, monkeypatch):
        enable_shortener(monkeypatch)
        created = install_session(monkeypatch)
        system = ShortenerSystem()
        assert await system.initialize() is True
        assert system.ready is True
        assert isinstance(system.plugin, CuttLyPlugin)
        assert len(created) == 1
        assert created[0].kwargs == {"impersonate": "chrome"}

    async def test_concurrent_first_calls_create_exactly_one_session(self, monkeypatch):
        enable_shortener(monkeypatch)
        created = install_session(monkeypatch)
        system = ShortenerSystem()

        results = await asyncio.gather(*(system.initialize() for _ in range(5)))

        assert results == [True] * 5
        assert len(created) == 1

    async def test_session_failure_leaves_system_unready(self, monkeypatch):
        enable_shortener(monkeypatch)

        def boom(**kwargs):
            raise RuntimeError("session unavailable")

        monkeypatch.setattr(shortener, "AsyncSession", boom)
        system = ShortenerSystem()
        assert await system.initialize() is False
        assert system.ready is False

    @pytest.mark.parametrize("close_raises", [None, RuntimeError("close failed")])
    async def test_a_failed_plugin_creation_closes_the_created_session(
            self, monkeypatch, close_raises):
        enable_shortener(monkeypatch)
        created = install_session(monkeypatch, close_raises=close_raises)
        system = ShortenerSystem()

        class BrokenPlugin(GenericShortenerPlugin):
            def __init__(self):
                raise RuntimeError("plugin broken")

        monkeypatch.setattr(system, "_get_plugin_class", lambda _domain: BrokenPlugin)

        assert await system.initialize() is False
        assert system.ready is False
        assert created[0].close_count == 1

    async def test_a_closed_system_never_initializes_again(self, monkeypatch):
        enable_shortener(monkeypatch)
        created = install_session(monkeypatch)
        system = ShortenerSystem()
        await system.aclose()

        assert await system.initialize() is False
        assert created == []

    async def test_begin_close_blocks_new_work_without_awaiting(self, monkeypatch):
        enable_shortener(monkeypatch)
        created = install_session(monkeypatch)
        system = ShortenerSystem()

        system.begin_close()

        assert await system.initialize() is False
        assert created == []

    async def test_close_wins_over_an_initialize_waiting_for_the_lock(self, monkeypatch):
        enable_shortener(monkeypatch)
        created = install_session(monkeypatch)
        system = ShortenerSystem()
        await system._lock.acquire()

        init_task = asyncio.create_task(system.initialize())
        await asyncio.sleep(0)
        close_task = asyncio.create_task(system.aclose())
        await asyncio.sleep(0)
        system._lock.release()

        assert await init_task is False
        await close_task
        assert created == []


class TestShortUrl:
    async def test_unready_system_returns_the_original(self):
        system = ShortenerSystem()
        assert await system.short_url(ORIGINAL) == ORIGINAL

    async def test_plugin_error_returns_the_original(self):
        system, _session = make_system(CuttLyPlugin, FakeResponse())
        system.plugin.session = FakeSession(raises=RuntimeError("network down"))
        assert await system.short_url(ORIGINAL) == ORIGINAL

    async def test_successful_shortening_returns_the_short_link(self):
        system, _session = make_system(
            CuttLyPlugin,
            FakeResponse(payload={"url": {"status": 7, "shortLink": "https://cutt.ly/abc"}}))
        assert await system.short_url(ORIGINAL) == "https://cutt.ly/abc"

    async def test_close_is_terminal_and_idempotent(self, monkeypatch):
        enable_shortener(monkeypatch)
        system = ShortenerSystem()
        session = FakeSession()
        system.session = cast(Any, session)
        system.ready = True
        system.plugin = GenericShortenerPlugin()
        system.plugin.session = session
        system.plugin.domain = "sh.example"

        await system.aclose()
        await system.aclose()

        assert session.close_count == 1
        assert system.session is None
        assert system.plugin is None
        assert system.ready is False
        assert await system.initialize() is False
        assert await system.short_url(ORIGINAL) == ORIGINAL

    async def test_close_waits_for_an_in_flight_request(self):
        started = asyncio.Event()
        release = asyncio.Event()
        order = []

        class SlowSession(FakeSession):
            async def request(self, *args, **kwargs):
                started.set()
                await release.wait()
                order.append("request")
                return FakeResponse(payload={"shortenedUrl": "https://sh.example/x"})

            async def close(self):
                order.append("close")

        system = ShortenerSystem()
        session = SlowSession()
        system.session = cast(Any, session)
        system.ready = True
        system.plugin = GenericShortenerPlugin()
        system.plugin.session = session
        system.plugin.domain = "sh.example"

        request_task = asyncio.create_task(system.short_url(ORIGINAL))
        await started.wait()
        close_task = asyncio.create_task(system.aclose())
        await asyncio.sleep(0)
        assert order == [], "close must not run under an in-flight request"

        release.set()
        assert await request_task == "https://sh.example/x"
        await close_task
        assert order == ["request", "close"]

    async def test_concurrent_requests_are_not_serialized(self):
        second_started = asyncio.Event()

        class OverlapSession(FakeSession):
            def __init__(self):
                super().__init__()
                self.count = 0

            async def request(self, *args, **kwargs):
                self.count += 1
                if self.count == 1:
                    await second_started.wait()
                else:
                    second_started.set()
                return FakeResponse(payload={"shortenedUrl": "https://sh.example/x"})

        system, _session = make_system(GenericShortenerPlugin, FakeResponse())
        session = OverlapSession()
        system.plugin.session = session

        results = await asyncio.wait_for(
            asyncio.gather(system.short_url(ORIGINAL), system.short_url(ORIGINAL)),
            timeout=1,
        )

        assert results == ["https://sh.example/x"] * 2
        assert session.count == 2

    async def test_a_cancelled_request_releases_the_lock(self):
        entered = asyncio.Event()

        class SlowFirstSession(FakeSession):
            def __init__(self):
                super().__init__()
                self.first = True

            async def request(self, *args, **kwargs):
                if self.first:
                    self.first = False
                    entered.set()
                    await asyncio.Event().wait()
                return FakeResponse(payload={"shortenedUrl": "https://sh.example/x"})

        system = ShortenerSystem()
        session = SlowFirstSession()
        system.session = cast(Any, session)
        system.ready = True
        system.plugin = GenericShortenerPlugin()
        system.plugin.session = session
        system.plugin.domain = "sh.example"

        task = asyncio.create_task(system.short_url(ORIGINAL))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert await system.short_url(ORIGINAL) == "https://sh.example/x"

    async def test_a_failed_close_keeps_the_session_for_a_retry(self):
        session = FakeSession(close_raises=RuntimeError("close failed"))
        system = ShortenerSystem()
        system.session = cast(Any, session)

        await system.aclose()
        assert system.session is session

        session.close_raises = None
        await system.aclose()
        assert session.close_count == 2
        assert system.session is None

    async def test_a_cancelled_close_keeps_the_session_for_a_retry(self):
        started = asyncio.Event()
        release = asyncio.Event()

        class SlowClose(FakeSession):
            async def close(self):
                self.close_count += 1
                if self.close_count == 1:
                    started.set()
                    await release.wait()

        session = SlowClose()
        system = ShortenerSystem()
        system.session = cast(Any, session)

        task = asyncio.create_task(system.aclose())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert system.session is session

        release.set()
        await asyncio.wait_for(system.aclose(), timeout=1)
        assert session.close_count == 2
        assert system.session is None


class TestModuleSystem:
    async def test_shorten_after_close_is_a_no_op(self, monkeypatch):
        enable_shortener(monkeypatch)
        created = install_session(monkeypatch)
        system = ShortenerSystem()
        monkeypatch.setattr(shortener, "_system", system)

        await shortener.close_shortener()

        assert await shortener.shorten(ORIGINAL) == ORIGINAL
        assert created == []

    async def test_concurrent_shorten_calls_share_one_session(self, monkeypatch):
        enable_shortener(monkeypatch)
        monkeypatch.setattr(Var, "URL_SHORTENER_SITE", "sh.example", raising=False)
        created = install_session(
            monkeypatch, response=FakeResponse(payload={"shortenedUrl": "https://s.example/x"}))
        monkeypatch.setattr(shortener, "_system", ShortenerSystem())

        results = await asyncio.gather(*(shortener.shorten(ORIGINAL) for _ in range(5)))

        assert results == ["https://s.example/x"] * 5
        assert len(created) == 1


class TestNormalizeLink:
    @pytest.mark.parametrize(("value", "expected"), [
        (123, ""),
        (None, ""),
        ("", ""),
        ("api.php: error", ""),
        ("v1.2 failed", ""),
        ("javascript:foo.bar", ""),
        ("https://host:badport/x", ""),
        ("https://.", ""),
        ("https://user:pass@evil.com/x", ""),
        ("HTTP://ouo.io/abc", "HTTP://ouo.io/abc"),
        ("cutt.ly/x", "https://cutt.ly/x"),
        ("https://short.xn--p1ai/x", "https://short.xn--p1ai/x"),
        ("https://127.0.0.1/x", "https://127.0.0.1/x"),
        ("https://localhost/x", "https://localhost/x"),
        ("https://ouo.io/x\nerror", "https://ouo.io/x"),
    ])
    def test_only_real_http_urls_survive(self, value, expected):
        assert shortener._normalize_link(value) == expected


class TestBuildLinks:
    """Only a non-empty string result may replace a link."""

    async def links(self, monkeypatch, result):
        monkeypatch.setattr(Var, "URL", "https://bot.example.com/", raising=False)
        monkeypatch.setattr(Var, "SHORTEN_MEDIA_LINKS", True, raising=False)

        async def fake_shorten(url):
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(bot_utils, "shorten", fake_shorten)
        return await bot_utils._build_links(
            download_path="/dl/1", stream_path="/st/1",
            media_name="name.bin", media_size="1.00 B")

    @pytest.mark.parametrize("bad_result", [None, ""])
    async def test_a_non_string_or_empty_result_keeps_the_original_links(self, monkeypatch, bad_result):
        links = await self.links(monkeypatch, bad_result)
        assert links["stream_link"] == "https://bot.example.com/st/1"
        assert links["online_link"] == "https://bot.example.com/dl/1"

    async def test_a_raised_error_keeps_the_original_links(self, monkeypatch):
        links = await self.links(monkeypatch, RuntimeError("shortener down"))
        assert links["stream_link"] == "https://bot.example.com/st/1"
        assert links["online_link"] == "https://bot.example.com/dl/1"

    async def test_a_string_result_replaces_both_links(self, monkeypatch):
        links = await self.links(monkeypatch, "https://s.example/x")
        assert links["stream_link"] == "https://s.example/x"
        assert links["online_link"] == "https://s.example/x"


PROVIDERS = [
    pytest.param(
        BitlyPlugin, FakeResponse(payload={"link": "https://bit.ly/x"}),
        "https://bit.ly/x", "POST", "https://api-ssl.bit.ly/v4/shorten",
        {"Authorization": "Bearer k"}, id="bitly"),
    pytest.param(
        OuoIoPlugin, FakeResponse(text="https://ouo.io/x"),
        "https://ouo.io/x", "GET", "https://ouo.io/api/", {}, id="ouo"),
    pytest.param(
        CuttLyPlugin, FakeResponse(payload={"url": {"status": 7, "shortLink": "https://cutt.ly/x"}}),
        "https://cutt.ly/x", "GET", "https://cutt.ly/api/api.php",
        {"X-API-Key": "k"}, id="cuttly"),
    pytest.param(
        GenericShortenerPlugin, FakeResponse(payload={"shortenedUrl": "https://sh.example/x"}),
        "https://sh.example/x", "GET", "https://sh.example/api", {}, id="generic"),
]


class TestPlugins:
    @pytest.mark.parametrize(
        ("plugin_class", "response", "expected", "method", "url_prefix", "headers"),
        PROVIDERS,
    )
    async def test_provider_request_and_result(
            self, plugin_class, response, expected, method, url_prefix, headers):
        plugin = plugin_class()
        session = FakeSession(response)
        plugin.session = session
        plugin.domain = "sh.example"

        assert await plugin.shorten(ORIGINAL, "k") == expected

        sent_method, sent_url, kwargs = session.calls[0]
        assert sent_method == method
        assert sent_url.startswith(url_prefix)
        assert kwargs["timeout"] == shortener.REQUEST_TIMEOUT_SECONDS
        assert kwargs["allow_redirects"] is False
        for name, value in headers.items():
            assert kwargs["headers"][name] == value

    @pytest.mark.parametrize("plugin_class", [OuoIoPlugin, CuttLyPlugin, GenericShortenerPlugin])
    async def test_query_providers_encode_the_target(self, plugin_class):
        plugin = plugin_class()
        plugin.domain = "sh.example"
        plugin.session = FakeSession(provider_response(plugin_class))

        await plugin.shorten(TARGET, "k&y")

        _method, url, kwargs = plugin.session.calls[0]
        assert quote(TARGET, safe="") in url
        if plugin_class is CuttLyPlugin:
            assert quote("k&y", safe="") not in url
            assert kwargs["headers"]["X-API-Key"] == "k&y"
        else:
            assert quote("k&y", safe="") in url

    async def test_the_target_is_encoded_exactly_once(self):
        target = "https://example.com/a%20b?c=d"
        plugin = GenericShortenerPlugin()
        plugin.domain = "sh.example"
        plugin.session = FakeSession(FakeResponse(payload={"shortenedUrl": "https://s.example/x"}))

        await plugin.shorten(target, "k")

        _method, url, _kwargs = plugin.session.calls[0]
        assert quote(target, safe="") in url
        assert "%2520" in url

    @pytest.mark.parametrize(("plugin_class", "response"), [
        (BitlyPlugin, FakeResponse(payload={})),
        (BitlyPlugin, FakeResponse(payload={"link": ""})),
        (OuoIoPlugin, FakeResponse(text="invalid API key")),
        (OuoIoPlugin, FakeResponse(text="")),
        (CuttLyPlugin, FakeResponse(payload={"url": {"status": 2, "shortLink": ""}})),
        (CuttLyPlugin, FakeResponse(payload={"url": "bad"})),
        (GenericShortenerPlugin, FakeResponse(payload={"shortenedUrl": ""})),
        (GenericShortenerPlugin, FakeResponse(payload=[])),
        (GenericShortenerPlugin, FakeResponse(json_error=True)),
    ])
    async def test_error_payloads_fall_back_to_the_original(self, plugin_class, response):
        plugin = plugin_class()
        plugin.domain = "sh.example"
        plugin.session = FakeSession(response)
        assert await plugin.shorten(ORIGINAL, "k") == ORIGINAL

    async def test_ouo_takes_the_first_line_of_a_multiline_body(self):
        plugin = OuoIoPlugin()
        plugin.session = FakeSession(FakeResponse(text="https://ouo.io/x\nerror"))
        assert await plugin.shorten(ORIGINAL, "k") == "https://ouo.io/x"

    async def test_cuttly_normalizes_a_scheme_less_short_link(self):
        plugin = CuttLyPlugin()
        plugin.session = FakeSession(
            FakeResponse(payload={"url": {"status": 7, "shortLink": "cutt.ly/x"}}))
        assert await plugin.shorten(ORIGINAL, "k") == "https://cutt.ly/x"

    async def test_bitly_accepts_201_created(self):
        plugin = BitlyPlugin()
        plugin.session = FakeSession(
            FakeResponse(status_code=201, payload={"link": "https://bit.ly/x"}))
        assert await plugin.shorten(ORIGINAL, "k") == "https://bit.ly/x"

    async def test_cuttly_falls_back_on_http_error(self):
        plugin = CuttLyPlugin()
        plugin.session = FakeSession(FakeResponse(status_code=500))
        assert await plugin.shorten(ORIGINAL, "k") == ORIGINAL

    async def test_bitly_falls_back_on_http_error(self):
        plugin = BitlyPlugin()
        plugin.session = FakeSession(FakeResponse(status_code=401))
        assert await plugin.shorten(ORIGINAL, "k") == ORIGINAL

    async def test_generic_accepts_a_scheme_prefixed_domain(self):
        plugin = GenericShortenerPlugin()
        plugin.domain = "https://sh.example/"
        plugin.session = FakeSession(FakeResponse(payload={"shortenedUrl": "https://s.example/x"}))

        await plugin.shorten(ORIGINAL, "k")

        assert plugin.session.calls[0][1].startswith("https://sh.example/api")
        assert "https://https://" not in plugin.session.calls[0][1]

    async def test_generic_refuses_an_invalid_host(self):
        plugin = GenericShortenerPlugin()
        plugin.domain = "sh.example/path?x=@y"
        session = FakeSession(FakeResponse(payload={"shortenedUrl": "https://s.example/x"}))
        plugin.session = session

        assert await plugin.shorten(ORIGINAL, "k") == ORIGINAL
        assert session.calls == []

    async def test_linkvertise_builds_every_https_domain_with_the_quoted_key(self, monkeypatch):
        expected = {"link-to.net", "up-to-down.net", "direct-link.net", "file-link.net"}
        seen = set()
        for index in range(4):
            monkeypatch.setattr(shortener, "choice", lambda options, i=index: options[i])
            result = await LinkvertisePlugin().shorten(ORIGINAL, "k/y")
            assert result.startswith("https://")
            assert quote("k/y", safe="") in result
            seen.add(result.split("/")[2])
        assert seen == expected

    async def test_a_cloudflare_challenge_is_logged(self, caplog):
        plugin = GenericShortenerPlugin()
        plugin.domain = "sh.example"
        plugin.session = FakeSession(FakeResponse(headers={"cf-mitigated": "challenge"}))
        with caplog.at_level("ERROR"):
            await plugin.shorten(ORIGINAL, "k")
        assert "challenge" in caplog.text.lower()

    async def test_provider_failures_do_not_log_the_api_key(self, caplog):
        key = "secret-api-key"
        system = ShortenerSystem()
        system.ready = True
        system.plugin = GenericShortenerPlugin()
        system.plugin.domain = "sh.example"
        system.plugin.session = FakeSession(
            raises=RuntimeError(f"boom https://sh.example/api?api={key}"))
        with caplog.at_level("ERROR"):
            assert await system.short_url(ORIGINAL) == ORIGINAL
        assert key not in caplog.text
