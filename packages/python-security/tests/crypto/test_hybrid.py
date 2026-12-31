"""Tests for versioned hybrid encryption (ML-KEM-768/1024, P-384/P-521 + AES-256-GCM)."""

from typing import Any

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, x25519

from penguin_security.crypto.ecc import generate_ec_keypair
from penguin_security.crypto.hybrid import hybrid_decrypt, hybrid_encrypt
from penguin_security.crypto.pqc import generate_mldsa_keypair, generate_mlkem_keypair


def _make_keypair(suite: str) -> tuple[Any, Any, int, int]:
    """Return (private_key, public_key, version_byte, kem_length) for a hybrid suite."""
    if suite == "ML-KEM-768":
        priv, pub = generate_mlkem_keypair("ML-KEM-768")
        return priv, pub, 0x01, 1088
    if suite == "ML-KEM-1024":
        priv, pub = generate_mlkem_keypair("ML-KEM-1024")
        return priv, pub, 0x02, 1568
    if suite == "P-384":
        priv, pub = generate_ec_keypair("P-384")
        return priv, pub, 0x03, 97
    priv, pub = generate_ec_keypair("P-521")
    return priv, pub, 0x04, 133


_ALL_SUITES = ["ML-KEM-768", "ML-KEM-1024", "P-384", "P-521"]


class TestHybridEncryption:
    """Tests for versioned PQC and ECC-fallback hybrid encryption."""

    @pytest.mark.parametrize("suite", _ALL_SUITES)
    def test_hybrid_roundtrip_and_wire_format(self, suite: str) -> None:
        """Each suite encrypts with expected version byte, header size, and roundtrips."""
        priv, pub, version, kem_len = _make_keypair(suite)
        plaintext = b"Secret hybrid payload"

        ct = hybrid_encrypt(plaintext, pub)
        assert ct[0] == version
        assert len(ct) == 1 + kem_len + 12 + len(plaintext) + 16
        assert hybrid_decrypt(ct, priv) == plaintext

    @pytest.mark.parametrize("suite", _ALL_SUITES)
    def test_hybrid_string_unicode_empty_plaintext(self, suite: str) -> None:
        """String, Unicode, and empty plaintexts roundtrip across every suite."""
        priv, pub, _, kem_len = _make_keypair(suite)

        empty_ct = hybrid_encrypt(b"", pub)
        assert len(empty_ct) == 1 + kem_len + 12 + 16
        assert hybrid_decrypt(empty_ct, priv) == b""

        text = "こんにちは世界 🌍"
        assert hybrid_decrypt(hybrid_encrypt(text, pub), priv) == text.encode()

    def test_hybrid_large_plaintext_mlkem768(self) -> None:
        """Default ML-KEM-768 hybrid encryption handles 1 MB payloads."""
        priv, pub = generate_mlkem_keypair("ML-KEM-768")
        plaintext = b"x" * (1024 * 1024)
        assert hybrid_decrypt(hybrid_encrypt(plaintext, pub), priv) == plaintext

    @pytest.mark.parametrize("suite", _ALL_SUITES)
    def test_hybrid_randomness_and_wrong_key(self, suite: str) -> None:
        """Repeated encryptions differ and decrypting with the wrong key raises InvalidTag."""
        _, pub, _, _ = _make_keypair(suite)
        wrong_priv, _, _, _ = _make_keypair(suite)

        ct1 = hybrid_encrypt(b"same message", pub)
        ct2 = hybrid_encrypt(b"same message", pub)
        assert ct1 != ct2

        with pytest.raises(InvalidTag):
            hybrid_decrypt(ct1, wrong_priv)

    @pytest.mark.parametrize("suite", _ALL_SUITES)
    def test_hybrid_tamper_aad_nonce_ct_tag(self, suite: str) -> None:
        """Tampering with KEM blob/AAD, nonce, ciphertext, or tag fails decryption."""
        priv, pub, _, kem_len = _make_keypair(suite)
        ct = hybrid_encrypt(b"authenticated payload", pub)

        # Tampering with nonce, ciphertext, or tag must always raise InvalidTag.
        for index in (1 + kem_len, 1 + kem_len + 12, len(ct) - 1):
            tampered = bytearray(ct)
            tampered[index] ^= 0xFF
            with pytest.raises(InvalidTag):
                hybrid_decrypt(bytes(tampered), priv)

        # Tampering with the KEM/ephemeral blob raises InvalidTag (ML-KEM) or ValueError
        # if an EC uncompressed point becomes invalid during decoding.
        expected_exc: type[Exception] | tuple[type[Exception], ...] = (
            InvalidTag if suite.startswith("ML-KEM") else (InvalidTag, ValueError)
        )
        for index in (1, 1 + kem_len // 2):
            tampered = bytearray(ct)
            tampered[index] ^= 0xFF
            with pytest.raises(expected_exc):
                hybrid_decrypt(bytes(tampered), priv)

    @pytest.mark.parametrize(
        ("suite", "hkdf_info"),
        [
            ("ML-KEM-768", b"penguin-hybrid-mlkem768-v2"),
            ("ML-KEM-1024", b"penguin-hybrid-mlkem1024-v2"),
            ("P-384", b"penguin-hybrid-p384-v2"),
            ("P-521", b"penguin-hybrid-p521-v2"),
        ],
    )
    def test_hybrid_binds_header_and_kem_as_aad(self, suite: str, hkdf_info: bytes) -> None:
        """AES-GCM fails with InvalidTag if AAD omits or alters header_and_kem."""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        from penguin_security.crypto.ecc import ecdh_exchange, serialize_public_key
        from penguin_security.crypto.kdf import derive_key_hkdf
        from penguin_security.crypto.pqc import mlkem_encapsulate

        priv, pub, version, _ = _make_keypair(suite)
        if suite.startswith("ML-KEM"):
            shared_secret, kem_blob = mlkem_encapsulate(pub)
        else:
            eph_priv, eph_pub = generate_ec_keypair("P-384" if suite == "P-384" else "P-521")
            shared_secret = ecdh_exchange(eph_priv, pub)
            kem_blob = serialize_public_key(eph_pub)

        aes_key = derive_key_hkdf(shared_secret, salt=None, info=hkdf_info, length=32)
        header_and_kem = bytes([version]) + kem_blob
        nonce = b"\x11" * 12

        # Encrypting with wrong AAD must fail hybrid_decrypt even with the exact same key/KEM.
        bad_ct = header_and_kem + nonce + AESGCM(aes_key).encrypt(nonce, b"payload", None)
        with pytest.raises(InvalidTag):
            hybrid_decrypt(bad_ct, priv)

    def test_hybrid_tampered_version_byte_rejected(self) -> None:
        """Changing the wire version byte fails loudly with ValueError."""
        priv, pub = generate_mlkem_keypair("ML-KEM-768")
        ct = bytearray(hybrid_encrypt(b"payload", pub))
        ct[0] = 0x02
        with pytest.raises(ValueError, match="Hybrid version mismatch"):
            hybrid_decrypt(bytes(ct), priv)

    def test_hybrid_mismatched_version_and_key_rejected(self) -> None:
        """Decrypting a valid ciphertext with a key from another suite raises ValueError."""
        _, pub_768 = generate_mlkem_keypair("ML-KEM-768")
        priv_1024, _ = generate_mlkem_keypair("ML-KEM-1024")
        priv_p384, _ = generate_ec_keypair("P-384")
        priv_p521, pub_p521 = generate_ec_keypair("P-521")

        ct_768 = hybrid_encrypt(b"payload", pub_768)
        with pytest.raises(ValueError, match="Hybrid version mismatch"):
            hybrid_decrypt(ct_768, priv_1024)
        with pytest.raises(ValueError, match="Hybrid version mismatch"):
            hybrid_decrypt(ct_768, priv_p384)
        with pytest.raises(ValueError, match="Hybrid version mismatch"):
            hybrid_decrypt(ct_768, priv_p521)

        ct_p521 = hybrid_encrypt(b"payload", pub_p521)
        with pytest.raises(ValueError, match="Hybrid version mismatch"):
            hybrid_decrypt(ct_p521, priv_p384)

    def test_hybrid_unknown_version_and_truncated_input(self) -> None:
        """Empty, unknown-version, and truncated bundles raise ValueError."""
        priv, pub = generate_mlkem_keypair("ML-KEM-768")

        with pytest.raises(ValueError, match="Ciphertext too short"):
            hybrid_decrypt(b"", priv)

        for bad_version in (0x00, 0x05, 0xFF):
            with pytest.raises(ValueError, match="Unsupported hybrid ciphertext version"):
                hybrid_decrypt(bytes([bad_version]) + b"\x00" * 1200, priv)

        ct = hybrid_encrypt(b"hello", pub)
        with pytest.raises(ValueError, match="Ciphertext too short"):
            hybrid_decrypt(ct[:-1][: 1 + 1088 + 12 + 15], priv)

    def test_hybrid_rejects_p256_x25519_ed25519_and_mldsa(self) -> None:
        """Hybrid encrypt and decrypt reject P-256, X25519, Ed25519, and ML-DSA keys."""
        _, pub_768 = generate_mlkem_keypair("ML-KEM-768")
        ct_768 = hybrid_encrypt(b"hello", pub_768)

        p256_priv = ec.generate_private_key(ec.SECP256R1())
        with pytest.raises(ValueError, match="Unsupported elliptic curve"):
            hybrid_encrypt(b"hello", p256_priv.public_key())
        with pytest.raises(ValueError, match="Unsupported elliptic curve"):
            hybrid_decrypt(ct_768, p256_priv)

        x_priv = x25519.X25519PrivateKey.generate()
        ed_priv = ed25519.Ed25519PrivateKey.generate()
        dsa_priv, dsa_pub = generate_mldsa_keypair()

        for bad_pub in (x_priv.public_key(), ed_priv.public_key(), dsa_pub):
            with pytest.raises(TypeError, match="Unsupported hybrid recipient public key type"):
                hybrid_encrypt(b"hello", bad_pub)  # type: ignore[arg-type]

        for bad_priv in (x_priv, ed_priv, dsa_priv):
            with pytest.raises(TypeError, match="Unsupported hybrid recipient private key type"):
                hybrid_decrypt(ct_768, bad_priv)  # type: ignore[arg-type]
