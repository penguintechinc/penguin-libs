"""Hybrid encryption (ML-KEM-768/1024 and P-384/P-521 ECDH fallback + AES-256-GCM)."""

import os
from dataclasses import dataclass

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import (
    EllipticCurvePrivateKey,
    EllipticCurvePublicKey,
)
from cryptography.hazmat.primitives.asymmetric.mlkem import (
    MLKEM768PrivateKey,
    MLKEM768PublicKey,
    MLKEM1024PrivateKey,
    MLKEM1024PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .ecc import (
    ECCurve,
    _validate_ec_curve,
    ecdh_exchange,
    generate_ec_keypair,
    load_ec_public_key,
    serialize_public_key,
)
from .kdf import derive_key_hkdf
from .pqc import (
    MLKEMPrivateKey,
    MLKEMPublicKey,
    mlkem_decapsulate,
    mlkem_encapsulate,
)

HybridRecipientPublicKey = MLKEMPublicKey | EllipticCurvePublicKey
HybridRecipientPrivateKey = MLKEMPrivateKey | EllipticCurvePrivateKey

_VERSION_MLKEM_768 = 0x01
_VERSION_MLKEM_1024 = 0x02
_VERSION_P384 = 0x03
_VERSION_P521 = 0x04

_NONCE_LENGTH = 12
_TAG_LENGTH = 16


@dataclass(frozen=True, slots=True)
class _SuiteParams:
    """Parameters for a versioned hybrid encryption suite."""

    kem_length: int
    hkdf_info: bytes


_SUITES: dict[int, _SuiteParams] = {
    _VERSION_MLKEM_768: _SuiteParams(kem_length=1088, hkdf_info=b"penguin-hybrid-mlkem768-v2"),
    _VERSION_MLKEM_1024: _SuiteParams(kem_length=1568, hkdf_info=b"penguin-hybrid-mlkem1024-v2"),
    _VERSION_P384: _SuiteParams(kem_length=97, hkdf_info=b"penguin-hybrid-p384-v2"),
    _VERSION_P521: _SuiteParams(kem_length=133, hkdf_info=b"penguin-hybrid-p521-v2"),
}


def _curve_to_version_and_name(curve: ec.EllipticCurve) -> tuple[int, ECCurve]:
    """Map a validated elliptic curve to its hybrid wire version and label.

    Args:
        curve: Validated P-384 or P-521 curve instance.

    Returns:
        Tuple of (version_byte, curve_name).
    """
    if isinstance(curve, ec.SECP384R1):
        return _VERSION_P384, "P-384"
    return _VERSION_P521, "P-521"


def _private_key_version(private_key: HybridRecipientPrivateKey) -> int:
    """Validate recipient private key and return its expected hybrid wire version.

    Args:
        private_key: Recipient ML-KEM or P-384/P-521 private key.

    Returns:
        Expected wire version byte.

    Raises:
        TypeError: If key type is unsupported (including X25519, Ed25519, ML-DSA).
        ValueError: If an EC key uses a disallowed curve (e.g. P-256).
    """
    if isinstance(private_key, MLKEM768PrivateKey):
        return _VERSION_MLKEM_768
    if isinstance(private_key, MLKEM1024PrivateKey):
        return _VERSION_MLKEM_1024
    if isinstance(private_key, EllipticCurvePrivateKey):
        curve = _validate_ec_curve(private_key)
        version, _ = _curve_to_version_and_name(curve)
        return version
    raise TypeError(f"Unsupported hybrid recipient private key type: {type(private_key).__name__}")


def hybrid_encrypt(
    plaintext: bytes | str,
    recipient_public_key: HybridRecipientPublicKey,
) -> bytes:
    """Encrypt using versioned hybrid encryption (ML-KEM or P-384/P-521 + AES-256-GCM).

    Wire format: ``version (1B) || kem_ct_or_ephemeral_pub || nonce (12B) || aead_ct (>=16B)``.
    The prefix ``bytes([version]) + kem_ct_or_ephemeral_pub`` is passed as AES-GCM AAD,
    and the AES-256 key is derived via HKDF-SHA256 with algorithm-specific info.

    Args:
        plaintext: Data to encrypt (bytes or str).
        recipient_public_key: Recipient ML-KEM-768, ML-KEM-1024, P-384, or P-521 public key.

    Returns:
        Encrypted bundle matching the versioned wire format.

    Raises:
        TypeError: If recipient_public_key is unsupported (e.g. X25519, Ed25519, ML-DSA).
        ValueError: If an EC recipient public key uses a disallowed curve (e.g. P-256).
    """
    if isinstance(plaintext, str):
        plaintext = plaintext.encode()

    if isinstance(recipient_public_key, MLKEM768PublicKey):
        version = _VERSION_MLKEM_768
        shared_secret, kem_blob = mlkem_encapsulate(recipient_public_key)
    elif isinstance(recipient_public_key, MLKEM1024PublicKey):
        version = _VERSION_MLKEM_1024
        shared_secret, kem_blob = mlkem_encapsulate(recipient_public_key)
    elif isinstance(recipient_public_key, EllipticCurvePublicKey):
        curve = _validate_ec_curve(recipient_public_key)
        version, curve_name = _curve_to_version_and_name(curve)
        ephemeral_private, ephemeral_public = generate_ec_keypair(curve_name)
        shared_secret = ecdh_exchange(ephemeral_private, recipient_public_key)
        kem_blob = serialize_public_key(ephemeral_public)
    else:
        raise TypeError(
            f"Unsupported hybrid recipient public key type: {type(recipient_public_key).__name__}"
        )

    suite = _SUITES[version]
    aes_key = derive_key_hkdf(
        input_key_material=shared_secret,
        salt=None,
        info=suite.hkdf_info,
        length=32,
    )

    header_and_kem = bytes([version]) + kem_blob
    nonce = os.urandom(_NONCE_LENGTH)
    aead_ct = AESGCM(aes_key).encrypt(nonce, plaintext, header_and_kem)
    return header_and_kem + nonce + aead_ct


def hybrid_decrypt(
    ciphertext: bytes,
    recipient_private_key: HybridRecipientPrivateKey,
) -> bytes:
    """Decrypt a versioned hybrid encryption bundle.

    Args:
        ciphertext: Encrypted bundle from ``hybrid_encrypt``.
        recipient_private_key: Recipient ML-KEM-768, ML-KEM-1024, P-384, or P-521 private key.

    Returns:
        Decrypted plaintext bytes.

    Raises:
        InvalidTag: If the ciphertext, nonce, header, or KEM blob is tampered or key is wrong.
        TypeError: If recipient_private_key is unsupported (e.g. X25519, Ed25519, ML-DSA).
        ValueError: If curve is disallowed, version is unknown, key mismatches version,
            or ciphertext is truncated.
    """
    expected_version = _private_key_version(recipient_private_key)
    if len(ciphertext) < 1:
        raise ValueError("Ciphertext too short")

    version = ciphertext[0]
    suite = _SUITES.get(version)
    if suite is None:
        raise ValueError(f"Unsupported hybrid ciphertext version: 0x{version:02x}")

    if version != expected_version:
        raise ValueError(
            f"Hybrid version mismatch: ciphertext uses 0x{version:02x}, "
            f"but private key expects 0x{expected_version:02x}"
        )

    min_length = 1 + suite.kem_length + _NONCE_LENGTH + _TAG_LENGTH
    if len(ciphertext) < min_length:
        raise ValueError(
            f"Ciphertext too short: expected at least {min_length} bytes, got {len(ciphertext)}"
        )

    kem_end = 1 + suite.kem_length
    nonce_end = kem_end + _NONCE_LENGTH
    header_and_kem = ciphertext[:kem_end]
    kem_blob = ciphertext[1:kem_end]
    nonce = ciphertext[kem_end:nonce_end]
    aead_ct = ciphertext[nonce_end:]

    if isinstance(recipient_private_key, (MLKEM768PrivateKey, MLKEM1024PrivateKey)):
        shared_secret = mlkem_decapsulate(recipient_private_key, kem_blob)
    else:
        curve_name: ECCurve = "P-384" if version == _VERSION_P384 else "P-521"
        ephemeral_public = load_ec_public_key(kem_blob, curve_name)
        shared_secret = ecdh_exchange(recipient_private_key, ephemeral_public)

    aes_key = derive_key_hkdf(
        input_key_material=shared_secret,
        salt=None,
        info=suite.hkdf_info,
        length=32,
    )
    return AESGCM(aes_key).decrypt(nonce, aead_ct, header_and_kem)


__all__ = [
    "HybridRecipientPublicKey",
    "HybridRecipientPrivateKey",
    "hybrid_encrypt",
    "hybrid_decrypt",
]
