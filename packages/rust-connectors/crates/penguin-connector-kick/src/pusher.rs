// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Kick Pusher WebSocket chat client: allowlisted `wss://*.pusher.com` host,
//! `pusher:subscribe` for `chatrooms.{id}.v2`, `pusher:ping`/`pusher:pong`
//! keepalive, chat event parsing, and bounded frame sizes.

use std::time::Duration;

use futures_util::{SinkExt, StreamExt};
use serde::Deserialize;
use tokio::io::{AsyncRead, AsyncWrite};
use tokio_tungstenite::tungstenite::protocol::WebSocketConfig;
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::{MaybeTlsStream, WebSocketStream};

use crate::error::KickError;

/// Default Kick Pusher WebSocket endpoint.
pub const DEFAULT_PUSHER_URL: &str =
    "wss://ws-us2.pusher.com/app/32cbd69e4b950bf97679?protocol=7&client=js&version=8.4.0&flash=false";

/// Default timeout for TCP + TLS + WebSocket upgrade.
pub const DEFAULT_CONNECT_TIMEOUT: Duration = Duration::from_secs(30);

/// Default `pusher:ping` keepalive interval.
pub const DEFAULT_PING_INTERVAL: Duration = Duration::from_secs(60);

/// Maximum inbound Pusher WebSocket message/frame size (4 MiB).
pub const MAX_PUSHER_FRAME_BYTES: usize = 4 * 1024 * 1024;

/// Pusher event name for Kick chat messages.
pub const EVENT_CHAT_MESSAGE: &str = "App\\Events\\ChatMessageEvent";

/// Validate a Kick Pusher WebSocket URL:
/// - `wss://` scheme only;
/// - no userinfo (`user:pass@`);
/// - domain host only (no IP literals);
/// - hostname must be a valid `*.pusher.com` subdomain (e.g. `ws-us2.pusher.com`).
pub fn validate_pusher_url(raw: &str) -> Result<url::Url, KickError> {
    let parsed = url::Url::parse(raw)
        .map_err(|e| KickError::Config(format!("invalid pusher URL: {e}")))?;
    if parsed.scheme() != "wss" {
        return Err(KickError::Config(format!(
            "pusher URL must use wss:// scheme, got {}",
            parsed.scheme()
        )));
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(KickError::Config(
            "pusher URL must not contain userinfo".into(),
        ));
    }
    let host = match parsed.host() {
        Some(url::Host::Domain(domain)) => domain.to_ascii_lowercase(),
        Some(url::Host::Ipv4(_) | url::Host::Ipv6(_)) | None => {
            return Err(KickError::Config(
                "pusher URL must use a *.pusher.com domain, not an IP literal".into(),
            ));
        }
    };
    let allowed = host.strip_suffix(".pusher.com").is_some_and(|prefix| {
        !prefix.is_empty()
            && !prefix.starts_with('.')
            && !prefix.ends_with('.')
            && !prefix.contains("..")
    });
    if !allowed {
        return Err(KickError::Config(format!(
            "pusher URL host '{host}' is not an allowed *.pusher.com host"
        )));
    }
    Ok(parsed)
}

/// Configuration for [`KickPusherReceiver`].
#[derive(Debug, Clone)]
pub struct PusherConfig {
    /// Pusher WebSocket URL (must pass [`validate_pusher_url`]).
    pub pusher_url: String,
    /// Numeric Kick chatroom id (subscribes to `chatrooms.{chatroom_id}.v2`).
    pub chatroom_id: u64,
    /// Keepalive `pusher:ping` interval.
    pub ping_interval: Duration,
}

impl PusherConfig {
    /// Build a config using [`DEFAULT_PUSHER_URL`] and [`DEFAULT_PING_INTERVAL`].
    #[must_use]
    pub fn new(chatroom_id: u64) -> Self {
        Self {
            pusher_url: DEFAULT_PUSHER_URL.to_string(),
            chatroom_id,
            ping_interval: DEFAULT_PING_INTERVAL,
        }
    }
}

/// One parsed inbound Kick chat message from `App\Events\ChatMessageEvent`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct KickChatMessage {
    /// Message unique id.
    pub id: String,
    /// Numeric chatroom id.
    pub chatroom_id: u64,
    /// Message text content.
    pub content: String,
    /// Sender's numeric user id as string.
    pub sender_id: String,
    /// Sender's display username.
    pub sender_username: String,
    /// ISO-8601 / RFC-3339 creation timestamp if present.
    pub created_at: Option<String>,
}

#[derive(Debug, Deserialize)]
struct PusherFrame {
    event: String,
    #[serde(default)]
    data: serde_json::Value,
}

/// Parse a `ChatMessageEvent` Pusher `data` payload (either a JSON-encoded
/// string, as Pusher delivers on the wire, or a JSON object).
#[must_use]
pub fn parse_chat_event(data: &serde_json::Value) -> Option<KickChatMessage> {
    let owned;
    let obj = match data {
        serde_json::Value::String(s) => {
            owned = serde_json::from_str::<serde_json::Value>(s).ok()?;
            &owned
        }
        serde_json::Value::Object(_) => data,
        _ => return None,
    };

    let id = obj.get("id")?.as_str()?.to_string();
    let chatroom_id = obj.get("chatroom_id")?.as_u64()?;
    let content = obj
        .get("content")
        .and_then(serde_json::Value::as_str)
        .unwrap_or_default()
        .to_string();
    let sender = obj.get("sender")?;
    let sender_id = match sender.get("id")? {
        serde_json::Value::Number(n) => n.as_u64()?.to_string(),
        serde_json::Value::String(s) if !s.is_empty() => s.clone(),
        _ => return None,
    };
    let sender_username = sender
        .get("username")
        .and_then(serde_json::Value::as_str)
        .unwrap_or_default()
        .to_string();
    let created_at = obj
        .get("created_at")
        .and_then(serde_json::Value::as_str)
        .map(str::to_string);

    Some(KickChatMessage {
        id,
        chatroom_id,
        content,
        sender_id,
        sender_username,
        created_at,
    })
}

/// One connected, subscribed Kick Pusher chat session, generic over the
/// underlying stream so tests can drive it over `tokio::io::duplex`.
pub struct PusherSession<S> {
    ws: WebSocketStream<S>,
    chatroom_id: u64,
    ping_timer: tokio::time::Interval,
}

impl<S> std::fmt::Debug for PusherSession<S> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("PusherSession")
            .field("chatroom_id", &self.chatroom_id)
            .finish_non_exhaustive()
    }
}

impl<S> PusherSession<S>
where
    S: AsyncRead + AsyncWrite + Unpin,
{
    /// Send `pusher:subscribe` for `chatrooms.{chatroom_id}.v2` and start the
    /// persistent `pusher:ping` keepalive timer.
    pub async fn subscribe(
        mut ws: WebSocketStream<S>,
        chatroom_id: u64,
        ping_interval: Duration,
    ) -> Result<Self, KickError> {
        if chatroom_id == 0 {
            return Err(KickError::Config("chatroom_id must be non-zero".into()));
        }
        let interval_dur = ping_interval.max(Duration::from_millis(100));
        let channel = format!("chatrooms.{chatroom_id}.v2");
        let sub = serde_json::json!({
            "event": "pusher:subscribe",
            "data": {
                "auth": "",
                "channel": channel,
            }
        })
        .to_string();
        ws.send(Message::text(sub))
            .await
            .map_err(|e| KickError::Transport(e.to_string()))?;

        let mut ping_timer =
            tokio::time::interval_at(tokio::time::Instant::now() + interval_dur, interval_dur);
        ping_timer.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);

        Ok(Self {
            ws,
            chatroom_id,
            ping_timer,
        })
    }

    /// Read frames until the next [`KickChatMessage`] arrives or the stream
    /// closes (`Ok(None)`). Transparently sends periodic `pusher:ping`
    /// keepalives and replies to server `pusher:ping` with `pusher:pong`.
    pub async fn next_chat_message(&mut self) -> Result<Option<KickChatMessage>, KickError> {
        loop {
            let frame = tokio::select! {
                biased;
                _ = self.ping_timer.tick() => {
                    let ping = serde_json::json!({"event": "pusher:ping", "data": {}}).to_string();
                    self.ws
                        .send(Message::text(ping))
                        .await
                        .map_err(|e| KickError::Transport(e.to_string()))?;
                    continue;
                }
                maybe_frame = self.ws.next() => {
                    match maybe_frame {
                        Some(Ok(frame)) => frame,
                        Some(Err(e)) => return Err(KickError::Transport(e.to_string())),
                        None => return Ok(None),
                    }
                }
            };

            let text = match frame {
                Message::Text(text) => text.to_string(),
                Message::Ping(payload) => {
                    self.ws
                        .send(Message::Pong(payload))
                        .await
                        .map_err(|e| KickError::Transport(e.to_string()))?;
                    continue;
                }
                Message::Close(_) => return Ok(None),
                _ => continue,
            };

            let parsed: PusherFrame =
                serde_json::from_str(&text).map_err(|e| KickError::Decode(e.to_string()))?;
            tracing::debug!(
                event = %parsed.event,
                chatroom_id = self.chatroom_id,
                "kick pusher frame received"
            );

            match parsed.event.as_str() {
                "pusher:ping" => {
                    let pong = serde_json::json!({"event": "pusher:pong", "data": {}}).to_string();
                    self.ws
                        .send(Message::text(pong))
                        .await
                        .map_err(|e| KickError::Transport(e.to_string()))?;
                }
                EVENT_CHAT_MESSAGE => {
                    if let Some(msg) = parse_chat_event(&parsed.data) {
                        return Ok(Some(msg));
                    }
                }
                _ => {}
            }
        }
    }
}

fn pusher_ws_config() -> WebSocketConfig {
    WebSocketConfig::default()
        .max_message_size(Some(MAX_PUSHER_FRAME_BYTES))
        .max_frame_size(Some(MAX_PUSHER_FRAME_BYTES))
}

/// Receiver: connects to an allowlisted `wss://*.pusher.com` host with bounded
/// frames and subscribes to `chatrooms.{id}.v2`.
pub struct KickPusherReceiver {
    config: PusherConfig,
}

impl KickPusherReceiver {
    /// Build a receiver for `config`. Does not connect yet.
    #[must_use]
    pub fn new(config: PusherConfig) -> Self {
        Self { config }
    }

    /// Validate the Pusher URL, connect over TLS, and subscribe to the chatroom.
    pub async fn connect(
        &self,
    ) -> Result<PusherSession<MaybeTlsStream<tokio::net::TcpStream>>, KickError> {
        let validated = validate_pusher_url(&self.config.pusher_url)?;
        if self.config.chatroom_id == 0 {
            return Err(KickError::Config("chatroom_id must be non-zero".into()));
        }
        let (ws, _response) = tokio::time::timeout(
            DEFAULT_CONNECT_TIMEOUT,
            tokio_tungstenite::connect_async_with_config(
                validated.as_str(),
                Some(pusher_ws_config()),
                false,
            ),
        )
        .await
        .map_err(|_| KickError::Transport("timed out connecting to kick pusher".into()))?
        .map_err(|e| KickError::Transport(e.to_string()))?;
        PusherSession::subscribe(ws, self.config.chatroom_id, self.config.ping_interval).await
    }
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used)]
mod tests {
    use super::*;
    use tokio_tungstenite::tungstenite::protocol::Role;

    #[test]
    fn validate_pusher_url_allows_pusher_wss_and_rejects_unsafe() {
        assert!(validate_pusher_url(DEFAULT_PUSHER_URL).is_ok());
        assert!(validate_pusher_url("wss://ws-eu.pusher.com/app/abc").is_ok());

        for bad in [
            "not-a-url",
            "ws://ws-us2.pusher.com/app/abc",
            "https://ws-us2.pusher.com/app/abc",
            "wss://pusher.com/app/abc",
            "wss://evil.example/app/abc",
            "wss://ws-us2.pusher.com.evil.example/app/abc",
            "wss://user:pass@ws-us2.pusher.com/app/abc",
            "wss://127.0.0.1/app/abc",
            "wss://[::1]/app/abc",
        ] {
            assert!(
                matches!(validate_pusher_url(bad), Err(KickError::Config(_))),
                "expected Config error for {bad:?}"
            );
        }
    }

    #[tokio::test(start_paused = true)]
    async fn pusher_session_subscribes_handles_ping_pong_and_parses_chat() {
        let (client_io, server_io) = tokio::io::duplex(16384);
        let mut server_ws =
            tokio_tungstenite::WebSocketStream::from_raw_socket(server_io, Role::Server, None)
                .await;
        let client_ws =
            tokio_tungstenite::WebSocketStream::from_raw_socket(client_io, Role::Client, None)
                .await;

        let server_task = tokio::spawn(async move {
            let sub_frame = server_ws
                .next()
                .await
                .expect("sub frame")
                .expect("ok frame");
            let sub_json: serde_json::Value =
                serde_json::from_str(&sub_frame.into_text().expect("text")).expect("json");
            assert_eq!(sub_json["event"], "pusher:subscribe");
            assert_eq!(sub_json["data"]["channel"], "chatrooms.4242.v2");

            // Server sends pusher:ping, expects pusher:pong.
            server_ws
                .send(Message::text(r#"{"event":"pusher:ping","data":{}}"#))
                .await
                .expect("send ping");
            let pong_frame = server_ws
                .next()
                .await
                .expect("pong frame")
                .expect("ok frame");
            let pong_json: serde_json::Value =
                serde_json::from_str(&pong_frame.into_text().expect("text")).expect("json");
            assert_eq!(pong_json["event"], "pusher:pong");

            // Wait for client's periodic keepalive ping.
            let client_ping = server_ws
                .next()
                .await
                .expect("client ping")
                .expect("ok frame");
            let ping_json: serde_json::Value =
                serde_json::from_str(&client_ping.into_text().expect("text")).expect("json");
            assert_eq!(ping_json["event"], "pusher:ping");

            // Send chat message with stringified JSON data (wire format).
            let inner = serde_json::json!({
                "id": "msg-1",
                "chatroom_id": 4242,
                "content": "pog",
                "created_at": "2026-10-26T00:00:00Z",
                "sender": {"id": 99, "username": "viewer1"}
            })
            .to_string();
            let chat_frame = serde_json::json!({
                "event": EVENT_CHAT_MESSAGE,
                "channel": "chatrooms.4242.v2",
                "data": inner,
            })
            .to_string();
            server_ws
                .send(Message::text(chat_frame))
                .await
                .expect("send chat");
            server_ws.close(None).await.expect("close");
        });

        let mut session = PusherSession::subscribe(client_ws, 4242, Duration::from_secs(1))
            .await
            .expect("subscribe");
        assert!(format!("{session:?}").contains("4242"));

        let msg = session
            .next_chat_message()
            .await
            .expect("ok")
            .expect("msg");
        assert_eq!(msg.id, "msg-1");
        assert_eq!(msg.chatroom_id, 4242);
        assert_eq!(msg.content, "pog");
        assert_eq!(msg.sender_id, "99");
        assert_eq!(msg.sender_username, "viewer1");

        assert!(session.next_chat_message().await.expect("close ok").is_none());
        server_task.await.expect("server task");
    }

    #[tokio::test]
    async fn receiver_rejects_unsafe_url_and_zero_chatroom_id() {
        let mut cfg = PusherConfig::new(42);
        cfg.pusher_url = "ws://evil.example/app/1".to_string();
        assert!(matches!(
            KickPusherReceiver::new(cfg).connect().await,
            Err(KickError::Config(_))
        ));

        let zero_cfg = PusherConfig::new(0);
        assert!(matches!(
            KickPusherReceiver::new(zero_cfg).connect().await,
            Err(KickError::Config(_))
        ));
    }
}
