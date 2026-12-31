"""Post-quantum cryptography primitives (ML-KEM-768/1024, ML-DSA-65/87)."""

from typing import Literal

from cryptography.exceptions import InvalidSignature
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

MLKEMVariant = Literal["ML-KEM-768", "ML-KEM-1024"]
MLDSAVariant = Literal["ML-DSA-65", "ML-DSA-87"]

type MLKEMPrivateKey = MLKEM768PrivateKey | MLKEM1024PrivateKey  # gitleaks:allow (type alias)
type MLKEMPublicKey = MLKEM768PublicKey | MLKEM1024PublicKey
type MLDSAPrivateKey = MLDSA65PrivateKey | MLDSA87PrivateKey  # gitleaks:allow (type alias)
type MLDSAPublicKey = MLDSA65PublicKey | MLDSA87PublicKey

_MLKEM_PUBLIC_KEY_LENGTHS: dict[MLKEMVariant, int] = {
    "ML-KEM-768": 1184,
    "ML-KEM-1024": 1568,
}
_MLKEM_SEED_LENGTH = 64

_MLDSA_PUBLIC_KEY_LENGTHS: dict[MLDSAVariant, int] = {
    "ML-DSA-65": 1952,
    "ML-DSA-87": 2592,
}
_MLDSA_SEED_LENGTH = 32


def generate_mlkem_keypair(
    variant: MLKEMVariant = "ML-KEM-768",
) -> tuple[MLKEMPrivateKey, MLKEMPublicKey]:
    """Generate an ML-KEM key encapsulation keypair.

    Args:
        variant: ML-KEM parameter set ("ML-KEM-768" or "ML-KEM-1024").

    Returns:
        Tuple of (private_key, public_key).

    Raises:
        ValueError: If variant is not supported.
    """
    if variant == "ML-KEM-768":
        priv768 = MLKEM768PrivateKey.generate()
        return priv768, priv768.public_key()
    if variant == "ML-KEM-1024":
        priv1024 = MLKEM1024PrivateKey.generate()
        return priv1024, priv1024.public_key()
    raise ValueError(f"Unsupported ML-KEM variant: {variant!r}")


def mlkem_encapsulate(public_key: MLKEMPublicKey) -> tuple[bytes, bytes]:
    """Encapsulate a shared secret using an ML-KEM public key.

    Args:
        public_key: Recipient ML-KEM-768 or ML-KEM-1024 public key.

    Returns:
        Tuple of (shared_secret, ciphertext).

    Raises:
        TypeError: If public_key is not a supported ML-KEM public key.
    """
    if not isinstance(public_key, (MLKEM768PublicKey, MLKEM1024PublicKey)):
        raise TypeError(f"Unsupported ML-KEM public key type: {type(public_key).__name__}")
    shared_secret, ciphertext = public_key.encapsulate()
    return shared_secret, ciphertext


def mlkem_decapsulate(private_key: MLKEMPrivateKey, ciphertext: bytes) -> bytes:
    """Decapsulate a shared secret using an ML-KEM private key.

    Args:
        private_key: Recipient ML-KEM-768 or ML-KEM-1024 private key.
        ciphertext: ML-KEM ciphertext bytes produced by encapsulation.

    Returns:
        32-byte shared secret.

    Raises:
        TypeError: If private_key is not a supported ML-KEM private key.
        ValueError: If ciphertext has an invalid length for the key variant.
    """
    if not isinstance(private_key, (MLKEM768PrivateKey, MLKEM1024PrivateKey)):
        raise TypeError(f"Unsupported ML-KEM private key type: {type(private_key).__name__}")
    return private_key.decapsulate(ciphertext)


def generate_mldsa_keypair(
    variant: MLDSAVariant = "ML-DSA-65",
) -> tuple[MLDSAPrivateKey, MLDSAPublicKey]:
    """Generate an ML-DSA digital signature keypair.

    Args:
        variant: ML-DSA parameter set ("ML-DSA-65" or "ML-DSA-87").

    Returns:
        Tuple of (private_key, public_key).

    Raises:
        ValueError: If variant is not supported.
    """
    if variant == "ML-DSA-65":
        priv65 = MLDSA65PrivateKey.generate()
        return priv65, priv65.public_key()
    if variant == "ML-DSA-87":
        priv87 = MLDSA87PrivateKey.generate()
        return priv87, priv87.public_key()
    raise ValueError(f"Unsupported ML-DSA variant: {variant!r}")


def mldsa_sign(
    private_key: MLDSAPrivateKey,
    message: bytes,
    *,
    context: bytes | None = None,
) -> bytes:
    """Sign a message with ML-DSA.

    Args:
        private_key: ML-DSA-65 or ML-DSA-87 private key.
        message: Message bytes to sign.
        context: Optional domain-separation context string.

    Returns:
        Signature bytes.

    Raises:
        TypeError: If private_key is not a supported ML-DSA private key.
        ValueError: If context exceeds the FIPS 204 maximum length.
    """
    if not isinstance(private_key, (MLDSA65PrivateKey, MLDSA87PrivateKey)):
        raise TypeError(f"Unsupported ML-DSA private key type: {type(private_key).__name__}")
    return private_key.sign(message, context)


def mldsa_verify(
    public_key: MLDSAPublicKey,
    message: bytes,
    signature: bytes,
    *,
    context: bytes | None = None,
) -> bool:
    """Verify an ML-DSA signature.

    Args:
        public_key: ML-DSA-65 or ML-DSA-87 public key.
        message: Original message bytes.
        signature: Signature bytes to verify.
        context: Optional domain-separation context string.

    Returns:
        True if the signature is valid, False otherwise.

    Raises:
        TypeError: If public_key is not a supported ML-DSA public key.
    """
    if not isinstance(public_key, (MLDSA65PublicKey, MLDSA87PublicKey)):
        raise TypeError(f"Unsupported ML-DSA public key type: {type(public_key).__name__}")
    try:
        public_key.verify(signature, message, context)
        return True
    except InvalidSignature:
        return False


def serialize_pqc_public_key(key: MLKEMPublicKey | MLDSAPublicKey) -> bytes:
    """Serialize an ML-KEM or ML-DSA public key to raw bytes.

    Args:
        key: Supported ML-KEM or ML-DSA public key.

    Returns:
        Raw FIPS 203/204 public key bytes.

    Raises:
        TypeError: If key is not a supported PQC public key.
    """
    if isinstance(
        key,
        (MLKEM768PublicKey, MLKEM1024PublicKey, MLDSA65PublicKey, MLDSA87PublicKey),
    ):
        return key.public_bytes_raw()
    raise TypeError(f"Unsupported PQC public key type: {type(key).__name__}")


def serialize_pqc_private_key(key: MLKEMPrivateKey | MLDSAPrivateKey) -> bytes:
    """Serialize an ML-KEM or ML-DSA private key to its raw seed bytes.

    ML-KEM private keys serialize to a 64-byte seed; ML-DSA private keys
    serialize to a 32-byte seed.

    Args:
        key: Supported ML-KEM or ML-DSA private key.

    Returns:
        Raw seed bytes suitable for reloading via ``from_seed_bytes``.

    Raises:
        TypeError: If key is not a supported PQC private key.
    """
    if isinstance(
        key,
        (MLKEM768PrivateKey, MLKEM1024PrivateKey, MLDSA65PrivateKey, MLDSA87PrivateKey),
    ):
        return key.private_bytes_raw()
    raise TypeError(f"Unsupported PQC private key type: {type(key).__name__}")


def load_mlkem_public_key(raw: bytes, variant: MLKEMVariant = "ML-KEM-768") -> MLKEMPublicKey:
    """Load an ML-KEM public key from raw bytes.

    Args:
        raw: Raw public key bytes (1184B for ML-KEM-768, 1568B for ML-KEM-1024).
        variant: ML-KEM parameter set ("ML-KEM-768" or "ML-KEM-1024").

    Returns:
        Loaded ML-KEM public key.

    Raises:
        ValueError: If variant is unsupported or raw length does not match.
    """
    expected_len = _MLKEM_PUBLIC_KEY_LENGTHS.get(variant)
    if expected_len is None:
        raise ValueError(f"Unsupported ML-KEM variant: {variant!r}")
    if len(raw) != expected_len:
        raise ValueError(f"{variant} public key must be {expected_len} bytes, got {len(raw)}")
    if variant == "ML-KEM-768":
        return MLKEM768PublicKey.from_public_bytes(raw)
    return MLKEM1024PublicKey.from_public_bytes(raw)


def load_mlkem_private_key(seed: bytes, variant: MLKEMVariant = "ML-KEM-768") -> MLKEMPrivateKey:
    """Load an ML-KEM private key from its 64-byte seed.

    Args:
        seed: Raw 64-byte ML-KEM seed.
        variant: ML-KEM parameter set ("ML-KEM-768" or "ML-KEM-1024").

    Returns:
        Loaded ML-KEM private key.

    Raises:
        ValueError: If variant is unsupported or seed is not 64 bytes.
    """
    if variant not in _MLKEM_PUBLIC_KEY_LENGTHS:
        raise ValueError(f"Unsupported ML-KEM variant: {variant!r}")
    if len(seed) != _MLKEM_SEED_LENGTH:
        raise ValueError(
            f"{variant} private key seed must be {_MLKEM_SEED_LENGTH} bytes, got {len(seed)}"
        )
    if variant == "ML-KEM-768":
        return MLKEM768PrivateKey.from_seed_bytes(seed)
    return MLKEM1024PrivateKey.from_seed_bytes(seed)


def load_mldsa_public_key(raw: bytes, variant: MLDSAVariant = "ML-DSA-65") -> MLDSAPublicKey:
    """Load an ML-DSA public key from raw bytes.

    Args:
        raw: Raw public key bytes (1952B for ML-DSA-65, 2592B for ML-DSA-87).
        variant: ML-DSA parameter set ("ML-DSA-65" or "ML-DSA-87").

    Returns:
        Loaded ML-DSA public key.

    Raises:
        ValueError: If variant is unsupported or raw length does not match.
    """
    expected_len = _MLDSA_PUBLIC_KEY_LENGTHS.get(variant)
    if expected_len is None:
        raise ValueError(f"Unsupported ML-DSA variant: {variant!r}")
    if len(raw) != expected_len:
        raise ValueError(f"{variant} public key must be {expected_len} bytes, got {len(raw)}")
    if variant == "ML-DSA-65":
        return MLDSA65PublicKey.from_public_bytes(raw)
    return MLDSA87PublicKey.from_public_bytes(raw)


def load_mldsa_private_key(seed: bytes, variant: MLDSAVariant = "ML-DSA-65") -> MLDSAPrivateKey:
    """Load an ML-DSA private key from its 32-byte seed.

    Args:
        seed: Raw 32-byte ML-DSA seed.
        variant: ML-DSA parameter set ("ML-DSA-65" or "ML-DSA-87").

    Returns:
        Loaded ML-DSA private key.

    Raises:
        ValueError: If variant is unsupported or seed is not 32 bytes.
    """
    if variant not in _MLDSA_PUBLIC_KEY_LENGTHS:
        raise ValueError(f"Unsupported ML-DSA variant: {variant!r}")
    if len(seed) != _MLDSA_SEED_LENGTH:
        raise ValueError(
            f"{variant} private key seed must be {_MLDSA_SEED_LENGTH} bytes, got {len(seed)}"
        )
    if variant == "ML-DSA-65":
        return MLDSA65PrivateKey.from_seed_bytes(seed)
    return MLDSA87PrivateKey.from_seed_bytes(seed)


__all__ = [
    "MLKEMVariant",
    "MLDSAVariant",
    "MLKEMPrivateKey",
    "MLKEMPublicKey",
    "MLDSAPrivateKey",
    "MLDSAPublicKey",
    "generate_mlkem_keypair",
    "mlkem_encapsulate",
    "mlkem_decapsulate",
    "generate_mldsa_keypair",
    "mldsa_sign",
    "mldsa_verify",
    "serialize_pqc_public_key",
    "serialize_pqc_private_key",
    "load_mlkem_public_key",
    "load_mlkem_private_key",
    "load_mldsa_public_key",
    "load_mldsa_private_key",
]
