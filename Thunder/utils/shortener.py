"""URL shortener plugins: one per provider, chosen by the configured site.

``shorten`` returns the original URL when no plugin matches or the provider
fails, so a broken shortener never breaks link generation.
"""

import asyncio
from abc import ABC, abstractmethod
from base64 import b64encode
from random import choice, random
from typing import Any, Literal
from urllib.parse import quote

from curl_cffi.requests import AsyncSession

from Thunder.utils.logger import logger
from Thunder.vars import Var

REQUEST_TIMEOUT_SECONDS = 10
CHALLENGE_HEADER = "cf-mitigated"


def _looks_like_link(value: str) -> bool:
    return value.startswith(("http://", "https://"))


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

    async def _request(self, method: Literal["GET", "POST"], url: str, **kwargs):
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
        return choice([
            f"https://link-to.net/{api_key}/{random() * 1000}/dynamic?r={encoded_url}",
            f"https://up-to-down.net/{api_key}/{random() * 1000}/dynamic?r={encoded_url}",
            f"https://direct-link.net/{api_key}/{random() * 1000}/dynamic?r={encoded_url}",
            f"https://file-link.net/{api_key}/{random() * 1000}/dynamic?r={encoded_url}",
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
            return (response.json() or {}).get("link") or url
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
            text = (response.text or "").strip()
            if _looks_like_link(text):
                return text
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
            payload = (response.json() or {}).get("url") or {}
            if payload.get("status") == 7 and payload.get("shortLink"):
                return payload["shortLink"]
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
            return (response.json() or {}).get("shortenedUrl") or url
        return url


class ShortenerSystem:
    def __init__(self):
        self.session: AsyncSession | None = None
        self.plugin: ShortenerPlugin | None = None
        self.ready = False
        self._closed = False
        self._init_lock = asyncio.Lock()
        self._lock = asyncio.Lock()

    def _get_plugin_class(self, domain: str) -> type[ShortenerPlugin]:
        for plugin_class in ShortenerPlugin.__subclasses__():
            if plugin_class.matches(domain):
                return plugin_class

        return GenericShortenerPlugin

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

        async with self._init_lock:
            # Another caller may have initialized while this one waited.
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
                return await plugin.shorten(url, Var.URL_SHORTENER_API_KEY)
            except Exception as e:
                # Provider errors can embed the request URL (and its API key).
                logger.error(f"Shortener {type(plugin).__name__} failed: {type(e).__name__}")
                return url

    async def aclose(self) -> None:
        """Close the owned session once; later shorten calls return the input."""
        self._closed = True
        # Wait for an in-flight request so the session is not closed under it.
        async with self._lock:
            self.ready = False
            session, self.session = self.session, None
            self.plugin = None
        if session is not None:
            try:
                await session.close()
            except Exception as e:
                logger.error(f"Failed to close shortener session: {type(e).__name__}")


_system = ShortenerSystem()


async def shorten(url: str) -> str:
    if not _system.ready:
        await _system.initialize()
    return await _system.short_url(url)


async def close_shortener() -> None:
    await _system.aclose()
