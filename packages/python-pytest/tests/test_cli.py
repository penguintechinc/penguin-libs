"""Offline unit tests for the `ptf` CLI and top-level package exports."""

from __future__ import annotations

import io
import json
import uuid
from pathlib import Path

import pytest

import penguin_pytest as ptf
from penguin_pytest.cli import REGISTERED_SUITES, main

_SHA_A = "a" * 64


def _write_valid_repo(root: Path, *, with_dockerfile: bool = True) -> Path:
    """Create a minimal repository fixture that passes every static `ptf check-repo` gate."""
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "app.py").write_text(
        "from penguintechinc_utils.logging import get_logger\n"
        "log = get_logger(__name__)\n"
        "def run() -> int:\n"
        "    log.info('ok')\n"
        "    return 1\n",
        encoding="utf-8",
    )
    wf_dir = root / ".github" / "workflows"
    wf_dir.mkdir(parents=True, exist_ok=True)
    (wf_dir / "ci.yml").write_text(
        "name: ci\n"
        "on:\n"
        "  pull_request:\n"
        "    branches: [release/v1.0.X]\n"
        "jobs:\n"
        "  test:\n"
        "    runs-on: { group: dal2alpha }\n"
        "    steps:\n"
        f"      - uses: actions/checkout@{'b' * 40}\n"
        "      - run: pytest\n",
        encoding="utf-8",
    )
    if with_dockerfile:
        (root / "Dockerfile").write_text(
            f"FROM python:3.13-slim@sha256:{_SHA_A} AS base\n"
            "USER appuser\n"
            'ENTRYPOINT ["python3", "-m", "app"]\n',
            encoding="utf-8",
        )
    return root


def _valid_otel_ndjson(path: Path) -> Path:
    """Write a compliant OTLP/JSON NDJSON file with log, metric, histogram, and span."""
    uid = str(uuid.uuid4())
    payload = {
        "resourceLogs": [
            {
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "body": {"stringValue": "started"},
                                "attributes": [{"key": "user_id", "value": {"stringValue": uid}}],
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
                            {"name": "req_total", "sum": {}},
                            {"name": "req_latency_ms", "histogram": {}},
                        ]
                    }
                ]
            }
        ],
        "resourceSpans": [{"scopeSpans": [{"spans": [{"name": "GET /healthz"}]}]}],
    }
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    return path


def _valid_k8s_manifest(path: Path) -> Path:
    """Write a minimal compliant Kubernetes manifest bundle."""
    path.write_text(
        f"""\
apiVersion: v1
kind: Namespace
metadata:
  name: demo
  labels:
    pod-security.kubernetes.io/enforce: restricted
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: api
  namespace: demo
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
  namespace: demo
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
    return path


def _valid_site(site_dir: Path) -> Path:
    """Write a minimal accessible static HTML site directory."""
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "logo.png").write_bytes(b"png")
    (site_dir / "index.html").write_text(
        '<!doctype html><html lang="en"><head>'
        "<title>Demo Site</title>"
        '<meta name="description" content="Demo description">'
        '<link rel="canonical" href="https://example.invalid/">'
        "</head><body>"
        '<h1>Demo</h1><img src="logo.png" alt="Demo logo">'
        "</body></html>",
        encoding="utf-8",
    )
    return site_dir


def test_top_level_package_exports() -> None:
    """Verify top-level exports preserve legacy fixtures and subpackages."""
    assert ptf.__version__ == "0.1.0"
    assert ptf.api.HttpResponse.__module__ != ptf.web_cli.HttpResponse.__module__
    expected = {
        "api",
        "core",
        "infra",
        "mocks",
        "standard_tests",
        "web_cli",
        "asgi_http_scope",
        "asgi_ok_app",
        "asgi_send_collector",
        "grpc_handler_call_details",
        "mock_grpc_module",
        "dal_db",
        "sqlite_engine",
        "users_posts_engine",
        "flask_app",
        "flask_client",
    }
    assert expected <= set(ptf.__all__)
    assert len(ptf.__all__) == len(set(ptf.__all__))
    for name in ptf.__all__:
        assert hasattr(ptf, name)
    missing_name = "_nonexistent_ptf_attr_"
    with pytest.raises(AttributeError):
        _ = getattr(ptf, missing_name)


def test_cli_list_suites_table_and_json() -> None:
    """Verify `ptf list-suites` prints all 33 modules in both table and JSON formats."""
    buf = io.StringIO()
    assert main(["list-suites"], stream=buf) == 0
    out = buf.getvalue()
    assert f"suites={len(REGISTERED_SUITES)}" in out
    assert "otel_sink" in out
    assert "profiles" in out
    assert "http_server" in out
    assert "registry" in out

    jbuf = io.StringIO()
    assert main(["list-suites", "--json"], stream=jbuf) == 0
    parsed = json.loads(jbuf.getvalue())
    assert parsed["count"] == len(REGISTERED_SUITES) == 33


def test_cli_list_profiles_table_and_json() -> None:
    """Verify `ptf list-profiles` emits all 7 profiles in table and JSON formats."""
    buf = io.StringIO()
    assert main(["list-profiles"], stream=buf) == 0
    out = buf.getvalue()
    assert "quart-service" in out
    assert "rust-daemon" in out
    assert "profiles=7" in out

    jbuf = io.StringIO()
    assert main(["list-profiles", "--json"], stream=jbuf) == 0
    parsed = json.loads(jbuf.getvalue())
    assert parsed["count"] == 7
    names = {item["name"] for item in parsed["profiles"]}
    assert "static-site" in names
    assert "admin-ops" in names


def test_cli_init_stdout_write_overwrite_force_and_errors(tmp_path: Path) -> None:
    """Verify `ptf init` renders valid YAML, guards overwrites, and rejects bad profiles."""
    from penguin_pytest.core.config import load_config

    sbuf = io.StringIO()
    assert (
        main(
            ["init", "--profile", "library", "--repo-name", "demo-lib", "--output", "-"],
            stream=sbuf,
        )
        == 0
    )
    stdout_path = tmp_path / "stdout.yaml"
    stdout_path.write_text(sbuf.getvalue(), encoding="utf-8")
    loaded = load_config(stdout_path, environ={})
    assert loaded.repo.name == "demo-lib"
    assert loaded.suites.profile == "library"

    out_path = tmp_path / "nested" / "ptf.yaml"
    wbuf = io.StringIO()
    assert (
        main(
            ["init", "--profile", "static-site", "--repo-name", "site", "--output", str(out_path)],
            stream=wbuf,
        )
        == 0
    )
    assert out_path.is_file()
    assert "wrote" in wbuf.getvalue()

    refuse_buf = io.StringIO()
    assert main(["init", "--profile", "library", "--output", str(out_path)], stream=refuse_buf) == 1
    assert "--force" in refuse_buf.getvalue()

    force_buf = io.StringIO()
    assert (
        main(
            ["init", "--profile", "library", "--output", str(out_path), "--force"],
            stream=force_buf,
        )
        == 0
    )
    assert load_config(out_path, environ={}).suites.profile == "library"

    bad_buf = io.StringIO()
    assert main(["init", "--profile", "no-such-profile", "--output", "-"], stream=bad_buf) == 1
    assert "Unknown profile" in bad_buf.getvalue()

    bad_dir_buf = io.StringIO()
    assert (
        main(["init", "--profile", "library", "--output", str(tmp_path)], stream=bad_dir_buf) == 1
    )


def test_cli_run_table_json_junit_overrides_and_errors(tmp_path: Path) -> None:
    """Verify `ptf run` executes active suites, writes JUnit XML, and fails loudly on errors."""
    repo = _write_valid_repo(tmp_path / "run-repo", with_dockerfile=True)
    cfg_path = tmp_path / "ptf.yaml"
    cfg_path.write_text(
        f"""
repo:
  name: run-repo
  root: {repo}
  source_dirs: [src]
suites:
  profile: custom
  enabled: [repo_hygiene, logging_conformance]
""",
        encoding="utf-8",
    )
    junit_path = tmp_path / "reports" / "junit.xml"
    tbuf = io.StringIO()
    rc = main(["run", "--config", str(cfg_path), "--junit-xml", str(junit_path)], stream=tbuf)
    assert rc == 0, tbuf.getvalue()
    assert "result=PASS" in tbuf.getvalue()
    assert junit_path.is_file()
    xml_text = junit_path.read_text(encoding="utf-8")
    assert "<testsuite" in xml_text
    assert "repo_hygiene" in xml_text

    jbuf = io.StringIO()
    assert (
        main(
            ["run", "--config", str(cfg_path), "--suite", "logging_conformance", "--json"],
            stream=jbuf,
        )
        == 0
    )
    parsed = json.loads(jbuf.getvalue())
    assert parsed["passed"] is True
    assert parsed["metadata"]["active_suites"] == ["logging_conformance"]

    ebuf = io.StringIO()
    err_junit = tmp_path / "err.xml"
    assert (
        main(
            ["run", "--config", str(tmp_path / "missing.yaml"), "--junit-xml", str(err_junit)],
            stream=ebuf,
        )
        == 1
    )
    assert err_junit.is_file()


def test_cli_check_repo_valid_no_dockerfile_and_errors(tmp_path: Path) -> None:
    """Verify `ptf check-repo` handles compliant repos, optional Dockerfiles, and errors."""
    full_repo = _write_valid_repo(tmp_path / "full-repo", with_dockerfile=True)
    buf = io.StringIO()
    rc = main(["check-repo", str(full_repo), "--json", "--source-dir", "src"], stream=buf)
    payload = json.loads(buf.getvalue())
    assert rc == 0, buf.getvalue()
    assert payload["passed"] is True
    assert payload["metadata"]["dockerfiles_found"] == 1

    no_df_repo = _write_valid_repo(tmp_path / "lib-repo", with_dockerfile=False)
    tbuf = io.StringIO()
    assert main(["check-repo", str(no_df_repo), "--source-dir", "src"], stream=tbuf) == 0
    assert "not applicable: dockerfiles" in tbuf.getvalue()

    req_buf = io.StringIO()
    assert (
        main(
            ["check-repo", str(no_df_repo), "--require-dockerfiles", "--source-dir", "src"],
            stream=req_buf,
        )
        == 1
    )

    missing_buf = io.StringIO()
    assert main(["check-repo", str(tmp_path / "missing"), "--json"], stream=missing_buf) == 1
    assert json.loads(missing_buf.getvalue())["passed"] is False

    bad_cov_buf = io.StringIO()
    assert main(["check-repo", str(full_repo), "--min-coverage", "120"], stream=bad_cov_buf) == 1


def test_cli_check_otel_k8s_site_and_coverage(tmp_path: Path) -> None:
    """Verify `ptf check-otel`, `check-k8s`, `check-site`, and `check-coverage`."""
    ndjson = _valid_otel_ndjson(tmp_path / "otel.ndjson")
    obuf = io.StringIO()
    assert main(["check-otel", str(ndjson), "--min-spans", "1", "--json"], stream=obuf) == 0
    assert json.loads(obuf.getvalue())["passed"] is True

    omiss = io.StringIO()
    assert main(["check-otel", str(tmp_path / "nope.ndjson")], stream=omiss) == 1

    manifest = _valid_k8s_manifest(tmp_path / "k8s.yaml")
    kbuf = io.StringIO()
    assert main(["check-k8s", str(manifest), "--namespace", "demo", "--json"], stream=kbuf) == 0
    assert json.loads(kbuf.getvalue())["passed"] is True

    kmiss = io.StringIO()
    assert main(["check-k8s", str(tmp_path / "missing.yaml")], stream=kmiss) == 1

    site = _valid_site(tmp_path / "site")
    sbuf = io.StringIO()
    assert main(["check-site", str(site), "--max-a11y-issues", "0", "--json"], stream=sbuf) == 0
    assert json.loads(sbuf.getvalue())["passed"] is True

    smiss = io.StringIO()
    assert main(["check-site", str(tmp_path / "missing-site")], stream=smiss) == 1

    jest_cov = tmp_path / "coverage-summary.json"
    jest_cov.write_text(
        json.dumps(
            {
                "total": {
                    "lines": {"total": 100, "covered": 95, "pct": 95.0},
                    "statements": {"total": 100, "covered": 95, "pct": 95.0},
                    "functions": {"total": 20, "covered": 19, "pct": 95.0},
                    "branches": {"total": 0, "covered": 0, "pct": 100.0},
                }
            }
        ),
        encoding="utf-8",
    )
    cfail = io.StringIO()
    assert main(["check-coverage", "jest", str(jest_cov)], stream=cfail) == 1

    cok = io.StringIO()
    assert (
        main(
            ["check-coverage", "jest", str(jest_cov), "--allow-missing-branches", "--json"],
            stream=cok,
        )
        == 0
    )
    assert json.loads(cok.getvalue())["passed"] is True

    cmiss = io.StringIO()
    assert main(["check-coverage", "lcov", str(tmp_path / "missing.info")], stream=cmiss) == 1


def test_cli_unknown_subcommand_exits_two() -> None:
    """Verify invalid subcommands fail loudly via argparse exit code 2."""
    with pytest.raises(SystemExit) as exc_info:
        main(["does-not-exist"])
    assert exc_info.value.code == 2


def test_cli_module_entrypoint_executes_main() -> None:
    """Verify `python3 -m penguin_pytest.cli list-suites` prints output and exits 0."""
    import os
    import sys

    from penguin_pytest.core.subprocess_runner import SubprocessRunner

    src_dir = Path(__file__).resolve().parents[1] / "src"
    runner = SubprocessRunner(base_env={**os.environ, "PYTHONPATH": str(src_dir)})
    result = runner.run(
        [sys.executable, "-m", "penguin_pytest.cli", "list-suites"],
        check=True,
    )
    assert f"suites={len(REGISTERED_SUITES)}" in result.stdout
    assert "otel_sink" in result.stdout
