# penguin-crypto (superseded)

> **This package is superseded and frozen.** `penguin-crypto` was never
> published to PyPI (no working trusted publisher). Its crypto module has
> moved to [`penguin-security`](../python-security)'s optional `crypto`
> extra as `penguin_security.crypto` -- same public API, new import path:
>
> ```python
> # Before
> from penguin_crypto import encrypt, decrypt
> from penguin_crypto.envelope import build_aad, envelope_encrypt
>
> # After
> from penguin_security.crypto import encrypt, decrypt
> from penguin_security.crypto.envelope import build_aad, envelope_encrypt
> ```
>
> ```bash
> pip install "penguin-security[crypto]"   # was: pip install penguin-crypto
> ```
>
> This directory and the `release/python-crypto/v0.1.x` branch remain for
> history only -- no new features, and PyPI publishing is disabled. The
> content below describes the pre-migration API.

PenguinTech cryptographic utilities (`v0.1.1`, `cryptography>=50.0.0`):
symmetric, PQC (`ML-KEM-768`/`ML-KEM-1024`, `ML-DSA-65`/`ML-DSA-87`),
classical fallback ECC (`P-384`/`P-521` only; X25519/Ed25519/P-256 removed),
and versioned hybrid encryption (`0x01` ML-KEM-768, `0x02` ML-KEM-1024,
`0x03` P-384 ECDH, `0x04` P-521 ECDH + AES-256-GCM with header+KEM AAD), plus
per-tenant envelope encryption (AES-256-GCM field encryption, KMS DEK
wrap/unwrap providers, a bounded/epoch-checked DEK cache, and HKDF blind
indexes) per the Waddles v3 tenant-envelope-encryption design.

## Install

```bash
pip install penguin-crypto

# With AWS KMS support:
pip install "penguin-crypto[aws]"
```

## Quick Start

```python
from penguin_crypto import encrypt, decrypt, generate_key
```

### Envelope encryption

```python
import os

from penguin_crypto.envelope import (
    build_aad,
    envelope_encrypt,
    envelope_decrypt,
    LocalSecretKek,
    DekCache,
)

# 1. Wrap/unwrap a tenant DEK under a KEK (dev/alpha: LocalSecretKek;
#    production: AwsKmsKek or your own KekProvider). `context` must
#    include tenant_id — it's cryptographically bound to the wrapped DEK
#    (AES-GCM AAD locally, KMS EncryptionContext for AwsKmsKek), so a
#    wrapped_dek row copied to another tenant's context fails to unwrap.
kek = LocalSecretKek(key_path="/var/run/secrets/kek")
context = {"tenant_id": tenant_id, "purpose": "field-dek"}
dek = os.urandom(32)
wrapped_dek = kek.wrap(dek, context=context)          # store in tenant_encryption_keys
unwrapped = kek.unwrap(wrapped_dek, context=context)  # after a cache miss

# 2. Cache unwrapped DEKs, bounded + TTL + epoch-checked.
cache = DekCache(epoch_source=lambda tenant_id: get_rotation_epoch(tenant_id))
cache.put(tenant_id, dek_version, unwrapped)

# 3. Encrypt/decrypt a field, bound to its exact tenant/table/column/row.
aad = build_aad(
    tenant_id=tenant_id,
    table="hub_chat_messages",
    column="message_content",
    row_uuid=row_uuid,
    dek_version=dek_version,
)
envelope = envelope_encrypt(plaintext, unwrapped, dek_version=dek_version, aad=aad)
plaintext = envelope_decrypt(envelope, unwrapped, aad=aad)
```

See the `penguin_crypto.envelope` module docstrings for the KMS provider
interface, the per-DEK encryption-count rotation cap, and the blind-index
equality-lookup helper (`penguin_crypto.envelope.blind_index`).
