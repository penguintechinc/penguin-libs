"""Offline tests for EphemeralJwtFactory, scope matrix, tenancy, and refresh rotation."""

from __future__ import annotations

import base64
import json
import threading
import uuid
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Literal
from unittest.mock import patch

import pytest

from penguin_pytest.api import (
    REQUIRED_JWT_CLAIMS,
    AuthMatrixCase,
    AuthTenancySuite,
    EphemeralJwtFactory,
    HttpClient,
    scope_allows,
)
from penguin_pytest.core import CheckStatus


class _AuthState:
    def __init__(self, jwt_factory: EphemeralJwtFactory, tenant_a: str) -> None:
        self.jwt = jwt_factory
        self.tenant_a = tenant_a
        self.valid_refresh: set[str] = {"r-initial"}
        self.revoked_chains: set[str] = set()
        self.chain_map: dict[str, str] = {"r-initial": "chain-1"}
        self.revoked_access: set[str] = set()
        self.token_to_chain: dict[str, str] = {}
        self.leak_pii = False
        self.extra_field = False
        self.honor_role_spoof = False
        self.ignore_tenant_mismatch = False
        self.return_empty_list = False
        self.return_bad_json = False
        self.allow_refresh_replay = False


def _make_handler(state: _AuthState) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: Any) -> None:
            raw = (
                b"{not-json"
                if state.return_bad_json and code == 200
                else json.dumps(payload).encode("utf-8")
            )
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            return json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

        def _authorize(self, required_scope: str) -> tuple[int, dict[str, Any] | None]:
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                return 401, None
            token = auth.removeprefix("Bearer ").strip()
            if token in state.revoked_access:
                return 401, None
            try:
                claims = state.jwt.verify(token)
            except ValueError:
                return 401, None
            if not claims.get("tenant"):
                return 403, None
            hdr_tenant = self.headers.get("X-Tenant-ID")
            if hdr_tenant and hdr_tenant != claims["tenant"] and not state.ignore_tenant_mismatch:
                return 403, None
            if "tenant_id=" in self.path and f"tenant_id={claims['tenant']}" not in self.path:
                return 403, None
            scopes = str(claims.get("scope", "")).split()
            if state.honor_role_spoof and "admin" in claims.get("roles", []):
                return 200, claims
            if not scope_allows(scopes, required_scope):
                return 403, None
            return 200, claims

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/api/v1/items":
                code, _ = self._authorize("items:read")
                if code != 200:
                    self._send_json(code, {"error": "denied"})
                    return
                if state.return_empty_list:
                    self._send_json(200, [])
                    return
                item: dict[str, Any] = {"public_id": str(uuid.uuid4()), "name": "widget"}
                if state.leak_pii:
                    item["email"] = "alice@example.com"
                if state.extra_field:
                    item["internal_pk"] = 42
                self._send_json(200, item)
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            body = self._read_json()
            if path == "/api/v1/auth/refresh":
                tok = str(body.get("refresh_token", ""))
                chain = state.chain_map.get(tok)
                if chain and chain in state.revoked_chains:
                    self._send_json(401, {"error": "revoked"})
                    return
                if tok not in state.valid_refresh:
                    if chain and not state.allow_refresh_replay:
                        state.revoked_chains.add(chain)
                        for access_tok, a_chain in state.token_to_chain.items():
                            if a_chain == chain:
                                state.revoked_access.add(access_tok)
                    self._send_json(401, {"error": "reused"})
                    return
                state.valid_refresh.discard(tok)
                new_refresh = f"r-{uuid.uuid4().hex}"
                new_access = state.jwt.mint_bundle("viewer", tenant=state.tenant_a)
                state.valid_refresh.add(new_refresh)
                assert chain is not None
                state.chain_map[new_refresh] = chain
                state.token_to_chain[new_access] = chain
                self._send_json(
                    200,
                    {"refresh_token": new_refresh, "access_token": new_access},
                )
                return

            code, claims = self._authorize("items:write")
            if code != 200 or claims is None:
                self._send_json(code, {"error": "denied"})
                return
            if "tenant_id" in body and body["tenant_id"] != claims["tenant"]:
                self._send_json(403, {"error": "tenant spoof"})
                return
            self._send_json(200, {"public_id": str(uuid.uuid4()), "name": "created"})

    return _Handler


@pytest.fixture
def auth_server() -> Generator[tuple[str, EphemeralJwtFactory, _AuthState, str, str]]:
    tenant_a = str(uuid.uuid4())
    tenant_b = str(uuid.uuid4())
    factory = EphemeralJwtFactory(algorithm="HS256")
    state = _AuthState(factory, tenant_a)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", factory, state, tenant_a, tenant_b
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _b64url_len(value: str) -> int:
    padding = "=" * (-len(value) % 4)
    return len(base64.urlsafe_b64decode(value + padding))


def test_ephemeral_jwt_factory_hs256_ecc_and_mldsa() -> None:
    now = {"t": 1_700_000_000.0}
    hs = EphemeralJwtFactory(algorithm="HS256", clock_fn=lambda: now["t"])
    tok = hs.mint_bundle("admin", teams=("t1",))
    claims = hs.verify(tok)
    for key in REQUIRED_JWT_CLAIMS:
        assert key in claims
    assert hs.algorithm == "HS256"
    assert hs.issuer == "https://auth.penguintech.test"
    assert hs.audience == "penguintech-api"
    assert hs.kid
    assert "secret" not in repr(hs).lower()
    with pytest.raises(ValueError, match="JWKS"):
        hs.jwks()

    ec_cases: tuple[tuple[Literal["ES384", "ES512"], str, int], ...] = (
        ("ES384", "P-384", 48),
        ("ES512", "P-521", 66),
    )
    for ec_alg, expected_crv, coord_size in ec_cases:
        ec_factory = EphemeralJwtFactory(algorithm=ec_alg, clock_fn=lambda: now["t"])
        ec_tok = ec_factory.mint(scopes=("items:read",))
        assert ec_factory.verify(ec_tok)["scope"] == "items:read"
        jwks = ec_factory.jwks()
        jwk = jwks["keys"][0]
        assert jwk["kty"] == "EC"
        assert jwk["crv"] == expected_crv
        assert jwk["alg"] == ec_alg
        assert jwk["use"] == "sig"
        assert _b64url_len(jwk["x"]) == coord_size
        assert _b64url_len(jwk["y"]) == coord_size
        assert _b64url_len(ec_tok.rsplit(".", 1)[1]) == coord_size * 2
        with pytest.raises(ValueError, match="signature"):
            ec_factory.verify(ec_tok[:-4] + "AAAA")
        with pytest.raises(ValueError, match=f"{coord_size * 2} raw bytes"):
            ec_factory.verify(ec_tok.rsplit(".", 1)[0] + ".AQID")

    pqc_cases: tuple[tuple[Literal["ML-DSA-65", "ML-DSA-87"], int], ...] = (
        ("ML-DSA-65", 1952),
        ("ML-DSA-87", 2592),
    )
    for pqc_alg, expected_pub_len in pqc_cases:
        pqc_factory = EphemeralJwtFactory(algorithm=pqc_alg, clock_fn=lambda: now["t"])
        pqc_tok = pqc_factory.mint(scopes=("items:write",))
        assert pqc_factory.verify(pqc_tok)["scope"] == "items:write"
        jwks = pqc_factory.jwks()
        jwk = jwks["keys"][0]
        assert jwk["kty"] == "AKP"
        assert jwk["alg"] == pqc_alg
        assert jwk["kid"] == pqc_factory.kid
        assert jwk["use"] == "sig"
        assert _b64url_len(jwk["pub"]) == expected_pub_len
        with pytest.raises(ValueError, match="signature"):
            pqc_factory.verify(pqc_tok[:-4] + "AAAA")
        with pytest.raises(ValueError, match="signature"):
            pqc_factory.verify(pqc_tok.rsplit(".", 1)[0] + ".AQID")

    with pytest.raises(ValueError, match="expired"):
        hs.verify(hs.mint_expired())
    with pytest.raises(ValueError, match="algorithm"):
        hs.verify(hs.mint(alg_override="none"))
    with pytest.raises(ValueError, match="Malformed"):
        hs.verify(hs.mint_malformed())
    with pytest.raises(ValueError, match="issuer"):
        hs.verify(tok, expected_issuer="https://other.test")
    with pytest.raises(ValueError, match="audience"):
        hs.verify(tok, expected_audience="other-api")
    with pytest.raises(ValueError, match="exp"):
        hs.verify(hs.mint(omit_claims=("exp",)))
    with pytest.raises(ValueError, match="Unknown scope bundle"):
        hs.mint_bundle("superuser")
    with pytest.raises(ValueError, match="Unsupported"):
        EphemeralJwtFactory(algorithm="ES256")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Unsupported"):
        EphemeralJwtFactory(algorithm="RS256")  # type: ignore[arg-type]

    for missing_alg in ("ES384", "ML-DSA-65"):
        with (
            patch(
                "penguin_pytest.api.auth_tenancy.importlib.import_module",
                side_effect=ModuleNotFoundError("cryptography"),
            ),
            pytest.raises(RuntimeError, match="cryptography"),
        ):
            EphemeralJwtFactory(algorithm=missing_alg)


def test_scope_allows_and_full_auth_matrix(
    auth_server: tuple[str, EphemeralJwtFactory, _AuthState, str, str],
) -> None:
    base_url, factory, _state, tenant_a, tenant_b = auth_server
    assert scope_allows(("items:read",), "items:read") is True
    assert scope_allows(("*:write",), "items:write") is True
    assert scope_allows(("plain",), "plain") is True
    assert scope_allows(("*:read",), "items:write") is False

    suite = AuthTenancySuite(
        HttpClient(base_url, environ={}),
        factory,
        tenant_a=tenant_a,
        tenant_b=tenant_b,
    )
    cases = [
        AuthMatrixCase(
            name="list_items",
            method="GET",
            path="/api/v1/items",
            required_scope="items:read",
            expected_fields=("public_id", "name"),
        ),
        AuthMatrixCase(
            name="create_item",
            method="POST",
            path="/api/v1/items",
            required_scope="items:write",
            json_body={"name": "x"},
            expected_fields=("public_id", "name"),
        ),
    ]
    report = suite.run_matrix("POST", "/api/v1/items", cases, tenant_body_key="tenant_id")
    assert report.passed is True
    assert report.total_items_checked >= 15

    refresh_res = suite.check_refresh_token_rotation(
        "/api/v1/auth/refresh",
        initial_refresh_token="r-initial",
        access_check_path="/api/v1/items",
    )
    assert refresh_res.passed is True
    assert refresh_res.items_checked == 4

    dto_res = suite.check_response_dto(
        "GET",
        "/api/v1/items",
        expected_fields=("public_id", "name"),
    )
    assert dto_res.passed is True


def test_auth_tenancy_failure_branches(
    auth_server: tuple[str, EphemeralJwtFactory, _AuthState, str, str],
) -> None:
    base_url, factory, state, tenant_a, tenant_b = auth_server
    suite = AuthTenancySuite(
        HttpClient(base_url, environ={}),
        factory,
        tenant_a=tenant_a,
        tenant_b=tenant_b,
    )
    with pytest.raises(ValueError, match="distinct"):
        AuthTenancySuite(
            HttpClient(base_url, environ={}), factory, tenant_a=tenant_a, tenant_b=tenant_a
        )

    assert suite.check_scope_matrix([]).status is CheckStatus.FAIL
    case = AuthMatrixCase(
        name="list",
        method="GET",
        path="/api/v1/items",
        required_scope="items:read",
        expected_fields=("public_id", "name"),
    )
    assert suite.check_scope_matrix([case], bundles={}).status is CheckStatus.FAIL

    state.ignore_tenant_mismatch = True
    assert (
        suite.check_tenant_isolation("POST", "/api/v1/items", tenant_body_key="tenant_id").status
        is CheckStatus.FAIL
    )
    state.ignore_tenant_mismatch = False

    state.honor_role_spoof = True
    assert suite.check_scope_matrix([case]).status is CheckStatus.FAIL
    state.honor_role_spoof = False

    state.extra_field = True
    assert suite.check_scope_matrix([case]).status is CheckStatus.FAIL
    assert (
        suite.check_response_dto(
            "GET", "/api/v1/items", expected_fields=("public_id", "name")
        ).status
        is CheckStatus.FAIL
    )
    state.extra_field = False

    state.leak_pii = True
    assert (
        suite.check_response_dto(
            "GET", "/api/v1/items", expected_fields=("public_id", "name", "email")
        ).status
        is CheckStatus.FAIL
    )
    state.leak_pii = False

    state.return_empty_list = True
    empty_res = suite.check_response_dto(
        "GET", "/api/v1/items", expected_fields=("public_id", "name")
    )
    assert empty_res.status is CheckStatus.FAIL
    assert empty_res.items_checked == 0
    state.return_empty_list = False

    state.return_bad_json = True
    assert suite.check_scope_matrix([case]).status is CheckStatus.FAIL
    state.return_bad_json = False

    assert (
        suite.check_response_dto("GET", "/api/v1/missing", expected_fields=("public_id",)).status
        is CheckStatus.FAIL
    )
    assert suite.check_invalid_tokens("GET", "/api/v1/missing").status is CheckStatus.FAIL
    assert (
        suite.check_refresh_token_rotation(
            "/api/v1/auth/refresh",
            initial_refresh_token="bad",
        ).status
        is CheckStatus.FAIL
    )
    with pytest.raises(ValueError, match="empty"):
        suite.check_refresh_token_rotation("/api/v1/auth/refresh", initial_refresh_token="")

    # Additional JWT decoding & refresh-rotation edge branches for coverage.
    with pytest.raises(ValueError, match="encoding"):
        factory.verify("!!!.!!!.!!!")
    with pytest.raises(ValueError, match="JSON objects"):
        factory.verify("W10.W10.sig")
    with pytest.raises(ValueError, match="Malformed"):
        factory.verify("eyJhbGciOiJIUzI1NiJ9.e30.")
    with pytest.raises(ValueError, match="signature"):
        factory.verify(factory.mint()[:-4] + "AAAA")

    state.allow_refresh_replay = True
    state.valid_refresh.add("r-replay")
    state.chain_map["r-replay"] = "chain-2"
    replay_fail = suite.check_refresh_token_rotation(
        "/api/v1/auth/refresh",
        initial_refresh_token="r-replay",
    )
    assert replay_fail.status is CheckStatus.FAIL
    state.allow_refresh_replay = False

    state.valid_refresh.add("r-good")
    state.chain_map["r-good"] = "chain-3"
    state.revoked_chains.clear()
    with patch.object(
        suite._client,
        "post",
        return_value=type(
            "R",
            (),
            {
                "status_code": 200,
                "duration_ms": 1.0,
                "json": lambda self: {"refresh_token": "r-good", "access_token": ""},
            },
        )(),
    ):
        reused = suite.check_refresh_token_rotation(
            "/api/v1/auth/refresh",
            initial_refresh_token="r-good",
        )
        assert reused.status is CheckStatus.FAIL
        assert "reused" in reused.message
        assert "access_token" in reused.message
