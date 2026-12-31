"""Offline loopback tests for penguin_pytest.mocks.tcp_server."""

from __future__ import annotations

import socket
import time

import pytest

from penguin_pytest.mocks import ScriptedTcpServer


def test_tcp_queued_replies_handler_delay_and_disconnect() -> None:
    """Verify raw TCP replies, dynamic handlers, delay injection, and disconnects."""
    with ScriptedTcpServer(recv_timeout=0.1) as server:
        assert server.host == "127.0.0.1"
        assert server.address == f"127.0.0.1:{server.port}"

        server.enqueue_reply(b"PONG-1\n")
        server.enqueue_reply(b"PONG-2\n")
        server.set_handler(lambda data, _peer: b"ECHO:" + data)

        with socket.create_connection((server.host, server.port), timeout=5) as sock:
            sock.sendall(b"PING-1\n")
            assert sock.recv(1024) == b"PONG-1\n"
            sock.sendall(b"PING-2\n")
            assert sock.recv(1024) == b"PONG-2\n"
            server.set_delay(0.05)
            t0 = time.monotonic()
            sock.sendall(b"HELLO")
            assert sock.recv(1024) == b"ECHO:HELLO"
            assert time.monotonic() - t0 >= 0.04

        exchanges = server.exchanges
        assert len(exchanges) == 3
        assert exchanges[0].received == b"PING-1\n"
        assert exchanges[0].sent == b"PONG-1\n"
        assert exchanges[0].disconnected is False

        # Disconnect fault closes cleanly without replying.
        server.inject_disconnect(True)
        with socket.create_connection((server.host, server.port), timeout=5) as sock:
            assert sock.recv(1024) == b""
        assert any(ex.disconnected for ex in server.exchanges)

        # Reset clears exchanges, queue, disconnect, and delay while keeping handler.
        server.reset()
        assert server.exchanges == []
        with socket.create_connection((server.host, server.port), timeout=5) as sock:
            sock.sendall(b"AGAIN")
            assert sock.recv(1024) == b"ECHO:AGAIN"

        # When handler is cleared, server records received bytes and closes cleanly.
        server.reset(clear_handler=True)
        with socket.create_connection((server.host, server.port), timeout=5) as sock:
            sock.sendall(b"NO-REPLY")
            assert sock.recv(1024) == b""
        assert len(server.exchanges) == 1
        assert server.exchanges[0].received == b"NO-REPLY"
        assert server.exchanges[0].sent == b""


def test_tcp_validation_and_stopped_guards() -> None:
    """Reject invalid config, non-bytes replies, negative/NaN delays, and stopped port."""
    stopped = ScriptedTcpServer()
    with pytest.raises(RuntimeError, match="not started"):
        _ = stopped.port

    with pytest.raises(ValueError, match="recv_size"):
        ScriptedTcpServer(recv_size=0)
    with pytest.raises(ValueError, match="recv_timeout"):
        ScriptedTcpServer(recv_timeout=float("nan"))

    with ScriptedTcpServer(recv_timeout=0.1) as server:
        assert server.start() is server
        with pytest.raises(TypeError, match="bytes-like"):
            server.enqueue_reply("not-bytes")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="finite and >= 0"):
            server.set_delay(-1.0)
        with pytest.raises(ValueError, match="finite and >= 0"):
            server.set_delay(float("inf"))
        with pytest.raises(ValueError, match="finite and >= 0"):
            server.set_delay(True)

        # Exercise _TcpServerState.replace for both in-place updates and fallback appends.
        from penguin_pytest.mocks.tcp_server import TcpExchange

        old_ex = TcpExchange(
            peer=("127.0.0.1", 1),
            received=b"a",
            sent=b"b",
            disconnected=False,
            timestamp=1.0,
        )
        new_ex = TcpExchange(
            peer=("127.0.0.1", 1),
            received=b"a",
            sent=b"",
            disconnected=True,
            timestamp=1.0,
        )
        server._state.record(old_ex)
        server._state.replace(old_ex, new_ex)
        assert server.exchanges == [new_ex]

        server.reset()
        server._state.replace(old_ex, new_ex)
        assert server.exchanges == [new_ex]
