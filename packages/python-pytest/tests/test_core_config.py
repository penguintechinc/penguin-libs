"""Unit tests for target configuration dataclasses and YAML/env loaders."""

from __future__ import annotations

from pathlib import Path

import pytest

from penguin_pytest.core.config import (
    AuthConfig,
    CoverageTargetConfig,
    K8sConfig,
    OtelConfig,
    RepoConfig,
    ServiceConfig,
    StandardSuitesConfig,
    TargetConfig,
    from_env,
    load_config,
)


def _write_yaml(path: Path, content: str) -> Path:
    """Write a temporary YAML configuration file and return its path."""
    path.write_text(content, encoding="utf-8")
    return path


def test_load_config_full_and_relative_paths(tmp_path: Path) -> None:
    """Verify full YAML parsing resolves relative paths and preserves sections."""
    cfg_file = _write_yaml(
        tmp_path / "ptf.yaml",
        """
env: staging
default_timeout_seconds: 20
repo:
  name: sample
  root: ./repo
  language: python
  release_branch: release/v1.0.X
  coverage_threshold: 92.5
  collected_floor: 50
  source_dirs: [src, app]
  test_dirs: [tests]
services:
  api:
    name: sample-api
    base_url: https://api.example.invalid
    health_path: /health
    ready_path: /ready
    grpc_target: api.internal:50051
    verify_tls: false
    extra:
      region: dal2
auth:
  token_env: SAMPLE_TOKEN
  refresh_token_env: SAMPLE_REFRESH
  tenant_header: X-Org-ID
  tenant_env: SAMPLE_TENANT
  cf_access_id_env: CF_ID
  cf_access_secret_env: CF_SECRET
  oidc_issuer: https://auth.example.invalid
  expected_audience: sample
otel:
  service_name: sample-api
  endpoint_env: OTEL_EXPORTER_OTLP_ENDPOINT
  protocol: http/protobuf
  min_logs: 2
  min_metrics: 3
  min_histograms: 1
  min_spans: 1
  timeout_seconds: 12
k8s:
  namespace: sample
  context: dal2alpha
  chart_path: ./charts/sample
  values_files: [./charts/values-alpha.yaml, /abs/values.yaml]
  require_non_root: true
  require_read_only_rootfs: false
  require_cilium_default_deny: true
  require_tetragon: true
  psa_enforce: restricted
metadata:
  owner: platform
""",
    )
    env = {"SAMPLE_TOKEN": "tok-val", "SAMPLE_TENANT": "tenant-uuid"}
    cfg = load_config(cfg_file, environ=env)

    assert cfg.env == "staging"
    assert cfg.default_timeout_seconds == 20.0
    assert cfg.repo.root == (tmp_path / "repo").resolve()
    assert cfg.repo.coverage_threshold == 92.5
    assert cfg.repo.collected_floor == 50
    assert cfg.repo.source_dirs == ("src", "app")
    assert cfg.primary_service is not None
    assert cfg.primary_service.name == "sample-api"
    assert cfg.service("api").timeout_seconds == 20.0
    assert cfg.service("api").verify_tls is False
    assert cfg.service("api").extra == {"region": "dal2"}
    assert cfg.auth.get_token(env) == "tok-val"
    assert cfg.auth.get_tenant_id(env) == "tenant-uuid"
    assert cfg.auth.get_token({}) is None
    assert cfg.auth.get_tenant_id({"SAMPLE_TENANT": ""}) is None
    assert cfg.otel.protocol == "http/protobuf"
    assert cfg.k8s.chart_path == (tmp_path / "charts" / "sample").resolve()
    assert cfg.k8s.values_files == (
        (tmp_path / "charts" / "values-alpha.yaml").resolve(),
        Path("/abs/values.yaml"),
    )
    assert cfg.metadata == {"owner": "platform"}


def test_load_config_env_overrides_and_service_lookup(tmp_path: Path) -> None:
    """Verify PTF_* environment overrides update config without mutating YAML."""
    cfg_file = _write_yaml(
        tmp_path / "ptf.yaml",
        """
services:
  primary:
    name: custom-name
    base_url: http://old.example.invalid
""",
    )
    repo_dir = tmp_path / "override-repo"
    cfg = load_config(
        cfg_file,
        environ={
            "PTF_ENV": "alpha",
            "PTF_TIMEOUT_SECONDS": "30",
            "PTF_REPO_ROOT": str(repo_dir),
            "PTF_COLLECTED_FLOOR": "12",
            "PTF_BASE_URL": "http://new.example.invalid",
            "PTF_K8S_NAMESPACE": "ns-a",
            "PTF_K8S_CONTEXT": "ctx-a",
            "PTF_OTEL_SERVICE_NAME": "svc-a",
        },
    )
    assert cfg.env == "alpha"
    assert cfg.default_timeout_seconds == 30.0
    assert cfg.repo.root == repo_dir.resolve()
    assert cfg.repo.collected_floor == 12
    assert list(cfg.services.keys()) == ["primary"]
    assert cfg.service("primary").name == "custom-name"
    assert cfg.service("primary").base_url == "http://new.example.invalid"
    assert cfg.k8s.namespace == "ns-a"
    assert cfg.k8s.context == "ctx-a"
    assert cfg.otel.service_name == "svc-a"

    with pytest.raises(KeyError, match="available: primary"):
        cfg.service("missing")


def test_from_env_defaults_and_base_url_creation() -> None:
    """Verify from_env builds defaults and creates a default service on URL override."""
    bare = from_env({})
    assert bare.env == "local"
    assert bare.primary_service is None
    with pytest.raises(KeyError, match="<none>"):
        bare.service("api")

    with_url = from_env({"PTF_BASE_URL": "http://127.0.0.1:8080"})
    assert with_url.primary_service is not None
    assert with_url.primary_service.base_url == "http://127.0.0.1:8080"


def test_load_config_absolute_repo_root(tmp_path: Path) -> None:
    """Verify absolute repo roots stay unchanged when loading YAML."""
    abs_root = tmp_path / "abs-repo"
    cfg_file = _write_yaml(
        tmp_path / "ptf.yaml",
        f"""
repo:
  root: {abs_root}
""",
    )
    cfg = load_config(cfg_file, environ={})
    assert cfg.repo.root == abs_root


@pytest.mark.parametrize(
    ("content", "match"),
    [
        ("", "empty"),
        ("- item", "must be a mapping"),
        ("unknown_key: 1", "Unknown key"),
        ("repo:\n  root: 123", "repo.root must be a string"),
        ("repo:\n  source_dirs: src", "sequence of strings"),
        ("repo:\n  bad: 1", "Unknown key"),
        ("auth:\n  token: hardcoded", "Forbidden literal secret"),
        ("auth:\n  token_env: not-uppercase", "uppercase POSIX env var"),
        ("services:\n  api:\n    secret: nope", "Forbidden literal secret"),
        ("services:\n  api:\n    extra:\n      password: nope", "Forbidden literal secret"),
        ("metadata:\n  api_key: nope", "Forbidden literal secret"),
        ("k8s:\n  chart_path: 42", "k8s.chart_path must be a string"),
        ("otel:\n  protocol: telnet", "OtelConfig.protocol"),
        ("default_timeout_seconds: 0", "positive number"),
        ("123: value", "keys must be strings"),
    ],
)
def test_load_config_rejects_invalid_yaml(tmp_path: Path, content: str, match: str) -> None:
    """Verify malformed YAML, unknown keys, and literal secrets fail loudly."""
    cfg_file = _write_yaml(tmp_path / "bad.yaml", content)
    with pytest.raises(ValueError, match=match):
        load_config(cfg_file, environ={})


def test_config_dataclass_validation_bounds() -> None:
    """Verify direct dataclass constructors reject invalid bounds and booleans."""
    with pytest.raises(ValueError, match="must not be empty"):
        ServiceConfig(name="   ")
    with pytest.raises(ValueError, match="positive number"):
        ServiceConfig(name="api", timeout_seconds=True)
    with pytest.raises(ValueError, match="coverage_threshold"):
        RepoConfig(coverage_threshold=0)
    with pytest.raises(ValueError, match="coverage_threshold"):
        RepoConfig(coverage_threshold=True)
    with pytest.raises(ValueError, match="non-negative integer"):
        RepoConfig(collected_floor=-1)
    with pytest.raises(ValueError, match="non-negative integer"):
        RepoConfig(collected_floor=False)
    with pytest.raises(ValueError, match="uppercase POSIX"):
        AuthConfig(token_env="ghp_" + "A" * 20)
    with pytest.raises(ValueError, match="non-negative integer"):
        OtelConfig(min_logs=-1)
    with pytest.raises(ValueError, match="positive number"):
        TargetConfig(default_timeout_seconds=-5.0)
    with pytest.raises(ValueError, match="PTF_COLLECTED_FLOOR"):
        from_env({"PTF_COLLECTED_FLOOR": "abc"})
    assert K8sConfig().psa_enforce == "restricted"


def test_load_config_full_suites_section_and_relative_paths(tmp_path: Path) -> None:
    """Verify suites YAML parsing resolves all relative paths and preserves fields."""
    cfg_file = _write_yaml(
        tmp_path / "ptf.yaml",
        """
repo:
  name: sample-svc
suites:
  profile: quart-service
  enabled: [repo_hygiene, otel, coverage]
  not_applicable:
    static_site: "Service renders dynamic SPA only"
  otel_ndjson_path: ./out/otel.ndjson
  k8s_manifests_path: /abs/manifests
  k8s_env: alpha
  require_dockerfiles: true
  openapi_spec_path: ./specs/openapi.yaml
  frontend_routes_path: ./ui/routes.ts
  backend_routes_path: ./src/routes.py
  static_site_dir: ./dist
  max_a11y_issues: 2
  web_paths: ["/", "/health"]
  web_auth_paths: ["/dashboard"]
  web_required_testids: ["nav-main"]
  css_required_classes: ["btn-primary"]
  cli_command: ["demo-cli", "--help"]
  cli_valid_corpus_dir: ./corpus/valid
  cli_invalid_corpus_dir: ./corpus/invalid
  auth_protected_path: /api/v1/items
  auth_tenant_a: 11111111-1111-4111-8111-111111111111
  auth_tenant_b: 22222222-2222-4222-8222-222222222222
  auth_expected_dto_fields: [public_id, status]
  crud_collection_path: /api/v1/items
  crud_create_payload:
    name: sample-item
  crud_filter_field: status
  crud_filter_value: "1"
  licensing_tier_endpoint: /api/v1/license/tier
  licensing_flag_endpoint: /api/v1/flags
  coverage_reports:
    - format: lcov
      path: ./cov/lcov.info
      min_pct: 92.0
      require_branches: false
""",
    )
    cfg = load_config(cfg_file, environ={"PTF_ENV": "ci"})
    assert cfg.env == "ci"
    s = cfg.suites
    assert s.profile == "quart-service"
    assert s.enabled == ("repo_hygiene", "otel", "coverage")
    assert s.not_applicable == {"static_site": "Service renders dynamic SPA only"}
    assert s.otel_ndjson_path == (tmp_path / "out" / "otel.ndjson").resolve()
    assert s.k8s_manifests_path == Path("/abs/manifests")
    assert s.k8s_env == "alpha"
    assert s.require_dockerfiles is True
    assert s.openapi_spec_path == (tmp_path / "specs" / "openapi.yaml").resolve()
    assert s.frontend_routes_path == (tmp_path / "ui" / "routes.ts").resolve()
    assert s.backend_routes_path == (tmp_path / "src" / "routes.py").resolve()
    assert s.static_site_dir == (tmp_path / "dist").resolve()
    assert s.max_a11y_issues == 2
    assert s.web_paths == ("/", "/health")
    assert s.web_auth_paths == ("/dashboard",)
    assert s.web_required_testids == ("nav-main",)
    assert s.css_required_classes == ("btn-primary",)
    assert s.cli_command == ("demo-cli", "--help")
    assert s.cli_valid_corpus_dir == (tmp_path / "corpus" / "valid").resolve()
    assert s.cli_invalid_corpus_dir == (tmp_path / "corpus" / "invalid").resolve()
    assert s.auth_protected_path == "/api/v1/items"
    assert s.auth_expected_dto_fields == ("public_id", "status")
    assert s.crud_create_payload == {"name": "sample-item"}
    assert s.coverage_reports == (
        CoverageTargetConfig(
            format="lcov",
            path=(tmp_path / "cov" / "lcov.info").resolve(),
            min_pct=92.0,
            require_branches=False,
        ),
    )


@pytest.mark.parametrize(
    ("content", "match"),
    [
        ("suites:\n  unknown_opt: true", "Unknown key"),
        ("suites:\n  token: hardcoded", "Forbidden literal secret"),
        ("suites:\n  crud_create_payload:\n    password: nope", "Forbidden literal secret"),
        ("suites:\n  profile: invalid-prof", r"StandardSuitesConfig\.profile"),
        ("suites:\n  enabled: [not_a_suite]", "Unknown suite ID"),
        ("suites:\n  not_applicable:\n    not_a_suite: reason", "Unknown suite ID"),
        ("suites:\n  not_applicable:\n    cli: '   '", "non-empty reason"),
        ("suites:\n  not_applicable:\n    cli: 123", "must be a string"),
        ("suites:\n  otel_ndjson_path: 42", "must be a string path"),
        ("suites:\n  max_a11y_issues: true", "non-negative integer"),
        ("suites:\n  coverage_reports: bad", "sequence of mappings"),
        ("suites:\n  coverage_reports:\n    - format: 123\n      path: x", "format must be"),
        ("suites:\n  coverage_reports:\n    - format: lcov", "path is required"),
        (
            "suites:\n  coverage_reports:\n    - format: lcov\n      path: x\n      extra: 1",
            "Unknown key",
        ),
        (
            "suites:\n  coverage_reports:\n    - format: xml\n      path: x",
            r"CoverageTargetConfig\.format",
        ),
        (
            "suites:\n  coverage_reports:\n    - format: go\n      path: x\n      min_pct: 105",
            r"CoverageTargetConfig\.min_pct",
        ),
        (
            "suites:\n  coverage_reports:\n    - format: jest\n      path: x\n      min_pct: false",
            r"CoverageTargetConfig\.min_pct",
        ),
    ],
)
def test_load_config_rejects_invalid_suites_yaml(tmp_path: Path, content: str, match: str) -> None:
    """Verify invalid suites configuration blocks fail loudly."""
    cfg_file = _write_yaml(tmp_path / "bad_suites.yaml", content)
    with pytest.raises(ValueError, match=match):
        load_config(cfg_file, environ={})


def test_suites_dataclass_direct_validation() -> None:
    """Verify direct StandardSuitesConfig and CoverageTargetConfig bounds checks."""
    with pytest.raises(ValueError, match=r"CoverageTargetConfig\.format"):
        CoverageTargetConfig(format="bad", path=Path("cov.info"))
    with pytest.raises(ValueError, match=r"CoverageTargetConfig\.min_pct"):
        CoverageTargetConfig(format="cobertura", path=Path("cov.xml"), min_pct=0)
    with pytest.raises(ValueError, match=r"StandardSuitesConfig\.profile"):
        StandardSuitesConfig(profile="missing")
    with pytest.raises(ValueError, match="non-empty reason"):
        StandardSuitesConfig(not_applicable={"cli": ""})
    assert StandardSuitesConfig().web_paths == ("/",)
