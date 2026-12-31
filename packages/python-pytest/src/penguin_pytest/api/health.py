"""Health, readiness, liveness, latency, and security-header probe suite.

Replaces ad-hoc curl loops and fixed sleeps with bounded deadline polling and
structured GateReport checks carrying explicit examined-item counts.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Collection, Sequence
from typing import Any

from penguin_pytest.api.http_client import HttpClient
from penguin_pytest.core.config import ServiceConfig
from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport

DEFAULT_HEALTH_PATH = "/api/v1/health"
DEFAULT_LIVENESS_PATH = "/healthz"
DEFAULT_READINESS_PATH = "/readyz"


class HealthProbeSuite:
    """Reusable HTTP probe suite verifying health, headers, latency, and startup.

    Every check records `items_checked >= 1` and fails loudly on missing
    security headers, latency-budget overruns, or unreachable endpoints.
    """

    def __init__(
        self,
        client: HttpClient,
        *,
        health_path: str = DEFAULT_HEALTH_PATH,
        liveness_path: str = DEFAULT_LIVENESS_PATH,
        readiness_path: str = DEFAULT_READINESS_PATH,
        latency_budget_ms: float = 500.0,
        require_hsts: bool | None = None,
        extra_paths: Sequence[str] = (),
        required_json_keys: Collection[str] = (),
    ) -> None:
        """Configure probe paths, latency budget, and HSTS requirements."""
        if isinstance(latency_budget_ms, bool) or latency_budget_ms <= 0:
            raise ValueError(f"latency_budget_ms must be positive, got {latency_budget_ms!r}")
        self._client = client
        self._health_path = health_path
        self._liveness_path = liveness_path
        self._readiness_path = readiness_path
        self._latency_budget_ms = float(latency_budget_ms)
        self._require_hsts = (
            client.base_url.lower().startswith("https://") if require_hsts is None else require_hsts
        )
        self._extra_paths = tuple(extra_paths)
        self._required_json_keys = frozenset(required_json_keys)

    @classmethod
    def from_service(
        cls,
        service: ServiceConfig,
        *,
        client: HttpClient | None = None,
        **kwargs: Any,
    ) -> HealthProbeSuite:
        """Create a HealthProbeSuite bound to a core ServiceConfig."""
        http_client = client if client is not None else HttpClient.from_service(service)
        return cls(
            http_client,
            liveness_path=service.health_path,
            readiness_path=service.ready_path,
            **kwargs,
        )

    def check_endpoint(
        self,
        path: str,
        *,
        name: str | None = None,
        expected_status: Collection[int] = (200,),
        validate_json: bool = False,
    ) -> CheckResult:
        """Probe one HTTP endpoint and verify status plus optional JSON keys."""
        check_name = name or f"endpoint:{path}"
        try:
            resp = self._client.get(path)
        except Exception as exc:
            return CheckResult(
                name=check_name,
                status=CheckStatus.ERROR,
                items_checked=1,
                message=f"GET {path} raised {type(exc).__name__}: {exc}",
            )

        if resp.status_code not in set(expected_status):
            return CheckResult(
                name=check_name,
                status=CheckStatus.FAIL,
                items_checked=1,
                message=(
                    f"GET {path} returned {resp.status_code}; "
                    f"expected {sorted(set(expected_status))}"
                ),
                details={"status_code": resp.status_code, "path": path},
                duration_ms=resp.duration_ms,
            )

        if validate_json or self._required_json_keys:
            try:
                body = resp.json()
            except ValueError as exc:
                return CheckResult(
                    name=check_name,
                    status=CheckStatus.FAIL,
                    items_checked=1,
                    message=f"GET {path} returned invalid JSON: {exc}",
                    duration_ms=resp.duration_ms,
                )
            if self._required_json_keys:
                if not isinstance(body, dict):
                    return CheckResult(
                        name=check_name,
                        status=CheckStatus.FAIL,
                        items_checked=1,
                        message=f"GET {path} JSON body must be an object",
                        duration_ms=resp.duration_ms,
                    )
                missing = sorted(self._required_json_keys - set(body.keys()))
                if missing:
                    return CheckResult(
                        name=check_name,
                        status=CheckStatus.FAIL,
                        items_checked=1,
                        message=f"GET {path} missing JSON keys: {missing}",
                        duration_ms=resp.duration_ms,
                    )

        return CheckResult(
            name=check_name,
            status=CheckStatus.PASS,
            items_checked=1,
            message=f"GET {path} returned {resp.status_code} in {resp.duration_ms:.1f}ms",
            details={"status_code": resp.status_code, "path": path},
            duration_ms=resp.duration_ms,
        )

    def check_security_headers(self, path: str | None = None) -> CheckResult:
        """Verify baseline security headers (nosniff, framing, optional HSTS)."""
        target = self._health_path if path is None else path
        try:
            resp = self._client.get(target)
        except Exception as exc:
            return CheckResult(
                name="security_headers",
                status=CheckStatus.ERROR,
                items_checked=1,
                message=f"GET {target} raised {type(exc).__name__}: {exc}",
            )

        failures: list[str] = []
        rules_checked = 0

        rules_checked += 1
        nosniff = (resp.header("x-content-type-options") or "").strip().lower()
        if nosniff != "nosniff":
            failures.append(
                f"X-Content-Type-Options expected 'nosniff', got {nosniff or '<missing>'!r}"
            )

        rules_checked += 1
        xfo = (resp.header("x-frame-options") or "").strip()
        csp = (resp.header("content-security-policy") or "").strip().lower()
        if not xfo and "frame-ancestors" not in csp:
            failures.append("missing X-Frame-Options or CSP frame-ancestors directive")

        if self._require_hsts:
            rules_checked += 1
            hsts = (resp.header("strict-transport-security") or "").strip().lower()
            if "max-age=" not in hsts:
                failures.append(
                    "Strict-Transport-Security missing max-age directive "
                    f"(got {hsts or '<missing>'!r})"
                )

        if failures:
            return CheckResult(
                name="security_headers",
                status=CheckStatus.FAIL,
                items_checked=rules_checked,
                message="; ".join(failures),
                details={"path": target, "failures": failures},
                duration_ms=resp.duration_ms,
            )

        return CheckResult(
            name="security_headers",
            status=CheckStatus.PASS,
            items_checked=rules_checked,
            message=f"all {rules_checked} security header checks passed on {target}",
            details={"path": target},
            duration_ms=resp.duration_ms,
        )

    def check_latency_budget(
        self,
        path: str | None = None,
        *,
        budget_ms: float | None = None,
    ) -> CheckResult:
        """Verify an endpoint responds with HTTP 2xx within the latency budget."""
        target = self._health_path if path is None else path
        budget = self._latency_budget_ms if budget_ms is None else float(budget_ms)
        if budget <= 0:
            raise ValueError(f"budget_ms must be positive, got {budget!r}")
        try:
            resp = self._client.get(target)
        except Exception as exc:
            return CheckResult(
                name="latency_budget",
                status=CheckStatus.ERROR,
                items_checked=1,
                message=f"GET {target} raised {type(exc).__name__}: {exc}",
            )
        if not 200 <= resp.status_code < 300:
            return CheckResult(
                name="latency_budget",
                status=CheckStatus.FAIL,
                items_checked=1,
                message=f"GET {target} returned non-2xx status {resp.status_code}",
                duration_ms=resp.duration_ms,
            )
        if resp.duration_ms > budget:
            return CheckResult(
                name="latency_budget",
                status=CheckStatus.FAIL,
                items_checked=1,
                message=(
                    f"GET {target} took {resp.duration_ms:.1f}ms, exceeding budget {budget:.1f}ms"
                ),
                details={"duration_ms": resp.duration_ms, "budget_ms": budget},
                duration_ms=resp.duration_ms,
            )
        return CheckResult(
            name="latency_budget",
            status=CheckStatus.PASS,
            items_checked=1,
            message=f"GET {target} took {resp.duration_ms:.1f}ms (budget {budget:.1f}ms)",
            details={"duration_ms": resp.duration_ms, "budget_ms": budget},
            duration_ms=resp.duration_ms,
        )

    def check_startup_probe(
        self,
        path: str | None = None,
        *,
        timeout_seconds: float = 5.0,
        poll_interval_seconds: float = 0.05,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> CheckResult:
        """Poll the liveness endpoint until HTTP 200 or the bounded deadline expires.

        Avoids blind fixed sleeps while verifying the service survives startup
        without crashing or returning persistent non-200 statuses.
        """
        if timeout_seconds <= 0:
            raise ValueError(f"timeout_seconds must be positive, got {timeout_seconds!r}")
        if poll_interval_seconds < 0:
            raise ValueError(
                f"poll_interval_seconds must be non-negative, got {poll_interval_seconds!r}"
            )
        target = self._liveness_path if path is None else path
        deadline = clock_fn() + timeout_seconds
        attempts = 0
        last_error = ""
        started = clock_fn()

        while True:
            attempts += 1
            try:
                resp = self._client.get(target)
                if resp.status_code == 200:
                    elapsed_ms = max(0.0, (clock_fn() - started) * 1000.0)
                    return CheckResult(
                        name="startup_probe",
                        status=CheckStatus.PASS,
                        items_checked=attempts,
                        message=f"GET {target} ready on attempt {attempts}",
                        details={"attempts": attempts, "path": target},
                        duration_ms=elapsed_ms,
                    )
                last_error = f"status={resp.status_code}"
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"

            if clock_fn() >= deadline:
                elapsed_ms = max(0.0, (clock_fn() - started) * 1000.0)
                return CheckResult(
                    name="startup_probe",
                    status=CheckStatus.FAIL,
                    items_checked=attempts,
                    message=(
                        f"GET {target} did not return 200 within {timeout_seconds:.2f}s "
                        f"after {attempts} attempt(s) ({last_error})"
                    ),
                    details={"attempts": attempts, "last_error": last_error, "path": target},
                    duration_ms=elapsed_ms,
                )
            sleep_fn(poll_interval_seconds)

    def run(self) -> GateReport:
        """Execute all configured health, header, latency, and startup probes."""
        report = GateReport(
            gate="api.health",
            metadata={"base_url": self._client.base_url},
        )
        report.add(self.check_startup_probe(self._liveness_path))
        report.add(self.check_endpoint(self._health_path, name="health"))
        report.add(self.check_endpoint(self._liveness_path, name="liveness"))
        report.add(self.check_endpoint(self._readiness_path, name="readiness"))
        for extra in self._extra_paths:
            report.add(self.check_endpoint(extra, name=f"extra:{extra}"))
        report.add(self.check_security_headers(self._health_path))
        report.add(self.check_latency_budget(self._health_path))
        return report
