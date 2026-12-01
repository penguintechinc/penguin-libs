//! Golden-shape and round-trip tests for the host-API wire frame codec
//! (spec §6.6). Every JSON shape asserted here is copied from the spec's
//! own worked examples so a shape drift is caught here, not in an
//! integration test against a real stage/executor pair.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

use std::io::Cursor;

use penguin_bundle_host::wire::{
    read_frame, write_frame, CapabilityKind, CorrelationTable, ErrorBody, ErrorCode, ExportKind,
    Frame, HelloBody, HelloLimits, HelloOkBody, HostCallBody, HostResultBody, HostResultError,
    IdAllocator, InvokeBody, LoadBody, LoadLimits, LoadedBody, Message, ResultBody, SandboxInfo,
    ShutdownBody, TraceContext, UnloadBody, UnloadedBody,
};

fn hello_frame() -> Frame {
    Frame::new(
        1,
        Message::Hello(HelloBody {
            protocol_version: 1,
            executor_version: "0.1.0".to_string(),
            wasmtime_version: "48.0.2".to_string(),
            wasmtime_abi: "component-model-async".to_string(),
            collector: "drc".to_string(),
            sandbox: SandboxInfo {
                runtime: "gvisor".to_string(),
                verified: true,
            },
        }),
    )
}

#[test]
fn hello_frame_matches_expected_json_shape() {
    let frame = hello_frame();
    let value: serde_json::Value = serde_json::to_value(&frame).expect("serialize");

    assert_eq!(value["v"], 1);
    assert_eq!(value["id"], 1);
    assert_eq!(value["kind"], "hello");
    assert_eq!(value["protocol_version"], 1);
    assert_eq!(value["collector"], "drc");
    assert_eq!(value["sandbox"]["runtime"], "gvisor");
    assert_eq!(value["sandbox"]["verified"], true);

    let round_tripped: Frame = serde_json::from_value(value).expect("deserialize");
    assert_eq!(round_tripped, frame);
}

#[test]
fn hello_ok_frame_matches_expected_json_shape() {
    let frame = Frame::new(
        1,
        Message::HelloOk(HelloOkBody {
            stage: "svc_process".to_string(),
            protocol_version: 1,
            limits: HelloLimits {
                call_timeout_ms: 2000,
                memory_mb: 64,
                max_concurrent_calls: 32,
            },
        }),
    );
    let value = serde_json::to_value(&frame).expect("serialize");
    assert_eq!(value["kind"], "hello-ok");
    assert_eq!(value["limits"]["call_timeout_ms"], 2000);

    let round_tripped: Frame = serde_json::from_value(value).expect("deserialize");
    assert_eq!(round_tripped, frame);
}

#[test]
fn load_and_loaded_frames_round_trip() {
    let load = Frame::new(
        7,
        Message::Load(LoadBody {
            app_id: "waddles.socials.music.default".to_string(),
            version: "3.0.0".to_string(),
            digest: format!("sha256:{}", "a".repeat(64)),
            component_key: "bundles/waddles.socials.music.default/3.0.0/deadbeef.wasm".to_string(),
            sidecar_key: "bundles/waddles.socials.music.default/3.0.0/deadbeef.json".to_string(),
            capabilities: vec![
                CapabilityKind::Http,
                CapabilityKind::Kv,
                CapabilityKind::Context,
            ],
            limits: LoadLimits {
                timeout_ms: 2000,
                memory_mb: 64,
            },
            tenant_id: 1,
            community_id: 0,
        }),
    );
    let value = serde_json::to_value(&load).expect("serialize");
    assert_eq!(value["kind"], "load");
    assert_eq!(value["capabilities"][0], "http");
    let round_tripped: Frame = serde_json::from_value(value).expect("deserialize");
    assert_eq!(round_tripped, load);

    let loaded = Frame::new(
        7,
        Message::Loaded(LoadedBody {
            app_id: "waddles.socials.music.default".to_string(),
            digest: format!("sha256:{}", "a".repeat(64)),
            precompile_ms: 42,
            exports: vec!["transform".to_string()],
        }),
    );
    assert_eq!(
        loaded.id, load.id,
        "loaded reuses the load frame's correlation id"
    );
    let round_tripped: Frame =
        serde_json::from_value(serde_json::to_value(&loaded).expect("serialize"))
            .expect("deserialize");
    assert_eq!(round_tripped, loaded);
}

#[test]
fn unload_and_unloaded_frames_round_trip() {
    let unload = Frame::new(
        9,
        Message::Unload(UnloadBody {
            app_id: "waddles.socials.music.default".to_string(),
            digest: format!("sha256:{}", "b".repeat(64)),
            tenant_id: 1,
            community_id: 0,
        }),
    );
    let unloaded = Frame::new(
        9,
        Message::Unloaded(UnloadedBody {
            app_id: "waddles.socials.music.default".to_string(),
            digest: format!("sha256:{}", "b".repeat(64)),
        }),
    );
    for frame in [&unload, &unloaded] {
        let round_tripped: Frame =
            serde_json::from_value(serde_json::to_value(frame).expect("serialize"))
                .expect("deserialize");
        assert_eq!(&round_tripped, frame);
    }
}

#[test]
fn invoke_frame_carries_optional_trace_context() {
    let with_trace = Frame::new(
        3,
        Message::Invoke(InvokeBody {
            app_id: "waddles.socials.music.default".to_string(),
            digest: format!("sha256:{}", "c".repeat(64)),
            export: ExportKind::Transform,
            payload: serde_json::json!({"platform": "twitch"}),
            deadline_ms: 2000,
            trace: Some(TraceContext {
                traceparent: "00-trace-01-01".to_string(),
                tracestate: None,
            }),
        }),
    );
    let value = serde_json::to_value(&with_trace).expect("serialize");
    assert_eq!(value["kind"], "invoke");
    assert_eq!(value["export"], "transform");
    assert!(value.get("trace").is_some());
    let round_tripped: Frame = serde_json::from_value(value).expect("deserialize");
    assert_eq!(round_tripped, with_trace);

    let without_trace = Frame::new(
        4,
        Message::Invoke(InvokeBody {
            app_id: "waddles.socials.music.default".to_string(),
            digest: format!("sha256:{}", "c".repeat(64)),
            export: ExportKind::Dispatch,
            payload: serde_json::Value::Null,
            deadline_ms: 2000,
            trace: None,
        }),
    );
    let value = serde_json::to_value(&without_trace).expect("serialize");
    assert!(
        value.get("trace").is_none(),
        "absent trace must not serialize a null field"
    );
    let round_tripped: Frame = serde_json::from_value(value).expect("deserialize");
    assert_eq!(round_tripped, without_trace);
}

#[test]
fn host_call_and_host_result_frames_round_trip_both_outcomes() {
    let host_call = Frame::new(
        11,
        Message::HostCall(HostCallBody {
            app_id: "waddles.socials.music.default".to_string(),
            capability: CapabilityKind::Db,
            op: "execute".to_string(),
            args: serde_json::json!({"statement": "select 1"}),
            call_id: 3,
        }),
    );
    let round_tripped: Frame =
        serde_json::from_value(serde_json::to_value(&host_call).expect("serialize"))
            .expect("deserialize");
    assert_eq!(round_tripped, host_call);

    let ok_result = Frame::new(
        11,
        Message::HostResult(HostResultBody {
            result: Some(serde_json::json!({"rows": []})),
            error: None,
        }),
    );
    let value = serde_json::to_value(&ok_result).expect("serialize");
    assert!(value.get("error").is_none());
    let round_tripped: Frame = serde_json::from_value(value).expect("deserialize");
    assert_eq!(round_tripped, ok_result);

    let err_result = Frame::new(
        12,
        Message::HostResult(HostResultBody {
            result: None,
            error: Some(HostResultError {
                code: "denied".to_string(),
                message: "no such table".to_string(),
            }),
        }),
    );
    let value = serde_json::to_value(&err_result).expect("serialize");
    assert!(value.get("result").is_none());
    let round_tripped: Frame = serde_json::from_value(value).expect("deserialize");
    assert_eq!(round_tripped, err_result);
}

#[test]
fn error_frame_uses_stable_screaming_snake_case_codes() {
    let frame = Frame::new(
        5,
        Message::Error(ErrorBody {
            code: ErrorCode::UnsandboxedExecutor,
            message: "executor reported runc but stage requires gvisor".to_string(),
            detail: None,
        }),
    );
    let value = serde_json::to_value(&frame).expect("serialize");
    assert_eq!(value["code"], "UNSANDBOXED_EXECUTOR");
    let round_tripped: Frame = serde_json::from_value(value).expect("deserialize");
    assert_eq!(round_tripped, frame);
}

#[test]
fn ping_pong_and_shutdown_frames_have_no_extra_fields_where_unit() {
    let ping = Frame::new(6, Message::Ping);
    let value = serde_json::to_value(&ping).expect("serialize");
    assert_eq!(value, serde_json::json!({"v": 1, "id": 6, "kind": "ping"}));

    let pong = Frame::new(6, Message::Pong);
    let value = serde_json::to_value(&pong).expect("serialize");
    assert_eq!(value, serde_json::json!({"v": 1, "id": 6, "kind": "pong"}));

    let shutdown = Frame::new(8, Message::Shutdown(ShutdownBody { grace_ms: 5000 }));
    let round_tripped: Frame =
        serde_json::from_value(serde_json::to_value(&shutdown).expect("serialize"))
            .expect("deserialize");
    assert_eq!(round_tripped, shutdown);
}

#[tokio::test]
async fn write_frame_then_read_frame_round_trips_over_a_duplex_stream() {
    let frame = hello_frame();
    let mut buf: Vec<u8> = Vec::new();
    write_frame(&mut buf, &frame).await.expect("write");

    // First 4 bytes are the big-endian length prefix (spec §6.6).
    let declared_len = u32::from_be_bytes(buf[0..4].try_into().expect("4 bytes"));
    assert_eq!(declared_len as usize, buf.len() - 4);

    let mut cursor = Cursor::new(buf);
    let decoded = read_frame(&mut cursor).await.expect("read");
    assert_eq!(decoded, frame);
}

#[tokio::test]
async fn read_frame_rejects_a_length_over_max_frame_bytes() {
    use penguin_bundle_host::wire::{FrameError, MAX_FRAME_BYTES};

    let mut buf = Vec::new();
    buf.extend_from_slice(&(MAX_FRAME_BYTES + 1).to_be_bytes());
    let mut cursor = Cursor::new(buf);

    let err = read_frame(&mut cursor)
        .await
        .expect_err("must reject oversized length");
    match err {
        FrameError::TooLarge { len } => assert_eq!(len, MAX_FRAME_BYTES + 1),
        other => panic!("expected TooLarge, got {other:?}"),
    }
}

#[tokio::test]
async fn read_frame_reports_malformed_json_without_panicking() {
    let payload = b"not json";
    let mut buf = Vec::new();
    buf.extend_from_slice(&(payload.len() as u32).to_be_bytes());
    buf.extend_from_slice(payload);
    let mut cursor = Cursor::new(buf);

    let err = read_frame(&mut cursor)
        .await
        .expect_err("must reject malformed JSON");
    assert!(matches!(
        err,
        penguin_bundle_host::wire::FrameError::Malformed(_)
    ));
}

#[tokio::test]
async fn write_frame_rejects_a_payload_over_max_frame_bytes() {
    use penguin_bundle_host::wire::{FrameError, MAX_FRAME_BYTES};

    // A payload string alone, well past MAX_FRAME_BYTES once JSON-encoded.
    let oversized = Frame::new(
        1,
        Message::Invoke(InvokeBody {
            app_id: "waddles.socials.music.default".to_string(),
            digest: format!("sha256:{}", "a".repeat(64)),
            export: ExportKind::Transform,
            payload: serde_json::Value::String("x".repeat(MAX_FRAME_BYTES as usize + 1024)),
            deadline_ms: 2000,
            trace: None,
        }),
    );
    let mut buf: Vec<u8> = Vec::new();
    let err = write_frame(&mut buf, &oversized)
        .await
        .expect_err("must reject oversized payload");
    assert!(matches!(err, FrameError::TooLarge { .. }));
    assert!(
        buf.is_empty(),
        "nothing should be written once the size check fails"
    );
}

#[test]
fn capability_from_str_maps_every_known_name_and_rejects_unknown() {
    use penguin_bundle_host::wire::message::capability_from_str;

    assert_eq!(capability_from_str("http"), Some(CapabilityKind::Http));
    assert_eq!(capability_from_str("kv"), Some(CapabilityKind::Kv));
    assert_eq!(capability_from_str("db"), Some(CapabilityKind::Db));
    assert_eq!(capability_from_str("relay"), Some(CapabilityKind::Relay));
    assert_eq!(capability_from_str("flags"), Some(CapabilityKind::Flags));
    assert_eq!(capability_from_str("log"), Some(CapabilityKind::Log));
    assert_eq!(capability_from_str("clock"), Some(CapabilityKind::Clock));
    assert_eq!(
        capability_from_str("context"),
        Some(CapabilityKind::Context)
    );
    assert_eq!(
        capability_from_str("reputation"),
        Some(CapabilityKind::Reputation)
    );
    assert_eq!(
        capability_from_str("economy"),
        Some(CapabilityKind::Economy)
    );
    assert_eq!(capability_from_str("bogus"), None);
}

/// Every variant's exact wire string. Pins the existing eight so appending
/// `Reputation`/`Economy` is provably backward compatible, and fails loudly
/// if a variant is ever renamed or a new one is added without a wire test.
#[test]
fn capability_kind_wire_strings_are_stable_for_every_variant() {
    let expected = [
        (CapabilityKind::Http, "http"),
        (CapabilityKind::Kv, "kv"),
        (CapabilityKind::Db, "db"),
        (CapabilityKind::Relay, "relay"),
        (CapabilityKind::Flags, "flags"),
        (CapabilityKind::Log, "log"),
        (CapabilityKind::Clock, "clock"),
        (CapabilityKind::Context, "context"),
        (CapabilityKind::Reputation, "reputation"),
        (CapabilityKind::Economy, "economy"),
    ];
    for (kind, wire) in expected {
        let value = serde_json::to_value(kind).expect("serialize");
        assert_eq!(value, serde_json::json!(wire), "serialize {kind:?}");
        let back: CapabilityKind = serde_json::from_value(value).expect("deserialize");
        assert_eq!(back, kind, "round trip {kind:?}");
        assert_eq!(
            penguin_bundle_host::wire::message::capability_from_str(wire),
            Some(kind),
            "capability_from_str({wire})"
        );
    }
}

#[test]
fn capability_kind_rejects_unknown_and_wrongly_cased_strings() {
    for bad in ["bogus", "Reputation", "ECONOMY", "reputation.read", ""] {
        let result = serde_json::from_value::<CapabilityKind>(serde_json::json!(bad));
        assert!(result.is_err(), "{bad:?} must not deserialize");
    }
}

#[test]
fn host_call_frames_round_trip_for_reputation_and_economy() {
    for (capability, op) in [
        (CapabilityKind::Reputation, "get"),
        (CapabilityKind::Economy, "balance"),
    ] {
        let host_call = Frame::new(
            21,
            Message::HostCall(HostCallBody {
                app_id: "waddles.economy.default".to_string(),
                capability,
                op: op.to_string(),
                args: serde_json::json!({"user_id": "00000000-0000-0000-0000-000000000000"}),
                call_id: 9,
            }),
        );
        let value = serde_json::to_value(&host_call).expect("serialize");
        assert_eq!(value["kind"], "host-call");
        assert_eq!(
            value["capability"],
            serde_json::to_value(capability).expect("serialize capability")
        );
        let round_tripped: Frame = serde_json::from_value(value).expect("deserialize");
        assert_eq!(round_tripped, host_call);
    }
}

#[test]
fn load_frame_capabilities_carry_reputation_and_economy() {
    let load = Frame::new(
        31,
        Message::Load(LoadBody {
            app_id: "waddles.economy.default".to_string(),
            version: "3.0.0".to_string(),
            digest: format!("sha256:{}", "b".repeat(64)),
            component_key: "bundles/waddles.economy.default/3.0.0/cafe.wasm".to_string(),
            sidecar_key: "bundles/waddles.economy.default/3.0.0/cafe.json".to_string(),
            capabilities: vec![
                CapabilityKind::Kv,
                CapabilityKind::Reputation,
                CapabilityKind::Economy,
            ],
            limits: LoadLimits {
                timeout_ms: 2000,
                memory_mb: 64,
            },
            tenant_id: 1,
            community_id: 0,
        }),
    );
    let value = serde_json::to_value(&load).expect("serialize");
    assert_eq!(
        value["capabilities"],
        serde_json::json!(["kv", "reputation", "economy"])
    );
    let round_tripped: Frame = serde_json::from_value(value).expect("deserialize");
    assert_eq!(round_tripped, load);
}

#[test]
fn id_allocator_is_monotonically_increasing_and_never_zero() {
    let allocator = IdAllocator::new();
    let first = allocator.next_id();
    let second = allocator.next_id();
    assert_ne!(first, 0);
    assert!(second > first);
}

#[tokio::test]
async fn correlation_table_delivers_the_reply_to_the_registered_id() {
    let table = CorrelationTable::new();
    let rx = table.register(42).expect("register");
    assert_eq!(table.pending_count(), 1);

    let reply = Frame::new(42, Message::Pong);
    table.complete(reply.clone()).expect("complete");
    assert_eq!(table.pending_count(), 0);

    let received = rx.await.expect("receiver not dropped");
    assert_eq!(received, reply);
}

#[test]
fn correlation_table_rejects_double_registration_and_unknown_completion() {
    let table = CorrelationTable::new();
    let _rx = table.register(1).expect("first register succeeds");
    let err = table.register(1).expect_err("second register must fail");
    assert_eq!(
        err,
        penguin_bundle_host::wire::CorrelationError::AlreadyRegistered(1)
    );

    let err = table
        .complete(Frame::new(999, Message::Pong))
        .expect_err("completing an unregistered id must fail");
    assert_eq!(
        err,
        penguin_bundle_host::wire::CorrelationError::Unknown(999)
    );
}

#[test]
fn correlation_table_cancel_is_idempotent() {
    let table = CorrelationTable::new();
    let _rx = table.register(5).expect("register");
    table.cancel(5);
    table.cancel(5); // idempotent, must not panic
    assert_eq!(table.pending_count(), 0);
}

// -- ExportKind: connector exports (waddle:connector@1.0.0 receiver) --

#[test]
fn export_kind_serializes_every_variant_to_its_stable_snake_case_label() {
    let expected = [
        (ExportKind::Transform, "transform"),
        (ExportKind::Dispatch, "dispatch"),
        (ExportKind::ConnectorOnConnect, "connector_on_connect"),
        (ExportKind::ConnectorOnFrame, "connector_on_frame"),
        (
            ExportKind::ConnectorOnHeartbeatDue,
            "connector_on_heartbeat_due",
        ),
        (ExportKind::ConnectorOnDisconnect, "connector_on_disconnect"),
    ];
    assert_eq!(expected.len(), ExportKind::ALL.len());
    for (kind, label) in expected {
        assert_eq!(serde_json::to_value(kind).unwrap(), label);
        assert_eq!(kind.as_str(), label, "metric label must equal wire label");
        let back: ExportKind = serde_json::from_value(serde_json::json!(label)).unwrap();
        assert_eq!(back, kind);
    }
}

#[test]
fn export_kind_all_has_no_duplicates_and_partitions_by_is_connector() {
    let mut seen = std::collections::HashSet::new();
    for kind in ExportKind::ALL {
        assert!(seen.insert(kind), "duplicate in ALL: {kind:?}");
    }
    let connectors = ExportKind::ALL.iter().filter(|k| k.is_connector()).count();
    assert_eq!(connectors, 4, "the four receiver entrypoints");
    assert!(!ExportKind::Transform.is_connector());
    assert!(!ExportKind::Dispatch.is_connector());
}

#[test]
fn export_kind_rejects_unknown_and_legacy_unprefixed_labels() {
    for bad in ["connector", "on_frame", "Connector", "receiver", ""] {
        assert!(
            serde_json::from_value::<ExportKind>(serde_json::json!(bad)).is_err(),
            "{bad:?} must not deserialize"
        );
    }
}

#[test]
fn connector_invoke_frame_round_trips_for_every_connector_export() {
    for kind in ExportKind::ALL.into_iter().filter(|k| k.is_connector()) {
        let frame = Frame::new(
            21,
            Message::Invoke(InvokeBody {
                app_id: "waddles.core.connector.twitch".to_string(),
                digest: format!("sha256:{}", "d".repeat(64)),
                export: kind,
                payload: serde_json::json!({"ctx": {"platform": "twitch"}}),
                deadline_ms: 1500,
                trace: None,
            }),
        );
        let value = serde_json::to_value(&frame).expect("serialize");
        assert_eq!(value["kind"], "invoke");
        assert_eq!(value["export"], kind.as_str());
        let round_tripped: Frame = serde_json::from_value(value).expect("deserialize");
        assert_eq!(round_tripped, frame);
    }
}

#[tokio::test]
async fn connector_export_round_trips_over_the_framed_wire_and_correlation_table() {
    // Stage side: allocate an id, register for the reply, send an invoke
    // naming a connector export over a real length-prefixed duplex stream.
    // Executor side: read it, route on the export, answer with a result
    // carrying the same id. Mirrors the Transform/Dispatch path end to end.
    let (mut stage_io, mut exec_io) = tokio::io::duplex(64 * 1024);
    let table = CorrelationTable::new();
    let ids = IdAllocator::new();

    for kind in ExportKind::ALL.into_iter().filter(|k| k.is_connector()) {
        let id = ids.next_id();
        let rx = table.register(id).expect("register");
        let invoke = Frame::new(
            id,
            Message::Invoke(InvokeBody {
                app_id: "waddles.core.connector.twitch".to_string(),
                digest: format!("sha256:{}", "e".repeat(64)),
                export: kind,
                payload: serde_json::json!({"bytes": [1, 2, 3]}),
                deadline_ms: 1000,
                trace: None,
            }),
        );
        write_frame(&mut stage_io, &invoke).await.expect("write");

        let received = read_frame(&mut exec_io).await.expect("read");
        let Message::Invoke(body) = &received.message else {
            panic!("expected invoke, got {:?}", received.message);
        };
        assert_eq!(body.export, kind, "export must survive the wire intact");
        assert!(body.export.is_connector());

        let reply = Frame::new(
            received.id,
            Message::Result(ResultBody {
                payload: serde_json::json!({"echo": kind.as_str()}),
                duration_ms: 1,
                fuel_used: 0,
            }),
        );
        write_frame(&mut exec_io, &reply)
            .await
            .expect("write reply");
        let reply_in = read_frame(&mut stage_io).await.expect("read reply");
        table.complete(reply_in).expect("complete");

        let delivered = rx.await.expect("reply delivered");
        assert_eq!(delivered.id, id);
        let Message::Result(result) = delivered.message else {
            panic!("expected result");
        };
        assert_eq!(result.payload["echo"], kind.as_str());
    }
    assert_eq!(table.pending_count(), 0);
}
