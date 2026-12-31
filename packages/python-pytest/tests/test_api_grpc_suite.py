"""Offline tests for GrpcServiceSuite using a typed fake GrpcChannelProtocol stub."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from penguin_pytest.api import (
    GrpcCallError,
    GrpcChannelProtocol,
    GrpcServiceSuite,
    GrpcStatusCase,
    GrpcStatusCode,
)
from penguin_pytest.core import CheckStatus


class _FakeGrpcChannel:
    """In-memory fake gRPC channel conforming to GrpcChannelProtocol."""

    def __init__(self, expected_token: str) -> None:
        self.expected_token = expected_token
        self.health_status = "SERVING"
        self.raise_health = False
        self.allow_unauth = False
        self.wrong_unauth_code: GrpcStatusCode | None = None
        self.fail_valid_auth = False
        self.tls: dict[str, Any] = {
            "tls_enabled": True,
            "tls_version": "TLSv1.3",
            "curve": "x25519mlkem768",
            "mtls_enabled": True,
            "spiffe_id": "spiffe://penguintech.io/alpha/api",
        }

    def health_check(
        self,
        service: str = "",
        *,
        metadata: Sequence[tuple[str, str]] = (),
        timeout: float = 5.0,
    ) -> str:
        if self.raise_health:
            raise RuntimeError("channel down")
        return self.health_status

    def unary_call(
        self,
        method: str,
        request: Mapping[str, Any],
        *,
        metadata: Sequence[tuple[str, str]] = (),
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        meta = dict(metadata)
        auth = meta.get("authorization", "")
        if not self.allow_unauth and auth != f"Bearer {self.expected_token}":
            code = self.wrong_unauth_code or GrpcStatusCode.UNAUTHENTICATED
            raise GrpcCallError(code, "missing or invalid token")
        if self.fail_valid_auth:
            raise GrpcCallError(GrpcStatusCode.INTERNAL, "boom")
        if method.endswith("/GetMissing"):
            raise GrpcCallError(GrpcStatusCode.NOT_FOUND, "not found")
        if method.endswith("/BadArg"):
            raise GrpcCallError(GrpcStatusCode.INVALID_ARGUMENT, "bad input")
        return {"ok": True, "echo": dict(request)}

    def tls_info(self) -> Mapping[str, Any]:
        return dict(self.tls)


def test_grpc_suite_full_pass_and_redacted_repr() -> None:
    token = "machine-jwt-token-secret-xyz"
    channel: GrpcChannelProtocol = _FakeGrpcChannel(token)
    suite = GrpcServiceSuite(channel, service_name="api", auth_token=token)
    assert token not in repr(suite)
    assert "auth_configured=True" in repr(suite)

    cases = [
        GrpcStatusCase(
            name="ok_call",
            method="/ptg.v1.Api/Ping",
            request={"ping": 1},
            expected_code=GrpcStatusCode.OK,
        ),
        GrpcStatusCase(
            name="not_found",
            method="/ptg.v1.Api/GetMissing",
            request={"id": "00000000-0000-0000-0000-000000000000"},
            expected_code=GrpcStatusCode.NOT_FOUND,
        ),
        GrpcStatusCase(
            name="unauth_no_token",
            method="/ptg.v1.Api/Ping",
            request={},
            expected_code=GrpcStatusCode.UNAUTHENTICATED,
            include_auth=False,
        ),
    ]
    report = suite.run(
        "/ptg.v1.Api/Ping",
        protected_request={"hello": "world"},
        status_cases=cases,
        services=("", "ptg.v1.Api"),
        require_mtls=True,
    )
    assert report.passed is True
    assert report.total_items_checked == 13


def test_grpc_suite_failure_branches() -> None:
    token = "tok-abc"
    channel = _FakeGrpcChannel(token)
    suite = GrpcServiceSuite(channel, service_name="api", auth_token=token)

    with pytest.raises(ValueError, match="positive"):
        GrpcServiceSuite(channel, timeout_seconds=0)
    with pytest.raises(ValueError, match="auth_token"):
        GrpcServiceSuite(channel, auth_token=None).check_mandatory_jwt_auth("/m")

    assert suite.check_health([]).status is CheckStatus.FAIL
    channel.health_status = "NOT_SERVING"
    assert suite.check_health().status is CheckStatus.FAIL
    channel.raise_health = True
    assert suite.check_health().status is CheckStatus.FAIL
    channel.raise_health = False
    channel.health_status = "SERVING"

    channel.allow_unauth = True
    assert suite.check_mandatory_jwt_auth("/ptg.v1.Api/Ping").status is CheckStatus.FAIL
    channel.allow_unauth = False
    channel.wrong_unauth_code = GrpcStatusCode.PERMISSION_DENIED
    assert suite.check_mandatory_jwt_auth("/ptg.v1.Api/Ping").status is CheckStatus.FAIL
    channel.wrong_unauth_code = None
    channel.fail_valid_auth = True
    assert suite.check_mandatory_jwt_auth("/ptg.v1.Api/Ping").status is CheckStatus.FAIL
    channel.fail_valid_auth = False

    channel.tls = {
        "tls_enabled": False,
        "tls_version": "TLSv1.1",
        "curve": "prime256v1",
        "mtls_enabled": False,
        "spiffe_id": "https://not-spiffe",
    }
    tls_res = suite.check_tls_and_spiffe(require_mtls=True)
    assert tls_res.status is CheckStatus.FAIL
    assert tls_res.items_checked == 5
    assert "ML-KEM hybrid or ECC P-384/P-521" in tls_res.message

    assert suite.check_status_contracts([]).status is CheckStatus.FAIL
    bad_case = GrpcStatusCase(
        name="mismatch",
        method="/ptg.v1.Api/BadArg",
        request={},
        expected_code=GrpcStatusCode.OK,
    )
    assert suite.check_status_contracts([bad_case]).status is CheckStatus.FAIL


@pytest.mark.parametrize(
    "curve",
    [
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
    ],
)
def test_grpc_suite_accepts_strong_curves_and_kem(curve: str) -> None:
    channel = _FakeGrpcChannel("tok-abc")
    channel.tls["curve"] = curve
    suite = GrpcServiceSuite(channel, service_name="api", auth_token="tok-abc")
    res = suite.check_tls_and_spiffe(require_mtls=True)
    assert res.status is CheckStatus.PASS


@pytest.mark.parametrize("weak_curve", ["prime256v1", "secp256r1", "p-256", "p256", "x25519", ""])
def test_grpc_suite_rejects_p256_and_weaker_curves(weak_curve: str) -> None:
    channel = _FakeGrpcChannel("tok-abc")
    channel.tls["curve"] = weak_curve
    suite = GrpcServiceSuite(channel, service_name="api", auth_token="tok-abc")
    res = suite.check_tls_and_spiffe(require_mtls=True)
    assert res.status is CheckStatus.FAIL
    assert "P-256 and weaker curves are prohibited" in res.message

    relaxed = suite.check_tls_and_spiffe(require_mtls=True, require_strong_curve=False)
    assert relaxed.status is CheckStatus.PASS


def test_grpc_suite_rsa_key_size_enforcement() -> None:
    channel = _FakeGrpcChannel("tok-abc")
    suite = GrpcServiceSuite(channel, service_name="api", auth_token="tok-abc")

    channel.tls["key_type"] = "rsa"
    channel.tls["rsa_key_bits"] = 4096
    assert suite.check_tls_and_spiffe(require_mtls=True).status is CheckStatus.PASS

    for bad_bits in (2048, 3072, 0, True, False, "4096", None):
        channel.tls = {
            "tls_enabled": True,
            "tls_version": "TLSv1.3",
            "curve": "secp384r1",
            "mtls_enabled": True,
            "spiffe_id": "spiffe://penguintech.io/alpha/api",
            "key_type": "rsa",
            "rsa_key_bits": bad_bits,
        }
        res = suite.check_tls_and_spiffe(require_mtls=True)
        assert res.status is CheckStatus.FAIL
        assert "RSA key size" in res.message

    channel.tls.pop("rsa_key_bits")
    missing_res = suite.check_tls_and_spiffe(require_mtls=True)
    assert missing_res.status is CheckStatus.FAIL
    assert "RSA key size" in missing_res.message

    channel.tls = {
        "tls_enabled": True,
        "tls_version": "TLSv1.3",
        "curve": "secp521r1",
        "mtls_enabled": True,
        "spiffe_id": "spiffe://penguintech.io/alpha/api",
        "rsa_key_bits": 2048,
    }
    res_no_type = suite.check_tls_and_spiffe(require_mtls=True)
    assert res_no_type.status is CheckStatus.FAIL
    assert "2048" in res_no_type.message
