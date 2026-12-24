"""Bounded LRU cache whose entries expire a fixed time after they are stored."""

import time
from collections import OrderedDict
from enum import Enum


class _Missing(Enum):
    MISSING = 0


# Miss marker for caches that store None as a real value.
MISSING = _Missing.MISSING


class TTLCache[K, V]:
    __slots__ = ("ttl", "max_items", "_items")

    def __init__(self, ttl: float, max_items: int) -> None:
        self.ttl = ttl
        self.max_items = max_items
        self._items: OrderedDict[K, tuple[float, V]] = OrderedDict()

    def __contains__(self, key: K) -> bool:
        return self.get(key, MISSING) is not MISSING

    def __len__(self) -> int:
        return len(self._items)

    def get[D](self, key: K, default: D) -> V | D:
        entry = self._items.get(key)
        if entry is None:
            return default
        if time.monotonic() >= entry[0]:
            del self._items[key]
            return default
        self._items.move_to_end(key)
        return entry[1]

    def set(self, key: K, value: V) -> None:
        self._items[key] = (time.monotonic() + self.ttl, value)
        self._items.move_to_end(key)
        while len(self._items) > self.max_items:
            self._items.popitem(last=False)

    def pop(self, key: K) -> None:
        self._items.pop(key, None)

    def clear(self) -> None:
        self._items.clear()
