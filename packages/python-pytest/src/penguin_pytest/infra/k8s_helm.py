"""Kubernetes, Helm, Cilium, Tetragon, Kyverno, and fake-kubectl test helpers.

Validates rendered manifests against PenguinTech security baselines, parses
Kyverno test outputs without silent Exclusion bypasses, and provides an
in-memory/file-backed FakeKubectl with argv leak capture and fault injection.
"""

from __future__ import annotations

import base64
import json
import os
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from penguin_pytest.core.config import K8sConfig
from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport
from penguin_pytest.core.subprocess_runner import CommandResult, SubprocessRunner

_PRUNED_DIRS = frozenset({".git", ".venv", ".worktrees", "__pycache__", "node_modules", "vendor"})
_ENV_SUFFIX_NS_RE = re.compile(r"-(?:alpha|beta|gamma|prod)$")
_WORKLOAD_KINDS = frozenset(
    {"Pod", "Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob", "ReplicaSet"}
)
_CLUSTER_SCOPED_KINDS = frozenset(
    {
        "Namespace",
        "ClusterRole",
        "ClusterRoleBinding",
        "CustomResourceDefinition",
        "ClusterIssuer",
        "CiliumClusterwideNetworkPolicy",
        "TracingPolicy",
        "PersistentVolume",
        "StorageClass",
    }
)
_STRICT_EXPOSURE_ENVS = frozenset({"beta", "gamma", "prod", "production"})
_PSA_LABEL = "pod-security.kubernetes.io/enforce"
_KYVERNO_SUMMARY_RE = re.compile(r"(\d+)\s+tests?\s+passed\s+and\s+(\d+)\s+tests?\s+failed")
_EXCLUSION_KINDS = frozenset({"cross_namespace", "egress", "exec"})
_DEFAULT_ANN_KEYS = (
    "helm.sh/resource-policy",
    "waddles.penguintech.io/root-marker",
    "waddlebot.io/cert-identity",
    "waddlebot.io/cert-sans-sha256",
)


@dataclass(frozen=True)
class IsolationNegativeSpec:
    """Declarative specification for a negative cluster isolation probe.

    Describes a cross-namespace call, non-allowlisted egress, or forbidden exec
    that must be rejected when network policies and Tetragon are enforced.
    """

    name: str
    kind: Literal["cross_namespace", "egress", "exec"]
    source_namespace: str
    target: str
    command: tuple[str, ...] = ()
    expected_denied: bool = True
    description: str = ""

    def __post_init__(self) -> None:
        """Validate isolation probe kind and non-empty routing identifiers."""
        if self.kind not in _EXCLUSION_KINDS:
            allowed = ", ".join(sorted(_EXCLUSION_KINDS))
            raise ValueError(f"IsolationNegativeSpec.kind must be one of {allowed}")
        if not self.name.strip() or not self.source_namespace.strip() or not self.target.strip():
            raise ValueError("name, source_namespace, and target must be non-empty")

    def to_dict(self) -> dict[str, Any]:
        """Serialize this isolation probe descriptor into a JSON-safe mapping."""
        return {
            "name": self.name,
            "kind": self.kind,
            "source_namespace": self.source_namespace,
            "target": self.target,
            "command": list(self.command),
            "expected_denied": self.expected_denied,
            "description": self.description,
        }


def render_helm_chart(
    chart_path: str | Path,
    *,
    values_files: Sequence[str | Path] = (),
    namespace: str = "",
    release_name: str = "ptf-release",
    runner: SubprocessRunner | None = None,
) -> str:
    """Render a Helm chart to multi-document YAML via `helm template`.

    Raises FileNotFoundError when `helm` is absent and AssertionError when the
    template render fails, never silently falling back to raw templates.
    """
    cmd: list[str] = ["helm", "template", release_name, str(chart_path)]
    if namespace:
        cmd.extend(["--namespace", namespace])
    for vf in values_files:
        cmd.extend(["-f", str(vf)])
    exec_runner = SubprocessRunner() if runner is None else runner
    result = exec_runner.run(cmd, check=True)
    return result.stdout


def _discover_yaml_files(target: Path) -> list[Path]:
    """Collect YAML files from a file or directory while pruning ignored trees."""
    if target.is_file():
        return [target]
    if not target.is_dir():
        return []
    files: list[Path] = []
    for current, dirs, names in os.walk(target):
        dirs[:] = sorted(d for d in dirs if d not in _PRUNED_DIRS)
        cur_path = Path(current)
        for name in sorted(names):
            if name.endswith((".yml", ".yaml")):
                files.append(cur_path / name)
    return files


def _load_manifest_docs(
    target: Path,
) -> tuple[list[tuple[str, dict[str, Any]]], list[str], int]:
    """Parse all YAML documents under `target`, reporting parse errors loudly."""
    files = _discover_yaml_files(target)
    docs: list[tuple[str, dict[str, Any]]] = []
    errors: list[str] = []
    if target.is_dir() and (target / "Chart.yaml").is_file() and (target / "templates").is_dir():
        errors.append(f"{target}: unrendered Helm chart detected; call render_helm_chart() first")
        return docs, errors, len(files)

    base = target.parent if target.is_file() else target
    for fpath in files:
        rel = fpath.relative_to(base).as_posix()
        text = fpath.read_text(encoding="utf-8")
        try:
            parsed = list(yaml.safe_load_all(text))
        except yaml.YAMLError as exc:
            errors.append(f"{rel}: YAML parse error: {exc}")
            continue
        for doc in parsed:
            if doc is None:
                continue
            if not isinstance(doc, Mapping):
                errors.append(f"{rel}: expected mapping document, got {type(doc).__name__}")
                continue
            if "kind" in doc:
                docs.append((rel, dict(doc)))
    return docs, errors, len(files)


def _extract_pod_spec(doc: Mapping[str, Any]) -> dict[str, Any] | None:
    """Extract the PodSpec dictionary from any standard Kubernetes workload kind."""
    kind = str(doc.get("kind", ""))
    spec = doc.get("spec")
    if not isinstance(spec, Mapping):
        return None
    if kind == "Pod":
        return dict(spec)
    if kind == "CronJob":
        job_template = spec.get("jobTemplate")
        if isinstance(job_template, Mapping):
            jt_spec = job_template.get("spec")
            if isinstance(jt_spec, Mapping):
                template = jt_spec.get("template")
                if isinstance(template, Mapping) and isinstance(template.get("spec"), Mapping):
                    return dict(template["spec"])
        return None
    template = spec.get("template")
    if isinstance(template, Mapping) and isinstance(template.get("spec"), Mapping):
        return dict(template["spec"])
    return None


def _is_cilium_default_deny(doc: Mapping[str, Any]) -> bool:
    """Return True when a Cilium policy defines default-deny ingress or egress."""
    spec = doc.get("spec")
    if not isinstance(spec, Mapping):
        return False
    if spec.get("ingress") == [] or spec.get("egress") == []:
        return True
    specs = spec.get("specs")
    if isinstance(specs, list):
        for item in specs:
            if isinstance(item, Mapping) and (
                item.get("ingress") == [] or item.get("egress") == []
            ):
                return True
    return False


def _has_tetragon_allowlist(doc: Mapping[str, Any]) -> bool:
    """Return True when a TracingPolicy declares kprobes, tracepoints, or lsmhooks."""
    spec = doc.get("spec")
    if not isinstance(spec, Mapping):
        return False
    for key in ("kprobes", "tracepoints", "lsmhooks"):
        entries = spec.get(key)
        if isinstance(entries, list) and len(entries) > 0:
            return True
    return False


def _as_map(value: Any) -> Mapping[str, Any]:
    """Return `value` when it is a Mapping, otherwise an empty dictionary."""
    return value if isinstance(value, Mapping) else {}


def _meta(doc: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return a manifest document's `metadata` mapping or an empty dictionary."""
    return _as_map(doc.get("metadata"))


def _check_namespaces(
    docs: Sequence[tuple[str, dict[str, Any]]],
    expected_ns: str,
) -> CheckResult:
    """Validate namespace naming and optional equality against `{product}`."""
    violations: list[str] = []
    examined = 0
    for rel, doc in docs:
        kind = str(doc.get("kind", ""))
        meta = _meta(doc)
        name = str(meta.get("name", "<unnamed>"))
        if kind == "Namespace":
            examined += 1
            if _ENV_SUFFIX_NS_RE.search(name):
                violations.append(f"{rel} Namespace/{name}: env-suffixed namespace forbidden")
            elif expected_ns and name != expected_ns:
                violations.append(f"{rel} Namespace/{name}: expected {expected_ns!r}")
        elif kind not in _CLUSTER_SCOPED_KINDS:
            ns = meta.get("namespace")
            if isinstance(ns, str) and ns:
                examined += 1
                if _ENV_SUFFIX_NS_RE.search(ns):
                    violations.append(f"{rel} {kind}/{name}: env-suffixed namespace {ns!r}")
                elif expected_ns and ns != expected_ns:
                    violations.append(f"{rel} {kind}/{name}: namespace {ns!r} != {expected_ns!r}")
            elif expected_ns:
                examined += 1
                violations.append(
                    f"{rel} {kind}/{name}: missing metadata.namespace (expected {expected_ns!r})"
                )
    items = examined if examined > 0 else len(docs)
    return CheckResult(
        name="k8s-namespace",
        status=CheckStatus.FAIL if violations else CheckStatus.PASS,
        items_checked=items,
        message="; ".join(violations) if violations else f"checked {items} namespace target(s)",
        details={"violations": violations},
    )


def _check_psa(docs: Sequence[tuple[str, dict[str, Any]]], enforce_level: str) -> CheckResult:
    """Require Namespace resources to enforce the configured PSA label level."""
    namespaces = [(rel, doc) for rel, doc in docs if str(doc.get("kind", "")) == "Namespace"]
    if not namespaces:
        return CheckResult(
            name="k8s-psa-restricted",
            status=CheckStatus.FAIL,
            items_checked=len(docs),
            message=f"no Namespace manifest found with {_PSA_LABEL}={enforce_level!r}",
        )
    violations: list[str] = []
    for rel, doc in namespaces:
        meta = _meta(doc)
        name = str(meta.get("name", "<unnamed>"))
        labels = _as_map(meta.get("labels"))
        actual = labels.get(_PSA_LABEL)
        if actual != enforce_level:
            violations.append(
                f"{rel} Namespace/{name}: {_PSA_LABEL}={actual!r} != {enforce_level!r}"
            )
    return CheckResult(
        name="k8s-psa-restricted",
        status=CheckStatus.FAIL if violations else CheckStatus.PASS,
        items_checked=len(namespaces),
        message=(
            "; ".join(violations)
            if violations
            else f"{len(namespaces)} Namespace(s) enforce {_PSA_LABEL}={enforce_level}"
        ),
        details={"violations": violations},
    )


def _check_security_context(
    docs: Sequence[tuple[str, dict[str, Any]]],
    *,
    require_non_root: bool,
    require_read_only_rootfs: bool,
) -> CheckResult:
    """Verify workload containers run non-root with read-only root filesystems."""
    violations: list[str] = []
    containers_checked = 0
    for rel, doc in docs:
        kind = str(doc.get("kind", ""))
        if kind not in _WORKLOAD_KINDS:
            continue
        pod_spec = _extract_pod_spec(doc)
        if pod_spec is None:
            violations.append(f"{rel} {kind}: missing pod spec")
            continue
        meta = _meta(doc)
        wname = str(meta.get("name", "<unnamed>"))
        pod_sc = pod_spec.get("securityContext")
        pod_non_root = isinstance(pod_sc, Mapping) and pod_sc.get("runAsNonRoot") is True
        for group_key in ("containers", "initContainers"):
            entries = pod_spec.get(group_key)
            if not isinstance(entries, list):
                continue
            for container in entries:
                if not isinstance(container, Mapping):
                    continue
                containers_checked += 1
                cname = str(container.get("name", "<unnamed>"))
                csc = container.get("securityContext")
                c_sc = csc if isinstance(csc, Mapping) else {}
                eff_non_root = c_sc.get("runAsNonRoot") if "runAsNonRoot" in c_sc else pod_non_root
                if require_non_root and eff_non_root is not True:
                    violations.append(f"{rel} {kind}/{wname} [{cname}]: runAsNonRoot != true")
                if require_read_only_rootfs and c_sc.get("readOnlyRootFilesystem") is not True:
                    violations.append(
                        f"{rel} {kind}/{wname} [{cname}]: readOnlyRootFilesystem != true"
                    )
    items = containers_checked if containers_checked > 0 else len(docs)
    return CheckResult(
        name="k8s-security-context",
        status=CheckStatus.FAIL if violations else CheckStatus.PASS,
        items_checked=items,
        message=(
            "; ".join(violations)
            if violations
            else f"checked {containers_checked} container(s) across workloads"
        ),
        details={"violations": violations, "containers_checked": containers_checked},
    )


def _check_cilium_policies(docs: Sequence[tuple[str, dict[str, Any]]]) -> CheckResult:
    """Forbid bare NetworkPolicy and require Cilium default-deny policy presence."""
    bare_np: list[str] = []
    cilium_deny_count = 0
    for rel, doc in docs:
        kind = str(doc.get("kind", ""))
        meta = _meta(doc)
        name = str(meta.get("name", "<unnamed>"))
        if kind == "NetworkPolicy":
            bare_np.append(f"{rel} NetworkPolicy/{name}")
        elif kind in {"CiliumNetworkPolicy", "CiliumClusterwideNetworkPolicy"} and (
            _is_cilium_default_deny(doc)
        ):
            cilium_deny_count += 1
    issues: list[str] = []
    if bare_np:
        issues.append(f"bare NetworkPolicy forbidden: {', '.join(bare_np)}")
    if cilium_deny_count == 0:
        issues.append("missing CiliumNetworkPolicy default-deny policy")
    return CheckResult(
        name="k8s-cilium-default-deny",
        status=CheckStatus.FAIL if issues else CheckStatus.PASS,
        items_checked=len(docs),
        message=(
            "; ".join(issues)
            if issues
            else f"{cilium_deny_count} Cilium default-deny policy(ies), 0 bare NetworkPolicy"
        ),
        details={"bare_network_policies": bare_np, "cilium_default_deny": cilium_deny_count},
    )


def _check_tetragon_policies(docs: Sequence[tuple[str, dict[str, Any]]]) -> CheckResult:
    """Require at least one Tetragon TracingPolicy with an exec/syscall allowlist."""
    valid_count = 0
    invalid: list[str] = []
    for rel, doc in docs:
        kind = str(doc.get("kind", ""))
        if kind not in {"TracingPolicy", "TracingPolicyNamespaced"}:
            continue
        meta = _meta(doc)
        name = str(meta.get("name", "<unnamed>"))
        if _has_tetragon_allowlist(doc):
            valid_count += 1
        else:
            invalid.append(f"{rel} {kind}/{name}: empty TracingPolicy allowlist")
    if valid_count == 0 and not invalid:
        invalid.append("missing Tetragon TracingPolicy resource")
    return CheckResult(
        name="k8s-tetragon-tracing-policy",
        status=CheckStatus.FAIL if invalid else CheckStatus.PASS,
        items_checked=len(docs),
        message="; ".join(invalid) if invalid else f"{valid_count} Tetragon TracingPolicy(ies) ok",
        details={"valid_policies": valid_count, "issues": invalid},
    )


def _check_external_exposure(docs: Sequence[tuple[str, dict[str, Any]]], env: str) -> CheckResult:
    """Forbid NodePort, HostPort, externalIPs, and hostNetwork in beta/gamma/prod."""
    if env.lower() not in _STRICT_EXPOSURE_ENVS:
        return CheckResult(
            name="k8s-external-exposure",
            status=CheckStatus.PASS,
            items_checked=len(docs),
            message=f"exposure restriction skipped for env={env!r}",
        )
    violations: list[str] = []
    for rel, doc in docs:
        kind = str(doc.get("kind", ""))
        meta = _meta(doc)
        name = str(meta.get("name", "<unnamed>"))
        if kind == "Service":
            spec = _as_map(doc.get("spec"))
            if spec.get("type") == "NodePort":
                violations.append(f"{rel} Service/{name}: NodePort forbidden in {env}")
            ext_ips = spec.get("externalIPs")
            if isinstance(ext_ips, list) and ext_ips:
                violations.append(f"{rel} Service/{name}: externalIPs forbidden in {env}")
        elif kind in _WORKLOAD_KINDS:
            pod_spec = _extract_pod_spec(doc)
            if pod_spec is None:
                continue
            if pod_spec.get("hostNetwork") is True:
                violations.append(f"{rel} {kind}/{name}: hostNetwork=true forbidden in {env}")
            for group_key in ("containers", "initContainers"):
                entries = pod_spec.get(group_key)
                if not isinstance(entries, list):
                    continue
                for container in entries:
                    if not isinstance(container, Mapping):
                        continue
                    cname = str(container.get("name", "<unnamed>"))
                    ports = container.get("ports")
                    if not isinstance(ports, list):
                        continue
                    for port in ports:
                        if isinstance(port, Mapping) and port.get("hostPort"):
                            violations.append(
                                f"{rel} {kind}/{name} [{cname}]: hostPort forbidden in {env}"
                            )
    return CheckResult(
        name="k8s-external-exposure",
        status=CheckStatus.FAIL if violations else CheckStatus.PASS,
        items_checked=len(docs),
        message=(
            "; ".join(violations)
            if violations
            else f"0 forbidden external exposure settings in env={env}"
        ),
        details={"violations": violations},
    )


def check_k8s_manifests(
    path: str | Path,
    *,
    config: K8sConfig | None = None,
    env: str = "beta",
) -> GateReport:
    """Validate Kubernetes manifests or rendered Helm output against security baselines.

    Checks namespace naming, PSA restricted labels, non-root and read-only
    rootfs security contexts, Cilium default-deny, Tetragon TracingPolicy, and
    external-exposure prohibitions for beta/gamma/prod environments.
    """
    cfg = K8sConfig() if config is None else config
    target = Path(path).resolve()
    report = GateReport(
        gate="k8s-manifests",
        metadata={"path": str(target), "env": env, "expected_namespace": cfg.namespace},
    )
    if not target.exists():
        report.add(
            CheckResult(
                name="k8s-manifests-loaded",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"manifest path not found: {target}",
            )
        )
        return report

    docs, errors, file_count = _load_manifest_docs(target)
    if errors:
        report.add(
            CheckResult(
                name="k8s-manifests-loaded",
                status=CheckStatus.ERROR,
                items_checked=max(1, file_count),
                message="; ".join(errors),
                details={"errors": errors},
            )
        )
        return report
    if not docs:
        report.add(
            CheckResult(
                name="k8s-manifests-loaded",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"0 Kubernetes resource documents parsed from {target}",
            )
        )
        return report

    report.add(
        CheckResult(
            name="k8s-manifests-loaded",
            status=CheckStatus.PASS,
            items_checked=len(docs),
            message=f"parsed {len(docs)} document(s) from {file_count} file(s)",
        )
    )
    report.add(_check_namespaces(docs, cfg.namespace))
    if cfg.psa_enforce:
        report.add(_check_psa(docs, cfg.psa_enforce))
    if cfg.require_non_root or cfg.require_read_only_rootfs:
        report.add(
            _check_security_context(
                docs,
                require_non_root=cfg.require_non_root,
                require_read_only_rootfs=cfg.require_read_only_rootfs,
            )
        )
    if cfg.require_cilium_default_deny:
        report.add(_check_cilium_policies(docs))
    if cfg.require_tetragon:
        report.add(_check_tetragon_policies(docs))
    report.add(_check_external_exposure(docs, env))
    return report


def _b64(value: str) -> str:
    """Base64-encode a UTF-8 secret value matching Kubernetes Secret data."""
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


@dataclass
class FakeKubectl:
    """In-memory or state-dir fake `kubectl` for Secrets tests and leak auditing.

    Records every argv tuple, supports scripted responses, and injects
    AlreadyExists (`race_create`) and Conflict (`conflict_once`) faults.
    """

    state_dir: Path | None = None
    race_create: dict[str, dict[str, str]] = field(default_factory=dict)
    conflict_once: dict[str, dict[str, str]] = field(default_factory=dict)
    calls: list[tuple[str, ...]] = field(default_factory=list)
    _secrets: dict[str, dict[str, Any]] = field(default_factory=dict)
    _fired_once: set[str] = field(default_factory=set)
    _scripts: list[tuple[Callable[[tuple[str, ...]], bool], CommandResult]] = field(
        default_factory=list
    )

    def __post_init__(self) -> None:
        """Create the optional backing state directory when configured."""
        if self.state_dir is not None:
            self.state_dir.mkdir(parents=True, exist_ok=True)

    def _secret_path(self, name: str) -> Path | None:
        """Return the JSON backing path for a secret when `state_dir` is set."""
        return None if self.state_dir is None else self.state_dir / f"{name}.json"

    def _load(self, name: str) -> dict[str, Any] | None:
        """Load a secret from `state_dir` or in-memory storage."""
        path = self._secret_path(name)
        if path is not None:
            if not path.exists():
                return None
            loaded = json.loads(path.read_text(encoding="utf-8"))
            return dict(loaded) if isinstance(loaded, Mapping) else None
        existing = self._secrets.get(name)
        return None if existing is None else json.loads(json.dumps(existing))

    def _save(self, name: str, obj: dict[str, Any]) -> None:
        """Persist a secret into `state_dir` or in-memory storage."""
        path = self._secret_path(name)
        if path is not None:
            path.write_text(json.dumps(obj), encoding="utf-8")
        else:
            self._secrets[name] = json.loads(json.dumps(obj))

    def _record_call(self, argv: tuple[str, ...]) -> None:
        """Append argv to in-memory history and optional `_calls.log`."""
        self.calls.append(argv)
        if self.state_dir is not None:
            with (self.state_dir / "_calls.log").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(list(argv)) + "\n")

    def _fire_once(self, key: str) -> bool:
        """Return True only the first time a named fault key is triggered."""
        if key in self._fired_once:
            return False
        self._fired_once.add(key)
        return True

    def put_secret(
        self,
        name: str,
        data: Mapping[str, str],
        *,
        annotations: Mapping[str, str] | None = None,
        labels: Mapping[str, str] | None = None,
        rv: int = 1,
    ) -> None:
        """Seed a Secret object with base64-encoded plaintext data values."""
        self._save(
            name,
            {
                "rv": rv,
                "annotations": dict(annotations or {}),
                "labels": dict(labels or {}),
                "data": {k: _b64(v) for k, v in data.items()},
            },
        )

    def get_secret(self, name: str) -> dict[str, Any] | None:
        """Return the stored raw Secret dictionary, or None when absent."""
        return self._load(name)

    def script_response(
        self,
        matcher: str | Callable[[tuple[str, ...]], bool],
        result: CommandResult,
    ) -> None:
        """Register a scripted CommandResult for matching argv invocations."""
        pred = (lambda argv, verb=matcher: verb in argv) if isinstance(matcher, str) else matcher
        self._scripts.append((pred, result))

    def assert_no_secret_in_argv(self, secrets: Collection[str]) -> int:
        """Fail loudly if any recorded kubectl argv contains a raw secret value."""
        if not self.calls:
            raise AssertionError("FakeKubectl recorded 0 calls; nothing inspected")
        for idx, argv in enumerate(self.calls):
            joined = " ".join(argv)
            for secret in secrets:
                if secret and secret in joined:
                    raise AssertionError(f"secret leaked into kubectl argv at call index {idx}")
        return len(self.calls)

    def _res(
        self, argv: tuple[str, ...], rc: int, stdout: str = "", stderr: str = ""
    ) -> CommandResult:
        """Construct a CommandResult for a fake kubectl invocation."""
        return CommandResult(
            args=("kubectl", *argv),
            returncode=rc,
            stdout=stdout,
            stderr=stderr,
            duration_ms=0.0,
        )

    def run(self, argv: Sequence[str]) -> CommandResult:
        """Execute one fake kubectl command supporting get/create/patch on Secrets."""
        args_tuple = tuple(str(a) for a in argv)
        self._record_call(args_tuple)

        for idx, (pred, scripted) in enumerate(self._scripts):
            if pred(args_tuple):
                self._scripts.pop(idx)
                return scripted

        trimmed = list(args_tuple)
        if trimmed[:1] in (["-n"], ["--namespace"]) and len(trimmed) >= 2:
            trimmed = trimmed[2:]
        if not trimmed:
            return self._res(args_tuple, 2, stderr="fake kubectl: missing verb\n")
        verb = trimmed[0]

        if verb == "get" and len(trimmed) >= 3:
            name = trimmed[2]
            obj = self._load(name)
            if obj is None:
                return self._res(
                    args_tuple,
                    1,
                    stderr=f'Error from server (NotFound): secrets "{name}" not found\n',
                )
            ann_raw = obj.get("annotations", {})
            ann = {k: ann_raw.get(k, "<no value>") for k in _DEFAULT_ANN_KEYS} if ann_raw else {}
            lines = [
                f"RV {obj['rv']}",
                f"ANN {ann.get('helm.sh/resource-policy', '')}",
                f"MARK {ann.get('waddles.penguintech.io/root-marker', '')}",
                f"CID {ann.get('waddlebot.io/cert-identity', '')}",
                f"CSAN {ann.get('waddlebot.io/cert-sans-sha256', '')}",
            ]
            lines.extend(f"K {k} {v}" for k, v in obj.get("data", {}).items())
            return self._res(args_tuple, 0, stdout="\n".join(lines) + "\n")

        if verb == "create" and "-f" in trimmed:
            manifest_path = Path(trimmed[trimmed.index("-f") + 1])
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            name = str(manifest["metadata"]["name"])
            if name in self.race_create and self._fire_once(f"race_{name}"):
                race_data = {k: _b64(v) for k, v in self.race_create[name].items()}
                self._save(name, {"rv": 1, "annotations": {}, "data": race_data})
            if self._load(name) is not None:
                return self._res(
                    args_tuple,
                    1,
                    stderr=f'Error from server (AlreadyExists): secrets "{name}" already exists\n',
                )
            self._save(
                name,
                {
                    "rv": 1,
                    "annotations": dict(manifest["metadata"].get("annotations", {})),
                    "labels": dict(manifest["metadata"].get("labels", {})),
                    "data": dict(manifest.get("data", {})),
                },
            )
            return self._res(args_tuple, 0)

        if verb == "patch" and len(trimmed) >= 3 and "--patch-file" in trimmed:
            name = trimmed[2]
            patch_path = Path(trimmed[trimmed.index("--patch-file") + 1])
            patch = json.loads(patch_path.read_text(encoding="utf-8"))
            obj = self._load(name)
            if obj is None:
                return self._res(
                    args_tuple,
                    1,
                    stderr=f'Error from server (NotFound): secrets "{name}" not found\n',
                )
            if name in self.conflict_once and self._fire_once(f"conflict_{name}"):
                for k, v in self.conflict_once[name].items():
                    obj.setdefault("data", {})[k] = _b64(v)
                obj["rv"] = int(obj["rv"]) + 1
                self._save(name, obj)
            expected_rv = patch.get("metadata", {}).get("resourceVersion")
            if expected_rv is not None and str(expected_rv) != str(obj["rv"]):
                return self._res(
                    args_tuple,
                    1,
                    stderr=(
                        f"Error from server (Conflict): Operation cannot be fulfilled on "
                        f'secrets "{name}": the object has been modified\n'
                    ),
                )
            obj.setdefault("annotations", {}).update(
                patch.get("metadata", {}).get("annotations", {})
            )
            obj.setdefault("data", {}).update(patch.get("data", {}))
            obj["rv"] = int(obj["rv"]) + 1
            self._save(name, obj)
            return self._res(args_tuple, 0)

        return self._res(args_tuple, 2, stderr=f"fake kubectl: unsupported verb {verb}\n")


def _parse_kyverno_rows(output_text: str) -> list[list[str]]:
    """Extract trimmed table cells from Kyverno ASCII or Unicode box-drawn rows."""
    rows: list[list[str]] = []
    for line in output_text.splitlines():
        sep = "│" if "│" in line else ("|" if line.count("|") >= 4 else None)
        if sep is None:
            continue
        cells = [cell.strip() for cell in line.split(sep)]
        if len(cells) >= 6:
            rows.append(cells)
    return rows


def check_kyverno_results(
    output_text: str,
    *,
    min_declared: int = 1,
    declared: int | None = None,
    expected_reasons: Mapping[str, str] | None = None,
) -> GateReport:
    """Validate `kyverno test` output counts and optional exemption reasons.

    Replaces bash table parsing by asserting passed > 0, failed == 0,
    declared-vs-passed parity, and explicit Excluded/Evaluated reason checks.
    """
    report = GateReport(
        gate="kyverno-results",
        metadata={"min_declared": min_declared, "declared": declared},
    )
    matches = _KYVERNO_SUMMARY_RE.findall(output_text)
    if not matches:
        report.add(
            CheckResult(
                name="kyverno-summary",
                status=CheckStatus.FAIL,
                items_checked=0,
                message="could not parse 'N tests passed and M tests failed' summary",
            )
        )
        return report

    passed_str, failed_str = matches[-1]
    passed = int(passed_str)
    failed = int(failed_str)
    total = passed + failed
    summary_issues: list[str] = []
    if passed == 0:
        summary_issues.append("passed=0")
    if failed != 0:
        summary_issues.append(f"failed={failed}")
    if passed < min_declared:
        summary_issues.append(f"passed={passed} < min_declared={min_declared}")
    if declared is not None and passed != declared:
        summary_issues.append(f"passed={passed} != declared={declared}")

    report.add(
        CheckResult(
            name="kyverno-summary",
            status=CheckStatus.FAIL if summary_issues else CheckStatus.PASS,
            items_checked=total,
            message=(
                f"kyverno mismatch: {', '.join(summary_issues)}"
                if summary_issues
                else f"passed={passed} failed={failed} min_declared={min_declared}"
            ),
            details={"passed": passed, "failed": failed, "declared": declared},
        )
    )

    rows = _parse_kyverno_rows(output_text)
    excluded_rows = sum(1 for cells in rows if any(c == "Excluded" for c in cells))
    evaluated_rows = sum(1 for cells in rows if any(c == "Evaluated" for c in cells))
    if expected_reasons:
        reason_issues: list[str] = []
        for fixture, want in expected_reasons.items():
            matched = [
                cells for cells in rows if any(f"/{fixture}" in c or c == fixture for c in cells)
            ]
            if len(matched) != 1:
                reason_issues.append(f"{fixture}: expected 1 row, found {len(matched)}")
                continue
            row = matched[0]
            got_reason = row[6] if len(row) > 6 and row[6] else row[-2]
            if want == "Excluded" and got_reason != "Excluded":
                reason_issues.append(f"{fixture}: expected Excluded, got {got_reason!r}")
            elif want == "Evaluated" and got_reason == "Excluded":
                reason_issues.append(f"{fixture}: bypassed as Excluded (expected Evaluated)")
            elif want not in {"Excluded", "Evaluated"} and got_reason != want:
                reason_issues.append(f"{fixture}: expected {want!r}, got {got_reason!r}")
        report.add(
            CheckResult(
                name="kyverno-exemption-reasons",
                status=CheckStatus.FAIL if reason_issues else CheckStatus.PASS,
                items_checked=len(expected_reasons),
                message=(
                    "; ".join(reason_issues)
                    if reason_issues
                    else f"verified {len(expected_reasons)} exemption reason(s)"
                ),
                details={
                    "issues": reason_issues,
                    "excluded_rows": excluded_rows,
                    "evaluated_rows": evaluated_rows,
                },
            )
        )
    else:
        report.add(
            CheckResult(
                name="kyverno-reason-sanity",
                status=CheckStatus.PASS,
                items_checked=max(1, len(rows)),
                message=f"rows={len(rows)} excluded={excluded_rows} evaluated={evaluated_rows}",
                details={"excluded_rows": excluded_rows, "evaluated_rows": evaluated_rows},
            )
        )
    return report
