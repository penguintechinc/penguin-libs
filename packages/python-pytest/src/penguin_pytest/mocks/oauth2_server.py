"""Loopback mock OAuth2/OIDC provider with DCR and rotating refresh tokens.

Reuses `EphemeralJwtFactory` with per-run ephemeral signing keys (stdlib HS256
by default, or asymmetric ES384/ES512/ML-DSA-65/ML-DSA-87 when optional
`cryptography` is installed) and never hardcodes secrets or exposes symmetric key
material over `/jwks.json`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from penguin_pytest.api.auth_tenancy import EphemeralJwtFactory
from penguin_pytest.mocks.http_server import (
    RecordedRequest,
    ScriptedHttpServer,
    ScriptedResponse,
)

DEVICE_CODE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"
_SUPPORTED_GRANTS: tuple[str, ...] = (
    "client_credentials",
    "authorization_code",
    DEVICE_CODE_GRANT_TYPE,
    "refresh_token",
)
_SUPPORTED_SCOPES: tuple[str, ...] = (
    "openid",
    "profile",
    "offline_access",
    "*:read",
    "*:write",
)
_BEARER_TYPE_VALUE = "Bearer"
_POST_AUTH_METHOD = "client_secret_post"
_KEY_CLIENT_EXPIRES = "client_secret_expires_at"
_SUPPORTED_ALGORITHMS: tuple[Literal["HS256", "ES384", "ES512", "ML-DSA-65", "ML-DSA-87"], ...] = (
    "HS256",
    "ES384",
    "ES512",
    "ML-DSA-65",
    "ML-DSA-87",
)


def _sha256_digest(value: str) -> bytes:
    """Compute a SHA-256 digest for constant-time credential comparison."""
    return hashlib.sha256(value.encode("utf-8")).digest()


def _parse_token_params(req: RecordedRequest) -> dict[str, str]:
    """Parse OAuth2 token parameters from form-encoded or JSON request bodies."""
    content_type = (req.header("content-type") or "").lower()
    if "application/json" in content_type:
        decoded = req.json()
        if not isinstance(decoded, Mapping):
            raise ValueError("JSON token request body must be an object")
        return {str(k): str(v) for k, v in decoded.items() if v is not None}
    parsed = urllib.parse.parse_qs(req.text(), keep_blank_values=True)
    return {k: vals[0] for k, vals in parsed.items() if vals}


def _parse_basic_auth(req: RecordedRequest) -> tuple[str | None, str | None]:
    """Extract client credentials from an HTTP Basic Authorization header."""
    header = req.header("authorization")
    if not header or not header.lower().startswith("basic "):
        return None, None
    encoded = header[6:].strip()
    try:
        decoded = base64.b64decode(encoded).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None, None
    if ":" not in decoded:
        return None, None
    client_id, client_cred = decoded.split(":", 1)
    return urllib.parse.unquote(client_id), urllib.parse.unquote(client_cred)


def _pkce_s256(verifier: str) -> str:
    """Compute an RFC 7636 S256 PKCE code challenge from a code verifier."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


@dataclass
class _RegisteredClient:
    """In-memory OAuth2 client entry storing only a hashed client credential."""

    client_id: str
    credential_digest: bytes
    redirect_uris: tuple[str, ...]
    grant_types: tuple[str, ...]
    scopes: tuple[str, ...]
    tenant: str
    roles: tuple[str, ...]
    teams: tuple[str, ...]
    client_name: str = ""
    issued_at: int = 0


@dataclass
class _AuthCodeRecord:
    """Single-use authorization code bound to client, redirect URI, and claims."""

    code: str
    client_id: str
    redirect_uri: str
    sub: str
    tenant: str
    scopes: tuple[str, ...]
    roles: tuple[str, ...]
    teams: tuple[str, ...]
    code_challenge: str | None = None
    consumed: bool = False


@dataclass
class _DeviceCodeRecord:
    """Device authorization record supporting polling and approval transitions."""

    device_code: str
    user_code: str
    client_id: str
    sub: str
    tenant: str
    scopes: tuple[str, ...]
    roles: tuple[str, ...]
    teams: tuple[str, ...]
    status: str = "pending"
    consumed: bool = False


@dataclass
class _RefreshTokenRecord:
    """Refresh token entry participating in a rotation/revocation token family."""

    family_id: str
    client_id: str
    sub: str
    tenant: str
    scopes: tuple[str, ...]
    roles: tuple[str, ...]
    teams: tuple[str, ...]
    consumed: bool = False


@dataclass
class _TokenFamily:
    """Tracks revocation state and minted access-token JTIs for one chain."""

    family_id: str
    revoked: bool = False
    access_jtis: set[str] = field(default_factory=set)


class MockOAuth2Server:
    """Loopback OAuth2/OIDC mock server supporting discovery, JWKS, DCR, and grants.

    Default `HS256` mode uses stdlib-only ephemeral per-run keys via
    `EphemeralJwtFactory` and serves public key metadata on `/jwks.json` without
    leaking symmetric key material. Pass `ES384`, `ES512`, `ML-DSA-65`, or
    `ML-DSA-87` (with optional `cryptography` installed) to serve verifiable
    public JWKs. ES256 and weaker algorithms are rejected.
    """

    def __init__(
        self,
        *,
        algorithm: Literal["HS256", "ES384", "ES512", "ML-DSA-65", "ML-DSA-87"] = "HS256",
        audience: str = "penguintech-api",
        access_ttl_seconds: int = 3600,
        clock_fn: Callable[[], float] = time.time,
    ) -> None:
        """Initialize mock provider settings without binding a port until start."""
        if algorithm not in _SUPPORTED_ALGORITHMS:
            allowed = ", ".join(repr(a) for a in _SUPPORTED_ALGORITHMS)
            raise ValueError(f"Unsupported algorithm {algorithm!r}; use one of {allowed}")
        if isinstance(access_ttl_seconds, bool) or access_ttl_seconds <= 0:
            raise ValueError(f"access_ttl_seconds must be positive, got {access_ttl_seconds!r}")
        self._algorithm: Literal["HS256", "ES384", "ES512", "ML-DSA-65", "ML-DSA-87"] = algorithm
        self._audience = audience
        self._access_ttl = access_ttl_seconds
        self._clock_fn = clock_fn
        self._http = ScriptedHttpServer()
        self._jwt: EphemeralJwtFactory | None = None
        self._lock = threading.Lock()
        self._clients: dict[str, _RegisteredClient] = {}
        self._auth_codes: dict[str, _AuthCodeRecord] = {}
        self._device_codes: dict[str, _DeviceCodeRecord] = {}
        self._refresh_tokens: dict[str, _RefreshTokenRecord] = {}
        self._families: dict[str, _TokenFamily] = {}
        self._revoked_jtis: set[str] = set()
        self._register_routes()

    def _register_routes(self) -> None:
        """Wire discovery, JWKS, DCR, token, and userinfo handlers."""
        self._http.register_handler(
            "GET", "/.well-known/openid-configuration", self._handle_discovery
        )
        self._http.register_handler("GET", "/jwks.json", self._handle_jwks)
        self._http.register_handler("POST", "/oauth/register", self._handle_register)
        self._http.register_handler("POST", "/oauth/token", self._handle_token)
        self._http.register_handler("GET", "/userinfo", self._handle_userinfo)

    def _require_jwt(self) -> EphemeralJwtFactory:
        """Return the active EphemeralJwtFactory or raise if server is stopped."""
        if self._jwt is None:
            raise RuntimeError("MockOAuth2Server is not started")
        return self._jwt

    @property
    def base_url(self) -> str:
        """Return the running server base URL."""
        return self._http.base_url

    @property
    def issuer_url(self) -> str:
        """Return the OIDC issuer URL matching the `iss` claim in minted tokens."""
        return self._http.base_url

    @property
    def jwks_url(self) -> str:
        """Return the JWKS endpoint URL."""
        return self._http.url("/jwks.json")

    @property
    def token_url(self) -> str:
        """Return the OAuth2 token endpoint URL."""
        return self._http.url("/oauth/token")

    @property
    def userinfo_url(self) -> str:
        """Return the OIDC userinfo endpoint URL."""
        return self._http.url("/userinfo")

    @property
    def register_url(self) -> str:
        """Return the RFC 7591 dynamic client registration endpoint URL."""
        return self._http.url("/oauth/register")

    @property
    def requests(self) -> list[RecordedRequest]:
        """Return recorded HTTP requests sent to the mock OAuth2 server."""
        return self._http.requests

    @property
    def jwt_factory(self) -> EphemeralJwtFactory:
        """Return the active ephemeral JWT factory for direct claim inspection."""
        return self._require_jwt()

    def register_client(
        self,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
        redirect_uris: Collection[str] = (),
        grant_types: Collection[str] = _SUPPORTED_GRANTS,
        scopes: Collection[str] = ("openid", "*:read"),
        tenant: str | None = None,
        roles: Collection[str] = (),
        teams: Collection[str] = (),
        client_name: str = "",
    ) -> tuple[str, str]:
        """Register a confidential client and return `(client_id, ephemeral_secret)`."""
        cid = client_id or f"client-{secrets.token_hex(8)}"
        cred = client_secret if client_secret is not None else secrets.token_urlsafe(32)
        record = _RegisteredClient(
            client_id=cid,
            credential_digest=_sha256_digest(cred),
            redirect_uris=tuple(redirect_uris),
            grant_types=tuple(grant_types),
            scopes=tuple(scopes),
            tenant=tenant or str(uuid.uuid4()),
            roles=tuple(roles),
            teams=tuple(teams),
            client_name=client_name,
            issued_at=int(self._clock_fn()),
        )
        with self._lock:
            self._clients[cid] = record
        return cid, cred

    def issue_authorization_code(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        sub: str | None = None,
        tenant: str | None = None,
        scopes: Collection[str] = ("openid", "offline_access", "*:read"),
        roles: Collection[str] = (),
        teams: Collection[str] = (),
        code_challenge: str | None = None,
    ) -> str:
        """Create a single-use authorization code for `authorization_code` grant tests."""
        code = secrets.token_urlsafe(24)
        record = _AuthCodeRecord(
            code=code,
            client_id=client_id,
            redirect_uri=redirect_uri,
            sub=sub or str(uuid.uuid4()),
            tenant=tenant or str(uuid.uuid4()),
            scopes=tuple(scopes),
            roles=tuple(roles),
            teams=tuple(teams),
            code_challenge=code_challenge,
        )
        with self._lock:
            self._auth_codes[code] = record
        return code

    def issue_device_code(
        self,
        *,
        client_id: str,
        sub: str | None = None,
        tenant: str | None = None,
        scopes: Collection[str] = ("openid", "offline_access", "*:read"),
        roles: Collection[str] = (),
        teams: Collection[str] = (),
        status: str = "pending",
    ) -> tuple[str, str]:
        """Create a `(device_code, user_code)` pair for device-code grant tests."""
        device_code = secrets.token_urlsafe(24)
        user_code = f"{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}"
        record = _DeviceCodeRecord(
            device_code=device_code,
            user_code=user_code,
            client_id=client_id,
            sub=sub or str(uuid.uuid4()),
            tenant=tenant or str(uuid.uuid4()),
            scopes=tuple(scopes),
            roles=tuple(roles),
            teams=tuple(teams),
            status=status,
        )
        with self._lock:
            self._device_codes[device_code] = record
        return device_code, user_code

    def set_device_code_status(self, device_code: str, status: str) -> None:
        """Transition a device code across pending, slow_down, approved, denied, expired."""
        allowed = {"pending", "slow_down", "approved", "denied", "expired"}
        if status not in allowed:
            raise ValueError(f"Unsupported device code status {status!r}")
        with self._lock:
            record = self._device_codes.get(device_code)
            if record is None:
                raise KeyError("Unknown device code")
            record.status = status

    def _authenticate_client_locked(
        self,
        req: RecordedRequest,
        params: Mapping[str, str],
    ) -> _RegisteredClient | None:
        """Authenticate a client in constant time while `self._lock` is already held."""
        basic_id, basic_cred = _parse_basic_auth(req)
        cid = params.get("client_id") or basic_id
        cred = params.get("client_secret") or basic_cred
        if not cid or cred is None:
            return None
        record = self._clients.get(cid)
        if record is None:
            return None
        if not hmac.compare_digest(record.credential_digest, _sha256_digest(cred)):
            return None
        return record

    def _authenticate_client(
        self,
        req: RecordedRequest,
        params: Mapping[str, str],
    ) -> _RegisteredClient | None:
        """Authenticate a client from Basic auth or form fields in constant time."""
        with self._lock:
            return self._authenticate_client_locked(req, params)

    def _mint_token_bundle(
        self,
        *,
        client_id: str,
        sub: str,
        tenant: str,
        scopes: tuple[str, ...],
        roles: tuple[str, ...],
        teams: tuple[str, ...],
        include_refresh: bool,
        include_id_token: bool,
        family_id: str | None = None,
    ) -> dict[str, Any]:
        """Mint an access JWT plus optional refresh and ID tokens in one family."""
        jwt_factory = self._require_jwt()
        jti = str(uuid.uuid4())
        access_token = jwt_factory.mint(
            sub=sub,
            tenant=tenant,
            scopes=scopes,
            roles=roles,
            teams=teams,
            ttl_seconds=self._access_ttl,
            extra_claims={"jti": jti, "client_id": client_id},
        )
        payload: dict[str, Any] = {
            "access_token": access_token,
            "token_type": _BEARER_TYPE_VALUE,
            "expires_in": self._access_ttl,
            "scope": " ".join(scopes),
        }
        if include_id_token:
            payload["id_token"] = jwt_factory.mint(
                sub=sub,
                tenant=tenant,
                scopes=scopes,
                roles=roles,
                teams=teams,
                ttl_seconds=self._access_ttl,
                extra_claims={"jti": str(uuid.uuid4()), "typ": "ID"},
            )
        if include_refresh:
            fam_id = family_id or str(uuid.uuid4())
            refresh_value = secrets.token_urlsafe(32)
            with self._lock:
                family = self._families.setdefault(fam_id, _TokenFamily(family_id=fam_id))
                family.access_jtis.add(jti)
                self._refresh_tokens[refresh_value] = _RefreshTokenRecord(
                    family_id=fam_id,
                    client_id=client_id,
                    sub=sub,
                    tenant=tenant,
                    scopes=scopes,
                    roles=roles,
                    teams=teams,
                )
            payload["refresh_token"] = refresh_value
        return payload

    def _handle_discovery(self, req: RecordedRequest) -> ScriptedResponse:
        """Serve the RFC 8414 / OIDC discovery metadata document."""
        return ScriptedResponse.json(
            {
                "issuer": self.issuer_url,
                "authorization_endpoint": self._http.url("/oauth/authorize"),
                "device_authorization_endpoint": self._http.url("/oauth/device/code"),
                "token_endpoint": self.token_url,
                "userinfo_endpoint": self.userinfo_url,
                "jwks_uri": self.jwks_url,
                "registration_endpoint": self.register_url,
                "grant_types_supported": list(_SUPPORTED_GRANTS),
                "response_types_supported": ["code"],
                "subject_types_supported": ["public"],
                "id_token_signing_alg_values_supported": [self._algorithm],
                "token_endpoint_auth_methods_supported": [
                    "client_secret_post",
                    "client_secret_basic",
                ],
                "scopes_supported": list(_SUPPORTED_SCOPES),
            }
        )

    def _handle_jwks(self, req: RecordedRequest) -> ScriptedResponse:
        """Serve public JWKs for asymmetric algorithms or metadata only for HS256."""
        jwt_factory = self._require_jwt()
        if self._algorithm != "HS256":
            return ScriptedResponse.json(jwt_factory.jwks())
        # Symmetric secret key material (`k`) is intentionally withheld from HTTP responses.
        return ScriptedResponse.json(
            {
                "keys": [
                    {
                        "kty": "oct",
                        "kid": jwt_factory.kid,
                        "use": "sig",
                        "alg": "HS256",
                    }
                ]
            }
        )

    def _handle_register(self, req: RecordedRequest) -> ScriptedResponse:
        """Handle RFC 7591 dynamic client registration with ephemeral credentials."""
        if req.body:
            try:
                body = req.json()
            except ValueError:
                return ScriptedResponse.json({"error": "invalid_client_metadata"}, status=400)
            if not isinstance(body, Mapping):
                return ScriptedResponse.json({"error": "invalid_client_metadata"}, status=400)
        else:
            body = {}
        raw_redirects = body.get("redirect_uris", [])
        raw_grants = body.get("grant_types", list(_SUPPORTED_GRANTS))
        raw_scope = str(body.get("scope", "openid *:read"))
        scopes = tuple(s for s in raw_scope.split() if s) or ("openid", "*:read")
        raw_roles = body.get("roles", ())
        raw_teams = body.get("teams", ())
        client_id, client_cred = self.register_client(
            redirect_uris=tuple(str(u) for u in raw_redirects)
            if isinstance(raw_redirects, list)
            else (),
            grant_types=tuple(str(g) for g in raw_grants)
            if isinstance(raw_grants, list)
            else _SUPPORTED_GRANTS,
            scopes=scopes,
            tenant=str(body["tenant"]) if body.get("tenant") else None,
            roles=tuple(str(r) for r in raw_roles) if isinstance(raw_roles, list) else (),
            teams=tuple(str(t) for t in raw_teams) if isinstance(raw_teams, list) else (),
            client_name=str(body.get("client_name", "")),
        )
        return ScriptedResponse.json(
            {
                "client_id": client_id,
                "client_secret": client_cred,
                "client_id_issued_at": int(self._clock_fn()),
                _KEY_CLIENT_EXPIRES: 0,
                "client_name": str(body.get("client_name", "")),
                "redirect_uris": list(raw_redirects) if isinstance(raw_redirects, list) else [],
                "grant_types": list(raw_grants)
                if isinstance(raw_grants, list)
                else list(_SUPPORTED_GRANTS),
                "scope": " ".join(scopes),
                "token_endpoint_auth_method": _POST_AUTH_METHOD,
            },
            status=201,
        )

    def _handle_client_credentials(
        self,
        req: RecordedRequest,
        params: Mapping[str, str],
    ) -> ScriptedResponse:
        """Issue an access token for an authenticated `client_credentials` request."""
        client = self._authenticate_client(req, params)
        if client is None:
            return ScriptedResponse.json({"error": "invalid_client"}, status=401)
        if "client_credentials" not in client.grant_types:
            return ScriptedResponse.json({"error": "unauthorized_client"}, status=400)
        requested_scope = params.get("scope", "").strip()
        if requested_scope:
            req_scopes = tuple(s for s in requested_scope.split() if s)
            if any(s not in client.scopes for s in req_scopes):
                return ScriptedResponse.json({"error": "invalid_scope"}, status=400)
            granted = req_scopes
        else:
            granted = client.scopes
        return ScriptedResponse.json(
            self._mint_token_bundle(
                client_id=client.client_id,
                sub=client.client_id,
                tenant=client.tenant,
                scopes=granted,
                roles=client.roles,
                teams=client.teams,
                include_refresh=False,
                include_id_token=False,
            )
        )

    def _handle_authorization_code(
        self,
        req: RecordedRequest,
        params: Mapping[str, str],
    ) -> ScriptedResponse:
        """Exchange a single-use authorization code for access, ID, and refresh tokens."""
        code = params.get("code", "")
        if not code:
            return ScriptedResponse.json({"error": "invalid_request"}, status=400)
        with self._lock:
            record = self._auth_codes.get(code)
            if record is None or record.consumed:
                return ScriptedResponse.json({"error": "invalid_grant"}, status=400)
            redirect_uri = params.get("redirect_uri", "")
            if redirect_uri and redirect_uri != record.redirect_uri:
                return ScriptedResponse.json({"error": "invalid_grant"}, status=400)
            if record.code_challenge:
                verifier = params.get("code_verifier", "")
                if not verifier or not hmac.compare_digest(
                    _pkce_s256(verifier), record.code_challenge
                ):
                    return ScriptedResponse.json({"error": "invalid_grant"}, status=400)
            client_registered = record.client_id in self._clients
            if client_registered:
                client = self._authenticate_client_locked(req, params)
                if client is None or client.client_id != record.client_id:
                    return ScriptedResponse.json({"error": "invalid_client"}, status=401)
            record.consumed = True
        return ScriptedResponse.json(
            self._mint_token_bundle(
                client_id=record.client_id,
                sub=record.sub,
                tenant=record.tenant,
                scopes=record.scopes,
                roles=record.roles,
                teams=record.teams,
                include_refresh=True,
                include_id_token=True,
            )
        )

    def _handle_device_code(self, params: Mapping[str, str]) -> ScriptedResponse:
        """Handle RFC 8628 device authorization polling and token exchange."""
        device_code = params.get("device_code", "")
        if not device_code:
            return ScriptedResponse.json({"error": "invalid_request"}, status=400)
        with self._lock:
            record = self._device_codes.get(device_code)
            if record is None or record.consumed:
                return ScriptedResponse.json({"error": "invalid_grant"}, status=400)
            if record.status == "pending":
                return ScriptedResponse.json({"error": "authorization_pending"}, status=400)
            if record.status == "slow_down":
                return ScriptedResponse.json({"error": "slow_down"}, status=400)
            if record.status == "denied":
                return ScriptedResponse.json({"error": "access_denied"}, status=400)
            if record.status == "expired":
                return ScriptedResponse.json({"error": "expired_token"}, status=400)
            record.consumed = True
        return ScriptedResponse.json(
            self._mint_token_bundle(
                client_id=record.client_id,
                sub=record.sub,
                tenant=record.tenant,
                scopes=record.scopes,
                roles=record.roles,
                teams=record.teams,
                include_refresh=True,
                include_id_token=True,
            )
        )

    def _handle_refresh_token(self, params: Mapping[str, str]) -> ScriptedResponse:
        """Rotate refresh tokens and revoke the whole family on replay detection."""
        presented = params.get("refresh_token", "")
        if not presented:
            return ScriptedResponse.json({"error": "invalid_request"}, status=400)
        with self._lock:
            record = self._refresh_tokens.get(presented)
            if record is None:
                return ScriptedResponse.json({"error": "invalid_grant"}, status=401)
            family = self._families[record.family_id]
            if family.revoked:
                return ScriptedResponse.json(
                    {"error": "invalid_grant", "error_description": "token family revoked"},
                    status=401,
                )
            if record.consumed:
                family.revoked = True
                self._revoked_jtis.update(family.access_jtis)
                return ScriptedResponse.json(
                    {
                        "error": "invalid_grant",
                        "error_description": "refresh token replay detected; family revoked",
                    },
                    status=401,
                )
            record.consumed = True
        return ScriptedResponse.json(
            self._mint_token_bundle(
                client_id=record.client_id,
                sub=record.sub,
                tenant=record.tenant,
                scopes=record.scopes,
                roles=record.roles,
                teams=record.teams,
                include_refresh=True,
                include_id_token=False,
                family_id=record.family_id,
            )
        )

    def _handle_token(self, req: RecordedRequest) -> ScriptedResponse:
        """Dispatch `/oauth/token` across supported OAuth2 grant types."""
        try:
            params = _parse_token_params(req)
        except ValueError:
            return ScriptedResponse.json({"error": "invalid_request"}, status=400)
        grant = params.get("grant_type", "")
        if not grant:
            return ScriptedResponse.json({"error": "invalid_request"}, status=400)
        if grant == "client_credentials":
            return self._handle_client_credentials(req, params)
        if grant == "authorization_code":
            return self._handle_authorization_code(req, params)
        if grant == DEVICE_CODE_GRANT_TYPE:
            return self._handle_device_code(params)
        if grant == "refresh_token":
            return self._handle_refresh_token(params)
        return ScriptedResponse.json({"error": "unsupported_grant_type"}, status=400)

    def _handle_userinfo(self, req: RecordedRequest) -> ScriptedResponse:
        """Validate Bearer JWT signature/revocation and return its identity claims."""
        header = req.header("authorization") or ""
        if not header.lower().startswith("bearer "):
            return ScriptedResponse.json({"error": "invalid_token"}, status=401)
        token = header[7:].strip()
        try:
            claims = self._require_jwt().verify(token)
        except ValueError:
            return ScriptedResponse.json({"error": "invalid_token"}, status=401)
        jti = claims.get("jti")
        if isinstance(jti, str):
            with self._lock:
                if jti in self._revoked_jtis:
                    return ScriptedResponse.json({"error": "invalid_token"}, status=401)
        return ScriptedResponse.json(
            {
                "sub": claims.get("sub"),
                "tenant": claims.get("tenant"),
                "scope": claims.get("scope"),
                "teams": claims.get("teams", []),
                "roles": claims.get("roles", []),
                "iss": claims.get("iss"),
                "aud": claims.get("aud"),
                "iat": claims.get("iat"),
                "exp": claims.get("exp"),
            }
        )

    def start(self) -> MockOAuth2Server:
        """Bind 127.0.0.1:0 and initialize ephemeral signing keys for this issuer."""
        self._http.start()
        if self._jwt is None:
            self._jwt = EphemeralJwtFactory(
                algorithm=self._algorithm,
                issuer=self._http.base_url,
                audience=self._audience,
                clock_fn=self._clock_fn,
            )
        return self

    def close(self) -> None:
        """Shut down the loopback mock OAuth2 server."""
        self._http.close()

    def __enter__(self) -> MockOAuth2Server:
        """Start the server on entering a `with` block."""
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Shut down the server cleanly on exiting a `with` block."""
        self.close()
