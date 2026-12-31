"""Crypto module - Modern post-quantum cryptographic primitives for PenguinTech applications.

Provides:
- Symmetric encryption: AES-256-GCM
- Key derivation: Argon2id, HKDF
- Post-quantum cryptography: ML-KEM-768/1024 (KEM), ML-DSA-65/87 (signatures)
- Elliptic curve classical fallback: P-384 / P-521 (ECDH, ECDSA)
- Hybrid encryption: versioned ML-KEM-768/1024 or P-384/P-521 + AES-256-GCM
- Hashing: SHA-256, SHA-512, BLAKE2b, HMAC-SHA256
- Envelope encryption (`penguin_security.crypto.envelope`): versioned
  AES-256-GCM field encryption, KMS DEK wrap/unwrap providers, a
  bounded/epoch-checked DEK cache, and HKDF blind-index helpers for
  per-tenant field encryption.

Formerly the standalone `penguin-crypto` package, folded in as a submodule
so `penguin-security` is the one package with a working PyPI publisher.
These primitives pull in heavy dependencies (`cryptography>=50.0.0`,
`argon2-cffi`) that the rest of `penguin-security` does not need, so they
live behind the `penguin-security[crypto]` extra rather than the base install.
"""

try:
    from . import envelope
    from .ecc import (
        ECCurve,
        ecdh_exchange,
        ecdsa_sign,
        ecdsa_verify,
        generate_ec_keypair,
        load_ec_private_key,
        load_ec_public_key,
        serialize_private_key,
        serialize_public_key,
    )
    from .hashing import blake2b, hmac_sha256, sha256, sha512
    from .hybrid import (
        HybridRecipientPrivateKey,
        HybridRecipientPublicKey,
        hybrid_decrypt,
        hybrid_encrypt,
    )
    from .kdf import (
        derive_key,
        derive_key_argon2id,
        derive_key_hkdf,
        generate_salt,
    )
    from .pqc import (
        MLDSAPrivateKey,
        MLDSAPublicKey,
        MLDSAVariant,
        MLKEMPrivateKey,
        MLKEMPublicKey,
        MLKEMVariant,
        generate_mldsa_keypair,
        generate_mlkem_keypair,
        load_mldsa_private_key,
        load_mldsa_public_key,
        load_mlkem_private_key,
        load_mlkem_public_key,
        mldsa_sign,
        mldsa_verify,
        mlkem_decapsulate,
        mlkem_encapsulate,
        serialize_pqc_private_key,
        serialize_pqc_public_key,
    )
    from .symmetric import decrypt, encrypt, generate_key
except ImportError as exc:  # pragma: no cover - exercised via subprocess in tests
    raise ImportError(
        "penguin_security.crypto requires the 'crypto' extra. "
        "Install it with: pip install 'penguin-security[crypto]'"
    ) from exc

__all__ = [
    "envelope",
    # Symmetric
    "encrypt",
    "decrypt",
    "generate_key",
    # KDF
    "generate_salt",
    "derive_key",
    "derive_key_argon2id",
    "derive_key_hkdf",
    # PQC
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
    # ECC (P-384 / P-521 classical fallback)
    "ECCurve",
    "generate_ec_keypair",
    "ecdh_exchange",
    "ecdsa_sign",
    "ecdsa_verify",
    "serialize_public_key",
    "serialize_private_key",
    "load_ec_public_key",
    "load_ec_private_key",
    # Hybrid
    "HybridRecipientPublicKey",
    "HybridRecipientPrivateKey",
    "hybrid_encrypt",
    "hybrid_decrypt",
    # Hashing
    "sha256",
    "sha512",
    "blake2b",
    "hmac_sha256",
]
