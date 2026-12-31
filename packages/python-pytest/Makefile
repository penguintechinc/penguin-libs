SHELL := /usr/bin/env bash
.SHELLFLAGS := -euo pipefail -c

PYTEST := PYTHONPATH=src python3 -m pytest
RUFF := ruff
MYPY := uv run --no-project --with mypy --with pytest --with types-PyYAML --with flask --with sqlalchemy --python 3.13 mypy
BANDIT := uv run --no-project --with bandit --python 3.13 bandit

.PHONY: test test-sabotage lint typecheck security coverage pre-commit clean

test:
	$(PYTEST) -v tests/

test-sabotage:
	$(PYTEST) -v -m sabotage tests/

lint:
	$(RUFF) check src tests
	$(RUFF) format --check src tests

typecheck:
	$(MYPY) --strict src tests

security:
	$(BANDIT) -c pyproject.toml -r src

coverage:
	PYTHONPATH=src python3 -m coverage run -m pytest -v tests/
	python3 -m coverage report --show-missing --fail-under=90

pre-commit: lint typecheck security coverage

clean:
	rm -rf .pytest_cache .coverage .coverage.* .mypy_cache .ruff_cache dist build
	find src tests -type d -name '__pycache__' -exec rm -rf {} +
	find src tests -type d -name '*.egg-info' -exec rm -rf {} +
