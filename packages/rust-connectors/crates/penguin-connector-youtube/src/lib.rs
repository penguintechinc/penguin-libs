// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! YouTube connector: Data API v3 Live Chat poller (`liveChat/messages` with
//! `pageToken`, clamped `pollingIntervalMillis`, exponential backoff on
//! `429`/`5xx`) and `liveChatMessages.insert` REST sender.
//!
//! Pure wire protocol only — zero Valkey or Postgres dependencies.

pub mod error;
pub mod poll;
pub mod rest;

pub use error::YoutubeError;
pub use poll::{
    LiveChatMessage, LiveChatPollConfig, PollPage, YouTubeAuth, YouTubeLiveChatReceiver,
};
pub use rest::{YouTubeRestConfig, YouTubeRestSender};

/// Crate version, sourced from Cargo.toml.
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

#[cfg(test)]
mod tests {
    #[test]
    fn version_matches_workspace() {
        assert_eq!(super::VERSION, "0.1.0");
    }
}
