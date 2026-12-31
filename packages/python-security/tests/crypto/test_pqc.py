"""Tests for post-quantum cryptography primitives (ML-KEM-768/1024, ML-DSA-65/87)."""

import pytest
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, mldsa, x25519

from penguin_security.crypto.pqc import (
    MLDSAVariant,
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


class TestMLKEM:
    """Tests for ML-KEM-768 and ML-KEM-1024 key encapsulation."""

    def test_default_variant_is_mlkem_768(self) -> None:
        """Default ML-KEM keypair variant is ML-KEM-768 (1184B public key)."""
        priv, pub = generate_mlkem_keypair()
        assert len(serialize_pqc_public_key(pub)) == 1184
        assert len(serialize_pqc_private_key(priv)) == 64

    @pytest.mark.parametrize(
        ("variant", "pub_len", "ct_len"),
        [
            ("ML-KEM-768", 1184, 1088),
            ("ML-KEM-1024", 1568, 1568),
        ],
    )
    def test_mlkem_roundtrip(self, variant: MLKEMVariant, pub_len: int, ct_len: int) -> None:
        """Encapsulation and decapsulation produce matching 32-byte shared secrets."""
        priv, pub = generate_mlkem_keypair(variant)
        shared_enc, ct = mlkem_encapsulate(pub)
        shared_dec = mlkem_decapsulate(priv, ct)

        assert len(serialize_pqc_public_key(pub)) == pub_len
        assert len(serialize_pqc_private_key(priv)) == 64
        assert len(shared_enc) == 32
        assert len(ct) == ct_len
        assert shared_dec == shared_enc

    @pytest.mark.parametrize("variant", ["ML-KEM-768", "ML-KEM-1024"])
    def test_mlkem_wrong_key_implicit_rejection(self, variant: MLKEMVariant) -> None:
        """Decapsulating with the wrong ML-KEM private key yields a different secret."""
        _, pub = generate_mlkem_keypair(variant)
        other_priv, _ = generate_mlkem_keypair(variant)
        shared_enc, ct = mlkem_encapsulate(pub)
        assert mlkem_decapsulate(other_priv, ct) != shared_enc

    @pytest.mark.parametrize("variant", ["ML-KEM-768", "ML-KEM-1024"])
    def test_mlkem_tampered_ciphertext_changes_secret(self, variant: MLKEMVariant) -> None:
        """Flipping a bit in ML-KEM ciphertext yields a different shared secret."""
        priv, pub = generate_mlkem_keypair(variant)
        shared_enc, ct = mlkem_encapsulate(pub)
        tampered = bytearray(ct)
        tampered[0] ^= 0xFF
        assert mlkem_decapsulate(priv, bytes(tampered)) != shared_enc

    @pytest.mark.parametrize("variant", ["ML-KEM-768", "ML-KEM-1024"])
    def test_mlkem_serialize_load_roundtrip(self, variant: MLKEMVariant) -> None:
        """ML-KEM public key and 64-byte seed roundtrip cleanly."""
        priv, pub = generate_mlkem_keypair(variant)
        raw_pub = serialize_pqc_public_key(pub)
        seed = serialize_pqc_private_key(priv)

        loaded_pub = load_mlkem_public_key(raw_pub, variant)
        loaded_priv = load_mlkem_private_key(seed, variant)

        shared_enc, ct = mlkem_encapsulate(loaded_pub)
        assert mlkem_decapsulate(loaded_priv, ct) == shared_enc
        assert serialize_pqc_public_key(loaded_pub) == raw_pub
        assert serialize_pqc_private_key(loaded_priv) == seed

    def test_mlkem_invalid_variant_rejected(self) -> None:
        """Unsupported ML-KEM variants raise ValueError."""
        with pytest.raises(ValueError, match="Unsupported ML-KEM variant"):
            generate_mlkem_keypair("ML-KEM-512")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="Unsupported ML-KEM variant"):
            load_mlkem_public_key(b"\x00" * 1184, "ML-KEM-512")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="Unsupported ML-KEM variant"):
            load_mlkem_private_key(b"\x00" * 64, "ML-KEM-512")  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        ("variant", "bad_len"),
        [
            ("ML-KEM-768", 1183),
            ("ML-KEM-768", 1568),
            ("ML-KEM-1024", 1184),
            ("ML-KEM-1024", 1569),
        ],
    )
    def test_load_mlkem_public_key_wrong_length(self, variant: MLKEMVariant, bad_len: int) -> None:
        """Loading an ML-KEM public key with wrong byte length raises ValueError."""
        with pytest.raises(ValueError, match=f"{variant} public key must be"):
            load_mlkem_public_key(b"\x00" * bad_len, variant)

    @pytest.mark.parametrize("variant", ["ML-KEM-768", "ML-KEM-1024"])
    @pytest.mark.parametrize("bad_len", [0, 32, 63, 65])
    def test_load_mlkem_private_key_wrong_length(self, variant: MLKEMVariant, bad_len: int) -> None:
        """Loading an ML-KEM private seed with wrong byte length raises ValueError."""
        with pytest.raises(ValueError, match=f"{variant} private key seed must be 64 bytes"):
            load_mlkem_private_key(b"\x00" * bad_len, variant)

    def test_mlkem_wrong_key_types_rejected(self) -> None:
        """Non-ML-KEM keys raise TypeError."""
        x_priv = x25519.X25519PrivateKey.generate()
        ed_priv = ed25519.Ed25519PrivateKey.generate()
        ec_priv = ec.generate_private_key(ec.SECP256R1())
        _, dsa_pub = generate_mldsa_keypair()

        for bad_pub in (x_priv.public_key(), ed_priv.public_key(), ec_priv.public_key(), dsa_pub):
            with pytest.raises(TypeError, match="Unsupported ML-KEM public key type"):
                mlkem_encapsulate(bad_pub)  # type: ignore[arg-type]

        dsa_priv, _ = generate_mldsa_keypair()
        for bad_priv in (x_priv, ed_priv, ec_priv, dsa_priv):
            with pytest.raises(TypeError, match="Unsupported ML-KEM private key type"):
                mlkem_decapsulate(bad_priv, b"\x00" * 1088)  # type: ignore[arg-type]


class TestMLDSA:
    """Tests for ML-DSA-65 and ML-DSA-87 digital signatures."""

    def test_default_variant_is_ml_dsa_65(self) -> None:
        """Default ML-DSA keypair variant is ML-DSA-65 (1952B public key)."""
        priv, pub = generate_mldsa_keypair()
        assert len(serialize_pqc_public_key(pub)) == 1952
        assert len(serialize_pqc_private_key(priv)) == 32

    @pytest.mark.parametrize(
        ("variant", "pub_len"),
        [
            ("ML-DSA-65", 1952),
            ("ML-DSA-87", 2592),
        ],
    )
    def test_mldsa_sign_verify_roundtrip(self, variant: MLDSAVariant, pub_len: int) -> None:
        """ML-DSA sign/verify roundtrip succeeds with and without context."""
        priv, pub = generate_mldsa_keypair(variant)
        message = b"post-quantum signed payload"

        assert len(serialize_pqc_public_key(pub)) == pub_len
        assert len(serialize_pqc_private_key(priv)) == 32

        sig = mldsa_sign(priv, message)
        assert mldsa_verify(pub, message, sig) is True
        assert mldsa_verify(pub, b"other", sig) is False

        sig_ctx = mldsa_sign(priv, message, context=b"penguin-auth-v1")
        assert mldsa_verify(pub, message, sig_ctx, context=b"penguin-auth-v1") is True
        assert mldsa_verify(pub, message, sig_ctx, context=b"wrong-ctx") is False
        assert mldsa_verify(pub, message, sig_ctx) is False

    @pytest.mark.parametrize("variant", ["ML-DSA-65", "ML-DSA-87"])
    def test_mldsa_empty_message_and_tampered_sig(self, variant: MLDSAVariant) -> None:
        """Empty message signs cleanly and tampered signatures return False."""
        priv, pub = generate_mldsa_keypair(variant)
        sig = mldsa_sign(priv, b"")
        assert mldsa_verify(pub, b"", sig) is True

        tampered = bytearray(sig)
        tampered[0] ^= 0xFF
        assert mldsa_verify(pub, b"", bytes(tampered)) is False

        _, wrong_pub = generate_mldsa_keypair(variant)
        assert mldsa_verify(wrong_pub, b"", sig) is False

    @pytest.mark.parametrize("variant", ["ML-DSA-65", "ML-DSA-87"])
    def test_mldsa_serialize_load_roundtrip(self, variant: MLDSAVariant) -> None:
        """ML-DSA public key and 32-byte seed roundtrip cleanly."""
        priv, pub = generate_mldsa_keypair(variant)
        raw_pub = serialize_pqc_public_key(pub)
        seed = serialize_pqc_private_key(priv)

        loaded_pub = load_mldsa_public_key(raw_pub, variant)
        loaded_priv = load_mldsa_private_key(seed, variant)

        message = b"roundtrip"
        sig = mldsa_sign(loaded_priv, message)
        assert mldsa_verify(loaded_pub, message, sig) is True
        assert serialize_pqc_public_key(loaded_pub) == raw_pub
        assert serialize_pqc_private_key(loaded_priv) == seed

    def test_mldsa_invalid_variant_rejected(self) -> None:
        """Unsupported ML-DSA variants (including ML-DSA-44) raise ValueError."""
        with pytest.raises(ValueError, match="Unsupported ML-DSA variant"):
            generate_mldsa_keypair("ML-DSA-44")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="Unsupported ML-DSA variant"):
            load_mldsa_public_key(b"\x00" * 1312, "ML-DSA-44")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="Unsupported ML-DSA variant"):
            load_mldsa_private_key(b"\x00" * 32, "ML-DSA-44")  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        ("variant", "bad_len"),
        [
            ("ML-DSA-65", 1951),
            ("ML-DSA-65", 2592),
            ("ML-DSA-87", 1952),
            ("ML-DSA-87", 2593),
        ],
    )
    def test_load_mldsa_public_key_wrong_length(self, variant: MLDSAVariant, bad_len: int) -> None:
        """Loading an ML-DSA public key with wrong byte length raises ValueError."""
        with pytest.raises(ValueError, match=f"{variant} public key must be"):
            load_mldsa_public_key(b"\x00" * bad_len, variant)

    @pytest.mark.parametrize("variant", ["ML-DSA-65", "ML-DSA-87"])
    @pytest.mark.parametrize("bad_len", [0, 31, 33, 64])
    def test_load_mldsa_private_key_wrong_length(self, variant: MLDSAVariant, bad_len: int) -> None:
        """Loading an ML-DSA private seed with wrong byte length raises ValueError."""
        with pytest.raises(ValueError, match=f"{variant} private key seed must be 32 bytes"):
            load_mldsa_private_key(b"\x00" * bad_len, variant)

    def test_mldsa_wrong_key_types_rejected(self) -> None:
        """Non-approved signing keys (including ML-DSA-44 and Ed25519) raise TypeError."""
        dsa44_priv = mldsa.MLDSA44PrivateKey.generate()
        ed_priv = ed25519.Ed25519PrivateKey.generate()
        x_priv = x25519.X25519PrivateKey.generate()
        kem_priv, kem_pub = generate_mlkem_keypair()

        for bad_priv in (dsa44_priv, ed_priv, x_priv, kem_priv):
            with pytest.raises(TypeError, match="Unsupported ML-DSA private key type"):
                mldsa_sign(bad_priv, b"msg")  # type: ignore[arg-type]

        for bad_pub in (
            dsa44_priv.public_key(),
            ed_priv.public_key(),
            x_priv.public_key(),
            kem_pub,
        ):
            with pytest.raises(TypeError, match="Unsupported ML-DSA public key type"):
                mldsa_verify(bad_pub, b"msg", b"sig")  # type: ignore[arg-type]

    def test_serialize_pqc_key_invalid_type_rejected(self) -> None:
        """PQC serializers reject non-PQC and ML-DSA-44 keys with TypeError."""
        ed_priv = ed25519.Ed25519PrivateKey.generate()
        dsa44_priv = mldsa.MLDSA44PrivateKey.generate()
        p384_priv = ec.generate_private_key(ec.SECP384R1())

        for bad_pub in (ed_priv.public_key(), dsa44_priv.public_key(), p384_priv.public_key(), "x"):
            with pytest.raises(TypeError, match="Unsupported PQC public key type"):
                serialize_pqc_public_key(bad_pub)  # type: ignore[arg-type]

        for bad_priv in (ed_priv, dsa44_priv, p384_priv, "x"):
            with pytest.raises(TypeError, match="Unsupported PQC private key type"):
                serialize_pqc_private_key(bad_priv)  # type: ignore[arg-type]
