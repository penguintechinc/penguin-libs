"""Tests for P-384 and P-521 elliptic curve classical fallback cryptography."""

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, x25519

import penguin_security.crypto.ecc as ecc_module
from penguin_security.crypto.ecc import (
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
from penguin_security.crypto.pqc import generate_mldsa_keypair, generate_mlkem_keypair

_REMOVED_SYMBOLS = [
    "generate_x25519_keypair",
    "x25519_exchange",
    "generate_ed25519_keypair",
    "ed25519_sign",
    "ed25519_verify",
    "load_x25519_public_key",
    "load_ed25519_public_key",
]


class TestRemovedCurvesAndSymbols:
    """Ensure legacy X25519/Ed25519 primitives and P-256 are rejected."""

    @pytest.mark.parametrize("symbol", _REMOVED_SYMBOLS)
    def test_removed_ecc_symbol_absent(self, symbol: str) -> None:
        """Removed X25519/Ed25519 functions are absent from penguin_security.crypto.ecc."""
        assert not hasattr(ecc_module, symbol)

    @pytest.mark.parametrize("curve_name", ["P-256", "secp256r1", "X25519", "Ed25519"])
    def test_generate_and_load_reject_disallowed_curve(self, curve_name: str) -> None:
        """Unsupported curve names raise ValueError."""
        with pytest.raises(ValueError, match="Unsupported EC curve"):
            generate_ec_keypair(curve_name)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="Unsupported EC curve"):
            load_ec_public_key(b"\x04" + b"\x00" * 64, curve_name)  # type: ignore[arg-type]

    @pytest.mark.parametrize("curve_cls", [ec.SECP256R1, ec.SECP256K1])
    def test_disallowed_ec_curves_rejected_everywhere(
        self, curve_cls: type[ec.EllipticCurve]
    ) -> None:
        """P-256 and other non-P-384/P-521 curves are rejected with ValueError."""
        bad_priv = ec.generate_private_key(curve_cls())
        bad_pub = bad_priv.public_key()
        p384_priv, p384_pub = generate_ec_keypair("P-384")

        with pytest.raises(ValueError, match="Unsupported elliptic curve"):
            ecdh_exchange(bad_priv, p384_pub)
        with pytest.raises(ValueError, match="Unsupported elliptic curve"):
            ecdh_exchange(p384_priv, bad_pub)
        with pytest.raises(ValueError, match="Unsupported elliptic curve"):
            ecdsa_sign(bad_priv, b"msg")
        with pytest.raises(ValueError, match="Unsupported elliptic curve"):
            ecdsa_verify(bad_pub, b"msg", b"sig")
        with pytest.raises(ValueError, match="Unsupported elliptic curve"):
            serialize_public_key(bad_pub)
        with pytest.raises(ValueError, match="Unsupported elliptic curve"):
            serialize_private_key(bad_priv)

        bad_der = bad_priv.private_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        with pytest.raises(ValueError, match="Unsupported elliptic curve"):
            load_ec_private_key(bad_der)

    def test_x25519_and_ed25519_objects_rejected(self) -> None:
        """X25519 and Ed25519 key objects are rejected with TypeError."""
        x_priv = x25519.X25519PrivateKey.generate()
        ed_priv = ed25519.Ed25519PrivateKey.generate()
        p384_priv, p384_pub = generate_ec_keypair("P-384")

        for bad_priv in (x_priv, ed_priv):
            with pytest.raises(TypeError, match="Unsupported EC private key type"):
                ecdh_exchange(bad_priv, p384_pub)  # type: ignore[arg-type]
            with pytest.raises(TypeError, match="Unsupported EC private key type"):
                ecdsa_sign(bad_priv, b"msg")  # type: ignore[arg-type]
            with pytest.raises(TypeError, match="Unsupported private key type"):
                serialize_private_key(bad_priv)  # type: ignore[arg-type]

            bad_der = bad_priv.private_bytes(
                encoding=serialization.Encoding.DER,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
            with pytest.raises(TypeError, match="Expected EllipticCurvePrivateKey"):
                load_ec_private_key(bad_der)

        for bad_pub in (x_priv.public_key(), ed_priv.public_key()):
            with pytest.raises(TypeError, match="Unsupported EC public key type"):
                ecdh_exchange(p384_priv, bad_pub)  # type: ignore[arg-type]
            with pytest.raises(TypeError, match="Unsupported EC public key type"):
                ecdsa_verify(bad_pub, b"msg", b"sig")  # type: ignore[arg-type]
            with pytest.raises(TypeError, match="Unsupported public key type"):
                serialize_public_key(bad_pub)  # type: ignore[arg-type]


class TestECCFallback:
    """Tests for P-384 and P-521 keypair, ECDH, ECDSA, and serialization."""

    def test_default_curve_is_p384(self) -> None:
        """Default EC curve is P-384 (97B uncompressed public key)."""
        priv, pub = generate_ec_keypair()
        assert isinstance(priv.curve, ec.SECP384R1)
        assert len(serialize_public_key(pub)) == 97

    @pytest.mark.parametrize(
        ("curve", "pub_len", "secret_len"),
        [
            ("P-384", 97, 48),
            ("P-521", 133, 66),
        ],
    )
    def test_ecdh_exchange_roundtrip(self, curve: ECCurve, pub_len: int, secret_len: int) -> None:
        """ECDH produces identical shared secrets and distinct secrets across peers."""
        priv_a, pub_a = generate_ec_keypair(curve)
        priv_b, pub_b = generate_ec_keypair(curve)
        _, pub_c = generate_ec_keypair(curve)

        assert len(serialize_public_key(pub_a)) == pub_len
        secret_a = ecdh_exchange(priv_a, pub_b)
        secret_b = ecdh_exchange(priv_b, pub_a)
        secret_c = ecdh_exchange(priv_a, pub_c)

        assert secret_a == secret_b
        assert len(secret_a) == secret_len
        assert secret_a != secret_c

    def test_ecdh_curve_mismatch_rejected(self) -> None:
        """Mismatched P-384 and P-521 ECDH keys raise ValueError."""
        priv_384, _ = generate_ec_keypair("P-384")
        _, pub_521 = generate_ec_keypair("P-521")

        with pytest.raises(ValueError, match="ECDH curve mismatch"):
            ecdh_exchange(priv_384, pub_521)

    @pytest.mark.parametrize("curve", ["P-384", "P-521"])
    def test_ecdsa_sign_and_verify(self, curve: ECCurve) -> None:
        """ECDSA sign/verify works for P-384 (SHA-384) and P-521 (SHA-512)."""
        priv, pub = generate_ec_keypair(curve)
        _, other_pub = generate_ec_keypair(curve)
        message = b"classical fallback signature"

        sig = ecdsa_sign(priv, message)
        assert ecdsa_verify(pub, message, sig) is True
        assert ecdsa_verify(pub, b"wrong message", sig) is False
        assert ecdsa_verify(other_pub, message, sig) is False

        tampered = bytearray(sig)
        tampered[-1] ^= 0xFF
        assert ecdsa_verify(pub, message, bytes(tampered)) is False

        empty_sig = ecdsa_sign(priv, b"")
        assert ecdsa_verify(pub, b"", empty_sig) is True

    @pytest.mark.parametrize(("curve", "pub_len"), [("P-384", 97), ("P-521", 133)])
    def test_serialize_and_load_ec_roundtrip(self, curve: ECCurve, pub_len: int) -> None:
        """EC public keys (SEC1 uncompressed) and private keys (PKCS#8 DER) roundtrip."""
        priv, pub = generate_ec_keypair(curve)
        raw_pub = serialize_public_key(pub)
        der_priv = serialize_private_key(priv)

        assert len(raw_pub) == pub_len
        assert raw_pub[0] == 0x04

        loaded_pub = load_ec_public_key(raw_pub, curve)
        loaded_priv = load_ec_private_key(der_priv)

        assert serialize_public_key(loaded_pub) == raw_pub
        sig = ecdsa_sign(loaded_priv, b"hello")
        assert ecdsa_verify(loaded_pub, b"hello", sig) is True

    @pytest.mark.parametrize(
        ("curve", "bad_len"),
        [
            ("P-384", 65),
            ("P-384", 96),
            ("P-384", 133),
            ("P-521", 97),
            ("P-521", 132),
        ],
    )
    def test_load_ec_public_key_wrong_length(self, curve: ECCurve, bad_len: int) -> None:
        """Wrong uncompressed SEC1 point length raises ValueError."""
        with pytest.raises(ValueError, match=f"{curve} uncompressed public key must be"):
            load_ec_public_key(b"\x04" + b"\x00" * (bad_len - 1), curve)

    def test_unified_serializers_support_pqc_keys(self) -> None:
        """serialize_public_key and serialize_private_key also handle ML-KEM and ML-DSA."""
        kem_priv, kem_pub = generate_mlkem_keypair("ML-KEM-768")
        dsa_priv, dsa_pub = generate_mldsa_keypair("ML-DSA-65")

        assert len(serialize_public_key(kem_pub)) == 1184
        assert len(serialize_private_key(kem_priv)) == 64
        assert len(serialize_public_key(dsa_pub)) == 1952
        assert len(serialize_private_key(dsa_priv)) == 32

    def test_unified_serializers_reject_invalid_type(self) -> None:
        """Unified serializers reject arbitrary non-key objects with TypeError."""
        with pytest.raises(TypeError, match="Unsupported public key type"):
            serialize_public_key("invalid")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Unsupported private key type"):
            serialize_private_key("invalid")  # type: ignore[arg-type]
