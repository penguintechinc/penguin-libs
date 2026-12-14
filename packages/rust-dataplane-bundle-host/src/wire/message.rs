//! Frame envelope and message-kind types for the host-API wire protocol
//! (spec §6.6). `Frame` is the common envelope (`{"v":1,"id":42,"kind":
//! "...", ...}`); `Message` is every message kind in both directions,
//! internally tagged on `kind` so its fields flatten into the same JSON
//! object as `v`/`id` rather than nesting under a `"kind"` sub-object.

use serde::{Deserialize, Serialize};

/// The wire protocol version this crate speaks. Spec §6.6: "`v` is always
/// `1`".
pub const PROTOCOL_VERSION: u8 = 1;

/// One frame of the host-API wire protocol: the common envelope (`v`,
/// `id`) plus a [`Message`] whose fields are flattened into the same JSON
/// object.
///
/// `id` is a monotonically increasing `u64` allocated by the sender of the
/// initiating message; every reply reuses it (spec §6.6, assumption A3).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Frame {
    /// Always [`PROTOCOL_VERSION`] on the wire; kept as a real field
    /// (rather than assumed) so a future protocol bump is a data change,
    /// not a schema change.
    pub v: u8,
    /// Correlation id shared by a request and its reply.
    pub id: u64,
    /// The message kind and its kind-specific fields.
    #[serde(flatten)]
    pub message: Message,
}

impl Frame {
    /// Builds a frame at the current [`PROTOCOL_VERSION`] with the given
    /// correlation id and message.
    pub fn new(id: u64, message: Message) -> Self {
        Self {
            v: PROTOCOL_VERSION,
            id,
            message,
        }
    }
}

/// Every message kind in both directions of the host-API wire protocol
/// (spec §6.6). Tagged internally on `kind` (kebab-case, e.g.
/// `"hello-ok"`); the variant's own fields are merged into the frame's
/// top-level JSON object.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "kebab-case")]
pub enum Message {
    // -- Executor -> stage (the executor dials, so it speaks first) --
    Hello(HelloBody),
    Loaded(LoadedBody),
    Unloaded(UnloadedBody),
    Result(ResultBody),
    HostCall(HostCallBody),
    Error(ErrorBody),
    Pong,

    // -- Stage -> executor --
    HelloOk(HelloOkBody),
    Load(LoadBody),
    Unload(UnloadBody),
    Invoke(InvokeBody),
    HostResult(HostResultBody),
    Ping,
    Shutdown(ShutdownBody),
}

/// Executor's opening handshake (`kind: "hello"`). Reply: `hello-ok` or
/// `error`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HelloBody {
    /// Always `1` today; the stage rejects a mismatch with
    /// `error.code = "PROTOCOL_VERSION"`.
    pub protocol_version: u32,
    pub executor_version: String,
    pub wasmtime_version: String,
    pub wasmtime_abi: String,
    /// The wasmtime GC collector in use, e.g. `"drc"`.
    pub collector: String,
    pub sandbox: SandboxInfo,
    /// Stable executor identity (StatefulSet pod name, e.g.
    /// `waddlebot-svc-bundles-executor-0`) used by stages for slot
    /// ownership. Optional for back-compat: older executors omit it, and it
    /// is not serialized when `None`, so older stages never see the key.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub executor_id: Option<String>,
}

/// The executor's reported sandbox runtime and whether the stage has
/// independently verified it (spec §6.6, §12.2).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SandboxInfo {
    /// `"gvisor"` or `"runc"`.
    pub runtime: String,
    pub verified: bool,
}

/// Stage's reply limits handed to the executor in `hello-ok`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HelloLimits {
    pub call_timeout_ms: u64,
    pub memory_mb: u32,
    pub max_concurrent_calls: u32,
}

/// Stage's reply to a successful `hello` (`kind: "hello-ok"`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HelloOkBody {
    pub stage: String,
    pub protocol_version: u32,
    pub limits: HelloLimits,
}

/// Reported once a `load` completes successfully (`kind: "loaded"`, no
/// reply expected).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct LoadedBody {
    pub app_id: String,
    pub digest: String,
    pub precompile_ms: u64,
    /// Export names actually present on the compiled component.
    pub exports: Vec<String>,
}

/// Reported once an `unload` completes (`kind: "unloaded"`, no reply
/// expected).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct UnloadedBody {
    pub app_id: String,
    pub digest: String,
}

/// Per-call limits carried on a `load` frame.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct LoadLimits {
    pub timeout_ms: u64,
    pub memory_mb: u32,
}

/// Stage instructs the executor to load a bundle (`kind: "load"`). Reply:
/// `loaded` or `error`.
///
/// `tenant_id`/`community_id` (added alongside the multi-tenant executor
/// registry fix, waddles PR #406/#407): the exact `(tenant_id, community_id,
/// app_id)` scope this `load` is on behalf of. Required, not optional --
/// every producer of this frame in this system (the stage's own
/// `bundle_active_set::diff::plan_scoped`-driven loop) always resolves a
/// concrete scope before issuing `load`, and the executor's registry needs
/// this identity to track which scopes reference a given digest (a digest
/// shared across scopes is refcounted by the SET of referencing scopes, not
/// a bare integer -- see `bundle_executor`'s own doc for why a raw counter
/// is unsafe: a duplicate/retried `unload` for a scope that already left
/// would otherwise double-decrement and evict a digest another scope still
/// needs).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct LoadBody {
    pub app_id: String,
    pub version: String,
    /// `sha256:<64 hex>`.
    pub digest: String,
    pub component_key: String,
    pub sidecar_key: String,
    pub capabilities: Vec<CapabilityKind>,
    pub limits: LoadLimits,
    pub tenant_id: i64,
    pub community_id: i32,
}

/// Stage instructs the executor to unload a bundle (`kind: "unload"`).
/// Reply: `unloaded` or `error`. `tenant_id`/`community_id`: see
/// [`LoadBody`]'s doc -- identifies exactly which scope is releasing its
/// reference to `digest`, so the executor can remove precisely that scope
/// from the digest's referencing set (idempotent: unloading a scope not
/// currently in the set is a documented no-op, never a double-decrement of
/// a shared counter).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct UnloadBody {
    pub app_id: String,
    pub digest: String,
    pub tenant_id: i64,
    pub community_id: i32,
}

/// Every export a bundle may be invoked on over the wire: the two script
/// exports (spec §6.5's `process-stage`/`action-stage` interfaces) and the
/// four connector `receiver` exports of `waddle:connector@1.0.0`
/// (`wit/waddle-connector/connector.wit` in waddles).
///
/// One variant per WIT export function rather than a single `Connector`
/// kind plus a stringly-typed discriminator in the payload: the executor
/// must pick a different guest function, fuel budget and result shape for
/// each, so the compiler should force every `match` to handle them
/// individually. Deliberately NOT `#[non_exhaustive]` -- downstream
/// executors/stages must fail to compile (rather than silently drop a new
/// export) when a variant is added; adding one is a breaking change, hence
/// a minor bump while the crate is `0.x`.
///
/// Serialized as `snake_case` (e.g. `"connector_on_frame"`). A peer on an
/// older crate version rejects an unknown kind as a malformed frame, which
/// is the intended fail-loud behaviour.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ExportKind {
    /// `waddle:bundle/process-stage.transform`.
    Transform,
    /// `waddle:bundle/action-stage.dispatch`.
    Dispatch,
    /// `waddle:connector/receiver.on-connect`.
    ConnectorOnConnect,
    /// `waddle:connector/receiver.on-frame` (the hot path).
    ConnectorOnFrame,
    /// `waddle:connector/receiver.on-heartbeat-due`.
    ConnectorOnHeartbeatDue,
    /// `waddle:connector/receiver.on-disconnect`.
    ConnectorOnDisconnect,
    /// Bundle-to-bundle tool invocation (`tool.invoke`).
    ToolCall,
    /// `waddle:connector/sender.build-request` (world `connector-tools`):
    /// turns an outbound `action{kind, target-source-id, payload-json}`
    /// into an `http-request-tpl` for the generic outbound executor. The
    /// request/result payloads are canonical JSON, like every other export.
    ConnectorBuildRequest,
}

impl ExportKind {
    /// Every variant, so callers (and tests) can iterate the full export
    /// space without hand-maintaining a list that could drift.
    pub const ALL: [ExportKind; 8] = [
        ExportKind::Transform,
        ExportKind::Dispatch,
        ExportKind::ConnectorOnConnect,
        ExportKind::ConnectorOnFrame,
        ExportKind::ConnectorOnHeartbeatDue,
        ExportKind::ConnectorOnDisconnect,
        ExportKind::ToolCall,
        ExportKind::ConnectorBuildRequest,
    ];

    /// The stable, low-cardinality wire/metric label -- identical to the
    /// serialized form, so a metric `export` label and a frame's `export`
    /// field never disagree.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Transform => "transform",
            Self::Dispatch => "dispatch",
            Self::ConnectorOnConnect => "connector_on_connect",
            Self::ConnectorOnFrame => "connector_on_frame",
            Self::ConnectorOnHeartbeatDue => "connector_on_heartbeat_due",
            Self::ConnectorOnDisconnect => "connector_on_disconnect",
            Self::ToolCall => "tool_call",
            Self::ConnectorBuildRequest => "connector_build_request",
        }
    }

    /// True for the `waddle:connector` exports (the four `receiver` exports
    /// and `sender.build-request`); false for the two stage script exports
    /// and `ToolCall`. Executors use it to route to the connector world (a
    /// different component world than `stage`).
    #[must_use]
    pub const fn is_connector(self) -> bool {
        match self {
            Self::Transform | Self::Dispatch | Self::ToolCall => false,
            Self::ConnectorOnConnect
            | Self::ConnectorOnFrame
            | Self::ConnectorOnHeartbeatDue
            | Self::ConnectorOnDisconnect
            | Self::ConnectorBuildRequest => true,
        }
    }
}

/// W3C trace context propagated from the envelope onto an `invoke` frame
/// (spec §5.11, §6.6).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TraceContext {
    pub traceparent: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tracestate: Option<String>,
}

/// Stage invokes a loaded bundle's export (`kind: "invoke"`). Reply:
/// `result` or `error`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct InvokeBody {
    pub app_id: String,
    pub digest: String,
    pub export: ExportKind,
    /// The export's arguments, as canonical JSON (spec assumption A2).
    pub payload: serde_json::Value,
    pub deadline_ms: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub trace: Option<TraceContext>,
}

/// Executor's reply to a completed `invoke` (`kind: "result"`, no reply
/// expected).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ResultBody {
    pub payload: serde_json::Value,
    pub duration_ms: u64,
    /// `0` when fuel metering is off.
    pub fuel_used: u64,
}

/// The host capabilities a loaded bundle may call (spec §6.5's WIT
/// interfaces, minus `context`/`clock` which never appear on a `host-call`
/// frame because the executor answers those locally... except `context`
/// and `clock` are still routed through the host per §7.4, so both are
/// included here to match the full `capability` value space).
/// `Reputation` and `Economy` are the first-class capabilities for the
/// community reputation and economy host services. They were appended
/// after `Context` so existing variants keep their position and wire
/// strings; a peer built before they existed rejects `"reputation"` /
/// `"economy"` as an unknown variant, so roll the executor and stage
/// forward together before a bundle relies on either.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CapabilityKind {
    Http,
    Kv,
    Db,
    Relay,
    Flags,
    Log,
    Clock,
    Context,
    /// Declarative transport capability for service bundles (manifest
    /// v-next); the host brokers network transport on their behalf.
    Transport,
    Reputation,
    Economy,
}

/// Executor asks the stage to service a host capability call on behalf of
/// a running bundle (`kind: "host-call"`). Reply: `host-result`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HostCallBody {
    pub app_id: String,
    pub capability: CapabilityKind,
    /// The capability-specific operation name, e.g. `"send"`, `"get"`,
    /// `"execute"`.
    pub op: String,
    /// Capability-specific arguments, as JSON.
    pub args: serde_json::Value,
    /// The `invoke` frame id this call happened during, so the stage can
    /// charge the call against that invocation's remaining deadline.
    pub call_id: u64,
}

/// The `{code, message}` shape a failed `host-call` reports inside a
/// `host-result` frame.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HostResultError {
    pub code: String,
    pub message: String,
}

/// Stage's reply to a `host-call` (`kind: "host-result"`). Exactly one of
/// `result`/`error` is present; both being present or absent is a
/// malformed message rejected during deserialization.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct HostResultBody {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub result: Option<serde_json::Value>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<HostResultError>,
}

impl<'de> Deserialize<'de> for HostResultBody {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        #[derive(Deserialize)]
        struct RawHostResultBody {
            #[serde(default)]
            result: Option<serde_json::Value>,
            #[serde(default)]
            error: Option<HostResultError>,
        }
        let raw = RawHostResultBody::deserialize(deserializer)?;
        match (&raw.result, &raw.error) {
            (Some(_), Some(_)) => Err(serde::de::Error::custom(
                "host-result must not set both 'result' and 'error'",
            )),
            (None, None) => Err(serde::de::Error::custom(
                "host-result must set exactly one of 'result' or 'error'",
            )),
            _ => Ok(Self {
                result: raw.result,
                error: raw.error,
            }),
        }
    }
}

/// Stable error-code strings for `kind: "error"` frames (spec §6.6).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum ErrorCode {
    ProtocolVersion,
    FrameTooLarge,
    MalformedFrame,
    UnknownBundle,
    DigestMismatch,
    LoadFailed,
    ExportMissing,
    ExecutorDeadline,
    MemoryLimit,
    WasmTrap,
    HostCallDenied,
    HostCallFailed,
    UnsandboxedExecutor,
    ShuttingDown,
}

/// A protocol-level failure reported by either peer (`kind: "error"`, no
/// reply expected).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ErrorBody {
    pub code: ErrorCode,
    pub message: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub detail: Option<String>,
}

/// Stage tells the executor to drain and close (`kind: "shutdown"`). The
/// connection closes after in-flight calls drain or `grace_ms` elapses.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ShutdownBody {
    pub grace_ms: u64,
}

/// Helper so callers building a `load` frame can assemble `capabilities`
/// from a manifest's capability set without hand-writing the enum list.
pub fn capability_from_str(value: &str) -> Option<CapabilityKind> {
    match value {
        "http" => Some(CapabilityKind::Http),
        "kv" => Some(CapabilityKind::Kv),
        "db" => Some(CapabilityKind::Db),
        "relay" => Some(CapabilityKind::Relay),
        "flags" => Some(CapabilityKind::Flags),
        "log" => Some(CapabilityKind::Log),
        "clock" => Some(CapabilityKind::Clock),
        "context" => Some(CapabilityKind::Context),
        "transport" => Some(CapabilityKind::Transport),
        "reputation" => Some(CapabilityKind::Reputation),
        "economy" => Some(CapabilityKind::Economy),
        _ => None,
    }
}
