"""Offline self-tests for penguin_pytest.infra.containers."""

from __future__ import annotations

from pathlib import Path

from penguin_pytest.infra import check_dockerfile, check_dockerfiles_in_repo

_SHA_A = "a" * 64
_SHA_B = "b" * 64


def test_check_dockerfile_passes_pinned_multistage_rootless(tmp_path: Path) -> None:
    """Digest-pinned multi-stage rootless Dockerfile passes all container checks."""
    df = tmp_path / "Dockerfile"
    df.write_text(
        f"""\
# Build stage
FROM python:3.13-slim@sha256:{_SHA_A} AS builder
ARG BUILD_TOKEN
RUN echo build \\
    && true
FROM builder AS runtime
USER appuser
ENV APP_ENV=production
HEALTHCHECK --interval=30s CMD python3 -c "import urllib.request; \\
    urllib.request.urlopen('http://127.0.0.1:8000/healthz')"
ENTRYPOINT ["python3", "-m", "app"]
""",
        encoding="utf-8",
    )
    report = check_dockerfile(df, require_multistage=True)
    assert report.passed, report.to_table()
    assert report.total_items_checked > 0


def test_check_dockerfile_allows_scratch_and_approved_root_exception(tmp_path: Path) -> None:
    """scratch base and explicit `# ROOT EXCEPTION (approved)` marker pass cleanly."""
    df = tmp_path / "Dockerfile.tiny"
    df.write_text(
        '# ROOT EXCEPTION (approved)\nFROM scratch\nCOPY bin /bin\nENTRYPOINT ["/bin"]\n',
        encoding="utf-8",
    )
    report = check_dockerfile(df)
    assert report.passed, report.to_table()


def test_check_dockerfile_catches_all_violations(tmp_path: Path) -> None:
    """Mutable tags, root USER, curl healthcheck, secret ENV/ARG, shell ENTRYPOINT fail."""
    df = tmp_path / "Dockerfile"
    df.write_text(
        f"""\
FROM python:latest AS dup
FROM python:3.13-slim@sha256:{_SHA_B} AS dup
USER root
ARG API_KEY=hardcoded-val
ENV DB_PASSWORD hardcoded-pass
HEALTHCHECK CMD curl -f http://localhost/healthz || exit 1
ENTRYPOINT python3 -m app
""",
        encoding="utf-8",
    )
    report = check_dockerfile(df, require_multistage=True)
    assert not report.passed
    failed = {c.name for c in report.failed_checks}
    assert {
        "dockerfile-pinned-from",
        "dockerfile-non-root",
        "dockerfile-healthcheck-no-curl-wget",
        "dockerfile-no-secret-defaults",
        "dockerfile-multistage-hygiene",
    }.issubset(failed)

    unpinned = tmp_path / "Dockerfile.unpinned"
    unpinned.write_text("FROM python:3.13-slim\n", encoding="utf-8")
    unpinned_rep = check_dockerfile(unpinned, require_multistage=True)
    assert not unpinned_rep.passed
    assert "missing @sha256" in unpinned_rep.checks[0].message


def test_check_dockerfile_missing_and_empty(tmp_path: Path) -> None:
    """Missing or FROM-less Dockerfiles fail loudly with zero items."""
    assert not check_dockerfile(tmp_path / "Dockerfile").passed
    empty = tmp_path / "Dockerfile"
    empty.write_text("# comment only\n", encoding="utf-8")
    assert not check_dockerfile(empty).passed


def test_check_dockerfiles_in_repo_and_pruning(tmp_path: Path) -> None:
    """Repo scan discovers Dockerfiles, prunes .worktrees, and fails when none exist."""
    assert not check_dockerfiles_in_repo(tmp_path).passed

    svc = tmp_path / "services" / "api"
    svc.mkdir(parents=True)
    (svc / "Dockerfile").write_text(
        f"FROM python:3.13-slim@sha256:{_SHA_A}\nUSER appuser\n",
        encoding="utf-8",
    )
    pruned = tmp_path / ".worktrees" / "wt"
    pruned.mkdir(parents=True)
    (pruned / "Dockerfile").write_text("FROM python:latest\n", encoding="utf-8")

    report = check_dockerfiles_in_repo(tmp_path)
    assert report.passed, report.to_table()
    assert report.metadata["dockerfiles"] == ["services/api/Dockerfile"]
