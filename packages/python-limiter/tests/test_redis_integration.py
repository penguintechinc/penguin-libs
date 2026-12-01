"""Real-Redis integration tests for RedisStorage.

Run only when ``REDIS_URL`` is set (CI provides a Redis service container);
unit tests use fakeredis[lua].  Skipped otherwise, never silently passed.
"""

from __future__ import annotations

import os
import time
import uuid

import pytest

REDIS_URL = os.environ.get("REDIS_URL")

pytestmark = pytest.mark.skipif(not REDIS_URL, reason="REDIS_URL not set")


@pytest.fixture()
def storage():  # type: ignore[no-untyped-def]
    """RedisStorage bound to a real server with a unique key prefix."""
    import redis

    from penguin_limiter.storage.redis_store import RedisStorage

    client = redis.Redis.from_url(REDIS_URL)  # type: ignore[arg-type]
    prefix = f"it_{uuid.uuid4().hex}"
    yield RedisStorage(client, key_prefix=prefix)
    for k in client.scan_iter(f"{prefix}:*"):
        client.delete(k)


def test_ping(storage) -> None:  # type: ignore[no-untyped-def]
    assert storage.ping() is True


def test_fixed_window_lua(storage) -> None:  # type: ignore[no-untyped-def]
    assert storage.increment("k", 60) == 1
    assert storage.increment("k", 60) == 2
    assert storage.get("k") == 2


def test_sliding_window_lua(storage) -> None:  # type: ignore[no-untyped-def]
    now = time.time()
    assert storage.add_timestamp("s", now - 100, 10) == 1
    assert storage.add_timestamp("s", now, 10) == 1
    assert len(storage.get_timestamps("s")) == 1


def test_token_state_roundtrip(storage) -> None:  # type: ignore[no-untyped-def]
    assert storage.get_token_state("t") == (-1.0, 0.0)
    storage.set_token_state("t", 3.5, 100.0, 60)
    assert storage.get_token_state("t") == (3.5, 100.0)
