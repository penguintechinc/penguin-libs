"""Pure-Python logging library conformance gate replacing bash grep checks.

Verifies service source files import the sanctioned PenguinTech logger (or
`tracing` for Rust) with zero hand-rolled logging calls, failing loudly when
zero files are scanned.
"""

from __future__ import annotations

import ast
import os
import re
from collections.abc import Sequence
from pathlib import Path

from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport

_PRUNED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        ".worktrees",
        "__pycache__",
        "node_modules",
        "vendor",
        "test",
        "tests",
    }
)
_PY_LOGGER_MODULES = ("penguintechinc_utils.logging", "penguin_logging")
_GO_IMPORT_RE = re.compile(r"penguin-libs/packages/go-logging|/go-logging\b")
_GO_BANNED_RE = re.compile(r"\b(?:log\.Print\w*|fmt\.Println)\s*\(")
_RS_IMPORT_RE = re.compile(r"(?m)^\s*use\s+tracing(?:\b|::|;)")
_RS_BANNED_RE = re.compile(r"\b(?:println|eprintln)!|^\s*use\s+log::|\benv_logger\b", re.MULTILINE)
_JS_BANNED_RE = re.compile(r"\bconsole\.log\s*\(")
_JS_EXTENSIONS = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"})
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)


def _is_test_filename(name: str) -> bool:
    """Return True when a filename matches standard unit/integration test naming."""
    lower = name.lower()
    if lower.startswith("test_"):
        return True
    stem = lower.rsplit(".", 1)[0]
    return stem.endswith("_test") or stem == "test"


def _strip_c_comments(source: str) -> str:
    """Remove C-style block and line comments while keeping line numbers intact."""

    def _keep_newlines(match: re.Match[str]) -> str:
        """Replace a block comment match with equivalent newline characters."""
        return "\n" * match.group(0).count("\n")

    without_block = _BLOCK_COMMENT_RE.sub(_keep_newlines, source)
    cleaned_lines: list[str] = []
    for line in without_block.splitlines():
        in_str: str | None = None
        escaped = False
        cut = len(line)
        for idx, ch in enumerate(line):
            if escaped:
                escaped = False
                continue
            if ch == "\\" and in_str is not None:
                escaped = True
                continue
            if in_str is not None:
                if ch == in_str:
                    in_str = None
                continue
            if ch in ('"', "'", "`"):
                in_str = ch
            elif ch == "/" and idx + 1 < len(line) and line[idx + 1] == "/":
                cut = idx
                break
        cleaned_lines.append(line[:cut])
    return "\n".join(cleaned_lines)


def _strip_string_literals(source: str) -> str:
    """Blank out quoted string contents so banned-call regexes ignore string text."""
    out: list[str] = []
    for line in source.splitlines():
        buf: list[str] = []
        in_str: str | None = None
        escaped = False
        for ch in line:
            if escaped:
                escaped = False
                buf.append(" " if in_str is not None else ch)
                continue
            if ch == "\\" and in_str is not None:
                escaped = True
                buf.append(" ")
                continue
            if in_str is not None:
                if ch == in_str:
                    in_str = None
                    buf.append(ch)
                else:
                    buf.append(" ")
                continue
            if ch in ('"', "'", "`"):
                in_str = ch
            buf.append(ch)
        out.append("".join(buf))
    return "\n".join(out)


def _collect_source_files(
    repo_root: Path,
    source_dirs: Sequence[str],
    *,
    check_js_ts: bool,
) -> dict[str, list[Path]]:
    """Walk configured source roots while pruning vendored, worktree, and test paths."""
    grouped: dict[str, list[Path]] = {"python": [], "go": [], "rust": [], "js_ts": []}
    seen: set[Path] = set()
    for rel_dir in source_dirs:
        base = (repo_root / rel_dir).resolve()
        if not base.is_dir():
            continue
        for current, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in _PRUNED_DIRS)
            cur_path = Path(current)
            for fname in sorted(files):
                if _is_test_filename(fname):
                    continue
                fpath = cur_path / fname
                if fpath in seen:
                    continue
                suffix = fpath.suffix.lower()
                if suffix == ".py":
                    seen.add(fpath)
                    grouped["python"].append(fpath)
                elif suffix == ".go":
                    seen.add(fpath)
                    grouped["go"].append(fpath)
                elif suffix == ".rs":
                    seen.add(fpath)
                    grouped["rust"].append(fpath)
                elif check_js_ts and suffix in _JS_EXTENSIONS:
                    seen.add(fpath)
                    grouped["js_ts"].append(fpath)
    return grouped


def _scan_python_file(path: Path, repo_root: Path) -> tuple[bool, list[str], str | None]:
    """Inspect one Python file via AST for penguin logging imports and banned calls."""
    text = path.read_text(encoding="utf-8")
    rel = path.relative_to(repo_root.resolve()).as_posix()
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError as exc:
        return False, [], f"{rel}:{exc.lineno}: syntax error: {exc.msg}"

    has_logger_import = False
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if any(
                    alias.name == mod or alias.name.startswith(f"{mod}.")
                    for mod in _PY_LOGGER_MODULES
                ):
                    has_logger_import = True
        elif isinstance(node, ast.ImportFrom) and node.module:
            if any(
                node.module == mod or node.module.startswith(f"{mod}.")
                for mod in _PY_LOGGER_MODULES
            ):
                has_logger_import = True
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "print":
                violations.append(f"{rel}:{node.lineno}: print()")
            elif (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "basicConfig"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "logging"
            ):
                violations.append(f"{rel}:{node.lineno}: logging.basicConfig()")
    return has_logger_import, violations, None


def _scan_regex_language(
    files: Sequence[Path],
    repo_root: Path,
    *,
    import_re: re.Pattern[str] | None,
    banned_re: re.Pattern[str],
    label: str,
) -> tuple[int, list[str]]:
    """Scan comment-stripped Go, Rust, or JS/TS files for imports and banned calls."""
    importers = 0
    violations: list[str] = []
    root = repo_root.resolve()
    for path in files:
        rel = path.relative_to(root).as_posix()
        cleaned = _strip_c_comments(path.read_text(encoding="utf-8"))
        if import_re is not None and import_re.search(cleaned):
            importers += 1
        code_only = _strip_string_literals(cleaned)
        for line_no, line in enumerate(code_only.splitlines(), start=1):
            if banned_re.search(line):
                violations.append(f"{rel}:{line_no}: banned {label} logging call")
    return importers, violations


def check_logging_conformance(
    repo_root: str | Path,
    *,
    source_dirs: Sequence[str] = ("src", "services"),
    check_js_ts: bool = False,
) -> GateReport:
    """Validate logging-library conformance across Python, Go, Rust, and optional TS/JS.

    Enforces `items_checked > 0`, requires sanctioned logger imports per present
    language (Python, Go, Rust), and fails on any hand-rolled logging call.
    """
    root = Path(repo_root).resolve()
    grouped = _collect_source_files(root, source_dirs, check_js_ts=check_js_ts)
    counts = {lang: len(paths) for lang, paths in grouped.items()}
    total = sum(counts.values())

    report = GateReport(
        gate="logging-conformance",
        metadata={"repo_root": str(root), "source_dirs": list(source_dirs), "counts": counts},
    )
    if total == 0:
        report.add(
            CheckResult(
                name="logging-files-scanned",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"0 service source files scanned under {list(source_dirs)}",
                details=counts,
            )
        )
        return report

    report.add(
        CheckResult(
            name="logging-files-scanned",
            status=CheckStatus.PASS,
            items_checked=total,
            message=(
                f"scanned total={total} python={counts['python']} go={counts['go']} "
                f"rust={counts['rust']} js_ts={counts['js_ts']}"
            ),
            details=counts,
        )
    )

    if grouped["python"]:
        py_importers = 0
        py_violations: list[str] = []
        py_errors: list[str] = []
        for path in grouped["python"]:
            has_imp, viols, err = _scan_python_file(path, root)
            if has_imp:
                py_importers += 1
            py_violations.extend(viols)
            if err is not None:
                py_errors.append(err)
        if py_errors:
            report.add(
                CheckResult(
                    name="logging-python-parse",
                    status=CheckStatus.ERROR,
                    items_checked=counts["python"],
                    message="; ".join(py_errors),
                    details={"errors": py_errors},
                )
            )
        report.add(
            CheckResult(
                name="logging-python-imports",
                status=CheckStatus.PASS if py_importers > 0 else CheckStatus.FAIL,
                items_checked=counts["python"],
                message=(
                    f"{py_importers}/{counts['python']} file(s) import penguin logging"
                    if py_importers > 0
                    else "no Python service file imports penguintechinc_utils.logging or "
                    "penguin_logging"
                ),
                details={"importers": py_importers},
            )
        )
        report.add(
            CheckResult(
                name="logging-python-banned",
                status=CheckStatus.FAIL if py_violations else CheckStatus.PASS,
                items_checked=counts["python"],
                message=(
                    f"{len(py_violations)} banned Python call(s): {', '.join(py_violations[:5])}"
                    if py_violations
                    else "0 banned Python logging calls"
                ),
                details={"violations": py_violations},
            )
        )

    if grouped["go"]:
        go_importers, go_violations = _scan_regex_language(
            grouped["go"],
            root,
            import_re=_GO_IMPORT_RE,
            banned_re=_GO_BANNED_RE,
            label="Go",
        )
        report.add(
            CheckResult(
                name="logging-go-imports",
                status=CheckStatus.PASS if go_importers > 0 else CheckStatus.FAIL,
                items_checked=counts["go"],
                message=(
                    f"{go_importers}/{counts['go']} file(s) import go-logging"
                    if go_importers > 0
                    else "no Go service file imports go-logging"
                ),
                details={"importers": go_importers},
            )
        )
        report.add(
            CheckResult(
                name="logging-go-banned",
                status=CheckStatus.FAIL if go_violations else CheckStatus.PASS,
                items_checked=counts["go"],
                message=(
                    f"{len(go_violations)} banned Go call(s): {', '.join(go_violations[:5])}"
                    if go_violations
                    else "0 banned Go logging calls"
                ),
                details={"violations": go_violations},
            )
        )

    if grouped["rust"]:
        rs_importers, rs_violations = _scan_regex_language(
            grouped["rust"],
            root,
            import_re=_RS_IMPORT_RE,
            banned_re=_RS_BANNED_RE,
            label="Rust",
        )
        report.add(
            CheckResult(
                name="logging-rust-imports",
                status=CheckStatus.PASS if rs_importers > 0 else CheckStatus.FAIL,
                items_checked=counts["rust"],
                message=(
                    f"{rs_importers}/{counts['rust']} file(s) use tracing"
                    if rs_importers > 0
                    else "no Rust service file uses tracing"
                ),
                details={"importers": rs_importers},
            )
        )
        report.add(
            CheckResult(
                name="logging-rust-banned",
                status=CheckStatus.FAIL if rs_violations else CheckStatus.PASS,
                items_checked=counts["rust"],
                message=(
                    f"{len(rs_violations)} banned Rust call(s): {', '.join(rs_violations[:5])}"
                    if rs_violations
                    else "0 banned Rust logging calls"
                ),
                details={"violations": rs_violations},
            )
        )

    if grouped["js_ts"]:
        _, js_violations = _scan_regex_language(
            grouped["js_ts"],
            root,
            import_re=None,
            banned_re=_JS_BANNED_RE,
            label="TS/JS",
        )
        report.add(
            CheckResult(
                name="logging-js-ts-banned",
                status=CheckStatus.FAIL if js_violations else CheckStatus.PASS,
                items_checked=counts["js_ts"],
                message=(
                    f"{len(js_violations)} console.log() call(s): {', '.join(js_violations[:5])}"
                    if js_violations
                    else "0 banned TS/JS console.log() calls"
                ),
                details={"violations": js_violations},
            )
        )

    return report
