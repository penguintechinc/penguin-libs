"""Shared pytest fixtures and standardized test framework for PenguinTech."""

from penguin_pytest import api, core, infra, mocks, standard_tests, web_cli
from penguin_pytest.asgi import asgi_http_scope, asgi_ok_app, asgi_send_collector
from penguin_pytest.dal import dal_db, sqlite_engine, users_posts_engine
from penguin_pytest.flask import flask_app, flask_client
from penguin_pytest.grpc import grpc_handler_call_details, mock_grpc_module

__version__ = "0.1.0"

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
