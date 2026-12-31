"""Authentication, OIDC scope-matrix, tenant-isolation, and DTO boundary tests.

Generates ephemeral in-memory signing keys per test run (zero hardcoded
secrets), enforces scope-only authorization (never role-name branching), tests
refresh-token rotation/reuse revocation, and validates exact DTO field shapes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib
import json
import secrets
import time
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from penguin_pytest.api.http_client import HttpClient
from penguin_pytest.core.assertions import assert_exact_fields, assert_no_pii_leak
from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport

STANDARD_SCOPE_BUNDLES: dict[str, frozenset[str]] = {
    "admin": frozenset(
        {"*:read", "*:write", "*:admin", "*:delete", "settings:write", "users:admin"}
    ),
    "maintainer": frozenset({"*:read", "*:write", "teams:read", "reports:read", "analytics:read"}),
    "viewer": frozenset({"*:read"}),
}
REQUIRED_JWT_CLAIMS: tuple[str, ...] = (
    "sub",
    "iss",
    "aud",
    "iat",
    "exp",
    "scope",
    "tenant",
    "teams",
    "roles",
)


def _b64url_encode(data: bytes) -> str:
    """Encode raw bytes into unpadded base64url JWT text."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    """Decode unpadded base64url JWT text back into raw bytes."""
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


JwtAlgorithm = Literal["HS256", "ES384", "ES512", "ML-DSA-65", "ML-DSA-87"]
_SUPPORTED_JWT_ALGORITHMS: tuple[JwtAlgorithm, ...] = (
    "HS256",
    "ES384",
    "ES512",
    "ML-DSA-65",
    "ML-DSA-87",
)
_EC_CURVE_PARAMS: dict[str, tuple[str, str, int, str]] = {
    "ES384": ("SECP384R1", "SHA384", 48, "P-384"),
    "ES512": ("SECP521R1", "SHA512", 66, "P-521"),
}
_MLDSA_KEY_CLASSES: dict[str, str] = {
    "ML-DSA-65": "MLDSA65PrivateKey",
    "ML-DSA-87": "MLDSA87PrivateKey",
}


def _load_cryptography_ec() -> tuple[Any, Any, Any, Any]:
    """Import optional cryptography EC helpers lazily for ES384/ES512 support."""
    try:
        ec = importlib.import_module("cryptography.hazmat.primitives.asymmetric.ec")
        utils = importlib.import_module("cryptography.hazmat.primitives.asymmetric.utils")
        hashes = importlib.import_module("cryptography.hazmat.primitives.hashes")
        exc_mod = importlib.import_module("cryptography.exceptions")
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Optional dependency 'cryptography' is required for ES384/ES512 signing"
        ) from exc
    return ec, utils, hashes, exc_mod


def _load_cryptography_mldsa() -> tuple[Any, Any]:
    """Import optional cryptography ML-DSA helpers lazily for ML-DSA-65/87 support."""
    try:
        mldsa = importlib.import_module("cryptography.hazmat.primitives.asymmetric.mldsa")
        exc_mod = importlib.import_module("cryptography.exceptions")
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Optional dependency 'cryptography' is required for ML-DSA-65/87 signing"
        ) from exc
    return mldsa, exc_mod


def scope_allows(granted_scopes: Collection[str], required_scope: str) -> bool:
    """Evaluate OIDC scope authorization with wildcard prefix matching.

    Matches exact `resource:action` scopes or `*:action` / `*:*` wildcards and
    never inspects role names.
    """
    if ":" not in required_scope:
        return required_scope in granted_scopes
    _, action = required_scope.rsplit(":", 1)
    return (
        required_scope in granted_scopes
        or f"*:{action}" in granted_scopes
        or "*:*" in granted_scopes
        or "*" in granted_scopes
    )


class EphemeralJwtFactory:
    """In-memory JWT factory using fresh per-run HS256 secret or PQC/ECC keypair.

    Supports HS256, ES384 (P-384), ES512 (P-521), ML-DSA-65, and ML-DSA-87
    (rejecting ES256 and weaker algorithms) while exporting public JWKS documents.
    """

    def __init__(
        self,
        *,
        algorithm: Literal["HS256", "ES384", "ES512", "ML-DSA-65", "ML-DSA-87"] = "HS256",
        issuer: str = "https://auth.penguintech.test",
        audience: str = "penguintech-api",
        kid: str | None = None,
        clock_fn: Callable[[], float] = time.time,
    ) -> None:
        """Generate fresh ephemeral key material matching the chosen algorithm."""
        if algorithm not in _SUPPORTED_JWT_ALGORITHMS:
            allowed = ", ".join(repr(a) for a in _SUPPORTED_JWT_ALGORITHMS)
            raise ValueError(f"Unsupported JWT algorithm {algorithm!r}; use one of {allowed}")
        self._algorithm: JwtAlgorithm = algorithm
        self._issuer = issuer
        self._audience = audience
        self._kid = kid or secrets.token_hex(8)
        self._clock_fn = clock_fn
        self._hs_secret: bytes | None = None
        self._ec_private_key: Any = None
        self._mldsa_private_key: Any = None

        if algorithm == "HS256":
            self._hs_secret = secrets.token_bytes(32)
        elif algorithm in _EC_CURVE_PARAMS:
            ec, _, _, _ = _load_cryptography_ec()
            curve_name = _EC_CURVE_PARAMS[algorithm][0]
            self._ec_private_key = ec.generate_private_key(getattr(ec, curve_name)())
        else:
            mldsa, _ = _load_cryptography_mldsa()
            cls_name = _MLDSA_KEY_CLASSES[algorithm]
            self._mldsa_private_key = getattr(mldsa, cls_name).generate()

    @property
    def algorithm(self) -> str:
        """Return the configured JWS signing algorithm."""
        return self._algorithm

    @property
    def issuer(self) -> str:
        """Return the issuer claim stamped onto minted tokens."""
        return self._issuer

    @property
    def audience(self) -> str:
        """Return the audience claim stamped onto minted tokens."""
        return self._audience

    @property
    def kid(self) -> str:
        """Return the key ID placed in JWT headers."""
        return self._kid

    def __repr__(self) -> str:
        """Return a redacted summary without exposing key material."""
        return (
            f"EphemeralJwtFactory(algorithm={self._algorithm!r}, "
            f"issuer={self._issuer!r}, audience={self._audience!r}, kid={self._kid!r})"
        )

    def _sign_bytes(self, signing_input: bytes) -> bytes:
        """Sign ASCII header.payload bytes with the factory's ephemeral key."""
        if self._algorithm == "HS256":
            secret = self._hs_secret
            if secret is None:
                raise RuntimeError("HS256 secret is unavailable")
            return hmac.new(secret, signing_input, hashlib.sha256).digest()
        if self._algorithm in _EC_CURVE_PARAMS:
            _, hash_name, coord_size, _ = _EC_CURVE_PARAMS[self._algorithm]
            ec, utils, hashes, _ = _load_cryptography_ec()
            der_sig = self._ec_private_key.sign(
                signing_input, ec.ECDSA(getattr(hashes, hash_name)())
            )
            r_int, s_int = utils.decode_dss_signature(der_sig)
            return bytes(r_int.to_bytes(coord_size, "big") + s_int.to_bytes(coord_size, "big"))
        return bytes(self._mldsa_private_key.sign(signing_input))

    def mint(
        self,
        *,
        sub: str | None = None,
        tenant: str | None = None,
        scopes: Collection[str] = ("*:read",),
        roles: Collection[str] = (),
        teams: Collection[str] = (),
        ttl_seconds: int = 3600,
        extra_claims: Mapping[str, Any] | None = None,
        omit_claims: Collection[str] = (),
        issued_at: int | None = None,
        expires_at: int | None = None,
        alg_override: str | None = None,
    ) -> str:
        """Mint a signed JWT (or unsigned alg=none token for negative tests)."""
        now = int(self._clock_fn()) if issued_at is None else issued_at
        exp = now + ttl_seconds if expires_at is None else expires_at
        claims: dict[str, Any] = {
            "sub": sub if sub is not None else str(uuid.uuid4()),
            "iss": self._issuer,
            "aud": self._audience,
            "iat": now,
            "exp": exp,
            "scope": " ".join(scopes),
            "tenant": tenant if tenant is not None else str(uuid.uuid4()),
            "teams": list(teams),
            "roles": list(roles),
        }
        if extra_claims:
            claims.update(extra_claims)
        for key in omit_claims:
            claims.pop(key, None)

        alg = self._algorithm if alg_override is None else alg_override
        header = {"alg": alg, "typ": "JWT", "kid": self._kid}
        encoded_header = _b64url_encode(
            json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        encoded_payload = _b64url_encode(
            json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        signing_input = f"{encoded_header}.{encoded_payload}".encode("ascii")
        if alg.lower() == "none":
            return f"{encoded_header}.{encoded_payload}."
        sig = _b64url_encode(self._sign_bytes(signing_input))
        return f"{encoded_header}.{encoded_payload}.{sig}"

    def mint_bundle(self, bundle: str, **kwargs: Any) -> str:
        """Mint a token carrying a standard OIDC scope bundle and matching role label."""
        if bundle not in STANDARD_SCOPE_BUNDLES:
            allowed = ", ".join(sorted(STANDARD_SCOPE_BUNDLES))
            raise ValueError(f"Unknown scope bundle {bundle!r}; expected one of {allowed}")
        return self.mint(
            scopes=sorted(STANDARD_SCOPE_BUNDLES[bundle]),
            roles=(bundle,),
            **kwargs,
        )

    def mint_expired(self, **kwargs: Any) -> str:
        """Mint an already-expired JWT for negative auth verification."""
        return self.mint(ttl_seconds=-60, **kwargs)

    def mint_malformed(self) -> str:
        """Return a structurally invalid JWT string for negative auth testing."""
        return "not.a.valid-jwt"

    def verify(
        self,
        token: str,
        *,
        expected_issuer: str | None = None,
        expected_audience: str | None = None,
        verify_exp: bool = True,
    ) -> dict[str, Any]:
        """Verify token algorithm, signature, issuer, audience, and expiration."""
        parts = token.split(".")
        if len(parts) != 3 or not parts[0] or not parts[1]:
            raise ValueError("Malformed JWT structure")
        header_raw, payload_raw, sig_raw = parts
        try:
            header = json.loads(_b64url_decode(header_raw).decode("utf-8"))
            claims = json.loads(_b64url_decode(payload_raw).decode("utf-8"))
        except Exception as exc:
            raise ValueError("Malformed JWT encoding") from exc
        if not isinstance(header, dict) or not isinstance(claims, dict):
            raise ValueError("JWT header and payload must be JSON objects")
        if header.get("alg") != self._algorithm:
            raise ValueError(
                f"JWT algorithm mismatch: expected {self._algorithm!r}, got {header.get('alg')!r}"
            )
        if not sig_raw:
            raise ValueError("Malformed JWT structure")
        try:
            signature = _b64url_decode(sig_raw)
        except Exception as exc:
            raise ValueError("Malformed JWT encoding") from exc

        signing_input = f"{header_raw}.{payload_raw}".encode("ascii")
        if self._algorithm == "HS256":
            expected_sig = self._sign_bytes(signing_input)
            if not hmac.compare_digest(signature, expected_sig):
                raise ValueError("JWT HS256 signature verification failed")
        elif self._algorithm in _EC_CURVE_PARAMS:
            _, hash_name, coord_size, _ = _EC_CURVE_PARAMS[self._algorithm]
            expected_len = coord_size * 2
            if len(signature) != expected_len:
                raise ValueError(
                    f"JWT {self._algorithm} signature must be {expected_len} raw bytes"
                )
            ec, utils, hashes, exc_mod = _load_cryptography_ec()
            r_int = int.from_bytes(signature[:coord_size], "big")
            s_int = int.from_bytes(signature[coord_size:], "big")
            der_sig = utils.encode_dss_signature(r_int, s_int)
            try:
                self._ec_private_key.public_key().verify(
                    der_sig,
                    signing_input,
                    ec.ECDSA(getattr(hashes, hash_name)()),
                )
            except exc_mod.InvalidSignature as exc:
                raise ValueError(f"JWT {self._algorithm} signature verification failed") from exc
        else:
            _, exc_mod = _load_cryptography_mldsa()
            try:
                self._mldsa_private_key.public_key().verify(signature, signing_input)
            except exc_mod.InvalidSignature as exc:
                raise ValueError(f"JWT {self._algorithm} signature verification failed") from exc

        want_iss = self._issuer if expected_issuer is None else expected_issuer
        want_aud = self._audience if expected_audience is None else expected_audience
        if claims.get("iss") != want_iss:
            raise ValueError(f"JWT issuer mismatch: {claims.get('iss')!r}")
        if claims.get("aud") != want_aud:
            raise ValueError(f"JWT audience mismatch: {claims.get('aud')!r}")
        if verify_exp:
            exp = claims.get("exp")
            if isinstance(exp, bool) or not isinstance(exp, int | float):
                raise ValueError("JWT missing numeric exp claim")
            if exp <= self._clock_fn():
                raise ValueError("JWT has expired")
        return claims

    def jwks(self) -> dict[str, Any]:
        """Export the public JWKS document for asymmetric ephemeral factories."""
        if self._algorithm == "HS256":
            raise ValueError("JWKS public keys are only valid for asymmetric JWT factories")
        if self._algorithm in _EC_CURVE_PARAMS:
            _, _, coord_size, crv = _EC_CURVE_PARAMS[self._algorithm]
            numbers = self._ec_private_key.public_key().public_numbers()
            return {
                "keys": [
                    {
                        "kty": "EC",
                        "crv": crv,
                        "kid": self._kid,
                        "use": "sig",
                        "alg": self._algorithm,
                        "x": _b64url_encode(numbers.x.to_bytes(coord_size, "big")),
                        "y": _b64url_encode(numbers.y.to_bytes(coord_size, "big")),
                    }
                ]
            }
        pub_raw = bytes(self._mldsa_private_key.public_key().public_bytes_raw())
        return {
            "keys": [
                {
                    "kty": "AKP",
                    "alg": self._algorithm,
                    "kid": self._kid,
                    "use": "sig",
                    "pub": _b64url_encode(pub_raw),
                }
            ]
        }


@dataclass(frozen=True)
class AuthMatrixCase:
    """One endpoint authorization contract evaluated across scope bundles.

    Declares the required OIDC scope, expected allowed/denied/unauthenticated
    HTTP status codes, and optional DTO field-set validation.
    """

    name: str
    method: str
    path: str
    required_scope: str
    expected_allowed_status: tuple[int, ...] = (200,)
    expected_denied_status: tuple[int, ...] = (403,)
    expected_unauth_status: tuple[int, ...] = (401,)
    json_body: dict[str, Any] | None = None
    params: dict[str, str] | None = None
    expected_fields: tuple[str, ...] | None = None
    check_pii: bool = True


class AuthTenancySuite:
    """Reusable auth, OIDC scope-matrix, tenancy, refresh, and DTO boundary suite.

    Verifies 401 rejection on invalid JWTs, hard tenant isolation (including
    body/query spoofing), scope-only authorization, rotating refresh-token
    revocation, and explicit response DTO field shapes without PII leaks.
    """

    def __init__(
        self,
        client: HttpClient,
        jwt_factory: EphemeralJwtFactory,
        *,
        tenant_header: str = "X-Tenant-ID",
        tenant_a: str | None = None,
        tenant_b: str | None = None,
    ) -> None:
        """Initialize the suite with distinct tenant UUIDs for isolation checks."""
        self._client = client
        self._jwt = jwt_factory
        self._tenant_header = tenant_header
        self._tenant_a = tenant_a or str(uuid.uuid4())
        self._tenant_b = tenant_b or str(uuid.uuid4())
        if self._tenant_a == self._tenant_b:
            raise ValueError("tenant_a and tenant_b must be distinct UUIDs")

    def _auth_headers(
        self,
        token: str | None,
        *,
        tenant_id: str | None = None,
    ) -> dict[str, str]:
        """Build Authorization and optional tenant headers for one probe call."""
        headers: dict[str, str] = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if tenant_id is not None:
            headers[self._tenant_header] = tenant_id
        return headers

    def check_invalid_tokens(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
    ) -> CheckResult:
        """Verify missing, malformed, expired, alg=none, and tenantless JWTs fail."""
        cases: list[tuple[str, str | None, tuple[int, ...]]] = [
            ("missing_jwt", None, (401,)),
            ("malformed_jwt", self._jwt.mint_malformed(), (401,)),
            ("expired_jwt", self._jwt.mint_expired(tenant=self._tenant_a), (401,)),
            (
                "alg_none_jwt",
                self._jwt.mint(tenant=self._tenant_a, alg_override="none"),
                (401,),
            ),
            (
                "missing_tenant_claim",
                self._jwt.mint(omit_claims=("tenant",)),
                (401, 403),
            ),
        ]
        failures: list[str] = []
        total_ms = 0.0
        for label, token, allowed_codes in cases:
            resp = self._client.request(
                method,
                path,
                headers=self._auth_headers(token),
                json_body=dict(json_body) if json_body is not None else None,
            )
            total_ms += resp.duration_ms
            if resp.status_code not in allowed_codes:
                failures.append(
                    f"{label} returned {resp.status_code}; expected {list(allowed_codes)}"
                )
        if failures:
            return CheckResult(
                name="invalid_tokens",
                status=CheckStatus.FAIL,
                items_checked=len(cases),
                message="; ".join(failures),
                details={"failures": failures},
                duration_ms=total_ms,
            )
        return CheckResult(
            name="invalid_tokens",
            status=CheckStatus.PASS,
            items_checked=len(cases),
            message=f"all {len(cases)} invalid-token cases rejected",
            duration_ms=total_ms,
        )

    def check_tenant_isolation(
        self,
        method: str,
        path: str,
        *,
        tenant_param: str = "tenant_id",
        tenant_body_key: str | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> CheckResult:
        """Verify tenant mismatch returns 403 and query/body spoofing is rejected.

        Includes a positive control request scoped to `tenant_a` so a broken
        endpoint returning 403 unconditionally cannot pass falsely.
        """
        token = self._jwt.mint_bundle("admin", tenant=self._tenant_a)
        failures: list[str] = []
        checked = 0
        total_ms = 0.0

        checked += 1
        base_body = dict(json_body) if json_body is not None else None
        ok_resp = self._client.request(
            method,
            path,
            headers=self._auth_headers(token, tenant_id=self._tenant_a),
            json_body=base_body,
        )
        total_ms += ok_resp.duration_ms
        if not 200 <= ok_resp.status_code < 300:
            failures.append(
                f"positive_control(tenant_a) returned {ok_resp.status_code}; expected 2xx"
            )

        checked += 1
        hdr_resp = self._client.request(
            method,
            path,
            headers=self._auth_headers(token, tenant_id=self._tenant_b),
            json_body=base_body,
        )
        total_ms += hdr_resp.duration_ms
        if hdr_resp.status_code != 403:
            failures.append(f"header_mismatch returned {hdr_resp.status_code}; expected 403")

        checked += 1
        query_resp = self._client.request(
            method,
            path,
            params={tenant_param: self._tenant_b},
            headers=self._auth_headers(token, tenant_id=self._tenant_a),
            json_body=base_body,
        )
        total_ms += query_resp.duration_ms
        if query_resp.status_code not in (400, 403, 422):
            failures.append(
                f"query_spoof({tenant_param}) returned {query_resp.status_code}; "
                "expected 400/403/422"
            )

        if tenant_body_key is not None:
            checked += 1
            spoof_body = dict(json_body) if json_body is not None else {}
            spoof_body[tenant_body_key] = self._tenant_b
            body_resp = self._client.request(
                method,
                path,
                headers=self._auth_headers(token, tenant_id=self._tenant_a),
                json_body=spoof_body,
            )
            total_ms += body_resp.duration_ms
            if body_resp.status_code not in (400, 403, 422):
                failures.append(
                    f"body_spoof({tenant_body_key}) returned {body_resp.status_code}; "
                    "expected 400/403/422"
                )

        if failures:
            return CheckResult(
                name="tenant_isolation",
                status=CheckStatus.FAIL,
                items_checked=checked,
                message="; ".join(failures),
                details={"failures": failures},
                duration_ms=total_ms,
            )
        return CheckResult(
            name="tenant_isolation",
            status=CheckStatus.PASS,
            items_checked=checked,
            message=f"all {checked} tenant-isolation checks passed",
            duration_ms=total_ms,
        )

    def check_scope_matrix(
        self,
        cases: Sequence[AuthMatrixCase],
        *,
        bundles: Mapping[str, Collection[str]] | None = None,
    ) -> CheckResult:
        """Evaluate every AuthMatrixCase across scope bundles and role-spoof probes.

        Also sends a token with `roles=["admin"]` and empty scopes to confirm
        endpoints authorize purely on OIDC `scope` rather than role names.
        """
        if not cases:
            return CheckResult(
                name="scope_matrix",
                status=CheckStatus.FAIL,
                items_checked=0,
                message="no AuthMatrixCase entries supplied",
            )
        bundle_map = STANDARD_SCOPE_BUNDLES if bundles is None else bundles
        if not bundle_map:
            return CheckResult(
                name="scope_matrix",
                status=CheckStatus.FAIL,
                items_checked=0,
                message="no scope bundles supplied",
            )

        failures: list[str] = []
        checked = 0
        total_ms = 0.0

        for case in cases:
            for bundle_name, granted in bundle_map.items():
                checked += 1
                token = self._jwt.mint(
                    tenant=self._tenant_a,
                    scopes=sorted(granted),
                    roles=(bundle_name,),
                )
                resp = self._client.request(
                    case.method,
                    case.path,
                    params=case.params,
                    headers=self._auth_headers(token, tenant_id=self._tenant_a),
                    json_body=case.json_body,
                )
                total_ms += resp.duration_ms
                allowed = scope_allows(granted, case.required_scope)
                expected = case.expected_allowed_status if allowed else case.expected_denied_status
                if resp.status_code not in expected:
                    failures.append(
                        f"{case.name}[{bundle_name}] returned {resp.status_code}; "
                        f"expected {list(expected)}"
                    )
                    continue
                if allowed and (case.expected_fields is not None or case.check_pii):
                    try:
                        payload = resp.json()
                    except ValueError as exc:
                        failures.append(f"{case.name}[{bundle_name}] invalid JSON: {exc}")
                        continue
                    try:
                        if case.expected_fields is not None:
                            items = payload if isinstance(payload, list) else [payload]
                            for idx, item in enumerate(items):
                                assert_exact_fields(
                                    item,
                                    case.expected_fields,
                                    context=f"{case.name}[{bundle_name}][{idx}]",
                                )
                        if case.check_pii:
                            assert_no_pii_leak(
                                payload,
                                context=f"{case.name}[{bundle_name}]",
                            )
                    except AssertionError as exc:
                        failures.append(str(exc))

            # Role-name spoof test: admin role label with zero scopes must be denied.
            checked += 1
            spoof_token = self._jwt.mint(
                tenant=self._tenant_a,
                scopes=(),
                roles=("admin",),
            )
            spoof_resp = self._client.request(
                case.method,
                case.path,
                params=case.params,
                headers=self._auth_headers(spoof_token, tenant_id=self._tenant_a),
                json_body=case.json_body,
            )
            total_ms += spoof_resp.duration_ms
            if spoof_resp.status_code not in case.expected_denied_status:
                failures.append(
                    f"{case.name}[role_spoof_no_scope] returned {spoof_resp.status_code}; "
                    f"expected {list(case.expected_denied_status)}"
                )

        if failures:
            return CheckResult(
                name="scope_matrix",
                status=CheckStatus.FAIL,
                items_checked=checked,
                message="; ".join(failures),
                details={"failures": failures},
                duration_ms=total_ms,
            )
        return CheckResult(
            name="scope_matrix",
            status=CheckStatus.PASS,
            items_checked=checked,
            message=f"all {checked} scope-matrix checks passed",
            duration_ms=total_ms,
        )

    def check_refresh_token_rotation(
        self,
        refresh_path: str,
        *,
        initial_refresh_token: str,
        token_field: str = "refresh_token",
        access_token_field: str = "access_token",
        access_check_path: str | None = None,
    ) -> CheckResult:
        """Verify refresh tokens rotate on use and replay revokes the whole chain."""
        if not initial_refresh_token:
            raise ValueError("initial_refresh_token must not be empty")
        failures: list[str] = []
        checked = 0
        total_ms = 0.0

        checked += 1
        rot_resp = self._client.post(
            refresh_path,
            json_body={token_field: initial_refresh_token},
        )
        total_ms += rot_resp.duration_ms
        if rot_resp.status_code != 200:
            return CheckResult(
                name="refresh_token_rotation",
                status=CheckStatus.FAIL,
                items_checked=checked,
                message=f"initial refresh returned {rot_resp.status_code}; expected 200",
                duration_ms=total_ms,
            )
        data = rot_resp.json()
        new_refresh = data.get(token_field) if isinstance(data, dict) else None
        new_access = data.get(access_token_field) if isinstance(data, dict) else None
        if not isinstance(new_refresh, str) or not new_refresh:
            failures.append(f"rotated response missing non-empty {token_field!r}")
        elif new_refresh == initial_refresh_token:
            failures.append("refresh token was reused instead of rotated")
        if not isinstance(new_access, str) or not new_access:
            failures.append(f"rotated response missing non-empty {access_token_field!r}")

        checked += 1
        replay_resp = self._client.post(
            refresh_path,
            json_body={token_field: initial_refresh_token},
        )
        total_ms += replay_resp.duration_ms
        if replay_resp.status_code not in (401, 403):
            failures.append(
                f"replayed old refresh token returned {replay_resp.status_code}; expected 401/403"
            )

        if isinstance(new_refresh, str) and new_refresh:
            checked += 1
            chain_resp = self._client.post(
                refresh_path,
                json_body={token_field: new_refresh},
            )
            total_ms += chain_resp.duration_ms
            if chain_resp.status_code not in (401, 403):
                failures.append(
                    f"rotated token remained valid after replay ({chain_resp.status_code}); "
                    "expected 401/403 chain revocation"
                )

        if access_check_path and isinstance(new_access, str) and new_access:
            checked += 1
            access_resp = self._client.get(
                access_check_path,
                headers=self._auth_headers(new_access, tenant_id=self._tenant_a),
            )
            total_ms += access_resp.duration_ms
            if access_resp.status_code != 401:
                failures.append(
                    f"revoked access token returned {access_resp.status_code}; expected 401"
                )

        if failures:
            return CheckResult(
                name="refresh_token_rotation",
                status=CheckStatus.FAIL,
                items_checked=checked,
                message="; ".join(failures),
                details={"failures": failures},
                duration_ms=total_ms,
            )
        return CheckResult(
            name="refresh_token_rotation",
            status=CheckStatus.PASS,
            items_checked=checked,
            message=f"refresh rotation and replay chain revocation passed ({checked} checks)",
            duration_ms=total_ms,
        )

    def check_response_dto(
        self,
        method: str,
        path: str,
        *,
        expected_fields: Collection[str],
        token: str | None = None,
        scopes: Collection[str] = ("*:read",),
        allow_pii_keys: Collection[str] = (),
        extra_pii_keys: Collection[str] = (),
    ) -> CheckResult:
        """Verify an endpoint returns an exact DTO field set with zero PII leakage."""
        bearer = (
            token
            if token is not None
            else self._jwt.mint(tenant=self._tenant_a, scopes=sorted(scopes))
        )
        resp = self._client.request(
            method,
            path,
            headers=self._auth_headers(bearer, tenant_id=self._tenant_a),
        )
        if not 200 <= resp.status_code < 300:
            return CheckResult(
                name="response_dto",
                status=CheckStatus.FAIL,
                items_checked=1,
                message=f"{method.upper()} {path} returned {resp.status_code}; expected 2xx",
                duration_ms=resp.duration_ms,
            )
        payload = resp.json()
        items = payload if isinstance(payload, list) else [payload]
        if not items:
            return CheckResult(
                name="response_dto",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"{method.upper()} {path} returned empty list; cannot verify DTO shape",
                duration_ms=resp.duration_ms,
            )
        try:
            for idx, item in enumerate(items):
                assert_exact_fields(
                    item,
                    expected_fields,
                    context=f"{method.upper()} {path}[{idx}]",
                )
            assert_no_pii_leak(
                payload,
                extra_keys=extra_pii_keys,
                allow_keys=allow_pii_keys,
                context=f"{method.upper()} {path}",
            )
        except AssertionError as exc:
            return CheckResult(
                name="response_dto",
                status=CheckStatus.FAIL,
                items_checked=len(items),
                message=str(exc),
                duration_ms=resp.duration_ms,
            )
        return CheckResult(
            name="response_dto",
            status=CheckStatus.PASS,
            items_checked=len(items),
            message=f"validated {len(items)} DTO object(s) with zero PII leaks",
            duration_ms=resp.duration_ms,
        )

    def run_matrix(
        self,
        probe_method: str,
        probe_path: str,
        cases: Sequence[AuthMatrixCase],
        *,
        tenant_param: str = "tenant_id",
        tenant_body_key: str | None = None,
        bundles: Mapping[str, Collection[str]] | None = None,
    ) -> GateReport:
        """Run invalid-token, tenant-isolation, and scope-matrix checks together."""
        report = GateReport(
            gate="api.auth_tenancy",
            metadata={"probe_path": probe_path, "cases": len(cases)},
        )
        report.add(self.check_invalid_tokens(probe_method, probe_path))
        report.add(
            self.check_tenant_isolation(
                probe_method,
                probe_path,
                tenant_param=tenant_param,
                tenant_body_key=tenant_body_key,
            )
        )
        report.add(self.check_scope_matrix(cases, bundles=bundles))
        return report
