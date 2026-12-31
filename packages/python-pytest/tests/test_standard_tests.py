"""Offline tests for ``penguin_pytest.standard_tests`` and starter templates.

Exercises all 16 canonical suite runners (pass and fail paths), profile and
exemption resolution, template validation, and a real ``--pyargs`` pytest run.
"""

from __future__ import annotations

import ast
import base64
import http.server
import importlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml

from penguin_pytest.core.config import (
    AuthConfig,
    CoverageTargetConfig,
    K8sConfig,
    OtelConfig,
    RepoConfig,
    ServiceConfig,
    StandardSuitesConfig,
    TargetConfig,
    load_config,
)
from penguin_pytest.core.plugin import STANDARD_MARKERS
from penguin_pytest.core.profiles import PROFILES, STANDARD_SUITE_IDS
from penguin_pytest.standard_tests import (
    STANDARD_SUITE_REGISTRY,
    StandardSuiteSpec,
    execute_pytest_standard_suite,
    resolve_active_suites,
    run_standard_suites,
)
from penguin_pytest.templates import TEMPLATES_DIR

_SHA64 = "a" * 64
_SHA40 = "b" * 40
_VALID_DOCKERFILE = (
    f"FROM python:3.13-slim@sha256:{_SHA64}\n"
    "RUN useradd --create-home appuser\n"
    "USER appuser\n"
    'ENTRYPOINT ["python3", "src/app.py"]\n'
)
_VALID_WORKFLOW = (
    "name: CI\n"
    "on:\n"
    "  pull_request:\n"
    "    branches: [release/v1.0.X]\n"
    "jobs:\n"
    "  test:\n"
    "    runs-on:\n"
    "      group: dal2alpha\n"
    "    steps:\n"
    f"      - uses: actions/checkout@{_SHA40}\n"
    "      - run: pytest\n"
)
_VALID_K8S = (
    "apiVersion: v1\n"
    "kind: Namespace\n"
    "metadata:\n"
    "  name: demo\n"
    "  labels:\n"
    "    pod-security.kubernetes.io/enforce: restricted\n"
    "---\n"
    "apiVersion: apps/v1\n"
    "kind: Deployment\n"
    "metadata:\n"
    "  name: demo-api\n"
    "  namespace: demo\n"
    "spec:\n"
    "  template:\n"
    "    spec:\n"
    "      securityContext:\n"
    "        runAsNonRoot: true\n"
    "      containers:\n"
    "        - name: api\n"
    f"          image: ghcr.io/penguintechinc/demo@sha256:{_SHA64}\n"
    "          securityContext:\n"
    "            readOnlyRootFilesystem: true\n"
    "---\n"
    "apiVersion: cilium.io/v2\n"
    "kind: CiliumNetworkPolicy\n"
    "metadata:\n"
    "  name: default-deny\n"
    "  namespace: demo\n"
    "spec:\n"
    "  endpointSelector: {}\n"
    "  ingress: []\n"
    "  egress: []\n"
    "---\n"
    "apiVersion: cilium.io/v1alpha1\n"
    "kind: TracingPolicy\n"
    "metadata:\n"
    "  name: demo-exec\n"
    "spec:\n"
    "  kprobes:\n"
    "    - call: security_bprm_check\n"
)
_VALID_OPENAPI = (
    "openapi: 3.0.3\n"
    "info:\n"
    "  title: Demo API\n"
    "  version: 1.0.0\n"
    "components:\n"
    "  securitySchemes:\n"
    "    bearerAuth:\n"
    "      type: http\n"
    "      scheme: bearer\n"
    "paths:\n"
    "  /api/v1/items:\n"
    "    get:\n"
    "      responses:\n"
    "        '200':\n"
    "          description: ok\n"
)
_VALID_HTML = (
    "<!doctype html>\n"
    '<html lang="en">\n'
    "<head>\n"
    '  <meta charset="utf-8">\n'
    "  <title>Demo Service</title>\n"
    '  <meta name="description" content="Demo static page">\n'
    '  <link rel="canonical" href="https://demo.penguintech.cloud/">\n'
    '  <link rel="stylesheet" href="/app.css">\n'
    "</head>\n"
    "<body>\n"
    '  <h1 data-testid="hero">Demo</h1>\n'
    '  <img src="/logo.png" alt="Demo logo">\n'
    "</body>\n"
    "</html>\n"
)
_VALID_LCOV = (
    "TN:\n"
    "SF:src/app.py\n"
    "FN:1,main\n"
    "FNDA:2,main\n"
    "FNF:1\n"
    "FNH:1\n"
    "BRDA:2,0,0,1\n"
    "BRDA:2,0,1,1\n"
    "BRF:2\n"
    "BRH:2\n"
    "DA:1,1\n"
    "DA:2,1\n"
    "LF:2\n"
    "LH:2\n"
    "end_of_record\n"
)


def _decode_jwt_unverified(token: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Decode JWT header and payload without signature check for loopback stubs."""
    parts = token.split(".")
    if len(parts) != 3 or not parts[0] or not parts[1]:
        return None
    try:
        hdr = json.loads(base64.urlsafe_b64decode(parts[0] + "=" * (-len(parts[0]) % 4)))
        pld = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except Exception:
        return None
    if not isinstance(hdr, dict) or not isinstance(pld, dict):
        return None
    return hdr, pld


def _unused_loopback_port() -> int:
    """Reserve and release an ephemeral closed loopback port for error-path tests."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _write_valid_repo(root: Path, *, include_dockerfile: bool = True) -> None:
    """Create a minimal repository passing hygiene, logging, and workflow gates."""
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "app.py").write_text(
        "from penguin_logging import get_logger\n\nlogger = get_logger(__name__)\n",
        encoding="utf-8",
    )
    (root / "Makefile").write_text("check:\n\t@echo ok\n", encoding="utf-8")
    wf_dir = root / ".github" / "workflows"
    wf_dir.mkdir(parents=True, exist_ok=True)
    (wf_dir / "ci.yml").write_text(_VALID_WORKFLOW, encoding="utf-8")
    if include_dockerfile:
        (root / "Dockerfile").write_text(_VALID_DOCKERFILE, encoding="utf-8")


def _write_valid_otel_ndjson(path: Path) -> None:
    """Write a clean OTLP/JSON NDJSON file containing log, histogram, and span."""
    payload = {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": [{"key": "service.name", "value": {"stringValue": "d"}}]
                },
                "scopeLogs": [{"logRecords": [{"body": {"stringValue": "started"}}]}],
            }
        ],
        "resourceMetrics": [
            {
                "scopeMetrics": [
                    {
                        "metrics": [
                            {
                                "name": "req_duration_ms",
                                "histogram": {"dataPoints": [{"count": "1"}]},
                            }
                        ]
                    }
                ]
            }
        ],
        "resourceSpans": [{"scopeSpans": [{"spans": [{"name": "handle_request"}]}]}],
    }
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")


def _write_valid_site(site_dir: Path) -> None:
    """Create a static site directory passing XSS, link, a11y, and SEO checks."""
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "index.html").write_text(_VALID_HTML, encoding="utf-8")
    (site_dir / "app.css").write_text(
        ".w-64{width:16rem}.hover\\:bg-blue-500:hover{color:blue}\n",
        encoding="utf-8",
    )
    (site_dir / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n")


def _write_cli_script(script_path: Path) -> None:
    """Write a tiny Python CLI accepting --help and validating JSON config files."""
    script_path.write_text(
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "if '--help' in args:\n"
        "    print('Usage: demo-cli [options] <config>')\n"
        "    raise SystemExit(0)\n"
        "if not args:\n"
        "    print('missing config path', file=sys.stderr)\n"
        "    raise SystemExit(2)\n"
        "with open(args[0], encoding='utf-8') as fh:\n"
        "    data = json.load(fh)\n"
        "if not isinstance(data, dict) or not data.get('valid'):\n"
        "    print('invalid config payload', file=sys.stderr)\n"
        "    raise SystemExit(1)\n"
        "print('ok')\n",
        encoding="utf-8",
    )


class _LoopbackAppServer(http.server.ThreadingHTTPServer):
    """Loopback ThreadingHTTPServer holding in-memory items for suite tests."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, tenant_a: str) -> None:
        """Bind strictly to 127.0.0.1:0 with seeded UUID items."""
        self.tenant_a = tenant_a
        self.items: dict[str, dict[str, Any]] = {
            str(uuid.uuid4()): {"status": "active", "name": "alpha"},
            str(uuid.uuid4()): {"status": "active", "name": "beta"},
            str(uuid.uuid4()): {"status": "archived", "name": "gamma"},
        }
        for key, item in self.items.items():
            item["public_id"] = key
        super().__init__(("127.0.0.1", 0), _LoopbackHandler)


class _LoopbackHandler(http.server.BaseHTTPRequestHandler):
    """HTTP handler serving health, auth, CRUD, licensing, web, and CSS routes."""

    server: _LoopbackAppServer

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        """Write an HTTP response with explicit Content-Length and baseline headers."""
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'")
        self.send_header("Referrer-Policy", "no-referrer")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        """Serialize JSON payload and write response bytes."""
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json")

    def _read_json(self) -> dict[str, Any]:
        """Read and decode a JSON request body cleanly."""
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        decoded = json.loads(raw.decode("utf-8"))
        assert isinstance(decoded, dict)
        return decoded

    def _handle_protected(self, query: dict[str, list[str]]) -> None:
        """Enforce JWT presence/expiry/alg/tenant checks on /api/v1/protected."""
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            self._send_json(401, {"error": "missing bearer"})
            return
        decoded = _decode_jwt_unverified(auth.removeprefix("Bearer ").strip())
        if decoded is None:
            self._send_json(401, {"error": "malformed jwt"})
            return
        header, claims = decoded
        if str(header.get("alg", "")).lower() == "none" or not auth.split(".")[-1]:
            self._send_json(401, {"error": "unsigned jwt"})
            return
        exp = claims.get("exp")
        if not isinstance(exp, int | float) or exp <= time.time():
            self._send_json(401, {"error": "expired jwt"})
            return
        tenant = claims.get("tenant")
        if not isinstance(tenant, str) or not tenant:
            self._send_json(403, {"error": "missing tenant"})
            return
        header_tenant = self.headers.get("X-Tenant-ID")
        if header_tenant and header_tenant != tenant:
            self._send_json(403, {"error": "tenant mismatch"})
            return
        if "tenant_id" in query and query["tenant_id"][0] != tenant:
            self._send_json(403, {"error": "tenant query spoof"})
            return
        self._send_json(200, {"public_id": str(uuid.uuid4()), "status": "ok"})

    def do_GET(self) -> None:
        """Handle GET probes across all standardized test suite endpoints."""
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if path in {"/healthz", "/readyz"}:
            self._send_json(200, {"status": "ok"})
            return
        if path == "/failz":
            self._send_json(503, {"status": "down"})
            return
        if path == "/api/v1/protected":
            self._handle_protected(query)
            return
        if path == "/api/v1/items":
            if "limit" in query:
                limit = int(query["limit"][0])
                if limit <= 0:
                    self._send_json(400, {"error": "limit must be positive"})
                    return
                limit = min(limit, 100)
            else:
                limit = 100
            items = list(self.server.items.values())
            if "status" in query:
                wanted = query["status"][0]
                items = [item for item in items if item.get("status") == wanted]
            start = int(query.get("cursor", ["0"])[0])
            page = items[start : start + limit]
            next_cursor = str(start + limit) if start + limit < len(items) else None
            self._send_json(200, {"items": page, "next_cursor": next_cursor})
            return
        if path.startswith("/api/v1/items/"):
            item_id = path.rsplit("/", 1)[-1]
            item = self.server.items.get(item_id)
            if item is None:
                self._send_json(404, {"error": "not found"})
                return
            self._send_json(200, item)
            return
        if path == "/api/v1/tier":
            self._send_json(200, {"tier": "enterprise"})
            return
        if path == "/api/v1/flags":
            self._send_json(200, {"flags": {"demo.feat": False}})
            return
        if path == "/api/v1/flags-ff":
            self._send_json(200, {"featureFlags": {"demo.feat": True}})
            return
        if path == "/api/v1/flags-flat":
            self._send_json(200, {"demo.feat": False})
            return
        if path == "/bad-status":
            self._send_json(500, {"error": "boom"})
            return
        if path == "/bad-json":
            self._send(200, b"not-json", "application/json")
            return
        if path == "/bad-obj":
            self._send_json(200, ["not", "object"])
            return
        if path == "/bad-tier":
            self._send_json(200, {"tier": "gold"})
            return
        if path == "/bad-flags":
            self._send_json(200, {"flags": ["not", "mapping"]})
            return
        if path == "/":
            self._send(200, _VALID_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/app.css":
            css = ".w-64{width:16rem}.hover\\:bg-blue-500:hover{color:blue}\n"
            self._send(200, css.encode("utf-8"), "text/css; charset=utf-8")
            return
        if path == "/dashboard":
            self._send_json(401, {"error": "unauthorized"})
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        """Create an item on POST /api/v1/items with a generated UUID public_id."""
        if self.path != "/api/v1/items":
            self._send_json(404, {"error": "not found"})
            return
        body = self._read_json()
        item_id = str(uuid.uuid4())
        record = {**body, "public_id": item_id}
        self.server.items[item_id] = record
        self._send_json(201, record)

    def do_PATCH(self) -> None:
        """Update an existing item on PATCH /api/v1/items/<uuid>."""
        if not self.path.startswith("/api/v1/items/"):
            self._send_json(404, {"error": "not found"})
            return
        item_id = self.path.rsplit("/", 1)[-1]
        item = self.server.items.get(item_id)
        if item is None:
            self._send_json(404, {"error": "not found"})
            return
        body = self._read_json()
        item.update(body)
        self._send_json(200, item)

    def do_DELETE(self) -> None:
        """Delete an item on DELETE /api/v1/items/<uuid>."""
        if not self.path.startswith("/api/v1/items/"):
            self._send_json(404, {"error": "not found"})
            return
        item_id = self.path.rsplit("/", 1)[-1]
        if item_id not in self.server.items:
            self._send_json(404, {"error": "not found"})
            return
        del self.server.items[item_id]
        self._send(204, b"", "application/octet-stream")

    def log_message(self, format: str, *args: Any) -> None:
        """Silence HTTP request logs during pytest runs."""
        return


@contextmanager
def _loopback_server() -> Iterator[tuple[str, str]]:
    """Yield ``(base_url, tenant_a_uuid)`` for a live loopback test server."""
    tenant_a = str(uuid.uuid4())
    server = _LoopbackAppServer(tenant_a)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = int(server.server_address[1])
    try:
        yield f"http://127.0.0.1:{port}", tenant_a
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def _full_passing_config(tmp_path: Path, base_url: str, tenant_a: str) -> TargetConfig:
    """Build a TargetConfig wired so all 16 canonical suites pass offline."""
    repo_root = tmp_path / "repo"
    _write_valid_repo(repo_root, include_dockerfile=True)

    k8s_file = tmp_path / "manifests.yaml"
    k8s_file.write_text(_VALID_K8S, encoding="utf-8")

    otel_file = tmp_path / "otel.ndjson"
    _write_valid_otel_ndjson(otel_file)

    openapi_file = tmp_path / "openapi.yaml"
    openapi_file.write_text(_VALID_OPENAPI, encoding="utf-8")

    fe_routes = tmp_path / "frontend_routes.json"
    fe_routes.write_text(json.dumps(["GET /api/v1/items"]), encoding="utf-8")
    be_routes = tmp_path / "backend_routes.yaml"
    be_routes.write_text(yaml.safe_dump(["GET /api/v1/items"]), encoding="utf-8")

    cli_script = tmp_path / "demo_cli.py"
    _write_cli_script(cli_script)
    valid_dir = tmp_path / "corpus_valid"
    invalid_dir = tmp_path / "corpus_invalid"
    valid_dir.mkdir()
    invalid_dir.mkdir()
    (valid_dir / "ok.json").write_text(json.dumps({"valid": True}), encoding="utf-8")
    (invalid_dir / "bad.json").write_text(json.dumps({"valid": False}), encoding="utf-8")

    site_dir = tmp_path / "site"
    _write_valid_site(site_dir)

    lcov_file = tmp_path / "coverage.lcov"
    lcov_file.write_text(_VALID_LCOV, encoding="utf-8")

    return TargetConfig(
        repo=RepoConfig(name="demo", root=repo_root, source_dirs=("src",)),
        services={"api": ServiceConfig(name="api", base_url=base_url)},
        auth=AuthConfig(),
        otel=OtelConfig(
            service_name="demo", min_logs=1, min_metrics=1, min_histograms=1, min_spans=1
        ),
        k8s=K8sConfig(namespace="demo"),
        suites=StandardSuitesConfig(
            profile="custom",
            enabled=STANDARD_SUITE_IDS,
            otel_ndjson_path=otel_file,
            k8s_manifests_path=k8s_file,
            k8s_env="beta",
            require_dockerfiles=True,
            openapi_spec_path=openapi_file,
            frontend_routes_path=fe_routes,
            backend_routes_path=be_routes,
            static_site_dir=site_dir,
            web_paths=("/",),
            web_auth_paths=("/dashboard",),
            web_required_testids=("hero",),
            css_required_classes=("w-64", "hover:bg-blue-500"),
            cli_command=(sys.executable, str(cli_script)),
            cli_valid_corpus_dir=valid_dir,
            cli_invalid_corpus_dir=invalid_dir,
            auth_protected_path="/api/v1/protected",
            auth_tenant_a=tenant_a,
            auth_tenant_b=str(uuid.uuid4()),
            auth_expected_dto_fields=("public_id", "status"),
            crud_collection_path="/api/v1/items",
            crud_create_payload={"status": "active", "name": "created"},
            crud_filter_field="status",
            crud_filter_value="active",
            licensing_tier_endpoint="/api/v1/tier",
            licensing_flag_endpoint="/api/v1/flags",
            coverage_reports=(CoverageTargetConfig(format="lcov", path=lcov_file, min_pct=90.0),),
        ),
    )


def test_registry_completeness_and_module_conformance() -> None:
    """Verify registry matches STANDARD_SUITE_IDS and wrappers stay assertion-free."""
    assert set(STANDARD_SUITE_REGISTRY) == set(STANDARD_SUITE_IDS)
    assert len(STANDARD_SUITE_REGISTRY) == 16
    valid_markers = {name for name, _ in STANDARD_MARKERS}
    std_dir = Path(STANDARD_SUITE_REGISTRY["repo_hygiene"].runner.__code__.co_filename).parent
    for suite_id, spec in STANDARD_SUITE_REGISTRY.items():
        assert isinstance(spec, StandardSuiteSpec)
        assert spec.suite_id == suite_id
        assert spec.module_name == f"test_std_{suite_id}"
        assert spec.marker in valid_markers
        mod_path = std_dir / f"{spec.module_name}.py"
        assert mod_path.is_file()
        tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
        assert not any(isinstance(node, ast.Assert) for node in ast.walk(tree))


def test_resolve_active_suites_profiles_overrides_and_errors() -> None:
    """Verify profile resolution, exemptions, overrides, and fail-loud validation."""
    for name, profile in PROFILES.items():
        cfg = TargetConfig(suites=StandardSuitesConfig(profile=name))
        active, na_map = resolve_active_suites(cfg)
        assert active == profile.required_suites
        assert na_map == {}

    exempt_cfg = TargetConfig(
        suites=StandardSuitesConfig(
            profile="library",
            not_applicable={"coverage": "delegated to native crate"},
        )
    )
    active, na_map = resolve_active_suites(exempt_cfg)
    assert "coverage" not in active
    assert na_map == {"coverage": "delegated to native crate"}

    override_active, _ = resolve_active_suites(
        exempt_cfg,
        suites_override=("repo_hygiene", "repo_hygiene", "coverage"),
    )
    assert override_active == ("repo_hygiene", "coverage")

    prof_active, _ = resolve_active_suites(exempt_cfg, profile_override="static-site")
    assert prof_active == PROFILES["static-site"].required_suites

    custom_override, _ = resolve_active_suites(
        TargetConfig(suites=StandardSuitesConfig(profile="library", enabled=("repo_hygiene",))),
        profile_override="custom",
    )
    assert custom_override == ("repo_hygiene",)

    with pytest.raises(ValueError, match="Unknown profile override"):
        resolve_active_suites(TargetConfig(), profile_override="nope")
    with pytest.raises(ValueError, match="Unknown suite ID"):
        resolve_active_suites(TargetConfig(), suites_override=("bad_suite",))
    with pytest.raises(ValueError, match="requires suite"):
        resolve_active_suites(
            TargetConfig(suites=StandardSuitesConfig(profile="library", enabled=("repo_hygiene",)))
        )
    with pytest.raises(ValueError, match="empty"):
        resolve_active_suites(TargetConfig())

    mutated = StandardSuitesConfig(profile="custom", enabled=("repo_hygiene",))
    object.__setattr__(mutated, "not_applicable", {"coverage": "   "})
    with pytest.raises(ValueError, match="non-empty reason"):
        resolve_active_suites(TargetConfig(suites=mutated))


def test_all_16_suite_runners_pass_offline(tmp_path: Path) -> None:
    """Execute all 16 suites via run_standard_suites against offline fixtures."""
    with _loopback_server() as (base_url, tenant_a):
        cfg = _full_passing_config(tmp_path, base_url, tenant_a)
        report = run_standard_suites(cfg)
        assert report.passed, report.to_table()
        assert report.metadata["profile"] == "custom"
        assert report.metadata["active_suites"] == list(STANDARD_SUITE_IDS)
        assert report.metadata["not_applicable"] == {}
        prefixes = {check.name.split(":", 1)[0] for check in report.checks}
        assert prefixes == set(STANDARD_SUITE_IDS)
        for _suite_id, spec in STANDARD_SUITE_REGISTRY.items():
            module = importlib.import_module(f"penguin_pytest.standard_tests.{spec.module_name}")
            test_fn = getattr(module, spec.module_name)
            test_fn(cfg)


def test_missing_config_and_broken_targets_fail_loud(tmp_path: Path) -> None:
    """Verify every configurable suite fails loudly when unset or target breaks."""
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    empty_cfg = TargetConfig(repo=RepoConfig(name="demo", root=empty_repo))

    for suite_id in (
        "containers",
        "k8s_helm",
        "otel",
        "health",
        "auth_tenancy",
        "crud_filters",
        "licensing",
        "contracts",
        "cli",
        "web_smoke",
        "css_bundle",
        "static_site",
        "coverage",
    ):
        report = STANDARD_SUITE_REGISTRY[suite_id].runner(empty_cfg)
        assert not report.passed, f"{suite_id} unexpectedly passed with empty config"

    # Containers message directs users to declare not_applicable.containers.
    cont_report = STANDARD_SUITE_REGISTRY["containers"].runner(empty_cfg)
    assert "not_applicable.containers" in cont_report.checks[0].message

    # Invalid URL scheme triggers _require_service_client ValueError path.
    bad_url_cfg = TargetConfig(services={"api": ServiceConfig(name="api", base_url="ftp://bad")})
    for suite_id in ("health", "auth_tenancy", "crud_filters", "licensing"):
        assert not STANDARD_SUITE_REGISTRY[suite_id].runner(bad_url_cfg).passed

    # k8s_helm fallback to k8s.chart_path and missing otel file error.
    k8s_file = tmp_path / "k8s_fallback.yaml"
    k8s_file.write_text(_VALID_K8S, encoding="utf-8")
    k8s_cfg = TargetConfig(k8s=K8sConfig(namespace="demo", chart_path=k8s_file))
    assert STANDARD_SUITE_REGISTRY["k8s_helm"].runner(k8s_cfg).passed
    bad_otel = TargetConfig(
        suites=StandardSuitesConfig(otel_ndjson_path=tmp_path / "missing.ndjson")
    )
    assert not STANDARD_SUITE_REGISTRY["otel"].runner(bad_otel).passed

    # Contracts edge paths: bad OpenAPI, non-mapping OpenAPI, unpaired routes, bad route file.
    bad_openapi = tmp_path / "bad_openapi.yaml"
    bad_openapi.write_text("- not-a-mapping\n", encoding="utf-8")
    bad_routes = tmp_path / "routes.txt"
    bad_routes.write_text("# comment\nGET /api/v1/items\n", encoding="utf-8")
    bad_json_routes = tmp_path / "bad_routes.json"
    bad_json_routes.write_text('{"not": "list"}', encoding="utf-8")

    assert (
        not STANDARD_SUITE_REGISTRY["contracts"]
        .runner(
            TargetConfig(suites=StandardSuitesConfig(openapi_spec_path=tmp_path / "missing.yaml"))
        )
        .passed
    )
    assert (
        not STANDARD_SUITE_REGISTRY["contracts"]
        .runner(TargetConfig(suites=StandardSuitesConfig(openapi_spec_path=bad_openapi)))
        .passed
    )
    assert (
        not STANDARD_SUITE_REGISTRY["contracts"]
        .runner(TargetConfig(suites=StandardSuitesConfig(frontend_routes_path=bad_routes)))
        .passed
    )
    assert (
        not STANDARD_SUITE_REGISTRY["contracts"]
        .runner(
            TargetConfig(
                suites=StandardSuitesConfig(
                    frontend_routes_path=bad_json_routes,
                    backend_routes_path=bad_routes,
                )
            )
        )
        .passed
    )
    assert (
        not STANDARD_SUITE_REGISTRY["contracts"]
        .runner(
            TargetConfig(
                suites=StandardSuitesConfig(
                    frontend_routes_path=tmp_path / "missing_fe.txt",
                    backend_routes_path=bad_routes,
                )
            )
        )
        .passed
    )
    assert (
        STANDARD_SUITE_REGISTRY["contracts"]
        .runner(
            TargetConfig(
                suites=StandardSuitesConfig(
                    frontend_routes_path=bad_routes,
                    backend_routes_path=bad_routes,
                )
            )
        )
        .passed
    )

    # CLI unpaired corpus dir fails loudly.
    cli_script = tmp_path / "cli_only.py"
    _write_cli_script(cli_script)
    valid_dir = tmp_path / "only_valid"
    valid_dir.mkdir()
    assert (
        not STANDARD_SUITE_REGISTRY["cli"]
        .runner(
            TargetConfig(
                suites=StandardSuitesConfig(
                    cli_command=(sys.executable, str(cli_script)),
                    cli_valid_corpus_dir=valid_dir,
                )
            )
        )
        .passed
    )
    assert (
        STANDARD_SUITE_REGISTRY["cli"]
        .runner(
            TargetConfig(suites=StandardSuitesConfig(cli_command=(sys.executable, str(cli_script))))
        )
        .passed
    )

    # Auth identical tenants, missing protected path, invalid-tokens-only, and dead-port errors.
    dead_url = f"http://127.0.0.1:{_unused_loopback_port()}"
    same_tenant = str(uuid.uuid4())
    with _loopback_server() as (base_url, _tenant_a):
        assert (
            STANDARD_SUITE_REGISTRY["auth_tenancy"]
            .runner(
                TargetConfig(
                    services={"api": ServiceConfig(name="api", base_url=base_url)},
                    suites=StandardSuitesConfig(auth_protected_path="/api/v1/protected"),
                )
            )
            .passed
        )
        assert (
            not STANDARD_SUITE_REGISTRY["auth_tenancy"]
            .runner(TargetConfig(services={"api": ServiceConfig(name="api", base_url=base_url)}))
            .passed
        )
        assert (
            not STANDARD_SUITE_REGISTRY["auth_tenancy"]
            .runner(
                TargetConfig(
                    services={"api": ServiceConfig(name="api", base_url=base_url)},
                    suites=StandardSuitesConfig(
                        auth_protected_path="/api/v1/protected",
                        auth_tenant_a=same_tenant,
                        auth_tenant_b=same_tenant,
                    ),
                )
            )
            .passed
        )
        assert (
            not STANDARD_SUITE_REGISTRY["crud_filters"]
            .runner(TargetConfig(services={"api": ServiceConfig(name="api", base_url=base_url)}))
            .passed
        )
        # Pagination-only CRUD config passes.
        assert (
            STANDARD_SUITE_REGISTRY["crud_filters"]
            .runner(
                TargetConfig(
                    services={"api": ServiceConfig(name="api", base_url=base_url)},
                    suites=StandardSuitesConfig(crud_collection_path="/api/v1/items"),
                )
            )
            .passed
        )
        # Licensing alternate JSON shapes pass and malformed responses fail.
        assert (
            STANDARD_SUITE_REGISTRY["licensing"]
            .runner(
                TargetConfig(
                    services={"api": ServiceConfig(name="api", base_url=base_url)},
                    suites=StandardSuitesConfig(licensing_flag_endpoint="/api/v1/flags-ff"),
                )
            )
            .passed
        )
        assert (
            STANDARD_SUITE_REGISTRY["licensing"]
            .runner(
                TargetConfig(
                    services={"api": ServiceConfig(name="api", base_url=base_url)},
                    suites=StandardSuitesConfig(licensing_flag_endpoint="/api/v1/flags-flat"),
                )
            )
            .passed
        )
        for path, is_tier in (
            ("/bad-status", True),
            ("/bad-json", True),
            ("/bad-obj", True),
            ("/bad-tier", True),
            ("/bad-flags", False),
        ):
            cfg = TargetConfig(
                services={"api": ServiceConfig(name="api", base_url=base_url)},
                suites=StandardSuitesConfig(
                    licensing_tier_endpoint=path if is_tier else "",
                    licensing_flag_endpoint="" if is_tier else path,
                ),
            )
            assert not STANDARD_SUITE_REGISTRY["licensing"].runner(cfg).passed
        assert (
            not STANDARD_SUITE_REGISTRY["css_bundle"]
            .runner(TargetConfig(services={"api": ServiceConfig(name="api", base_url=base_url)}))
            .passed
        )

    for suite_id, suites_cfg in (
        ("auth_tenancy", StandardSuitesConfig(auth_protected_path="/api/v1/protected")),
        ("crud_filters", StandardSuitesConfig(crud_collection_path="/api/v1/items")),
        ("licensing", StandardSuitesConfig(licensing_tier_endpoint="/api/v1/tier")),
        ("web_smoke", StandardSuitesConfig(web_paths=("/",))),
        ("css_bundle", StandardSuitesConfig(css_required_classes=("w-64",))),
    ):
        dead_cfg = TargetConfig(
            services={"api": ServiceConfig(name="api", base_url=dead_url, timeout_seconds=1.0)},
            suites=suites_cfg,
        )
        assert not STANDARD_SUITE_REGISTRY[suite_id].runner(dead_cfg).passed


def test_execute_pytest_standard_suite_behaviors(tmp_path: Path) -> None:
    """Verify KeyError, skip reasons, pass, and AssertionError behaviors."""
    with pytest.raises(KeyError, match="Unknown standard suite"):
        execute_pytest_standard_suite("missing_suite", TargetConfig())

    exempt_cfg = TargetConfig(
        suites=StandardSuitesConfig(
            profile="library",
            not_applicable={"coverage": "verified externally"},
        )
    )
    with pytest.raises(pytest.skip.Exception, match="not_applicable: verified externally"):
        execute_pytest_standard_suite("coverage", exempt_cfg)
    with pytest.raises(pytest.skip.Exception, match="not enabled for profile=library"):
        execute_pytest_standard_suite("static_site", exempt_cfg)

    repo_root = tmp_path / "repo"
    _write_valid_repo(repo_root)
    ok_cfg = TargetConfig(
        repo=RepoConfig(name="demo", root=repo_root, source_dirs=("src",)),
        suites=StandardSuitesConfig(profile="custom", enabled=("repo_hygiene",)),
    )
    execute_pytest_standard_suite("repo_hygiene", ok_cfg)

    bad_cfg = TargetConfig(
        repo=RepoConfig(name="demo", root=tmp_path / "missing_repo"),
        suites=StandardSuitesConfig(profile="custom", enabled=("repo_hygiene",)),
    )
    with pytest.raises(AssertionError, match="failed"):
        execute_pytest_standard_suite("repo_hygiene", bad_cfg)


def test_templates_and_profiles_validate_with_load_config() -> None:
    """Verify all 8 YAML templates load cleanly and Python templates are assert-free."""
    template_cfg = load_config(TEMPLATES_DIR / "ptf_config_template.yaml")
    assert template_cfg.suites.profile == "quart-service"

    profile_files = sorted((TEMPLATES_DIR / "profiles").glob("*.yaml"))
    assert {p.stem for p in profile_files} == set(PROFILES)
    for profile_file in profile_files:
        loaded = load_config(profile_file)
        assert loaded.suites.profile == profile_file.stem
        assert loaded.suites.enabled == PROFILES[profile_file.stem].required_suites

    for py_name in ("conftest_template.py", "test_standard_service_template.py"):
        py_path = TEMPLATES_DIR / py_name
        assert py_path.is_file()
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        assert not any(isinstance(node, ast.Assert) for node in ast.walk(tree))


def test_pyargs_drop_in_subprocess_run(tmp_path: Path) -> None:
    """Verify real pytest --pyargs discovery, pass, not_applicable skip, and profile skip."""
    repo_root = tmp_path / "repo"
    _write_valid_repo(repo_root, include_dockerfile=False)
    site_dir = tmp_path / "site"
    _write_valid_site(site_dir)
    lcov_file = tmp_path / "coverage.lcov"
    lcov_file.write_text(_VALID_LCOV, encoding="utf-8")

    cfg_path = tmp_path / "ptf.yaml"
    cfg_payload = {
        "env": "local",
        "repo": {"name": "demo", "root": str(repo_root), "source_dirs": ["src"]},
        "suites": {
            "profile": "custom",
            "enabled": [
                "repo_hygiene",
                "logging_conformance",
                "workflow_policies",
                "static_site",
                "coverage",
            ],
            "not_applicable": {"containers": "library ships no container image"},
            "static_site_dir": str(site_dir),
            "coverage_reports": [{"format": "lcov", "path": str(lcov_file), "min_pct": 90.0}],
        },
    }
    cfg_path.write_text(yaml.safe_dump(cfg_payload, sort_keys=False), encoding="utf-8")

    pkg_src = Path(__file__).resolve().parents[1] / "src"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(pkg_src)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:penguin_pytest",
            "-p",
            "penguin_pytest.core.plugin",
            "--pyargs",
            "penguin_pytest.standard_tests",
            "--ptf-config",
            str(cfg_path),
            "-v",
            "-rs",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=60,
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode == 0, output
    assert re.search(r"collected 16 items", output), output
    assert "5 passed" in output, output
    assert "11 skipped" in output, output
    assert "not_applicable: library ships no container image" in output, output
    assert "not enabled for profile=custom" in output, output
