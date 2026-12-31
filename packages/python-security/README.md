# penguin-security

PenguinTech security utilities.

## Install

```bash
pip install penguin-security
```

## Quick Start

```python
from penguin_security import ...
```

## Crypto (optional)

`penguin_security.crypto` provides symmetric encryption (AES-256-GCM), key
derivation (Argon2id, HKDF), post-quantum cryptography (ML-KEM-768/1024,
ML-DSA-65/87), classical fallback ECC (P-384/P-521 only; X25519, Ed25519,
and P-256 removed), versioned hybrid encryption (`0x01` ML-KEM-768, `0x02`
ML-KEM-1024, `0x03` P-384 ECDH, `0x04` P-521 ECDH + AES-256-GCM), hashing,
and per-tenant envelope encryption (`penguin_security.crypto.envelope`). It
was formerly the standalone `penguin-crypto` package.

These primitives depend on `cryptography>=50.0.0` (for PQC support) and
`argon2-cffi`. Install the `crypto` extra to use them:

```bash
pip install "penguin-security[crypto]"
```

```python
from penguin_security.crypto import encrypt, decrypt, generate_key

key = generate_key()
ciphertext = encrypt(b"secret data", key)
plaintext = decrypt(ciphertext, key)
```

Importing `penguin_security.crypto` without the extra installed raises a
clear `ImportError` naming the extra.

`AwsKmsKek` (in `penguin_security.crypto.envelope`) additionally needs
`boto3`, kept as its own `aws` extra so the rest of the envelope module
never requires it:

```bash
pip install "penguin-security[crypto,aws]"
```
