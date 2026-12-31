"""Shared pytest fixtures and standardized test framework for PenguinTech."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from penguin_pytest import api, core, infra, mocks, standard_tests, web_cli
from penguin_pytest.asgi import asgi_http_scope, asgi_ok_app, asgi_send_collector
from penguin_pytest.grpc import grpc_handler_call_details, mock_grpc_module

if TYPE_CHECKING:
    from penguin_pytest.dal import dal_db, sqlite_engine, users_posts_engine
    from penguin_pytest.flask import flask_app, flask_client

__version__ = "0.1.0"

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "dal_db": ("penguin_pytest.dal", "dal_db"),
    "sqlite_engine": ("penguin_pytest.dal", "sqlite_engine"),
    "users_posts_engine": ("penguin_pytest.dal", "users_posts_engine"),
    "flask_app": ("penguin_pytest.flask", "flask_app"),
    "flask_client": ("penguin_pytest.flask", "flask_client"),
}


def __getattr__(name: str) -> Any:
    """Lazily import optional DAL and Flask fixture re-exports (PEP 562)."""
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = importlib.import_module(module_name)
    return getattr(module, attr_name)


__all__ = [
    "__version__",
    "api",
    "asgi_http_scope",
    "asgi_ok_app",
    "asgi_send_collector",
    "core",
    "dal_db",
    "flask_app",
    "flask_client",
    "grpc_handler_call_details",
    "infra",
    "mock_grpc_module",
    "mocks",
    "sqlite_engine",
    "standard_tests",
    "users_posts_engine",
    "web_cli",
]
