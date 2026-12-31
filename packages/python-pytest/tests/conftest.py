"""Register penguin_pytest fixtures for the package's own test suite."""

from __future__ import annotations

from importlib.metadata import entry_points

pytest_plugins: list[str] = [
    "penguin_pytest.asgi",
    "penguin_pytest.grpc",
    "penguin_pytest.dal",
    "penguin_pytest.flask",
]

if not any(ep.name == "penguin_pytest" for ep in entry_points(group="pytest11")):
    pytest_plugins.append("penguin_pytest.core.plugin")
