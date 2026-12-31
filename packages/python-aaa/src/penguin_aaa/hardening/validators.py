"""Security-hardening validators for authentication configuration fields."""

from typing import Any
from urllib.parse import urlparse

from cryptography.hazmat.primitives.asymmetric.ec import (
    SECP256R1,
    SECP384R1,
    SECP521R1,
    EllipticCurvePrivateKey,
    EllipticCurvePublicKey,
)
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)

from penguin_aaa.authn.types import MIN_RSA_KEY_BITS


def validate_https_url(url: str, field_name: str) -> None:
    """
    Validate that a URL uses the HTTPS scheme.

    Localhost URLs (127.0.0.1, ::1, localhost) are accepted with either
    HTTP or HTTPS to facilitate local development and testing.

    Args:
        url: The URL string to validate.
        field_name: Field name to include in error messages.

    Raises:
        ValueError: If the URL is empty, malformed, or uses a non-HTTPS
                    scheme for non-localhost hosts.
    """
    if not url or not url.strip():
        raise ValueError(f"{field_name} must not be empty")

    parsed = urlparse(url)

    if not parsed.scheme or not parsed.netloc:
        raise ValueError(f"{field_name} must be a fully-qualified URL, got: {url!r}")

    hostname = parsed.hostname or ""
    is_localhost = hostname in {"localhost", "127.0.0.1", "::1"} or hostname.endswith(".localhost")

    if not is_localhost and parsed.scheme != "https":
        raise ValueError(
            f"{field_name} must use HTTPS for non-localhost URLs, got scheme: {parsed.scheme!r}"
        )


def validate_spiffe_id(spiffe_id: str) -> None:
    """
    Validate that a SPIFFE ID conforms to the spiffe:// URI scheme.

    Args:
        spiffe_id: The SPIFFE ID string to validate.

    Raises:
        ValueError: If the ID does not start with "spiffe://" or is malformed.
    """
    if not spiffe_id or not spiffe_id.strip():
        raise ValueError("SPIFFE ID must not be empty")

    if not spiffe_id.startswith("spiffe://"):
        raise ValueError(f"SPIFFE ID must start with 'spiffe://', got: {spiffe_id!r}")

    # spiffe://trust-domain/...  — trust domain must be non-empty
    remainder = spiffe_id[len("spiffe://") :]
    if not remainder or remainder.startswith("/"):
        raise ValueError(
            f"SPIFFE ID must include a non-empty trust domain after 'spiffe://', got: {spiffe_id!r}"
        )


def validate_algorithm(alg: str, allowed: frozenset[str]) -> None:
    """
    Validate a cryptographic algorithm identifier against an allowlist.

    Always rejects "none", "HS256", "HS384", "HS512", and "ES256" (P-256)
    to prevent algorithm confusion and weak-curve attacks.

    Args:
        alg: The algorithm string to validate (e.g. "ES384").
        allowed: Frozenset of permitted algorithm strings.

    Raises:
        ValueError: If the algorithm is explicitly forbidden or not in the
                    allowed set.
    """
    explicitly_forbidden = {"none", "HS256", "HS384", "HS512", "ES256"}
    if alg in explicitly_forbidden:
        if alg == "ES256":
            raise ValueError(
                "Algorithm 'ES256' (P-256) is explicitly forbidden for security reasons; "
                "use 'ES384' or 'ES512'"
            )
        raise ValueError(f"Algorithm {alg!r} is explicitly forbidden for security reasons")

    if alg not in allowed:
        raise ValueError(f"Algorithm {alg!r} is not in the permitted set: {sorted(allowed)}")


def validate_key_strength(key: Any) -> None:
    """
    Validate that a cryptographic key meets PQC/ECC minimum strength requirements.

    - RSA keys must be at least ``MIN_RSA_KEY_BITS`` (4096) bits.
    - Elliptic curve keys must use P-384 (``secp384r1``) or P-521 (``secp521r1``);
      P-256 (``secp256r1``) and all other curves are rejected.
    - Ed25519 and X25519 keys (<=256-bit curves) are rejected.

    Args:
        key: A public or private key object from ``cryptography``.

    Raises:
        ValueError: If the key violates minimum strength requirements.
    """
    if isinstance(key, (RSAPublicKey, RSAPrivateKey)):
        if key.key_size < MIN_RSA_KEY_BITS:
            raise ValueError(
                f"RSA key size {key.key_size} bits is below the minimum of {MIN_RSA_KEY_BITS} bits"
            )
        return

    if isinstance(key, (EllipticCurvePublicKey, EllipticCurvePrivateKey)):
        curve = key.curve
        if isinstance(curve, SECP256R1):
            raise ValueError(
                "EC curve 'secp256r1' (P-256) is prohibited; "
                "use P-384 (secp384r1) or P-521 (secp521r1)"
            )
        if not isinstance(curve, (SECP384R1, SECP521R1)):
            raise ValueError(
                f"EC curve {curve.name!r} is not permitted; "
                "use P-384 (secp384r1) or P-521 (secp521r1)"
            )
        return

    if isinstance(key, (Ed25519PublicKey, Ed25519PrivateKey, X25519PublicKey, X25519PrivateKey)):
        raise ValueError(
            f"Key type {type(key).__name__} is prohibited (curves <= 256 bits are not permitted)"
        )
