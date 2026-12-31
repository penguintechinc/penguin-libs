"""Offline tests for OpenAPI, API-gap, webhook, and parity contract validators."""

from __future__ import annotations

import json
import time
import uuid
from unittest.mock import patch

import pytest

from penguin_pytest.api import (
    WebhookVerifier,
    check_frontend_api_gaps,
    compare_parity_responses,
    normalize_parity_payload,
    validate_openapi_spec,
)
from penguin_pytest.core import CheckStatus


def _valid_spec() -> dict[str, object]:
    return {
        "openapi": "3.1.0",
        "info": {"title": "Demo API", "version": "1.0.0"},
        "components": {
            "securitySchemes": {
                "bearerAuth": {"type": "http", "scheme": "bearer"},
            }
        },
        "paths": {
            "/api/v1/items": {
                "get": {
                    "security": [{"bearerAuth": []}],
                    "responses": {"200": {"description": "ok"}, "401": {"description": "unauth"}},
                }
            }
        },
    }


def test_validate_openapi_spec_pass_and_failures() -> None:
    ok = validate_openapi_spec(_valid_spec())
    assert ok.passed is True
    assert ok.items_checked == 3

    bad = validate_openapi_spec(
        {
            "openapi": "2.0",
            "info": {"title": "", "version": ""},
            "components": {"securitySchemes": {"bad": {"type": "magic"}}},
            "paths": {
                "no-slash": {"get": {"responses": {"200": {}}}},
                "/empty": {},
                "/not-map": "oops",
                "/bad-op": {
                    "get": "nope",
                    "post": {"responses": {"abc": {}}, "security": [{"missing": []}]},
                    "delete": {"responses": {}},
                },
            },
        }
    )
    assert bad.status is CheckStatus.FAIL
    assert "openapi version" in bad.message
    assert "info.title" in bad.message
    assert "securityScheme 'bad'" in bad.message
    assert "undeclared security scheme" in bad.message

    empty = validate_openapi_spec({"openapi": "3.0.3", "info": "bad", "paths": {}})
    assert empty.status is CheckStatus.FAIL
    assert empty.items_checked == 0


def test_check_frontend_api_gaps() -> None:
    ok = check_frontend_api_gaps(
        [
            "GET /api/v1/users/${userId}?active=true",
            "POST /api/v1/items",
            "/api/v1/legacy/report",
        ],
        [
            "GET /api/v1/users/{id}",
            "POST /api/v1/items/",
            "/api/v1/health",
        ],
        unserved_allowlist=["/api/v1/legacy/report"],
    )
    assert ok.result.passed is True
    assert ok.missing_routes == ()
    assert ok.unprefixed_calls == ()
    assert ok.stale_allowlist == ()

    bad = check_frontend_api_gaps(
        ["users", "/api/v1/missing"],
        ["/api/v1/users", "/api/v1/served"],
        unserved_allowlist=["/api/v1/served"],
    )
    assert bad.result.status is CheckStatus.FAIL
    assert bad.unprefixed_calls == ("users",)
    assert bad.missing_routes == ("users", "/api/v1/missing")
    assert bad.stale_allowlist == ("/api/v1/served",)

    empty = check_frontend_api_gaps([], ["/api/v1/users"])
    assert empty.result.status is CheckStatus.FAIL
    assert empty.result.items_checked == 0


def test_webhook_verifier_hmac_ecc_and_mldsa() -> None:
    payload = {
        "event_id": str(uuid.uuid4()),
        "tenant_id": str(uuid.uuid4()),
        "event_type": 3,
    }
    raw = json.dumps(payload).encode("utf-8")

    for alg in ("HMAC-SHA256", "ES384", "ES512", "ML-DSA-65", "ML-DSA-87"):
        verifier = WebhookVerifier(algorithm=alg)
        assert "secret" not in repr(verifier).lower()
        sig = verifier.sign(raw)
        assert verifier.verify_signature(raw, sig) is True
        assert verifier.verify_signature(raw, "") is False
        assert verifier.verify_signature(raw + b"!", sig) is False

        delivered: list[dict[str, object]] = []
        res = verifier.check_async_delivery(
            delivered.append,
            raw,
            payload,
            signature=sig,
        )
        assert res.passed is True
        assert len(delivered) == 1

    for asym_alg in ("ES384", "ES512", "ML-DSA-65", "ML-DSA-87"):
        asym_v = WebhookVerifier(algorithm=asym_alg)
        assert asym_v.verify_signature(raw, "!!!not-base64!!!") is False
        assert asym_v.verify_signature(raw, "AQID") is False

    hmac_v = WebhookVerifier(algorithm="HMAC-SHA256")
    assert (
        hmac_v.check_webhook_payload({"event_id": 12, "tenant_id": "bad"}).status
        is CheckStatus.FAIL
    )
    assert (
        hmac_v.check_webhook_payload(
            {"event_id": str(uuid.uuid4()), "tenant_id": str(uuid.uuid4()), "email": "a@b.com"}
        ).status
        is CheckStatus.FAIL
    )
    assert (
        hmac_v.check_async_delivery(
            lambda _p: None,
            raw,
            payload,
            signature="wrong",
        ).status
        is CheckStatus.FAIL
    )
    assert (
        hmac_v.check_async_delivery(
            lambda _p: None,
            raw,
            {"event_id": 1, "tenant_id": 2},
            signature=hmac_v.sign(raw),
        ).status
        is CheckStatus.FAIL
    )
    assert (
        hmac_v.check_async_delivery(
            lambda _p: time.sleep(0.02),
            raw,
            payload,
            signature=hmac_v.sign(raw),
            max_enqueue_ms=1.0,
        ).status
        is CheckStatus.FAIL
    )
    with pytest.raises(ValueError, match="positive"):
        hmac_v.check_async_delivery(
            lambda _p: None,
            raw,
            payload,
            signature=hmac_v.sign(raw),
            max_enqueue_ms=0,
        )
    with pytest.raises(ValueError, match="Unsupported"):
        WebhookVerifier(algorithm="ES256")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Unsupported"):
        WebhookVerifier(algorithm="MD5")  # type: ignore[arg-type]
    for missing_alg in ("ES384", "ML-DSA-65"):
        with (
            patch(
                "penguin_pytest.api.contracts.importlib.import_module",
                side_effect=ModuleNotFoundError("cryptography"),
            ),
            pytest.raises(RuntimeError, match="cryptography"),
        ):
            WebhookVerifier(algorithm=missing_alg)


def test_parity_normalizer_and_comparison() -> None:
    uid_a = str(uuid.uuid4())
    uid_b = str(uuid.uuid4())
    base = {
        "id": uid_a,
        "owner": "alice@example.com",
        "timestamp": "2026-01-01T00:00:00Z",
        "items": [{"trace_id": "t1", "val": 1}],
    }
    cand = {
        "id": uid_b,
        "owner": "bob@example.com",
        "timestamp": "2026-02-02T00:00:00Z",
        "items": [{"trace_id": "t2", "val": 1}],
    }
    # redact=True scrubs UUID/email for snapshots on disk.
    redacted = normalize_parity_payload(base, redact=True)
    assert redacted["id"] == "<uuid>"
    assert redacted["owner"] == "<email>"
    assert redacted["timestamp"] == "<volatile>"

    # redact=False keeps UUID/email intact so compare_parity_responses catches drift.
    mismatch = compare_parity_responses(base, cand)
    assert mismatch.status is CheckStatus.FAIL
    assert "$.id" in mismatch.details["unexpected_diffs"]
    assert "$.owner" in mismatch.details["unexpected_diffs"]

    allow_ok = compare_parity_responses(base, cand, expected_diffs=("$.id", "$.owner"))
    assert allow_ok.passed is True

    stale = compare_parity_responses(base, base, expected_diffs=("$.id",))
    assert stale.status is CheckStatus.FAIL
    assert "$.id" in stale.details["stale_expected_diffs"]

    structural = compare_parity_responses(
        {"a": 1, "b": [1, 2], "c": {}, "d": []},
        {"a": "1", "b": [1], "e": 2, "c": {}, "d": []},
    )
    assert structural.status is CheckStatus.FAIL
    assert "$.a" in structural.details["unexpected_diffs"]
    assert "$.b[1]" in structural.details["unexpected_diffs"]
    assert "$.c" not in structural.details["unexpected_diffs"]
    assert "$.d" not in structural.details["unexpected_diffs"]
