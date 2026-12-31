"""Loopback scripted HTTP server for cross-language client and contract tests.

Binds strictly to 127.0.0.1:0, uses stdlib only, drains incoming request bodies
cleanly to avoid TCP resets, and supports static responses, dynamic handlers,
FIFO retry queues, latency delays, and dropped-connection fault injection.
"""

from __future__ import annotations

import http.server
import json
import threading
import time
import urllib.parse
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

_LOOPBACK_HOST = "127.0.0.1"
_DEFAULT_MAX_BODY_BYTES = 16 * 1024 * 1024


def _normalize_path(path: str) -> str:
    """Strip query/fragment parts and trailing slashes while preserving root `/`."""
    clean = path.split("?", 1)[0].split("#", 1)[0].strip()
    if not clean:
        return "/"
    if not clean.startswith("/"):
        clean = f"/{clean}"
    if len(clean) > 1:
        clean = clean.rstrip("/")
    return clean


def _normalize_method(method: str) -> str:
    """Normalize an HTTP method name to uppercase and reject blank strings."""
    normalized = method.strip().upper()
    if not normalized:
        raise ValueError("HTTP method must not be empty")
    return normalized


@dataclass(frozen=True)
class RecordedRequest:
    """Immutable snapshot of one HTTP request received by ScriptedHttpServer.

    Header names are lowercased so lookups are case-insensitive regardless of
    which language HTTP client sent the request.
    """

    method: str
    path: str
    raw_path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    body: bytes
    timestamp: float

    def header(self, name: str, default: str | None = None) -> str | None:
        """Return a header value using case-insensitive lookup."""
        return self.headers.get(name.lower(), default)

    def text(self, encoding: str = "utf-8") -> str:
        """Decode the captured raw request body using the given encoding."""
        return self.body.decode(encoding)

    def json(self) -> Any:
        """Parse the captured raw request body as UTF-8 JSON."""
        return json.loads(self.body.decode("utf-8"))


@dataclass(frozen=True)
class ScriptedResponse:
    """Declarative HTTP response with optional latency or connection-drop faults.

    Accepts raw bytes, UTF-8 text, JSON-serializable mappings/lists, or None,
    and automatically populates `Content-Type` when omitted by the caller.
    """

    status: int = 200
    body: bytes | str | Mapping[str, Any] | Sequence[Any] | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    delay_seconds: float = 0.0
    drop_connection: bool = False

    def __post_init__(self) -> None:
        """Validate status code and delay bounds eagerly."""
        if isinstance(self.status, bool) or not 100 <= self.status <= 599:
            raise ValueError(f"HTTP status must be in 100..599, got {self.status!r}")
        if isinstance(self.delay_seconds, bool) or self.delay_seconds < 0:
            raise ValueError(f"delay_seconds must be >= 0, got {self.delay_seconds!r}")

    @classmethod
    def json(
        cls,
        data: Any,
        *,
        status: int = 200,
        headers: Mapping[str, str] | None = None,
        delay_seconds: float = 0.0,
    ) -> ScriptedResponse:
        """Build a JSON response with `Content-Type: application/json`."""
        merged = {"Content-Type": "application/json"}
        if headers:
            merged.update(headers)
        encoded = json.dumps(data).encode("utf-8")
        return cls(status=status, body=encoded, headers=merged, delay_seconds=delay_seconds)

    @classmethod
    def text(
        cls,
        content: str,
        *,
        status: int = 200,
        headers: Mapping[str, str] | None = None,
        delay_seconds: float = 0.0,
    ) -> ScriptedResponse:
        """Build a plain-text UTF-8 response."""
        merged = {"Content-Type": "text/plain; charset=utf-8"}
        if headers:
            merged.update(headers)
        return cls(status=status, body=content, headers=merged, delay_seconds=delay_seconds)

    @classmethod
    def raw(
        cls,
        content: bytes,
        *,
        status: int = 200,
        content_type: str = "application/octet-stream",
        headers: Mapping[str, str] | None = None,
        delay_seconds: float = 0.0,
    ) -> ScriptedResponse:
        """Build a raw binary response with an explicit media type."""
        merged = {"Content-Type": content_type}
        if headers:
            merged.update(headers)
        return cls(status=status, body=content, headers=merged, delay_seconds=delay_seconds)

    def encode(self) -> tuple[int, dict[str, str], bytes]:
        """Serialize status, normalized headers, and raw payload bytes for wire send."""
        out_headers = dict(self.headers)
        lower_keys = {k.lower() for k in out_headers}
        if self.body is None:
            payload = b""
        elif isinstance(self.body, bytes):
            payload = self.body
            if "content-type" not in lower_keys:
                out_headers["Content-Type"] = "application/octet-stream"
        elif isinstance(self.body, str):
            payload = self.body.encode("utf-8")
            if "content-type" not in lower_keys:
                out_headers["Content-Type"] = "text/plain; charset=utf-8"
        else:
            payload = json.dumps(self.body).encode("utf-8")
            if "content-type" not in lower_keys:
                out_headers["Content-Type"] = "application/json"
        return self.status, out_headers, payload


HttpHandler = Callable[[RecordedRequest], ScriptedResponse]


class _HttpServerState:
    """Thread-safe route registry, FIFO response queues, and request log."""

    def __init__(self, *, default_status: int, max_body_bytes: int) -> None:
        """Initialize empty queues, handlers, and request storage."""
        self.default_status = default_status
        self.max_body_bytes = max_body_bytes
        self._lock = threading.Lock()
        self._requests: list[RecordedRequest] = []
        self._queues: dict[tuple[str, str], deque[ScriptedResponse]] = {}
        self._handlers: dict[tuple[str, str], HttpHandler] = {}

    def enqueue(self, method: str, path: str, responses: Sequence[ScriptedResponse]) -> None:
        """Append scripted responses to the FIFO queue for `(method, path)`."""
        key = (_normalize_method(method), _normalize_path(path))
        with self._lock:
            bucket = self._queues.setdefault(key, deque())
            bucket.extend(responses)

    def register_handler(self, method: str, path: str, handler: HttpHandler) -> None:
        """Bind a dynamic handler callable to `(method, path)`."""
        key = (_normalize_method(method), _normalize_path(path))
        with self._lock:
            self._handlers[key] = handler

    def record_and_resolve(
        self,
        req: RecordedRequest,
    ) -> tuple[ScriptedResponse | None, HttpHandler | None]:
        """Record one request and select a queued response or matching handler."""
        exact_key = (req.method, req.path)
        wildcard_key = ("*", req.path)
        with self._lock:
            self._requests.append(req)
            queue = self._queues.get(exact_key)
            if queue:
                return queue.popleft(), None
            handler = self._handlers.get(exact_key) or self._handlers.get(wildcard_key)
            return None, handler

    def snapshot_requests(self) -> list[RecordedRequest]:
        """Return a shallow copy of all recorded requests in arrival order."""
        with self._lock:
            return list(self._requests)

    def reset(self, *, clear_queues: bool, clear_handlers: bool) -> None:
        """Clear recorded requests and optionally wipe queued responses/handlers."""
        with self._lock:
            self._requests.clear()
            if clear_queues:
                self._queues.clear()
            if clear_handlers:
                self._handlers.clear()


class _LoopbackHttpServer(http.server.ThreadingHTTPServer):
    """ThreadingHTTPServer bound strictly to 127.0.0.1:0 with shared mock state."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, state: _HttpServerState) -> None:
        """Bind an ephemeral loopback socket and attach mock state."""
        self.state = state
        super().__init__((_LOOPBACK_HOST, 0), _ScriptedRequestHandler)


class _ScriptedRequestHandler(http.server.BaseHTTPRequestHandler):
    """HTTP/1.1 request handler that drains bodies and dispatches mock responses."""

    server: _LoopbackHttpServer
    protocol_version = "HTTP/1.1"

    def _read_chunked_body(self, limit: int) -> tuple[bytes, bool]:
        """Read a chunked transfer-encoded body up to `limit` bytes."""
        chunks: list[bytes] = []
        total = 0
        while True:
            size_line = self.rfile.readline(65_536)
            if not size_line:
                return b"".join(chunks), False
            size_token = size_line.split(b";", 1)[0].strip()
            try:
                chunk_size = int(size_token, 16)
            except ValueError:
                return b"", True
            if chunk_size == 0:
                while True:
                    trailer = self.rfile.readline(65_536)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                return b"".join(chunks), False
            if total + chunk_size > limit:
                return b"", True
            chunks.append(self.rfile.read(chunk_size))
            total += chunk_size
            self.rfile.read(2)

    def _read_body(self) -> tuple[bytes, int | None]:
        """Read request body cleanly using Transfer-Encoding or Content-Length."""
        limit = self.server.state.max_body_bytes
        transfer = self.headers.get("Transfer-Encoding", "")
        if "chunked" in transfer.lower():
            body, too_large_or_bad = self._read_chunked_body(limit)
            if too_large_or_bad:
                return b"", 413
            return body, None
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b"", None
        try:
            length = int(raw_length)
        except ValueError:
            return b"", 400
        if length < 0:
            return b"", 400
        if length > limit:
            return b"", 413
        if length == 0:
            return b"", None
        return self.rfile.read(length), None

    def _send_response(self, response: ScriptedResponse, *, head_only: bool) -> None:
        """Apply optional delay or drop fault, then write the HTTP response."""
        if response.delay_seconds > 0:
            time.sleep(response.delay_seconds)
        if response.drop_connection:
            self.close_connection = True
            self.connection.close()
            return
        status, headers, payload = response.encode()
        try:
            self.send_response(status)
            has_length = False
            for key, value in headers.items():
                low = key.lower()
                if low == "content-length":
                    has_length = True
                if low == "connection":
                    continue
                self.send_header(key, value)
            if not has_length:
                self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            if not head_only and payload:
                self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        finally:
            self.close_connection = True

    def _handle_all(self) -> None:
        """Parse, record, and answer any supported HTTP method."""
        raw_body, err_status = self._read_body()
        if err_status is not None:
            self._send_response(
                ScriptedResponse.json({"error": "invalid request body"}, status=err_status),
                head_only=self.command == "HEAD",
            )
            return
        parsed = urllib.parse.urlsplit(self.path)
        norm_path = _normalize_path(parsed.path)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        headers = {k.lower(): v for k, v in self.headers.items()}
        recorded = RecordedRequest(
            method=self.command.upper(),
            path=norm_path,
            raw_path=self.path,
            query=query,
            headers=headers,
            body=raw_body,
            timestamp=time.time(),
        )
        queued, handler = self.server.state.record_and_resolve(recorded)
        if queued is not None:
            response = queued
        elif handler is not None:
            response = handler(recorded)
        else:
            response = ScriptedResponse.json(
                {"error": f"no mock route for {recorded.method} {recorded.path}"},
                status=self.server.state.default_status,
            )
        self._send_response(response, head_only=recorded.method == "HEAD")

    def do_GET(self) -> None:
        """Dispatch GET requests through the shared scripted handler."""
        self._handle_all()

    def do_POST(self) -> None:
        """Dispatch POST requests through the shared scripted handler."""
        self._handle_all()

    def do_PUT(self) -> None:
        """Dispatch PUT requests through the shared scripted handler."""
        self._handle_all()

    def do_PATCH(self) -> None:
        """Dispatch PATCH requests through the shared scripted handler."""
        self._handle_all()

    def do_DELETE(self) -> None:
        """Dispatch DELETE requests through the shared scripted handler."""
        self._handle_all()

    def do_OPTIONS(self) -> None:
        """Dispatch OPTIONS requests through the shared scripted handler."""
        self._handle_all()

    def do_HEAD(self) -> None:
        """Dispatch HEAD requests without emitting a body on the wire."""
        self._handle_all()

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress default stderr request logs during automated test runs."""
        return


class ScriptedHttpServer:
    """Context-managed loopback HTTP server for cross-language mock testing.

    Supports queued sequential responses for retry/backoff tests, dynamic
    handlers, latency/disconnect fault injection, and request assertions.
    """

    def __init__(
        self,
        *,
        default_status: int = 404,
        max_body_bytes: int = _DEFAULT_MAX_BODY_BYTES,
    ) -> None:
        """Configure server defaults without binding a socket until start/enter."""
        if isinstance(default_status, bool) or not 100 <= default_status <= 599:
            raise ValueError(f"default_status must be in 100..599, got {default_status!r}")
        if isinstance(max_body_bytes, bool) or max_body_bytes <= 0:
            raise ValueError(f"max_body_bytes must be positive, got {max_body_bytes!r}")
        self._state = _HttpServerState(
            default_status=default_status,
            max_body_bytes=max_body_bytes,
        )
        self._server: _LoopbackHttpServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def host(self) -> str:
        """Return the loopback IP address bound by this server."""
        return _LOOPBACK_HOST

    @property
    def port(self) -> int:
        """Return the ephemeral bound port, raising RuntimeError if stopped."""
        if self._server is None:
            raise RuntimeError("ScriptedHttpServer is not started")
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        """Return the base `http://127.0.0.1:<port>` URL for the running server."""
        return f"http://{self.host}:{self.port}"

    def url(self, path: str = "/") -> str:
        """Join a relative path onto the server's loopback base URL."""
        cleaned = path.lstrip("/")
        if not cleaned:
            return f"{self.base_url}/"
        return f"{self.base_url}/{cleaned}"

    @property
    def requests(self) -> list[RecordedRequest]:
        """Return a copied list of every recorded request in arrival order."""
        return self._state.snapshot_requests()

    def requests_for(self, method: str, path: str) -> list[RecordedRequest]:
        """Return all recorded requests matching `(method, path)`."""
        want_method = _normalize_method(method)
        want_path = _normalize_path(path)
        return [
            req
            for req in self._state.snapshot_requests()
            if req.method == want_method and req.path == want_path
        ]

    def enqueue(
        self,
        method: str,
        path: str,
        response_or_list: ScriptedResponse | Sequence[ScriptedResponse],
    ) -> None:
        """Queue one or more sequential responses for `(method, path)`."""
        if isinstance(response_or_list, ScriptedResponse):
            items: list[ScriptedResponse] = [response_or_list]
        else:
            items = list(response_or_list)
            if not items:
                raise ValueError("response_or_list must not be empty")
        self._state.enqueue(method, path, items)

    def register_handler(self, method: str, path: str, handler: HttpHandler) -> None:
        """Register a dynamic handler callable for `(method, path)`."""
        self._state.register_handler(method, path, handler)

    def assert_called(
        self,
        method: str,
        path: str,
        min_count: int = 1,
    ) -> list[RecordedRequest]:
        """Assert `(method, path)` was called at least `min_count` times."""
        if isinstance(min_count, bool) or min_count < 1:
            raise ValueError(f"min_count must be >= 1, got {min_count!r}")
        matched = self.requests_for(method, path)
        if len(matched) < min_count:
            raise AssertionError(
                f"Expected {_normalize_method(method)} {_normalize_path(path)} to be called "
                f"at least {min_count} time(s), got {len(matched)}"
            )
        return matched

    def assert_not_called(self, method: str, path: str) -> None:
        """Assert `(method, path)` received zero requests."""
        matched = self.requests_for(method, path)
        if matched:
            raise AssertionError(
                f"Expected {_normalize_method(method)} {_normalize_path(path)} not to be called, "
                f"got {len(matched)} call(s)"
            )

    def reset(self, *, clear_queues: bool = True, clear_handlers: bool = False) -> None:
        """Clear recorded requests and queued responses, optionally dropping handlers."""
        self._state.reset(clear_queues=clear_queues, clear_handlers=clear_handlers)

    def start(self) -> ScriptedHttpServer:
        """Bind 127.0.0.1:0 and start the daemon serving thread."""
        if self._server is not None:
            return self
        server = _LoopbackHttpServer(self._state)
        thread = threading.Thread(target=server.serve_forever, daemon=True, name="ptf-mock-http")
        thread.start()
        self._server = server
        self._thread = thread
        return self

    def close(self) -> None:
        """Stop the serving thread and close the listening loopback socket."""
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5.0)

    def __enter__(self) -> ScriptedHttpServer:
        """Start the loopback HTTP server on entering a `with` block."""
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Shut down the loopback HTTP server cleanly on exit."""
        self.close()
