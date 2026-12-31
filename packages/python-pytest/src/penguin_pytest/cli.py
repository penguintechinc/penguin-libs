"""Command-line entry point (`ptf`) for PenguinTech standardized test gates.

Provides subcommands to list suites and run repository, OTel NDJSON, K8s
manifest, static-site, and coverage-report gates with table or JSON output.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from penguin_pytest.core.config import K8sConfig, load_config
from penguin_pytest.core.profiles import list_profiles, render_profile_yaml
from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport
from penguin_pytest.infra.containers import check_dockerfiles_in_repo
from penguin_pytest.infra.k8s_helm import check_k8s_manifests
from penguin_pytest.infra.logging_conformance import check_logging_conformance
from penguin_pytest.infra.otel_sink import OtelEmissionSuite, parse_collector_ndjson
from penguin_pytest.infra.runner_routing import check_workflow_policies
from penguin_pytest.infra.supply_chain import (
    check_gate_masking,
    check_no_stubs,
    check_pinned_deps,
    check_python_ast_guards,
)
from penguin_pytest.standard_tests.registry import run_standard_suites
from penguin_pytest.web_cli.native_bridge import check_coverage_file
from penguin_pytest.web_cli.static_site import check_static_site

_PRUNED_DIRS = frozenset({".git", ".venv", ".worktrees", "__pycache__", "node_modules", "vendor"})

REGISTERED_SUITES: tuple[dict[str, str], ...] = (
    {"package": "core", "module": "config", "purpose": "YAML/env TargetConfig loaders"},
    {"package": "core", "module": "profiles", "purpose": "Built-in profiles and YAML renderer"},
    {"package": "core", "module": "results", "purpose": "CheckResult, GateReport, JUnit/JSON"},
    {"package": "core", "module": "assertions", "purpose": "Fail-loud DTO/UUID/PII/mask checks"},
    {"package": "core", "module": "subprocess_runner", "purpose": "Hermetic redacted CLI runner"},
    {"package": "core", "module": "sandbox", "purpose": "Isolated GitSandbox and decoy hashing"},
    {"package": "core", "module": "sabotage", "purpose": "Mutation-proof SabotageRunner"},
    {"package": "core", "module": "plugin", "purpose": "Pytest markers, fixtures, floor guard"},
    {"package": "api", "module": "http_client", "purpose": "TLS/Host/CF-Access HTTP client"},
    {"package": "api", "module": "health", "purpose": "Health, readiness, security headers"},
    {"package": "api", "module": "auth_tenancy", "purpose": "JWT, tenant isolation, scope matrix"},
    {"package": "api", "module": "crud_filters", "purpose": "CRUD, UUID, filter, pagination"},
    {"package": "api", "module": "licensing", "purpose": "PostHog flags, tiers, overage"},
    {"package": "api", "module": "grpc_suite", "purpose": "gRPC health, JWT metadata, SPIFFE"},
    {"package": "api", "module": "contracts", "purpose": "OpenAPI, API gaps, webhooks, parity"},
    {"package": "infra", "module": "otel_sink", "purpose": "OTLP sink, NDJSON parser, signal gate"},
    {
        "package": "infra",
        "module": "logging_conformance",
        "purpose": "Sanctioned logger enforcement",
    },
    {"package": "infra", "module": "k8s_helm", "purpose": "K8s baselines, Kyverno, FakeKubectl"},
    {"package": "infra", "module": "containers", "purpose": "Dockerfile rootless/pinning checks"},
    {"package": "infra", "module": "supply_chain", "purpose": "Masking, stubs, pins, AST, ratchet"},
    {
        "package": "infra",
        "module": "runner_routing",
        "purpose": "Workflow dal2alpha/cleanup policy",
    },
    {"package": "web_cli", "module": "cli_suite", "purpose": "CLI contracts, goldens, corpus"},
    {"package": "web_cli", "module": "web_smoke", "purpose": "HTTP/Playwright smoke checks"},
    {"package": "web_cli", "module": "css_bundle", "purpose": "CSS bundle classes and dimensions"},
    {"package": "web_cli", "module": "static_site", "purpose": "XSS, links, a11y, SEO, testid"},
    {"package": "web_cli", "module": "native_bridge", "purpose": "Native runners & coverage gates"},
    {"package": "mocks", "module": "http_server", "purpose": "Loopback scripted HTTP mock server"},
    {
        "package": "mocks",
        "module": "oauth2_server",
        "purpose": "Loopback OAuth2/OIDC/DCR mock server",
    },
    {
        "package": "mocks",
        "module": "license_server",
        "purpose": "Loopback license/PostHog mock server",
    },
    {"package": "mocks", "module": "webhook_sink", "purpose": "Loopback HMAC/PII webhook receiver"},
    {"package": "mocks", "module": "cli_shim", "purpose": "Temp-dir fake binary CLI shims"},
    {"package": "mocks", "module": "tcp_server", "purpose": "Loopback scripted raw TCP server"},
    {
        "package": "standard_tests",
        "module": "registry",
        "purpose": "Registry & runner for 16 test_std_* suites",
    },
)


def _emit_report(report: GateReport, *, as_json: bool, stream: TextIO) -> int:
    """Write a GateReport as JSON or Markdown table and return its exit code."""
    output = report.to_json() if as_json else report.to_table()
    stream.write(f"{output}\n")
    return report.exit_code()


def _error_report(gate: str, check_name: str, message: str) -> GateReport:
    """Build a failed GateReport recording an input or runtime error."""
    return GateReport(
        gate=gate,
        checks=[
            CheckResult(
                name=check_name,
                status=CheckStatus.ERROR,
                items_checked=0,
                message=message,
            )
        ],
    )


def _count_dockerfiles(repo_root: Path) -> int:
    """Count Dockerfiles under `repo_root` while pruning ignored directories."""
    count = 0
    for _current, dirs, files in os.walk(repo_root):
        dirs[:] = sorted(d for d in dirs if d not in _PRUNED_DIRS)
        for name in files:
            if (
                name == "Dockerfile"
                or name.startswith("Dockerfile.")
                or name.endswith(".Dockerfile")
            ):
                count += 1
    return count


def _cmd_list_suites(args: argparse.Namespace, stream: TextIO) -> int:
    """Emit all registered framework suites and modules with explicit count."""
    if args.json:
        payload = {
            "count": len(REGISTERED_SUITES),
            "suites": list(REGISTERED_SUITES),
        }
        stream.write(f"{json.dumps(payload, indent=2, sort_keys=True)}\n")
        return 0
    stream.write("| package | module | purpose |\n")
    stream.write("| --- | --- | --- |\n")
    for entry in REGISTERED_SUITES:
        stream.write(f"| {entry['package']} | {entry['module']} | {entry['purpose']} |\n")
    stream.write(f"\nsuites={len(REGISTERED_SUITES)}\n")
    return 0


def _cmd_list_profiles(args: argparse.Namespace, stream: TextIO) -> int:
    """Emit all built-in repository profiles with required and optional suites."""
    profiles = list_profiles()
    if args.json:
        payload = {
            "count": len(profiles),
            "profiles": [
                {
                    "name": p.name,
                    "description": p.description,
                    "required_suites": list(p.required_suites),
                    "optional_suites": list(p.optional_suites),
                }
                for p in profiles
            ],
        }
        stream.write(f"{json.dumps(payload, indent=2, sort_keys=True)}\n")
        return 0
    stream.write("| profile | required | optional | description |\n")
    stream.write("| --- | --- | --- | --- |\n")
    for profile in profiles:
        req = ", ".join(profile.required_suites)
        opt = ", ".join(profile.optional_suites)
        stream.write(f"| {profile.name} | {req} | {opt} | {profile.description} |\n")
    stream.write(f"\nprofiles={len(profiles)}\n")
    return 0


def _cmd_init(args: argparse.Namespace, stream: TextIO) -> int:
    """Render a starter ``ptf.yaml`` for a built-in profile to stdout or a file."""
    try:
        rendered = render_profile_yaml(args.profile, repo_name=args.repo_name)
    except (KeyError, ValueError) as exc:
        return _emit_report(
            _error_report("init", "profile", str(exc)),
            as_json=False,
            stream=stream,
        )
    if args.output == "-":
        stream.write(rendered)
        return 0
    out_path = Path(args.output)
    if out_path.exists() and not args.force:
        return _emit_report(
            _error_report(
                "init",
                "output",
                f"Refusing to overwrite existing file {out_path}; pass --force to replace",
            ),
            as_json=False,
            stream=stream,
        )
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    except OSError as exc:
        return _emit_report(
            _error_report("init", "output", str(exc)),
            as_json=False,
            stream=stream,
        )
    stream.write(f"wrote {out_path} (profile={args.profile}, repo={args.repo_name})\n")
    return 0


def _cmd_run(args: argparse.Namespace, stream: TextIO) -> int:
    """Load ``ptf.yaml``, run active standard suites, and optionally emit JUnit XML."""
    try:
        cfg = load_config(args.config)
        report = run_standard_suites(
            cfg,
            profile_override=args.profile,
            suites_override=args.suite,
        )
    except (FileNotFoundError, KeyError, ValueError, OSError) as exc:
        report = _error_report("standard-suites", "config", str(exc))
    if args.junit_xml:
        junit_path = Path(args.junit_xml)
        junit_path.parent.mkdir(parents=True, exist_ok=True)
        junit_path.write_text(report.to_junit_xml(), encoding="utf-8")
    return _emit_report(report, as_json=args.json, stream=stream)


def _cmd_check_repo(args: argparse.Namespace, stream: TextIO) -> int:
    """Run static repository gates and aggregate outcomes into one GateReport."""
    repo_path = Path(args.path).resolve()
    gate_name = f"check-repo:{repo_path.name or 'repo'}"
    if not repo_path.is_dir():
        return _emit_report(
            _error_report(gate_name, "repo-dir", f"Repository directory not found: {repo_path}"),
            as_json=args.json,
            stream=stream,
        )
    if args.min_coverage <= 0 or args.min_coverage > 100:
        return _emit_report(
            _error_report(
                gate_name,
                "min-coverage",
                f"--min-coverage must be in (0, 100], got {args.min_coverage}",
            ),
            as_json=args.json,
            stream=stream,
        )

    source_dirs = tuple(args.source_dir) if args.source_dir else ("src", "services")
    sub_reports: list[GateReport] = [
        check_logging_conformance(repo_path, source_dirs=source_dirs),
        check_gate_masking(repo_path),
        check_no_stubs(repo_path),
        check_pinned_deps(repo_path),
        check_python_ast_guards(repo_path, source_dirs=source_dirs),
        check_workflow_policies(repo_path),
    ]

    dockerfile_count = _count_dockerfiles(repo_path)
    not_applicable: list[str] = []
    if dockerfile_count > 0 or args.require_dockerfiles:
        sub_reports.append(check_dockerfiles_in_repo(repo_path))
    else:
        not_applicable.append("dockerfiles (0 found; pass --require-dockerfiles to enforce)")

    report = GateReport(
        gate=gate_name,
        metadata={
            "repo_root": str(repo_path),
            "min_coverage": args.min_coverage,
            "source_dirs": list(source_dirs),
            "dockerfiles_found": dockerfile_count,
            "not_applicable": not_applicable,
        },
    )
    for sub in sub_reports:
        for check in sub.checks:
            report.add(
                CheckResult(
                    name=f"{sub.gate}:{check.name}",
                    status=check.status,
                    items_checked=check.items_checked,
                    message=check.message,
                    details=check.details,
                    duration_ms=check.duration_ms,
                )
            )
    if not_applicable and not args.json:
        stream.write(f"note: not applicable: {'; '.join(not_applicable)}\n")
    return _emit_report(report, as_json=args.json, stream=stream)


def _cmd_check_otel(args: argparse.Namespace, stream: TextIO) -> int:
    """Parse an OTLP collector NDJSON file and evaluate signal thresholds."""
    try:
        counts, payloads = parse_collector_ndjson(args.file)
        suite = OtelEmissionSuite(
            min_logs=args.min_logs,
            min_metrics=args.min_metrics,
            min_histograms=args.min_histograms,
            min_spans=args.min_spans,
        )
        report = suite.evaluate(counts, payloads, print_summary=False)
    except (FileNotFoundError, ValueError, OSError) as exc:
        report = _error_report("otel-emission", "otel-ndjson", str(exc))
    return _emit_report(report, as_json=args.json, stream=stream)


def _cmd_check_k8s(args: argparse.Namespace, stream: TextIO) -> int:
    """Validate Kubernetes manifests against baseline security policies."""
    k8s_cfg = K8sConfig(namespace=args.namespace)
    try:
        report = check_k8s_manifests(args.path, config=k8s_cfg, env=args.env)
    except (FileNotFoundError, ValueError, OSError) as exc:
        report = _error_report("k8s-manifests", "k8s-input", str(exc))
    return _emit_report(report, as_json=args.json, stream=stream)


def _cmd_check_site(args: argparse.Namespace, stream: TextIO) -> int:
    """Validate a built static-site directory for XSS, links, a11y, and SEO."""
    try:
        report = check_static_site(args.path, max_a11y_issues=args.max_a11y_issues)
    except (FileNotFoundError, ValueError, OSError) as exc:
        report = _error_report("static-site", "site-input", str(exc))
    return _emit_report(report, as_json=args.json, stream=stream)


def _cmd_check_coverage(args: argparse.Namespace, stream: TextIO) -> int:
    """Evaluate a coverage report file against minimum line/branch thresholds."""
    try:
        report = check_coverage_file(
            args.format,
            args.file,
            min_pct=args.min,
            require_branches=not args.allow_missing_branches,
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        report = _error_report(f"coverage:{args.format}", "coverage-input", str(exc))
    return _emit_report(report, as_json=args.json, stream=stream)


def build_parser() -> argparse.ArgumentParser:
    """Construct the top-level argparse parser for the `ptf` CLI."""
    parser = argparse.ArgumentParser(
        prog="ptf",
        description="PenguinTech standardized test and gate framework CLI.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser("list-suites", help="List registered framework modules.")
    list_parser.add_argument("--json", action="store_true", help="Emit JSON output.")

    profiles_parser = subparsers.add_parser(
        "list-profiles", help="List built-in repository profiles."
    )
    profiles_parser.add_argument("--json", action="store_true", help="Emit JSON output.")

    init_parser = subparsers.add_parser(
        "init", help="Generate a starter ptf.yaml for a built-in profile."
    )
    init_parser.add_argument("--profile", required=True, help="Profile name.")
    init_parser.add_argument(
        "--repo-name",
        default="my-service",
        help="Repository name recorded in generated YAML (default: my-service).",
    )
    init_parser.add_argument(
        "--output",
        default="tests/ptf.yaml",
        help="Destination path or '-' for stdout (default: tests/ptf.yaml).",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite output path if it already exists.",
    )

    run_parser = subparsers.add_parser(
        "run", help="Run standardized test suites from a ptf.yaml config."
    )
    run_parser.add_argument("--config", required=True, help="Path to ptf.yaml configuration.")
    run_parser.add_argument("--profile", default=None, help="Override configured profile name.")
    run_parser.add_argument(
        "--suite",
        action="append",
        default=None,
        help="Run only the specified suite ID(s) (repeatable).",
    )
    run_parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    run_parser.add_argument(
        "--junit-xml",
        default=None,
        help="Write JUnit XML report to this path.",
    )

    repo_parser = subparsers.add_parser("check-repo", help="Run static gates on a repository.")
    repo_parser.add_argument("path", help="Path to the repository root directory.")
    repo_parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    repo_parser.add_argument(
        "--min-coverage",
        type=float,
        default=90.0,
        help="Target coverage percentage recorded in report metadata.",
    )
    repo_parser.add_argument(
        "--source-dir",
        action="append",
        default=None,
        help="Source directory relative to repo root (repeatable; default src, services).",
    )
    repo_parser.add_argument(
        "--require-dockerfiles",
        action="store_true",
        help="Fail when zero Dockerfiles are present in the repository.",
    )

    otel_parser = subparsers.add_parser("check-otel", help="Validate OTLP collector NDJSON.")
    otel_parser.add_argument("file", help="Path to OTLP/JSON NDJSON file.")
    otel_parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    otel_parser.add_argument("--min-logs", type=int, default=1, help="Minimum log records.")
    otel_parser.add_argument("--min-metrics", type=int, default=1, help="Minimum metric entries.")
    otel_parser.add_argument(
        "--min-histograms",
        type=int,
        default=1,
        help="Minimum histogram metrics.",
    )
    otel_parser.add_argument("--min-spans", type=int, default=0, help="Minimum trace spans.")

    k8s_parser = subparsers.add_parser("check-k8s", help="Validate Kubernetes YAML manifests.")
    k8s_parser.add_argument("path", help="Path to manifest file or directory.")
    k8s_parser.add_argument("--env", default="beta", help="Target environment (default: beta).")
    k8s_parser.add_argument("--namespace", default="", help="Expected workload namespace.")
    k8s_parser.add_argument("--json", action="store_true", help="Emit JSON output.")

    site_parser = subparsers.add_parser("check-site", help="Validate built static-site HTML.")
    site_parser.add_argument("path", help="Path to built site directory.")
    site_parser.add_argument(
        "--max-a11y-issues",
        type=int,
        default=0,
        help="Maximum allowed accessibility issues (default: 0).",
    )
    site_parser.add_argument("--json", action="store_true", help="Emit JSON output.")

    cov_parser = subparsers.add_parser("check-coverage", help="Check a coverage report file.")
    cov_parser.add_argument(
        "format",
        choices=("lcov", "cobertura", "go", "jest"),
        help="Coverage file format.",
    )
    cov_parser.add_argument("file", help="Path to coverage report file.")
    cov_parser.add_argument("--min", type=float, default=90.0, help="Minimum coverage percentage.")
    cov_parser.add_argument(
        "--allow-missing-branches",
        action="store_true",
        help="Report 0/0 branches as n/a instead of failing.",
    )
    cov_parser.add_argument("--json", action="store_true", help="Emit JSON output.")

    return parser


def main(argv: Sequence[str] | None = None, *, stream: TextIO | None = None) -> int:
    """Parse CLI arguments, dispatch the requested `ptf` gate, and return exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    out = sys.stdout if stream is None else stream

    if args.command == "list-suites":
        return _cmd_list_suites(args, out)
    if args.command == "list-profiles":
        return _cmd_list_profiles(args, out)
    if args.command == "init":
        return _cmd_init(args, out)
    if args.command == "run":
        return _cmd_run(args, out)
    if args.command == "check-repo":
        return _cmd_check_repo(args, out)
    if args.command == "check-otel":
        return _cmd_check_otel(args, out)
    if args.command == "check-k8s":
        return _cmd_check_k8s(args, out)
    if args.command == "check-site":
        return _cmd_check_site(args, out)
    if args.command == "check-coverage":
        return _cmd_check_coverage(args, out)
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
