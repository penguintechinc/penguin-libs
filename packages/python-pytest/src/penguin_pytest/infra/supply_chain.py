"""Pure-Python supply-chain, verification integrity, AST, and coverage gates.

Replaces duplicated shell scanners with typed checks for gate masking, stubs,
unpinned dependencies, async blocking calls, module boundaries, and two-tier
coverage ratcheting.
"""

from __future__ import annotations

import ast
import math
import os
import re
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path

from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport

_PRUNED_DIRS = frozenset({".git", ".venv", ".worktrees", "__pycache__", "node_modules", "vendor"})
_TEST_DIRS = frozenset({"test", "tests"})
_MASK_RE = re.compile(r"\|\|\s*(?:true|:)(?:\s|$|;|&|\))")
_FIND_SCAN_RE = re.compile(r"\bfind\s+(?:\.|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|\"[^\"]*\")")
_PIPEFAIL_RE = re.compile(
    r"(?m)^\s*set\s+(?:-[A-Za-z]*e[A-Za-z]*u[A-Za-z]*o\s+pipefail|.*pipefail)"
)
_ISSUE_REF_RE = re.compile(r"(?:#\d+|\bgh-\d+\b|\b[A-Z]{2,}-\d+\b)")

_STUB_PATTERN = re.compile(
    r"\b(?:"
    + "TO"
    + "DO"
    + r"|"
    + "FIX"
    + "ME"
    + r"|"
    + "NotImplemented"
    + "Error"
    + r")\b|\b(?:"
    + "to"
    + "do"
    + r"|"
    + "un"
    + "implemented"
    + r")!\s*\("
)
_SOURCE_EXTENSIONS = frozenset(
    {".py", ".go", ".rs", ".ts", ".tsx", ".js", ".jsx", ".sh", ".cs", ".dart"}
)
_MUTABLE_IMAGE_RE = re.compile(r"[:/](?:latest|main|master|stable)(?:\s|$|\"|')")
_IMAGE_FIELD_RE = re.compile(r"""^\s*(?:-\s*)?image\s*:\s*["']?([^\s"']+)""")
_FROM_LINE_RE = re.compile(r"""^\s*FROM\s+(?:--\S+\s+)*([^\s]+)""", re.IGNORECASE)
_USES_LINE_RE = re.compile(r"""^\s*(?:-\s*)?uses\s*:\s*["']?([^\s"'#]+)""")
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}$")

_BLOCKING_CALL_NAMES = frozenset(
    {
        "time.sleep",
        "requests.get",
        "requests.post",
        "requests.put",
        "requests.patch",
        "requests.delete",
        "requests.head",
        "requests.options",
        "requests.request",
        "requests.Session",
        "urllib.request.urlopen",
        "sqlite3.connect",
        "psycopg2.connect",
        "pymysql.connect",
        "MySQLdb.connect",
        "subprocess.run",
        "subprocess.call",
        "subprocess.check_call",
        "subprocess.check_output",
        "subprocess.Popen",
    }
)


def _walk_files(
    base: Path,
    *,
    prune_tests: bool = False,
) -> list[Path]:
    """Walk `base` deterministically while pruning worktrees, caches, and vendored trees."""
    if not base.is_dir():
        return []
    pruned = _PRUNED_DIRS | _TEST_DIRS if prune_tests else _PRUNED_DIRS
    found: list[Path] = []
    for current, dirs, names in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in pruned)
        cur_path = Path(current)
        for name in sorted(names):
            found.append(cur_path / name)
    return found


def _is_test_file(name: str) -> bool:
    """Return True when a Python filename follows test module conventions."""
    lower = name.lower()
    return lower.startswith("test_") or lower.endswith("_test.py")


def _is_comment_line(line: str) -> bool:
    """Return True for blank or hash-comment lines in shell/Makefile/YAML files."""
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def check_gate_masking(repo_root: str | Path) -> GateReport:
    """Detect gate-masking patterns across Makefiles, shell scripts, and workflows.

    Flags `|| true`/`|| :`, shell scripts missing `set -euo pipefail`, and
    unpruned `find` scans that may traverse `.worktrees`.
    """
    root = Path(repo_root).resolve()
    candidates: list[Path] = []
    for path in _walk_files(root):
        rel = path.relative_to(root).as_posix()
        name = path.name
        is_makefile = name == "Makefile" or name.endswith(".mk")
        is_shell = name.endswith(".sh")
        is_workflow = rel.startswith(".github/workflows/") and name.endswith((".yml", ".yaml"))
        if is_makefile or is_shell or is_workflow:
            candidates.append(path)

    report = GateReport(
        gate="gate-masking",
        metadata={"repo_root": str(root), "files_examined": len(candidates)},
    )
    if not candidates:
        report.add(
            CheckResult(
                name="gate-masking-files",
                status=CheckStatus.FAIL,
                items_checked=0,
                message="0 Makefiles, shell scripts, or workflow files found",
            )
        )
        return report

    mask_hits: list[str] = []
    pipefail_misses: list[str] = []
    unpruned_finds: list[str] = []
    shell_count = 0

    for path in candidates:
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        for line_no, line in enumerate(lines, start=1):
            if _is_comment_line(line):
                continue
            if _MASK_RE.search(line):
                mask_hits.append(f"{rel}:{line_no}: {line.strip()[:80]}")
            if _FIND_SCAN_RE.search(line) and ("-prune" not in line and ".worktrees" not in line):
                unpruned_finds.append(f"{rel}:{line_no}: unpruned find scan")
        if path.name.endswith(".sh"):
            shell_count += 1
            non_comment = "\n".join(ln for ln in lines if not _is_comment_line(ln))
            has_e = bool(re.search(r"(?m)^\s*set\s+-[A-Za-z]*e", non_comment))
            has_u = bool(re.search(r"(?m)^\s*set\s+-[A-Za-z]*u", non_comment))
            has_pipe = bool(_PIPEFAIL_RE.search(non_comment))
            if not (has_e and has_u and has_pipe):
                pipefail_misses.append(f"{rel}: missing set -euo pipefail")

    report.add(
        CheckResult(
            name="gate-no-masking",
            status=CheckStatus.FAIL if mask_hits else CheckStatus.PASS,
            items_checked=len(candidates),
            message=(
                f"{len(mask_hits)} masked command(s): {', '.join(mask_hits[:5])}"
                if mask_hits
                else f"0 masked commands across {len(candidates)} file(s)"
            ),
            details={"violations": mask_hits},
        )
    )
    report.add(
        CheckResult(
            name="gate-shell-pipefail",
            status=CheckStatus.FAIL if pipefail_misses else CheckStatus.PASS,
            items_checked=max(1, shell_count),
            message=(
                "; ".join(pipefail_misses)
                if pipefail_misses
                else f"checked {shell_count} shell script(s) for set -euo pipefail"
            ),
            details={"violations": pipefail_misses},
        )
    )
    report.add(
        CheckResult(
            name="gate-pruned-finds",
            status=CheckStatus.FAIL if unpruned_finds else CheckStatus.PASS,
            items_checked=len(candidates),
            message=(
                "; ".join(unpruned_finds[:5])
                if unpruned_finds
                else f"0 unpruned find scans across {len(candidates)} file(s)"
            ),
            details={"violations": unpruned_finds},
        )
    )
    return report


def _is_allowlisted_stub(rel: str, line_no: int, line: str, allowlist: Sequence[str]) -> bool:
    """Check whether a stub hit matches an allowlist entry carrying an issue ref."""
    for entry in allowlist:
        entry_parts = entry.split(None, 1)
        target = entry_parts[0]
        matched = (
            target == f"{rel}:{line_no}"
            or target == rel
            or rel.startswith(target.rstrip("/") + "/")
        )
        if matched and (_ISSUE_REF_RE.search(entry) or _ISSUE_REF_RE.search(line)):
            return True
    return False


def check_no_stubs(
    repo_root: str | Path,
    *,
    allowlist: Sequence[str] = (),
    source_dirs: Sequence[str] | None = None,
) -> GateReport:
    """Scan source files for stub markers lacking an allowlist entry and issue ref.

    Fails loudly when zero source files are examined across the configured scan
    roots.
    """
    root = Path(repo_root).resolve()
    roots = [root] if source_dirs is None else [root / d for d in source_dirs]
    scanned: list[Path] = []
    seen: set[Path] = set()
    for base in roots:
        for path in _walk_files(base):
            if path in seen or path.suffix.lower() not in _SOURCE_EXTENSIONS:
                continue
            seen.add(path)
            scanned.append(path)

    report = GateReport(
        gate="no-stubs",
        metadata={"repo_root": str(root), "files_scanned": len(scanned)},
    )
    if not scanned:
        report.add(
            CheckResult(
                name="no-stubs-scan",
                status=CheckStatus.FAIL,
                items_checked=0,
                message="0 source files examined for stubs",
            )
        )
        return report

    violations: list[str] = []
    allowlisted_count = 0
    for path in scanned:
        rel = path.relative_to(root).as_posix()
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if _STUB_PATTERN.search(line):
                if _is_allowlisted_stub(rel, line_no, line, allowlist):
                    allowlisted_count += 1
                else:
                    violations.append(f"{rel}:{line_no}: {line.strip()[:80]}")

    report.add(
        CheckResult(
            name="no-stubs-scan",
            status=CheckStatus.FAIL if violations else CheckStatus.PASS,
            items_checked=len(scanned),
            message=(
                f"{len(violations)} stub violation(s): {', '.join(violations[:5])}"
                if violations
                else f"0 unapproved stubs across {len(scanned)} file(s) "
                f"(allowlisted={allowlisted_count})"
            ),
            details={"violations": violations, "allowlisted": allowlisted_count},
        )
    )
    return report


def check_pinned_deps(repo_root: str | Path) -> GateReport:
    """Detect mutable container tags and non-SHA-pinned GitHub Actions references.

    Scans Dockerfiles, workflow YAML files, and Kubernetes/YAML manifests while
    pruning ignored directories.
    """
    root = Path(repo_root).resolve()
    files: list[Path] = []
    for path in _walk_files(root):
        name = path.name
        is_dockerfile = (
            name == "Dockerfile" or name.startswith("Dockerfile.") or name.endswith(".Dockerfile")
        )
        is_yaml = name.endswith((".yml", ".yaml"))
        if is_dockerfile or is_yaml:
            files.append(path)

    report = GateReport(
        gate="pinned-deps",
        metadata={"repo_root": str(root), "files_scanned": len(files)},
    )
    if not files:
        report.add(
            CheckResult(
                name="pinned-deps-scan",
                status=CheckStatus.FAIL,
                items_checked=0,
                message="0 Dockerfiles or YAML files found for pin verification",
            )
        )
        return report

    docker_issues: list[str] = []
    action_issues: list[str] = []
    for path in files:
        rel = path.relative_to(root).as_posix()
        is_workflow = rel.startswith(".github/workflows/")
        is_dockerfile = (
            path.name == "Dockerfile"
            or path.name.startswith("Dockerfile.")
            or (path.name.endswith(".Dockerfile"))
        )
        lines = path.read_text(encoding="utf-8").splitlines()
        stages: set[str] = set()
        for line_no, line in enumerate(lines, start=1):
            if _is_comment_line(line):
                continue
            if is_dockerfile:
                fm = _FROM_LINE_RE.match(line)
                if fm:
                    image = fm.group(1)
                    if (
                        image.lower() != "scratch"
                        and image.lower() not in stages
                        and (_MUTABLE_IMAGE_RE.search(image) or not _DIGEST_RE.search(image))
                    ):
                        docker_issues.append(f"{rel}:{line_no}: unpinned FROM {image}")
                    as_match = re.search(r"\bAS\s+([A-Za-z0-9._-]+)", line, re.IGNORECASE)
                    if as_match:
                        stages.add(as_match.group(1).lower())
            else:
                im = _IMAGE_FIELD_RE.match(line)
                if im:
                    image = im.group(1)
                    if _MUTABLE_IMAGE_RE.search(image):
                        docker_issues.append(f"{rel}:{line_no}: mutable image tag {image}")
                if is_workflow:
                    um = _USES_LINE_RE.match(line)
                    if um:
                        ref = um.group(1)
                        if ref.startswith("./"):
                            continue
                        if ref.startswith("docker://"):
                            if _MUTABLE_IMAGE_RE.search(ref) or not _DIGEST_RE.search(ref):
                                docker_issues.append(
                                    f"{rel}:{line_no}: unpinned docker action {ref}"
                                )
                            continue
                        if "@" not in ref:
                            action_issues.append(f"{rel}:{line_no}: missing @SHA pin in {ref}")
                        else:
                            _, version = ref.rsplit("@", 1)
                            if not _SHA40_RE.fullmatch(version):
                                action_issues.append(
                                    f"{rel}:{line_no}: non-SHA GitHub Action ref {ref}"
                                )

    report.add(
        CheckResult(
            name="pinned-container-images",
            status=CheckStatus.FAIL if docker_issues else CheckStatus.PASS,
            items_checked=len(files),
            message=(
                f"{len(docker_issues)} unpinned image(s): {', '.join(docker_issues[:5])}"
                if docker_issues
                else f"0 mutable/unpinned image refs across {len(files)} file(s)"
            ),
            details={"violations": docker_issues},
        )
    )
    report.add(
        CheckResult(
            name="pinned-github-actions",
            status=CheckStatus.FAIL if action_issues else CheckStatus.PASS,
            items_checked=len(files),
            message=(
                f"{len(action_issues)} unpinned action(s): {', '.join(action_issues[:5])}"
                if action_issues
                else f"0 unpinned GitHub Actions across {len(files)} file(s)"
            ),
            details={"violations": action_issues},
        )
    )
    return report


def _dotted_call_name(node: ast.expr) -> str:
    """Resolve an AST call target expression to a dotted name string."""
    parts: list[str] = []
    cur: ast.expr = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def check_python_ast_guards(
    repo_root: str | Path,
    *,
    source_dirs: Sequence[str] = ("src", "services"),
    service_mode: bool = True,
) -> GateReport:
    """Run AST checks for blocking calls in `async def` and raw service logging.

    Fails loudly on syntax errors or when zero Python source files are scanned.
    """
    root = Path(repo_root).resolve()
    py_files: list[Path] = []
    seen: set[Path] = set()
    for rel_dir in source_dirs:
        for path in _walk_files(root / rel_dir, prune_tests=True):
            if path in seen or path.suffix != ".py" or _is_test_file(path.name):
                continue
            seen.add(path)
            py_files.append(path)

    report = GateReport(
        gate="python-ast-guards",
        metadata={"repo_root": str(root), "source_dirs": list(source_dirs)},
    )
    if not py_files:
        report.add(
            CheckResult(
                name="ast-files-scanned",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"0 Python service files found under {list(source_dirs)}",
            )
        )
        return report

    blocking_hits: list[str] = []
    raw_log_hits: list[str] = []
    parse_errors: list[str] = []

    for path in py_files:
        rel = path.relative_to(root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError as exc:
            parse_errors.append(f"{rel}:{exc.lineno}: {exc.msg}")
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef):
                for inner in ast.walk(node):
                    if isinstance(inner, ast.Call):
                        dotted = _dotted_call_name(inner.func)
                        if dotted in _BLOCKING_CALL_NAMES:
                            blocking_hits.append(f"{rel}:{inner.lineno}: {dotted}() in async def")
            if service_mode and isinstance(node, ast.Call):
                dotted = _dotted_call_name(node.func)
                if dotted in {"print", "logging.basicConfig"}:
                    raw_log_hits.append(f"{rel}:{node.lineno}: {dotted}()")

    if parse_errors:
        report.add(
            CheckResult(
                name="ast-parse",
                status=CheckStatus.ERROR,
                items_checked=len(py_files),
                message="; ".join(parse_errors),
                details={"errors": parse_errors},
            )
        )
    report.add(
        CheckResult(
            name="ast-no-blocking-in-async",
            status=CheckStatus.FAIL if blocking_hits else CheckStatus.PASS,
            items_checked=len(py_files),
            message=(
                f"{len(blocking_hits)} blocking call(s) in async def: "
                f"{', '.join(blocking_hits[:5])}"
                if blocking_hits
                else f"0 blocking calls in async def across {len(py_files)} file(s)"
            ),
            details={"violations": blocking_hits},
        )
    )
    if service_mode:
        report.add(
            CheckResult(
                name="ast-no-raw-logging",
                status=CheckStatus.FAIL if raw_log_hits else CheckStatus.PASS,
                items_checked=len(py_files),
                message=(
                    f"{len(raw_log_hits)} raw logging call(s): {', '.join(raw_log_hits[:5])}"
                    if raw_log_hits
                    else f"0 raw logging calls across {len(py_files)} file(s)"
                ),
                details={"violations": raw_log_hits},
            )
        )
    return report


def _resolve_import_target(rel_posix: str, node: ast.ImportFrom) -> str:
    """Resolve an ImportFrom node (including relative imports) to a dotted module."""
    base_parts = list(Path(rel_posix).with_suffix("").parts[:-1])
    if node.level > 0:
        drop = node.level - 1
        anchor = base_parts[: len(base_parts) - drop] if drop <= len(base_parts) else []
        return ".".join([*anchor, node.module] if node.module else anchor)
    return node.module or ""


def _matches_prefix(candidate: str, prefix: str) -> bool:
    """Return True when a dotted module or POSIX path matches a boundary prefix."""
    norm_cand = candidate.replace("/", ".").strip(".")
    norm_pref = prefix.replace("/", ".").strip(".")
    return norm_cand == norm_pref or norm_cand.startswith(f"{norm_pref}.")


def check_module_boundaries(
    repo_root: str | Path,
    rules: Mapping[str, Collection[str]],
) -> GateReport:
    """Enforce architectural import boundaries across Python modules via AST.

    Each rule maps a source path/module prefix to forbidden imported module
    prefixes; zero files or zero rules fails loudly.
    """
    root = Path(repo_root).resolve()
    report = GateReport(
        gate="module-boundaries",
        metadata={"repo_root": str(root), "rules_count": len(rules)},
    )
    if not rules:
        report.add(
            CheckResult(
                name="module-boundaries",
                status=CheckStatus.FAIL,
                items_checked=0,
                message="0 module boundary rules supplied",
            )
        )
        return report

    py_files = [p for p in _walk_files(root, prune_tests=True) if p.suffix == ".py"]
    if not py_files:
        report.add(
            CheckResult(
                name="module-boundaries",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"0 Python files examined under {root}",
            )
        )
        return report

    violations: list[str] = []
    parse_errors: list[str] = []
    for path in py_files:
        rel = path.relative_to(root).as_posix()
        applicable_forbidden: list[str] = []
        for src_prefix, forbidden in rules.items():
            if _matches_prefix(rel.removesuffix(".py"), src_prefix):
                applicable_forbidden.extend(forbidden)
        if not applicable_forbidden:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError as exc:
            parse_errors.append(f"{rel}:{exc.lineno}: {exc.msg}")
            continue
        for node in ast.walk(tree):
            imported: list[str] = []
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
                lineno = node.lineno
            elif isinstance(node, ast.ImportFrom):
                target = _resolve_import_target(rel, node)
                if target:
                    imported.append(target)
                else:
                    imported.extend(alias.name for alias in node.names)
                lineno = node.lineno
            else:
                continue
            for mod in imported:
                for bad_prefix in applicable_forbidden:
                    if _matches_prefix(mod, bad_prefix):
                        violations.append(
                            f"{rel}:{lineno}: forbidden import {mod!r} (rule {bad_prefix!r})"
                        )

    if parse_errors:
        report.add(
            CheckResult(
                name="module-boundaries-parse",
                status=CheckStatus.ERROR,
                items_checked=len(py_files),
                message="; ".join(parse_errors),
                details={"errors": parse_errors},
            )
        )
    report.add(
        CheckResult(
            name="module-boundaries",
            status=CheckStatus.FAIL if violations else CheckStatus.PASS,
            items_checked=len(py_files),
            message=(
                "; ".join(violations[:5])
                if violations
                else f"0 boundary violations across {len(py_files)} file(s)"
            ),
            details={"violations": violations},
        )
    )
    return report


def _validate_pct(value: float, label: str) -> float:
    """Validate a percentage value is a finite number inside [0.0, 100.0]."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{label} must be numeric, got {value!r}")
    num = float(value)
    if math.isnan(num) or num < 0.0 or num > 100.0:
        raise ValueError(f"{label} must be in [0, 100], got {value!r}")
    return num


def check_coverage_ratchet(
    current_pct: float,
    *,
    baseline_path: str | Path | None = None,
    min_floor: float = 90.0,
    branch_pct: float | None = None,
) -> GateReport:
    """Evaluate a two-tier coverage ratchet without ever auto-raising the baseline.

    Fails when coverage drops below `min_floor` or the stored baseline file,
    reports eligibility to tighten when above baseline, and checks branch
    coverage independently when supplied.
    """
    current = _validate_pct(current_pct, "current_pct")
    floor = _validate_pct(min_floor, "min_floor")
    report = GateReport(
        gate="coverage-ratchet",
        metadata={"current_pct": current, "min_floor": floor},
    )

    report.add(
        CheckResult(
            name="coverage-floor",
            status=CheckStatus.PASS if current >= floor else CheckStatus.FAIL,
            items_checked=1,
            message=(
                f"current={current:.2f}% >= min_floor={floor:.2f}%"
                if current >= floor
                else f"current={current:.2f}% below min_floor={floor:.2f}%"
            ),
            details={"current_pct": current, "min_floor": floor},
        )
    )

    if baseline_path is not None:
        bpath = Path(baseline_path)
        if not bpath.is_file():
            report.add(
                CheckResult(
                    name="coverage-baseline",
                    status=CheckStatus.ERROR,
                    items_checked=1,
                    message=f"coverage baseline file not found: {bpath}",
                )
            )
        else:
            raw = bpath.read_text(encoding="utf-8").strip()
            try:
                baseline = _validate_pct(float(raw), "baseline")
            except ValueError as exc:
                report.add(
                    CheckResult(
                        name="coverage-baseline",
                        status=CheckStatus.ERROR,
                        items_checked=1,
                        message=f"invalid coverage baseline in {bpath}: {exc}",
                    )
                )
            else:
                eligible = current > baseline
                if current < baseline:
                    msg = f"current={current:.2f}% regressed below baseline={baseline:.2f}%"
                    status = CheckStatus.FAIL
                elif eligible:
                    msg = (
                        f"current={current:.2f}% exceeds baseline={baseline:.2f}%; "
                        f"eligible to tighten to {current:.2f}%"
                    )
                    status = CheckStatus.PASS
                else:
                    msg = f"current={current:.2f}% matches baseline={baseline:.2f}%"
                    status = CheckStatus.PASS
                report.add(
                    CheckResult(
                        name="coverage-baseline",
                        status=status,
                        items_checked=1,
                        message=msg,
                        details={
                            "current_pct": current,
                            "baseline_pct": baseline,
                            "eligible_to_tighten": eligible,
                            "suggested_baseline": round(current, 2) if eligible else baseline,
                        },
                    )
                )

    if branch_pct is not None:
        branch = _validate_pct(branch_pct, "branch_pct")
        ok = branch >= floor and branch > 0.0
        report.add(
            CheckResult(
                name="coverage-branch",
                status=CheckStatus.PASS if ok else CheckStatus.FAIL,
                items_checked=1,
                message=(
                    f"branch={branch:.2f}% >= min_floor={floor:.2f}%"
                    if ok
                    else f"branch={branch:.2f}% below min_floor={floor:.2f}% (or zero)"
                ),
                details={"branch_pct": branch, "min_floor": floor},
            )
        )

    return report
