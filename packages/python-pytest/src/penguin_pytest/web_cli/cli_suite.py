"""Black-box CLI testing, golden snapshots, config corpora, and hygiene checks.

Covers compiled and scripted CLIs (penguind, elder-cli, gough-cli, pcli, and
node agents) with fail-loud exit-code, output, snapshot, Prometheus parity, and
argv secret-hygiene gates built on `penguin_pytest.core`.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from penguin_pytest.core.assertions import (
    assert_contains,
    assert_not_contains,
    assert_regex,
    assert_status_code,
)
from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport
from penguin_pytest.core.subprocess_runner import SubprocessRunner

_SECRET_FLAG_NAMES = (
    "token",
    "password",
    "passwd",
    "api-key",
    "api_key",
    "apikey",
    "secret",
    "client-secret",
    "client_secret",
    "access-token",
    "access_token",
    "refresh-token",
    "refresh_token",
    "auth-token",
    "auth_token",
    "private-key",
    "private_key",
    "credential",
    "bearer",
)
_SECRET_FLAG_SET = frozenset(f"--{name}" for name in _SECRET_FLAG_NAMES)
_SAFE_FLAG_SUFFIXES = ("-env", "_env", "-file", "_file", "-stdin", "_stdin", "-path", "_path")
_ENV_REF_RE = re.compile(r"^\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)$")
_PLACEHOLDER_RE = re.compile(
    r"^(?:<[^>]+>|\*{3,}|\[REDACTED\]|REDACTED|changeme|\.{3})$",
    re.IGNORECASE,
)
_RAW_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\b")),
    ("github-token", re.compile(r"\b(?:ghp|gho|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github-pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("api-key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("aws-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{16,}\b")),
    ("bearer-literal", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}")),
)
_FLAG_VALUE_LINE_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(--(?:"
    + "|".join(re.escape(name) for name in _SECRET_FLAG_NAMES)
    + r"))(?:=|\s+)(\"[^\"]*\"|'[^']*'|[^\s]+)",
    re.IGNORECASE,
)
_PROM_TYPE_RE = re.compile(r"^#\s*TYPE\s+([a-zA-Z_:][a-zA-Z0-9_:]*)\s+\S+")
_PROM_SAMPLE_RE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{[^}]*\})?\s+\S+")
_DEFAULT_HELP_PATTERN = r"(?i)(usage|options|commands|flags|help)"
_DEFAULT_VERSION_PATTERN = r"\bv?\d+\.\d+\.\d+"


@dataclass(frozen=True)
class CliTestCase:
    """Declarative black-box test specification for one CLI invocation.

    Captures argv, expected exit status, stdout/stderr substring and regex
    assertions, optional snapshot comparison, and argv token-hygiene checking.
    """

    name: str
    args: tuple[str, ...]
    expected_exit_code: int | tuple[int, ...] = 0
    stdout_contains: tuple[str, ...] = ()
    stdout_not_contains: tuple[str, ...] = ()
    stdout_regex: str | None = None
    stderr_contains: tuple[str, ...] = ()
    stderr_not_contains: tuple[str, ...] = ()
    stderr_regex: str | None = None
    stdin: str | None = None
    env: Mapping[str, str] | None = None
    cwd: Path | str | None = None
    timeout: float | None = None
    snapshot_path: Path | None = None
    check_arg_hygiene: bool = True

    def __post_init__(self) -> None:
        """Validate test case name and normalize non-empty expected exit codes."""
        if not self.name.strip():
            raise ValueError("CliTestCase.name must not be empty")
        if isinstance(self.expected_exit_code, tuple) and not self.expected_exit_code:
            raise ValueError("CliTestCase.expected_exit_code must not be empty")


def _is_safe_secret_value(value: str) -> bool:
    """Return True when a secret flag value is an env ref or placeholder."""
    stripped = value.strip().strip("\"'")
    if not stripped:
        return True
    if _ENV_REF_RE.fullmatch(stripped):
        return True
    return _PLACEHOLDER_RE.fullmatch(stripped) is not None


def _is_secret_flag(flag: str) -> bool:
    """Return True when a CLI flag name directly carries a secret value."""
    lowered = flag.lower()
    if any(lowered.endswith(suffix) for suffix in _SAFE_FLAG_SUFFIXES):
        return False
    return lowered in _SECRET_FLAG_SET


def _check_argv_hygiene(args: Sequence[str], check_name: str) -> CheckResult:
    """Inspect a CLI argv sequence for literal secrets or secret flags."""
    if not args:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=0,
            message="No CLI arguments provided for token-hygiene check",
        )
    findings: list[str] = []
    idx = 0
    while idx < len(args):
        token = args[idx]
        if "=" in token and token.startswith("--"):
            flag, value = token.split("=", 1)
            if _is_secret_flag(flag) and not _is_safe_secret_value(value):
                findings.append(f"arg[{idx}] passes literal value via {flag}=")
        elif (
            _is_secret_flag(token)
            and idx + 1 < len(args)
            and not _is_safe_secret_value(args[idx + 1])
        ):
            findings.append(f"arg[{idx}] passes literal value via {token}")
            idx += 1
        for label, pattern in _RAW_SECRET_PATTERNS:
            if pattern.search(token):
                findings.append(f"arg[{idx}] contains raw {label} pattern")
        idx += 1
    if findings:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=len(args),
            message=f"CLI token hygiene violations ({len(findings)}): {'; '.join(findings)}",
            details={"violations": findings},
        )
    return CheckResult(
        name=check_name,
        status=CheckStatus.PASS,
        items_checked=len(args),
        message=f"Scanned {len(args)} CLI argument(s); 0 secret violations",
    )


def check_cli_token_hygiene(
    source_or_cmd_args: str | Path | Sequence[str],
    *,
    check_name: str = "cli-token-hygiene",
) -> CheckResult:
    """Scan CLI argv, command strings, or source files for literal secrets.

    Reports only flag names, indices, line numbers, and secret categories so
    raw credential values are never echoed into failure messages.
    """
    if not isinstance(source_or_cmd_args, str | Path):
        return _check_argv_hygiene(source_or_cmd_args, check_name)

    if isinstance(source_or_cmd_args, Path):
        if not source_or_cmd_args.is_file():
            return CheckResult(
                name=check_name,
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"Source file not found: {source_or_cmd_args}",
            )
        text = source_or_cmd_args.read_text(encoding="utf-8")
    else:
        text = source_or_cmd_args

    lines = text.splitlines()
    if not lines:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=0,
            message="Empty input provided for CLI token-hygiene check",
        )

    findings: list[str] = []
    for line_no, line in enumerate(lines, start=1):
        for match in _FLAG_VALUE_LINE_RE.finditer(line):
            flag, value = match.group(1), match.group(2)
            if _is_secret_flag(flag) and not _is_safe_secret_value(value):
                findings.append(f"line {line_no} passes literal value via {flag}")
        for label, pattern in _RAW_SECRET_PATTERNS:
            if pattern.search(line):
                findings.append(f"line {line_no} contains raw {label} pattern")

    if findings:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=len(lines),
            message=f"CLI token hygiene violations ({len(findings)}): {'; '.join(findings)}",
            details={"violations": findings},
        )
    return CheckResult(
        name=check_name,
        status=CheckStatus.PASS,
        items_checked=len(lines),
        message=f"Scanned {len(lines)} line(s); 0 secret violations",
    )


def compare_golden_snapshot(
    actual: str,
    snap_path: str | Path,
    *,
    update: bool = False,
    normalize: Callable[[str], str] | None = None,
    check_name: str | None = None,
) -> CheckResult:
    """Compare CLI output against a golden snapshot file with unified diffs.

    When `update=True`, writes the normalized output to `snap_path`; otherwise
    missing snapshots fail loudly rather than auto-creating baselines.
    """
    path = Path(snap_path)
    name = check_name or f"snapshot:{path.name}"
    normalized = normalize(actual) if normalize is not None else actual

    if update:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(normalized, encoding="utf-8")
        line_count = max(1, len(normalized.splitlines()))
        return CheckResult(
            name=name,
            status=CheckStatus.PASS,
            items_checked=line_count,
            message=f"Updated golden snapshot {path}",
            details={"path": str(path), "updated": True},
        )

    if not path.is_file():
        return CheckResult(
            name=name,
            status=CheckStatus.FAIL,
            items_checked=1,
            message=f"Golden snapshot missing: {path} (re-run with update=True to create)",
            details={"path": str(path), "missing": True},
        )

    expected = path.read_text(encoding="utf-8")
    expected_lines = expected.splitlines(keepends=True)
    actual_lines = normalized.splitlines(keepends=True)
    compared = max(1, len(expected_lines), len(actual_lines))
    if normalized == expected:
        return CheckResult(
            name=name,
            status=CheckStatus.PASS,
            items_checked=compared,
            message=f"Output matched snapshot {path.name} ({compared} line(s))",
            details={"path": str(path)},
        )

    diff = "".join(
        difflib.unified_diff(
            expected_lines,
            actual_lines,
            fromfile=f"expected/{path.name}",
            tofile=f"actual/{path.name}",
        )
    )
    return CheckResult(
        name=name,
        status=CheckStatus.FAIL,
        items_checked=compared,
        message=f"Snapshot mismatch for {path.name}:\n{diff[:1500]}",
        details={"path": str(path), "diff": diff},
    )


def _collect_corpus_files(directory: Path, patterns: Sequence[str]) -> list[Path]:
    """Collect sorted unique config corpus files matching the given globs."""
    found: set[Path] = set()
    for pattern in patterns:
        found.update(p for p in directory.glob(pattern) if p.is_file())
    return sorted(found)


def validate_config_corpus(
    cmd_builder: Callable[[Path], Sequence[str]],
    valid_dir: str | Path,
    invalid_dir: str | Path,
    *,
    runner: SubprocessRunner | None = None,
    patterns: Sequence[str] = ("*.json", "*.yaml", "*.yml", "*.toml"),
    gate_name: str = "config-corpus",
    timeout: float | None = None,
    require_invalid_diagnostic: bool = True,
) -> GateReport:
    """Run a CLI config validator against valid and invalid corpus directories.

    Enforces non-empty valid and invalid corpora, exit-zero acceptance for valid
    files, and non-zero (non-timeout) rejection for invalid files.
    """
    exec_runner = runner or SubprocessRunner()
    valid_path = Path(valid_dir)
    invalid_path = Path(invalid_dir)
    report = GateReport(
        gate=gate_name,
        metadata={"valid_dir": str(valid_path), "invalid_dir": str(invalid_path)},
    )

    if not valid_path.is_dir():
        report.add(
            CheckResult(
                name="valid-corpus-present",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"Valid config corpus directory does not exist: {valid_path}",
            )
        )
        return report
    if not invalid_path.is_dir():
        report.add(
            CheckResult(
                name="invalid-corpus-present",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"Invalid config corpus directory does not exist: {invalid_path}",
            )
        )
        return report

    valid_files = _collect_corpus_files(valid_path, patterns)
    invalid_files = _collect_corpus_files(invalid_path, patterns)

    if not valid_files:
        report.add(
            CheckResult(
                name="valid-corpus-non-empty",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"No valid corpus files matched {list(patterns)} in {valid_path}",
            )
        )
    if not invalid_files:
        report.add(
            CheckResult(
                name="invalid-corpus-non-empty",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"No invalid corpus files matched {list(patterns)} in {invalid_path}",
            )
        )

    for cfg_file in valid_files:
        args = tuple(cmd_builder(cfg_file))
        result = exec_runner.run(args, timeout=timeout)
        if result.ok:
            report.add(
                CheckResult(
                    name=f"valid:{cfg_file.name}",
                    status=CheckStatus.PASS,
                    items_checked=1,
                    message=f"Accepted valid config {cfg_file.name}",
                    duration_ms=result.duration_ms,
                )
            )
        else:
            reason = "timed out" if result.timed_out else f"exit={result.returncode}"
            detail = (result.stderr or result.stdout).strip()[:300]
            report.add(
                CheckResult(
                    name=f"valid:{cfg_file.name}",
                    status=CheckStatus.FAIL,
                    items_checked=1,
                    message=f"Rejected valid config {cfg_file.name} ({reason}): {detail}",
                    duration_ms=result.duration_ms,
                )
            )

    for cfg_file in invalid_files:
        args = tuple(cmd_builder(cfg_file))
        result = exec_runner.run(args, timeout=timeout)
        diagnostic = (result.stderr or result.stdout).strip()
        if result.timed_out:
            report.add(
                CheckResult(
                    name=f"invalid:{cfg_file.name}",
                    status=CheckStatus.FAIL,
                    items_checked=1,
                    message=f"Invalid config {cfg_file.name} timed out instead of failing fast",
                    duration_ms=result.duration_ms,
                )
            )
        elif result.returncode == 0:
            report.add(
                CheckResult(
                    name=f"invalid:{cfg_file.name}",
                    status=CheckStatus.FAIL,
                    items_checked=1,
                    message=f"Invalid config {cfg_file.name} was unexpectedly accepted (exit=0)",
                    duration_ms=result.duration_ms,
                )
            )
        elif require_invalid_diagnostic and not diagnostic:
            report.add(
                CheckResult(
                    name=f"invalid:{cfg_file.name}",
                    status=CheckStatus.FAIL,
                    items_checked=1,
                    message=(
                        f"Invalid config {cfg_file.name} exited {result.returncode} "
                        "with empty diagnostic output"
                    ),
                    duration_ms=result.duration_ms,
                )
            )
        else:
            report.add(
                CheckResult(
                    name=f"invalid:{cfg_file.name}",
                    status=CheckStatus.PASS,
                    items_checked=1,
                    message=f"Rejected invalid config {cfg_file.name} (exit={result.returncode})",
                    duration_ms=result.duration_ms,
                )
            )

    return report


def _parse_prometheus_metric_names(metrics_text: str) -> tuple[set[str], int]:
    """Extract declared family and sample metric names from Prometheus text."""
    names: set[str] = set()
    lines_seen = 0
    for raw_line in metrics_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        type_match = _PROM_TYPE_RE.match(line)
        if type_match is not None:
            names.add(type_match.group(1))
            lines_seen += 1
            continue
        if line.startswith("#"):
            continue
        sample_match = _PROM_SAMPLE_RE.match(line)
        if sample_match is not None:
            names.add(sample_match.group(1))
            lines_seen += 1
    return names, lines_seen


def check_metrics_parity(
    expected_names: Collection[str],
    actual_metrics_text: str,
    *,
    allow_extra: bool = True,
    check_name: str = "metrics-parity",
) -> CheckResult:
    """Verify expected Prometheus metric names appear in `/metrics` exposition.

    Fails closed when expected names or parsed metric lines are empty, and
    optionally flags undocumented extra metric names when `allow_extra=False`.
    """
    expected = set(expected_names)
    if not expected:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=0,
            message="No expected metric names provided",
        )
    actual, lines_seen = _parse_prometheus_metric_names(actual_metrics_text)
    if not actual or lines_seen == 0:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=0,
            message="No Prometheus metrics parsed from exposition text",
        )

    missing = sorted(expected - actual)
    extra = sorted(actual - expected) if not allow_extra else []
    details: dict[str, Any] = {
        "expected_count": len(expected),
        "actual_count": len(actual),
        "missing": missing,
        "extra": extra,
    }
    if missing or extra:
        parts: list[str] = []
        if missing:
            parts.append(f"missing={missing}")
        if extra:
            parts.append(f"extra={extra}")
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=len(expected),
            message=f"Metrics parity mismatch ({', '.join(parts)})",
            details=details,
        )
    return CheckResult(
        name=check_name,
        status=CheckStatus.PASS,
        items_checked=len(expected),
        message=f"All {len(expected)} expected metric(s) present ({len(actual)} exposed)",
        details=details,
    )


class CliSuite:
    """Black-box runner executing declarative CLI test cases and smoke checks.

    Accepts either a single executable path/name or a command prefix tuple such
    as `(sys.executable, "tool.py")` and emits structured GateReport results.
    """

    def __init__(
        self,
        binary: str | Sequence[str],
        *,
        runner: SubprocessRunner | None = None,
        default_env: Mapping[str, str] | None = None,
        default_cwd: Path | str | None = None,
    ) -> None:
        """Initialize the CLI suite with a command prefix and optional runner."""
        if isinstance(binary, str):
            if not binary.strip():
                raise ValueError("binary must not be empty")
            self._command_prefix: tuple[str, ...] = (binary,)
        else:
            prefix = tuple(binary)
            if not prefix or not all(part.strip() for part in prefix):
                raise ValueError("binary command sequence must be non-empty")
            self._command_prefix = prefix
        self._runner = runner or SubprocessRunner()
        self._default_env = dict(default_env) if default_env is not None else None
        self._default_cwd = default_cwd

    def _merge_env(self, case_env: Mapping[str, str] | None) -> dict[str, str] | None:
        """Merge suite-level and case-level environment overrides cleanly."""
        if self._default_env is None and case_env is None:
            return None
        merged = dict(self._default_env or {})
        if case_env is not None:
            merged.update(case_env)
        return merged

    def run_case(self, case: CliTestCase, *, update_snapshots: bool = False) -> CheckResult:
        """Execute one CliTestCase and assert exit code, output, and snapshots.

        Converts missing executables and timeouts into explicit FAIL or ERROR
        CheckResult objects while tracking the exact assertion count examined.
        """
        full_args = (*self._command_prefix, *case.args)
        assertions_checked = 0

        if case.check_arg_hygiene:
            hygiene = _check_argv_hygiene(full_args, f"{case.name}:arg-hygiene")
            assertions_checked += 1
            if not hygiene.passed:
                return CheckResult(
                    name=case.name,
                    status=CheckStatus.FAIL,
                    items_checked=assertions_checked,
                    message=hygiene.message,
                    details=hygiene.details,
                )

        cwd = case.cwd if case.cwd is not None else self._default_cwd
        env = self._merge_env(case.env)
        try:
            cmd_res = self._runner.run(
                full_args,
                cwd=cwd,
                env=env,
                timeout=case.timeout,
                stdin=case.stdin,
            )
        except FileNotFoundError as exc:
            return CheckResult(
                name=case.name,
                status=CheckStatus.ERROR,
                items_checked=max(1, assertions_checked + 1),
                message=str(exc),
            )

        if cmd_res.timed_out:
            return CheckResult(
                name=case.name,
                status=CheckStatus.FAIL,
                items_checked=max(1, assertions_checked + 1),
                message=f"CLI case {case.name!r} timed out after {cmd_res.duration_ms:.1f}ms",
                duration_ms=cmd_res.duration_ms,
            )

        failures: list[str] = []
        allowed_codes: int | Collection[int] = case.expected_exit_code
        assertions_checked += 1
        try:
            assert_status_code(cmd_res.returncode, allowed_codes, context=case.name)
        except AssertionError as exc:
            failures.append(str(exc))

        for needle in case.stdout_contains:
            assertions_checked += 1
            try:
                assert_contains(cmd_res.stdout, needle, label=f"{case.name}.stdout")
            except AssertionError as exc:
                failures.append(str(exc))

        for needle in case.stdout_not_contains:
            assertions_checked += 1
            try:
                assert_not_contains(cmd_res.stdout, needle, label=f"{case.name}.stdout")
            except AssertionError as exc:
                failures.append(str(exc))

        if case.stdout_regex is not None:
            assertions_checked += 1
            try:
                assert_regex(cmd_res.stdout, case.stdout_regex, label=f"{case.name}.stdout")
            except AssertionError as exc:
                failures.append(str(exc))

        for needle in case.stderr_contains:
            assertions_checked += 1
            try:
                assert_contains(cmd_res.stderr, needle, label=f"{case.name}.stderr")
            except AssertionError as exc:
                failures.append(str(exc))

        for needle in case.stderr_not_contains:
            assertions_checked += 1
            try:
                assert_not_contains(cmd_res.stderr, needle, label=f"{case.name}.stderr")
            except AssertionError as exc:
                failures.append(str(exc))

        if case.stderr_regex is not None:
            assertions_checked += 1
            try:
                assert_regex(cmd_res.stderr, case.stderr_regex, label=f"{case.name}.stderr")
            except AssertionError as exc:
                failures.append(str(exc))

        if case.snapshot_path is not None:
            assertions_checked += 1
            snap_res = compare_golden_snapshot(
                cmd_res.stdout,
                case.snapshot_path,
                update=update_snapshots,
            )
            if not snap_res.passed:
                failures.append(snap_res.message)

        details: dict[str, Any] = {
            "returncode": cmd_res.returncode,
            "stdout_len": len(cmd_res.stdout),
            "stderr_len": len(cmd_res.stderr),
        }
        if failures:
            return CheckResult(
                name=case.name,
                status=CheckStatus.FAIL,
                items_checked=assertions_checked,
                message="; ".join(failures),
                details=details,
                duration_ms=cmd_res.duration_ms,
            )
        return CheckResult(
            name=case.name,
            status=CheckStatus.PASS,
            items_checked=assertions_checked,
            message=f"Passed {assertions_checked} CLI assertion(s)",
            details=details,
            duration_ms=cmd_res.duration_ms,
        )

    def run_all(
        self,
        cases: Sequence[CliTestCase],
        *,
        gate_name: str = "cli-suite",
        update_snapshots: bool = False,
    ) -> GateReport:
        """Execute a sequence of CLI test cases and aggregate them in a GateReport.

        Records a zero-denominator failure when `cases` is empty.
        """
        report = GateReport(gate=gate_name, metadata={"command": list(self._command_prefix)})
        if not cases:
            report.add(
                CheckResult(
                    name="cli-cases-present",
                    status=CheckStatus.FAIL,
                    items_checked=0,
                    message="No CLI test cases provided",
                )
            )
            return report
        for case in cases:
            report.add(self.run_case(case, update_snapshots=update_snapshots))
        return report

    def run_standard_smoke(
        self,
        *,
        help_args: Sequence[str] = ("--help",),
        version_args: Sequence[str] = ("--version",),
        help_pattern: str = _DEFAULT_HELP_PATTERN,
        version_pattern: str = _DEFAULT_VERSION_PATTERN,
        gate_name: str = "cli-smoke",
    ) -> GateReport:
        """Execute standard `--help` and `--version` smoke checks on the CLI.

        Verifies exit code 0, usage help text, and a semantic version pattern.
        """
        cases = (
            CliTestCase(
                name="help",
                args=tuple(help_args),
                expected_exit_code=0,
                stdout_regex=help_pattern,
            ),
            CliTestCase(
                name="version",
                args=tuple(version_args),
                expected_exit_code=0,
                stdout_regex=version_pattern,
            ),
        )
        return self.run_all(cases, gate_name=gate_name)
