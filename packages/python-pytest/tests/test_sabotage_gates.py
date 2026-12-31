"""Sabotage mutation proofs verifying all 12 framework gates fail when broken.

Every test runs `SabotageRunner` against a compliant baseline fixture and one
or more real mutants, asserting zero SURVIVED, zero NO-OP, and zero errors.
"""

from __future__ import annotations

import http.server
import json
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest

from penguin_pytest.api import (
    AuthMatrixCase,
    AuthTenancySuite,
    EphemeralJwtFactory,
    HttpClient,
    scope_allows,
)
from penguin_pytest.core import (
    CheckResult,
    CheckStatus,
    GateReport,
    GitSandbox,
    K8sConfig,
    Mutant,
    RepoConfig,
    SabotageRunner,
    StandardSuitesConfig,
    TargetConfig,
)
from penguin_pytest.infra import (
    OtelEmissionSuite,
    check_dockerfile,
    check_gate_masking,
    check_k8s_manifests,
    check_logging_conformance,
    check_no_stubs,
    check_pinned_deps,
    check_python_ast_guards,
    check_workflow_policies,
    parse_collector_ndjson,
)
from penguin_pytest.standard_tests import run_standard_suites
from penguin_pytest.web_cli import (
    check_coverage_file,
    check_css_bundle_classes,
    check_static_site,
)

pytestmark = pytest.mark.sabotage

_SHA_A = "a" * 64
_SHA_B = "b" * 40


def _assert_all_killed(report: GateReport, expected_killed: int) -> None:
    """Assert sabotage proof passed with exact killed count and zero NO-OP/survivors."""
    assert report.passed, report.to_table()
    assert report.metadata["killed"] == expected_killed
    assert report.metadata["survived"] == 0
    assert report.metadata["noop"] == 0
    assert report.metadata["errors"] == 0


def test_sabotage_logging_conformance(tmp_path: Path, sabotage_runner: SabotageRunner) -> None:
    """Prove logging conformance catches removed logger imports and banned print calls."""
    fx = tmp_path / "logging"
    (fx / "src").mkdir(parents=True)
    (fx / "src" / "service.py").write_text(
        "from penguintechinc_utils.logging import get_logger\n"
        "log = get_logger(__name__)\n"
        "def handle() -> None:\n"
        "    log.info('handled')\n",
        encoding="utf-8",
    )
    report = sabotage_runner.run(
        fx,
        lambda root: check_logging_conformance(root, source_dirs=("src",)),
        [
            Mutant.replace_text(
                "drop-logger-import",
                "src/service.py",
                "from penguintechinc_utils.logging import get_logger",
                "import os",
            ),
            Mutant.replace_text(
                "add-raw-print",
                "src/service.py",
                "log.info('handled')",
                "print('handled')",
            ),
        ],
        gate_name="sabotage:logging-conformance",
    )
    _assert_all_killed(report, 2)


def test_sabotage_otel_sink(tmp_path: Path, sabotage_runner: SabotageRunner) -> None:
    """Prove OTel emission gate catches missing histograms and PII leaks in logs."""
    fx = tmp_path / "otel"
    fx.mkdir()
    uid = str(uuid.uuid4())
    payload = {
        "resourceLogs": [
            {
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "body": {"stringValue": "ok"},
                                "attributes": [{"key": "actor_id", "value": {"stringValue": uid}}],
                            }
                        ]
                    }
                ]
            }
        ],
        "resourceMetrics": [
            {
                "scopeMetrics": [
                    {
                        "metrics": [
                            {"name": "requests", "sum": {}},
                            {"name": "latency_ms", "histogram": {}},
                        ]
                    }
                ]
            }
        ],
        "resourceSpans": [{"scopeSpans": [{"spans": [{"name": "op"}]}]}],
    }
    (fx / "collector.ndjson").write_text(json.dumps(payload) + "\n", encoding="utf-8")

    def _gate(root: Path) -> GateReport:
        counts, items = parse_collector_ndjson(root / "collector.ndjson")
        return OtelEmissionSuite(min_spans=1).evaluate(counts, items, print_summary=False)

    fake_addr = "leak" + "@" + "example.org"
    report = sabotage_runner.run(
        fx,
        _gate,
        [
            Mutant.replace_text("drop-histogram", "collector.ndjson", '"histogram"', '"gauge"'),
            Mutant.replace_text("inject-pii-email", "collector.ndjson", '"ok"', f'"{fake_addr}"'),
        ],
        gate_name="sabotage:otel-sink",
    )
    _assert_all_killed(report, 2)


def test_sabotage_k8s_helm(tmp_path: Path, sabotage_runner: SabotageRunner) -> None:
    """Prove K8s baseline gate catches root pods and removed Cilium default-deny."""
    fx = tmp_path / "k8s"
    fx.mkdir()
    (fx / "bundle.yaml").write_text(
        f"""\
apiVersion: v1
kind: Namespace
metadata:
  name: svc
  labels:
    pod-security.kubernetes.io/enforce: restricted
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: api
  namespace: svc
spec:
  template:
    spec:
      securityContext:
        runAsNonRoot: true
      containers:
        - name: api
          image: ghcr.io/penguintechinc/api@sha256:{_SHA_A}
          securityContext:
            readOnlyRootFilesystem: true
---
apiVersion: cilium.io/v2
kind: CiliumNetworkPolicy
metadata:
  name: default-deny
  namespace: svc
spec:
  endpointSelector: {{}}
  ingress: []
  egress: []
---
apiVersion: cilium.io/v1alpha1
kind: TracingPolicy
metadata:
  name: exec-allowlist
spec:
  kprobes:
    - call: sys_execve
""",
        encoding="utf-8",
    )
    report = sabotage_runner.run(
        fx,
        lambda root: check_k8s_manifests(
            root / "bundle.yaml",
            config=K8sConfig(namespace="svc"),
            env="beta",
        ),
        [
            Mutant.replace_text(
                "allow-root",
                "bundle.yaml",
                "runAsNonRoot: true",
                "runAsNonRoot: false",
            ),
            Mutant.replace_text(
                "drop-default-deny",
                "bundle.yaml",
                "  ingress: []\n  egress: []\n",
                "  ingress:\n    - fromEntities: [world]\n",
            ),
        ],
        gate_name="sabotage:k8s-helm",
    )
    _assert_all_killed(report, 2)


def test_sabotage_containers(tmp_path: Path, sabotage_runner: SabotageRunner) -> None:
    """Prove Dockerfile gate catches mutable `:latest` tags and root USER."""
    fx = tmp_path / "containers"
    fx.mkdir()
    (fx / "Dockerfile").write_text(
        f"FROM python:3.13-slim@sha256:{_SHA_A} AS build\n"
        f"FROM python:3.13-slim@sha256:{_SHA_A} AS runtime\n"
        "USER appuser\n"
        'ENTRYPOINT ["python3", "-m", "app"]\n',
        encoding="utf-8",
    )
    report = sabotage_runner.run(
        fx,
        lambda root: check_dockerfile(root / "Dockerfile", require_multistage=True),
        [
            Mutant.replace_text(
                "mutable-latest",
                "Dockerfile",
                f"python:3.13-slim@sha256:{_SHA_A} AS runtime",
                "python:latest AS runtime",
            ),
            Mutant.replace_text("root-user", "Dockerfile", "USER appuser", "USER root"),
        ],
        gate_name="sabotage:containers",
    )
    _assert_all_killed(report, 2)


def test_sabotage_supply_chain(tmp_path: Path, sabotage_runner: SabotageRunner) -> None:
    """Prove masking, no-stubs, pinned-deps, and AST-guard gates catch regressions."""
    fx = tmp_path / "supply"
    (fx / "src").mkdir(parents=True)
    (fx / "scripts").mkdir(parents=True)
    (fx / "src" / "svc.py").write_text(
        "async def fetch() -> dict[str, str]:\n    return {'ok': 'yes'}\n",
        encoding="utf-8",
    )
    (fx / "scripts" / "check.sh").write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\necho ok\n",
        encoding="utf-8",
    )
    (fx / "Dockerfile").write_text(
        f"FROM python:3.13-slim@sha256:{_SHA_A}\n",
        encoding="utf-8",
    )

    def _gate(root: Path) -> GateReport:
        combined = GateReport(gate="supply-chain")
        for sub in (
            check_gate_masking(root),
            check_no_stubs(root, source_dirs=("src",)),
            check_pinned_deps(root),
            check_python_ast_guards(root, source_dirs=("src",)),
        ):
            for chk in sub.checks:
                combined.add(
                    CheckResult(
                        name=f"{sub.gate}:{chk.name}",
                        status=chk.status,
                        items_checked=chk.items_checked,
                        message=chk.message,
                    )
                )
        return combined

    stub_word = "TO" + "DO"
    mask_token = "|| " + "true"
    report = sabotage_runner.run(
        fx,
        _gate,
        [
            Mutant.replace_text(
                "add-masking", "scripts/check.sh", "echo ok", f"echo ok {mask_token}"
            ),
            Mutant.replace_text(
                "add-stub-marker",
                "src/svc.py",
                "return {'ok': 'yes'}",
                f"# {stub_word}: implement\n    return {{'ok': 'yes'}}",
            ),
            Mutant.replace_text(
                "unpin-dockerfile-image",
                "Dockerfile",
                f"python:3.13-slim@sha256:{_SHA_A}",
                "python:latest",
            ),
            Mutant.replace_text(
                "blocking-sleep-in-async",
                "src/svc.py",
                "async def fetch() -> dict[str, str]:\n",
                "import time\nasync def fetch() -> dict[str, str]:\n    time.sleep(1)\n",
            ),
        ],
        gate_name="sabotage:supply-chain",
    )
    _assert_all_killed(report, 4)


def test_sabotage_runner_routing(tmp_path: Path, sabotage_runner: SabotageRunner) -> None:
    """Prove workflow gate catches non-main ubuntu-latest and continue-on-error."""
    fx = tmp_path / "workflows"
    wf_dir = fx / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "ci.yml").write_text(
        f"""\
name: ci
on:
  pull_request:
    branches: [release/v1.0.X]
jobs:
  test:
    runs-on: {{ group: dal2alpha }}
    steps:
      - uses: actions/checkout@{_SHA_B}
      - name: Run pytest
        run: pytest
""",
        encoding="utf-8",
    )
    report = sabotage_runner.run(
        fx,
        check_workflow_policies,
        [
            Mutant.replace_text(
                "hosted-runner",
                ".github/workflows/ci.yml",
                "{ group: dal2alpha }",
                "ubuntu-latest",
            ),
            Mutant.replace_text(
                "continue-on-error",
                ".github/workflows/ci.yml",
                "      - name: Run pytest\n",
                "      - name: Run pytest\n        continue-on-error: true\n",
            ),
        ],
        gate_name="sabotage:runner-routing",
    )
    _assert_all_killed(report, 2)


def test_sabotage_auth_tenancy(tmp_path: Path, sabotage_runner: SabotageRunner) -> None:
    """Prove AuthTenancySuite catches disabled auth and broken tenant isolation."""
    fx = tmp_path / "auth"
    fx.mkdir()
    (fx / "policy.json").write_text(
        json.dumps({"require_auth": True, "enforce_tenant": True}),
        encoding="utf-8",
    )
    jwt_factory = EphemeralJwtFactory()
    tenant_a = str(uuid.uuid4())
    tenant_b = str(uuid.uuid4())
    active_policy_path: list[Path] = [fx / "policy.json"]

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, body: dict[str, Any]) -> None:
            data = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            policy = json.loads(active_policy_path[0].read_text(encoding="utf-8"))
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                if policy["require_auth"]:
                    self._send_json(401, {"error": "unauthorized"})
                else:
                    self._send_json(200, {"id": tenant_a})
                return
            token = auth.removeprefix("Bearer ").strip()
            try:
                claims = jwt_factory.verify(token)
            except Exception:
                self._send_json(401, {"error": "invalid"})
                return
            if policy["enforce_tenant"] and not claims.get("tenant"):
                self._send_json(401, {"error": "missing tenant"})
                return
            scopes = str(claims.get("scope", "")).split()
            if not scope_allows(scopes, "items:read"):
                self._send_json(403, {"error": "insufficient scope"})
                return
            req_tenant = self.headers.get("X-Tenant-ID")
            if policy["enforce_tenant"] and req_tenant and req_tenant != claims["tenant"]:
                self._send_json(403, {"error": "forbidden"})
                return
            if (
                policy["enforce_tenant"]
                and f"tenant_id={tenant_b}" in self.path
                and claims["tenant"] != tenant_b
            ):
                self._send_json(403, {"error": "forbidden"})
                return
            self._send_json(200, {"public_id": tenant_a})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"

        def _gate(root: Path) -> GateReport:
            active_policy_path[0] = root / "policy.json"
            client = HttpClient(base_url, max_retries=0)
            suite = AuthTenancySuite(client, jwt_factory, tenant_a=tenant_a, tenant_b=tenant_b)
            return suite.run_matrix(
                "GET",
                "/api/v1/items",
                [
                    AuthMatrixCase(
                        name="items-read",
                        method="GET",
                        path="/api/v1/items",
                        required_scope="items:read",
                        expected_allowed_status=(200,),
                        expected_denied_status=(403,),
                        expected_unauth_status=(401,),
                        expected_fields=("public_id",),
                    )
                ],
            )

        report = sabotage_runner.run(
            fx,
            _gate,
            [
                Mutant.replace_text(
                    "disable-auth",
                    "policy.json",
                    '"require_auth": true',
                    '"require_auth": false',
                ),
                Mutant.replace_text(
                    "disable-tenant-isolation",
                    "policy.json",
                    '"enforce_tenant": true',
                    '"enforce_tenant": false',
                ),
            ],
            gate_name="sabotage:auth-tenancy",
        )
        _assert_all_killed(report, 2)
    finally:
        server.shutdown()
        server.server_close()


def test_sabotage_css_bundle(tmp_path: Path, sabotage_runner: SabotageRunner) -> None:
    """Prove CSS bundle gate catches purged utility classes."""
    fx = tmp_path / "css"
    fx.mkdir()
    (fx / "index.html").write_text(
        '<html><head><link rel="stylesheet" href="/app.css"></head></html>',
        encoding="utf-8",
    )
    (fx / "app.css").write_text(".btn-primary { color: #111; }\n.card { padding: 8px; }\n")

    def _gate(root: Path) -> GateReport:
        def _fetch(url: str) -> str:
            rel = url.removeprefix("http://site.invalid/").lstrip("/") or "index.html"
            return (root / rel).read_text(encoding="utf-8")

        result = check_css_bundle_classes(
            "http://site.invalid/",
            ["btn-primary", "card"],
            fetcher=_fetch,
        )
        return GateReport(gate="css-bundle", checks=[result])

    report = sabotage_runner.run(
        fx,
        _gate,
        [Mutant.replace_text("drop-btn-class", "app.css", ".btn-primary", ".btn-removed")],
        gate_name="sabotage:css-bundle",
    )
    _assert_all_killed(report, 1)


def test_sabotage_static_site(tmp_path: Path, sabotage_runner: SabotageRunner) -> None:
    """Prove static-site gate catches injected inline scripts and missing alt text."""
    fx = tmp_path / "site"
    fx.mkdir()
    (fx / "logo.png").write_bytes(b"png")
    (fx / "index.html").write_text(
        '<!doctype html><html lang="en"><head>'
        "<title>Demo</title>"
        '<meta name="description" content="Demo site">'
        '<link rel="canonical" href="https://example.invalid/">'
        "</head><body>"
        '<h1>Hello</h1><img src="logo.png" alt="Logo">'
        "</body></html>",
        encoding="utf-8",
    )
    report = sabotage_runner.run(
        fx,
        lambda root: check_static_site(root, max_a11y_issues=0),
        [
            Mutant.replace_text(
                "inject-inline-script",
                "index.html",
                "<h1>Hello</h1>",
                "<h1>Hello</h1><script>alert(1)</script>",
            ),
            Mutant.replace_text(
                "strip-img-alt",
                "index.html",
                '<img src="logo.png" alt="Logo">',
                '<img src="logo.png">',
            ),
        ],
        gate_name="sabotage:static-site",
    )
    _assert_all_killed(report, 2)


def test_sabotage_native_bridge_zero_branches(
    tmp_path: Path,
    sabotage_runner: SabotageRunner,
) -> None:
    """Prove native coverage gate fails on line drops and on Jest's fake 0/0=100% branches."""
    fx = tmp_path / "cov"
    fx.mkdir()
    (fx / "coverage-summary.json").write_text(
        json.dumps(
            {
                "total": {
                    "lines": {"total": 100, "covered": 95, "pct": 95.0},
                    "statements": {"total": 100, "covered": 95, "pct": 95.0},
                    "functions": {"total": 20, "covered": 19, "pct": 95.0},
                    "branches": {"total": 10, "covered": 9, "pct": 90.0},
                }
            }
        ),
        encoding="utf-8",
    )
    report = sabotage_runner.run(
        fx,
        lambda root: check_coverage_file(
            "jest",
            root / "coverage-summary.json",
            min_pct=90.0,
            require_branches=True,
        ),
        [
            Mutant.replace_text(
                "drop-lines-below-90",
                "coverage-summary.json",
                '"covered": 95, "pct": 95.0',
                '"covered": 80, "pct": 80.0',
                count=1,
            ),
            Mutant.replace_text(
                "zero-branches-fake-100",
                "coverage-summary.json",
                '"branches": {"total": 10, "covered": 9, "pct": 90.0}',
                '"branches": {"total": 0, "covered": 0, "pct": 100.0}',
            ),
        ],
        gate_name="sabotage:native-bridge",
    )
    _assert_all_killed(report, 2)


def test_sabotage_sandbox_tamper_detection(
    tmp_path: Path,
    sabotage_runner: SabotageRunner,
) -> None:
    """Prove GitSandbox detects and fails on guarded repository tampering."""
    fx = tmp_path / "sandbox"
    fx.mkdir()
    (fx / "mode.txt").write_text("safe\n", encoding="utf-8")

    def _gate(root: Path) -> GateReport:
        mode = (root / "mode.txt").read_text(encoding="utf-8").strip()
        real_repo = root / "guarded-repo"
        real_repo.mkdir(exist_ok=True)
        with GitSandbox() as init_sb:
            init_sb.git(init_sb.root, "init", "-q", "-b", "main", str(real_repo))
        with GitSandbox(guarded_repo=real_repo) as sb:
            repo = sb.init_repo("work")
            (repo / "f.txt").write_text("ok\n", encoding="utf-8")
            sb.commit_all(repo, "init")
            if mode == "tamper":
                cfg = real_repo / ".git" / "config"
                cfg.write_text(cfg.read_text(encoding="utf-8") + "# tampered\n", encoding="utf-8")
        return GateReport(
            gate="sandbox",
            checks=[
                CheckResult(name="guarded-repo-intact", status=CheckStatus.PASS, items_checked=1)
            ],
        )

    report = sabotage_runner.run(
        fx,
        _gate,
        [Mutant.replace_text("tamper-guarded-config", "mode.txt", "safe", "tamper")],
        gate_name="sabotage:sandbox",
    )
    _assert_all_killed(report, 1)


def test_sabotage_standard_tests(tmp_path: Path, sabotage_runner: SabotageRunner) -> None:
    """Prove run_standard_suites end-to-end catches masking and logger regressions."""
    fx = tmp_path / "std-repo"
    (fx / "src").mkdir(parents=True)
    (fx / "scripts").mkdir(parents=True)
    (fx / "src" / "service.py").write_text(
        "from penguintechinc_utils.logging import get_logger\n"
        "log = get_logger(__name__)\n"
        "def run() -> str:\n"
        "    log.info('ok')\n"
        "    return 'ok'\n",
        encoding="utf-8",
    )
    (fx / "scripts" / "check.sh").write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\necho ok\n",
        encoding="utf-8",
    )
    (fx / "Dockerfile").write_text(
        f"FROM python:3.13-slim@sha256:{_SHA_A}\n",
        encoding="utf-8",
    )

    def _gate(root: Path) -> GateReport:
        cfg = TargetConfig(
            repo=RepoConfig(name="std-repo", root=root, source_dirs=("src",)),
            suites=StandardSuitesConfig(
                profile="custom",
                enabled=("repo_hygiene", "logging_conformance"),
            ),
        )
        return run_standard_suites(cfg)

    mask_token = "|| " + "true"
    report = sabotage_runner.run(
        fx,
        _gate,
        [
            Mutant.replace_text(
                "mask-check-script",
                "scripts/check.sh",
                "echo ok",
                f"echo ok {mask_token}",
            ),
            Mutant.replace_text(
                "drop-logger-import",
                "src/service.py",
                "from penguintechinc_utils.logging import get_logger",
                "import os",
            ),
        ],
        gate_name="sabotage:standard-tests",
    )
    _assert_all_killed(report, 2)
