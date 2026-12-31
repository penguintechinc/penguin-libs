"""OpenAPI, frontend API-gap, webhook signature, and response-parity validators.

Provides OpenAPI 3.x contract checks, a Python port of frontend-to-backend
API-gap detection (including unprefixed SPA-fallback calls), HMAC/ECC/ML-DSA
webhook verification with UUID/PII enforcement, and volatile-key parity comparison.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib
import re
import secrets
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from penguin_pytest.core.assertions import assert_no_pii_leak, assert_uuid_not_int
from penguin_pytest.core.results import CheckResult, CheckStatus

_HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete", "options", "head", "trace"})
_RESPONSE_CODE_RE = re.compile(r"^(?:[1-5]\d{2}|[1-5]XX|default)$")
_SECURITY_TYPES = frozenset({"apiKey", "http", "mutualTLS", "oauth2", "openIdConnect"})
_PARAM_EXPR_RE = re.compile(r"\$\{[^}]+\}|\{[^}]+\}|<[^>]+>")
_COLON_PARAM_RE = re.compile(r"(?<=/):[A-Za-z_][A-Za-z0-9_]*")
_METHOD_PREFIX_RE = re.compile(r"^(GET|POST|PUT|PATCH|DELETE|OPTIONS|HEAD)\s+(.+)$", re.IGNORECASE)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)

DEFAULT_VOLATILE_KEYS: frozenset[str] = frozenset(
    {
        "timestamp",
        "created_at",
        "updated_at",
        "request_id",
        "trace_id",
        "span_id",
        "duration_ms",
        "latency_ms",
        "date",
        "etag",
        "x-request-id",
    }
)


_SUPPORTED_WEBHOOK_ALGORITHMS: tuple[str, ...] = (
    "HMAC-SHA256",
    "ES384",
    "ES512",
    "ML-DSA-65",
    "ML-DSA-87",
)
_EC_CURVE_PARAMS: dict[str, tuple[str, str, int]] = {
    "ES384": ("SECP384R1", "SHA384", 48),
    "ES512": ("SECP521R1", "SHA512", 66),
}
_MLDSA_KEY_CLASSES: dict[str, str] = {
    "ML-DSA-65": "MLDSA65PrivateKey",
    "ML-DSA-87": "MLDSA87PrivateKey",
}


def _load_cryptography_ec() -> tuple[Any, Any, Any, Any]:
    """Import optional cryptography EC helpers lazily for ES384/ES512 webhooks."""
    try:
        ec = importlib.import_module("cryptography.hazmat.primitives.asymmetric.ec")
        utils = importlib.import_module("cryptography.hazmat.primitives.asymmetric.utils")
        hashes = importlib.import_module("cryptography.hazmat.primitives.hashes")
        exc_mod = importlib.import_module("cryptography.exceptions")
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Optional dependency 'cryptography' is required for ES384/ES512 webhook signing"
        ) from exc
    return ec, utils, hashes, exc_mod


def _load_cryptography_mldsa() -> tuple[Any, Any]:
    """Import optional cryptography ML-DSA helpers lazily for ML-DSA-65/87 webhooks."""
    try:
        mldsa = importlib.import_module("cryptography.hazmat.primitives.asymmetric.mldsa")
        exc_mod = importlib.import_module("cryptography.exceptions")
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Optional dependency 'cryptography' is required for ML-DSA-65/87 webhook signing"
        ) from exc
    return mldsa, exc_mod


def validate_openapi_spec(spec: Mapping[str, Any]) -> CheckResult:
    """Validate OpenAPI 3.x version, info, paths, responses, and security schemes.

    Fails closed when zero paths or zero security schemes are declared.
    """
    failures: list[str] = []
    checked = 0

    version = spec.get("openapi")
    if not isinstance(version, str) or not version.startswith("3."):
        failures.append(f"openapi version must start with '3.', got {version!r}")

    info = spec.get("info")
    if not isinstance(info, Mapping):
        failures.append("info must be a mapping")
    else:
        if not str(info.get("title", "")).strip():
            failures.append("info.title must be non-empty")
        if not str(info.get("version", "")).strip():
            failures.append("info.version must be non-empty")

    components = spec.get("components")
    schemes: Mapping[str, Any] = {}
    if isinstance(components, Mapping) and isinstance(components.get("securitySchemes"), Mapping):
        schemes = components["securitySchemes"]
    if not schemes:
        failures.append("components.securitySchemes must declare at least one security scheme")
    else:
        for scheme_name, scheme_def in schemes.items():
            checked += 1
            if not isinstance(scheme_def, Mapping) or scheme_def.get("type") not in _SECURITY_TYPES:
                failures.append(f"securityScheme {scheme_name!r} has invalid or missing type")

    paths = spec.get("paths")
    if not isinstance(paths, Mapping) or not paths:
        failures.append("paths must be a non-empty mapping")
    else:
        for path, item in paths.items():
            checked += 1
            if not isinstance(path, str) or not path.startswith("/"):
                failures.append(f"path {path!r} must start with '/'")
                continue
            if not isinstance(item, Mapping):
                failures.append(f"path {path!r} definition must be a mapping")
                continue
            ops = {
                k.lower(): v
                for k, v in item.items()
                if isinstance(k, str) and k.lower() in _HTTP_METHODS
            }
            if not ops:
                failures.append(f"path {path!r} defines no HTTP operations")
                continue
            for method, op in ops.items():
                checked += 1
                if not isinstance(op, Mapping):
                    failures.append(f"{method.upper()} {path} must be a mapping")
                    continue
                responses = op.get("responses")
                if not isinstance(responses, Mapping) or not responses:
                    failures.append(f"{method.upper()} {path} missing non-empty responses")
                else:
                    for code in responses:
                        if not _RESPONSE_CODE_RE.match(str(code)):
                            failures.append(
                                f"{method.upper()} {path} has invalid response code {code!r}"
                            )
                sec_list = op.get("security")
                if isinstance(sec_list, list):
                    for req in sec_list:
                        if isinstance(req, Mapping):
                            for sec_name in req:
                                if sec_name not in schemes:
                                    failures.append(
                                        f"{method.upper()} {path} references undeclared "
                                        f"security scheme {sec_name!r}"
                                    )

    if failures:
        return CheckResult(
            name="contracts.openapi",
            status=CheckStatus.FAIL,
            items_checked=checked,
            message="; ".join(failures),
            details={"failures": failures},
        )
    return CheckResult(
        name="contracts.openapi",
        status=CheckStatus.PASS,
        items_checked=checked,
        message=f"OpenAPI 3.x spec valid ({checked} item(s) examined)",
    )


def _normalize_route(raw: str) -> tuple[str | None, str]:
    """Normalize an optional HTTP method and URL path into canonical form.

    Collapses template parameters (`{id}`, `:id`, `${id}`, `<id>`) into `{}`
    and strips query strings and trailing slashes.
    """
    text = raw.strip()
    method: str | None = None
    match = _METHOD_PREFIX_RE.match(text)
    if match:
        method = match.group(1).upper()
        text = match.group(2).strip()
    path = text.split("?", 1)[0].split("#", 1)[0]
    path = _PARAM_EXPR_RE.sub("{}", path)
    path = _COLON_PARAM_RE.sub("{}", path)
    if not path.startswith("/"):
        path = f"/{path}"
    if len(path) > 1:
        path = path.rstrip("/")
    return method, path


@dataclass(frozen=True)
class ApiGapReport:
    """Structured result of cross-checking frontend calls against backend routes.

    Captures missing endpoints, unprefixed calls prone to SPA fallback bugs, and
    stale allowlist entries that are now served.
    """

    missing_routes: tuple[str, ...]
    unprefixed_calls: tuple[str, ...]
    stale_allowlist: tuple[str, ...]
    calls_checked: int
    routes_checked: int
    result: CheckResult


def check_frontend_api_gaps(
    frontend_calls: Sequence[str],
    backend_routes: Sequence[str],
    *,
    api_prefix: str = "/api/v1",
    unserved_allowlist: Collection[str] = (),
) -> ApiGapReport:
    """Cross-check frontend API calls against backend routes and allowlist entries.

    Flags unprefixed calls that silently hit SPA fallbacks, missing backend
    routes not explicitly allowlisted, and stale allowlist entries already served.
    """
    if not frontend_calls or not backend_routes:
        msg = "frontend_calls and backend_routes must both be non-empty"
        result = CheckResult(
            name="contracts.frontend_api_gaps",
            status=CheckStatus.FAIL,
            items_checked=0,
            message=msg,
        )
        return ApiGapReport(
            missing_routes=(),
            unprefixed_calls=(),
            stale_allowlist=(),
            calls_checked=len(frontend_calls),
            routes_checked=len(backend_routes),
            result=result,
        )

    prefix_norm = api_prefix.rstrip("/")
    backend_exact: set[tuple[str | None, str]] = set()
    backend_paths: set[str] = set()
    for route in backend_routes:
        method, path = _normalize_route(route)
        backend_exact.add((method, path))
        backend_paths.add(path)

    allow_exact: set[tuple[str | None, str]] = set()
    allow_paths: set[str] = set()
    stale_allowlist: list[str] = []
    for entry in unserved_allowlist:
        method, path = _normalize_route(entry)
        allow_exact.add((method, path))
        allow_paths.add(path)
        is_served = (method, path) in backend_exact if method else path in backend_paths
        if is_served:
            stale_allowlist.append(entry)

    unprefixed_calls: list[str] = []
    missing_routes: list[str] = []
    for call in frontend_calls:
        method, path = _normalize_route(call)
        if prefix_norm and path != prefix_norm and not path.startswith(f"{prefix_norm}/"):
            unprefixed_calls.append(call)
        served = (
            ((method, path) in backend_exact or (None, path) in backend_exact)
            if method
            else path in backend_paths
        )
        allowlisted = (
            ((method, path) in allow_exact or (None, path) in allow_exact)
            if method
            else path in allow_paths
        )
        if not served and not allowlisted:
            missing_routes.append(call)

    items_checked = len(frontend_calls) + len(backend_routes) + len(unserved_allowlist)
    failures: list[str] = []
    if unprefixed_calls:
        failures.append(f"unprefixed calls ({len(unprefixed_calls)}): {unprefixed_calls}")
    if missing_routes:
        failures.append(f"missing backend routes ({len(missing_routes)}): {missing_routes}")
    if stale_allowlist:
        failures.append(f"stale allowlist entries ({len(stale_allowlist)}): {stale_allowlist}")

    if failures:
        result = CheckResult(
            name="contracts.frontend_api_gaps",
            status=CheckStatus.FAIL,
            items_checked=items_checked,
            message="; ".join(failures),
            details={
                "unprefixed_calls": unprefixed_calls,
                "missing_routes": missing_routes,
                "stale_allowlist": stale_allowlist,
            },
        )
    else:
        result = CheckResult(
            name="contracts.frontend_api_gaps",
            status=CheckStatus.PASS,
            items_checked=items_checked,
            message=(
                f"checked {len(frontend_calls)} frontend call(s) against "
                f"{len(backend_routes)} backend route(s)"
            ),
        )
    return ApiGapReport(
        missing_routes=tuple(missing_routes),
        unprefixed_calls=tuple(unprefixed_calls),
        stale_allowlist=tuple(stale_allowlist),
        calls_checked=len(frontend_calls),
        routes_checked=len(backend_routes),
        result=result,
    )


class WebhookVerifier:
    """Webhook signer and verifier enforcing UUID-only payloads and zero PII.

    Supports HMAC-SHA256 via stdlib and ES384 (P-384), ES512 (P-521), ML-DSA-65,
    and ML-DSA-87 via optional `cryptography`, generating ephemeral in-memory
    keys when none are supplied. Rejects ES256 and weaker algorithms.
    """

    def __init__(
        self,
        *,
        algorithm: Literal["HMAC-SHA256", "ES384", "ES512", "ML-DSA-65", "ML-DSA-87"] = (
            "HMAC-SHA256"
        ),
        secret: bytes | None = None,
    ) -> None:
        """Initialize the webhook signer/verifier with ephemeral or supplied key material."""
        if algorithm not in _SUPPORTED_WEBHOOK_ALGORITHMS:
            raise ValueError(f"Unsupported webhook algorithm {algorithm!r}")
        self._algorithm = algorithm
        self._hmac_secret: bytes | None = None
        self._ec_private_key: Any = None
        self._mldsa_private_key: Any = None
        if algorithm == "HMAC-SHA256":
            self._hmac_secret = secret if secret is not None else secrets.token_bytes(32)
        elif algorithm in _EC_CURVE_PARAMS:
            ec, _, _, _ = _load_cryptography_ec()
            curve_name = _EC_CURVE_PARAMS[algorithm][0]
            self._ec_private_key = ec.generate_private_key(getattr(ec, curve_name)())
        else:
            mldsa, _ = _load_cryptography_mldsa()
            cls_name = _MLDSA_KEY_CLASSES[algorithm]
            self._mldsa_private_key = getattr(mldsa, cls_name).generate()

    def __repr__(self) -> str:
        """Return a redacted representation without key material."""
        return f"WebhookVerifier(algorithm={self._algorithm!r})"

    def sign(self, payload: bytes) -> str:
        """Compute a hex HMAC-SHA256 or base64url ECC/ML-DSA signature over payload bytes."""
        if self._algorithm == "HMAC-SHA256":
            secret = self._hmac_secret
            if secret is None:
                raise RuntimeError("HMAC secret unavailable")
            return hmac.new(secret, payload, hashlib.sha256).hexdigest()
        if self._algorithm in _EC_CURVE_PARAMS:
            _, hash_name, coord_size = _EC_CURVE_PARAMS[self._algorithm]
            ec, utils, hashes, _ = _load_cryptography_ec()
            der = self._ec_private_key.sign(payload, ec.ECDSA(getattr(hashes, hash_name)()))
            r_int, s_int = utils.decode_dss_signature(der)
            raw = r_int.to_bytes(coord_size, "big") + s_int.to_bytes(coord_size, "big")
            return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
        raw = bytes(self._mldsa_private_key.sign(payload))
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    def verify_signature(self, payload: bytes, signature: str) -> bool:
        """Verify a webhook signature in constant time without leaking key details."""
        if not signature:
            return False
        if self._algorithm == "HMAC-SHA256":
            expected = self.sign(payload)
            return hmac.compare_digest(expected, signature)
        padding = "=" * (-len(signature) % 4)
        try:
            raw = base64.urlsafe_b64decode(signature + padding)
        except ValueError:
            return False
        if self._algorithm in _EC_CURVE_PARAMS:
            _, hash_name, coord_size = _EC_CURVE_PARAMS[self._algorithm]
            if len(raw) != coord_size * 2:
                return False
            ec, utils, hashes, exc_mod = _load_cryptography_ec()
            r_int = int.from_bytes(raw[:coord_size], "big")
            s_int = int.from_bytes(raw[coord_size:], "big")
            der = utils.encode_dss_signature(r_int, s_int)
            try:
                self._ec_private_key.public_key().verify(
                    der, payload, ec.ECDSA(getattr(hashes, hash_name)())
                )
                return True
            except exc_mod.InvalidSignature:
                return False
        _, exc_mod = _load_cryptography_mldsa()
        try:
            self._mldsa_private_key.public_key().verify(raw, payload)
            return True
        except exc_mod.InvalidSignature:
            return False

    def check_webhook_payload(
        self,
        payload: Mapping[str, Any],
        *,
        id_fields: Collection[str] = ("event_id", "tenant_id"),
        extra_pii_keys: Collection[str] = (),
    ) -> CheckResult:
        """Verify declared identifier fields are UUIDs and payload carries zero PII."""
        failures: list[str] = []
        checked = 0
        for field_name in id_fields:
            checked += 1
            try:
                assert_uuid_not_int(
                    payload.get(field_name), field_name=field_name, context="webhook"
                )
            except AssertionError as exc:
                failures.append(str(exc))
        try:
            checked += max(
                1, assert_no_pii_leak(payload, extra_keys=extra_pii_keys, context="webhook")
            )
        except AssertionError as exc:
            checked += 1
            failures.append(str(exc))

        if failures:
            return CheckResult(
                name="contracts.webhook_payload",
                status=CheckStatus.FAIL,
                items_checked=checked,
                message="; ".join(failures),
            )
        return CheckResult(
            name="contracts.webhook_payload",
            status=CheckStatus.PASS,
            items_checked=checked,
            message=f"webhook payload passed UUID and PII checks ({checked} item(s))",
        )

    def check_async_delivery(
        self,
        dispatch: Callable[[dict[str, Any]], Any],
        raw_body: bytes,
        payload: Mapping[str, Any],
        *,
        signature: str,
        max_enqueue_ms: float = 200.0,
        id_fields: Collection[str] = ("event_id", "tenant_id"),
    ) -> CheckResult:
        """Verify signature, UUID/PII rules, and non-blocking async enqueue latency."""
        if max_enqueue_ms <= 0:
            raise ValueError(f"max_enqueue_ms must be positive, got {max_enqueue_ms!r}")
        if not self.verify_signature(raw_body, signature):
            return CheckResult(
                name="contracts.webhook_delivery",
                status=CheckStatus.FAIL,
                items_checked=1,
                message="webhook signature verification failed",
            )
        payload_check = self.check_webhook_payload(payload, id_fields=id_fields)
        if not payload_check.passed:
            return CheckResult(
                name="contracts.webhook_delivery",
                status=CheckStatus.FAIL,
                items_checked=1 + payload_check.items_checked,
                message=payload_check.message,
            )
        started = time.perf_counter()
        dispatch(dict(payload))
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        total_checked = 2 + payload_check.items_checked
        if elapsed_ms > max_enqueue_ms:
            return CheckResult(
                name="contracts.webhook_delivery",
                status=CheckStatus.FAIL,
                items_checked=total_checked,
                message=(
                    f"webhook dispatch blocked for {elapsed_ms:.1f}ms, "
                    f"exceeding limit {max_enqueue_ms:.1f}ms"
                ),
                duration_ms=elapsed_ms,
            )
        return CheckResult(
            name="contracts.webhook_delivery",
            status=CheckStatus.PASS,
            items_checked=total_checked,
            message=f"webhook verified and dispatched in {elapsed_ms:.1f}ms",
            duration_ms=elapsed_ms,
        )


def normalize_parity_payload(
    payload: Any,
    *,
    volatile_keys: Collection[str] = DEFAULT_VOLATILE_KEYS,
    redact: bool = False,
) -> Any:
    """Normalize a JSON-like payload for parity comparison or safe snapshot output.

    Replaces volatile timing/trace keys unconditionally. Leaves UUIDs and emails
    intact when `redact=False` so live parity checks never mask data leaks, and
    redacts them only when `redact=True` for committed golden files.
    """
    volatile = {k.lower() for k in volatile_keys}

    def _walk(node: Any) -> Any:
        if isinstance(node, Mapping):
            return {
                str(k): ("<volatile>" if str(k).lower() in volatile else _walk(v))
                for k, v in sorted(node.items(), key=lambda pair: str(pair[0]))
            }
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, str) and redact:
            redacted = _EMAIL_RE.sub("<email>", node)
            redacted = _UUID_RE.sub("<uuid>", redacted)
            return redacted
        return node

    return _walk(payload)


def _diff_nodes(left: Any, right: Any, path: str, diffs: list[str]) -> int:
    """Recursively compare two normalized structures and record differing JSON paths."""
    if type(left) is not type(right):
        diffs.append(path)
        return 1
    if isinstance(left, dict):
        keys = sorted(set(left.keys()) | set(right.keys()))
        if not keys:
            return 1
        compared = 0
        for key in keys:
            child_path = f"{path}.{key}"
            if key not in left or key not in right:
                diffs.append(child_path)
                compared += 1
            else:
                compared += _diff_nodes(left[key], right[key], child_path, diffs)
        return compared
    if isinstance(left, list):
        max_len = max(len(left), len(right))
        if max_len == 0:
            return 1
        compared = 0
        for idx in range(max_len):
            child_path = f"{path}[{idx}]"
            if idx >= len(left) or idx >= len(right):
                diffs.append(child_path)
                compared += 1
            else:
                compared += _diff_nodes(left[idx], right[idx], child_path, diffs)
        return compared
    if left != right:
        diffs.append(path)
    return 1


def compare_parity_responses(
    baseline: Any,
    candidate: Any,
    *,
    volatile_keys: Collection[str] = DEFAULT_VOLATILE_KEYS,
    expected_diffs: Collection[str] = (),
) -> CheckResult:
    """Compare baseline and candidate responses with unredacted semantic fidelity.

    Ignores only volatile timing/trace keys (`redact=False`) and flags both
    unexpected diffs and stale `expected_diffs` allowlist entries.
    """
    norm_base = normalize_parity_payload(baseline, volatile_keys=volatile_keys, redact=False)
    norm_cand = normalize_parity_payload(candidate, volatile_keys=volatile_keys, redact=False)
    diffs: list[str] = []
    compared = _diff_nodes(norm_base, norm_cand, "$", diffs)

    diff_set = set(diffs)
    expected_set = set(expected_diffs)
    unexpected = sorted(diff_set - expected_set)
    stale = sorted(expected_set - diff_set)

    failures: list[str] = []
    if unexpected:
        failures.append(f"unexpected parity diffs: {unexpected}")
    if stale:
        failures.append(f"stale expected_diffs entries: {stale}")

    if failures:
        return CheckResult(
            name="contracts.parity",
            status=CheckStatus.FAIL,
            items_checked=compared,
            message="; ".join(failures),
            details={"unexpected_diffs": unexpected, "stale_expected_diffs": stale},
        )
    return CheckResult(
        name="contracts.parity",
        status=CheckStatus.PASS,
        items_checked=compared,
        message=f"parity matched across {compared} node(s) ({len(diff_set)} expected diff(s))",
    )
