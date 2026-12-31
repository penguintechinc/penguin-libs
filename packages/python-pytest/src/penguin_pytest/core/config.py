"""Configuration dataclasses and YAML/environment loaders for test targets.

All authentication fields store environment variable names rather than secret
values so no credentials are ever embedded in configuration files or code.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from penguin_pytest.core.profiles import PROFILES, STANDARD_SUITE_IDS

_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_ALLOWED_COVERAGE_FORMATS = frozenset({"lcov", "cobertura", "go", "jest"})
_STANDARD_SUITE_ID_SET = frozenset(STANDARD_SUITE_IDS)
_FORBIDDEN_SECRET_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "secret",
        "client_secret",
        "password",
        "api_key",
        "private_key",
        "credential",
    }
)
_ALLOWED_OTEL_PROTOCOLS = frozenset({"grpc", "http/protobuf", "http/json"})

_TOP_LEVEL_KEYS = frozenset(
    {
        "repo",
        "services",
        "auth",
        "otel",
        "k8s",
        "suites",
        "env",
        "default_timeout_seconds",
        "metadata",
    }
)
_REPO_KEYS = frozenset(
    {
        "name",
        "root",
        "language",
        "release_branch",
        "coverage_threshold",
        "collected_floor",
        "source_dirs",
        "test_dirs",
    }
)
_SERVICE_KEYS = frozenset(
    {
        "name",
        "base_url",
        "health_path",
        "ready_path",
        "timeout_seconds",
        "grpc_target",
        "verify_tls",
        "extra",
    }
)
_AUTH_KEYS = frozenset(
    {
        "token_env",
        "refresh_token_env",
        "tenant_header",
        "tenant_env",
        "cf_access_id_env",
        "cf_access_secret_env",
        "oidc_issuer",
        "expected_audience",
    }
)
_OTEL_KEYS = frozenset(
    {
        "service_name",
        "endpoint_env",
        "protocol",
        "min_logs",
        "min_metrics",
        "min_histograms",
        "min_spans",
        "timeout_seconds",
    }
)
_K8S_KEYS = frozenset(
    {
        "namespace",
        "context",
        "chart_path",
        "values_files",
        "require_non_root",
        "require_read_only_rootfs",
        "require_cilium_default_deny",
        "require_tetragon",
        "psa_enforce",
    }
)
_COVERAGE_REPORT_KEYS = frozenset({"format", "path", "min_pct", "require_branches"})
_SUITES_KEYS = frozenset(
    {
        "profile",
        "enabled",
        "not_applicable",
        "otel_ndjson_path",
        "k8s_manifests_path",
        "k8s_env",
        "require_dockerfiles",
        "openapi_spec_path",
        "frontend_routes_path",
        "backend_routes_path",
        "static_site_dir",
        "max_a11y_issues",
        "web_paths",
        "web_auth_paths",
        "web_required_testids",
        "css_required_classes",
        "cli_command",
        "cli_valid_corpus_dir",
        "cli_invalid_corpus_dir",
        "auth_protected_path",
        "auth_tenant_a",
        "auth_tenant_b",
        "auth_expected_dto_fields",
        "crud_collection_path",
        "crud_create_payload",
        "crud_filter_field",
        "crud_filter_value",
        "licensing_tier_endpoint",
        "licensing_flag_endpoint",
        "coverage_reports",
    }
)


def _validate_env_name(value: str, field_name: str) -> str:
    """Validate that a config field holds an uppercase POSIX env var name.

    Rejects whitespace, lowercase tokens, URLs, or literal secrets so config
    files never accidentally carry credentials.
    """
    if not _ENV_NAME_RE.fullmatch(value):
        raise ValueError(f"{field_name} must be an uppercase POSIX env var name (got {value!r})")
    return value


def _check_known_keys(raw: Mapping[str, Any], allowed: frozenset[str], section: str) -> None:
    """Reject unknown keys in a parsed configuration section.

    Surfacing typos immediately prevents silently ignored gate settings.
    """
    unknown = sorted(set(raw.keys()) - allowed)
    if unknown:
        raise ValueError(f"Unknown key(s) in {section}: {', '.join(unknown)}")


def _check_no_literal_secrets(raw: Mapping[str, Any], section: str) -> None:
    """Reject literal secret key names in parsed YAML configuration sections.

    Forces callers to pass environment variable references (`*_env`) instead of
    embedding credentials in tracked config files.
    """
    flagged = sorted(k for k in raw if str(k).lower() in _FORBIDDEN_SECRET_KEYS)
    if flagged:
        raise ValueError(
            f"Forbidden literal secret key(s) in {section}: {', '.join(flagged)}; "
            "use *_env references instead"
        )


def _as_mapping(value: Any, section: str) -> Mapping[str, Any]:
    """Ensure a configuration section value is a mapping with string keys.

    Raises ValueError on malformed YAML types instead of coercing silently.
    """
    if not isinstance(value, Mapping):
        raise ValueError(f"{section} must be a mapping, got {type(value).__name__}")
    for key in value:
        if not isinstance(key, str):
            raise ValueError(f"{section} keys must be strings, got {type(key).__name__}")
    return value


def _as_str_tuple(value: Any, field_name: str) -> tuple[str, ...]:
    """Validate that a YAML list field contains only strings.

    Returns an immutable tuple so loaded config objects remain safe to share.
    """
    if not isinstance(value, list | tuple) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{field_name} must be a sequence of strings")
    return tuple(value)


def _as_non_negative_int(value: Any, field_name: str) -> int:
    """Validate an integer field is non-negative and not a boolean.

    Python treats bool as an int subclass, so booleans are explicitly rejected.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer, got {value!r}")
    return value


def _as_positive_float(value: Any, field_name: str) -> float:
    """Validate a numeric field is strictly positive and not a boolean.

    Prevents zero or negative timeouts from disabling safety boundaries.
    """
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        raise ValueError(f"{field_name} must be a positive number, got {value!r}")
    return float(value)


@dataclass(frozen=True)
class ServiceConfig:
    """Connection and health-probe configuration for a single target service.

    Stores endpoint URLs, probe paths, TLS verification, and request timeouts
    for HTTP or gRPC checks against one service.
    """

    name: str
    base_url: str = ""
    health_path: str = "/healthz"
    ready_path: str = "/readyz"
    timeout_seconds: float = 15.0
    grpc_target: str = ""
    verify_tls: bool = True
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Validate service name and timeout bounds at construction time."""
        if not self.name.strip():
            raise ValueError("ServiceConfig.name must not be empty")
        _as_positive_float(self.timeout_seconds, "ServiceConfig.timeout_seconds")


@dataclass(frozen=True)
class RepoConfig:
    """Repository layout and test-gate threshold configuration.

    Records the target repository root, language, coverage minimum, and
    minimum collected-test floor used by anti-silent-skip guards.
    """

    name: str = ""
    root: Path = field(default_factory=lambda: Path("."))
    language: str = "python"
    release_branch: str = ""
    coverage_threshold: float = 90.0
    collected_floor: int = 0
    source_dirs: tuple[str, ...] = ("src",)
    test_dirs: tuple[str, ...] = ("tests",)

    def __post_init__(self) -> None:
        """Validate coverage threshold and collected test floor bounds."""
        if isinstance(self.coverage_threshold, bool) or not 0 < self.coverage_threshold <= 100:
            raise ValueError(
                f"RepoConfig.coverage_threshold must be in (0, 100], "
                f"got {self.coverage_threshold!r}"
            )
        _as_non_negative_int(self.collected_floor, "RepoConfig.collected_floor")


@dataclass(frozen=True)
class AuthConfig:
    """Environment-variable-backed authentication configuration.

    Holds only environment variable names (never credential values) plus
    non-secret header, issuer, and audience expectations.
    """

    token_env: str = "PTF_AUTH_TOKEN"
    refresh_token_env: str = "PTF_REFRESH_TOKEN"
    tenant_header: str = "X-Tenant-ID"
    tenant_env: str = "PTF_TENANT_ID"
    cf_access_id_env: str = "CF_ACCESS_CLIENT_ID"
    cf_access_secret_env: str = "CF_ACCESS_CLIENT_SECRET"
    oidc_issuer: str = ""
    expected_audience: str = ""

    def __post_init__(self) -> None:
        """Validate that every *_env field is a POSIX environment variable name."""
        for attr in (
            "token_env",
            "refresh_token_env",
            "tenant_env",
            "cf_access_id_env",
            "cf_access_secret_env",
        ):
            _validate_env_name(getattr(self, attr), f"AuthConfig.{attr}")

    def get_token(self, environ: Mapping[str, str] | None = None) -> str | None:
        """Look up the configured bearer token value from the environment.

        Returns None when the variable is unset or empty so callers fail loudly
        when auth is required.
        """
        env = os.environ if environ is None else environ
        value = env.get(self.token_env)
        return value if value else None

    def get_tenant_id(self, environ: Mapping[str, str] | None = None) -> str | None:
        """Look up the configured tenant UUID from the environment.

        Returns None when unset or empty rather than inventing a fallback tenant.
        """
        env = os.environ if environ is None else environ
        value = env.get(self.tenant_env)
        return value if value else None


@dataclass(frozen=True)
class OtelConfig:
    """OpenTelemetry emission expectations for smoke and collector checks.

    Encodes minimum counts for logs, metrics, histograms, and spans using the
    standard OTEL_EXPORTER_OTLP_ENDPOINT environment variable reference.
    """

    service_name: str = ""
    endpoint_env: str = "OTEL_EXPORTER_OTLP_ENDPOINT"
    protocol: str = "grpc"
    min_logs: int = 1
    min_metrics: int = 1
    min_histograms: int = 1
    min_spans: int = 0
    timeout_seconds: float = 10.0

    def __post_init__(self) -> None:
        """Validate OTLP protocol, endpoint env var name, and signal minimums."""
        _validate_env_name(self.endpoint_env, "OtelConfig.endpoint_env")
        if self.protocol not in _ALLOWED_OTEL_PROTOCOLS:
            allowed = ", ".join(sorted(_ALLOWED_OTEL_PROTOCOLS))
            raise ValueError(f"OtelConfig.protocol must be one of {allowed}, got {self.protocol!r}")
        for attr in ("min_logs", "min_metrics", "min_histograms", "min_spans"):
            _as_non_negative_int(getattr(self, attr), f"OtelConfig.{attr}")
        _as_positive_float(self.timeout_seconds, "OtelConfig.timeout_seconds")


@dataclass(frozen=True)
class K8sConfig:
    """Kubernetes and Helm security baseline configuration.

    Captures namespace, context, chart location, and mandatory baseline
    expectations (non-root, read-only rootfs, Cilium, Tetragon, PSA).
    """

    namespace: str = ""
    context: str = ""
    chart_path: Path | None = None
    values_files: tuple[Path, ...] = ()
    require_non_root: bool = True
    require_read_only_rootfs: bool = True
    require_cilium_default_deny: bool = True
    require_tetragon: bool = True
    psa_enforce: str = "restricted"


@dataclass(frozen=True)
class CoverageTargetConfig:
    """Coverage report threshold configuration for one language/tool output.

    Validates supported report formats and strict percentage bounds in
    ``(0, 100]``.
    """

    format: str
    path: Path
    min_pct: float = 90.0
    require_branches: bool = True

    def __post_init__(self) -> None:
        """Validate coverage report format and minimum percentage threshold."""
        if self.format not in _ALLOWED_COVERAGE_FORMATS:
            allowed = ", ".join(sorted(_ALLOWED_COVERAGE_FORMATS))
            raise ValueError(
                f"CoverageTargetConfig.format must be one of {allowed}, got {self.format!r}"
            )
        if isinstance(self.min_pct, bool) or not 0 < self.min_pct <= 100:
            raise ValueError(
                f"CoverageTargetConfig.min_pct must be in (0, 100], got {self.min_pct!r}"
            )


@dataclass(frozen=True)
class StandardSuitesConfig:
    """Declarative configuration driving standardized test-suite execution.

    Selects a profile or explicit suite IDs, records justified not-applicable
    exemptions, and stores paths and non-secret parameters for every gate.
    """

    profile: str = "custom"
    enabled: tuple[str, ...] = ()
    not_applicable: dict[str, str] = field(default_factory=dict)
    otel_ndjson_path: Path | None = None
    k8s_manifests_path: Path | None = None
    k8s_env: str = "beta"
    require_dockerfiles: bool = False
    openapi_spec_path: Path | None = None
    frontend_routes_path: Path | None = None
    backend_routes_path: Path | None = None
    static_site_dir: Path | None = None
    max_a11y_issues: int = 0
    web_paths: tuple[str, ...] = ("/",)
    web_auth_paths: tuple[str, ...] = ()
    web_required_testids: tuple[str, ...] = ()
    css_required_classes: tuple[str, ...] = ()
    cli_command: tuple[str, ...] = ()
    cli_valid_corpus_dir: Path | None = None
    cli_invalid_corpus_dir: Path | None = None
    auth_protected_path: str = ""
    auth_tenant_a: str = ""
    auth_tenant_b: str = ""
    auth_expected_dto_fields: tuple[str, ...] = ()
    crud_collection_path: str = ""
    crud_create_payload: dict[str, Any] = field(default_factory=dict)
    crud_filter_field: str = ""
    crud_filter_value: str = ""
    licensing_tier_endpoint: str = ""
    licensing_flag_endpoint: str = ""
    coverage_reports: tuple[CoverageTargetConfig, ...] = ()

    def __post_init__(self) -> None:
        """Validate profile name, canonical suite IDs, exemptions, and bounds."""
        if self.profile != "custom" and self.profile not in PROFILES:
            allowed = ", ".join(["custom", *sorted(PROFILES)])
            raise ValueError(
                f"StandardSuitesConfig.profile must be one of {allowed}, got {self.profile!r}"
            )
        unknown_enabled = sorted(set(self.enabled) - _STANDARD_SUITE_ID_SET)
        if unknown_enabled:
            raise ValueError(f"Unknown suite ID(s) in suites.enabled: {', '.join(unknown_enabled)}")
        for suite_id, reason in self.not_applicable.items():
            if suite_id not in _STANDARD_SUITE_ID_SET:
                raise ValueError(f"Unknown suite ID in suites.not_applicable: {suite_id!r}")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError(
                    f"suites.not_applicable[{suite_id!r}] must have a non-empty reason"
                )
        _as_non_negative_int(self.max_a11y_issues, "StandardSuitesConfig.max_a11y_issues")


@dataclass(frozen=True)
class TargetConfig:
    """Root configuration object aggregating repo, service, auth, OTel, K8s, and suites.

    Passed through pytest fixtures and CLI runners to configure checks without
    embedding environment-specific literals or secrets in test modules.
    """

    repo: RepoConfig = field(default_factory=RepoConfig)
    services: dict[str, ServiceConfig] = field(default_factory=dict)
    auth: AuthConfig = field(default_factory=AuthConfig)
    otel: OtelConfig = field(default_factory=OtelConfig)
    k8s: K8sConfig = field(default_factory=K8sConfig)
    suites: StandardSuitesConfig = field(default_factory=StandardSuitesConfig)
    env: str = "local"
    default_timeout_seconds: float = 15.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Validate default timeout bounds at construction time."""
        _as_positive_float(self.default_timeout_seconds, "TargetConfig.default_timeout_seconds")

    @property
    def primary_service(self) -> ServiceConfig | None:
        """Return the first configured service, or None when none are defined.

        Preserves YAML declaration order so single-service repos need no lookup
        key.
        """
        return next(iter(self.services.values()), None)

    def service(self, name: str) -> ServiceConfig:
        """Return the named service configuration or raise KeyError.

        Lists available service names in the error message for fast diagnosis.
        """
        if name not in self.services:
            available = ", ".join(sorted(self.services)) or "<none>"
            raise KeyError(f"Unknown service {name!r}; available: {available}")
        return self.services[name]


def _parse_repo(raw: Mapping[str, Any], base_dir: Path) -> RepoConfig:
    """Parse and validate the optional `repo` YAML mapping.

    Resolves relative `root` paths against the directory holding the config file.
    """
    _check_known_keys(raw, _REPO_KEYS, "repo")
    root_val = raw.get("root", ".")
    if not isinstance(root_val, str):
        raise ValueError("repo.root must be a string path")
    root_path = Path(root_val)
    if not root_path.is_absolute():
        root_path = (base_dir / root_path).resolve()
    return RepoConfig(
        name=str(raw.get("name", "")),
        root=root_path,
        language=str(raw.get("language", "python")),
        release_branch=str(raw.get("release_branch", "")),
        coverage_threshold=raw.get("coverage_threshold", 90.0),
        collected_floor=raw.get("collected_floor", 0),
        source_dirs=_as_str_tuple(raw.get("source_dirs", ["src"]), "repo.source_dirs"),
        test_dirs=_as_str_tuple(raw.get("test_dirs", ["tests"]), "repo.test_dirs"),
    )


def _parse_services(raw: Mapping[str, Any], default_timeout: float) -> dict[str, ServiceConfig]:
    """Parse and validate the optional `services` YAML mapping.

    Each entry key becomes the service name unless overridden inside the block.
    """
    services: dict[str, ServiceConfig] = {}
    for key, value in raw.items():
        svc_raw = _as_mapping(value, f"services.{key}")
        _check_no_literal_secrets(svc_raw, f"services.{key}")
        _check_known_keys(svc_raw, _SERVICE_KEYS, f"services.{key}")
        extra_raw = svc_raw.get("extra", {})
        extra = dict(_as_mapping(extra_raw, f"services.{key}.extra"))
        _check_no_literal_secrets(extra, f"services.{key}.extra")
        services[key] = ServiceConfig(
            name=str(svc_raw.get("name", key)),
            base_url=str(svc_raw.get("base_url", "")),
            health_path=str(svc_raw.get("health_path", "/healthz")),
            ready_path=str(svc_raw.get("ready_path", "/readyz")),
            timeout_seconds=svc_raw.get("timeout_seconds", default_timeout),
            grpc_target=str(svc_raw.get("grpc_target", "")),
            verify_tls=bool(svc_raw.get("verify_tls", True)),
            extra=extra,
        )
    return services


def _parse_auth(raw: Mapping[str, Any]) -> AuthConfig:
    """Parse and validate the optional `auth` YAML mapping.

    Rejects literal credential keys before constructing AuthConfig.
    """
    _check_no_literal_secrets(raw, "auth")
    _check_known_keys(raw, _AUTH_KEYS, "auth")
    return AuthConfig(
        token_env=str(raw.get("token_env", "PTF_AUTH_TOKEN")),
        refresh_token_env=str(raw.get("refresh_token_env", "PTF_REFRESH_TOKEN")),
        tenant_header=str(raw.get("tenant_header", "X-Tenant-ID")),
        tenant_env=str(raw.get("tenant_env", "PTF_TENANT_ID")),
        cf_access_id_env=str(raw.get("cf_access_id_env", "CF_ACCESS_CLIENT_ID")),
        cf_access_secret_env=str(raw.get("cf_access_secret_env", "CF_ACCESS_CLIENT_SECRET")),
        oidc_issuer=str(raw.get("oidc_issuer", "")),
        expected_audience=str(raw.get("expected_audience", "")),
    )


def _parse_otel(raw: Mapping[str, Any]) -> OtelConfig:
    """Parse and validate the optional `otel` YAML mapping.

    Enforces valid OTLP protocol values and non-negative signal thresholds.
    """
    _check_known_keys(raw, _OTEL_KEYS, "otel")
    return OtelConfig(
        service_name=str(raw.get("service_name", "")),
        endpoint_env=str(raw.get("endpoint_env", "OTEL_EXPORTER_OTLP_ENDPOINT")),
        protocol=str(raw.get("protocol", "grpc")),
        min_logs=raw.get("min_logs", 1),
        min_metrics=raw.get("min_metrics", 1),
        min_histograms=raw.get("min_histograms", 1),
        min_spans=raw.get("min_spans", 0),
        timeout_seconds=raw.get("timeout_seconds", 10.0),
    )


def _parse_k8s(raw: Mapping[str, Any], base_dir: Path) -> K8sConfig:
    """Parse and validate the optional `k8s` YAML mapping.

    Resolves relative chart and values-file paths against the config directory.
    """
    _check_known_keys(raw, _K8S_KEYS, "k8s")
    chart_raw = raw.get("chart_path")
    chart_path: Path | None = None
    if chart_raw is not None:
        if not isinstance(chart_raw, str):
            raise ValueError("k8s.chart_path must be a string path")
        candidate = Path(chart_raw)
        chart_path = candidate if candidate.is_absolute() else (base_dir / candidate).resolve()
    values_raw = _as_str_tuple(raw.get("values_files", []), "k8s.values_files")
    values_files = tuple(
        Path(v) if Path(v).is_absolute() else (base_dir / v).resolve() for v in values_raw
    )
    return K8sConfig(
        namespace=str(raw.get("namespace", "")),
        context=str(raw.get("context", "")),
        chart_path=chart_path,
        values_files=values_files,
        require_non_root=bool(raw.get("require_non_root", True)),
        require_read_only_rootfs=bool(raw.get("require_read_only_rootfs", True)),
        require_cilium_default_deny=bool(raw.get("require_cilium_default_deny", True)),
        require_tetragon=bool(raw.get("require_tetragon", True)),
        psa_enforce=str(raw.get("psa_enforce", "restricted")),
    )


def _resolve_optional_path(value: Any, base_dir: Path, field_name: str) -> Path | None:
    """Resolve an optional string path relative to *base_dir*."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string path")
    candidate = Path(value)
    return candidate if candidate.is_absolute() else (base_dir / candidate).resolve()


def _parse_coverage_reports(raw: Any, base_dir: Path) -> tuple[CoverageTargetConfig, ...]:
    """Parse and validate the ``suites.coverage_reports`` list."""
    if not isinstance(raw, list | tuple):
        raise ValueError("suites.coverage_reports must be a sequence of mappings")
    reports: list[CoverageTargetConfig] = []
    for idx, item in enumerate(raw):
        entry = _as_mapping(item, f"suites.coverage_reports[{idx}]")
        _check_known_keys(entry, _COVERAGE_REPORT_KEYS, f"suites.coverage_reports[{idx}]")
        if "format" not in entry or not isinstance(entry["format"], str):
            raise ValueError(f"suites.coverage_reports[{idx}].format must be a string")
        path = _resolve_optional_path(
            entry.get("path"), base_dir, f"suites.coverage_reports[{idx}].path"
        )
        if path is None:
            raise ValueError(f"suites.coverage_reports[{idx}].path is required")
        reports.append(
            CoverageTargetConfig(
                format=entry["format"],
                path=path,
                min_pct=entry.get("min_pct", 90.0),
                require_branches=bool(entry.get("require_branches", True)),
            )
        )
    return tuple(reports)


def _parse_suites(raw: Mapping[str, Any], base_dir: Path) -> StandardSuitesConfig:
    """Parse and validate the optional ``suites`` YAML mapping.

    Rejects unknown keys and literal secret keys, and resolves all relative
    paths against *base_dir*.
    """
    _check_no_literal_secrets(raw, "suites")
    _check_known_keys(raw, _SUITES_KEYS, "suites")
    na_raw = _as_mapping(raw.get("not_applicable", {}), "suites.not_applicable")
    not_applicable: dict[str, str] = {}
    for suite_id, reason in na_raw.items():
        if not isinstance(reason, str):
            raise ValueError(f"suites.not_applicable[{suite_id!r}] must be a string")
        not_applicable[suite_id] = reason
    crud_payload = dict(
        _as_mapping(raw.get("crud_create_payload", {}), "suites.crud_create_payload")
    )
    _check_no_literal_secrets(crud_payload, "suites.crud_create_payload")
    return StandardSuitesConfig(
        profile=str(raw.get("profile", "custom")),
        enabled=_as_str_tuple(raw.get("enabled", ()), "suites.enabled"),
        not_applicable=not_applicable,
        otel_ndjson_path=_resolve_optional_path(
            raw.get("otel_ndjson_path"), base_dir, "suites.otel_ndjson_path"
        ),
        k8s_manifests_path=_resolve_optional_path(
            raw.get("k8s_manifests_path"), base_dir, "suites.k8s_manifests_path"
        ),
        k8s_env=str(raw.get("k8s_env", "beta")),
        require_dockerfiles=bool(raw.get("require_dockerfiles", False)),
        openapi_spec_path=_resolve_optional_path(
            raw.get("openapi_spec_path"), base_dir, "suites.openapi_spec_path"
        ),
        frontend_routes_path=_resolve_optional_path(
            raw.get("frontend_routes_path"), base_dir, "suites.frontend_routes_path"
        ),
        backend_routes_path=_resolve_optional_path(
            raw.get("backend_routes_path"), base_dir, "suites.backend_routes_path"
        ),
        static_site_dir=_resolve_optional_path(
            raw.get("static_site_dir"), base_dir, "suites.static_site_dir"
        ),
        max_a11y_issues=raw.get("max_a11y_issues", 0),
        web_paths=_as_str_tuple(raw.get("web_paths", ("/",)), "suites.web_paths"),
        web_auth_paths=_as_str_tuple(raw.get("web_auth_paths", ()), "suites.web_auth_paths"),
        web_required_testids=_as_str_tuple(
            raw.get("web_required_testids", ()), "suites.web_required_testids"
        ),
        css_required_classes=_as_str_tuple(
            raw.get("css_required_classes", ()), "suites.css_required_classes"
        ),
        cli_command=_as_str_tuple(raw.get("cli_command", ()), "suites.cli_command"),
        cli_valid_corpus_dir=_resolve_optional_path(
            raw.get("cli_valid_corpus_dir"), base_dir, "suites.cli_valid_corpus_dir"
        ),
        cli_invalid_corpus_dir=_resolve_optional_path(
            raw.get("cli_invalid_corpus_dir"), base_dir, "suites.cli_invalid_corpus_dir"
        ),
        auth_protected_path=str(raw.get("auth_protected_path", "")),
        auth_tenant_a=str(raw.get("auth_tenant_a", "")),
        auth_tenant_b=str(raw.get("auth_tenant_b", "")),
        auth_expected_dto_fields=_as_str_tuple(
            raw.get("auth_expected_dto_fields", ()), "suites.auth_expected_dto_fields"
        ),
        crud_collection_path=str(raw.get("crud_collection_path", "")),
        crud_create_payload=crud_payload,
        crud_filter_field=str(raw.get("crud_filter_field", "")),
        crud_filter_value=str(raw.get("crud_filter_value", "")),
        licensing_tier_endpoint=str(raw.get("licensing_tier_endpoint", "")),
        licensing_flag_endpoint=str(raw.get("licensing_flag_endpoint", "")),
        coverage_reports=_parse_coverage_reports(raw.get("coverage_reports", ()), base_dir),
    )


def _apply_env_overrides(config: TargetConfig, environ: Mapping[str, str]) -> TargetConfig:
    """Overlay non-secret PTF_* environment overrides onto a TargetConfig.

    Allows CI and CLI flags to override target paths, URLs, and floors without
    editing tracked YAML files.
    """
    env_name = environ.get("PTF_ENV") or config.env
    timeout = config.default_timeout_seconds
    if raw_timeout := environ.get("PTF_TIMEOUT_SECONDS"):
        timeout = _as_positive_float(float(raw_timeout), "PTF_TIMEOUT_SECONDS")

    repo = config.repo
    repo_root = (
        Path(environ["PTF_REPO_ROOT"]).resolve() if environ.get("PTF_REPO_ROOT") else repo.root
    )
    floor = repo.collected_floor
    if raw_floor := environ.get("PTF_COLLECTED_FLOOR"):
        try:
            floor = _as_non_negative_int(int(raw_floor), "PTF_COLLECTED_FLOOR")
        except ValueError as exc:
            raise ValueError(
                f"PTF_COLLECTED_FLOOR must be a non-negative integer, got {raw_floor!r}"
            ) from exc
    repo = RepoConfig(
        name=repo.name,
        root=repo_root,
        language=repo.language,
        release_branch=repo.release_branch,
        coverage_threshold=repo.coverage_threshold,
        collected_floor=floor,
        source_dirs=repo.source_dirs,
        test_dirs=repo.test_dirs,
    )

    services = dict(config.services)
    if base_url := environ.get("PTF_BASE_URL"):
        if services:
            first_key = next(iter(services))
            primary = services[first_key]
            services[first_key] = ServiceConfig(
                name=primary.name,
                base_url=base_url,
                health_path=primary.health_path,
                ready_path=primary.ready_path,
                timeout_seconds=primary.timeout_seconds,
                grpc_target=primary.grpc_target,
                verify_tls=primary.verify_tls,
                extra=primary.extra,
            )
        else:
            services["default"] = ServiceConfig(
                name="default",
                base_url=base_url,
                timeout_seconds=timeout,
            )

    k8s = config.k8s
    k8s = K8sConfig(
        namespace=environ.get("PTF_K8S_NAMESPACE") or k8s.namespace,
        context=environ.get("PTF_K8S_CONTEXT") or k8s.context,
        chart_path=k8s.chart_path,
        values_files=k8s.values_files,
        require_non_root=k8s.require_non_root,
        require_read_only_rootfs=k8s.require_read_only_rootfs,
        require_cilium_default_deny=k8s.require_cilium_default_deny,
        require_tetragon=k8s.require_tetragon,
        psa_enforce=k8s.psa_enforce,
    )

    otel = config.otel
    otel = OtelConfig(
        service_name=environ.get("PTF_OTEL_SERVICE_NAME") or otel.service_name,
        endpoint_env=otel.endpoint_env,
        protocol=otel.protocol,
        min_logs=otel.min_logs,
        min_metrics=otel.min_metrics,
        min_histograms=otel.min_histograms,
        min_spans=otel.min_spans,
        timeout_seconds=otel.timeout_seconds,
    )

    return TargetConfig(
        repo=repo,
        services=services,
        auth=config.auth,
        otel=otel,
        k8s=k8s,
        suites=config.suites,
        env=env_name,
        default_timeout_seconds=timeout,
        metadata=dict(config.metadata),
    )


def load_config(
    path: str | Path,
    environ: Mapping[str, str] | None = None,
) -> TargetConfig:
    """Load and validate a TargetConfig from a YAML file with env overrides.

    Uses yaml.safe_load, rejects unknown or literal-secret keys, and resolves
    relative paths against the YAML file's parent directory.
    """
    cfg_path = Path(path).resolve()
    raw_text = cfg_path.read_text(encoding="utf-8")
    loaded = yaml.safe_load(raw_text)
    if loaded is None:
        raise ValueError(f"Config file {cfg_path} is empty")
    raw = _as_mapping(loaded, "config root")
    _check_known_keys(raw, _TOP_LEVEL_KEYS, "config root")
    _check_no_literal_secrets(raw, "config root")

    base_dir = cfg_path.parent
    default_timeout = _as_positive_float(
        raw.get("default_timeout_seconds", 15.0),
        "default_timeout_seconds",
    )
    repo = _parse_repo(_as_mapping(raw.get("repo", {}), "repo"), base_dir)
    services = _parse_services(_as_mapping(raw.get("services", {}), "services"), default_timeout)
    auth = _parse_auth(_as_mapping(raw.get("auth", {}), "auth"))
    otel = _parse_otel(_as_mapping(raw.get("otel", {}), "otel"))
    k8s = _parse_k8s(_as_mapping(raw.get("k8s", {}), "k8s"), base_dir)
    suites = _parse_suites(_as_mapping(raw.get("suites", {}), "suites"), base_dir)
    metadata = dict(_as_mapping(raw.get("metadata", {}), "metadata"))
    _check_no_literal_secrets(metadata, "metadata")

    config = TargetConfig(
        repo=repo,
        services=services,
        auth=auth,
        otel=otel,
        k8s=k8s,
        suites=suites,
        env=str(raw.get("env", "local")),
        default_timeout_seconds=default_timeout,
        metadata=metadata,
    )
    env = os.environ if environ is None else environ
    return _apply_env_overrides(config, env)


def from_env(environ: Mapping[str, str] | None = None) -> TargetConfig:
    """Build a TargetConfig strictly from environment variables and safe defaults.

    Reads only non-secret PTF_* overrides while leaving credential fields as
    environment variable name references.
    """
    env = os.environ if environ is None else environ
    return _apply_env_overrides(TargetConfig(), env)
