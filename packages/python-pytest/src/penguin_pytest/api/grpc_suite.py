"""Protocol-driven gRPC health, JWT metadata, TLS/SPIFFE, and contract suite.

Uses a typed `GrpcChannelProtocol` so offline unit tests run cleanly against
fake stubs without requiring `grpcio` as a mandatory dependency.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import IntEnum
from typing import Any, Protocol

from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport

_ALLOWED_TLS_VERSIONS = frozenset({"TLSv1.2", "TLSv1.3", "1.2", "1.3"})
_ALLOWED_TLS_CURVES = frozenset(
    {
        "x25519mlkem768",
        "secp384r1mlkem1024",
        "ml-kem-768",
        "mlkem768",
        "ml-kem-1024",
        "mlkem1024",
        "secp384r1",
        "p-384",
        "p384",
        "secp521r1",
        "p-521",
        "p521",
    }
)
_MIN_RSA_KEY_BITS = 4096


class GrpcStatusCode(IntEnum):
    """Canonical gRPC status codes as integer enums."""

    OK = 0
    CANCELLED = 1
    UNKNOWN = 2
    INVALID_ARGUMENT = 3
    DEADLINE_EXCEEDED = 4
    NOT_FOUND = 5
    ALREADY_EXISTS = 6
    PERMISSION_DENIED = 7
    RESOURCE_EXHAUSTED = 8
    UNIMPLEMENTED = 12
    INTERNAL = 13
    UNAVAILABLE = 14
    UNAUTHENTICATED = 16


class GrpcCallError(Exception):
    """Exception representing a non-OK gRPC RPC status code and detail message."""

    def __init__(self, code: GrpcStatusCode, details: str = "") -> None:
        """Record the canonical gRPC status code and optional detail string."""
        super().__init__(f"{code.name}: {details}" if details else code.name)
        self.code = code
        self.details = details


class GrpcChannelProtocol(Protocol):
    """Minimal typed interface for gRPC health, unary calls, and TLS inspection.

    Allows test suites to run against either real `grpcio` adapters or
    in-memory fake stubs with zero mandatory native dependencies.
    """

    def health_check(
        self,
        service: str = "",
        *,
        metadata: Sequence[tuple[str, str]] = (),
        timeout: float = 5.0,
    ) -> str:
        """Invoke `grpc.health.v1.Health/Check` and return the serving status."""
        ...

    def unary_call(
        self,
        method: str,
        request: Mapping[str, Any],
        *,
        metadata: Sequence[tuple[str, str]] = (),
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """Execute one unary gRPC call with metadata and timeout."""
        ...

    def tls_info(self) -> Mapping[str, Any]:
        """Return TLS, curve, mTLS, and SPIFFE-ID metadata for this channel."""
        ...


@dataclass(frozen=True)
class GrpcStatusCase:
    """One unary RPC contract case asserting an exact gRPC status code."""

    name: str
    method: str
    request: dict[str, Any]
    expected_code: GrpcStatusCode
    include_auth: bool = True
    metadata: tuple[tuple[str, str], ...] = ()


class GrpcServiceSuite:
    """Reusable gRPC verification suite for health, JWT auth, TLS, and contracts.

    Never prints or leaks bearer tokens in `__repr__` or diagnostic messages,
    and fails loudly on unauthenticated internal RPC acceptance.
    """

    def __init__(
        self,
        channel: GrpcChannelProtocol,
        *,
        service_name: str = "",
        auth_token: str | None = None,
        spiffe_prefix: str = "spiffe://penguintech.io/",
        timeout_seconds: float = 5.0,
    ) -> None:
        """Bind the suite to a channel protocol and optional machine JWT token."""
        if isinstance(timeout_seconds, bool) or timeout_seconds <= 0:
            raise ValueError(f"timeout_seconds must be positive, got {timeout_seconds!r}")
        self._channel = channel
        self._service_name = service_name
        self._auth_token = auth_token
        self._spiffe_prefix = spiffe_prefix
        self._timeout_seconds = float(timeout_seconds)

    def __repr__(self) -> str:
        """Return a redacted summary without exposing the bearer token."""
        return (
            f"GrpcServiceSuite(service_name={self._service_name!r}, "
            f"auth_configured={bool(self._auth_token)}, "
            f"spiffe_prefix={self._spiffe_prefix!r})"
        )

    def _auth_metadata(self, token: str | None = None) -> tuple[tuple[str, str], ...]:
        """Build lowercased gRPC authorization metadata tuple when token is set."""
        value = self._auth_token if token is None else token
        return (("authorization", f"Bearer {value}"),) if value else ()

    def check_health(self, services: Sequence[str] = ("",)) -> CheckResult:
        """Verify `grpc.health.v1` reports SERVING for every requested service."""
        if not services:
            return CheckResult(
                name="grpc_health",
                status=CheckStatus.FAIL,
                items_checked=0,
                message="no gRPC services provided for health check",
            )
        failures: list[str] = []
        metadata = self._auth_metadata()
        for svc in services:
            label = svc or "<overall>"
            try:
                status = self._channel.health_check(
                    svc,
                    metadata=metadata,
                    timeout=self._timeout_seconds,
                )
            except Exception as exc:
                failures.append(f"{label} raised {type(exc).__name__}: {exc}")
                continue
            if status != "SERVING":
                failures.append(f"{label} returned {status!r}; expected 'SERVING'")
        if failures:
            return CheckResult(
                name="grpc_health",
                status=CheckStatus.FAIL,
                items_checked=len(services),
                message="; ".join(failures),
            )
        return CheckResult(
            name="grpc_health",
            status=CheckStatus.PASS,
            items_checked=len(services),
            message=f"all {len(services)} gRPC health check(s) SERVING",
        )

    def check_mandatory_jwt_auth(
        self,
        method: str,
        request: Mapping[str, Any] | None = None,
    ) -> CheckResult:
        """Verify unauthenticated and malformed-JWT RPCs fail UNAUTHENTICATED."""
        if not self._auth_token:
            raise ValueError("auth_token must be provided for mandatory JWT auth check")
        payload = dict(request) if request is not None else {}
        failures: list[str] = []
        checked = 0

        for label, meta in (
            ("missing_jwt", ()),
            ("malformed_jwt", (("authorization", "Bearer not.a.jwt"),)),
        ):
            checked += 1
            try:
                self._channel.unary_call(
                    method,
                    payload,
                    metadata=meta,
                    timeout=self._timeout_seconds,
                )
                failures.append(f"{label} succeeded; expected UNAUTHENTICATED")
            except GrpcCallError as exc:
                if exc.code is not GrpcStatusCode.UNAUTHENTICATED:
                    failures.append(f"{label} returned {exc.code.name}; expected UNAUTHENTICATED")

        checked += 1
        try:
            self._channel.unary_call(
                method,
                payload,
                metadata=self._auth_metadata(),
                timeout=self._timeout_seconds,
            )
        except GrpcCallError as exc:
            failures.append(f"valid_jwt failed with {exc.code.name}: {exc.details}")

        if failures:
            return CheckResult(
                name="grpc_jwt_auth",
                status=CheckStatus.FAIL,
                items_checked=checked,
                message="; ".join(failures),
            )
        return CheckResult(
            name="grpc_jwt_auth",
            status=CheckStatus.PASS,
            items_checked=checked,
            message=f"all {checked} gRPC JWT metadata auth checks passed",
        )

    def check_tls_and_spiffe(
        self,
        *,
        require_mtls: bool = False,
        require_strong_curve: bool = True,
        require_spiffe_id: bool = True,
    ) -> CheckResult:
        """Verify TLS 1.2+, ML-KEM hybrid/P-384+ curve, RSA-4096+, mTLS, and SPIFFE ID."""
        info = self._channel.tls_info()
        failures: list[str] = []
        checked = 0

        checked += 1
        if not info.get("tls_enabled"):
            failures.append("tls_enabled must be True")

        checked += 1
        tls_version = str(info.get("tls_version", ""))
        if tls_version not in _ALLOWED_TLS_VERSIONS:
            failures.append(f"TLS version {tls_version!r} is below TLS 1.2 or missing")

        if require_strong_curve:
            checked += 1
            curve = str(info.get("curve", "")).strip().lower()
            if curve not in _ALLOWED_TLS_CURVES:
                failures.append(
                    "TLS curve/KEM must be ML-KEM hybrid or ECC P-384/P-521 "
                    f"(P-256 and weaker curves are prohibited), got {curve!r}"
                )

        raw_rsa_bits = info.get("rsa_key_bits")
        is_rsa = str(info.get("key_type", "")).strip().lower() == "rsa"
        if raw_rsa_bits is not None or is_rsa:
            checked += 1
            if isinstance(raw_rsa_bits, bool) or not isinstance(raw_rsa_bits, int):
                failures.append(
                    f"RSA key size must be an integer >= {_MIN_RSA_KEY_BITS}, got {raw_rsa_bits!r}"
                )
            elif raw_rsa_bits < _MIN_RSA_KEY_BITS:
                failures.append(
                    f"RSA key size must be >= {_MIN_RSA_KEY_BITS} bits, got {raw_rsa_bits}"
                )

        if require_mtls:
            checked += 1
            if not info.get("mtls_enabled"):
                failures.append("mtls_enabled must be True when mTLS is required")

        if require_spiffe_id:
            checked += 1
            spiffe_id = str(info.get("spiffe_id", ""))
            if not spiffe_id.startswith(self._spiffe_prefix) or spiffe_id == self._spiffe_prefix:
                failures.append(f"spiffe_id {spiffe_id!r} must start with {self._spiffe_prefix!r}")

        if failures:
            return CheckResult(
                name="grpc_tls_spiffe",
                status=CheckStatus.FAIL,
                items_checked=checked,
                message="; ".join(failures),
            )
        return CheckResult(
            name="grpc_tls_spiffe",
            status=CheckStatus.PASS,
            items_checked=checked,
            message=f"all {checked} gRPC TLS/SPIFFE checks passed",
        )

    def check_status_contracts(self, cases: Sequence[GrpcStatusCase]) -> CheckResult:
        """Verify each RPC contract case produces its exact expected status code."""
        if not cases:
            return CheckResult(
                name="grpc_status_contracts",
                status=CheckStatus.FAIL,
                items_checked=0,
                message="no GrpcStatusCase entries provided",
            )
        failures: list[str] = []
        for case in cases:
            meta = (self._auth_metadata() if case.include_auth else ()) + case.metadata
            try:
                self._channel.unary_call(
                    case.method,
                    case.request,
                    metadata=meta,
                    timeout=self._timeout_seconds,
                )
                got_code = GrpcStatusCode.OK
            except GrpcCallError as exc:
                got_code = exc.code
            if got_code is not case.expected_code:
                failures.append(
                    f"{case.name} returned {got_code.name}; expected {case.expected_code.name}"
                )
        if failures:
            return CheckResult(
                name="grpc_status_contracts",
                status=CheckStatus.FAIL,
                items_checked=len(cases),
                message="; ".join(failures),
            )
        return CheckResult(
            name="grpc_status_contracts",
            status=CheckStatus.PASS,
            items_checked=len(cases),
            message=f"all {len(cases)} gRPC status contract(s) passed",
        )

    def run(
        self,
        protected_method: str,
        *,
        protected_request: Mapping[str, Any] | None = None,
        status_cases: Sequence[GrpcStatusCase] = (),
        services: Sequence[str] = ("",),
        require_mtls: bool = False,
        require_strong_curve: bool = True,
        require_spiffe_id: bool = True,
    ) -> GateReport:
        """Run health, mandatory JWT, TLS/SPIFFE, and optional status contracts."""
        report = GateReport(
            gate="api.grpc",
            metadata={"service_name": self._service_name},
        )
        report.add(self.check_health(services))
        report.add(self.check_mandatory_jwt_auth(protected_method, protected_request))
        report.add(
            self.check_tls_and_spiffe(
                require_mtls=require_mtls,
                require_strong_curve=require_strong_curve,
                require_spiffe_id=require_spiffe_id,
            )
        )
        if status_cases:
            report.add(self.check_status_contracts(status_cases))
        return report
