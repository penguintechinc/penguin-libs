"""Copy-ready starter templates and profile YAML files for PenguinTech repos.

Exposes ``TEMPLATES_DIR`` so CLI scaffolding and tests can locate starter
``conftest.py``, test files, and validated ``ptf.yaml`` profile configs.
"""

from __future__ import annotations

from pathlib import Path

TEMPLATES_DIR: Path = Path(__file__).parent

__all__ = ["TEMPLATES_DIR"]
