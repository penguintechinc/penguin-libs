"""Polyglot native test and coverage bridge emitting unified GateReports.

Parses LCOV, Cobertura XML, Go coverprofile, and Jest coverage-summary JSON
without faking 100% coverage on zero-branch inputs, and executes Rust, Go,
JS/TS, and Flutter test suites via `SubprocessRunner`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport
from penguin_pytest.core.subprocess_runner import SubprocessRunner

_CONDITION_COV_RE = re.compile(r"\(\s*(\d+)\s*/\s*(\d+)\s*\)")
_GO_MODE_RE = re.compile(r"^mode:\s*(set|count|atomic)\s*$")
_GO_BLOCK_RE = re.compile(r"^(.+?):(\d+)\.\d+,(\d+)\.\d+\s+(\d+)\s+(\d+)\s*$")
_RUST_TEST_RE = re.compile(r"test result:\s*(?:ok|FAILED)\.\s*(\d+)\s+passed;\s*(\d+)\s+failed")
_NEXTEST_RE = re.compile(
    r"Summary\s+\[[^\]]+\]\s+\d+\s+tests?\s+run:\s*(\d+)\s+passed(?:,\s*(\d+)\s+failed)?"
)
_GO_PASS_RE = re.compile(r"^---\s+PASS:", re.MULTILINE)
_GO_FAIL_RE = re.compile(r"^---\s+FAIL:", re.MULTILINE)
_GO_PKG_OK_RE = re.compile(r"^ok\s+\S+", re.MULTILINE)
_GO_PKG_FAIL_RE = re.compile(r"^FAIL\s+\S+", re.MULTILINE)
_JEST_TESTS_RE = re.compile(r"Tests:\s+(?:(\d+)\s+failed,\s*)?(?:\d+\s+skipped,\s*)?(\d+)\s+passed")
_VITEST_TESTS_RE = re.compile(r"Tests\s+(?:(\d+)\s+failed\s*\|\s*)?(\d+)\s+passed")
_NODE_TEST_PASS_RE = re.compile(r"(?:\u2139|#)\s*pass\s+(\d+)")
_NODE_TEST_FAIL_RE = re.compile(r"(?:\u2139|#)\s*fail\s+(\d+)")
_FLUTTER_TEST_RE = re.compile(r"\+(\d+)(?:\s+-(\d+))?:\s+(?:All tests passed!|Some tests failed)")
_ENTITY_DECL_RE = re.compile(r"<!\s*ENTITY\b", re.IGNORECASE)


def _pct(hit: int, total: int) -> float | None:
    """Compute exact percentage or return None when `total == 0`."""
    if total <= 0:
        return None
    return (hit / total) * 100.0


def _format_dim(label: str, hit: int, total: int) -> str:
    """Format one coverage dimension without inventing percentages for 0/0."""
    pct = _pct(hit, total)
    if pct is None:
        return f"{label}: 0/0 (n/a)"
    return f"{label}: {hit}/{total} ({pct:.2f}%)"


@dataclass(frozen=True)
class CoverageSummary:
    """Normalized multi-dimension coverage counts parsed from a native report.

    Preserves raw hit/total counts and returns `None` for any dimension whose
    total is zero so missing branch instrumentation is never disguised as 100%.
    """

    lines_hit: int
    lines_total: int
    branches_hit: int = 0
    branches_total: int = 0
    functions_hit: int = 0
    functions_total: int = 0
    statements_hit: int = 0
    statements_total: int = 0
    format: str = ""
    files_count: int = 0

    @property
    def lines_pct(self) -> float | None:
        """Return exact line coverage percentage, or None when total is zero."""
        return _pct(self.lines_hit, self.lines_total)

    @property
    def branches_pct(self) -> float | None:
        """Return exact branch coverage percentage, or None when total is zero."""
        return _pct(self.branches_hit, self.branches_total)

    @property
    def functions_pct(self) -> float | None:
        """Return exact function coverage percentage, or None when total is zero."""
        return _pct(self.functions_hit, self.functions_total)

    @property
    def statements_pct(self) -> float | None:
        """Return exact statement coverage percentage, or None when total is zero."""
        return _pct(self.statements_hit, self.statements_total)

    def to_dict(self) -> dict[str, Any]:
        """Serialize raw counts and exact/null percentages for JSON reporting."""
        return {
            "format": self.format,
            "files_count": self.files_count,
            "lines_hit": self.lines_hit,
            "lines_total": self.lines_total,
            "lines_pct": self.lines_pct,
            "branches_hit": self.branches_hit,
            "branches_total": self.branches_total,
            "branches_pct": self.branches_pct,
            "functions_hit": self.functions_hit,
            "functions_total": self.functions_total,
            "functions_pct": self.functions_pct,
            "statements_hit": self.statements_hit,
            "statements_total": self.statements_total,
            "statements_pct": self.statements_pct,
        }


def _flush_lcov_record(
    rec: dict[str, int | None],
    totals: dict[str, int],
) -> None:
    """Fold one LCOV file record into aggregated line, branch, and function totals."""
    lf = rec["lf"] if rec["lf"] is not None else rec["da_total"]
    lh = rec["lh"] if rec["lh"] is not None else rec["da_hit"]
    brf = rec["brf"] if rec["brf"] is not None else rec["brda_total"]
    brh = rec["brh"] if rec["brh"] is not None else rec["brda_hit"]
    fnf = rec["fnf"] if rec["fnf"] is not None else rec["fnda_total"]
    fnh = rec["fnh"] if rec["fnh"] is not None else rec["fnda_hit"]
    totals["lines_total"] += int(lf or 0)
    totals["lines_hit"] += int(lh or 0)
    totals["branches_total"] += int(brf or 0)
    totals["branches_hit"] += int(brh or 0)
    totals["functions_total"] += int(fnf or 0)
    totals["functions_hit"] += int(fnh or 0)


def _new_lcov_record() -> dict[str, int | None]:
    """Create a fresh per-file accumulator for LCOV parsing."""
    return {
        "lf": None,
        "lh": None,
        "da_total": 0,
        "da_hit": 0,
        "brf": None,
        "brh": None,
        "brda_total": 0,
        "brda_hit": 0,
        "fnf": None,
        "fnh": None,
        "fnda_total": 0,
        "fnda_hit": 0,
    }


def parse_lcov(text: str) -> CoverageSummary:
    """Parse LCOV coverage text (Rust `llvm-cov`, Flutter, C/C++) into a summary.

    Prefers explicit `LF`/`LH`, `BRF`/`BRH`, and `FNF`/`FNH` record counters
    when present and falls back to `DA`, `BRDA`, and `FNDA` entries per file.
    """
    totals = {
        "lines_hit": 0,
        "lines_total": 0,
        "branches_hit": 0,
        "branches_total": 0,
        "functions_hit": 0,
        "functions_total": 0,
    }
    rec = _new_lcov_record()
    in_record = False
    files_count = 0

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("SF:"):
            if in_record:
                _flush_lcov_record(rec, totals)
                rec = _new_lcov_record()
            in_record = True
            files_count += 1
        elif line == "end_of_record":
            if in_record:
                _flush_lcov_record(rec, totals)
                rec = _new_lcov_record()
                in_record = False
        elif line.startswith("LF:"):
            in_record = True
            rec["lf"] = int(line[3:])
        elif line.startswith("LH:"):
            in_record = True
            rec["lh"] = int(line[3:])
        elif line.startswith("BRF:"):
            in_record = True
            rec["brf"] = int(line[4:])
        elif line.startswith("BRH:"):
            in_record = True
            rec["brh"] = int(line[4:])
        elif line.startswith("FNF:"):
            in_record = True
            rec["fnf"] = int(line[4:])
        elif line.startswith("FNH:"):
            in_record = True
            rec["fnh"] = int(line[4:])
        elif line.startswith("DA:"):
            in_record = True
            parts = line[3:].split(",")
            if len(parts) < 2:
                raise ValueError(f"Malformed LCOV DA line: {line!r}")
            rec["da_total"] = int(rec["da_total"] or 0) + 1
            if int(parts[1]) > 0:
                rec["da_hit"] = int(rec["da_hit"] or 0) + 1
        elif line.startswith("BRDA:"):
            in_record = True
            parts = line[5:].split(",")
            if len(parts) < 4:
                raise ValueError(f"Malformed LCOV BRDA line: {line!r}")
            rec["brda_total"] = int(rec["brda_total"] or 0) + 1
            taken = parts[3]
            if taken != "-" and int(taken) > 0:
                rec["brda_hit"] = int(rec["brda_hit"] or 0) + 1
        elif line.startswith("FNDA:"):
            in_record = True
            parts = line[5:].split(",", 1)
            if len(parts) < 2:
                raise ValueError(f"Malformed LCOV FNDA line: {line!r}")
            rec["fnda_total"] = int(rec["fnda_total"] or 0) + 1
            if int(parts[0]) > 0:
                rec["fnda_hit"] = int(rec["fnda_hit"] or 0) + 1

    if in_record:
        _flush_lcov_record(rec, totals)
    if files_count == 0 and totals["lines_total"] == 0:
        raise ValueError("Empty or invalid LCOV coverage report")

    return CoverageSummary(
        lines_hit=totals["lines_hit"],
        lines_total=totals["lines_total"],
        branches_hit=totals["branches_hit"],
        branches_total=totals["branches_total"],
        functions_hit=totals["functions_hit"],
        functions_total=totals["functions_total"],
        format="lcov",
        files_count=files_count,
    )


class _CoberturaParser(HTMLParser):
    """XXE-free Cobertura XML parser built on stdlib `HTMLParser`."""

    def __init__(self) -> None:
        """Initialize line, branch, and class accumulators."""
        super().__init__(convert_charrefs=True)
        self.saw_coverage = False
        self.saw_line = False
        self.files: set[str] = set()
        self.lines_hit = 0
        self.lines_total = 0
        self.branches_hit = 0
        self.branches_total = 0
        self.header_lines_hit: int | None = None
        self.header_lines_total: int | None = None
        self.header_branches_hit: int | None = None
        self.header_branches_total: int | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Process Cobertura opening elements."""
        self._process_element(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Process Cobertura self-closing elements such as `<line .../>`."""
        self._process_element(tag, attrs)

    def _process_element(self, raw_tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Accumulate coverage header counters, class filenames, and line hits."""
        tag = raw_tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag == "coverage":
            self.saw_coverage = True
            if "lines-valid" in attr_map and "lines-covered" in attr_map:
                self.header_lines_total = int(attr_map["lines-valid"])
                self.header_lines_hit = int(attr_map["lines-covered"])
            if "branches-valid" in attr_map and "branches-covered" in attr_map:
                self.header_branches_total = int(attr_map["branches-valid"])
                self.header_branches_hit = int(attr_map["branches-covered"])
        elif tag == "class":
            filename = attr_map.get("filename", "").strip()
            if filename:
                self.files.add(filename)
        elif tag == "line":
            if "hits" not in attr_map:
                raise ValueError(f"Cobertura <line> missing hits attribute: {attr_map!r}")
            self.saw_line = True
            self.lines_total += 1
            if int(attr_map["hits"]) > 0:
                self.lines_hit += 1
            if attr_map.get("branch", "").lower() == "true":
                cond = attr_map.get("condition-coverage", "")
                match = _CONDITION_COV_RE.search(cond)
                if match is None:
                    raise ValueError(
                        f"Cobertura branch line missing condition-coverage fraction: {cond!r}"
                    )
                self.branches_hit += int(match.group(1))
                self.branches_total += int(match.group(2))


def parse_cobertura_xml(xml_text: str) -> CoverageSummary:
    """Parse Cobertura XML safely without `xml.etree` or entity expansion.

    Rejects `<!ENTITY` declarations outright, sums `<line>` and branch condition
    fractions, and falls back to `<coverage>` header totals when `<line>` tags
    are omitted.
    """
    if not xml_text.strip():
        raise ValueError("Empty Cobertura XML input")
    if _ENTITY_DECL_RE.search(xml_text):
        raise ValueError("Refusing Cobertura XML containing DTD ENTITY declarations")

    parser = _CoberturaParser()
    parser.feed(xml_text)
    parser.close()

    if not parser.saw_coverage and not parser.saw_line:
        raise ValueError("Invalid Cobertura XML: missing <coverage> or <line> elements")

    if parser.saw_line:
        lines_hit, lines_total = parser.lines_hit, parser.lines_total
        branches_hit, branches_total = parser.branches_hit, parser.branches_total
    elif parser.header_lines_total is not None and parser.header_lines_hit is not None:
        lines_hit = parser.header_lines_hit
        lines_total = parser.header_lines_total
        branches_hit = parser.header_branches_hit or 0
        branches_total = parser.header_branches_total or 0
    else:
        raise ValueError("Cobertura XML contains no line coverage entries or header totals")

    return CoverageSummary(
        lines_hit=lines_hit,
        lines_total=lines_total,
        branches_hit=branches_hit,
        branches_total=branches_total,
        format="cobertura",
        files_count=len(parser.files),
    )


def parse_go_coverprofile(text: str) -> CoverageSummary:
    """Parse Go `coverprofile` output into statement and line coverage counts.

    Leaves branch coverage at `0/0` (`branches_pct=None`) because Go's native
    coverprofile format does not emit branch instrumentation counts.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or _GO_MODE_RE.fullmatch(lines[0]) is None:
        raise ValueError("Invalid Go coverprofile: missing valid 'mode:' header")

    statements_total = 0
    statements_hit = 0
    file_lines: dict[tuple[str, int], bool] = {}
    files: set[str] = set()
    blocks = 0

    for raw in lines[1:]:
        match = _GO_BLOCK_RE.fullmatch(raw)
        if match is None:
            raise ValueError(f"Malformed Go coverprofile line: {raw!r}")
        blocks += 1
        file_name = match.group(1)
        start_line = int(match.group(2))
        end_line = int(match.group(3))
        num_stmt = int(match.group(4))
        count = int(match.group(5))
        if end_line < start_line:
            raise ValueError(f"Invalid Go coverprofile line range: {raw!r}")
        files.add(file_name)
        statements_total += num_stmt
        if count > 0:
            statements_hit += num_stmt
        for line_no in range(start_line, end_line + 1):
            key = (file_name, line_no)
            file_lines[key] = file_lines.get(key, False) or (count > 0)

    if blocks == 0:
        raise ValueError("Go coverprofile contains no coverage blocks")

    lines_total = len(file_lines)
    lines_hit = sum(1 for covered in file_lines.values() if covered)
    return CoverageSummary(
        lines_hit=lines_hit,
        lines_total=lines_total,
        branches_hit=0,
        branches_total=0,
        statements_hit=statements_hit,
        statements_total=statements_total,
        format="go",
        files_count=len(files),
    )


def _read_jest_dim(total_obj: Mapping[str, Any], key: str) -> tuple[int, int]:
    """Extract `(covered, total)` integers from a Jest summary dimension dict."""
    raw = total_obj.get(key)
    if not isinstance(raw, Mapping):
        raise ValueError(f"Jest coverage summary missing 'total.{key}' mapping")
    covered = raw.get("covered")
    total = raw.get("total")
    if (
        isinstance(covered, bool)
        or isinstance(total, bool)
        or not isinstance(covered, int)
        or not isinstance(total, int)
    ):
        raise ValueError(f"Jest 'total.{key}' covered/total must be integers")
    if covered < 0 or total < 0 or covered > total:
        raise ValueError(f"Invalid Jest 'total.{key}' counts: {covered}/{total}")
    return covered, total


def parse_jest_coverage_summary(json_text: str) -> CoverageSummary:
    """Parse Jest/Vitest `coverage-summary.json` using raw counts only.

    Ignores pre-computed `"pct"` fields so a tool emitting `pct: 100` for `0/0`
    branches still surfaces as `branches_pct=None`.
    """
    try:
        loaded = json.loads(json_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid Jest coverage summary JSON: {exc}") from exc
    if not isinstance(loaded, Mapping) or "total" not in loaded:
        raise ValueError("Jest coverage summary JSON must be an object containing 'total'")
    total_obj = loaded["total"]
    if not isinstance(total_obj, Mapping):
        raise ValueError("Jest coverage summary 'total' entry must be an object")

    lines_hit, lines_total = _read_jest_dim(total_obj, "lines")
    branches_hit, branches_total = _read_jest_dim(total_obj, "branches")
    functions_hit, functions_total = _read_jest_dim(total_obj, "functions")
    statements_hit, statements_total = _read_jest_dim(total_obj, "statements")
    files_count = sum(1 for key in loaded if key != "total")

    return CoverageSummary(
        lines_hit=lines_hit,
        lines_total=lines_total,
        branches_hit=branches_hit,
        branches_total=branches_total,
        functions_hit=functions_hit,
        functions_total=functions_total,
        statements_hit=statements_hit,
        statements_total=statements_total,
        format="jest",
        files_count=files_count,
    )


def _evaluate_dimension(
    name: str,
    label: str,
    hit: int,
    total: int,
    min_pct: float,
    *,
    required: bool,
) -> CheckResult:
    """Evaluate a single coverage dimension against `min_pct` cleanly."""
    if total == 0:
        if required:
            return CheckResult(
                name=name,
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"{_format_dim(label, hit, total)} — required dimension has zero total",
            )
        return CheckResult(
            name=name,
            status=CheckStatus.PASS,
            items_checked=1,
            message=f"{_format_dim(label, hit, total)} — not required",
        )
    pct = (hit / total) * 100.0
    status = CheckStatus.PASS if pct >= min_pct else CheckStatus.FAIL
    return CheckResult(
        name=name,
        status=status,
        items_checked=total,
        message=f"{_format_dim(label, hit, total)} (min {min_pct:.2f}%)",
        details={"hit": hit, "total": total, "pct": pct, "min_pct": min_pct},
    )


def check_coverage_file(
    fmt: str,
    path: str | Path,
    *,
    min_pct: float = 90.0,
    require_branches: bool = True,
    gate_name: str | None = None,
) -> GateReport:
    """Parse a coverage artifact and enforce independent line and branch thresholds.

    Never treats `0/0` branches as 100%: fails when `require_branches=True`,
    or explicitly logs `0/0 (n/a)` when `require_branches=False`.
    """
    if isinstance(min_pct, bool) or not 0 < min_pct <= 100:
        raise ValueError(f"min_pct must be in (0, 100], got {min_pct!r}")
    norm_fmt = fmt.strip().lower()
    parsers = {
        "lcov": parse_lcov,
        "cobertura": parse_cobertura_xml,
        "go": parse_go_coverprofile,
        "go_coverprofile": parse_go_coverprofile,
        "jest": parse_jest_coverage_summary,
        "jest_summary": parse_jest_coverage_summary,
    }
    if norm_fmt not in parsers:
        allowed = ", ".join(sorted(parsers))
        raise ValueError(f"Unsupported coverage format {fmt!r}; expected one of: {allowed}")

    cov_path = Path(path)
    report = GateReport(
        gate=gate_name or f"coverage-{norm_fmt}",
        metadata={"format": norm_fmt, "path": str(cov_path), "min_pct": min_pct},
    )
    if not cov_path.is_file():
        report.add(
            CheckResult(
                name="coverage-file",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"Coverage file not found: {cov_path}",
            )
        )
        return report

    try:
        summary = parsers[norm_fmt](cov_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        report.add(
            CheckResult(
                name="coverage-parse",
                status=CheckStatus.FAIL,
                items_checked=1,
                message=str(exc),
            )
        )
        return report

    report.metadata["coverage"] = summary.to_dict()
    report.add(
        _evaluate_dimension(
            "coverage-lines",
            "lines",
            summary.lines_hit,
            summary.lines_total,
            min_pct,
            required=True,
        )
    )
    report.add(
        _evaluate_dimension(
            "coverage-branches",
            "branches",
            summary.branches_hit,
            summary.branches_total,
            min_pct,
            required=require_branches,
        )
    )
    if summary.functions_total > 0:
        report.add(
            _evaluate_dimension(
                "coverage-functions",
                "functions",
                summary.functions_hit,
                summary.functions_total,
                min_pct,
                required=True,
            )
        )
    if summary.statements_total > 0:
        report.add(
            _evaluate_dimension(
                "coverage-statements",
                "statements",
                summary.statements_hit,
                summary.statements_total,
                min_pct,
                required=True,
            )
        )
    return report


def parse_native_test_counts(
    language: str,
    output: str,
    *,
    count_pattern: str | None = None,
) -> tuple[int, int]:
    """Extract `(passed, failed)` test counts from native runner stdout/stderr.

    Supports Rust (`cargo test` / `nextest`), Go (`go test -v` / package
    summaries), Jest, Vitest, Node test runner, Flutter, or a custom regex.
    """
    if count_pattern is not None:
        match = re.search(count_pattern, output)
        if match is None:
            return 0, 0
        passed = int(match.group(1))
        failed = int(match.group(2)) if match.lastindex and match.lastindex >= 2 else 0
        return passed, failed

    lang = language.strip().lower()
    if lang == "rust":
        matches = _RUST_TEST_RE.findall(output)
        if matches:
            return sum(int(p) for p, _ in matches), sum(int(f) for _, f in matches)
        nextest = _NEXTEST_RE.findall(output)
        if nextest:
            return (
                sum(int(p) for p, _ in nextest),
                sum(int(f) if f else 0 for _, f in nextest),
            )
        return 0, 0
    if lang == "go":
        passed = len(_GO_PASS_RE.findall(output))
        failed = len(_GO_FAIL_RE.findall(output))
        if passed or failed:
            return passed, failed
        return len(_GO_PKG_OK_RE.findall(output)), len(_GO_PKG_FAIL_RE.findall(output))
    if lang in ("js", "ts", "jest", "vitest", "node"):
        jest_matches = _JEST_TESTS_RE.findall(output)
        if jest_matches:
            return (
                sum(int(p) for _, p in jest_matches),
                sum(int(f) if f else 0 for f, _ in jest_matches),
            )
        vitest_matches = _VITEST_TESTS_RE.findall(output)
        if vitest_matches:
            return (
                sum(int(p) for _, p in vitest_matches),
                sum(int(f) if f else 0 for f, _ in vitest_matches),
            )
        node_pass = _NODE_TEST_PASS_RE.findall(output)
        node_fail = _NODE_TEST_FAIL_RE.findall(output)
        if node_pass or node_fail:
            return sum(int(p) for p in node_pass), sum(int(f) for f in node_fail)
        return 0, 0
    if lang in ("flutter", "dart"):
        flutter_matches = _FLUTTER_TEST_RE.findall(output)
        if flutter_matches:
            last_pass, last_fail = flutter_matches[-1]
            return int(last_pass), int(last_fail) if last_fail else 0
        return 0, 0
    return 0, 0


class NativeSuiteRunner:
    """Execute Rust, Go, JS/TS, and Flutter test commands into GateReports.

    Refuses bare exit-0 passes by parsing native test counts and merging any
    produced coverage report through `check_coverage_file`.
    """

    def __init__(self, *, runner: SubprocessRunner | None = None) -> None:
        """Initialize the native suite bridge with an optional SubprocessRunner."""
        self._runner = runner or SubprocessRunner()

    def run_suite(
        self,
        name: str,
        command: Sequence[str],
        *,
        language: str = "generic",
        cwd: str | Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = 300.0,
        coverage_format: str | None = None,
        coverage_path: str | Path | None = None,
        min_pct: float = 90.0,
        require_branches: bool = True,
        count_pattern: str | None = None,
    ) -> GateReport:
        """Execute a native test command, verify test counts, and check coverage."""
        if (coverage_format is None) != (coverage_path is None):
            raise ValueError("coverage_format and coverage_path must be supplied together")
        report = GateReport(
            gate=name,
            metadata={"language": language, "command": list(command)},
        )
        try:
            cmd_res = self._runner.run(command, cwd=cwd, env=env, timeout=timeout)
        except FileNotFoundError as exc:
            report.add(
                CheckResult(
                    name="native-command",
                    status=CheckStatus.ERROR,
                    items_checked=1,
                    message=str(exc),
                )
            )
            return report

        combined = f"{cmd_res.stdout}\n{cmd_res.stderr}"
        passed_count, failed_count = parse_native_test_counts(
            language,
            combined,
            count_pattern=count_pattern,
        )
        total_count = passed_count + failed_count

        if cmd_res.timed_out:
            report.add(
                CheckResult(
                    name="native-command",
                    status=CheckStatus.FAIL,
                    items_checked=max(1, total_count),
                    message=f"{name} timed out after {cmd_res.duration_ms:.1f}ms",
                    duration_ms=cmd_res.duration_ms,
                )
            )
            return report

        if cmd_res.returncode != 0:
            report.add(
                CheckResult(
                    name="native-command",
                    status=CheckStatus.FAIL,
                    items_checked=max(1, total_count),
                    message=(
                        f"{name} exited {cmd_res.returncode} "
                        f"(passed={passed_count}, failed={failed_count})"
                    ),
                    details={
                        "stdout_tail": cmd_res.stdout[-400:],
                        "stderr_tail": cmd_res.stderr[-400:],
                    },
                    duration_ms=cmd_res.duration_ms,
                )
            )
        else:
            report.add(
                CheckResult(
                    name="native-command",
                    status=CheckStatus.PASS,
                    items_checked=max(1, total_count),
                    message=f"{name} exited 0 (passed={passed_count}, failed={failed_count})",
                    duration_ms=cmd_res.duration_ms,
                )
            )

        if language.lower() != "generic" or count_pattern is not None:
            if total_count == 0:
                report.add(
                    CheckResult(
                        name="native-test-count",
                        status=CheckStatus.FAIL,
                        items_checked=0,
                        message=f"Could not verify executed test count for {language!r}",
                    )
                )
            else:
                count_status = CheckStatus.PASS if failed_count == 0 else CheckStatus.FAIL
                report.add(
                    CheckResult(
                        name="native-test-count",
                        status=count_status,
                        items_checked=total_count,
                        message=(
                            f"Executed {total_count} test(s): "
                            f"{passed_count} passed, {failed_count} failed"
                        ),
                        details={"passed": passed_count, "failed": failed_count},
                    )
                )

        if coverage_format is not None and coverage_path is not None:
            cov_report = check_coverage_file(
                coverage_format,
                coverage_path,
                min_pct=min_pct,
                require_branches=require_branches,
                gate_name=f"{name}-coverage",
            )
            report.extend(cov_report.checks)
            if "coverage" in cov_report.metadata:
                report.metadata["coverage"] = cov_report.metadata["coverage"]
        return report

    def run_rust(
        self,
        command: Sequence[str] = ("cargo", "test"),
        *,
        cwd: str | Path | None = None,
        coverage_path: str | Path | None = None,
        min_pct: float = 90.0,
        require_branches: bool = True,
    ) -> GateReport:
        """Execute a Rust cargo test/nextest suite with optional LCOV coverage."""
        cov_fmt = "lcov" if coverage_path is not None else None
        return self.run_suite(
            "rust-native",
            command,
            language="rust",
            cwd=cwd,
            coverage_format=cov_fmt,
            coverage_path=coverage_path,
            min_pct=min_pct,
            require_branches=require_branches,
        )

    def run_go(
        self,
        command: Sequence[str] = ("go", "test", "-race", "-v", "./..."),
        *,
        cwd: str | Path | None = None,
        coverage_path: str | Path | None = None,
        min_pct: float = 90.0,
        require_branches: bool = False,
    ) -> GateReport:
        """Execute a Go test suite with optional coverprofile threshold check."""
        cov_fmt = "go" if coverage_path is not None else None
        return self.run_suite(
            "go-native",
            command,
            language="go",
            cwd=cwd,
            coverage_format=cov_fmt,
            coverage_path=coverage_path,
            min_pct=min_pct,
            require_branches=require_branches,
        )

    def run_jest(
        self,
        command: Sequence[str] = ("npm", "test"),
        *,
        cwd: str | Path | None = None,
        coverage_path: str | Path | None = None,
        min_pct: float = 90.0,
        require_branches: bool = True,
    ) -> GateReport:
        """Execute a JS/TS Jest suite with optional coverage-summary.json check."""
        cov_fmt = "jest" if coverage_path is not None else None
        return self.run_suite(
            "jest-native",
            command,
            language="jest",
            cwd=cwd,
            coverage_format=cov_fmt,
            coverage_path=coverage_path,
            min_pct=min_pct,
            require_branches=require_branches,
        )

    def run_flutter(
        self,
        command: Sequence[str] = ("flutter", "test", "--coverage"),
        *,
        cwd: str | Path | None = None,
        coverage_path: str | Path | None = None,
        min_pct: float = 90.0,
        require_branches: bool = True,
    ) -> GateReport:
        """Execute a Flutter test suite with optional LCOV coverage check."""
        cov_fmt = "lcov" if coverage_path is not None else None
        return self.run_suite(
            "flutter-native",
            command,
            language="flutter",
            cwd=cwd,
            coverage_format=cov_fmt,
            coverage_path=coverage_path,
            min_pct=min_pct,
            require_branches=require_branches,
        )
