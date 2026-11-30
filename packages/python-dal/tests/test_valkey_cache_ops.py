"""Operation-level tests for ValkeyCache and AsyncValkeyCache.

Covers key prefixing, TTL branches, prefix-scan flush across multiple
cursor pages, and MGET/pipeline batching against a mocked client.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, call

import pytest
import valkey
import valkey.asyncio

from penguin_dal.cache.valkey import AsyncValkeyCache, ValkeyCache, ValkeyConfig


@pytest.fixture()
def sync_cache(monkeypatch: pytest.MonkeyPatch) -> tuple[ValkeyCache, MagicMock]:
    """ValkeyCache with prefix ``p:`` over a MagicMock client."""
    client = MagicMock()
    monkeypatch.setattr(valkey, "Valkey", MagicMock(return_value=client))
    return ValkeyCache(ValkeyConfig(prefix="p:")), client


@pytest.fixture()
def async_cache(monkeypatch: pytest.MonkeyPatch) -> tuple[AsyncValkeyCache, AsyncMock]:
    """AsyncValkeyCache with prefix ``p:`` over an AsyncMock client."""
    client = AsyncMock()
    monkeypatch.setattr(valkey.asyncio, "Valkey", MagicMock(return_value=client))
    return AsyncValkeyCache(ValkeyConfig(prefix="p:")), client


class TestSyncValkeyOps:
    def test_set_with_and_without_ttl(self, sync_cache) -> None:  # type: ignore[no-untyped-def]
        cache, client = sync_cache
        cache.set("a", b"1")
        cache.set("b", b"2", ttl=30)
        client.set.assert_called_once_with("p:a", b"1")
        client.setex.assert_called_once_with("p:b", 30, b"2")

    def test_delete_exists_increment(self, sync_cache) -> None:  # type: ignore[no-untyped-def]
        cache, client = sync_cache
        client.exists.return_value = 0
        client.incrby.return_value = 7
        cache.delete("k")
        assert cache.exists("k") is False
        assert cache.increment("k", 3) == 7
        client.delete.assert_called_once_with("p:k")
        client.incrby.assert_called_once_with("p:k", 3)

    def test_flush_all(self, sync_cache) -> None:  # type: ignore[no-untyped-def]
        cache, client = sync_cache
        cache.flush()
        client.flushdb.assert_called_once()

    def test_flush_prefix_pages_until_cursor_zero(self, sync_cache) -> None:  # type: ignore[no-untyped-def]
        cache, client = sync_cache
        client.scan.side_effect = [(5, [b"p:s1"]), (0, [])]
        cache.flush("s")
        assert client.scan.call_args_list == [
            call(0, match="p:s*", count=100),
            call(5, match="p:s*", count=100),
        ]
        client.delete.assert_called_once_with(b"p:s1")
        client.flushdb.assert_not_called()

    def test_get_many(self, sync_cache) -> None:  # type: ignore[no-untyped-def]
        cache, client = sync_cache
        assert cache.get_many([]) == {}
        client.mget.return_value = [b"1", None]
        assert cache.get_many(["a", "b"]) == {"a": b"1", "b": None}
        client.mget.assert_called_once_with(["p:a", "p:b"])

    @pytest.mark.parametrize("ttl", [None, 10])
    def test_set_many(self, sync_cache, ttl: int | None) -> None:  # type: ignore[no-untyped-def]
        cache, client = sync_cache
        cache.set_many({})
        client.pipeline.assert_not_called()
        pipe = client.pipeline.return_value
        cache.set_many({"a": b"1"}, ttl=ttl)
        if ttl is None:
            pipe.set.assert_called_once_with("p:a", b"1")
        else:
            pipe.setex.assert_called_once_with("p:a", ttl, b"1")
        pipe.execute.assert_called_once()

    def test_missing_dependency_message(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(__import__("sys").modules, "valkey", None)
        with pytest.raises(ImportError, match="penguin-dal\\[valkey\\]"):
            ValkeyCache(ValkeyConfig())


@pytest.mark.asyncio
class TestAsyncValkeyOps:
    async def test_set_delete_exists_increment(self, async_cache) -> None:  # type: ignore[no-untyped-def]
        cache, client = async_cache
        client.exists.return_value = 1
        client.incrby.return_value = 2
        await cache.set("a", b"1")
        await cache.set("b", b"2", ttl=5)
        await cache.delete("a")
        assert await cache.exists("a") is True
        assert await cache.increment("a") == 2
        client.set.assert_awaited_once_with("p:a", b"1")
        client.setex.assert_awaited_once_with("p:b", 5, b"2")
        client.delete.assert_awaited_once_with("p:a")

    async def test_flush(self, async_cache) -> None:  # type: ignore[no-untyped-def]
        cache, client = async_cache
        await cache.flush()
        client.flushdb.assert_awaited_once()
        client.scan.side_effect = [(3, [b"p:x"]), (0, [b"p:y"])]
        await cache.flush("x")
        assert client.delete.await_args_list == [call(b"p:x"), call(b"p:y")]

    async def test_get_many(self, async_cache) -> None:  # type: ignore[no-untyped-def]
        cache, client = async_cache
        assert await cache.get_many([]) == {}
        client.mget.return_value = [None]
        assert await cache.get_many(["a"]) == {"a": None}

    @pytest.mark.parametrize("ttl", [None, 9])
    async def test_set_many(self, async_cache, ttl: int | None) -> None:  # type: ignore[no-untyped-def]
        cache, client = async_cache
        await cache.set_many({})
        client.pipeline.assert_not_called()
        pipe = MagicMock()
        pipe.execute = AsyncMock()
        client.pipeline.return_value = pipe
        await cache.set_many({"a": b"1"}, ttl=ttl)
        if ttl is None:
            pipe.set.assert_called_once_with("p:a", b"1")
        else:
            pipe.setex.assert_called_once_with("p:a", ttl, b"1")
        pipe.execute.assert_awaited_once()
