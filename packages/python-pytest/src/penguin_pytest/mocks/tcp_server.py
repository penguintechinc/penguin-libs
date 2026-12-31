"""Loopback scripted raw TCP server for proxy, IPC, and client fault tests.

Binds strictly to 127.0.0.1:0 via stdlib `socketserver`, records every byte
exchange, and supports FIFO queued replies, dynamic handlers, response latency
delays, and abrupt disconnect fault injection.
"""

from __future__ import annotations

import contextlib
import math
import socket
import socketserver
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

_LOOPBACK_HOST = "127.0.0.1"


@dataclass(frozen=True)
class TcpExchange:
    """Immutable record of one raw TCP request/reply turn on ScriptedTcpServer.

    Records client address tuple, raw bytes received, raw bytes sent, and
    whether the server injected an abrupt disconnect.
    """

    peer: tuple[str, int]
    received: bytes
    sent: bytes
    disconnected: bool
    timestamp: float


TcpHandler = Callable[[bytes, tuple[str, int]], bytes | None]


class _TcpServerState:
    """Thread-safe FIFO reply queue, dynamic handler, fault toggles, and log."""

    def __init__(self, *, recv_size: int, recv_timeout: float) -> None:
        """Initialize empty TCP mock state and default non-faulting controls."""
        self.recv_size = recv_size
        self.recv_timeout = recv_timeout
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self._exchanges: list[TcpExchange] = []
        self._replies: deque[bytes] = deque()
        self._handler: TcpHandler | None = None
        self._disconnect = False
        self._delay_seconds = 0.0

    def enqueue_reply(self, data: bytes) -> None:
        """Append raw bytes to the FIFO reply queue."""
        with self._lock:
            self._replies.append(data)

    def set_handler(self, fn: TcpHandler | None) -> None:
        """Install or clear the dynamic TCP exchange handler."""
        with self._lock:
            self._handler = fn

    def inject_disconnect(self, enabled: bool) -> None:
        """Enable or disable abrupt connection drop before replying."""
        with self._lock:
            self._disconnect = bool(enabled)

    def set_delay(self, seconds: float) -> None:
        """Configure latency delay applied before writing each reply."""
        with self._lock:
            self._delay_seconds = seconds

    def snapshot_controls(self) -> tuple[bool, float]:
        """Read disconnect and delay controls atomically."""
        with self._lock:
            return self._disconnect, self._delay_seconds

    def resolve_reply(self, received: bytes, peer: tuple[str, int]) -> bytes | None:
        """Select the next queued reply bytes or invoke the registered handler."""
        with self._lock:
            if self._replies:
                return self._replies.popleft()
            handler = self._handler
        if handler is None:
            return None
        return handler(received, peer)

    def record(self, exchange: TcpExchange) -> None:
        """Append one completed or disconnected TCP exchange record."""
        with self._lock:
            self._exchanges.append(exchange)

    def replace(self, old: TcpExchange, new: TcpExchange) -> None:
        """Replace a previously recorded exchange (or append if cleared by reset)."""
        with self._lock:
            for idx in range(len(self._exchanges) - 1, -1, -1):
                if self._exchanges[idx] is old:
                    self._exchanges[idx] = new
                    return
            self._exchanges.append(new)

    def snapshot_exchanges(self) -> list[TcpExchange]:
        """Return a copied list of recorded TCP exchanges in order."""
        with self._lock:
            return list(self._exchanges)

    def reset(self, *, clear_handler: bool) -> None:
        """Clear exchanges, queued replies, and fault toggles."""
        with self._lock:
            self._exchanges.clear()
            self._replies.clear()
            self._disconnect = False
            self._delay_seconds = 0.0
            if clear_handler:
                self._handler = None


class _LoopbackTcpServer(socketserver.ThreadingTCPServer):
    """ThreadingTCPServer bound strictly to 127.0.0.1:0 with shared state."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, state: _TcpServerState) -> None:
        """Bind an ephemeral loopback TCP socket and attach mock state."""
        self.state = state
        super().__init__((_LOOPBACK_HOST, 0), _ScriptedTcpHandler)


class _ScriptedTcpHandler(socketserver.BaseRequestHandler):
    """Per-connection TCP handler recording exchanges and applying faults."""

    server: _LoopbackTcpServer

    def handle(self) -> None:
        """Serve raw TCP turns until client EOF, handler stop, or disconnect fault."""
        conn = self.request
        state = self.server.state
        peer = (str(self.client_address[0]), int(self.client_address[1]))
        conn.settimeout(state.recv_timeout)
        while not state.stop_event.is_set():
            disconnect, _ = state.snapshot_controls()
            if disconnect:
                state.record(
                    TcpExchange(
                        peer=peer,
                        received=b"",
                        sent=b"",
                        disconnected=True,
                        timestamp=time.time(),
                    )
                )
                with contextlib.suppress(OSError):
                    conn.shutdown(socket.SHUT_RDWR)
                return
            try:
                data = conn.recv(state.recv_size)
            except TimeoutError:
                continue
            except OSError:
                return
            if not data:
                return
            disconnect, delay = state.snapshot_controls()
            if disconnect:
                state.record(
                    TcpExchange(
                        peer=peer,
                        received=data,
                        sent=b"",
                        disconnected=True,
                        timestamp=time.time(),
                    )
                )
                with contextlib.suppress(OSError):
                    conn.shutdown(socket.SHUT_RDWR)
                return
            if delay > 0:
                time.sleep(delay)
            reply = state.resolve_reply(data, peer)
            if reply:
                exchange = TcpExchange(
                    peer=peer,
                    received=data,
                    sent=reply,
                    disconnected=False,
                    timestamp=time.time(),
                )
                state.record(exchange)
                try:
                    conn.sendall(reply)
                except OSError:
                    state.replace(
                        exchange,
                        TcpExchange(
                            peer=peer,
                            received=data,
                            sent=b"",
                            disconnected=True,
                            timestamp=exchange.timestamp,
                        ),
                    )
                    return
            else:
                state.record(
                    TcpExchange(
                        peer=peer,
                        received=data,
                        sent=b"",
                        disconnected=False,
                        timestamp=time.time(),
                    )
                )
            if reply is None:
                return


class ScriptedTcpServer:
    """Context-managed loopback TCP server for non-HTTP protocol/client testing.

    Captures raw byte exchanges per turn and supports scripted FIFO replies,
    callable handlers, latency injection, and abrupt connection disconnects.
    """

    def __init__(self, *, recv_size: int = 65_536, recv_timeout: float = 0.25) -> None:
        """Configure buffer and polling timeout without binding until start/enter."""
        if isinstance(recv_size, bool) or recv_size <= 0:
            raise ValueError(f"recv_size must be positive, got {recv_size!r}")
        if isinstance(recv_timeout, bool) or recv_timeout <= 0 or math.isnan(recv_timeout):
            raise ValueError(f"recv_timeout must be positive, got {recv_timeout!r}")
        self._state = _TcpServerState(recv_size=recv_size, recv_timeout=recv_timeout)
        self._server: _LoopbackTcpServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def host(self) -> str:
        """Return the loopback IP address bound by this server."""
        return _LOOPBACK_HOST

    @property
    def port(self) -> int:
        """Return the ephemeral bound port, raising RuntimeError if stopped."""
        if self._server is None:
            raise RuntimeError("ScriptedTcpServer is not started")
        return int(self._server.server_address[1])

    @property
    def address(self) -> str:
        """Return `127.0.0.1:<port>` suitable for TCP client dialers."""
        return f"{self.host}:{self.port}"

    @property
    def exchanges(self) -> list[TcpExchange]:
        """Return a copied list of recorded TCP exchanges in arrival order."""
        return self._state.snapshot_exchanges()

    def enqueue_reply(self, data: bytes) -> None:
        """Queue raw bytes to return on the next received client message."""
        if not isinstance(data, bytes | bytearray | memoryview):
            raise TypeError(f"reply data must be bytes-like, got {type(data).__name__}")
        self._state.enqueue_reply(bytes(data))

    def set_handler(self, fn: TcpHandler | None) -> None:
        """Install or clear a dynamic handler `(received_bytes, peer) -> bytes | None`."""
        self._state.set_handler(fn)

    def inject_disconnect(self, enabled: bool) -> None:
        """Toggle immediate connection drop fault injection for new/active loops."""
        self._state.inject_disconnect(enabled)

    def set_delay(self, seconds: float) -> None:
        """Set reply latency delay in seconds (must be finite and >= 0)."""
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, int | float)
            or math.isnan(seconds)
            or math.isinf(seconds)
            or seconds < 0
        ):
            raise ValueError(f"delay seconds must be finite and >= 0, got {seconds!r}")
        self._state.set_delay(float(seconds))

    def reset(self, *, clear_handler: bool = False) -> None:
        """Clear exchanges, queued replies, and fault toggles."""
        self._state.reset(clear_handler=clear_handler)

    def start(self) -> ScriptedTcpServer:
        """Bind 127.0.0.1:0 and launch the background TCP serving thread."""
        if self._server is not None:
            return self
        self._state.stop_event.clear()
        server = _LoopbackTcpServer(self._state)
        thread = threading.Thread(target=server.serve_forever, daemon=True, name="ptf-mock-tcp")
        thread.start()
        self._server = server
        self._thread = thread
        return self

    def close(self) -> None:
        """Signal handler loops to stop and close the listening TCP socket."""
        self._state.stop_event.set()
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5.0)

    def __enter__(self) -> ScriptedTcpServer:
        """Start the loopback TCP server on entering a `with` block."""
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Shut down the loopback TCP server cleanly on exiting a `with` block."""
        self.close()
