"""Expiry, LRU eviction, and stored-None handling of the shared TTL cache."""
from Thunder.utils import ttl_cache
from Thunder.utils.ttl_cache import MISSING, TTLCache


def test_stored_none_is_distinct_from_a_miss():
    cache: TTLCache[str, None] = TTLCache(60, 4)
    assert cache.get("k", MISSING) is MISSING
    cache.set("k", None)
    assert cache.get("k", MISSING) is None


def test_entries_expire_after_ttl(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(ttl_cache.time, "monotonic", lambda: now[0])
    cache: TTLCache[str, int] = TTLCache(10, 4)
    cache.set("k", 1)
    now[0] = 109.9
    assert cache.get("k", None) == 1
    now[0] = 110.0
    assert cache.get("k", None) is None


def test_oldest_unused_entry_is_evicted_first():
    cache: TTLCache[str, int] = TTLCache(60, 2)
    cache.set("a", 1)
    cache.set("b", 2)
    assert cache.get("a", None) == 1
    cache.set("c", 3)
    assert [cache.get(k, None) for k in ("a", "b", "c")] == [1, None, 3]


def test_pop_and_clear():
    cache: TTLCache[str, int] = TTLCache(60, 4)
    cache.set("a", 1)
    cache.set("b", 2)
    cache.pop("a")
    cache.pop("missing")
    assert cache.get("a", None) is None
    cache.clear()
    assert cache.get("b", None) is None
