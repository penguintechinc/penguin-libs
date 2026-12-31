# Changelog

All notable changes to `penguin-security` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.2] - 2026-12-31

### Added

- Post-quantum cryptography module (`penguin_security.crypto.pqc`) with
  ML-KEM-768/1024 (FIPS 203 KEM) and ML-DSA-65/87 (FIPS 204 signatures),
  plus key serialization/deserialization helpers.
- P-384 and P-521 elliptic curve classical fallback APIs
  (`generate_ec_keypair`, `ecdh_exchange`, `ecdsa_sign`, `ecdsa_verify`,
  `load_ec_public_key`, `load_ec_private_key`).
- Versioned hybrid encryption (`0x01` ML-KEM-768, `0x02` ML-KEM-1024,
  `0x03` P-384 ECDH, `0x04` P-521 ECDH + AES-256-GCM) with header and KEM
  ciphertext/ephemeral public key bound as AES-GCM AAD.

### Changed

- Bumped `cryptography>=50.0.0` in the `crypto` and `dev` optional extras
  to support ML-KEM and ML-DSA.

### Removed

- Removed legacy X25519 and Ed25519 helpers and rejected P-256 (and any
  curve other than P-384/P-521) across ECC and hybrid encryption APIs.

## [0.1.1] - 2026-09-28

First PyPI release. `0.1.0` was tagged but never published — the
`publish-python-security.yml` workflow failed (`InvalidDistribution: Metadata
is missing required fields: Name`) because the pinned
`pypa/gh-action-pypi-publish` bundled a `twine` build too old to read
Metadata-Version 2.4. Fixed in the publish workflow (pinned to v1.14.2,
hash-pinned build/twine install); no code changes from `0.1.0`.

### Added

- Security primitives and hardening helpers.
- `penguin_security.crypto` — symmetric/hybrid encryption, key derivation
  (Argon2id, HKDF), ECC (X25519/Ed25519), hashing, and per-tenant envelope
  encryption (optional `crypto` extra, formerly the standalone
  `penguin-crypto` package).
- Argon2id password hashing (`hash_password`/`verify_password`/`needs_rehash`).

## [0.1.0] - 2026-09 (tagged, never published)

Initial tag. Publish failed due to the workflow bug described above — no
package was ever uploaded to PyPI under this version.
