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
    ShortenerPlugin,
    ShortenerSystem,
)
from Thunder.vars import Var

ORIGINAL = "https://example.com/f/abcdef/name.bin"
TARGET = "https://example.com/a b?c=d&e#f"


class FakeResponse:
    def __init__(self, status_code=200, text="", payload=None, headers=None):
        self.status_code = status_code
        self.text = text
        self._payload = payload if payload is not None else {}
        self.headers = headers or {}

    def json(self):
        return self._payload


class FakeSession:
    """Records calls and returns a prepared response (or raises)."""

    def __init__(self, response=None, raises=None, close_raises=None):
        self.response = response or FakeResponse()
        self.raises = raises
        self.close_raises = close_raises
        self.calls = []
        self.close_count = 0
        self.kwargs: dict[str, Any] = {}

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.raises:
            raise self.raises
        return self.response

    async def close(self):
        self.close_count += 1
        if self.close_raises:
            raise self.close_raises


def install_session(monkeypatch, *, response=None, raises=None, close_raises=None):
    """Replace the real curl_cffi session with a recording fake."""
    created = []

    def factory(**kwargs):
        session = FakeSession(response=response, raises=raises, close_raises=close_raises)
        session.kwargs = kwargs
        created.append(session)
        return session

    monkeypatch.setattr(shortener, "AsyncSession", factory)
    return created


def enable_shortener(monkeypatch):
    monkeypatch.setattr(Var, "SHORTEN_ENABLED", True, raising=False)
    monkeypatch.setattr(Var, "SHORTEN_MEDIA_LINKS", False, raising=False)
    monkeypatch.setattr(Var, "URL_SHORTENER_SITE", "https://cutt.ly/", raising=False)
    monkeypatch.setattr(Var, "URL_SHORTENER_API_KEY", "key", raising=False)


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

    def test_every_plugin_subclasses_the_base(self):
        for plugin in ShortenerPlugin.__subclasses__():
            assert issubclass(plugin, ShortenerPlugin)


class TestInitialize:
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


class TestShortUrl:
    async def test_unready_system_returns_the_original(self):
        system = ShortenerSystem()
        assert await system.short_url(ORIGINAL) == ORIGINAL

    async def test_plugin_error_returns_the_original(self):
        system = ShortenerSystem()
        system.ready = True
        system.plugin = CuttLyPlugin()
        system.plugin.session = FakeSession(raises=RuntimeError("network down"))
        system.plugin.domain = "https://cutt.ly/"
        assert await system.short_url(ORIGINAL) == ORIGINAL

    async def test_successful_shortening_returns_the_short_link(self):
        system = ShortenerSystem()
        system.ready = True
        system.plugin = CuttLyPlugin()
        system.plugin.session = FakeSession(
            FakeResponse(payload={"url": {"status": 7, "shortLink": "https://cutt.ly/abc"}}))
        system.plugin.domain = "https://cutt.ly/"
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


class TestPlugins:
    @pytest.mark.parametrize(("plugin", "response"), [
        (BitlyPlugin(), FakeResponse(payload={"link": "https://bit.ly/x"})),
        (OuoIoPlugin(), FakeResponse(text="https://ouo.io/x")),
        (CuttLyPlugin(), FakeResponse(payload={"url": {"status": 7, "shortLink": "https://cutt.ly/x"}})),
        (GenericShortenerPlugin(), FakeResponse(payload={"shortenedUrl": "https://short.example/x"})),
    ])
    async def test_http_plugins_bound_each_request(self, plugin, response):
        session = FakeSession(response)
        plugin.session = session
        plugin.domain = "short.example"
        await plugin.shorten(ORIGINAL, "k")
        assert session.calls[0][2]["timeout"] == shortener.REQUEST_TIMEOUT_SECONDS

    @pytest.mark.parametrize(("plugin", "response"), [
        (BitlyPlugin(), FakeResponse(payload={"link": "https://bit.ly/x"})),
        (OuoIoPlugin(), FakeResponse(text="https://ouo.io/x")),
        (CuttLyPlugin(), FakeResponse(payload={"url": {"status": 7, "shortLink": "https://cutt.ly/x"}})),
        (GenericShortenerPlugin(), FakeResponse(payload={"shortenedUrl": "https://short.example/x"})),
    ])
    async def test_every_provider_uses_https(self, plugin, response):
        session = FakeSession(response)
        plugin.session = session
        plugin.domain = "short.example"
        await plugin.shorten(ORIGINAL, "k")
        assert session.calls[0][1].startswith("https://")

    async def test_linkvertise_only_builds_https_links(self):
        result = await LinkvertisePlugin().shorten(ORIGINAL, "key")
        assert result.startswith("https://")

    async def test_query_providers_encode_the_target_and_the_key(self):
        encoded_target = quote(TARGET, safe="")
        encoded_key = quote("k&y", safe="")
        cases = [
            (OuoIoPlugin(), FakeResponse(text="https://ouo.io/x")),
            (CuttLyPlugin(), FakeResponse(payload={"url": {"status": 7, "shortLink": "https://cutt.ly/x"}})),
            (GenericShortenerPlugin(), FakeResponse(payload={"shortenedUrl": "https://sh.example/x"})),
        ]
        for plugin, response in cases:
            session = FakeSession(response)
            plugin.session = session
            plugin.domain = "sh.example"
            await plugin.shorten(TARGET, "k&y")
            _method, url, kwargs = session.calls[0]
            assert encoded_target in url, type(plugin).__name__
            if isinstance(plugin, CuttLyPlugin):
                assert kwargs["headers"]["X-API-Key"] == "k&y"
                assert "k&y" not in url
            else:
                assert encoded_key in url, type(plugin).__name__

    @pytest.mark.parametrize(("plugin", "response", "expected"), [
        (BitlyPlugin(), FakeResponse(payload={"link": "https://bit.ly/x"}), "https://bit.ly/x"),
        (OuoIoPlugin(), FakeResponse(text="https://ouo.io/x"), "https://ouo.io/x"),
        (CuttLyPlugin(), FakeResponse(payload={"url": {"status": 7, "shortLink": "https://cutt.ly/x"}}),
         "https://cutt.ly/x"),
        (GenericShortenerPlugin(), FakeResponse(payload={"shortenedUrl": "https://short.example/x"}),
         "https://short.example/x"),
    ])
    async def test_providers_return_the_short_link(self, plugin, response, expected):
        plugin.session = FakeSession(response)
        plugin.domain = "short.example"
        assert await plugin.shorten(ORIGINAL, "k") == expected

    @pytest.mark.parametrize(("plugin", "response"), [
        (OuoIoPlugin(), FakeResponse(text="invalid API key")),
        (CuttLyPlugin(), FakeResponse(payload={"url": {"status": 2, "shortLink": ""}})),
        (GenericShortenerPlugin(), FakeResponse(payload={"shortenedUrl": ""})),
        (BitlyPlugin(), FakeResponse(payload={})),
    ])
    async def test_provider_error_payloads_fall_back_to_the_original(self, plugin, response):
        plugin.session = FakeSession(response)
        plugin.domain = "short.example"
        assert await plugin.shorten(ORIGINAL, "k") == ORIGINAL

    async def test_cuttly_falls_back_on_http_error(self):
        plugin = CuttLyPlugin()
        plugin.session = FakeSession(FakeResponse(status_code=500))
        assert await plugin.shorten(ORIGINAL, "k") == ORIGINAL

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
