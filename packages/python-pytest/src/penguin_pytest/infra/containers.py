"""Static Dockerfile policy checks for rootless, pinned, secret-free images.

Validates digest-pinned FROM references, non-root USER directives, multi-stage
hygiene, curl/wget-free HEALTHCHECK directives, and zero embedded secret
defaults in ENV or ARG instructions.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport
from penguin_pytest.core.subprocess_runner import DEFAULT_SECRET_KEY_PATTERN

_PRUNED_DIRS = frozenset({".git", ".venv", ".worktrees", "__pycache__", "node_modules", "vendor"})
_DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}$")
_MUTABLE_TAG_RE = re.compile(r":(?:latest|main|master|stable)(?:@|$)", re.IGNORECASE)
_CURL_WGET_RE = re.compile(r"\b(?:curl|wget)\b")
_ROOT_USERS = frozenset({"root", "0", "root:root", "0:0", "root:0", "0:root"})
_ROOT_EXCEPTION_MARKER = "# ROOT EXCEPTION (approved)"


def _parse_dockerfile_instructions(text: str) -> tuple[list[tuple[int, str, str]], bool]:
    """Parse logical Dockerfile instructions joining backslash line continuations.

    Returns a list of `(line_number, INSTRUCTION, arguments)` tuples and whether
    an explicit approved root-exception marker comment is present.
    """
    has_root_exception = _ROOT_EXCEPTION_MARKER in text
    instructions: list[tuple[int, str, str]] = []
    lines = text.splitlines()
    buf = ""
    start_line = 0
    for idx, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not buf:
            start_line = idx
        if stripped.endswith("\\"):
            buf += stripped[:-1] + " "
            continue
        buf += stripped
        parts = buf.split(None, 1)
        instr = parts[0].upper()
        args = parts[1].strip() if len(parts) > 1 else ""
        instructions.append((start_line, instr, args))
        buf = ""
    if buf:
        parts = buf.split(None, 1)
        instructions.append(
            (start_line, parts[0].upper(), parts[1].strip() if len(parts) > 1 else "")
        )
    return instructions, has_root_exception


def _extract_from_image_and_stage(args: str) -> tuple[str, str | None]:
    """Extract the base image reference and optional AS stage name from FROM args."""
    tokens = args.split()
    filtered = [tok for tok in tokens if not tok.startswith("--")]
    if not filtered:
        return "", None
    image = filtered[0]
    stage: str | None = None
    for idx, tok in enumerate(filtered[1:], start=1):
        if tok.upper() == "AS" and idx + 1 < len(filtered):
            stage = filtered[idx + 1].lower()
            break
    return image, stage


def _find_secret_assignments(args: str) -> list[str]:
    """Return names of ENV/ARG variables assigned a non-empty literal default."""
    flagged: list[str] = []
    if "=" not in args:
        parts = args.split(None, 1)
        if len(parts) == 2 and parts[1].strip():
            key, val = parts[0], parts[1].strip().strip('"').strip("'")
            if DEFAULT_SECRET_KEY_PATTERN.search(key) and val:
                flagged.append(key)
        return flagged
    for match in re.finditer(r"([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"]*\"|'[^']*'|[^\s]+)", args):
        key = match.group(1)
        val = match.group(2).strip('"').strip("'")
        if val and DEFAULT_SECRET_KEY_PATTERN.search(key):
            flagged.append(key)
    return flagged


def check_dockerfile(path: str | Path, *, require_multistage: bool = False) -> GateReport:
    """Validate one Dockerfile against rootless, pinning, and hygiene rules.

    Fails loudly when the file is missing or lacks any FROM instruction so
    empty or misdirected scans cannot report green.
    """
    file_path = Path(path).resolve()
    report = GateReport(
        gate=f"dockerfile:{file_path.name}",
        metadata={"path": str(file_path)},
    )
    if not file_path.is_file():
        report.add(
            CheckResult(
                name="dockerfile-exists",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"Dockerfile not found: {file_path}",
            )
        )
        return report

    text = file_path.read_text(encoding="utf-8")
    instructions, has_root_exception = _parse_dockerfile_instructions(text)
    from_entries = [(ln, args) for ln, instr, args in instructions if instr == "FROM"]
    if not from_entries:
        report.add(
            CheckResult(
                name="dockerfile-pinned-from",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"no FROM instructions found in {file_path}",
            )
        )
        return report

    stage_names: set[str] = set()
    dup_stages: list[str] = []
    unpinned: list[str] = []
    stage_users: list[str | None] = []
    current_stage = -1

    for ln, instr, args in instructions:
        if instr == "FROM":
            current_stage += 1
            stage_users.append(None)
            image, stage = _extract_from_image_and_stage(args)
            if not image:
                unpinned.append(f"line {ln}: empty FROM image")
            elif image.lower() != "scratch" and image.lower() not in stage_names:
                if _MUTABLE_TAG_RE.search(image):
                    unpinned.append(f"line {ln}: mutable tag in {image}")
                elif not _DIGEST_RE.search(image):
                    unpinned.append(f"line {ln}: missing @sha256 digest pin in {image}")
            if stage is not None:
                if stage in stage_names:
                    dup_stages.append(f"line {ln}: duplicate stage {stage!r}")
                stage_names.add(stage)
        elif instr == "USER" and current_stage >= 0:
            stage_users[current_stage] = args.strip()

    report.add(
        CheckResult(
            name="dockerfile-pinned-from",
            status=CheckStatus.FAIL if unpinned else CheckStatus.PASS,
            items_checked=len(from_entries),
            message=(
                "; ".join(unpinned)
                if unpinned
                else f"all {len(from_entries)} FROM reference(s) pinned or stage/scratch"
            ),
            details={"unpinned": unpinned},
        )
    )

    final_user = stage_users[-1] if stage_users else None
    is_non_root = final_user is not None and final_user.lower() not in _ROOT_USERS
    if is_non_root or has_root_exception:
        user_msg = (
            f"final stage runs as USER {final_user}"
            if is_non_root
            else "approved root exception comment present"
        )
        user_status = CheckStatus.PASS
    else:
        user_msg = (
            "final stage runs as root or omits USER directive"
            if final_user is None
            else f"final stage sets root USER {final_user!r}"
        )
        user_status = CheckStatus.FAIL
    report.add(
        CheckResult(
            name="dockerfile-non-root",
            status=user_status,
            items_checked=len(stage_users),
            message=user_msg,
            details={"final_user": final_user, "root_exception": has_root_exception},
        )
    )

    healthchecks = [(ln, args) for ln, instr, args in instructions if instr == "HEALTHCHECK"]
    bad_health = [
        f"line {ln}: HEALTHCHECK invokes curl/wget"
        for ln, args in healthchecks
        if _CURL_WGET_RE.search(args)
    ]
    report.add(
        CheckResult(
            name="dockerfile-healthcheck-no-curl-wget",
            status=CheckStatus.FAIL if bad_health else CheckStatus.PASS,
            items_checked=max(1, len(healthchecks)),
            message=(
                "; ".join(bad_health)
                if bad_health
                else f"checked {len(healthchecks)} HEALTHCHECK instruction(s)"
            ),
            details={"violations": bad_health},
        )
    )

    env_arg_lines = [
        (ln, instr, args) for ln, instr, args in instructions if instr in {"ENV", "ARG"}
    ]
    secret_defaults: list[str] = []
    for ln, instr, args in env_arg_lines:
        for key in _find_secret_assignments(args):
            secret_defaults.append(f"line {ln}: {instr} {key} has non-empty default")
    report.add(
        CheckResult(
            name="dockerfile-no-secret-defaults",
            status=CheckStatus.FAIL if secret_defaults else CheckStatus.PASS,
            items_checked=max(1, len(env_arg_lines)),
            message=(
                "; ".join(secret_defaults)
                if secret_defaults
                else f"checked {len(env_arg_lines)} ENV/ARG instruction(s)"
            ),
            details={"violations": secret_defaults},
        )
    )

    hygiene_issues = list(dup_stages)
    if require_multistage and len(from_entries) < 2:
        hygiene_issues.append(f"expected multi-stage build (>=2 FROM), found {len(from_entries)}")
    for ln, instr, args in instructions:
        if instr == "ENTRYPOINT" and not args.lstrip().startswith("["):
            hygiene_issues.append(f"line {ln}: ENTRYPOINT must use exec form JSON array")
    report.add(
        CheckResult(
            name="dockerfile-multistage-hygiene",
            status=CheckStatus.FAIL if hygiene_issues else CheckStatus.PASS,
            items_checked=len(instructions),
            message=(
                "; ".join(hygiene_issues)
                if hygiene_issues
                else f"stages={len(from_entries)} instructions={len(instructions)} ok"
            ),
            details={"stages": len(from_entries), "issues": hygiene_issues},
        )
    )

    return report


def _is_dockerfile_name(name: str) -> bool:
    """Return True when a filename denotes a Dockerfile rather than ignore metadata."""
    return name == "Dockerfile" or name.startswith("Dockerfile.") or name.endswith(".Dockerfile")


def check_dockerfiles_in_repo(
    repo_root: str | Path,
    *,
    require_multistage: bool = False,
) -> GateReport:
    """Discover and validate all Dockerfiles in a repo while pruning ignored trees.

    Fails loudly with zero items examined when no Dockerfiles are discovered.
    """
    root = Path(repo_root).resolve()
    found: list[Path] = []
    if root.is_dir():
        for current, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in _PRUNED_DIRS)
            cur_path = Path(current)
            for fname in sorted(files):
                if _is_dockerfile_name(fname):
                    found.append(cur_path / fname)

    report = GateReport(
        gate="dockerfiles",
        metadata={
            "repo_root": str(root),
            "dockerfiles": [p.relative_to(root).as_posix() for p in found],
        },
    )
    if not found:
        report.add(
            CheckResult(
                name="dockerfiles-discovered",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"0 Dockerfiles found under {root}",
            )
        )
        return report

    for path in found:
        rel = path.relative_to(root).as_posix()
        sub = check_dockerfile(path, require_multistage=require_multistage)
        for check in sub.checks:
            report.add(
                CheckResult(
                    name=f"{rel}:{check.name}",
                    status=check.status,
                    items_checked=check.items_checked,
                    message=check.message,
                    details=check.details,
                    duration_ms=check.duration_ms,
                )
            )
    return report
