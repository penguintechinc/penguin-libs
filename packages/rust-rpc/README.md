# Penguin RPC (pRPC) — Rust

Connect RPC over HTTP/3/QUIC with zero-trust defaults, licensed under **MPL-2.0**.

## Crates

- **`penguin-h3-tower`**: HTTP/3 + QUIC (`quinn` + `h3` + `h3-quinn` + `rustls` TLS 1.3 only, 0-RTT disabled, optional mTLS) Tower `Service` server and client bridge.
- **`penguin-rpc`**: Connect RPC protocol layer (typed errors, unary + server-streaming envelope framing, `prost` + `serde_json` codecs, zero-trust deny-by-default auth interceptor, `prpc.health.v1` Health service, and `ServiceRouter`).

See [spec/SPEC.md](../../spec/SPEC.md) for the full specification.
