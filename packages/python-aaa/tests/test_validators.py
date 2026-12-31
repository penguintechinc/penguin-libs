"""Tests for penguin_aaa.hardening.validators."""

import pytest
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa, x25519

from penguin_aaa.hardening.validators import (
    validate_algorithm,
    validate_https_url,
    validate_key_strength,
    validate_spiffe_id,
)

ALLOWED_ALGORITHMS = frozenset({"ES384", "ES512", "RS256", "RS384", "PS256"})


@pytest.fixture(scope="module")
def rsa_4096_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=4096)


@pytest.fixture(scope="module")
def rsa_2048_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class TestValidateHttpsUrl:
    def test_valid_https_url(self):
        validate_https_url("https://idp.example.com", "issuer")

    def test_https_with_path(self):
        validate_https_url("https://auth.example.com/oauth2", "redirect_url")

    def test_localhost_http_allowed(self):
        validate_https_url("http://localhost:8080", "issuer")

    def test_localhost_127_http_allowed(self):
        validate_https_url("http://127.0.0.1:8080", "issuer")

    def test_localhost_subdomain_allowed(self):
        validate_https_url("http://app.localhost:3000", "redirect_url")

    def test_http_non_localhost_rejected(self):
        with pytest.raises(ValueError, match="HTTPS"):
            validate_https_url("http://idp.example.com", "issuer")

    def test_empty_url_rejected(self):
        with pytest.raises(ValueError, match="must not be empty"):
            validate_https_url("", "issuer")

    def test_whitespace_url_rejected(self):
        with pytest.raises(ValueError, match="must not be empty"):
            validate_https_url("   ", "issuer")

    def test_malformed_url_rejected(self):
        with pytest.raises(ValueError, match="fully-qualified"):
            validate_https_url("not-a-url", "issuer")

    def test_field_name_in_error_message(self):
        with pytest.raises(ValueError, match="my_field"):
            validate_https_url("http://evil.com", "my_field")


class TestValidateSpiffeId:
    def test_valid_spiffe_id(self):
        validate_spiffe_id("spiffe://example.org/workload/api")

    def test_valid_spiffe_id_minimal(self):
        validate_spiffe_id("spiffe://trust-domain/service")

    def test_missing_scheme_rejected(self):
        with pytest.raises(ValueError, match="spiffe://"):
            validate_spiffe_id("https://example.org/workload")

    def test_empty_string_rejected(self):
        with pytest.raises(ValueError, match="must not be empty"):
            validate_spiffe_id("")

    def test_whitespace_rejected(self):
        with pytest.raises(ValueError, match="must not be empty"):
            validate_spiffe_id("   ")

    def test_missing_trust_domain_rejected(self):
        with pytest.raises(ValueError, match="trust domain"):
            validate_spiffe_id("spiffe:///no-trust-domain")

    def test_bare_scheme_rejected(self):
        with pytest.raises(ValueError, match="trust domain"):
            validate_spiffe_id("spiffe://")


class TestValidateAlgorithm:
    def test_allowed_algorithm_passes(self):
        validate_algorithm("RS256", ALLOWED_ALGORITHMS)

    def test_none_algorithm_rejected(self):
        with pytest.raises(ValueError, match="explicitly forbidden"):
            validate_algorithm("none", ALLOWED_ALGORITHMS)

    def test_hs256_rejected(self):
        with pytest.raises(ValueError, match="explicitly forbidden"):
            validate_algorithm("HS256", ALLOWED_ALGORITHMS)

    @pytest.mark.parametrize("alg", ["HS384", "HS512"])
    def test_hs384_hs512_rejected(self, alg: str):
        with pytest.raises(ValueError, match="explicitly forbidden"):
            validate_algorithm(alg, ALLOWED_ALGORITHMS)

    def test_es256_rejected_even_if_in_allowed(self):
        with pytest.raises(ValueError, match="P-256"):
            validate_algorithm("ES256", frozenset({"ES256", "ES384"}))

    def test_unlisted_algorithm_rejected(self):
        with pytest.raises(ValueError, match="permitted set"):
            validate_algorithm("RS512", ALLOWED_ALGORITHMS)

    def test_all_allowed_algorithms_pass(self):
        for alg in ALLOWED_ALGORITHMS:
            validate_algorithm(alg, ALLOWED_ALGORITHMS)


class TestValidateKeyStrength:
    def test_rsa_4096_accepted(self, rsa_4096_key: rsa.RSAPrivateKey):
        validate_key_strength(rsa_4096_key)
        validate_key_strength(rsa_4096_key.public_key())

    def test_rsa_2048_rejected(self, rsa_2048_key: rsa.RSAPrivateKey):
        with pytest.raises(ValueError, match="4096"):
            validate_key_strength(rsa_2048_key)
        with pytest.raises(ValueError, match="4096"):
            validate_key_strength(rsa_2048_key.public_key())

    def test_ec_p384_accepted(self):
        key = ec.generate_private_key(ec.SECP384R1())
        validate_key_strength(key)
        validate_key_strength(key.public_key())

    def test_ec_p521_accepted(self):
        key = ec.generate_private_key(ec.SECP521R1())
        validate_key_strength(key)
        validate_key_strength(key.public_key())

    def test_ec_p256_rejected(self):
        key = ec.generate_private_key(ec.SECP256R1())
        with pytest.raises(ValueError, match="P-256"):
            validate_key_strength(key)
        with pytest.raises(ValueError, match="P-256"):
            validate_key_strength(key.public_key())

    def test_ec_other_curve_rejected(self):
        key = ec.generate_private_key(ec.SECP256K1())
        with pytest.raises(ValueError, match="secp256k1"):
            validate_key_strength(key)
        with pytest.raises(ValueError, match="secp256k1"):
            validate_key_strength(key.public_key())

    def test_ed25519_rejected(self):
        key = ed25519.Ed25519PrivateKey.generate()
        with pytest.raises(ValueError, match="prohibited"):
            validate_key_strength(key)
        with pytest.raises(ValueError, match="prohibited"):
            validate_key_strength(key.public_key())

    def test_x25519_rejected(self):
        key = x25519.X25519PrivateKey.generate()
        with pytest.raises(ValueError, match="prohibited"):
            validate_key_strength(key)
        with pytest.raises(ValueError, match="prohibited"):
            validate_key_strength(key.public_key())
