"""Offline self-tests for penguin_pytest.infra.runner_routing."""

from __future__ import annotations

from pathlib import Path

from penguin_pytest.infra import check_workflow_policies


def _write_wf(root: Path, name: str, content: str) -> Path:
    """Write a workflow YAML file under `.github/workflows`."""
    wf_dir = root / ".github" / "workflows"
    wf_dir.mkdir(parents=True, exist_ok=True)
    path = wf_dir / name
    path.write_text(content, encoding="utf-8")
    return path


def test_workflow_policies_pass_valid_dal2alpha_and_main_and_exceptions(tmp_path: Path) -> None:
    """Valid dal2alpha jobs, main/tag jobs, ARM64/PR-image exceptions, and cleanup pass."""
    _write_wf(
        tmp_path,
        "ci.yml",
        """\
on:
  pull_request:
    branches: [release/v1.0.X]
  workflow_dispatch:
jobs:
  unit:
    runs-on:
      group: dal2alpha
    steps:
      - run: python3 -m pytest
  reusable:
    uses: ./.github/workflows/helper.yml
  arm_build:
    runs-on: ubuntu-24.04-arm
    steps:
      - run: cargo build
  pr_image:
    runs-on: ubuntu-latest
    steps:
      - uses: docker/build-push-action@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
  e2e_playwright:
    runs-on:
      group: dal2alpha
    steps:
      - run: npx playwright test
      - if: always()
        run: rm -rf /tmp/playwright-demo
""",
    )
    _write_wf(
        tmp_path,
        "release.yml",
        """\
on:
  push:
    branches: [main]
    tags: ["v*"]
jobs:
  release:
    runs-on: ubuntu-latest
    steps:
      - run: echo publish
""",
    )
    report = check_workflow_policies(tmp_path)
    assert report.passed, report.to_table()
    assert report.total_items_checked > 0


def test_workflow_policies_catch_routing_masking_and_playwright_violations(tmp_path: Path) -> None:
    """Catches hosted non-main jobs, continue-on-error masking, and missing Playwright cleanup."""
    _write_wf(
        tmp_path,
        "bad.yml",
        """\
on: [push, pull_request]
jobs:
  hosted_non_main:
    runs-on: ubuntu-latest
    continue-on-error: true
    steps:
      - name: Run pytest
        continue-on-error: true
        run: python3 -m pytest
  mixed_matrix:
    runs-on: ${{ matrix.os }}
    strategy:
      matrix:
        os: [ubuntu-latest]
    steps:
      - run: echo hi
  bad_expr:
    runs-on: >-
      ${{ github.event_name == 'pull_request' && 'ubuntu-latest' || '{ group: dal2alpha }' }}
    steps:
      - run: echo hi
  custom_label:
    runs-on: my-custom-runner
    steps:
      - run: echo hi
  no_runs_on:
    steps:
      - run: echo hi
  pw_no_cleanup:
    runs-on:
      group: dal2alpha
    steps:
      - run: npx playwright test
""",
    )
    report = check_workflow_policies(
        tmp_path, allow_pr_docker_hosted=False, allow_arm64_hosted=False
    )
    assert not report.passed
    failed = {c.name for c in report.failed_checks}
    assert {
        "workflow-runner-routing",
        "workflow-continue-on-error",
        "workflow-playwright-cleanup",
    }.issubset(failed)
    routing = next(c for c in report.checks if c.name == "workflow-runner-routing")
    assert len(routing.details["violations"]) == 5


def test_workflow_policies_empty_missing_and_parse_errors(tmp_path: Path) -> None:
    """Missing workflows, jobless files, and invalid YAML all fail loudly."""
    assert not check_workflow_policies(tmp_path).passed

    bad_file = _write_wf(tmp_path, "broken.yml", "on: [push\n")
    rep_err = check_workflow_policies(bad_file)
    assert not rep_err.passed
    assert "workflow-parse" in {c.name for c in rep_err.failed_checks}

    jobless = _write_wf(tmp_path, "empty.yml", "on: push\n")
    assert not check_workflow_policies(jobless).passed


def test_workflow_policies_trigger_variants_and_main_guards(tmp_path: Path) -> None:
    """Covers single-string, missing-on, branches-ignore, tag-only, and job-level main guard."""
    missing_on = _write_wf(
        tmp_path,
        "no-on.yml",
        "jobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n",
    )
    assert not check_workflow_policies(missing_on).passed

    main_guard = _write_wf(
        tmp_path,
        "guarded.yml",
        """\
on:
  pull_request:
    branches: [main]
  push:
    branches: [main]
jobs:
  only_main:
    if: github.ref == 'refs/heads/main'
    runs-on: ubuntu-latest
    steps:
      - run: echo hi
""",
    )
    assert check_workflow_policies(main_guard).passed

    ignore_wf = _write_wf(
        tmp_path,
        "ignore.yml",
        """\
on:
  push:
    branches-ignore: [docs]
jobs:
  mixed_dal2:
    runs-on: "${{ contains(github.ref, 'x') && '{ group: dal2alpha }' || 'ubuntu-latest' }}"
    steps:
      - run: echo hi
""",
    )
    assert not check_workflow_policies(ignore_wf).passed

    missing_dir_report = check_workflow_policies(tmp_path / "does-not-exist")
    assert not missing_dir_report.passed

    tag_only = _write_wf(
        tmp_path,
        "tags.yml",
        """\
on:
  push:
    tags: ["v*"]
jobs:
  pub:
    runs-on: ubuntu-latest
    steps:
      - run: echo release
""",
    )
    assert check_workflow_policies(tag_only).passed

    pr_branch_non_main = _write_wf(
        tmp_path,
        "pr-rel.yml",
        """\
on:
  pull_request:
    branches-ignore: [wip]
jobs:
  test:
    runs-on:
      group: dal2alpha
    steps:
      - name: Lint
        run: ruff check .
      - run: echo ok
""",
    )
    assert check_workflow_policies(pr_branch_non_main).passed
