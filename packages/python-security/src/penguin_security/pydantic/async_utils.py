"""Async validation utilities for Pydantic with PyDAL."""

# flake8: noqa: E501

import asyncio
from collections.abc import Callable
from typing import Any, TypeVar

from pydantic import BaseModel

T = TypeVar("T")


async def run_in_threadpool[T](func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """
    Run a blocking function in a thread pool.

    Args:
        func: Blocking function to run
        *args: Positional arguments for the function
        **kwargs: Keyword arguments for the function

    Returns:
        Result of the function
    """
    return await asyncio.to_thread(func, *args, **kwargs)


class AsyncValidator:
    """Registry for async validators that need DB lookups."""

    def __init__(self) -> None:
        """Initialize validator registry."""
        self._validators: dict[str, Callable[..., Any]] = {}

    def register(self, field_name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorator to register async validators.

        Args:
            field_name: Name of the field to validate

        Returns:
            Decorator function
        """

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            self._validators[field_name] = func
            return func

        return decorator

    async def validate_model(
        self, model: BaseModel, db: Any, **context: Any
    ) -> list[dict[str, Any]]:
        """Run all registered validators on a model.

        Args:
            model: Pydantic model instance to validate
            db: PyDAL database instance
            **context: Additional context for validators

        Returns:
            List of error dicts with 'field' and 'message' keys
        """
        errors: list[dict[str, Any]] = []
        for field_name, validator in self._validators.items():
            if hasattr(model, field_name):
                value = getattr(model, field_name)
                try:
                    await validator(db, value, model, **context)
                except ValueError as e:
                    errors.append({"field": field_name, "message": str(e)})
        return errors


async def validate_foreign_key(table: Any, value: int, resource_name: str = "Resource") -> None:
    """Validate foreign key exists in PyDAL table.

    Args:
        table: PyDAL table to check
        value: Foreign key value to validate
        resource_name: Resource name for error message

    Raises:
        ValueError: If foreign key does not exist
    """

    def _check() -> bool:
        return bool(table[value] is not None)

    exists = await run_in_threadpool(_check)
    if not exists:
        raise ValueError(f"{resource_name} with id {value} does not exist")


async def validate_unique_field(
    table: Any, field_name: str, value: Any, exclude_id: int | None = None
) -> None:
    """Validate field uniqueness in PyDAL table.

    Args:
        table: PyDAL table to check
        field_name: Name of field to check for uniqueness
        value: Value to check
        exclude_id: Optional ID to exclude from check (for updates)

    Raises:
        ValueError: If duplicate value found
    """

    def _check() -> Any:
        query = table[field_name] == value
        if exclude_id is not None:
            query &= table.id != exclude_id
        return table(query).select().first()

    existing = await run_in_threadpool(_check)
    if existing:
        raise ValueError(f"{field_name} '{value}' already exists")
