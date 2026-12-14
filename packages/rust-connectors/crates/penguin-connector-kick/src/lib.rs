// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Kick connector: Pusher chat WebSocket receiver (`chatrooms.{id}.v2`),
//! fail-closed webhook signature verification (RSA-SHA256 + HMAC-SHA256),
//! and Public API v1 REST message sender.
//!
//! Pure wire protocol only — zero Valkey or Postgres dependencies.

pub mod error;
pub mod pusher;
pub mod rest;
pub mod webhook;

pub use error::KickError;
pub use pusher::{KickChatMessage, KickPusherReceiver, PusherConfig, PusherSession};
pub use rest::{KickRestConfig, KickRestSender};
pub use webhook::{verify_hmac_signature, verify_rsa_signature, verify_signature};

/// Crate version, sourced from Cargo.toml.
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

#[cfg(test)]
mod tests {
    #[test]
    fn version_matches_workspace() {
        assert_eq!(super::VERSION, "0.1.0");
    }
}
