"""GitHub Actions runner-routing, masking, and Playwright cleanup auditor.

Ports `admin/scripts/audit-runner-routing.sh` to YAML-aware Python while
checking for `continue-on-error: true` masking test/security steps and missing
`/tmp/playwright-*` cleanup steps with `if: always()`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport

_HOSTED_LABEL_RE = re.compile(r"\b(?:ubuntu|macos|windows)-[A-Za-z0-9._-]+")
_ARM64_HOSTED_RE = re.compile(r"\b(?:ubuntu|windows)-[0-9.]+-arm[A-Za-z0-9._]*")
_DAL2ALPHA_RE = re.compile(r"""group["'\s]*:\s*["']?dal2alpha(?:[^A-Za-z0-9_-]|$)""")
_MAIN_GUARD_RE = re.compile(r"""refs/heads/main|base_ref\s*==\s*["']main["']""")
_PR_HOSTED_EXPR_RE = re.compile(r"""event_name\s*==\s*["']pull_request["']""")
_IMAGE_BUILD_RE = re.compile(r"docker/build-push-action|\bdocker\s+build\b|\bbuildx\b|\bbuildkit\b")
_GATED_STEP_RE = re.compile(
    r"\b(?:test|pytest|lint|ruff|mypy|bandit|semgrep|trivy|gitleaks|audit|"
    r"security|check|gate|coverage|clippy|cargo|go\s+test|hadolint|playwright)\b",
    re.IGNORECASE,
)
_PLAYWRIGHT_CLEANUP_RE = re.compile(r"rm\s+-[A-Za-z]*r[A-Za-z]*f?\s+['\"]?/tmp/playwright-")


def _discover_workflows(target: Path) -> list[Path]:
    """Locate workflow YAML files from a repo root, workflows dir, or file path."""
    if target.is_file():
        return [target]
    wf_dir = target / ".github" / "workflows"
    search_dir = wf_dir if wf_dir.is_dir() else target
    if not search_dir.is_dir():
        return []
    return sorted(p for p in search_dir.iterdir() if p.is_file() and p.suffix in {".yml", ".yaml"})


def _extract_on_section(raw: Mapping[Any, Any]) -> Any:
    """Retrieve the workflow `on` trigger section despite YAML 1.1 boolean parsing."""
    if "on" in raw:
        return raw["on"]
    return raw.get(True)


def _is_non_main_reachable(on_section: Any) -> tuple[bool, bool]:
    """Return `(non_main_reachable, has_pull_request)` for a workflow trigger block."""
    if on_section is None:
        return True, False
    if isinstance(on_section, str):
        non_main = on_section in {
            "push",
            "pull_request",
            "pull_request_target",
            "workflow_dispatch",
            "merge_group",
            "workflow_call",
        }
        return non_main, on_section == "pull_request"
    if isinstance(on_section, list):
        events = {str(item) for item in on_section}
        non_main = bool(
            events
            & {
                "push",
                "pull_request",
                "pull_request_target",
                "workflow_dispatch",
                "merge_group",
                "workflow_call",
            }
        )
        return non_main, "pull_request" in events
    if not isinstance(on_section, Mapping):
        return True, False

    events = {str(k) for k in on_section}
    has_pr = "pull_request" in events
    if events & {"workflow_dispatch", "merge_group", "workflow_call"}:
        return True, has_pr

    for ev_name in ("pull_request", "pull_request_target"):
        if ev_name not in on_section:
            continue
        cfg = on_section[ev_name]
        if not isinstance(cfg, Mapping) or "branches-ignore" in cfg or "branches" not in cfg:
            return True, has_pr
        branches = cfg.get("branches")
        if not isinstance(branches, list) or any(str(b) != "main" for b in branches):
            return True, has_pr

    if "push" in on_section:
        cfg = on_section["push"]
        if not isinstance(cfg, Mapping):
            return True, has_pr
        if "branches-ignore" in cfg:
            return True, has_pr
        has_branches = "branches" in cfg
        has_tags = "tags" in cfg
        if not has_branches and not has_tags:
            return True, has_pr
        if has_branches:
            branches = cfg.get("branches")
            if not isinstance(branches, list) or any(str(b) != "main" for b in branches):
                return True, has_pr

    return False, has_pr


def _stringify_runs_on(runs_on: Any, job: Mapping[str, Any]) -> str:
    """Flatten a job's `runs-on` value and referenced matrix values into text."""
    if isinstance(runs_on, Mapping):
        parts = [f"{k}: {v}" for k, v in runs_on.items()]
        text = " ".join(parts)
    elif isinstance(runs_on, list):
        text = " ".join(str(item) for item in runs_on)
    elif runs_on is None:
        text = ""
    else:
        text = str(runs_on)

    matrix_refs = re.findall(r"matrix\.([A-Za-z0-9_-]+)", text)
    if matrix_refs:
        strategy = job.get("strategy")
        matrix = strategy.get("matrix") if isinstance(strategy, Mapping) else None
        if isinstance(matrix, Mapping):
            for key in matrix_refs:
                if key in matrix:
                    text = f"{text} {matrix[key]}"
    return text


def _has_dal2alpha_group(runs_on: Any, runs_on_text: str) -> bool:
    """Return True when `runs-on` routes to the self-hosted `dal2alpha` group."""
    if isinstance(runs_on, Mapping) and str(runs_on.get("group", "")) == "dal2alpha":
        return True
    return bool(_DAL2ALPHA_RE.search(runs_on_text))


def _check_job_routing(
    rel: str,
    job_id: str,
    job: Mapping[str, Any],
    *,
    non_main: bool,
    has_pr: bool,
    allow_pr_docker_hosted: bool,
    allow_arm64_hosted: bool,
) -> str | None:
    """Evaluate one workflow job against runner-routing policy, returning error or None."""
    if "runs-on" not in job or job.get("runs-on") is None:
        if "uses" in job:
            return None
        return f"{rel} job {job_id!r}: missing runs-on"

    runs_on = job.get("runs-on")
    runs_text = _stringify_runs_on(runs_on, job)
    job_if = str(job.get("if", ""))
    job_blob = yaml.safe_dump(dict(job))

    hosted = bool(_HOSTED_LABEL_RE.search(runs_text))
    stripped_arm = _ARM64_HOSTED_RE.sub("", runs_text)
    hosted_non_arm = bool(_HOSTED_LABEL_RE.search(stripped_arm))
    arm_ok = allow_arm64_hosted and hosted and not hosted_non_arm
    img_build = bool(_IMAGE_BUILD_RE.search(job_blob))
    pr_img_ok = allow_pr_docker_hosted and img_build and hosted and has_pr
    exc_ok = arm_ok or pr_img_ok

    has_grp = _has_dal2alpha_group(runs_on, runs_text)
    runs_main_guard = bool(_MAIN_GUARD_RE.search(runs_text))
    job_main_guard = bool(_MAIN_GUARD_RE.search(job_if))
    pr_hosted_expr = bool(_PR_HOSTED_EXPR_RE.search(runs_text)) and (
        "head.repo.full_name" not in runs_text
    )

    if non_main:
        if has_grp:
            if hosted and not runs_main_guard and not exc_ok:
                return f"{rel} job {job_id!r}: hosted label beside dal2alpha without main/tag guard"
            if hosted and pr_hosted_expr and not pr_img_ok:
                return (
                    f"{rel} job {job_id!r}: expression routes pull_request to hosted label "
                    "without fork guard or PR image-build exception"
                )
        elif hosted:
            if not job_main_guard and not exc_ok:
                return (
                    f"{rel} job {job_id!r}: GitHub-hosted runner reachable from non-main "
                    "(use runs-on: { group: dal2alpha })"
                )
        else:
            return f"{rel} job {job_id!r}: runner is not group dal2alpha ({runs_text})"
    return None


def _is_continue_on_error_true(node: Mapping[str, Any]) -> bool:
    """Return True when a job or step enables `continue-on-error: true`."""
    val = node.get("continue-on-error")
    return val is True or (isinstance(val, str) and val.strip().lower() == "true")


def _check_continue_on_error(rel: str, job_id: str, job: Mapping[str, Any]) -> list[str]:
    """Flag `continue-on-error: true` on jobs or test/security steps."""
    hits: list[str] = []
    if _is_continue_on_error_true(job):
        hits.append(f"{rel} job {job_id!r}: continue-on-error: true masks job failure")
    steps = job.get("steps")
    if isinstance(steps, list):
        for idx, step in enumerate(steps):
            if not isinstance(step, Mapping) or not _is_continue_on_error_true(step):
                continue
            label = str(step.get("name") or step.get("id") or f"step[{idx}]")
            blob = " ".join(str(step.get(k, "")) for k in ("name", "id", "run", "uses"))
            if _GATED_STEP_RE.search(blob):
                hits.append(
                    f"{rel} job {job_id!r} step {label!r}: "
                    "continue-on-error: true masks test/security step"
                )
    return hits


def _uses_playwright(job_id: str, job: Mapping[str, Any]) -> bool:
    """Return True when a job invokes Playwright in its id, name, uses, or run text."""
    if "playwright" in job_id.lower() or "playwright" in str(job.get("name", "")).lower():
        return True
    steps = job.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, Mapping):
                continue
            blob = " ".join(str(step.get(k, "")) for k in ("name", "uses", "run"))
            if "playwright" in blob.lower():
                return True
    return False


def _has_playwright_cleanup(job: Mapping[str, Any]) -> bool:
    """Return True when a Playwright job removes `/tmp/playwright-*` under `if: always()`."""
    steps = job.get("steps")
    if not isinstance(steps, list):
        return False
    for step in steps:
        if not isinstance(step, Mapping):
            continue
        cond = str(step.get("if", ""))
        run_text = str(step.get("run", ""))
        if "always()" in cond and _PLAYWRIGHT_CLEANUP_RE.search(run_text):
            return True
    return False


def check_workflow_policies(
    repo_root: str | Path,
    *,
    allow_pr_docker_hosted: bool = True,
    allow_arm64_hosted: bool = True,
    require_playwright_cleanup: bool = True,
) -> GateReport:
    """Audit GitHub Actions workflows for runner routing, masking, and cleanup.

    Enforces `dal2alpha` routing on non-main jobs, rejects `continue-on-error:
    true` on test/security steps, and verifies `if: always()` Playwright cleanup.
    """
    target = Path(repo_root).resolve()
    workflows = _discover_workflows(target)
    report = GateReport(
        gate="workflow-policies",
        metadata={"target": str(target), "workflows_found": len(workflows)},
    )
    if not workflows:
        report.add(
            CheckResult(
                name="workflow-runner-routing",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"0 GitHub workflow files found under {target}",
            )
        )
        return report

    base = target.parent if target.is_file() else target
    routing_violations: list[str] = []
    mask_violations: list[str] = []
    playwright_violations: list[str] = []
    parse_errors: list[str] = []
    total_jobs = 0
    non_main_files = 0
    playwright_jobs = 0

    for wf_path in workflows:
        rel = wf_path.relative_to(base).as_posix()
        try:
            loaded = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            parse_errors.append(f"{rel}: YAML parse error: {exc}")
            continue
        if not isinstance(loaded, Mapping):
            parse_errors.append(f"{rel}: expected workflow mapping")
            continue
        non_main, has_pr = _is_non_main_reachable(_extract_on_section(loaded))
        if non_main:
            non_main_files += 1
        jobs = loaded.get("jobs")
        if not isinstance(jobs, Mapping):
            continue
        for job_id, job_val in jobs.items():
            if not isinstance(job_val, Mapping):
                continue
            total_jobs += 1
            violation = _check_job_routing(
                rel,
                str(job_id),
                job_val,
                non_main=non_main,
                has_pr=has_pr,
                allow_pr_docker_hosted=allow_pr_docker_hosted,
                allow_arm64_hosted=allow_arm64_hosted,
            )
            if violation is not None:
                routing_violations.append(violation)
            mask_violations.extend(_check_continue_on_error(rel, str(job_id), job_val))
            if require_playwright_cleanup and _uses_playwright(str(job_id), job_val):
                playwright_jobs += 1
                if not _has_playwright_cleanup(job_val):
                    playwright_violations.append(
                        f"{rel} job {job_id!r}: missing `rm -rf /tmp/playwright-*` "
                        "cleanup step with `if: always()`"
                    )

    if parse_errors:
        report.add(
            CheckResult(
                name="workflow-parse",
                status=CheckStatus.ERROR,
                items_checked=len(workflows),
                message="; ".join(parse_errors),
                details={"errors": parse_errors},
            )
        )

    if total_jobs == 0:
        report.add(
            CheckResult(
                name="workflow-runner-routing",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"0 jobs examined across {len(workflows)} workflow file(s)",
            )
        )
        return report

    report.add(
        CheckResult(
            name="workflow-runner-routing",
            status=CheckStatus.FAIL if routing_violations else CheckStatus.PASS,
            items_checked=total_jobs,
            message=(
                f"{len(routing_violations)} routing violation(s): "
                f"{', '.join(routing_violations[:5])}"
                if routing_violations
                else f"files={len(workflows)} non_main={non_main_files} jobs={total_jobs} ok"
            ),
            details={
                "files": len(workflows),
                "non_main_files": non_main_files,
                "jobs": total_jobs,
                "violations": routing_violations,
            },
        )
    )
    report.add(
        CheckResult(
            name="workflow-continue-on-error",
            status=CheckStatus.FAIL if mask_violations else CheckStatus.PASS,
            items_checked=total_jobs,
            message=(
                f"{len(mask_violations)} continue-on-error violation(s): "
                f"{', '.join(mask_violations[:5])}"
                if mask_violations
                else f"0 masked test/security steps across {total_jobs} job(s)"
            ),
            details={"violations": mask_violations},
        )
    )
    if require_playwright_cleanup:
        report.add(
            CheckResult(
                name="workflow-playwright-cleanup",
                status=CheckStatus.FAIL if playwright_violations else CheckStatus.PASS,
                items_checked=playwright_jobs if playwright_jobs > 0 else len(workflows),
                message=(
                    "; ".join(playwright_violations)
                    if playwright_violations
                    else (
                        f"verified cleanup on {playwright_jobs} Playwright job(s)"
                        if playwright_jobs > 0
                        else "no Playwright jobs detected"
                    )
                ),
                details={"playwright_jobs": playwright_jobs, "violations": playwright_violations},
            )
        )
    return report
