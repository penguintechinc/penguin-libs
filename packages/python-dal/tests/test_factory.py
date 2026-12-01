"""Tests for create_dal backend dispatch.

Each backend module is swapped for a stub in ``sys.modules`` so the test
asserts routing (class chosen, sync vs async, producer vs consumer, config
passthrough) without needing live services.
"""

from __future__ import annotations

import sys
import types
from unittest.mock import MagicMock

import pytest

from penguin_dal.factory import create_dal


def _stub(monkeypatch: pytest.MonkeyPatch, module: str, *names: str) -> types.ModuleType:
    """Install a stub module exposing a MagicMock class per name."""
    mod = types.ModuleType(module)
    for name in names:
        setattr(mod, name, MagicMock(name=name, return_value=f"{name}-instance"))
    monkeypatch.setitem(sys.modules, module, mod)
    return mod


@pytest.mark.parametrize("backend", ["postgresql", "mysql", "sqlite", "mssql", "firebird"])
def test_database_backends_build_db(monkeypatch: pytest.MonkeyPatch, backend: str) -> None:
    mod = _stub(monkeypatch, "penguin_dal.db", "DB")
    assert create_dal(backend, uri="x") == "DB-instance"
    mod.DB.assert_called_once_with(backend=backend, uri="x")


@pytest.mark.parametrize(
    "backend,module,sync_cls,async_cls",
    [
        ("s3", "penguin_dal.storage.s3", "S3Store", "AsyncS3Store"),
        ("redis", "penguin_dal.cache.redis", "RedisCache", "AsyncRedisCache"),
        ("valkey", "penguin_dal.cache.valkey", "ValkeyCache", "AsyncValkeyCache"),
        ("mongodb", "penguin_dal.document.mongodb", "MongoDAL", "AsyncMongoDAL"),
    ],
)
@pytest.mark.parametrize("is_async", [False, True])
def test_sync_async_variants(
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    module: str,
    sync_cls: str,
    async_cls: str,
    is_async: bool,
) -> None:
    mod = _stub(monkeypatch, module, sync_cls, async_cls)
    expected, other = (async_cls, sync_cls) if is_async else (sync_cls, async_cls)
    assert create_dal(backend, async_=is_async, cfg=1) == f"{expected}-instance"
    getattr(mod, expected).assert_called_once_with(cfg=1)
    getattr(mod, other).assert_not_called()


@pytest.mark.parametrize(
    "backend,module,cls",
    [
        ("nfs", "penguin_dal.storage.nfs", "NFSStore"),
        ("iscsi", "penguin_dal.storage.iscsi", "ISCSIStore"),
        ("memcache", "penguin_dal.cache.memcache", "MemcacheCache"),
    ],
)
def test_single_class_backends(
    monkeypatch: pytest.MonkeyPatch, backend: str, module: str, cls: str
) -> None:
    mod = _stub(monkeypatch, module, cls)
    assert create_dal(backend, cfg=2) == f"{cls}-instance"
    getattr(mod, cls).assert_called_once_with(cfg=2)


@pytest.mark.parametrize(
    "backend,module,producer,consumer",
    [
        ("kafka", "penguin_dal.stream.kafka", "KafkaProducer", "KafkaConsumer"),
        (
            "redis-streams",
            "penguin_dal.stream.redis_streams",
            "RedisStreamProducer",
            "RedisStreamConsumer",
        ),
        (
            "valkey-streams",
            "penguin_dal.stream.valkey_streams",
            "ValkeyStreamProducer",
            "ValkeyStreamConsumer",
        ),
    ],
)
@pytest.mark.parametrize("role", [None, "producer", "consumer"])
def test_stream_roles(
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    module: str,
    producer: str,
    consumer: str,
    role: str | None,
) -> None:
    mod = _stub(monkeypatch, module, producer, consumer)
    kwargs = {"role": role} if role else {}
    expected = consumer if role == "consumer" else producer
    assert create_dal(backend, topic="t", **kwargs) == f"{expected}-instance"
    # role must be consumed by the factory, never forwarded to the backend
    getattr(mod, expected).assert_called_once_with(topic="t")


def test_unknown_backend_lists_valid_options() -> None:
    with pytest.raises(ValueError, match=r"Unknown backend: 'nope'.*postgresql.*mongodb"):
        create_dal("nope")
