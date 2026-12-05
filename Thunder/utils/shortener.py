"""URL shortener plugins: one per provider, chosen by the configured site.

``shorten`` returns the original URL when no plugin matches or the provider
fails, so a broken shortener never breaks link generation.
"""

import asyncio
from abc import ABC, abstractmethod
from base64 import b64encode
from random import choice, random
from typing import Any
from urllib.parse import quote

import cloudscraper

from Thunder.utils.logger import logger
from Thunder.vars import Var

REQUEST_TIMEOUT_SECONDS = 10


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
        response = await asyncio.to_thread(
            self.session.post,
            "https://api-ssl.bit.ly/v4/shorten",
            json={"long_url": url},
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if response.status_code == 200:
            return response.json()["link"]
        return url


class OuoIoPlugin(ShortenerPlugin):
    @classmethod
    def matches(cls, domain: str) -> bool:
        return "ouo.io" in domain

    async def shorten(self, url: str, api_key: str) -> str:
        response = await asyncio.to_thread(
            self.session.get, f"http://ouo.io/api/{api_key}?s={url}",
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if response.status_code == 200 and response.text:
            return response.text
        return url


class CuttLyPlugin(ShortenerPlugin):
    @classmethod
    def matches(cls, domain: str) -> bool:
        return "cutt.ly" in domain

    async def shorten(self, url: str, api_key: str) -> str:
        response = await asyncio.to_thread(
            self.session.get, f"http://cutt.ly/api/api.php?key={api_key}&short={url}",
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if response.status_code == 200:
            return response.json()["url"]["shortLink"]
        return url


class GenericShortenerPlugin(ShortenerPlugin):
    @classmethod
    def matches(cls, domain: str) -> bool:
        return True

    async def shorten(self, url: str, api_key: str) -> str:
        # Accept a configured value with or without a scheme.
        host = self.domain.split("://", 1)[-1].rstrip("/")
        response = await asyncio.to_thread(
            self.session.get, f"https://{host}/api?api={api_key}&url={quote(url)}",
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if response.status_code == 200:
            return response.json().get("shortenedUrl", url)
        return url


class ShortenerSystem:
    def __init__(self):
        self.session = None
        self.plugin: ShortenerPlugin | None = None
        self.ready = False
        self._lock = asyncio.Lock()

    def _get_plugin_class(self, domain: str) -> type[ShortenerPlugin]:
        for plugin_class in ShortenerPlugin.__subclasses__():
            if plugin_class.matches(domain):
                return plugin_class

        return GenericShortenerPlugin

    async def initialize(self) -> bool:
        if self.ready:
            return True

        if not (getattr(Var, "SHORTEN_ENABLED", False) or
                getattr(Var, "SHORTEN_MEDIA_LINKS", False)):
            return False

        site = getattr(Var, "URL_SHORTENER_SITE", "")
        api_key = getattr(Var, "URL_SHORTENER_API_KEY", "")

        if not (site and api_key):
            return False

        try:
            self.session = await asyncio.to_thread(
                cloudscraper.create_scraper,
                browser={
                    'browser': 'chrome',
                    'platform': 'windows',
                    'desktop': True,
                    'mobile': False
                },
                delay=1
            )

            plugin_class = self._get_plugin_class(site)
            self.plugin = plugin_class()
            self.plugin.session = self.session
            self.plugin.domain = site
            self.ready = True
            return True
        except Exception as e:
            logger.error(f"Failed to initialize ShortenerSystem: {e}", exc_info=True)
            return False

    async def short_url(self, url: str) -> str:
        if not self.ready or self.plugin is None:
            return url

        async with self._lock:
            try:
                return await self.plugin.shorten(url, Var.URL_SHORTENER_API_KEY)
            except Exception as e:
                logger.error(f"Error shortening URL {url}: {e}", exc_info=True)
                return url


_system = ShortenerSystem()


async def shorten(url: str) -> str:
    if not _system.ready:
        await _system.initialize()
    return await _system.short_url(url)
