"""Tests for penguin_aaa.crypto.keystore and penguin_aaa.crypto.jwks."""

import json
import uuid
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

from penguin_aaa.crypto.jwks import public_key_to_jwk
from penguin_aaa.crypto.keystore import (
    FileKeyStore,
    MemoryKeyStore,
    _algorithm_for_key,
    _generate_key,
    _load_private_key_from_pem,
)


@pytest.fixture(scope="module")
def rsa_4096_store() -> MemoryKeyStore:
    return MemoryKeyStore(algorithm="RS256")


@pytest.fixture(scope="module")
def rsa_2048_key() -> RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _to_pem(key: object) -> bytes:
    return key.private_bytes(  # type: ignore[attr-defined]
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


class TestMemoryKeyStoreDefault:
    def test_generates_es384_ec_key_by_default(self):
        store = MemoryKeyStore()
        key, _ = store.get_signing_key()
        assert isinstance(key, EllipticCurvePrivateKey)
        assert key.curve.name == "secp384r1"

    def test_kid_is_valid_uuid(self):
        store = MemoryKeyStore()
        _, kid = store.get_signing_key()
        parsed = uuid.UUID(kid)
        assert str(parsed) == kid

    def test_jwks_returns_p384_public_key_by_default(self):
        store = MemoryKeyStore()
        jwks = store.get_jwks()
        assert "keys" in jwks
        assert len(jwks["keys"]) == 1
        jwk = jwks["keys"][0]
        assert jwk["kty"] == "EC"
        assert jwk["crv"] == "P-384"
        assert jwk["alg"] == "ES384"
        assert "x" in jwk
        assert "y" in jwk
        assert "d" not in jwk  # private scalar must not be present

    def test_rotate_key_adds_new_key(self):
        store = MemoryKeyStore()
        _, original_kid = store.get_signing_key()
        store.rotate_key()
        _, new_kid = store.get_signing_key()
        assert new_kid != original_kid

    def test_rotation_retains_at_most_three_keys(self):
        store = MemoryKeyStore()
        for _ in range(5):
            store.rotate_key()
        assert len(store.get_jwks()["keys"]) <= 3

    def test_jwks_kid_matches_signing_key(self):
        store = MemoryKeyStore()
        _, kid = store.get_signing_key()
        jwks = store.get_jwks()
        kids = [k["kid"] for k in jwks["keys"]]
        assert kid in kids


class TestMemoryKeyStoreRSA:
    def test_generates_rsa_4096_key(self, rsa_4096_store: MemoryKeyStore):
        key, _ = rsa_4096_store.get_signing_key()
        assert isinstance(key, RSAPrivateKey)
        assert key.key_size == 4096

    def test_jwks_returns_rsa_public_key(self, rsa_4096_store: MemoryKeyStore):
        jwks = rsa_4096_store.get_jwks()
        assert "keys" in jwks
        assert len(jwks["keys"]) == 1
        jwk = jwks["keys"][0]
        assert jwk["kty"] == "RSA"
        assert "n" in jwk
        assert "e" in jwk
        assert "d" not in jwk  # private exponent must not be present


class TestMemoryKeyStoreEC:
    def test_es256_rejected(self):
        with pytest.raises(ValueError, match="P-256"):
            MemoryKeyStore(algorithm="ES256")

    def test_generates_es384_key(self):
        store = MemoryKeyStore(algorithm="ES384")
        key, _ = store.get_signing_key()
        assert isinstance(key, EllipticCurvePrivateKey)
        assert key.curve.name == "secp384r1"

    def test_generates_es512_key(self):
        store = MemoryKeyStore(algorithm="ES512")
        key, _ = store.get_signing_key()
        assert isinstance(key, EllipticCurvePrivateKey)
        assert key.curve.name == "secp521r1"

    def test_jwks_returns_ec_p521_public_key(self):
        store = MemoryKeyStore(algorithm="ES512")
        jwks = store.get_jwks()
        jwk = jwks["keys"][0]
        assert jwk["kty"] == "EC"
        assert jwk["crv"] == "P-521"
        assert jwk["alg"] == "ES512"
        assert "x" in jwk
        assert "y" in jwk
        assert "d" not in jwk  # private scalar must not be present


class TestFileKeyStore:
    def test_creates_key_file_on_init(self, tmp_path: Path):
        key_file = tmp_path / "keys.json"
        store = FileKeyStore(key_file)
        assert key_file.exists()
        key, _ = store.get_signing_key()
        assert isinstance(key, EllipticCurvePrivateKey)
        assert key.curve.name == "secp384r1"

    def test_key_file_contains_valid_json(self, tmp_path: Path):
        key_file = tmp_path / "keys.json"
        FileKeyStore(key_file)
        data = json.loads(key_file.read_text())
        assert "keys" in data
        assert len(data["keys"]) == 1
        assert "kid" in data["keys"][0]
        assert "pem" in data["keys"][0]

    def test_loads_existing_keys(self, tmp_path: Path):
        key_file = tmp_path / "keys.json"
        store1 = FileKeyStore(key_file)
        _, kid1 = store1.get_signing_key()

        store2 = FileKeyStore(key_file)
        _, kid2 = store2.get_signing_key()

        assert kid1 == kid2

    def test_rotate_key_persists_new_key(self, tmp_path: Path):
        key_file = tmp_path / "keys.json"
        store = FileKeyStore(key_file)
        _, original_kid = store.get_signing_key()
        store.rotate_key()
        _, new_kid = store.get_signing_key()
        assert new_kid != original_kid

        # Reload and verify new key is present
        store2 = FileKeyStore(key_file)
        _, reloaded_kid = store2.get_signing_key()
        assert reloaded_kid == new_kid

    def test_rotation_retains_at_most_three_keys(self, tmp_path: Path):
        key_file = tmp_path / "keys.json"
        store = FileKeyStore(key_file)
        for _ in range(5):
            store.rotate_key()
        assert len(store.get_jwks()["keys"]) <= 3

    def test_creates_parent_directories(self, tmp_path: Path):
        key_file = tmp_path / "nested" / "dir" / "keys.json"
        FileKeyStore(key_file)
        assert key_file.exists()

    def test_es512_key_file(self, tmp_path: Path):
        key_file = tmp_path / "ec_keys.json"
        store = FileKeyStore(key_file, algorithm="ES512")
        key, _ = store.get_signing_key()
        assert isinstance(key, EllipticCurvePrivateKey)
        assert key.curve.name == "secp521r1"

    def test_es256_rejected(self, tmp_path: Path):
        key_file = tmp_path / "p256_keys.json"
        with pytest.raises(ValueError, match="P-256"):
            FileKeyStore(key_file, algorithm="ES256")

    def test_loading_persisted_p256_key_fails_closed(self, tmp_path: Path):
        key_file = tmp_path / "legacy_p256.json"
        p256_key = ec.generate_private_key(ec.SECP256R1())
        data = {"keys": [{"kid": "legacy-1", "pem": _to_pem(p256_key).decode("utf-8")}]}
        key_file.write_text(json.dumps(data), encoding="utf-8")

        with pytest.raises(ValueError, match="P-256"):
            FileKeyStore(key_file)

    def test_loading_persisted_rsa_2048_key_fails_closed(
        self, tmp_path: Path, rsa_2048_key: RSAPrivateKey
    ):
        key_file = tmp_path / "legacy_rsa2048.json"
        data = {"keys": [{"kid": "legacy-2", "pem": _to_pem(rsa_2048_key).decode("utf-8")}]}
        key_file.write_text(json.dumps(data), encoding="utf-8")

        with pytest.raises(ValueError, match="4096"):
            FileKeyStore(key_file)


class TestAlgorithmForKey:
    def test_rsa_4096_key_returns_rs256(self, rsa_4096_store: MemoryKeyStore):
        key, _ = rsa_4096_store.get_signing_key()
        assert _algorithm_for_key(key) == "RS256"

    def test_rsa_2048_key_rejected(self, rsa_2048_key: RSAPrivateKey):
        with pytest.raises(ValueError, match="4096"):
            _algorithm_for_key(rsa_2048_key)

    def test_ec_p256_rejected(self):
        key = ec.generate_private_key(ec.SECP256R1())
        with pytest.raises(ValueError, match="P-256"):
            _algorithm_for_key(key)

    def test_ec_unknown_curve_rejected(self):
        key = ec.generate_private_key(ec.SECP256K1())
        with pytest.raises(ValueError, match="secp256k1"):
            _algorithm_for_key(key)

    def test_ec_p384_returns_es384(self):
        store = MemoryKeyStore(algorithm="ES384")
        key, _ = store.get_signing_key()
        assert _algorithm_for_key(key) == "ES384"

    def test_ec_p521_returns_es512(self):
        store = MemoryKeyStore(algorithm="ES512")
        key, _ = store.get_signing_key()
        assert _algorithm_for_key(key) == "ES512"


class TestGenerateKey:
    def test_es512_generates_ec_key(self):
        store = MemoryKeyStore(algorithm="ES512")
        key, _ = store.get_signing_key()
        assert isinstance(key, EllipticCurvePrivateKey)
        assert key.curve.name == "secp521r1"

    def test_es256_rejected(self):
        with pytest.raises(ValueError, match="P-256"):
            _generate_key("ES256")

    def test_unsupported_algorithm_raises(self):
        with pytest.raises(ValueError, match="unsupported algorithm"):
            _generate_key("EdDSA")


class TestLoadPrivateKeyFromPem:
    def test_unsupported_key_type_raises(self):
        from unittest.mock import MagicMock, patch

        fake_key = MagicMock()
        fake_key.__class__.__name__ = "DSAPrivateKey"
        with patch(
            "penguin_aaa.crypto.keystore.serialization.load_pem_private_key",
            return_value=fake_key,
        ):
            with pytest.raises(TypeError, match="not supported"):
                _load_private_key_from_pem(b"fake-pem")

    def test_p256_pem_rejected(self):
        p256_key = ec.generate_private_key(ec.SECP256R1())
        with pytest.raises(ValueError, match="P-256"):
            _load_private_key_from_pem(_to_pem(p256_key))

    def test_rsa_2048_pem_rejected(self, rsa_2048_key: RSAPrivateKey):
        with pytest.raises(ValueError, match="4096"):
            _load_private_key_from_pem(_to_pem(rsa_2048_key))

    def test_ed25519_pem_rejected(self):
        ed_key = ed25519.Ed25519PrivateKey.generate()
        with pytest.raises(ValueError, match="prohibited"):
            _load_private_key_from_pem(_to_pem(ed_key))


class TestPublicKeyToJwk:
    def test_rsa_4096_jwk_structure(self, rsa_4096_store: MemoryKeyStore):
        key, kid = rsa_4096_store.get_signing_key()
        public_key = key.public_key()
        jwk = public_key_to_jwk(public_key, kid, "RS256")

        assert jwk["kty"] == "RSA"
        assert jwk["alg"] == "RS256"
        assert jwk["kid"] == kid
        assert jwk["use"] == "sig"
        assert "n" in jwk
        assert "e" in jwk

    def test_rsa_2048_rejected(self, rsa_2048_key: RSAPrivateKey):
        with pytest.raises(ValueError, match="4096"):
            public_key_to_jwk(rsa_2048_key.public_key(), "kid", "RS256")

    def test_ec_p256_rejected(self):
        p256_key = ec.generate_private_key(ec.SECP256R1())
        with pytest.raises(ValueError, match="P-256"):
            public_key_to_jwk(p256_key.public_key(), "kid", "ES256")

    def test_ed25519_rejected(self):
        ed_key = ed25519.Ed25519PrivateKey.generate()
        with pytest.raises(ValueError, match="prohibited"):
            public_key_to_jwk(ed_key.public_key(), "kid", "EdDSA")  # type: ignore[arg-type]

    def test_ec_p384_jwk_structure(self):
        store = MemoryKeyStore(algorithm="ES384")
        key, kid = store.get_signing_key()
        public_key = key.public_key()
        jwk = public_key_to_jwk(public_key, kid, "ES384")

        assert jwk["kty"] == "EC"
        assert jwk["crv"] == "P-384"
        assert jwk["alg"] == "ES384"
        assert jwk["kid"] == kid
        assert "x" in jwk
        assert "y" in jwk

    def test_ec_p521_jwk_structure(self):
        store = MemoryKeyStore(algorithm="ES512")
        key, kid = store.get_signing_key()
        public_key = key.public_key()
        jwk = public_key_to_jwk(public_key, kid, "ES512")

        assert jwk["crv"] == "P-521"
        assert jwk["alg"] == "ES512"

    def test_unsupported_key_type_raises_type_error(self):
        with pytest.raises(TypeError, match="Unsupported key type"):
            public_key_to_jwk("not-a-key", "kid", "RS256")  # type: ignore[arg-type]
