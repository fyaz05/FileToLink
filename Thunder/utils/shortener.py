"""URL shortener plugins: one per provider, chosen by the configured site.

``shorten`` returns the original URL when no plugin matches or the provider
fails, so a broken shortener never breaks link generation.
"""

import asyncio
import ipaddress
from abc import ABC, abstractmethod
from base64 import b64encode
from random import choice, random
from typing import Any
from urllib.parse import quote, urlparse

from curl_cffi.requests import AsyncSession

from Thunder.utils.config_values import is_valid_host, normalise_host
from Thunder.utils.logger import logger
from Thunder.vars import Var

REQUEST_TIMEOUT_SECONDS = 10
CHALLENGE_HEADER = "cf-mitigated"


def _normalize_link(value: str) -> str:
    """Return the first token as a usable http(s) URL, or an empty string."""
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text:
        return ""
    token = text.split()[0]
    if not token.lower().startswith(("http://", "https://")):
        # A scheme-less value is only a host if it looks like one.
        if "." not in token.split("/")[0]:
            return ""
        token = f"https://{token}"
    try:
        parsed = urlparse(token)
        _ = parsed.port  # raises ValueError on a malformed port
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"}:
        return ""
    if not parsed.netloc or parsed.netloc.endswith(":"):
        return ""
    if parsed.username or parsed.password:
        return ""
    hostname = parsed.hostname or ""
    if not hostname or not is_valid_host(hostname):
        return ""
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        labels = hostname.split(".")
        if len(labels) > 1:
            tld = labels[-1]
            # IDN TLDs are punycode (xn--), not alphabetic.
            if not (tld.isalpha() or tld.startswith("xn--")) or len(tld) < 2:
                return ""
    return token


def _matches_host(domain: str, host: str) -> bool:
    """Exact host match, case-insensitive, tolerating a scheme and port."""
    candidate = domain.split("://", 1)[-1].split("/", 1)[0].lower()
    if candidate.count(":") == 1:
        candidate = candidate.split(":", 1)[0]
    return candidate == host or candidate.endswith(f".{host}")


def _json_dict(response) -> dict:
    """A JSON object payload, or an empty dict for errors and other types."""
    try:
        payload = response.json()
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


class ShortenerPlugin(ABC):
    # Injected by ShortenerSystem.initialize(); part of every plugin's contract.
    session: Any
    domain: str

    @classmethod
    @abstractmethod
    def matches(cls, domain: str) -> bool:
        pass

    @abstractmethod
    async def shorten(self, url: str, api_key: str) -> str:
        pass

    async def _request(self, method: str, url: str, **kwargs):
        kwargs.setdefault("timeout", REQUEST_TIMEOUT_SECONDS)
        # A shortener API has no reason to redirect; following one would let a
        # provider forward custom headers (X-API-Key) to another host.
        kwargs.setdefault("allow_redirects", False)
        response = await self.session.request(method, url, **kwargs)
        if str(response.headers.get(CHALLENGE_HEADER, "")).lower() == "challenge":
            logger.error(
                "URL shortener returned a Cloudflare challenge page; browser "
                "impersonation cannot solve it, so a JS-capable client is required."
            )
        return response


class LinkvertisePlugin(ShortenerPlugin):
    @classmethod
    def matches(cls, domain: str) -> bool:
        return "linkvertise" in domain.lower()

    async def shorten(self, url: str, api_key: str) -> str:
        encoded_url = quote(b64encode(url.encode("utf-8")))
        key = quote(api_key, safe="")
        return choice([
            f"https://link-to.net/{key}/{random() * 1000}/dynamic?r={encoded_url}",
            f"https://up-to-down.net/{key}/{random() * 1000}/dynamic?r={encoded_url}",
            f"https://direct-link.net/{key}/{random() * 1000}/dynamic?r={encoded_url}",
            f"https://file-link.net/{key}/{random() * 1000}/dynamic?r={encoded_url}",
        ])


class BitlyPlugin(ShortenerPlugin):
    @classmethod
    def matches(cls, domain: str) -> bool:
        return _matches_host(domain, "bitly.com")

    async def shorten(self, url: str, api_key: str) -> str:
        response = await self._request(
            "POST",
            "https://api-ssl.bit.ly/v4/shorten",
            json={"long_url": url},
            headers={"Authorization": f"Bearer {api_key}"},
        )
        if response.status_code in {200, 201}:
            return _normalize_link(_json_dict(response).get("link", "")) or url
        return url


class OuoIoPlugin(ShortenerPlugin):
    @classmethod
    def matches(cls, domain: str) -> bool:
        return _matches_host(domain, "ouo.io")

    async def shorten(self, url: str, api_key: str) -> str:
        # Ouo has no documented header auth: the key is a path segment.
        response = await self._request(
            "GET",
            f"https://ouo.io/api/{quote(api_key, safe='')}?s={quote(url, safe='')}",
        )
        if response.status_code == 200:
            return _normalize_link(response.text) or url
        return url


class CuttLyPlugin(ShortenerPlugin):
    @classmethod
    def matches(cls, domain: str) -> bool:
        return _matches_host(domain, "cutt.ly")

    async def shorten(self, url: str, api_key: str) -> str:
        response = await self._request(
            "GET",
            f"https://cutt.ly/api/api.php?short={quote(url, safe='')}",
            headers={"X-API-Key": api_key},
        )
        if response.status_code == 200:
            payload = _json_dict(response).get("url")
            if isinstance(payload, dict) and payload.get("status") == 7:
                return _normalize_link(payload.get("shortLink", "")) or url
        return url


class GenericShortenerPlugin(ShortenerPlugin):
    @classmethod
    def matches(cls, domain: str) -> bool:
        return True

    async def shorten(self, url: str, api_key: str) -> str:
        # Accept a configured value with or without a scheme.
        host, port, _notes = normalise_host(self.domain)
        if not host or not is_valid_host(host):
            logger.warning("URL_SHORTENER_SITE has no usable host; skipping shortening.")
            return url
        netloc = f"{host}:{port}" if port else host
        response = await self._request(
            "GET",
            f"https://{netloc}/api?api={quote(api_key, safe='')}&url={quote(url, safe='')}",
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
        self._active = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()

    def _get_plugin_class(self, domain: str) -> type[ShortenerPlugin]:
        # Order matters only for the explicit providers; Generic matches all.
        for plugin_class in (LinkvertisePlugin, BitlyPlugin, OuoIoPlugin, CuttLyPlugin):
            if plugin_class.matches(domain):
                return plugin_class
        return GenericShortenerPlugin

    def begin_close(self) -> None:
        """Mark the system closed synchronously, before any awaited close."""
        self._closed = True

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
                # Construction is local (no network) and the session is owned
                # until aclose(), so no thread offload is needed.
                session = AsyncSession(impersonate="chrome")
                plugin = self._get_plugin_class(site)()
                plugin.session = session
                plugin.domain = site
                self.session = session
                self.plugin = plugin
                self.ready = True
                return True
            except Exception as e:
                if session is not None:
                    try:
                        await session.close()
                    except Exception as close_error:
                        logger.debug(
                            "Failed to close shortener session after init failure: "
                            f"{type(close_error).__name__}"
                        )
                logger.error(f"Failed to initialize ShortenerSystem: {e}", exc_info=True)
                return False

    async def short_url(self, url: str) -> str:
        if self._closed or not self.ready or self.plugin is None:
            return url

        async with self._lock:
            plugin = self.plugin
            if self._closed or plugin is None:
                return url
            self._active += 1
            self._idle.clear()

        try:
            result = await plugin.shorten(url, getattr(Var, "URL_SHORTENER_API_KEY", ""))
        except Exception as e:
            # Provider errors can embed the request URL (and its API key).
            logger.error(f"Shortener {type(plugin).__name__} failed: {type(e).__name__}")
            return url
        finally:
            async with self._lock:
                self._active -= 1
                if self._active == 0:
                    self._idle.set()
        return result if isinstance(result, str) and result else url

    async def aclose(self) -> None:
        """Close the owned session once; later shorten calls return the input."""
        self.begin_close()
        # Wait for in-flight requests so the session is not closed under one.
        async with self._lock:
            self.ready = False
            self.plugin = None
            session = self.session
        if session is None:
            return
        await self._idle.wait()
        async with self._close_lock:
            if self.session is not session:
                return
            try:
                await session.close()
            except asyncio.CancelledError:
                # Keep the reference: a later aclose() retries.
                raise
            except Exception as e:
                logger.error(f"Failed to close shortener session: {type(e).__name__}")
                return
            self.session = None


_system = ShortenerSystem()


async def shorten(url: str) -> str:
    if not _system.ready:
        await _system.initialize()
    return await _system.short_url(url)


def begin_close_shortener() -> None:
    _system.begin_close()


async def close_shortener() -> None:
    await _system.aclose()
