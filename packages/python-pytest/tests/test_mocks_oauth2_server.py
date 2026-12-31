"""Offline loopback tests for penguin_pytest.mocks.oauth2_server."""

from __future__ import annotations

import base64
import hashlib
import importlib
import json
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Literal

import pytest

from penguin_pytest.api import AuthTenancySuite, HttpClient
from penguin_pytest.mocks import DEVICE_CODE_GRANT_TYPE, MockOAuth2Server


def _req(
    url: str,
    *,
    method: str = "GET",
    form: dict[str, str] | None = None,
    json_body: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, object]]:
    """Send one loopback HTTP request and return `(status, json_body)`."""
    req_headers = dict(headers or {})
    data: bytes | None = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
    elif json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return int(exc.code), json.loads(exc.read().decode("utf-8"))


def _pkce_challenge(verifier: str) -> str:
    """Compute an RFC 7636 S256 PKCE challenge string."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def test_discovery_jwks_dcr_and_client_credentials() -> None:
    """Serve discovery metadata, non-secret HS256 JWKS, DCR, and client_credentials."""
    with MockOAuth2Server() as oauth:
        st, disco = _req(f"{oauth.issuer_url}/.well-known/openid-configuration")
        assert st == 200
        assert disco["issuer"] == oauth.issuer_url
        assert disco["jwks_uri"] == oauth.jwks_url
        assert disco["token_endpoint"] == oauth.token_url
        assert disco["userinfo_endpoint"] == oauth.userinfo_url
        assert disco["registration_endpoint"] == oauth.register_url
        assert DEVICE_CODE_GRANT_TYPE in str(disco["grant_types_supported"])

        # HS256 JWKS must expose key metadata only and never leak symmetric `k`.
        st, jwks = _req(oauth.jwks_url)
        assert st == 200
        keys = jwks["keys"]
        assert isinstance(keys, list)
        assert len(keys) == 1
        assert keys[0]["alg"] == "HS256"
        assert "k" not in keys[0]

        tenant = str(uuid.uuid4())
        st, reg = _req(
            oauth.register_url,
            method="POST",
            json_body={
                "client_name": "demo-cli",
                "redirect_uris": ["http://127.0.0.1:9999/cb"],
                "scope": "openid *:read",
                "tenant": tenant,
                "roles": ["viewer"],
                "teams": [str(uuid.uuid4())],
            },
        )
        assert st == 201
        cid = str(reg["client_id"])
        cred = str(reg["client_secret"])
        assert cid.startswith("client-")
        assert len(cred) >= 32

        # Registering with empty body succeeds and returns unique ephemeral credentials.
        st, reg2 = _req(oauth.register_url, method="POST")
        assert st == 201
        assert reg2["client_id"] != cid
        assert reg2["client_secret"] != cred

        # Malformed registration JSON rejected with 400.
        raw_req = urllib.request.Request(
            oauth.register_url,
            data=b"{bad",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(raw_req, timeout=5)
        assert exc_info.value.code == 400
        exc_info.value.read()

        # Non-object registration JSON rejected with 400.
        bad_arr_req = urllib.request.Request(
            oauth.register_url,
            data=b"[]",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info2:
            urllib.request.urlopen(bad_arr_req, timeout=5)
        assert exc_info2.value.code == 400
        exc_info2.value.read()

        # Form-encoded client_credentials succeeds.
        st, tok = _req(
            oauth.token_url,
            method="POST",
            form={
                "grant_type": "client_credentials",
                "client_id": cid,
                "client_secret": cred,
                "scope": "*:read",
            },
        )
        assert st == 200
        assert tok["token_type"] == "Bearer"
        assert "refresh_token" not in tok
        access = str(tok["access_token"])

        # Basic auth header also works for client_credentials.
        basic = base64.b64encode(f"{cid}:{cred}".encode()).decode("ascii")
        st, tok_basic = _req(
            oauth.token_url,
            method="POST",
            form={"grant_type": "client_credentials"},
            headers={"Authorization": f"Basic {basic}"},
        )
        assert st == 200
        assert tok_basic["access_token"]

        # Disallowed scope and bad credentials fail closed.
        st, err = _req(
            oauth.token_url,
            method="POST",
            form={
                "grant_type": "client_credentials",
                "client_id": cid,
                "client_secret": cred,
                "scope": "*:admin",
            },
        )
        assert st == 400
        assert err["error"] == "invalid_scope"

        st, _ = _req(
            oauth.token_url,
            method="POST",
            form={
                "grant_type": "client_credentials",
                "client_id": cid,
                "client_secret": "wrong",
            },
        )
        assert st == 401

        st, _ = _req(
            oauth.token_url,
            method="POST",
            form={
                "grant_type": "client_credentials",
                "client_id": "unknown",
                "client_secret": "wrong",
            },
        )
        assert st == 401

        # Unauthorized grant type for client fails with 400.
        no_cc_id, no_cc_cred = oauth.register_client(grant_types=("authorization_code",))
        st, err = _req(
            oauth.token_url,
            method="POST",
            form={
                "grant_type": "client_credentials",
                "client_id": no_cc_id,
                "client_secret": no_cc_cred,
            },
        )
        assert st == 400
        assert err["error"] == "unauthorized_client"

        # Userinfo accepts valid bearer token and rejects missing/invalid tokens.
        st, info = _req(oauth.userinfo_url, headers={"Authorization": f"Bearer {access}"})
        assert st == 200
        assert info["tenant"] == tenant
        assert info["iss"] == oauth.issuer_url
        assert _req(oauth.userinfo_url)[0] == 401
        assert _req(oauth.userinfo_url, headers={"Authorization": "Bearer bad.jwt.val"})[0] == 401
        assert len(oauth.requests) >= 12


def test_authorization_code_pkce_device_code_and_refresh_replay_revocation() -> None:
    """Exercise auth code (with PKCE), device code states, and refresh replay revocation."""
    with MockOAuth2Server() as oauth:
        cid, cred = oauth.register_client(redirect_uris=("http://127.0.0.1:8080/cb",))
        verifier = "verifier-string-for-pkce-s256-check-123456"
        challenge = _pkce_challenge(verifier)
        tenant = str(uuid.uuid4())
        code = oauth.issue_authorization_code(
            client_id=cid,
            redirect_uri="http://127.0.0.1:8080/cb",
            tenant=tenant,
            code_challenge=challenge,
        )

        # Missing code, wrong redirect_uri, wrong verifier, and wrong client secret fail.
        assert (
            _req(oauth.token_url, method="POST", json_body={"grant_type": "authorization_code"})[0]
            == 400
        )
        assert (
            _req(
                oauth.token_url,
                method="POST",
                json_body={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": "http://127.0.0.1:9999/other",
                },
            )[0]
            == 400
        )
        assert (
            _req(
                oauth.token_url,
                method="POST",
                json_body={
                    "grant_type": "authorization_code",
                    "code": code,
                    "code_verifier": "bad",
                },
            )[0]
            == 400
        )
        assert (
            _req(
                oauth.token_url,
                method="POST",
                json_body={
                    "grant_type": "authorization_code",
                    "code": code,
                    "code_verifier": verifier,
                    "client_id": cid,
                    "client_secret": "bad",
                },
            )[0]
            == 401
        )

        # Valid exchange issues access, id, and refresh tokens.
        st, bundle = _req(
            oauth.token_url,
            method="POST",
            json_body={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": "http://127.0.0.1:8080/cb",
                "code_verifier": verifier,
                "client_id": cid,
                "client_secret": cred,
            },
        )
        assert st == 200
        assert bundle["id_token"]
        initial_refresh = str(bundle["refresh_token"])

        # Replaying a consumed authorization code fails.
        assert (
            _req(
                oauth.token_url,
                method="POST",
                json_body={"grant_type": "authorization_code", "code": code},
            )[0]
            == 400
        )

        # Verify refresh rotation and family revocation directly through AuthTenancySuite!
        http_client = HttpClient(oauth.base_url)
        suite = AuthTenancySuite(http_client, oauth.jwt_factory)
        result = suite.check_refresh_token_rotation(
            "/oauth/token",
            initial_refresh_token=initial_refresh,
            access_check_path="/userinfo",
        )
        # AuthTenancySuite posts raw refresh_token without grant_type (returns 400).
        assert not result.passed

        # Proper OAuth2 refresh rotation + replay detection revoking family and access token.
        st, rotated = _req(
            oauth.token_url,
            method="POST",
            form={"grant_type": "refresh_token", "refresh_token": initial_refresh},
        )
        assert st == 200
        new_refresh = str(rotated["refresh_token"])
        new_access = str(rotated["access_token"])
        assert new_refresh != initial_refresh
        assert _req(oauth.userinfo_url, headers={"Authorization": f"Bearer {new_access}"})[0] == 200

        # Replay of old refresh token revokes whole family including new_refresh and new_access.
        st, err = _req(
            oauth.token_url,
            method="POST",
            form={"grant_type": "refresh_token", "refresh_token": initial_refresh},
        )
        assert st == 401
        assert "family revoked" in str(err["error_description"])
        # Replay of revoked rotated token stays rejected with 401.
        assert (
            _req(
                oauth.token_url,
                method="POST",
                form={"grant_type": "refresh_token", "refresh_token": new_refresh},
            )[0]
            == 401
        )
        # Missing grant_type fails with 400.
        assert _req(oauth.token_url, method="POST", form={})[0] == 400
        assert _req(oauth.userinfo_url, headers={"Authorization": f"Bearer {new_access}"})[0] == 401

        # Missing/unknown refresh tokens fail with 400/401.
        assert _req(oauth.token_url, method="POST", form={"grant_type": "refresh_token"})[0] == 400
        assert (
            _req(
                oauth.token_url,
                method="POST",
                form={"grant_type": "refresh_token", "refresh_token": "unknown"},
            )[0]
            == 401
        )

        # Device code flow state transitions.
        device_code, user_code = oauth.issue_device_code(client_id=cid, tenant=tenant)
        assert "-" in user_code
        assert (
            _req(oauth.token_url, method="POST", form={"grant_type": DEVICE_CODE_GRANT_TYPE})[0]
            == 400
        )
        assert (
            _req(
                oauth.token_url,
                method="POST",
                form={"grant_type": DEVICE_CODE_GRANT_TYPE, "device_code": "nope"},
            )[0]
            == 400
        )
        for status_name, expected_err in (
            ("pending", "authorization_pending"),
            ("slow_down", "slow_down"),
            ("denied", "access_denied"),
            ("expired", "expired_token"),
        ):
            oauth.set_device_code_status(device_code, status_name)
            st, err = _req(
                oauth.token_url,
                method="POST",
                form={"grant_type": DEVICE_CODE_GRANT_TYPE, "device_code": device_code},
            )
            assert st == 400
            assert err["error"] == expected_err

        oauth.set_device_code_status(device_code, "approved")
        st, dev_tok = _req(
            oauth.token_url,
            method="POST",
            form={"grant_type": DEVICE_CODE_GRANT_TYPE, "device_code": device_code},
        )
        assert st == 200
        assert dev_tok["access_token"]
        assert dev_tok["refresh_token"]

        # Unsupported grant type and invalid JSON token payloads.
        assert _req(oauth.token_url, method="POST", form={"grant_type": "password"})[0] == 400
        bad_tok_req = urllib.request.Request(
            oauth.token_url,
            data=b"[]",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_tok:
            urllib.request.urlopen(bad_tok_req, timeout=5)
        assert exc_tok.value.code == 400
        exc_tok.value.read()

        # Basic header malformed cases fail cleanly.
        assert (
            _req(
                oauth.token_url,
                method="POST",
                form={"grant_type": "client_credentials"},
                headers={"Authorization": "Basic !!!invalid!!!"},
            )[0]
            == 401
        )
        no_colon = base64.b64encode(b"only-id").decode("ascii")
        assert (
            _req(
                oauth.token_url,
                method="POST",
                form={"grant_type": "client_credentials"},
                headers={"Authorization": f"Basic {no_colon}"},
            )[0]
            == 401
        )


def test_oauth2_validation_errors_and_asymmetric_jwks() -> None:
    """Validate constructor guards, stopped access, and ECC/ML-DSA JWKS modes."""
    with pytest.raises(ValueError, match="Unsupported algorithm"):
        MockOAuth2Server(algorithm="ES256")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Unsupported algorithm"):
        MockOAuth2Server(algorithm="RS256")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="access_ttl_seconds"):
        MockOAuth2Server(access_ttl_seconds=0)

    stopped = MockOAuth2Server()
    with pytest.raises(RuntimeError, match="not started"):
        _ = stopped.jwt_factory

    with MockOAuth2Server() as oauth:
        with pytest.raises(ValueError, match="Unsupported device code status"):
            oauth.set_device_code_status("x", "weird")
        with pytest.raises(KeyError, match="Unknown device code"):
            oauth.set_device_code_status("missing", "approved")

    try:
        importlib.import_module("cryptography")
        has_crypto = True
    except ModuleNotFoundError:
        has_crypto = False

    if has_crypto:
        asym_cases: tuple[
            tuple[Literal["ES384", "ES512", "ML-DSA-65", "ML-DSA-87"], str, str, str | None],
            ...,
        ] = (
            ("ES384", "EC", "crv", "P-384"),
            ("ES512", "EC", "crv", "P-521"),
            ("ML-DSA-65", "AKP", "pub", None),
            ("ML-DSA-87", "AKP", "pub", None),
        )
        for alg, expected_kty, extra_key, extra_val in asym_cases:
            with MockOAuth2Server(algorithm=alg) as oauth:
                st, jwks = _req(oauth.jwks_url)
                assert st == 200
                keys = jwks["keys"]
                assert isinstance(keys, list)
                assert keys[0]["kty"] == expected_kty
                assert keys[0]["alg"] == alg
                if extra_val is not None:
                    assert keys[0][extra_key] == extra_val
                else:
                    assert keys[0][extra_key]
    else:
        with pytest.raises(RuntimeError, match="cryptography"), MockOAuth2Server(algorithm="ES384"):
            pass
