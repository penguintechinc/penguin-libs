"""Offline self-tests for penguin_pytest.infra.supply_chain."""

from __future__ import annotations

from pathlib import Path

import pytest

from penguin_pytest.infra import (
    check_coverage_ratchet,
    check_gate_masking,
    check_module_boundaries,
    check_no_stubs,
    check_pinned_deps,
    check_python_ast_guards,
)

_SHA40 = "a" * 40
_SHA64 = "b" * 64


def test_check_gate_masking_clean_and_violations(tmp_path: Path) -> None:
    """Detects masked commands, missing pipefail, unpruned finds, and zero-file repos."""
    assert not check_gate_masking(tmp_path).passed

    (tmp_path / "Makefile").write_text("test:\n\tpython3 -m pytest\n", encoding="utf-8")
    script = tmp_path / "check.sh"
    script.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\nfind . -path ./.worktrees -prune -o -print\n",
        encoding="utf-8",
    )
    assert check_gate_masking(tmp_path).passed

    (tmp_path / "bad.mk").write_text("lint:\n\truff check . || true\n", encoding="utf-8")
    (tmp_path / "bad.sh").write_text("#!/usr/bin/env bash\nfind . -name '*.py'\n", encoding="utf-8")
    (tmp_path / "wt_ok" / ".worktrees").mkdir(parents=True)
    (tmp_path / "wt_ok" / ".worktrees" / "ignored.sh").write_text("echo x || :\n", encoding="utf-8")
    report = check_gate_masking(tmp_path)
    assert not report.passed
    assert {c.name for c in report.failed_checks} == {
        "gate-no-masking",
        "gate-shell-pipefail",
        "gate-pruned-finds",
    }


def test_check_no_stubs_allowlist_and_violations(tmp_path: Path) -> None:
    """Requires allowlist entries with issue refs and fails on zero files or unapproved stubs."""
    assert not check_no_stubs(tmp_path).passed

    src = tmp_path / "src"
    src.mkdir()
    ok_stub = "TO" + "DO: finish later #123"
    bad_stub = "FIX" + "ME: broken path"
    rs_stub = "to" + "do!()"
    (src / "a.py").write_text(f"# {ok_stub}\n", encoding="utf-8")
    (src / "b.py").write_text("x = 1\n", encoding="utf-8")

    ok_report = check_no_stubs(tmp_path, allowlist=["src/a.py #123"], source_dirs=["src"])
    assert ok_report.passed, ok_report.to_table()
    assert ok_report.checks[0].details["allowlisted"] == 1

    # Allowlist without issue ref does NOT exempt a line without an issue ref
    (src / "c.py").write_text(f"# {bad_stub}\n", encoding="utf-8")
    (src / "d.rs").write_text(f"fn f() {{ {rs_stub}; }}\n", encoding="utf-8")
    bad_report = check_no_stubs(tmp_path, allowlist=["src/c.py"], source_dirs=["src"])
    assert not bad_report.passed
    assert len(bad_report.checks[0].details["violations"]) >= 2


def test_check_pinned_deps_clean_and_violations(tmp_path: Path) -> None:
    """Checks pinned Docker FROM, manifest image tags, and GitHub Action SHAs."""
    assert not check_pinned_deps(tmp_path).passed

    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text(
        f"""\
jobs:
  build:
    steps:
      - uses: ./local-action
      - uses: actions/checkout@{_SHA40}
      - uses: docker://alpine:3.21@sha256:{_SHA64}
""",
        encoding="utf-8",
    )
    (tmp_path / "Dockerfile").write_text(
        f"FROM python:3.13-slim@sha256:{_SHA64} AS b\nFROM b\n",
        encoding="utf-8",
    )
    assert check_pinned_deps(tmp_path).passed

    (wf / "bad.yml").write_text(
        """\
jobs:
  bad:
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python
      - uses: docker://alpine:latest
""",
        encoding="utf-8",
    )
    (tmp_path / "deploy.yaml").write_text("image: ghcr.io/org/app:latest\n", encoding="utf-8")
    (tmp_path / "Dockerfile.bad").write_text("FROM python:3.13-slim\n", encoding="utf-8")
    report = check_pinned_deps(tmp_path)
    assert not report.passed
    assert {c.name for c in report.failed_checks} == {
        "pinned-container-images",
        "pinned-github-actions",
    }


def test_check_python_ast_guards_and_module_boundaries(tmp_path: Path) -> None:
    """AST checks detect blocking calls in async def, raw logging, syntax errors, and boundaries."""
    assert not check_python_ast_guards(tmp_path).passed
    assert not check_module_boundaries(tmp_path, {}).passed
    assert not check_module_boundaries(tmp_path, {"src/domain": ["infra"]}).passed

    domain = tmp_path / "src" / "domain"
    infra = tmp_path / "src" / "infra"
    domain.mkdir(parents=True)
    infra.mkdir(parents=True)
    (infra / "db.py").write_text("def query():\n    return 1\n", encoding="utf-8")
    (domain / "service.py").write_text(
        "async def ok():\n    return 42\n",
        encoding="utf-8",
    )
    assert check_python_ast_guards(tmp_path).passed
    assert check_module_boundaries(tmp_path, {"src/domain": ["src.infra"]}).passed

    (domain / "bad.py").write_text(
        "import logging\nimport time\nfrom ..infra import db\n"
        "async def slow():\n    time.sleep(1)\n    print('hi')\n    logging.basicConfig()\n",
        encoding="utf-8",
    )
    (domain / "broken.py").write_text("def broken(:\n", encoding="utf-8")
    ast_rep = check_python_ast_guards(tmp_path)
    assert not ast_rep.passed
    assert {"ast-parse", "ast-no-blocking-in-async", "ast-no-raw-logging"}.issubset(
        {c.name for c in ast_rep.failed_checks}
    )

    bound_rep = check_module_boundaries(tmp_path, {"src/domain": ["src.infra"]})
    assert not bound_rep.passed
    assert {"module-boundaries", "module-boundaries-parse"}.issubset(
        {c.name for c in bound_rep.failed_checks}
    )


def test_check_coverage_ratchet(tmp_path: Path) -> None:
    """Two-tier coverage ratchet checks floor, immutable baseline, and branch percentage."""
    baseline = tmp_path / ".coverage-floor"
    baseline.write_text("92.0\n", encoding="utf-8")

    up = check_coverage_ratchet(95.5, baseline_path=baseline, min_floor=90.0, branch_pct=93.0)
    assert up.passed, up.to_table()
    b_check = next(c for c in up.checks if c.name == "coverage-baseline")
    assert b_check.details["eligible_to_tighten"] is True
    assert baseline.read_text(encoding="utf-8").strip() == "92.0"

    eq = check_coverage_ratchet(92.0, baseline_path=baseline)
    assert eq.passed
    assert (
        next(c for c in eq.checks if c.name == "coverage-baseline").details["eligible_to_tighten"]
        is False
    )

    reg = check_coverage_ratchet(91.0, baseline_path=baseline, min_floor=90.0, branch_pct=88.0)
    assert not reg.passed
    assert {c.name for c in reg.failed_checks} == {"coverage-baseline", "coverage-branch"}

    low = check_coverage_ratchet(85.0, min_floor=90.0)
    assert not low.passed

    assert not check_coverage_ratchet(95.0, baseline_path=tmp_path / "missing").passed
    bad_base = tmp_path / "bad-floor"
    bad_base.write_text("not-a-number\n", encoding="utf-8")
    assert not check_coverage_ratchet(95.0, baseline_path=bad_base).passed

    with pytest.raises(ValueError, match="numeric"):
        check_coverage_ratchet(True)
    with pytest.raises(ValueError, match=r"\[0, 100\]"):
        check_coverage_ratchet(101.0)
