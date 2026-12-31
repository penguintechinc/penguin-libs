"""Ephemeral OTLP/HTTP JSON sink, collector NDJSON parser, and emission gate.

Provides a pure-Python loopback sink bound strictly to 127.0.0.1:0 so unit and
integration tests can validate logs, metrics, histograms, spans, and PII-free
attributes without Docker or hardcoded ports.
"""

from __future__ import annotations

import http.server
import json
import re
import sys
import threading
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from penguin_pytest.core.assertions import assert_no_pii_leak
from penguin_pytest.core.config import OtelConfig
from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport

_LOOPBACK_HOST = "127.0.0.1"
_SIGNAL_PATHS = frozenset({"/v1/logs", "/v1/metrics", "/v1/traces"})
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\b"),
    re.compile(r"\b(?:ghp|gho|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{16,}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{20,}"),
)
_SECRET_KEY_RE = re.compile(
    r"(?:token|secret|password|passwd|api_?key|private_key|access_key|authorization|cookie)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class OtelCounts:
    """Aggregated OTLP signal counts and wire byte volume received by a sink.

    Mirrors the signal breakdown used across PenguinTech telemetry gates so
    histograms are always tracked separately from general metrics.
    """

    logs: int = 0
    metrics: int = 0
    histograms: int = 0
    spans: int = 0
    bytes_received: int = 0

    @property
    def total_signals(self) -> int:
        """Return the sum of log records, metrics, and spans received."""
        return self.logs + self.metrics + self.spans

    def to_dict(self) -> dict[str, int]:
        """Serialize all signal counters into a plain integer dictionary."""
        return {
            "logs": self.logs,
            "metrics": self.metrics,
            "histograms": self.histograms,
            "spans": self.spans,
            "bytes_received": self.bytes_received,
        }

    def format_summary(self) -> str:
        """Format explicit denominator counts for logs and gate output."""
        return (
            f"bytes={self.bytes_received} logs={self.logs} metrics={self.metrics} "
            f"histograms={self.histograms} spans={self.spans}"
        )


def _iter_dicts(value: Any) -> list[dict[str, Any]]:
    """Return dictionary items from a JSON list field, ignoring non-lists."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _count_single_payload(payload: Mapping[str, Any]) -> tuple[int, int, int, int]:
    """Count log records, metrics, histograms, and spans in one OTLP payload."""
    logs = 0
    metrics = 0
    histograms = 0
    spans = 0

    for resource_log in _iter_dicts(payload.get("resourceLogs")):
        for scope_log in _iter_dicts(resource_log.get("scopeLogs")):
            logs += len(_iter_dicts(scope_log.get("logRecords")))

    for resource_metric in _iter_dicts(payload.get("resourceMetrics")):
        for scope_metric in _iter_dicts(resource_metric.get("scopeMetrics")):
            for metric in _iter_dicts(scope_metric.get("metrics")):
                metrics += 1
                if "histogram" in metric or "exponentialHistogram" in metric:
                    histograms += 1

    for resource_span in _iter_dicts(payload.get("resourceSpans")):
        for scope_span in _iter_dicts(resource_span.get("scopeSpans")):
            spans += len(_iter_dicts(scope_span.get("spans")))

    return logs, metrics, histograms, spans


def count_otlp_payloads(
    logs_payloads: Sequence[Mapping[str, Any]] = (),
    metrics_payloads: Sequence[Mapping[str, Any]] = (),
    traces_payloads: Sequence[Mapping[str, Any]] = (),
    *,
    bytes_received: int = 0,
) -> OtelCounts:
    """Count OTLP JSON signals across logs, metrics, and trace payload batches.

    Inspects standard OTLP/JSON resource/scope envelopes and counts both
    `histogram` and `exponentialHistogram` metrics explicitly.
    """
    logs = 0
    metrics = 0
    histograms = 0
    spans = 0
    for payload in (*logs_payloads, *metrics_payloads, *traces_payloads):
        p_logs, p_metrics, p_histograms, p_spans = _count_single_payload(payload)
        logs += p_logs
        metrics += p_metrics
        histograms += p_histograms
        spans += p_spans
    return OtelCounts(
        logs=logs,
        metrics=metrics,
        histograms=histograms,
        spans=spans,
        bytes_received=bytes_received,
    )


def parse_collector_ndjson(path: str | Path) -> tuple[OtelCounts, list[dict[str, Any]]]:
    """Parse an OpenTelemetry Collector file-exporter NDJSON output file.

    Reads one OTLP/JSON export object per non-empty line, failing loudly when
    the file is missing or contains malformed JSON.
    """
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Collector NDJSON file not found: {file_path}")
    raw_bytes = file_path.read_bytes()
    text = raw_bytes.decode("utf-8")
    payloads: list[dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            decoded = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{file_path}:{line_no}: invalid JSON in collector NDJSON") from exc
        if not isinstance(decoded, dict):
            raise ValueError(
                f"{file_path}:{line_no}: expected JSON object, got {type(decoded).__name__}"
            )
        payloads.append(decoded)
    counts = count_otlp_payloads(payloads, bytes_received=len(raw_bytes))
    return counts, payloads


def parse_collector_dir(
    out_dir: str | Path,
    *,
    filenames: Sequence[str] = ("logs.json", "metrics.json", "traces.json"),
) -> tuple[OtelCounts, list[dict[str, Any]]]:
    """Parse collector NDJSON signal files from one output directory.

    Missing signal files contribute zero bytes and zero items so an incomplete
    collector run fails downstream threshold checks instead of skipping.
    """
    base = Path(out_dir)
    if not base.is_dir():
        raise FileNotFoundError(f"Collector output directory not found: {base}")
    total_bytes = 0
    all_payloads: list[dict[str, Any]] = []
    for name in filenames:
        candidate = base / name
        if candidate.is_file():
            file_counts, file_payloads = parse_collector_ndjson(candidate)
            total_bytes += file_counts.bytes_received
            all_payloads.extend(file_payloads)
    return count_otlp_payloads(all_payloads, bytes_received=total_bytes), all_payloads


def _extract_any_value(value: Any) -> Any:
    """Unwrap an OTLP AnyValue dictionary into a plain Python scalar or container."""
    if not isinstance(value, Mapping):
        return value
    for key in ("stringValue", "boolValue", "intValue", "doubleValue", "bytesValue"):
        if key in value:
            return value[key]
    if "arrayValue" in value and isinstance(value["arrayValue"], Mapping):
        values = value["arrayValue"].get("values", [])
        return [_extract_any_value(item) for item in values] if isinstance(values, list) else []
    if "kvlistValue" in value and isinstance(value["kvlistValue"], Mapping):
        return _extract_attributes(value["kvlistValue"].get("values", []))
    return dict(value)


def _extract_attributes(raw_attrs: Any) -> dict[str, Any]:
    """Convert an OTLP KeyValue attribute list into a normalized mapping."""
    result: dict[str, Any] = {}
    for entry in _iter_dicts(raw_attrs):
        key = entry.get("key")
        if isinstance(key, str):
            result[key] = _extract_any_value(entry.get("value"))
    return result


def _collect_otlp_inspection_items(
    payload: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Extract normalized OTLP attributes and body strings for PII/secret scanning."""
    merged_attrs: dict[str, Any] = {}
    texts: list[str] = []

    def _absorb_attrs(raw: Any, prefix: str) -> None:
        """Flatten OTLP attributes into the inspection map and collect text values."""
        attrs = _extract_attributes(raw)
        for key, val in attrs.items():
            full_key = f"{prefix}.{key}" if prefix else key
            merged_attrs[key] = val
            merged_attrs[full_key] = val
            if isinstance(val, str):
                texts.append(val)

    for resource_log in _iter_dicts(payload.get("resourceLogs")):
        res = resource_log.get("resource")
        if isinstance(res, Mapping):
            _absorb_attrs(res.get("attributes"), "resource")
        for scope_log in _iter_dicts(resource_log.get("scopeLogs")):
            for record in _iter_dicts(scope_log.get("logRecords")):
                _absorb_attrs(record.get("attributes"), "log")
                body = _extract_any_value(record.get("body"))
                if isinstance(body, str):
                    texts.append(body)
                elif isinstance(body, Mapping):
                    for k, v in body.items():
                        merged_attrs[str(k)] = v
                        if isinstance(v, str):
                            texts.append(v)

    for resource_metric in _iter_dicts(payload.get("resourceMetrics")):
        res = resource_metric.get("resource")
        if isinstance(res, Mapping):
            _absorb_attrs(res.get("attributes"), "resource")
        for scope_metric in _iter_dicts(resource_metric.get("scopeMetrics")):
            for metric in _iter_dicts(scope_metric.get("metrics")):
                for metric_kind in ("gauge", "sum", "histogram", "exponentialHistogram"):
                    block = metric.get(metric_kind)
                    if isinstance(block, Mapping):
                        for point in _iter_dicts(block.get("dataPoints")):
                            _absorb_attrs(point.get("attributes"), "metric")

    for resource_span in _iter_dicts(payload.get("resourceSpans")):
        res = resource_span.get("resource")
        if isinstance(res, Mapping):
            _absorb_attrs(res.get("attributes"), "resource")
        for scope_span in _iter_dicts(resource_span.get("scopeSpans")):
            for span in _iter_dicts(scope_span.get("spans")):
                _absorb_attrs(span.get("attributes"), "span")
                name = span.get("name")
                if isinstance(name, str):
                    texts.append(name)
                for event in _iter_dicts(span.get("events")):
                    _absorb_attrs(event.get("attributes"), "event")

    return merged_attrs, texts


def _scan_payload_secrets(payloads: Sequence[Mapping[str, Any]]) -> tuple[int, list[str]]:
    """Scan OTLP payloads for unmasked secrets without returning raw secret values."""
    findings: list[str] = []
    scanned = 0
    for idx, payload in enumerate(payloads):
        attrs, texts = _collect_otlp_inspection_items(payload)
        for key, val in attrs.items():
            scanned += 1
            leaf = key.rsplit(".", 1)[-1]
            if (
                _SECRET_KEY_RE.search(leaf)
                and isinstance(val, str)
                and val.strip()
                and not any(mark in val for mark in ("***", "[REDACTED]", "<redacted>", "…"))
            ):
                findings.append(f"payload[{idx}].{key} (unmasked secret-like key)")
        for text in texts:
            scanned += 1
            for pattern in _SECRET_PATTERNS:
                if pattern.search(text):
                    findings.append(f"payload[{idx}] (secret token pattern)")
                    break
    return scanned, findings


class _OtlpState:
    """Thread-safe buffer holding collected OTLP/HTTP JSON payloads and byte totals."""

    def __init__(self) -> None:
        """Initialize empty per-signal payload lists protected by a lock."""
        self.lock = threading.Lock()
        self.logs: list[dict[str, Any]] = []
        self.metrics: list[dict[str, Any]] = []
        self.traces: list[dict[str, Any]] = []
        self.bytes_received = 0

    def record(self, path: str, body_len: int, payload: dict[str, Any]) -> None:
        """Append one decoded OTLP JSON export batch to the matching signal bucket."""
        with self.lock:
            self.bytes_received += body_len
            if path == "/v1/logs":
                self.logs.append(payload)
            elif path == "/v1/metrics":
                self.metrics.append(payload)
            elif path == "/v1/traces":
                self.traces.append(payload)

    def reset(self) -> None:
        """Clear all stored payloads and reset the received byte counter."""
        with self.lock:
            self.logs.clear()
            self.metrics.clear()
            self.traces.clear()
            self.bytes_received = 0

    def snapshot_payloads(self) -> dict[str, list[dict[str, Any]]]:
        """Return shallow copies of each signal's collected payload list."""
        with self.lock:
            return {
                "logs": list(self.logs),
                "metrics": list(self.metrics),
                "traces": list(self.traces),
            }

    def counts(self) -> OtelCounts:
        """Compute current OtelCounts under lock for consistent reads."""
        with self.lock:
            return count_otlp_payloads(
                self.logs,
                self.metrics,
                self.traces,
                bytes_received=self.bytes_received,
            )


class _LoopbackOtlpServer(http.server.ThreadingHTTPServer):
    """ThreadingHTTPServer bound to loopback carrying shared OTLP sink state."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, state: _OtlpState) -> None:
        """Bind strictly to 127.0.0.1:0 with the OTLP JSON request handler."""
        self.state = state
        super().__init__((_LOOPBACK_HOST, 0), _OtlpRequestHandler)


class _OtlpRequestHandler(http.server.BaseHTTPRequestHandler):
    """HTTP handler accepting OTLP/HTTP JSON exports on /v1/{logs,metrics,traces}."""

    server: _LoopbackOtlpServer

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        """Write a JSON response with explicit Content-Length header."""
        encoded = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:
        """Respond to loopback readiness probes on /healthz."""
        clean_path = self.path.split("?", 1)[0].rstrip("/")
        if clean_path == "/healthz":
            self._send_json(200, {"status": "ok"})
            return
        self._send_json(404, {"error": f"unknown path {clean_path}"})

    def do_POST(self) -> None:
        """Ingest one OTLP/HTTP JSON payload for logs, metrics, or traces."""
        clean_path = self.path.split("?", 1)[0].rstrip("/")
        if clean_path not in _SIGNAL_PATHS:
            raw_length = self.headers.get("Content-Length")
            if raw_length is not None:
                try:
                    drain_len = int(raw_length)
                except ValueError:
                    drain_len = 0
                if 0 < drain_len <= 1_048_576:
                    self.rfile.read(drain_len)
            self._send_json(404, {"error": f"unknown OTLP endpoint {clean_path}"})
            return
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            self._send_json(400, {"error": "missing Content-Length header"})
            return
        try:
            length = int(raw_length)
        except ValueError:
            self._send_json(400, {"error": "invalid Content-Length header"})
            return
        if length < 0:
            self._send_json(400, {"error": "negative Content-Length header"})
            return
        raw_body = self.rfile.read(length)
        try:
            decoded = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "invalid UTF-8 JSON body"})
            return
        if not isinstance(decoded, dict):
            self._send_json(400, {"error": "expected JSON object body"})
            return
        self.server.state.record(clean_path, len(raw_body), decoded)
        self._send_json(200, {"partialSuccess": {}})

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress per-request stderr noise during automated test runs."""
        return


class OtlpHttpSink:
    """Context-managed ephemeral OTLP/HTTP JSON sink bound to 127.0.0.1:0.

    Collects `/v1/logs`, `/v1/metrics`, and `/v1/traces` JSON batches in memory
    on a random loopback port with clean daemon-thread shutdown.
    """

    def __init__(self) -> None:
        """Initialize sink state without binding a socket until start/enter."""
        self._state = _OtlpState()
        self._server: _LoopbackOtlpServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def host(self) -> str:
        """Return the loopback host address the sink binds to."""
        return _LOOPBACK_HOST

    @property
    def port(self) -> int:
        """Return the ephemeral bound port, raising RuntimeError if stopped."""
        if self._server is None:
            raise RuntimeError("OtlpHttpSink is not started")
        return int(self._server.server_address[1])

    @property
    def endpoint(self) -> str:
        """Return the base HTTP endpoint URL for OTEL_EXPORTER_OTLP_ENDPOINT."""
        return f"http://{self.host}:{self.port}"

    def start(self) -> OtlpHttpSink:
        """Bind 127.0.0.1:0 and launch the background HTTP serving thread."""
        if self._server is not None:
            return self
        server = _LoopbackOtlpServer(self._state)
        thread = threading.Thread(target=server.serve_forever, daemon=True, name="ptf-otlp-sink")
        thread.start()
        self._server = server
        self._thread = thread
        return self

    def close(self) -> None:
        """Stop the background server thread and release the loopback socket."""
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5.0)

    def __enter__(self) -> OtlpHttpSink:
        """Start the sink server on entering a `with` block."""
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Shut down the sink server cleanly on exiting a `with` block."""
        self.close()

    def reset(self) -> None:
        """Clear all captured payloads and reset the byte counter."""
        self._state.reset()

    def counts(self) -> OtelCounts:
        """Return current aggregated counts across all collected signal batches."""
        return self._state.counts()

    def payloads(self) -> dict[str, list[dict[str, Any]]]:
        """Return copied lists of captured payloads keyed by signal name."""
        return self._state.snapshot_payloads()

    def all_payloads(self) -> list[dict[str, Any]]:
        """Return one flat list containing all collected log, metric, and trace batches."""
        snap = self._state.snapshot_payloads()
        return [*snap["logs"], *snap["metrics"], *snap["traces"]]

    def wait_for(
        self,
        *,
        min_logs: int = 0,
        min_metrics: int = 0,
        min_histograms: int = 0,
        min_spans: int = 0,
        timeout: float = 5.0,
        poll_interval: float = 0.05,
    ) -> OtelCounts:
        """Poll captured counts until minimums are met or the deadline expires.

        Returns the final OtelCounts whether or not thresholds were reached so
        callers can print denominators and assert explicitly.
        """
        deadline = time.monotonic() + timeout
        counts = self.counts()
        while time.monotonic() < deadline:
            if (
                counts.logs >= min_logs
                and counts.metrics >= min_metrics
                and counts.histograms >= min_histograms
                and counts.spans >= min_spans
            ):
                return counts
            time.sleep(poll_interval)
            counts = self.counts()
        return counts


class OtelEmissionSuite:
    """Gate evaluator enforcing OTel signal floors, dual-mode flags, and hygiene.

    Prints explicit denominators before asserting counts so zero bytes, missing
    histograms, leaking attributes, or unexpected flag-off emissions fail loud.
    """

    def __init__(
        self,
        config: OtelConfig | None = None,
        *,
        min_logs: int | None = None,
        min_metrics: int | None = None,
        min_histograms: int | None = None,
        min_spans: int | None = None,
        flag_on: bool = True,
        extra_pii_keys: Collection[str] = (),
        allow_pii_keys: Collection[str] = (),
    ) -> None:
        """Configure emission minimums from an optional OtelConfig and overrides."""
        base = config or OtelConfig()
        self.min_logs = base.min_logs if min_logs is None else min_logs
        self.min_metrics = base.min_metrics if min_metrics is None else min_metrics
        self.min_histograms = base.min_histograms if min_histograms is None else min_histograms
        self.min_spans = base.min_spans if min_spans is None else min_spans
        self.flag_on = flag_on
        self.extra_pii_keys = tuple(extra_pii_keys)
        self.allow_pii_keys = tuple(allow_pii_keys)

    def _check_threshold(self, name: str, got: int, minimum: int) -> CheckResult:
        """Build a CheckResult verifying one signal count meets its minimum."""
        if got >= minimum:
            items = got if got > 0 else 1
            return CheckResult(
                name=name,
                status=CheckStatus.PASS,
                items_checked=items,
                message=f"got={got} min={minimum}",
                details={"got": got, "min": minimum},
            )
        return CheckResult(
            name=name,
            status=CheckStatus.FAIL,
            items_checked=got,
            message=f"got={got} below required min={minimum}",
            details={"got": got, "min": minimum},
        )

    def _check_hygiene(self, payloads: Sequence[Mapping[str, Any]]) -> CheckResult:
        """Check extracted OTLP attributes and bodies for PII or raw secrets."""
        if not payloads:
            return CheckResult(
                name="otel-pii-and-secrets",
                status=CheckStatus.FAIL,
                items_checked=0,
                message="no OTLP payloads provided for PII/secret inspection",
            )
        pii_findings: list[str] = []
        scanned = 0
        for idx, payload in enumerate(payloads):
            attrs, texts = _collect_otlp_inspection_items(payload)
            try:
                scanned += assert_no_pii_leak(
                    attrs,
                    extra_keys=self.extra_pii_keys,
                    allow_keys=self.allow_pii_keys,
                    context=f"payload[{idx}].attributes",
                )
                scanned += assert_no_pii_leak(
                    texts,
                    extra_keys=self.extra_pii_keys,
                    allow_keys=self.allow_pii_keys,
                    context=f"payload[{idx}].text",
                )
            except AssertionError as exc:
                pii_findings.append(str(exc))
        sec_scanned, sec_findings = _scan_payload_secrets(payloads)
        scanned += sec_scanned
        all_findings = [*pii_findings, *sec_findings]
        items = max(len(payloads), scanned)
        if all_findings:
            return CheckResult(
                name="otel-pii-and-secrets",
                status=CheckStatus.FAIL,
                items_checked=items,
                message="; ".join(all_findings),
                details={"findings": all_findings},
            )
        return CheckResult(
            name="otel-pii-and-secrets",
            status=CheckStatus.PASS,
            items_checked=items,
            message=f"clean across {len(payloads)} payload(s) ({scanned} fields/values scanned)",
        )

    def evaluate(
        self,
        counts: OtelCounts,
        payloads: Sequence[Mapping[str, Any]] = (),
        *,
        gate: str = "otel-emission",
        print_summary: bool = True,
        stream: TextIO | None = None,
    ) -> GateReport:
        """Evaluate OTel counts and payloads against flag-on or flag-off policy.

        Prints explicit signal denominators before returning the GateReport so
        every run reports exactly what reached the collector or sink.
        """
        summary = f"OTel emission (flag_on={self.flag_on}): {counts.format_summary()}"
        if print_summary:
            target = sys.stdout if stream is None else stream
            target.write(summary + "\n")

        report = GateReport(
            gate=gate,
            metadata={
                "flag_on": self.flag_on,
                "counts": counts.to_dict(),
                "summary": summary,
            },
        )

        if not self.flag_on:
            violations: list[str] = []
            for label, value in (
                ("bytes_received", counts.bytes_received),
                ("logs", counts.logs),
                ("metrics", counts.metrics),
                ("histograms", counts.histograms),
                ("spans", counts.spans),
            ):
                if value != 0:
                    violations.append(f"{label}={value}")
            report.add(
                CheckResult(
                    name="otel-flag-off-silence",
                    status=CheckStatus.FAIL if violations else CheckStatus.PASS,
                    items_checked=5,
                    message=(
                        f"flag-off emitted telemetry: {', '.join(violations)}"
                        if violations
                        else "zero telemetry emitted while flag is OFF"
                    ),
                    details=counts.to_dict(),
                )
            )
            return report

        report.add(
            CheckResult(
                name="otel-bytes-received",
                status=CheckStatus.PASS if counts.bytes_received > 0 else CheckStatus.FAIL,
                items_checked=counts.bytes_received,
                message=(
                    f"received {counts.bytes_received} bytes"
                    if counts.bytes_received > 0
                    else "sink received 0 bytes"
                ),
            )
        )
        report.add(self._check_threshold("otel-logs", counts.logs, self.min_logs))
        report.add(self._check_threshold("otel-metrics", counts.metrics, self.min_metrics))
        report.add(self._check_threshold("otel-histograms", counts.histograms, self.min_histograms))
        report.add(self._check_threshold("otel-spans", counts.spans, self.min_spans))
        report.add(self._check_hygiene(payloads))
        return report

    def evaluate_sink(
        self,
        sink: OtlpHttpSink,
        *,
        gate: str = "otel-emission",
        print_summary: bool = True,
        stream: TextIO | None = None,
    ) -> GateReport:
        """Evaluate signals currently collected by an OtlpHttpSink instance."""
        return self.evaluate(
            sink.counts(),
            sink.all_payloads(),
            gate=gate,
            print_summary=print_summary,
            stream=stream,
        )

    def evaluate_ndjson(
        self,
        path: str | Path,
        *,
        gate: str = "otel-emission",
        print_summary: bool = True,
        stream: TextIO | None = None,
    ) -> GateReport:
        """Parse a collector NDJSON file or directory and evaluate emission rules."""
        target = Path(path)
        counts, payloads = (
            parse_collector_dir(target) if target.is_dir() else parse_collector_ndjson(target)
        )
        return self.evaluate(
            counts,
            payloads,
            gate=gate,
            print_summary=print_summary,
            stream=stream,
        )
