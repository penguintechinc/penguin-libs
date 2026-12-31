"""Elliptic curve classical fallback cryptography (P-384 and P-521 only)."""

from typing import Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import (
    ECDSA,
    EllipticCurve,
    EllipticCurvePrivateKey,
    EllipticCurvePublicKey,
)
from cryptography.hazmat.primitives.asymmetric.mldsa import (
    MLDSA65PrivateKey,
    MLDSA65PublicKey,
    MLDSA87PrivateKey,
    MLDSA87PublicKey,
)
from cryptography.hazmat.primitives.asymmetric.mlkem import (
    MLKEM768PrivateKey,
    MLKEM768PublicKey,
    MLKEM1024PrivateKey,
    MLKEM1024PublicKey,
)

from .pqc import (
    MLDSAPrivateKey,
    MLDSAPublicKey,
    MLKEMPrivateKey,
    MLKEMPublicKey,
    serialize_pqc_private_key,
    serialize_pqc_public_key,
)

ECCurve = Literal["P-384", "P-521"]

_CURVE_MAP: dict[ECCurve, EllipticCurve] = {
    "P-384": ec.SECP384R1(),
    "P-521": ec.SECP521R1(),
}
_UNCOMPRESSED_POINT_LENGTHS: dict[ECCurve, int] = {
    "P-384": 97,
    "P-521": 133,
}
_ALLOWED_CURVE_TYPES = (ec.SECP384R1, ec.SECP521R1)


def _validate_ec_curve(key: EllipticCurvePrivateKey | EllipticCurvePublicKey) -> EllipticCurve:
    """Validate that an EC key uses P-384 (SECP384R1) or P-521 (SECP521R1).

    Args:
        key: Elliptic curve private or public key.

    Returns:
        The validated curve instance.

    Raises:
        ValueError: If the key uses P-256 or any curve other than P-384/P-521.
    """
    curve = key.curve
    if not isinstance(curve, _ALLOWED_CURVE_TYPES):
        raise ValueError(
            f"Unsupported elliptic curve {curve.name!r}; only P-384 (secp384r1) and "
            "P-521 (secp521r1) are allowed"
        )
    return curve


def _hash_for_curve(curve: EllipticCurve) -> hashes.HashAlgorithm:
    """Select the ECDSA digest matching an approved elliptic curve.

    Args:
        curve: Validated P-384 or P-521 curve instance.

    Returns:
        SHA-384 for P-384 or SHA-512 for P-521.
    """
    if isinstance(curve, ec.SECP384R1):
        return hashes.SHA384()
    return hashes.SHA512()


def generate_ec_keypair(
    curve: ECCurve = "P-384",
) -> tuple[EllipticCurvePrivateKey, EllipticCurvePublicKey]:
    """Generate a P-384 or P-521 elliptic curve keypair.

    Args:
        curve: Curve name ("P-384" or "P-521").

    Returns:
        Tuple of (private_key, public_key).

    Raises:
        ValueError: If curve is not "P-384" or "P-521".
    """
    curve_obj = _CURVE_MAP.get(curve)
    if curve_obj is None:
        raise ValueError(f"Unsupported EC curve: {curve!r}; expected 'P-384' or 'P-521'")
    private_key = ec.generate_private_key(curve_obj)
    return private_key, private_key.public_key()


def ecdh_exchange(
    private_key: EllipticCurvePrivateKey,
    peer_public_key: EllipticCurvePublicKey,
) -> bytes:
    """Perform ECDH key exchange using P-384 or P-521 keys.

    Args:
        private_key: Local P-384 or P-521 private key.
        peer_public_key: Peer P-384 or P-521 public key on the same curve.

    Returns:
        Shared secret bytes (48B for P-384, 66B for P-521).

    Raises:
        TypeError: If either argument is not an EllipticCurve key.
        ValueError: If either curve is disallowed (e.g. P-256) or curves do not match.
    """
    if not isinstance(private_key, EllipticCurvePrivateKey):
        raise TypeError(f"Unsupported EC private key type: {type(private_key).__name__}")
    if not isinstance(peer_public_key, EllipticCurvePublicKey):
        raise TypeError(f"Unsupported EC public key type: {type(peer_public_key).__name__}")

    priv_curve = _validate_ec_curve(private_key)
    pub_curve = _validate_ec_curve(peer_public_key)
    if type(priv_curve) is not type(pub_curve):
        raise ValueError(
            f"ECDH curve mismatch: private key uses {priv_curve.name!r}, "
            f"peer public key uses {pub_curve.name!r}"
        )
    return private_key.exchange(ec.ECDH(), peer_public_key)


def ecdsa_sign(private_key: EllipticCurvePrivateKey, message: bytes) -> bytes:
    """Sign a message with ECDSA using SHA-384 (P-384) or SHA-512 (P-521).

    Args:
        private_key: P-384 or P-521 private key.
        message: Message bytes to sign.

    Returns:
        DER-encoded ECDSA signature bytes.

    Raises:
        TypeError: If private_key is not an EllipticCurvePrivateKey.
        ValueError: If private_key uses a disallowed curve.
    """
    if not isinstance(private_key, EllipticCurvePrivateKey):
        raise TypeError(f"Unsupported EC private key type: {type(private_key).__name__}")
    curve = _validate_ec_curve(private_key)
    return private_key.sign(message, ECDSA(_hash_for_curve(curve)))


def ecdsa_verify(
    public_key: EllipticCurvePublicKey,
    message: bytes,
    signature: bytes,
) -> bool:
    """Verify an ECDSA signature using SHA-384 (P-384) or SHA-512 (P-521).

    Args:
        public_key: P-384 or P-521 public key.
        message: Original message bytes.
        signature: DER-encoded signature bytes.

    Returns:
        True if signature is valid, False otherwise.

    Raises:
        TypeError: If public_key is not an EllipticCurvePublicKey.
        ValueError: If public_key uses a disallowed curve.
    """
    if not isinstance(public_key, EllipticCurvePublicKey):
        raise TypeError(f"Unsupported EC public key type: {type(public_key).__name__}")
    curve = _validate_ec_curve(public_key)
    try:
        public_key.verify(signature, message, ECDSA(_hash_for_curve(curve)))
        return True
    except InvalidSignature:
        return False


def serialize_public_key(key: MLKEMPublicKey | MLDSAPublicKey | EllipticCurvePublicKey) -> bytes:
    """Serialize a supported PQC or EC fallback public key.

    ML-KEM and ML-DSA public keys serialize to raw bytes. P-384 and P-521
    public keys serialize to SEC1 uncompressed point format (97B / 133B).

    Args:
        key: ML-KEM, ML-DSA, P-384, or P-521 public key.

    Returns:
        Serialized public key bytes.

    Raises:
        TypeError: If key type is unsupported (including X25519 and Ed25519).
        ValueError: If an EC key uses a disallowed curve (e.g. P-256).
    """
    if isinstance(
        key,
        (MLKEM768PublicKey, MLKEM1024PublicKey, MLDSA65PublicKey, MLDSA87PublicKey),
    ):
        return serialize_pqc_public_key(key)
    if isinstance(key, EllipticCurvePublicKey):
        _validate_ec_curve(key)
        return key.public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint,
        )
    raise TypeError(f"Unsupported public key type: {type(key).__name__}")


def serialize_private_key(
    key: MLKEMPrivateKey | MLDSAPrivateKey | EllipticCurvePrivateKey,
) -> bytes:
    """Serialize a supported PQC or EC fallback private key.

    ML-KEM and ML-DSA private keys serialize to raw seed bytes (64B / 32B).
    P-384 and P-521 private keys serialize to unencrypted PKCS#8 DER bytes.

    Args:
        key: ML-KEM, ML-DSA, P-384, or P-521 private key.

    Returns:
        Serialized private key bytes.

    Raises:
        TypeError: If key type is unsupported (including X25519 and Ed25519).
        ValueError: If an EC key uses a disallowed curve (e.g. P-256).
    """
    if isinstance(
        key,
        (MLKEM768PrivateKey, MLKEM1024PrivateKey, MLDSA65PrivateKey, MLDSA87PrivateKey),
    ):
        return serialize_pqc_private_key(key)
    if isinstance(key, EllipticCurvePrivateKey):
        _validate_ec_curve(key)
        return key.private_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    raise TypeError(f"Unsupported private key type: {type(key).__name__}")


def load_ec_public_key(raw: bytes, curve: ECCurve = "P-384") -> EllipticCurvePublicKey:
    """Load a P-384 or P-521 public key from SEC1 uncompressed point bytes.

    Args:
        raw: SEC1 uncompressed point bytes (97B for P-384, 133B for P-521).
        curve: Expected curve ("P-384" or "P-521").

    Returns:
        Loaded EllipticCurvePublicKey.

    Raises:
        ValueError: If curve is unsupported, length is wrong, or point is invalid.
    """
    curve_obj = _CURVE_MAP.get(curve)
    if curve_obj is None:
        raise ValueError(f"Unsupported EC curve: {curve!r}; expected 'P-384' or 'P-521'")
    expected_len = _UNCOMPRESSED_POINT_LENGTHS[curve]
    if len(raw) != expected_len:
        raise ValueError(
            f"{curve} uncompressed public key must be {expected_len} bytes, got {len(raw)}"
        )
    return EllipticCurvePublicKey.from_encoded_point(curve_obj, raw)


def load_ec_private_key(der: bytes) -> EllipticCurvePrivateKey:
    """Load a P-384 or P-521 private key from unencrypted PKCS#8 DER bytes.

    Args:
        der: Unencrypted PKCS#8 DER-encoded private key bytes.

    Returns:
        Loaded EllipticCurvePrivateKey.

    Raises:
        TypeError: If the decoded key is not an EllipticCurvePrivateKey.
        ValueError: If the DER is invalid or the EC curve is disallowed (e.g. P-256).
    """
    key = serialization.load_der_private_key(der, password=None)
    if not isinstance(key, EllipticCurvePrivateKey):
        raise TypeError(f"Expected EllipticCurvePrivateKey, got {type(key).__name__}")
    _validate_ec_curve(key)
    return key


__all__ = [
    "ECCurve",
    "generate_ec_keypair",
    "ecdh_exchange",
    "ecdsa_sign",
    "ecdsa_verify",
    "serialize_public_key",
    "serialize_private_key",
    "load_ec_public_key",
    "load_ec_private_key",
]
