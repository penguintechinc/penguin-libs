"""Offline self-tests for penguin_pytest.infra.otel_sink."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from penguin_pytest.core import OtelConfig
from penguin_pytest.infra import (
    OtelCounts,
    OtelEmissionSuite,
    OtlpHttpSink,
    count_otlp_payloads,
    parse_collector_dir,
    parse_collector_ndjson,
)


def _logs_payload(
    body: str = "service started",
    attrs: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    """Build a minimal OTLP/JSON logs export request."""
    return {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": [{"key": "service.name", "value": {"stringValue": "svc"}}]
                },
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "body": {"stringValue": body},
                                "attributes": attrs or [],
                            }
                        ]
                    }
                ],
            }
        ]
    }


def _metrics_payload(*, include_histogram: bool = True) -> dict[str, object]:
    """Build a minimal OTLP/JSON metrics export request."""
    metrics: list[dict[str, object]] = [
        {
            "name": "http_requests_total",
            "sum": {
                "dataPoints": [{"attributes": [{"key": "method", "value": {"stringValue": "GET"}}]}]
            },
        }
    ]
    if include_histogram:
        metrics.append(
            {
                "name": "http_request_duration_ms",
                "histogram": {"dataPoints": [{"attributes": []}]},
            }
        )
    return {
        "resourceMetrics": [
            {
                "resource": {"attributes": []},
                "scopeMetrics": [{"metrics": metrics}],
            }
        ]
    }


def _traces_payload(span_attrs: list[dict[str, object]] | None = None) -> dict[str, object]:
    """Build a minimal OTLP/JSON traces export request."""
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": []},
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "name": "GET /healthz",
                                "attributes": span_attrs or [],
                                "events": [
                                    {
                                        "name": "ok",
                                        "attributes": [
                                            {"key": "status", "value": {"intValue": "200"}}
                                        ],
                                    }
                                ],
                            }
                        ]
                    }
                ],
            }
        ]
    }


def _post_json(url: str, body: object) -> tuple[int, dict[str, object]]:
    """Send a JSON POST to the loopback sink using urllib only."""
    encoded = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return int(exc.code), json.loads(exc.read().decode("utf-8"))


def test_otlp_http_sink_collects_all_signals_and_resets() -> None:
    """Loopback sink binds 127.0.0.1:0, serves /healthz, collects signals, and resets."""
    sink = OtlpHttpSink()
    with pytest.raises(RuntimeError, match="not started"):
        _ = sink.port

    with sink:
        assert sink.host == "127.0.0.1"
        assert sink.port > 0
        assert sink.endpoint == f"http://127.0.0.1:{sink.port}"
        assert sink.start() is sink

        with urllib.request.urlopen(f"{sink.endpoint}/healthz", timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8")) == {"status": "ok"}

        status_404, _ = _post_json(f"{sink.endpoint}/v1/unknown", {})
        assert status_404 == 404

        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"{sink.endpoint}/missing", timeout=5)
        assert exc_info.value.code == 404

        s_logs, b_logs = _post_json(f"{sink.endpoint}/v1/logs", _logs_payload())
        s_metrics, _ = _post_json(f"{sink.endpoint}/v1/metrics", _metrics_payload())
        s_traces, _ = _post_json(f"{sink.endpoint}/v1/traces", _traces_payload())
        assert (s_logs, s_metrics, s_traces) == (200, 200, 200)
        assert b_logs == {"partialSuccess": {}}

        counts = sink.wait_for(
            min_logs=1, min_metrics=2, min_histograms=1, min_spans=1, timeout=1.0
        )
        assert counts.logs == 1
        assert counts.metrics == 2
        assert counts.histograms == 1
        assert counts.spans == 1
        assert counts.total_signals == 4
        assert counts.bytes_received > 0
        assert "histograms=1" in counts.format_summary()
        assert counts.to_dict()["spans"] == 1

        payload_map = sink.payloads()
        assert len(payload_map["logs"]) == 1
        assert len(sink.all_payloads()) == 3

        buf = io.StringIO()
        suite = OtelEmissionSuite(
            OtelConfig(min_logs=1, min_metrics=1, min_histograms=1, min_spans=1)
        )
        report = suite.evaluate_sink(sink, stream=buf)
        assert report.passed, report.to_table()
        assert "bytes=" in buf.getvalue()
        assert "logs=1" in buf.getvalue()

        sink.reset()
        assert sink.counts().total_signals == 0
        assert sink.wait_for(min_logs=1, timeout=0.05, poll_interval=0.01).logs == 0


def test_otlp_http_sink_rejects_malformed_requests() -> None:
    """Sink returns HTTP 400 on invalid JSON, non-object bodies, or bad Content-Length."""
    with OtlpHttpSink() as sink:
        bad_list_status, _ = _post_json(f"{sink.endpoint}/v1/logs", [1, 2, 3])
        assert bad_list_status == 400

        req_bad_json = urllib.request.Request(
            f"{sink.endpoint}/v1/logs",
            data=b"{not-json",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_json:
            urllib.request.urlopen(req_bad_json, timeout=5)
        assert exc_json.value.code == 400

        req_bad_len = urllib.request.Request(
            f"{sink.endpoint}/v1/logs",
            data=b"{}",
            headers={"Content-Type": "application/json", "Content-Length": "-1"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_len:
            urllib.request.urlopen(req_bad_len, timeout=5)
        assert exc_len.value.code == 400


def test_otlp_http_sink_missing_and_invalid_content_length() -> None:
    """Raw HTTP client verifies missing and non-integer Content-Length return 400."""
    import http.client

    with OtlpHttpSink() as sink:
        conn = http.client.HTTPConnection(sink.host, sink.port, timeout=5)
        conn.putrequest("POST", "/v1/logs")
        conn.endheaders()
        resp = conn.getresponse()
        assert resp.status == 400
        resp.read()
        conn.close()

        conn2 = http.client.HTTPConnection(sink.host, sink.port, timeout=5)
        conn2.putrequest("POST", "/v1/logs")
        conn2.putheader("Content-Length", "abc")
        conn2.endheaders()
        resp2 = conn2.getresponse()
        assert resp2.status == 400
        resp2.read()
        conn2.close()


def test_parse_collector_ndjson_and_dir(tmp_path: Path) -> None:
    """NDJSON parser handles mixed files, directories, missing files, and bad JSON."""
    ndjson = tmp_path / "telemetry.json"
    ndjson.write_text(
        "\n".join(
            [
                json.dumps(_logs_payload()),
                "",
                json.dumps(_metrics_payload(include_histogram=True)),
                json.dumps(_traces_payload()),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    counts, payloads = parse_collector_ndjson(ndjson)
    assert len(payloads) == 3
    assert (counts.logs, counts.metrics, counts.histograms, counts.spans) == (1, 2, 1, 1)
    assert counts.bytes_received > 0

    buf = io.StringIO()
    report = OtelEmissionSuite(min_spans=1).evaluate_ndjson(ndjson, stream=buf)
    assert report.passed, report.to_table()

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / "logs.json").write_text(json.dumps(_logs_payload()) + "\n", encoding="utf-8")
    (out_dir / "metrics.json").write_text(json.dumps(_metrics_payload()) + "\n", encoding="utf-8")
    dir_counts, dir_payloads = parse_collector_dir(out_dir)
    assert len(dir_payloads) == 2
    assert dir_counts.spans == 0
    assert OtelEmissionSuite(min_spans=0).evaluate_ndjson(out_dir, print_summary=False).passed

    with pytest.raises(FileNotFoundError):
        parse_collector_ndjson(tmp_path / "missing.json")
    with pytest.raises(FileNotFoundError):
        parse_collector_dir(tmp_path / "missing-dir")

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{broken\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid JSON"):
        parse_collector_ndjson(bad_json)

    non_obj = tmp_path / "list.json"
    non_obj.write_text("[1, 2]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="expected JSON object"):
        parse_collector_ndjson(non_obj)


def test_emission_suite_dual_mode_and_hygiene_failures() -> None:
    """Suite fails on zero bytes, missing histograms, PII/secrets, and flag-off leaks."""
    suite_on = OtelEmissionSuite(min_logs=1, min_metrics=1, min_histograms=1, min_spans=1)
    empty_report = suite_on.evaluate(OtelCounts(), (), print_summary=False)
    assert not empty_report.passed
    failed_names = {c.name for c in empty_report.failed_checks}
    assert {
        "otel-bytes-received",
        "otel-logs",
        "otel-metrics",
        "otel-histograms",
        "otel-spans",
        "otel-pii-and-secrets",
    }.issubset(failed_names)

    leaky_log = _logs_payload(
        body="contact alice@example.com with sk-1234567890abcdefghijklmnop",
        attrs=[
            {"key": "api_token", "value": {"stringValue": "raw-secret-value"}},
            {
                "key": "nested_map",
                "value": {
                    "kvlistValue": {
                        "values": [
                            {
                                "key": "tags",
                                "value": {"arrayValue": {"values": [{"stringValue": "a"}]}},
                            }
                        ]
                    }
                },
            },
        ],
    )
    leaky_log["resourceLogs"][0]["scopeLogs"][0]["logRecords"].append(  # type: ignore[index]
        {
            "body": {"kvlistValue": {"values": [{"key": "note", "value": {"stringValue": "hi"}}]}},
            "attributes": [],
        }
    )
    leaky_counts = count_otlp_payloads(logs_payloads=[leaky_log], bytes_received=128)
    leaky_report = OtelEmissionSuite(min_metrics=0, min_histograms=0, min_spans=0).evaluate(
        leaky_counts, [leaky_log], print_summary=False
    )
    assert not leaky_report.passed
    hygiene = next(c for c in leaky_report.checks if c.name == "otel-pii-and-secrets")
    assert not hygiene.passed
    assert "api_token" in hygiene.message
    assert "secret token pattern" in hygiene.message

    suite_off = OtelEmissionSuite(flag_on=False)
    assert suite_off.evaluate(OtelCounts(), print_summary=False).passed
    bad_off = suite_off.evaluate(OtelCounts(logs=1, bytes_received=10), print_summary=False)
    assert not bad_off.passed
    assert "logs=1" in bad_off.checks[0].message


def test_count_otlp_payloads_handles_non_lists() -> None:
    """Payload counter safely ignores non-list envelope fields and counts exponential histograms."""
    counts = count_otlp_payloads(
        logs_payloads=[{"resourceLogs": "invalid"}],
        metrics_payloads=[
            {
                "resourceMetrics": [
                    {"scopeMetrics": [{"metrics": [{"name": "lat", "exponentialHistogram": {}}]}]}
                ]
            }
        ],
        bytes_received=64,
    )
    assert counts == OtelCounts(logs=0, metrics=1, histograms=1, spans=0, bytes_received=64)
