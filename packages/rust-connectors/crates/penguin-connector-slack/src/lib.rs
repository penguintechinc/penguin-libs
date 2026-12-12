// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Slack connector: Socket Mode client (`apps.connections.open` + validated
//! `wss://*.slack.com` WebSocket + envelope `ack` handling + `events_api`
//! parsing) and `chat.postMessage` REST sender.
//!
//! Pure wire protocol only — zero Valkey or Postgres dependencies.

pub mod error;
pub mod rest;
pub mod socket;

pub use error::SlackError;
pub use rest::{SlackRestConfig, SlackRestSender};
pub use socket::{SlackEvent, SlackSocketReceiver, SocketModeConfig, SocketSession};

/// Crate version, sourced from Cargo.toml.
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

#[cfg(test)]
mod tests {
    #[test]
    fn version_matches_workspace() {
        assert_eq!(super::VERSION, "0.1.0");
    }
}
