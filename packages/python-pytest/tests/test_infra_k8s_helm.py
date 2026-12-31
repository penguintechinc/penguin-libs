"""Offline self-tests for penguin_pytest.infra.k8s_helm."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from penguin_pytest.core import CommandResult, K8sConfig, SubprocessRunner
from penguin_pytest.infra import (
    FakeKubectl,
    IsolationNegativeSpec,
    check_k8s_manifests,
    check_kyverno_results,
    render_helm_chart,
)

_SHA_A = "a" * 64
_COMPLIANT_MANIFEST = """\
apiVersion: v1
kind: Namespace
metadata:
  name: acme
  labels:
    pod-security.kubernetes.io/enforce: restricted
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: api
  namespace: acme
spec:
  template:
    spec:
      securityContext:
        runAsNonRoot: true
      containers:
        - name: api
          image: ghcr.io/penguintechinc/api@sha256:__SHA__
          securityContext:
            readOnlyRootFilesystem: true
          ports:
            - containerPort: 8000
---
apiVersion: batch/v1
kind: CronJob
metadata:
  name: sweep
  namespace: acme
spec:
  jobTemplate:
    spec:
      template:
        spec:
          initContainers:
            - name: init
              securityContext:
                runAsNonRoot: true
                readOnlyRootFilesystem: true
          containers:
            - name: sweep
              securityContext:
                runAsNonRoot: true
                readOnlyRootFilesystem: true
---
apiVersion: v1
kind: Service
metadata:
  name: api
  namespace: acme
spec:
  type: ClusterIP
  ports:
    - port: 8000
---
apiVersion: cilium.io/v2
kind: CiliumNetworkPolicy
metadata:
  name: default-deny
  namespace: acme
spec:
  endpointSelector: {}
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
"""


def test_check_k8s_manifests_passes_compliant_bundle(tmp_path: Path) -> None:
    """Compliant multi-doc YAML bundle passes all baseline checks."""
    manifest = tmp_path / "all.yaml"
    manifest.write_text(_COMPLIANT_MANIFEST.replace("__SHA__", _SHA_A), encoding="utf-8")
    cfg = K8sConfig(namespace="acme")
    report = check_k8s_manifests(manifest, config=cfg, env="beta")
    assert report.passed, report.to_table()
    assert report.total_items_checked > 0


def test_check_k8s_manifests_catches_all_violations(tmp_path: Path) -> None:
    """Env-suffixed namespaces, root pods, bare NetworkPolicy, missing Tetragon, NodePort fail."""
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        """\
apiVersion: v1
kind: Namespace
metadata:
  name: acme-beta
---
apiVersion: v1
kind: Pod
metadata:
  name: web
  namespace: acme-prod
spec:
  hostNetwork: true
  containers:
    - name: web
      ports:
        - containerPort: 80
          hostPort: 8080
      securityContext:
        runAsNonRoot: false
        readOnlyRootFilesystem: false
---
apiVersion: v1
kind: Service
metadata:
  name: web
spec:
  type: NodePort
  externalIPs: ["203.0.113.10"]
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: bare-np
  namespace: acme
---
apiVersion: cilium.io/v1alpha1
kind: TracingPolicy
metadata:
  name: empty-tp
spec: {}
""",
        encoding="utf-8",
    )
    report = check_k8s_manifests(bad, config=K8sConfig(namespace="acme"), env="prod")
    assert not report.passed
    failed = {c.name for c in report.failed_checks}
    assert {
        "k8s-namespace",
        "k8s-psa-restricted",
        "k8s-security-context",
        "k8s-cilium-default-deny",
        "k8s-tetragon-tracing-policy",
        "k8s-external-exposure",
    }.issubset(failed)

    alpha_report = check_k8s_manifests(bad, config=K8sConfig(namespace="acme"), env="alpha")
    exposure = next(c for c in alpha_report.checks if c.name == "k8s-external-exposure")
    assert exposure.passed


def test_check_k8s_manifests_edge_cases(tmp_path: Path) -> None:
    """Missing paths, empty YAML, bad YAML, unrendered charts, and missing Namespace fail loud."""
    assert not check_k8s_manifests(tmp_path / "missing.yaml").passed

    empty = tmp_path / "empty.yaml"
    empty.write_text("---\n", encoding="utf-8")
    assert not check_k8s_manifests(empty).passed

    broken = tmp_path / "broken.yaml"
    broken.write_text("kind: Pod\n  bad: [indent\n", encoding="utf-8")
    assert not check_k8s_manifests(broken).passed

    scalar = tmp_path / "scalar.yaml"
    scalar.write_text("- just-a-list\n", encoding="utf-8")
    assert not check_k8s_manifests(scalar).passed

    chart_dir = tmp_path / "chart"
    (chart_dir / "templates").mkdir(parents=True)
    (chart_dir / "Chart.yaml").write_text("apiVersion: v2\nname: demo\n", encoding="utf-8")
    chart_report = check_k8s_manifests(chart_dir)
    assert not chart_report.passed
    assert "render_helm_chart" in chart_report.checks[0].message

    ns_missing = tmp_path / "no-ns.yaml"
    ns_missing.write_text(
        "apiVersion: cilium.io/v2\nkind: CiliumNetworkPolicy\nmetadata:\n  name: p\n"
        "spec:\n  specs:\n    - ingress: []\n",
        encoding="utf-8",
    )
    rep = check_k8s_manifests(ns_missing, config=K8sConfig(namespace=""))
    assert not rep.passed
    failed = {c.name for c in rep.failed_checks}
    assert "k8s-psa-restricted" in failed
    assert "k8s-tetragon-tracing-policy" in failed
    assert "k8s-cilium-default-deny" not in failed


def test_render_helm_chart_via_fake_helm(tmp_path: Path) -> None:
    """render_helm_chart passes flags through SubprocessRunner cleanly."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    helm_script = fake_bin / "helm"
    helm_script.write_text(
        f"#!{sys.executable}\nimport sys\nprint(' '.join(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    helm_script.chmod(0o755)
    helm_env: dict[str, str] = {"PATH": str(fake_bin)}
    for lib_var in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
        if lib_var in os.environ:
            helm_env[lib_var] = os.environ[lib_var]
    runner = SubprocessRunner(base_env=helm_env)
    out = render_helm_chart(
        tmp_path / "chart",
        values_files=[tmp_path / "beta.yaml"],
        namespace="acme",
        release_name="api",
        runner=runner,
    )
    assert "template api" in out
    assert "--namespace acme" in out
    assert "-f" in out


def test_fake_kubectl_crud_fault_injection_and_argv_audit(tmp_path: Path) -> None:
    """FakeKubectl supports get/create/patch, race/conflict injection, scripts, and leak check."""
    state_dir = tmp_path / "kube-state"
    fk = FakeKubectl(
        state_dir=state_dir,
        race_create={"app-secret": {"token": "raced-value"}},
        conflict_once={"app-secret": {"token": "concurrent-value"}},
    )
    with pytest.raises(AssertionError, match="0 calls"):
        fk.assert_no_secret_in_argv(["super-secret"])

    assert fk.run(["-n", "acme", "get", "secret", "missing"]).returncode == 1
    assert fk.run([]).returncode == 2
    assert fk.run(["delete", "pod", "x"]).returncode == 2

    create_file = tmp_path / "create.json"
    create_file.write_text(
        json.dumps(
            {
                "metadata": {
                    "name": "app-secret",
                    "annotations": {"helm.sh/resource-policy": "keep"},
                },
                "data": {"token": "aW5pdA=="},
            }
        ),
        encoding="utf-8",
    )
    # First create triggers race_create -> AlreadyExists
    res_race = fk.run(["create", "-f", str(create_file)])
    assert res_race.returncode == 1
    assert "AlreadyExists" in res_race.stderr

    # Second create succeeds once removed
    fk.put_secret("fresh", {"k": "v"}, annotations={"helm.sh/resource-policy": "keep"})
    get_res = fk.run(["get", "secret", "fresh", "-o", "go-template=..."])
    assert get_res.returncode == 0
    assert "RV 1" in get_res.stdout
    assert "ANN keep" in get_res.stdout

    patch_file = tmp_path / "patch.json"
    patch_file.write_text(
        json.dumps({"metadata": {"resourceVersion": 1}, "data": {"token": "bmV3"}}),
        encoding="utf-8",
    )
    res_conflict = fk.run(["patch", "secret", "app-secret", "--patch-file", str(patch_file)])
    assert res_conflict.returncode == 1
    assert "Conflict" in res_conflict.stderr

    patch_ok = tmp_path / "patch_ok.json"
    patch_ok.write_text(
        json.dumps({"metadata": {"resourceVersion": 2}, "data": {"token": "bmV3"}}),
        encoding="utf-8",
    )
    assert fk.run(["patch", "secret", "app-secret", "--patch-file", str(patch_ok)]).returncode == 0
    stored = fk.get_secret("app-secret")
    assert stored is not None and stored["rv"] == 3

    fk.script_response("version", CommandResult(("kubectl", "version"), 0, "ok\n", "", 0.0))
    assert fk.run(["version"]).stdout == "ok\n"

    assert fk.assert_no_secret_in_argv(["super-secret-value"]) > 0
    fk.run(["get", "secret", "super-secret-value"])
    with pytest.raises(AssertionError, match="leaked"):
        fk.assert_no_secret_in_argv(["super-secret-value"])
    assert (state_dir / "_calls.log").is_file()


def test_fake_kubectl_in_memory_create_and_missing_patch(tmp_path: Path) -> None:
    """In-memory FakeKubectl handles create success and patch NotFound cleanly."""
    fk = FakeKubectl()
    create_file = tmp_path / "sec.json"
    create_file.write_text(
        json.dumps({"metadata": {"name": "s1"}, "data": {"a": "YQ=="}}),
        encoding="utf-8",
    )
    assert fk.run(["create", "-f", str(create_file)]).ok
    assert fk.get_secret("s1") is not None
    patch_file = tmp_path / "p.json"
    patch_file.write_text(json.dumps({"data": {}}), encoding="utf-8")
    assert fk.run(["patch", "secret", "nope", "--patch-file", str(patch_file)]).returncode == 1


def test_check_kyverno_results_and_exemption_reasons() -> None:
    """Kyverno parser validates declared/passed counts and Excluded/Evaluated reasons."""
    sample = """\
│ 1 │ readonly-root-filesystem │ rule │ pod/good-stateful-labeled-writable-root │ Pass │ Excluded │
│ 2 │ readonly-root-filesystem │ rule │ pod/bad-stateful-label-wrong-value │ Pass │ Evaluated │
Test Summary: 2 tests passed and 0 tests failed
"""
    ok_report = check_kyverno_results(
        sample,
        min_declared=2,
        declared=2,
        expected_reasons={
            "good-stateful-labeled-writable-root": "Excluded",
            "bad-stateful-label-wrong-value": "Evaluated",
        },
    )
    assert ok_report.passed, ok_report.to_table()
    assert check_kyverno_results(sample, min_declared=2).passed

    bypassed = sample.replace("Evaluated", "Excluded")
    bypass_report = check_kyverno_results(
        bypassed,
        expected_reasons={
            "good-stateful-labeled-writable-root": "Evaluated",
            "bad-stateful-label-wrong-value": "Excluded",
            "missing-fixture": "Evaluated",
            "extra-check": "CustomReason",
        },
    )
    assert not bypass_report.passed
    assert not check_kyverno_results("no summary here").passed
    mismatch = check_kyverno_results(
        "Test Summary: 1 tests passed and 1 tests failed\n",
        min_declared=2,
        declared=3,
    )
    assert not mismatch.passed


def test_isolation_negative_spec_validation() -> None:
    """IsolationNegativeSpec serializes valid specs and rejects bad kind or blank fields."""
    spec = IsolationNegativeSpec(
        name="deny-db-egress",
        kind="egress",
        source_namespace="acme",
        target="10.0.0.5:5432",
        command=("nc", "-z", "10.0.0.5", "5432"),
        description="cross-service DB access must fail",
    )
    assert spec.to_dict()["kind"] == "egress"
    with pytest.raises(ValueError, match="kind"):
        IsolationNegativeSpec(name="x", kind="other", source_namespace="a", target="b")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="non-empty"):
        IsolationNegativeSpec(name="", kind="exec", source_namespace="a", target="b")
