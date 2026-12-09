"""URL shortener plugins: one per provider, chosen by the configured site.

``shorten`` returns the original URL when no plugin matches or the provider
fails, so a broken shortener never breaks link generation.
"""

import asyncio
from abc import ABC, abstractmethod
from base64 import b64encode
from random import choice, random
from typing import Any
from urllib.parse import quote, urlparse

from curl_cffi.requests import AsyncSession

from Thunder.utils.logger import logger
from Thunder.vars import Var

REQUEST_TIMEOUT_SECONDS = 10
CHALLENGE_HEADER = "cf-mitigated"


def _normalize_link(value: str) -> str:
    """Return the first token as an http(s) URL, or an empty string."""
    text = (value or "").strip()
    if not text:
        return ""
    token = text.split()[0]
    if not token.startswith(("http://", "https://")):
        # A scheme-less value is only a host if it looks like one.
        if "." not in token.split("/")[0]:
            return ""
        token = f"https://{token}"
    try:
        parsed = urlparse(token)
    except ValueError:
        return ""
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return token
    return ""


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
        return "linkvertise" in domain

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
        return "bitly.com" in domain

    async def shorten(self, url: str, api_key: str) -> str:
        response = await self._request(
            "POST",
            "https://api-ssl.bit.ly/v4/shorten",
            json={"long_url": url},
            headers={"Authorization": f"Bearer {api_key}"},
        )
        if response.status_code == 200:
            return _normalize_link(_json_dict(response).get("link", "")) or url
        return url


class OuoIoPlugin(ShortenerPlugin):
    @classmethod
    def matches(cls, domain: str) -> bool:
        return "ouo.io" in domain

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
        return "cutt.ly" in domain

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
        host = self.domain.split("://", 1)[-1].rstrip("/")
        response = await self._request(
            "GET",
            f"https://{host}/api?api={quote(api_key, safe='')}&url={quote(url, safe='')}",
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
            try:
                result = await plugin.shorten(url, Var.URL_SHORTENER_API_KEY)
            except Exception as e:
                # Provider errors can embed the request URL (and its API key).
                logger.error(f"Shortener {type(plugin).__name__} failed: {type(e).__name__}")
                return url
            return result if isinstance(result, str) and result else url

    async def aclose(self) -> None:
        """Close the owned session once; later shorten calls return the input."""
        self.begin_close()
        # Wait for an in-flight request so the session is not closed under it.
        async with self._lock:
            self.ready = False
            self.plugin = None
            session = self.session
            if session is None:
                return
        try:
            await session.close()
        except asyncio.CancelledError:
            # Keep the reference: a later aclose() retries the idempotent close.
            raise
        except Exception as e:
            logger.error(f"Failed to close shortener session: {type(e).__name__}")
            return
        async with self._lock:
            if self.session is session:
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
