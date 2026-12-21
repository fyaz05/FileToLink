"""URL shortener plugins, selected by the configured site.

``shorten`` falls back to the original URL when no plugin matches or a request fails.
"""

import asyncio
import ipaddress
import time
from abc import ABC, abstractmethod
from base64 import b64encode
from collections import OrderedDict
from random import choice, random
from typing import Any
from urllib.parse import quote, urlparse

from curl_cffi.requests import AsyncSession

from Thunder.utils.logger import logger
from Thunder.vars import Var

REQUEST_TIMEOUT_SECONDS = 10
# Media links are deterministic, so a file shared again reuses its short links.
SHORT_LINK_CACHE_TTL_SECONDS = 24 * 3600
SHORT_LINK_CACHE_MAX_ITEMS = 4096
CHALLENGE_HEADER = "cf-mitigated"


def _extract_host(site: str) -> str:
    """Return the lowercased host without port or trailing DNS dot."""
    cleaned = (site or "").strip()
    if "://" in cleaned:
        cleaned = cleaned.split("://", 1)[1]
    host = cleaned.split("/", 1)[0].split("\\", 1)[0].split("?", 1)[0].split("#", 1)[0].casefold()
    if host.startswith("["):
        host = host.split("]", 1)[0].lstrip("[")
    else:
        host = host.split(":", 1)[0]
    return host.removesuffix(".")


def _host_is(domain: str, *names: str) -> bool:
    host = _extract_host(domain)
    return any(host == name or host.endswith(f".{name}") for name in names)


_ZERO_WIDTH_CHARS = ("\u200b", "\u200c", "\u200d", "\ufeff")
_LINKVERTISE_HOSTS = (
    "link-to.net",
    "up-to-down.net",
    "direct-link.net",
    "file-link.net",
)


def _has_forbidden_chars(text: str) -> bool:
    return (
        any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)
        or any(zw in text for zw in _ZERO_WIDTH_CHARS)
    )


def _extract_origin(site: str) -> str:
    """Return an https origin (and base path) for a configured domain, or an empty string."""
    raw = (site or "").strip()
    if not raw or "\\" in raw or _has_forbidden_chars(raw):
        return ""
    if "://" not in raw:
        raw = f"https://{raw}"
    try:
        parsed = urlparse(raw)
        port = parsed.port
    except ValueError:
        return ""
    host = parsed.hostname or ""
    if (
        parsed.scheme not in {"http", "https"}
        or not host
        or port == 0
        or parsed.username is not None
        or parsed.password is not None
        or not _valid_link_host(host, allow_single_label=True)
    ):
        return ""
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    return f"https://{netloc}{parsed.path.rstrip('/')}"


def _valid_link_host(host: str, *, allow_single_label: bool = False) -> bool:
    if not host or "%" in host:
        return False
    if ":" in host or host[0].isdigit():
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
                address = address.ipv4_mapped
            return not (address.is_unspecified or address.is_link_local or address.is_multicast)
    try:
        ascii_host = host.encode("idna").decode("ascii").removesuffix(".")
    except UnicodeError:
        return False
    if not ascii_host or len(ascii_host) > 253:
        return False
    labels = ascii_host.split(".")
    if len(labels) < (1 if allow_single_label else 2) or labels[-1].isdigit():
        return False
    for label in labels:
        if not 1 <= len(label) <= 63 or label.startswith("-") or label.endswith("-"):
            return False
        if not all(char.isalnum() or char == "-" for char in label):
            return False
    return True


def _normalize_link(value: Any) -> str:
    """Return the first single-token http(s) URL with a valid host, or an empty string."""
    if not isinstance(value, str):
        return ""
    first_line = next((line.strip() for line in value.splitlines() if line.strip()), "")
    if not first_line or _has_forbidden_chars(first_line):
        return ""
    token = first_line
    if token.lower().startswith(("http://", "https://")):
        scheme, rest = token.split("://", 1)
        token = f"{scheme.lower()}://{rest}"
        has_explicit_scheme = True
    else:
        # Scheme-less short links must carry a path (e.g. cutt.ly/x), not bare words.
        if "/" not in token:
            return ""
        token = f"https://{token}"
        has_explicit_scheme = False
    try:
        parsed = urlparse(token)
        port = parsed.port
    except ValueError:
        return ""
    host = parsed.hostname or ""
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or port == 0
        or parsed.username is not None
        or parsed.password is not None
        or not _valid_link_host(host)
    ):
        return ""
    if not has_explicit_scheme and not parsed.path.strip("/"):
        return ""
    return token


def _json_dict(response) -> dict:
    """Return a JSON object payload, or an empty dict for errors and non-objects."""
    try:
        payload = response.json()
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _consume_task_exception(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        task.exception()


class ShortenerPlugin(ABC):
    uses_session: bool = True
    # Injected by ShortenerSystem.initialize(); part of every plugin's contract.
    session: Any
    domain: str
    _cached_origin: str | None = None
    _cached_key_pair: tuple[str, str] | None = None

    def _quoted_key(self, api_key: str) -> str:
        cached = self._cached_key_pair
        if cached is not None and cached[0] == api_key:
            return cached[1]
        quoted = quote(api_key, safe="")
        self._cached_key_pair = (api_key, quoted)
        return quoted

    @classmethod
    @abstractmethod
    def matches(cls, domain: str) -> bool:
        pass

    @abstractmethod
    async def shorten(self, url: str, api_key: str) -> str:
        pass

    async def _request(self, method: str, url: str, **kwargs):
        kwargs.setdefault("timeout", REQUEST_TIMEOUT_SECONDS)
        # Do not forward auth headers or keys across redirects.
        kwargs.setdefault("allow_redirects", False)
        response = await self.session.request(method, url, **kwargs)
        if str(response.headers.get(CHALLENGE_HEADER, "")).lower() == "challenge":
            logger.error(
                "URL shortener hit a Cloudflare challenge; browser impersonation cannot solve it."
            )
        elif response.status_code >= 300:
            logger.warning(f"Shortener {type(self).__name__} returned HTTP {response.status_code}")
        return response


class LinkvertisePlugin(ShortenerPlugin):
    uses_session = False

    @classmethod
    def matches(cls, domain: str) -> bool:
        return _host_is(domain, "linkvertise.com", "linkvertise.de", "linkvertise.net")

    async def shorten(self, url: str, api_key: str) -> str:
        encoded_url = quote(b64encode(url.encode("utf-8")))
        key = self._quoted_key(api_key)
        host = choice(_LINKVERTISE_HOSTS)
        return f"https://{host}/{key}/{random() * 1000}/dynamic?r={encoded_url}"


class BitlyPlugin(ShortenerPlugin):
    @classmethod
    def matches(cls, domain: str) -> bool:
        return _host_is(domain, "bitly.com", "bit.ly")

    async def shorten(self, url: str, api_key: str) -> str:
        response = await self._request(
            "POST",
            "https://api-ssl.bitly.com/v4/shorten",
            json={"long_url": url},
            headers={"Authorization": f"Bearer {api_key}"},
        )
        # Bitly returns 201 for new Bitlinks and 200 when an existing link matches.
        if response.status_code in (200, 201):
            return _normalize_link(_json_dict(response).get("link", "")) or url
        return url


class OuoIoPlugin(ShortenerPlugin):
    @classmethod
    def matches(cls, domain: str) -> bool:
        return _host_is(domain, "ouo.io")

    async def shorten(self, url: str, api_key: str) -> str:
        # Ouo has no documented header auth: the key is a path segment.
        response = await self._request(
            "GET",
            f"https://ouo.io/api/{self._quoted_key(api_key)}?s={quote(url, safe='')}",
        )
        if response.status_code == 200:
            return _normalize_link(response.text) or url
        return url


class CuttLyPlugin(ShortenerPlugin):
    @classmethod
    def matches(cls, domain: str) -> bool:
        return _host_is(domain, "cutt.ly")

    async def shorten(self, url: str, api_key: str) -> str:
        response = await self._request(
            "GET",
            f"https://cutt.ly/api/api.php?short={quote(url, safe='')}",
            headers={"X-API-Key": api_key},
        )
        if response.status_code == 200:
            payload = _json_dict(response).get("url")
            if isinstance(payload, dict):
                status = payload.get("status")
                if type(status) is int and status == 7:
                    return _normalize_link(payload.get("shortLink", "")) or url
                if type(status) is int:
                    logger.warning(f"CuttLyPlugin returned API status {status}")
                else:
                    logger.warning("CuttLyPlugin returned an invalid API status")
        return url


class GenericShortenerPlugin(ShortenerPlugin):
    @classmethod
    def matches(cls, domain: str) -> bool:
        return True

    async def shorten(self, url: str, api_key: str) -> str:
        # Accept a configured value with or without a scheme.
        origin = self._cached_origin if self._cached_origin is not None else _extract_origin(self.domain)
        if not origin:
            return url
        response = await self._request(
            "GET",
            f"{origin}/api?api={self._quoted_key(api_key)}&url={quote(url, safe='')}",
        )
        if response.status_code == 200:
            return _normalize_link(_json_dict(response).get("shortenedUrl", "")) or url
        return url


class ShortenerSystem:
    def __init__(self):
        self.session: AsyncSession | None = None
        self.plugin: ShortenerPlugin | None = None
        self.ready = False
        self._closed = False
        self._lock = asyncio.Lock()
        self._in_flight = 0
        self._drained = asyncio.Event()
        self._drained.set()
        self._close_task: asyncio.Task[None] | None = None
        self._short_links: OrderedDict[tuple[str, str], tuple[float, str]] = OrderedDict()

    def _cached_short_link(self, key: tuple[str, str]) -> str | None:
        cached = self._short_links.get(key)
        if cached is None:
            return None
        if time.monotonic() >= cached[0]:
            self._short_links.pop(key, None)
            return None
        self._short_links.move_to_end(key)
        return cached[1]

    def _remember_short_link(self, key: tuple[str, str], short: str) -> None:
        self._short_links[key] = (time.monotonic() + SHORT_LINK_CACHE_TTL_SECONDS, short)
        self._short_links.move_to_end(key)
        while len(self._short_links) > SHORT_LINK_CACHE_MAX_ITEMS:
            self._short_links.popitem(last=False)

    def _get_plugin_class(self, domain: str) -> type[ShortenerPlugin]:
        # Register new providers here; Generic is the fallback.
        for plugin_class in (LinkvertisePlugin, BitlyPlugin, OuoIoPlugin, CuttLyPlugin):
            if plugin_class.matches(domain):
                return plugin_class
        return GenericShortenerPlugin

    def begin_close(self) -> None:
        """Mark closed before any awaited cleanup."""
        self._closed = True
        self.ready = False
        self.plugin = None

    async def initialize(self) -> bool:
        if self._closed:
            return False
        if self.ready:
            return True

        if not (getattr(Var, "SHORTEN_ENABLED", False) or
                getattr(Var, "SHORTEN_MEDIA_LINKS", False)):
            return False

        site = getattr(Var, "URL_SHORTENER_SITE", "")
        api_key = getattr(Var, "URL_SHORTENER_API_KEY", "")

        if not (site and api_key):
            return False

        async with self._lock:
            # Another caller may have initialized or closed while this one waited.
            if self._closed:
                return False
            if self.ready:
                return True

            session = None
            try:
                plugin_class = self._get_plugin_class(site)
                if plugin_class.uses_session:
                    # Local construction; trust_env=False keeps the API key away from env proxies.
                    session = AsyncSession(impersonate="chrome", trust_env=False)
                plugin = plugin_class()
                plugin.session = session
                plugin.domain = site
                if isinstance(plugin, GenericShortenerPlugin):
                    plugin._cached_origin = _extract_origin(site)
                plugin._quoted_key(api_key)
                self.session = session
                self.plugin = plugin
                self.ready = True
                return True
            except Exception as e:
                if session is not None:
                    close_task = asyncio.create_task(session.close())
                    close_task.add_done_callback(_consume_task_exception)
                    try:
                        await asyncio.shield(close_task)
                    except asyncio.CancelledError:
                        raise
                    except Exception as close_error:
                        logger.debug(
                            "Failed to close shortener session after init failure: "
                            f"{type(close_error).__name__}"
                        )
                logger.error(f"Failed to initialize ShortenerSystem: {type(e).__name__}")
                return False

    async def short_url(self, url: str) -> str:
        if self._closed or not self.ready:
            return url
        plugin = self.plugin
        if plugin is None:
            return url
        key = (getattr(plugin, "domain", ""), url)
        cached = self._cached_short_link(key)
        if cached is not None:
            return cached

        self._in_flight += 1
        self._drained.clear()
        try:
            result = await plugin.shorten(url, Var.URL_SHORTENER_API_KEY)
        except Exception as e:
            # Provider errors can embed the request URL (and its API key).
            logger.error(f"Shortener {type(plugin).__name__} failed: {type(e).__name__}")
            return url
        finally:
            self._in_flight -= 1
            if self._in_flight == 0:
                self._drained.set()
        if not isinstance(result, str) or not result:
            return url
        if result != url:
            # Failures fall back to the original URL and are never cached.
            self._remember_short_link(key, result)
        return result

    async def _close_owned_session(self) -> None:
        # Drain concurrent requests so session.close() never cancels active handles.
        await self._drained.wait()
        async with self._lock:
            self.ready = False
            self.plugin = None
            session = self.session
        if session is None:
            return
        try:
            await session.close()
        except Exception as e:
            logger.error(f"Failed to close shortener session: {type(e).__name__}")
        async with self._lock:
            if self.session is session:
                self.session = None

    def cancel_close(self) -> asyncio.Task[None] | None:
        """Cancel the shared close task and return it for shutdown draining."""
        task = self._close_task
        if task is None or task.done():
            return None
        task.cancel()
        return task

    async def aclose(self) -> None:
        """Close the owned session once; concurrent callers share the close."""
        self.begin_close()
        task = self._close_task
        if task is None or task.cancelled():
            task = asyncio.create_task(self._close_owned_session(), name="shortener_close")
            self._close_task = task
        await asyncio.shield(task)


_system = ShortenerSystem()


async def shorten(url: str) -> str:
    if _system._closed:
        return url
    if not _system.ready:
        await _system.initialize()
    return await _system.short_url(url)


def begin_close_shortener() -> None:
    _system.begin_close()


async def close_shortener() -> None:
    await _system.aclose()


def cancel_shortener_close() -> asyncio.Task[None] | None:
    return _system.cancel_close()
