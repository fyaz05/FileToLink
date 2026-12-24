"""URL shortener: selection, transport safety, session ownership, and fallback."""
import asyncio
import warnings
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
    monkeypatch.setattr(Var, "SHORTEN_TOKEN_LINKS", True, raising=False)
    monkeypatch.setattr(Var, "SHORTEN_MEDIA_LINKS", False, raising=False)
    monkeypatch.setattr(Var, "URL_SHORTENER_SITE", "https://cutt.ly/", raising=False)
    monkeypatch.setattr(Var, "URL_SHORTENER_API_KEY", "key", raising=False)


def make_system(plugin_class=GenericShortenerPlugin, response=None, *, session=None, domain="sh.example"):
    system = ShortenerSystem()
    owned_session = session if session is not None else FakeSession(response)
    system.session = cast(Any, owned_session)
    system.ready = True
    system.plugin = plugin_class()
    system.plugin.session = owned_session
    system.plugin.domain = domain
    return system, owned_session


class TestPluginSelection:
    @pytest.mark.parametrize(("domain", "expected"), [
        ("https://linkvertise.com/x", LinkvertisePlugin),
        ("https://www.linkvertise.com/x", LinkvertisePlugin),
        ("https://Linkvertise.com/x", LinkvertisePlugin),
        ("https://bitly.com/", BitlyPlugin),
        ("BITLY.COM", BitlyPlugin),
        ("bit.ly", BitlyPlugin),
        ("https://ouo.io/", OuoIoPlugin),
        ("https://cutt.ly/", CuttLyPlugin),
        ("https://Cutt.Ly/", CuttLyPlugin),
        ("https://cutt.ly:8443/", CuttLyPlugin),
        ("https://cutt.ly./", CuttLyPlugin),
        ("https://www.cutt.ly./x", CuttLyPlugin),
        ("https://[::1]:80/x", GenericShortenerPlugin),
        ("https://evilcutt.ly/", GenericShortenerPlugin),
        ("https://evilcutt.ly./", GenericShortenerPlugin),
        ("https://notlinkvertise.com/", GenericShortenerPlugin),
        ("https://linkvertise.evil.com/", GenericShortenerPlugin),
        ("https://notbitly.com/", GenericShortenerPlugin),
        ("https://something-else.example/", GenericShortenerPlugin),
    ])
    def test_domain_picks_the_matching_plugin(self, domain, expected):
        system = ShortenerSystem()
        assert system._get_plugin_class(domain) is expected


class TestInitialize:
    async def test_disabled_system_stays_unready(self, monkeypatch):
        # Valid credentials are present; only the disabled flag can stop initialization.
        monkeypatch.setattr(Var, "SHORTEN_TOKEN_LINKS", False, raising=False)
        monkeypatch.setattr(Var, "SHORTEN_MEDIA_LINKS", False, raising=False)
        monkeypatch.setattr(Var, "URL_SHORTENER_SITE", "cutt.ly", raising=False)
        monkeypatch.setattr(Var, "URL_SHORTENER_API_KEY", "key", raising=False)
        created = install_session(monkeypatch)
        system = ShortenerSystem()
        assert await system.initialize() is False
        assert system.ready is False
        assert created == [], "no session may be created while disabled"

    async def test_missing_site_or_key_stays_unready(self, monkeypatch):
        monkeypatch.setattr(Var, "SHORTEN_TOKEN_LINKS", True, raising=False)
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
        assert created[0].kwargs.get("impersonate") == "chrome"
        assert created[0].kwargs.get("trust_env") is False

    async def test_media_links_flag_alone_enables_shortening(self, monkeypatch):
        monkeypatch.setattr(Var, "SHORTEN_TOKEN_LINKS", False, raising=False)
        monkeypatch.setattr(Var, "SHORTEN_MEDIA_LINKS", True, raising=False)
        monkeypatch.setattr(Var, "URL_SHORTENER_SITE", "https://cutt.ly/", raising=False)
        monkeypatch.setattr(Var, "URL_SHORTENER_API_KEY", "key", raising=False)
        created = install_session(monkeypatch)

        assert await ShortenerSystem().initialize() is True
        assert len(created) == 1

    async def test_linkvertise_skips_session_allocation(self, monkeypatch):
        enable_shortener(monkeypatch)
        monkeypatch.setattr(Var, "URL_SHORTENER_SITE", "linkvertise.com", raising=False)
        created = install_session(monkeypatch)
        system = ShortenerSystem()

        assert await system.initialize() is True
        assert system.ready is True
        assert system.session is None
        assert created == []
        monkeypatch.setattr(shortener, "choice", lambda options: options[0])
        link = await system.short_url(ORIGINAL)
        assert link.startswith("https://link-to.net/key/")

    async def test_real_session_initializes_and_closes(self, monkeypatch):
        enable_shortener(monkeypatch)
        system = ShortenerSystem()

        # curl_cffi spawns a selector thread on Windows' Proactor loop.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            assert await system.initialize() is True
            assert isinstance(system.session, shortener.AsyncSession)
            await system.aclose()
        assert system.session is None
        assert system.ready is False
        assert await system.initialize() is False

    async def test_concurrent_init_creates_one_session(self, monkeypatch):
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
    async def test_failed_plugin_creation_closes_session(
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

    async def test_closed_system_never_initializes_again(self, monkeypatch):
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
        system, _session = make_system(CuttLyPlugin, session=FakeSession(raises=RuntimeError("network down")))
        assert await system.short_url(ORIGINAL) == ORIGINAL

    async def test_successful_shortening_returns_short_link(self):
        system, _session = make_system(
            CuttLyPlugin,
            FakeResponse(payload={"url": {"status": 7, "shortLink": "https://cutt.ly/abc"}}))
        assert await system.short_url(ORIGINAL) == "https://cutt.ly/abc"

    async def test_concurrent_shorten_calls_run_in_parallel(self, monkeypatch):
        enable_shortener(monkeypatch)
        monkeypatch.setattr(Var, "URL_SHORTENER_SITE", "https://sh.example/", raising=False)
        entered = 0
        both_entered = asyncio.Event()

        class ConcurrentSession(FakeSession):
            async def request(self, method, url, **kwargs):
                nonlocal entered
                entered += 1
                if entered == 2:
                    both_entered.set()
                await asyncio.wait_for(both_entered.wait(), timeout=1)
                return FakeResponse(payload={"shortenedUrl": f"https://sh.example/{url[-1]}"})

        created = []

        def factory(**kwargs):
            session = ConcurrentSession(kwargs=kwargs)
            created.append(session)
            return session

        monkeypatch.setattr(shortener, "AsyncSession", factory)
        monkeypatch.setattr(shortener, "_system", ShortenerSystem())

        results = await asyncio.gather(
            shortener.shorten(f"{ORIGINAL}?1"),
            shortener.shorten(f"{ORIGINAL}?2"),
        )

        assert set(results) == {"https://sh.example/1", "https://sh.example/2"}
        assert len(created) == 1

    async def test_close_is_terminal_and_idempotent(self):
        system, session = make_system(GenericShortenerPlugin, FakeResponse())

        await asyncio.gather(system.aclose(), system.aclose())

        assert session.close_count == 1
        assert system.session is None
        assert system.plugin is None
        assert system.ready is False
        assert await system.initialize() is False
        assert await system.short_url(ORIGINAL) == ORIGINAL

    async def test_begin_close_clears_ready_and_plugin(self):
        system, _session = make_system(GenericShortenerPlugin, FakeResponse())
        assert system.ready is True
        assert system.plugin is not None

        system.begin_close()

        assert system._closed is True
        assert system.ready is False
        assert system.plugin is None
        assert await system.short_url(ORIGINAL) == ORIGINAL

    async def test_close_waits_for_in_flight_request(self):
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

        system, _session = make_system(GenericShortenerPlugin, session=SlowSession())

        request_task = asyncio.create_task(system.short_url(ORIGINAL))
        await started.wait()
        close_task = asyncio.create_task(system.aclose())
        await asyncio.sleep(0)
        assert order == [], "close must not run under an in-flight request"
        # Closing has started; late calls must not block behind it.
        assert await system.short_url(ORIGINAL) == ORIGINAL

        release.set()
        assert await request_task == "https://sh.example/x"
        await close_task
        assert order == ["request", "close"]

    async def test_cancelled_request_drains_before_close(self):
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

        system, session = make_system(GenericShortenerPlugin, session=SlowFirstSession())

        task = asyncio.create_task(system.short_url(ORIGINAL))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert await system.short_url(ORIGINAL) == "https://sh.example/x"
        await asyncio.wait_for(system.aclose(), timeout=1)
        assert session.close_count == 1

    async def test_failed_close_logs_and_clears_session(self, caplog):
        session = FakeSession(close_raises=RuntimeError("close failed"))
        system, _session = make_system(GenericShortenerPlugin, session=session)

        with caplog.at_level("ERROR"):
            await system.aclose()
        assert session.close_count == 1
        assert system.session is None
        assert system.ready is False
        assert "RuntimeError" in caplog.text

    async def test_concurrent_close_shares_one_close(self):
        close_started = asyncio.Event()
        release_close = asyncio.Event()

        class SlowCloseSession(FakeSession):
            async def close(self):
                self.close_count += 1
                close_started.set()
                await release_close.wait()

        system, session = make_system(GenericShortenerPlugin, session=SlowCloseSession())
        first = asyncio.create_task(system.aclose())
        await close_started.wait()
        second = asyncio.create_task(system.aclose())
        await asyncio.sleep(0)
        assert not second.done(), "concurrent close must wait for the in-progress close"
        release_close.set()
        await asyncio.gather(first, second)
        assert session.close_count == 1
        assert system.session is None

    async def test_cancelled_close_waiter_keeps_shared_close(self):
        close_started = asyncio.Event()
        release_close = asyncio.Event()

        class SlowCloseSession(FakeSession):
            async def close(self):
                self.close_count += 1
                close_started.set()
                await release_close.wait()

        system, session = make_system(GenericShortenerPlugin, session=SlowCloseSession())
        waiter = asyncio.create_task(system.aclose())
        await close_started.wait()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        retry = asyncio.create_task(system.aclose())
        await asyncio.sleep(0)
        assert not retry.done()
        release_close.set()
        await retry
        assert session.close_count == 1
        assert system.session is None

    async def test_cancel_close_cancels_shared_close(self):
        close_started = asyncio.Event()

        class SlowCloseSession(FakeSession):
            async def close(self):
                self.close_count += 1
                close_started.set()
                await asyncio.Event().wait()

        system, session = make_system(GenericShortenerPlugin, session=SlowCloseSession())
        waiter = asyncio.create_task(system.aclose())
        await close_started.wait()

        close_task = system.cancel_close()
        assert close_task is not None
        await asyncio.wait({waiter, close_task})
        assert close_task.cancelled()
        assert waiter.cancelled()
        assert session.close_count == 1


class TestModuleSystem:
    async def test_shorten_after_close_is_a_no_op(self, monkeypatch):
        enable_shortener(monkeypatch)
        created = install_session(monkeypatch)
        system = ShortenerSystem()
        monkeypatch.setattr(shortener, "_system", system)

        await shortener.close_shortener()

        assert await shortener.shorten(ORIGINAL) == ORIGINAL
        assert created == []


class TestLinkValidation:
    @pytest.mark.parametrize("host", [
        "0.0.0.0",
        "::",
        "169.254.169.254",
        "fe80::1",
        "224.0.0.1",
        "ff02::1",
        "::ffff:0.0.0.0",
        "::ffff:169.254.169.254",
    ])
    def test_valid_link_host_rejects_unspecified_link_local_and_multicast(self, host):
        assert shortener._valid_link_host(host) is False

    @pytest.mark.parametrize(("host", "normalized"), [
        ("127.0.0.1", "http://127.0.0.1/x"),
        ("::1", "https://[::1]/x"),
    ])
    def test_valid_link_host_preserves_loopback(self, host, normalized):
        assert shortener._valid_link_host(host) is True
        assert shortener._normalize_link(normalized) == normalized

    @pytest.mark.parametrize("raw", [
        "https://sh.example/a\x00b",
        "https://sh.example/a\x1fb",
        "https://sh.example/a\x7fb",
        "https://sh.example/\u200bx",
        "https://sh.example/\u200cx",
        "https://sh.example/\u200dx",
        "https://sh.example/\ufeffx",
        "https://sh.example:0/x",
        "http://127.0.0.1:0/x",
    ])
    def test_normalize_link_rejects_controls_zero_width_and_port_zero(self, raw):
        assert shortener._normalize_link(raw) == ""

    @pytest.mark.parametrize("site", [
        "https://sh.example\\@evil.com",
        "sh.example\\path",
        "https://sh.example:0",
        "sh.example:0/base",
        "https://0.0.0.0/api",
        "https://[::]/api",
        "https://169.254.169.254/latest",
        "https://[fe80::1]/api",
        "https://224.0.0.1/api",
        "https://[::ffff:169.254.169.254]/api",
        "https://sh.example/a b",
        "https://sh.example/\x00",
        "https://sh.example/\x7f",
        "https://sh.example/\u200b",
        "https://sh.example/\ufeff",
    ])
    def test_extract_origin_rejects_unsafe_hosts_and_chars(self, site):
        assert shortener._extract_origin(site) == ""

    def test_extract_origin_accepts_valid_domain_and_loopback(self):
        assert shortener._extract_origin("https://sh.example/base/") == "https://sh.example/base"
        assert shortener._extract_origin("http://127.0.0.1:8080/base/") == "https://127.0.0.1:8080/base"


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
    async def test_bad_result_keeps_original_links(self, monkeypatch, bad_result):
        links = await self.links(monkeypatch, bad_result)
        assert links["stream_link"] == "https://bot.example.com/st/1"
        assert links["online_link"] == "https://bot.example.com/dl/1"

    async def test_error_keeps_original_links(self, monkeypatch):
        links = await self.links(monkeypatch, RuntimeError("shortener down"))
        assert links["stream_link"] == "https://bot.example.com/st/1"
        assert links["online_link"] == "https://bot.example.com/dl/1"

    async def test_string_result_replaces_both_links(self, monkeypatch):
        links = await self.links(monkeypatch, "https://s.example/x")
        assert links["stream_link"] == "https://s.example/x"
        assert links["online_link"] == "https://s.example/x"


PROVIDER_RESPONSES = {
    BitlyPlugin: FakeResponse(payload={"link": "https://bit.ly/x"}),
    OuoIoPlugin: FakeResponse(text="https://ouo.io/x"),
    CuttLyPlugin: FakeResponse(payload={"url": {"status": 7, "shortLink": "https://cutt.ly/x"}}),
    GenericShortenerPlugin: FakeResponse(payload={"shortenedUrl": "https://sh.example/x"}),
}
PROVIDERS = [
    pytest.param(
        BitlyPlugin, PROVIDER_RESPONSES[BitlyPlugin],
        "https://bit.ly/x", "POST", "https://api-ssl.bitly.com/v4/shorten",
        {"Authorization": "Bearer k"}, id="bitly"),
    pytest.param(
        OuoIoPlugin, PROVIDER_RESPONSES[OuoIoPlugin],
        "https://ouo.io/x", "GET", "https://ouo.io/api/", {}, id="ouo"),
    pytest.param(
        CuttLyPlugin, PROVIDER_RESPONSES[CuttLyPlugin],
        "https://cutt.ly/x", "GET", "https://cutt.ly/api/api.php",
        {"X-API-Key": "k"}, id="cuttly"),
    pytest.param(
        GenericShortenerPlugin, PROVIDER_RESPONSES[GenericShortenerPlugin],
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

    @pytest.mark.parametrize("status_code", [200, 201])
    async def test_bitly_accepts_200_and_201(self, status_code):
        plugin = BitlyPlugin()
        plugin.session = FakeSession(FakeResponse(status_code=status_code, payload={"link": "https://bit.ly/new"}))
        assert await plugin.shorten(ORIGINAL, "k") == "https://bit.ly/new"

    @pytest.mark.parametrize("plugin_class", [OuoIoPlugin, CuttLyPlugin, GenericShortenerPlugin])
    async def test_query_providers_encode_the_target(self, plugin_class):
        plugin = plugin_class()
        plugin.domain = "sh.example"
        plugin.session = FakeSession(PROVIDER_RESPONSES[plugin_class])

        await plugin.shorten(TARGET, "k&y")

        _method, url, kwargs = plugin.session.calls[0]
        assert quote(TARGET, safe="") in url
        if plugin_class is CuttLyPlugin:
            assert quote("k&y", safe="") not in url
            assert kwargs["headers"]["X-API-Key"] == "k&y"
        else:
            assert quote("k&y", safe="") in url

    async def test_target_is_encoded_exactly_once(self):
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
        (BitlyPlugin, FakeResponse(payload={"link": 123})),
        (OuoIoPlugin, FakeResponse(text="invalid API key")),
        (OuoIoPlugin, FakeResponse(text="error.com/")),
        (OuoIoPlugin, FakeResponse(text="1.2/x")),
        (OuoIoPlugin, FakeResponse(text="http://localhost/x")),
        (OuoIoPlugin, FakeResponse(text="https://example.com:bad/x")),
        (OuoIoPlugin, FakeResponse(text="https://https://evil")),
        (OuoIoPlugin, FakeResponse(text="https://user:pass@ouo.io/x")),
        (OuoIoPlugin, FakeResponse(text="https://%.example/x")),
        (OuoIoPlugin, FakeResponse(text="https://-bad.example/x")),
        (OuoIoPlugin, FakeResponse(text="https://bad-.example/x")),
        (OuoIoPlugin, FakeResponse(text="https://bad_label.example/x")),
        (OuoIoPlugin, FakeResponse(text="https://example.123/x")),
        (OuoIoPlugin, FakeResponse(text="")),
        (CuttLyPlugin, FakeResponse(payload={"url": {"status": 2, "shortLink": ""}})),
        (CuttLyPlugin, FakeResponse(payload={"url": "bad"})),
        (GenericShortenerPlugin, FakeResponse(payload={"shortenedUrl": ""})),
        (GenericShortenerPlugin, FakeResponse(payload=[])),
        (GenericShortenerPlugin, FakeResponse(json_error=True)),
    ])
    async def test_error_payloads_fall_back(self, plugin_class, response):
        plugin = plugin_class()
        plugin.domain = "sh.example"
        plugin.session = FakeSession(response)
        assert await plugin.shorten(ORIGINAL, "k") == ORIGINAL

    @pytest.mark.parametrize("link", [
        "https://short.xn--p1ai/x",
        "https://пример.рф/x",
        "http://127.0.0.1/x",
        "https://[::1]/x",
        "https://sh.example./x",
    ])
    async def test_accepts_valid_link_hosts(self, link):
        plugin = GenericShortenerPlugin()
        plugin.domain = "sh.example"
        plugin.session = FakeSession(FakeResponse(payload={"shortenedUrl": link}))
        assert await plugin.shorten(ORIGINAL, "k") == link

    async def test_ouo_uses_first_line(self):
        plugin = OuoIoPlugin()
        plugin.session = FakeSession(FakeResponse(text="https://ouo.io/x\nerror"))
        assert await plugin.shorten(ORIGINAL, "k") == "https://ouo.io/x"

    @pytest.mark.parametrize(("raw", "expected"), [
        ("cutt.ly/x", "https://cutt.ly/x"),
        ("HTTP://cutt.ly/x", "http://cutt.ly/x"),
        ("HTTPS://cutt.ly/x", "https://cutt.ly/x"),
    ])
    async def test_cuttly_normalizes_valid_links(self, raw, expected):
        plugin = CuttLyPlugin()
        plugin.session = FakeSession(
            FakeResponse(payload={"url": {"status": 7, "shortLink": raw}}))
        assert await plugin.shorten(ORIGINAL, "k") == expected

    async def test_cuttly_logs_numeric_status(self, caplog):
        plugin = CuttLyPlugin()
        plugin.session = FakeSession(FakeResponse(payload={"url": {"status": 2}}))
        with caplog.at_level("WARNING"):
            assert await plugin.shorten(ORIGINAL, "k") == ORIGINAL
        assert "API status 2" in caplog.text

    async def test_cuttly_malformed_status_is_not_logged(self, caplog):
        plugin = CuttLyPlugin()
        plugin.session = FakeSession(
            FakeResponse(payload={"url": {"status": "bad\nentry"}}))
        with caplog.at_level("WARNING"):
            assert await plugin.shorten(ORIGINAL, "k") == ORIGINAL
        assert "bad" not in caplog.text
        assert "invalid API status" in caplog.text

    @pytest.mark.parametrize(("plugin_class", "status_code"), [
        (CuttLyPlugin, 500),
        (BitlyPlugin, 401),
        (GenericShortenerPlugin, 302),
    ])
    async def test_http_errors_warn_and_fall_back(self, plugin_class, status_code, caplog):
        plugin = plugin_class()
        plugin.domain = "sh.example"
        plugin.session = FakeSession(FakeResponse(status_code=status_code))
        with caplog.at_level("WARNING"):
            assert await plugin.shorten(ORIGINAL, "k") == ORIGINAL
        assert f"HTTP {status_code}" in caplog.text

    async def test_generic_accepts_scheme_domain(self):
        plugin = GenericShortenerPlugin()
        plugin.domain = "https://sh.example/base/"
        plugin.session = FakeSession(FakeResponse(payload={"shortenedUrl": "https://s.example/x"}))

        await plugin.shorten(ORIGINAL, "k")

        assert plugin.session.calls[0][1].startswith("https://sh.example/base/api")
        assert "https://https://" not in plugin.session.calls[0][1]

    @pytest.mark.parametrize("domain", [
        "https://user:pass@sh.example/",
        "https://sh.example:bad/",
        "",
    ])
    async def test_generic_rejects_malformed_domains(self, domain):
        plugin = GenericShortenerPlugin()
        plugin.domain = domain
        plugin.session = FakeSession()

        assert await plugin.shorten(ORIGINAL, "k") == ORIGINAL
        assert plugin.session.calls == []

    async def test_linkvertise_quotes_key(self, monkeypatch):
        expected = {"link-to.net", "up-to-down.net", "direct-link.net", "file-link.net"}
        seen = set()
        for index in range(4):
            monkeypatch.setattr(shortener, "choice", lambda options, i=index: options[i])
            result = await LinkvertisePlugin().shorten(ORIGINAL, "k/y")
            assert result.startswith("https://")
            assert quote("k/y", safe="") in result
            seen.add(result.split("/")[2])
        assert seen == expected

    async def test_cloudflare_challenge_is_logged(self, caplog):
        plugin = GenericShortenerPlugin()
        plugin.domain = "sh.example"
        plugin.session = FakeSession(FakeResponse(headers={"cf-mitigated": "challenge"}))
        with caplog.at_level("ERROR"):
            await plugin.shorten(ORIGINAL, "k")
        assert "challenge" in caplog.text.lower()

    async def test_provider_errors_hide_api_key(self, caplog):
        key = "secret-api-key"
        system, _session = make_system(
            GenericShortenerPlugin,
            session=FakeSession(raises=RuntimeError(f"boom https://sh.example/api?api={key}")),
        )
        with caplog.at_level("ERROR"):
            assert await system.short_url(ORIGINAL) == ORIGINAL
        assert key not in caplog.text


def test_extract_origin_allows_single_label_while_normalize_link_rejects_it():
    assert shortener._extract_origin("shortener") == "https://shortener"
    assert shortener._normalize_link("https://shortener/abc") == ""


class TestShortLinkCache:
    @staticmethod
    def _counting_system(results):
        system, _session = make_system(GenericShortenerPlugin, FakeResponse())
        calls = []

        async def shorten(url, api_key):
            calls.append(url)
            outcome = results.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        cast(Any, system.plugin).shorten = shorten
        return system, calls

    async def test_repeat_url_reuses_the_short_link(self):
        system, calls = self._counting_system(["https://sh.example/a"])
        assert await system.short_url(ORIGINAL) == "https://sh.example/a"
        assert await system.short_url(ORIGINAL) == "https://sh.example/a"
        assert calls == [ORIGINAL]

    async def test_failures_are_not_cached(self):
        system, calls = self._counting_system([RuntimeError("down"), ORIGINAL, "https://sh.example/b"])
        assert await system.short_url(ORIGINAL) == ORIGINAL
        assert await system.short_url(ORIGINAL) == ORIGINAL
        assert await system.short_url(ORIGINAL) == "https://sh.example/b"
        assert len(calls) == 3

    async def test_new_api_key_does_not_reuse_old_links(self, monkeypatch):
        system, calls = self._counting_system(["https://sh.example/old", "https://sh.example/new"])
        monkeypatch.setattr(Var, "URL_SHORTENER_API_KEY", "old-account", raising=False)
        assert await system.short_url(ORIGINAL) == "https://sh.example/old"
        monkeypatch.setattr(Var, "URL_SHORTENER_API_KEY", "new-account", raising=False)
        assert await system.short_url(ORIGINAL) == "https://sh.example/new"
        assert len(calls) == 2

    async def test_uncached_call_always_asks_the_provider(self):
        """Regression: /doctor reported a dead shortener as working from the cache."""
        system, calls = self._counting_system(["https://sh.example/a", ORIGINAL])
        assert await system.short_url(ORIGINAL, cached=False) == "https://sh.example/a"
        assert await system.short_url(ORIGINAL, cached=False) == ORIGINAL
        assert len(calls) == 2

    async def test_locally_built_links_are_not_cached(self):
        system, _session = make_system(LinkvertisePlugin, FakeResponse())
        assert await system.short_url(ORIGINAL) != await system.short_url(ORIGINAL)
