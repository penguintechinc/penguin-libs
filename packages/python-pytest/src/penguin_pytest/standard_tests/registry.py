"""Canonical registry and runners for the 16 standardized PenguinTech suites.

Maps every ID in ``STANDARD_SUITE_IDS`` to a typed runner returning a
denominator-enforced ``GateReport`` and handles profile and exemption resolution.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

from penguin_pytest.api.auth_tenancy import AuthTenancySuite, EphemeralJwtFactory
from penguin_pytest.api.contracts import check_frontend_api_gaps, validate_openapi_spec
from penguin_pytest.api.crud_filters import CrudFilterPaginationSuite, CrudResourceSpec
from penguin_pytest.api.health import HealthProbeSuite
from penguin_pytest.api.http_client import HttpClient
from penguin_pytest.api.licensing import (
    LICENSE_TIERS,
    LicensingFlagSuite,
    is_license_bypass_domain,
)
from penguin_pytest.core.config import ServiceConfig, TargetConfig
from penguin_pytest.core.profiles import PROFILES, STANDARD_SUITE_IDS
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
from penguin_pytest.web_cli.cli_suite import (
    CliSuite,
    CliTestCase,
    check_cli_token_hygiene,
    validate_config_corpus,
)
from penguin_pytest.web_cli.css_bundle import check_css_bundle_classes
from penguin_pytest.web_cli.native_bridge import check_coverage_file
from penguin_pytest.web_cli.static_site import check_static_site
from penguin_pytest.web_cli.web_smoke import HttpWebSmokeSuite

_STANDARD_SUITE_ID_SET = frozenset(STANDARD_SUITE_IDS)
_DEFAULT_HELP_REGEX = r"(?i)(usage|options|commands|flags|help)"


@dataclass(frozen=True)
class StandardSuiteSpec:
    """Metadata and callable runner for one canonical standardized test suite.

    Binds a suite ID to its pytest module name, registered marker, summary, and
    ``TargetConfig -> GateReport`` execution function.
    """

    suite_id: str
    module_name: str
    marker: str
    description: str
    runner: Callable[[TargetConfig], GateReport]


def _fail_report(suite_id: str, check_name: str, message: str) -> GateReport:
    """Build a failed zero-denominator GateReport for missing prerequisites."""
    return GateReport(
        gate=suite_id,
        checks=[
            CheckResult(
                name=check_name,
                status=CheckStatus.FAIL,
                items_checked=0,
                message=message,
            )
        ],
    )


def _extend_prefixed(target: GateReport, prefix: str, sub: GateReport) -> None:
    """Append every check from *sub* into *target* prefixed with *prefix*."""
    for check in sub.checks:
        target.add(
            CheckResult(
                name=f"{prefix}:{check.name}",
                status=check.status,
                items_checked=check.items_checked,
                message=check.message,
                details=check.details,
                duration_ms=check.duration_ms,
            )
        )


def _require_service_client(
    suite_id: str,
    config: TargetConfig,
) -> tuple[ServiceConfig | None, HttpClient | None, GateReport | None]:
    """Return primary service and HttpClient or a fail-loud GateReport."""
    svc = config.primary_service
    if svc is None or not svc.base_url.strip():
        return (
            None,
            None,
            _fail_report(
                suite_id,
                f"{suite_id}-config",
                f"Suite {suite_id!r} requires a primary service with a non-empty base_url",
            ),
        )
    try:
        client = HttpClient.from_service(svc, auth_config=config.auth, max_retries=0)
    except ValueError as exc:
        return None, None, _fail_report(suite_id, f"{suite_id}-config", str(exc))
    return svc, client, None


def _load_route_list(path: Path) -> list[str]:
    """Load route strings from a JSON, YAML, or newline-delimited text file."""
    if not path.is_file():
        raise FileNotFoundError(f"Route file not found: {path}")
    raw = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    if suffix == ".json":
        parsed = json.loads(raw)
    elif suffix in {".yml", ".yaml"}:
        parsed = yaml.safe_load(raw)
    else:
        return [
            line.strip()
            for line in raw.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        raise ValueError(f"Route file {path} must contain a list of strings")
    return list(parsed)


def _run_repo_hygiene(config: TargetConfig) -> GateReport:
    """Run gate-masking, no-stubs, pinned-deps, and Python AST hygiene gates."""
    root = config.repo.root
    source_dirs = config.repo.source_dirs
    report = GateReport(
        gate="repo_hygiene",
        metadata={"repo_root": str(root), "source_dirs": list(source_dirs)},
    )
    sub_reports = (
        check_gate_masking(root),
        check_no_stubs(root, source_dirs=source_dirs),
        check_pinned_deps(root),
        check_python_ast_guards(root, source_dirs=source_dirs),
    )
    for sub in sub_reports:
        _extend_prefixed(report, sub.gate, sub)
    return report


def _run_logging_conformance(config: TargetConfig) -> GateReport:
    """Validate sanctioned logging imports and absence of raw logging calls."""
    return check_logging_conformance(config.repo.root, source_dirs=config.repo.source_dirs)


def _run_containers(config: TargetConfig) -> GateReport:
    """Validate all Dockerfiles in the repository, failing loudly when absent."""
    report = check_dockerfiles_in_repo(config.repo.root)
    if (
        len(report.checks) == 1
        and report.checks[0].name == "dockerfiles-discovered"
        and report.checks[0].items_checked == 0
    ):
        hint = (
            f"{report.checks[0].message}; add a Dockerfile or set "
            "suites.not_applicable.containers with a reason"
        )
        return _fail_report("containers", "dockerfiles-discovered", hint)
    return report


def _run_k8s_helm(config: TargetConfig) -> GateReport:
    """Validate Kubernetes manifests or rendered Helm output against baselines."""
    k8s_path = config.suites.k8s_manifests_path or config.k8s.chart_path
    if k8s_path is None:
        return _fail_report(
            "k8s_helm",
            "k8s_helm-config",
            "Suite 'k8s_helm' requires suites.k8s_manifests_path or k8s.chart_path",
        )
    return check_k8s_manifests(k8s_path, config=config.k8s, env=config.suites.k8s_env)


def _run_workflow_policies(config: TargetConfig) -> GateReport:
    """Audit GitHub Actions workflows for runner routing, masking, and cleanup."""
    return check_workflow_policies(config.repo.root)


def _run_otel(config: TargetConfig) -> GateReport:
    """Parse collector NDJSON telemetry and assert configured signal thresholds."""
    ndjson_path = config.suites.otel_ndjson_path
    if ndjson_path is None:
        return _fail_report(
            "otel",
            "otel-config",
            "Suite 'otel' requires suites.otel_ndjson_path",
        )
    try:
        counts, payloads = parse_collector_ndjson(ndjson_path)
    except (FileNotFoundError, ValueError, OSError) as exc:
        return _fail_report("otel", "otel-ndjson", str(exc))
    suite = OtelEmissionSuite(config.otel)
    return suite.evaluate(counts, payloads, print_summary=False)


def _run_health(config: TargetConfig) -> GateReport:
    """Probe primary service health, readiness, security headers, and latency."""
    svc, client, err = _require_service_client("health", config)
    if err is not None or svc is None or client is None:
        return err or _fail_report("health", "health-config", "primary service client unavailable")
    suite = HealthProbeSuite(
        client,
        health_path=svc.health_path,
        liveness_path=svc.health_path,
        readiness_path=svc.ready_path,
    )
    return suite.run()


def _run_auth_tenancy(config: TargetConfig) -> GateReport:
    """Run invalid-JWT, optional tenant-isolation, and optional DTO/PII checks."""
    _svc, client, err = _require_service_client("auth_tenancy", config)
    if err is not None or client is None:
        return err or _fail_report(
            "auth_tenancy", "auth_tenancy-config", "primary service client unavailable"
        )
    suites = config.suites
    if not suites.auth_protected_path.strip():
        return _fail_report(
            "auth_tenancy",
            "auth_tenancy-config",
            "Suite 'auth_tenancy' requires suites.auth_protected_path",
        )
    jwt_factory = EphemeralJwtFactory(
        issuer=config.auth.oidc_issuer or "https://auth.penguintech.test",
        audience=config.auth.expected_audience or "penguintech-api",
    )
    try:
        suite = AuthTenancySuite(
            client,
            jwt_factory,
            tenant_header=config.auth.tenant_header,
            tenant_a=suites.auth_tenant_a or None,
            tenant_b=suites.auth_tenant_b or None,
        )
    except ValueError as exc:
        return _fail_report("auth_tenancy", "auth_tenancy-config", str(exc))

    report = GateReport(
        gate="auth_tenancy",
        metadata={"protected_path": suites.auth_protected_path},
    )
    try:
        report.add(suite.check_invalid_tokens("GET", suites.auth_protected_path))
        if suites.auth_tenant_a and suites.auth_tenant_b:
            report.add(suite.check_tenant_isolation("GET", suites.auth_protected_path))
        if suites.auth_expected_dto_fields:
            report.add(
                suite.check_response_dto(
                    "GET",
                    suites.auth_protected_path,
                    expected_fields=suites.auth_expected_dto_fields,
                )
            )
    except (OSError, ValueError, RuntimeError) as exc:
        report.add(
            CheckResult(
                name="auth_tenancy-error",
                status=CheckStatus.ERROR,
                items_checked=1,
                message=str(exc),
            )
        )
    return report


def _run_crud_filters(config: TargetConfig) -> GateReport:
    """Exercise CRUD lifecycle, filters, and pagination against the target API."""
    _svc, client, err = _require_service_client("crud_filters", config)
    if err is not None or client is None:
        return err or _fail_report(
            "crud_filters", "crud_filters-config", "primary service client unavailable"
        )
    suites = config.suites
    if not suites.crud_collection_path.strip():
        return _fail_report(
            "crud_filters",
            "crud_filters-config",
            "Suite 'crud_filters' requires suites.crud_collection_path",
        )
    resource_name = config.repo.name or "resource"
    single_filters = (
        {suites.crud_filter_field: suites.crud_filter_value}
        if suites.crud_filter_field.strip()
        else {}
    )
    spec = CrudResourceSpec(
        name=resource_name,
        collection_path=suites.crud_collection_path,
        create_payload=dict(suites.crud_create_payload),
        update_payload=dict(suites.crud_create_payload),
        single_filters=single_filters,
    )
    suite = CrudFilterPaginationSuite(client)
    report = GateReport(
        gate="crud_filters",
        metadata={"collection_path": suites.crud_collection_path},
    )
    try:
        if suites.crud_create_payload:
            report.add(suite.check_crud_lifecycle(spec))
        if single_filters:
            report.add(suite.check_filters(spec))
        report.add(suite.check_pagination(spec))
    except (OSError, ValueError, RuntimeError) as exc:
        report.add(
            CheckResult(
                name="crud_filters-error",
                status=CheckStatus.ERROR,
                items_checked=1,
                message=str(exc),
            )
        )
    return report


def _probe_licensing_endpoint(
    client: HttpClient,
    check_name: str,
    path: str,
    *,
    expect_tier: bool,
) -> CheckResult:
    """Probe a licensing tier or feature-flag HTTP endpoint and verify its schema."""
    try:
        resp = client.get(path)
    except (OSError, ValueError, RuntimeError) as exc:
        return CheckResult(
            name=check_name,
            status=CheckStatus.ERROR,
            items_checked=1,
            message=f"GET {path} raised {type(exc).__name__}: {exc}",
        )
    if resp.status_code != 200:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=1,
            message=f"GET {path} returned {resp.status_code}; expected 200",
            duration_ms=resp.duration_ms,
        )
    try:
        payload = resp.json()
    except ValueError as exc:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=1,
            message=f"GET {path} returned invalid JSON: {exc}",
            duration_ms=resp.duration_ms,
        )
    if not isinstance(payload, dict):
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=1,
            message=f"GET {path} JSON body must be an object",
            duration_ms=resp.duration_ms,
        )
    if expect_tier:
        tier = payload.get("tier")
        if tier not in LICENSE_TIERS:
            return CheckResult(
                name=check_name,
                status=CheckStatus.FAIL,
                items_checked=1,
                message=(
                    f"GET {path} returned invalid tier {tier!r}; expected one of {LICENSE_TIERS}"
                ),
                duration_ms=resp.duration_ms,
            )
        return CheckResult(
            name=check_name,
            status=CheckStatus.PASS,
            items_checked=1,
            message=f"GET {path} returned valid tier {tier!r}",
            duration_ms=resp.duration_ms,
        )
    flags_obj = payload.get("flags", payload.get("featureFlags", payload))
    if not isinstance(flags_obj, Mapping):
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=1,
            message=f"GET {path} flags field must be a JSON object",
            duration_ms=resp.duration_ms,
        )
    return CheckResult(
        name=check_name,
        status=CheckStatus.PASS,
        items_checked=max(1, len(flags_obj)),
        message=f"GET {path} returned {len(flags_obj)} flag entry(ies)",
        duration_ms=resp.duration_ms,
    )


def _run_licensing(config: TargetConfig) -> GateReport:
    """Validate license bypass rules and optional tier/flag service endpoints."""
    _svc, client, err = _require_service_client("licensing", config)
    if err is not None or client is None:
        return err or _fail_report(
            "licensing", "licensing-config", "primary service client unavailable"
        )
    suite = LicensingFlagSuite(product=config.repo.name)
    results: list[CheckResult] = [
        suite.check_bypass_domains(is_license_bypass_domain),
        suite.check_no_env_bypass(is_license_bypass_domain),
    ]
    if config.suites.licensing_tier_endpoint.strip():
        results.append(
            _probe_licensing_endpoint(
                client,
                "licensing_tier_endpoint",
                config.suites.licensing_tier_endpoint,
                expect_tier=True,
            )
        )
    if config.suites.licensing_flag_endpoint.strip():
        results.append(
            _probe_licensing_endpoint(
                client,
                "licensing_flag_endpoint",
                config.suites.licensing_flag_endpoint,
                expect_tier=False,
            )
        )
    return suite.build_report(results)


def _run_contracts(config: TargetConfig) -> GateReport:
    """Validate OpenAPI spec and/or frontend-to-backend route gap contracts."""
    suites = config.suites
    has_openapi = suites.openapi_spec_path is not None
    has_fe = suites.frontend_routes_path is not None
    has_be = suites.backend_routes_path is not None
    if not has_openapi and not (has_fe or has_be):
        return _fail_report(
            "contracts",
            "contracts-config",
            "Suite 'contracts' requires suites.openapi_spec_path and/or both "
            "suites.frontend_routes_path and suites.backend_routes_path",
        )
    report = GateReport(gate="contracts")
    if has_openapi and suites.openapi_spec_path is not None:
        try:
            raw_spec = yaml.safe_load(suites.openapi_spec_path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            report.add(
                CheckResult(
                    name="contracts.openapi",
                    status=CheckStatus.FAIL,
                    items_checked=0,
                    message=f"Failed to load OpenAPI spec {suites.openapi_spec_path}: {exc}",
                )
            )
        else:
            if not isinstance(raw_spec, Mapping):
                report.add(
                    CheckResult(
                        name="contracts.openapi",
                        status=CheckStatus.FAIL,
                        items_checked=0,
                        message="OpenAPI spec root document must be a mapping",
                    )
                )
            else:
                report.add(validate_openapi_spec(raw_spec))

    if has_fe != has_be:
        report.add(
            CheckResult(
                name="contracts.frontend_api_gaps",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=(
                    "Both suites.frontend_routes_path and suites.backend_routes_path "
                    "must be configured together"
                ),
            )
        )
    elif suites.frontend_routes_path is not None and suites.backend_routes_path is not None:
        try:
            fe_calls = _load_route_list(suites.frontend_routes_path)
            be_routes = _load_route_list(suites.backend_routes_path)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            report.add(
                CheckResult(
                    name="contracts.frontend_api_gaps",
                    status=CheckStatus.FAIL,
                    items_checked=0,
                    message=str(exc),
                )
            )
        else:
            report.add(check_frontend_api_gaps(fe_calls, be_routes).result)
    return report


def _run_cli(config: TargetConfig) -> GateReport:
    """Run CLI --help smoke, argv token hygiene, and optional config-corpus tests."""
    suites = config.suites
    if not suites.cli_command:
        return _fail_report(
            "cli",
            "cli-config",
            "Suite 'cli' requires non-empty suites.cli_command",
        )
    report = GateReport(gate="cli", metadata={"command": list(suites.cli_command)})
    cli_suite = CliSuite(suites.cli_command)
    report.add(
        cli_suite.run_case(
            CliTestCase(
                name="help",
                args=("--help",),
                expected_exit_code=0,
                stdout_regex=_DEFAULT_HELP_REGEX,
            )
        )
    )
    report.add(check_cli_token_hygiene(suites.cli_command))
    has_valid = suites.cli_valid_corpus_dir is not None
    has_invalid = suites.cli_invalid_corpus_dir is not None
    if has_valid != has_invalid:
        report.add(
            CheckResult(
                name="config-corpus",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=(
                    "Both suites.cli_valid_corpus_dir and suites.cli_invalid_corpus_dir "
                    "must be configured together"
                ),
            )
        )
    elif suites.cli_valid_corpus_dir is not None and suites.cli_invalid_corpus_dir is not None:
        prefix = suites.cli_command
        corpus_report = validate_config_corpus(
            lambda cfg_path: (*prefix, str(cfg_path)),
            suites.cli_valid_corpus_dir,
            suites.cli_invalid_corpus_dir,
        )
        _extend_prefixed(report, corpus_report.gate, corpus_report)
    return report


def _run_web_smoke(config: TargetConfig) -> GateReport:
    """Run pure-Python HTTP web smoke checks across configured paths and test IDs."""
    svc = config.primary_service
    if svc is None or not svc.base_url.strip():
        return _fail_report(
            "web_smoke",
            "web_smoke-config",
            "Suite 'web_smoke' requires a primary service with a non-empty base_url",
        )
    suite = HttpWebSmokeSuite(svc.base_url, timeout=svc.timeout_seconds)
    try:
        return suite.run_smoke(
            page_paths=config.suites.web_paths,
            auth_paths=config.suites.web_auth_paths,
            required_test_ids=config.suites.web_required_testids,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        return GateReport(
            gate="web_smoke",
            checks=[
                CheckResult(
                    name="web_smoke-error",
                    status=CheckStatus.ERROR,
                    items_checked=1,
                    message=str(exc),
                )
            ],
        )


def _run_css_bundle(config: TargetConfig) -> GateReport:
    """Verify required CSS utility classes exist in linked stylesheets."""
    svc = config.primary_service
    if svc is None or not svc.base_url.strip():
        return _fail_report(
            "css_bundle",
            "css_bundle-config",
            "Suite 'css_bundle' requires a primary service with a non-empty base_url",
        )
    if not config.suites.css_required_classes:
        return _fail_report(
            "css_bundle",
            "css_bundle-config",
            "Suite 'css_bundle' requires non-empty suites.css_required_classes",
        )
    try:
        result = check_css_bundle_classes(
            svc.base_url,
            config.suites.css_required_classes,
            timeout=svc.timeout_seconds,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        result = CheckResult(
            name="css-bundle-classes",
            status=CheckStatus.ERROR,
            items_checked=1,
            message=str(exc),
        )
    return GateReport(gate="css_bundle", checks=[result])


def _run_static_site(config: TargetConfig) -> GateReport:
    """Audit a built static-site directory for XSS, links, a11y, and SEO."""
    site_dir = config.suites.static_site_dir
    if site_dir is None:
        return _fail_report(
            "static_site",
            "static_site-config",
            "Suite 'static_site' requires suites.static_site_dir",
        )
    return check_static_site(site_dir, max_a11y_issues=config.suites.max_a11y_issues)


def _run_coverage(config: TargetConfig) -> GateReport:
    """Evaluate every configured native coverage report against its threshold."""
    reports = config.suites.coverage_reports
    if not reports:
        return _fail_report(
            "coverage",
            "coverage-config",
            "Suite 'coverage' requires non-empty suites.coverage_reports",
        )
    aggregate = GateReport(gate="coverage", metadata={"reports_count": len(reports)})
    for idx, cov in enumerate(reports):
        sub = check_coverage_file(
            cov.format,
            cov.path,
            min_pct=cov.min_pct,
            require_branches=cov.require_branches,
        )
        _extend_prefixed(aggregate, f"{idx}:{cov.format}", sub)
    return aggregate


STANDARD_SUITE_REGISTRY: dict[str, StandardSuiteSpec] = {
    "repo_hygiene": StandardSuiteSpec(
        suite_id="repo_hygiene",
        module_name="test_std_repo_hygiene",
        marker="security",
        description="Gate masking, no-stubs, pinned dependencies, and Python AST guards.",
        runner=_run_repo_hygiene,
    ),
    "logging_conformance": StandardSuiteSpec(
        suite_id="logging_conformance",
        module_name="test_std_logging_conformance",
        marker="otel",
        description="Sanctioned logging library imports and zero hand-rolled logging calls.",
        runner=_run_logging_conformance,
    ),
    "containers": StandardSuiteSpec(
        suite_id="containers",
        module_name="test_std_containers",
        marker="k8s",
        description="Dockerfile pinning, non-root USER, healthcheck, and secret-free rules.",
        runner=_run_containers,
    ),
    "k8s_helm": StandardSuiteSpec(
        suite_id="k8s_helm",
        module_name="test_std_k8s_helm",
        marker="k8s",
        description="Kubernetes/Helm PSA, Cilium, Tetragon, and external-exposure baseline.",
        runner=_run_k8s_helm,
    ),
    "workflow_policies": StandardSuiteSpec(
        suite_id="workflow_policies",
        module_name="test_std_workflow_policies",
        marker="security",
        description="GitHub Actions dal2alpha routing, masking, and Playwright cleanup.",
        runner=_run_workflow_policies,
    ),
    "otel": StandardSuiteSpec(
        suite_id="otel",
        module_name="test_std_otel",
        marker="otel",
        description="Collector NDJSON signal floors and PII/secret attribute hygiene.",
        runner=_run_otel,
    ),
    "health": StandardSuiteSpec(
        suite_id="health",
        module_name="test_std_health",
        marker="smoke",
        description="Startup, health, readiness, security-header, and latency probes.",
        runner=_run_health,
    ),
    "auth_tenancy": StandardSuiteSpec(
        suite_id="auth_tenancy",
        module_name="test_std_auth_tenancy",
        marker="security",
        description="Invalid JWT rejection, optional tenant isolation, and DTO/PII shape.",
        runner=_run_auth_tenancy,
    ),
    "crud_filters": StandardSuiteSpec(
        suite_id="crud_filters",
        module_name="test_std_crud_filters",
        marker="api",
        description="CRUD lifecycle, UUID public IDs, query filters, and pagination bounds.",
        runner=_run_crud_filters,
    ),
    "licensing": StandardSuiteSpec(
        suite_id="licensing",
        module_name="test_std_licensing",
        marker="api",
        description="License bypass-domain rules and optional tier/flag endpoint probes.",
        runner=_run_licensing,
    ),
    "contracts": StandardSuiteSpec(
        suite_id="contracts",
        module_name="test_std_contracts",
        marker="api",
        description="OpenAPI 3.x validation and frontend-to-backend API gap checks.",
        runner=_run_contracts,
    ),
    "cli": StandardSuiteSpec(
        suite_id="cli",
        module_name="test_std_cli",
        marker="cli",
        description="CLI --help smoke, argv token hygiene, and optional config corpus.",
        runner=_run_cli,
    ),
    "web_smoke": StandardSuiteSpec(
        suite_id="web_smoke",
        module_name="test_std_web_smoke",
        marker="smoke",
        description="HTTP page loads, security headers, auth protection, and test IDs.",
        runner=_run_web_smoke,
    ),
    "css_bundle": StandardSuiteSpec(
        suite_id="css_bundle",
        module_name="test_std_css_bundle",
        marker="smoke",
        description="Stylesheet bundle completeness for required utility classes.",
        runner=_run_css_bundle,
    ),
    "static_site": StandardSuiteSpec(
        suite_id="static_site",
        module_name="test_std_static_site",
        marker="smoke",
        description="Static HTML XSS, internal link/asset, a11y, and SEO checks.",
        runner=_run_static_site,
    ),
    "coverage": StandardSuiteSpec(
        suite_id="coverage",
        module_name="test_std_coverage",
        marker="unit",
        description="Native coverage artifact parsing and independent branch thresholds.",
        runner=_run_coverage,
    ),
}


def _validate_suite_ids(ids: Sequence[str], source: str) -> None:
    """Validate that every suite ID in *ids* belongs to STANDARD_SUITE_IDS."""
    unknown = sorted(set(ids) - _STANDARD_SUITE_ID_SET)
    if unknown:
        raise ValueError(f"Unknown suite ID(s) in {source}: {', '.join(unknown)}")


def resolve_active_suites(
    config: TargetConfig,
    *,
    profile_override: str | None = None,
    suites_override: Sequence[str] | None = None,
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Resolve active suite IDs and justified exemptions for a TargetConfig.

    Validates all suite IDs, enforces active-profile completeness unless
    explicitly overridden, and fails loudly when the resolved suite list is empty.
    """
    if (
        profile_override is not None
        and profile_override != "custom"
        and profile_override not in PROFILES
    ):
        allowed = ", ".join(["custom", *sorted(PROFILES)])
        raise ValueError(
            f"Unknown profile override {profile_override!r}; expected one of {allowed}"
        )
    if suites_override is not None:
        _validate_suite_ids(suites_override, "suites_override")
    _validate_suite_ids(config.suites.enabled, "suites.enabled")
    _validate_suite_ids(list(config.suites.not_applicable.keys()), "suites.not_applicable")
    na_map: dict[str, str] = {}
    for suite_id, reason in config.suites.not_applicable.items():
        if not reason.strip():
            raise ValueError(f"suites.not_applicable[{suite_id!r}] must have a non-empty reason")
        na_map[suite_id] = reason.strip()

    effective_profile = profile_override if profile_override is not None else config.suites.profile
    if suites_override is not None:
        active = tuple(dict.fromkeys(suites_override))
    elif profile_override is not None and profile_override != "custom":
        active = tuple(
            sid for sid in PROFILES[profile_override].required_suites if sid not in na_map
        )
    elif config.suites.enabled:
        active = tuple(sid for sid in dict.fromkeys(config.suites.enabled) if sid not in na_map)
    elif effective_profile != "custom":
        active = tuple(
            sid for sid in PROFILES[effective_profile].required_suites if sid not in na_map
        )
    else:
        active = ()

    if effective_profile != "custom" and suites_override is None and profile_override is None:
        missing = [
            sid
            for sid in PROFILES[effective_profile].required_suites
            if sid not in active and sid not in na_map
        ]
        if missing:
            raise ValueError(
                f"Profile {effective_profile!r} requires suite(s) not enabled or marked "
                f"not_applicable with a reason: {', '.join(missing)}"
            )

    if not active:
        raise ValueError(
            "Resolved active standard suites is empty; configure suites.profile, "
            "suites.enabled, or suites_override"
        )
    return active, na_map


def run_standard_suites(
    config: TargetConfig,
    *,
    profile_override: str | None = None,
    suites_override: Sequence[str] | None = None,
) -> GateReport:
    """Execute all resolved standard suites and aggregate prefixed check results.

    Records ``profile``, ``active_suites``, and ``not_applicable`` metadata on
    the returned ``GateReport``.
    """
    active, na_map = resolve_active_suites(
        config,
        profile_override=profile_override,
        suites_override=suites_override,
    )
    effective_profile = profile_override if profile_override is not None else config.suites.profile
    report = GateReport(
        gate="standard-suites",
        metadata={
            "profile": effective_profile,
            "active_suites": list(active),
            "not_applicable": dict(na_map),
        },
    )
    for suite_id in active:
        sub = STANDARD_SUITE_REGISTRY[suite_id].runner(config)
        _extend_prefixed(report, suite_id, sub)
    return report


def execute_pytest_standard_suite(suite_id: str, config: TargetConfig) -> None:
    """Execute one canonical standard suite inside a pytest test function.

    Skips explicitly when exempted or unselected, otherwise runs the suite
    runner and calls ``report.assert_passed()``.
    """
    if suite_id not in STANDARD_SUITE_REGISTRY:
        raise KeyError(f"Unknown standard suite {suite_id!r}")
    if suite_id in config.suites.not_applicable:
        reason = config.suites.not_applicable[suite_id]
        pytest.skip(f"not_applicable: {reason}")
    active, _ = resolve_active_suites(config)
    if suite_id not in active:
        pytest.skip(f"not enabled for profile={config.suites.profile}")
    report = STANDARD_SUITE_REGISTRY[suite_id].runner(config)
    report.assert_passed()
