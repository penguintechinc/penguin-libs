"""Offline loopback tests for penguin_pytest.mocks.http_server."""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request

import pytest

from penguin_pytest.mocks import RecordedRequest, ScriptedHttpServer, ScriptedResponse


def _http_request(
    url: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Send one loopback HTTP request using stdlib urllib."""
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), resp_headers, resp.read()
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in exc.headers.items()}
        return int(exc.code), resp_headers, exc.read()


def test_static_responses_and_default_404() -> None:
    """Serve JSON, text, raw bytes, None, and fallback 404 responses cleanly."""
    with ScriptedHttpServer() as server:
        assert server.host == "127.0.0.1"
        assert server.base_url == f"http://127.0.0.1:{server.port}"
        assert server.url("/") == f"{server.base_url}/"
        assert server.url("healthz") == f"{server.base_url}/healthz"

        server.enqueue("GET", "/json", ScriptedResponse.json({"ok": True}, headers={"X-Test": "1"}))
        server.enqueue("GET", "/text", ScriptedResponse.text("hello world", status=201))
        server.enqueue(
            "GET",
            "/raw",
            ScriptedResponse.raw(b"\x01\x02\x03", content_type="application/x-bin"),
        )
        server.enqueue("GET", "/dict", ScriptedResponse(body={"auto": "json"}))
        server.enqueue("GET", "/plain", ScriptedResponse(body="auto text"))
        server.enqueue("GET", "/bin", ScriptedResponse(body=b"raw"))
        server.enqueue("DELETE", "/empty", ScriptedResponse(status=204))

        st, hdrs, raw = _http_request(server.url("/json?a=1&b=two"))
        assert st == 200
        assert hdrs["x-test"] == "1"
        assert "application/json" in hdrs["content-type"]
        assert json.loads(raw) == {"ok": True}

        st, hdrs, raw = _http_request(server.url("/text/"))
        assert st == 201
        assert raw == b"hello world"
        assert "text/plain" in hdrs["content-type"]

        st, hdrs, raw = _http_request(server.url("/raw"))
        assert st == 200
        assert hdrs["content-type"] == "application/x-bin"
        assert raw == b"\x01\x02\x03"

        assert json.loads(_http_request(server.url("/dict"))[2]) == {"auto": "json"}
        assert _http_request(server.url("/plain"))[2] == b"auto text"
        assert _http_request(server.url("/bin"))[2] == b"raw"
        assert _http_request(server.url("/empty"), method="DELETE")[0] == 204

        st, _, raw = _http_request(server.url("/missing"))
        assert st == 404
        assert "no mock route" in json.loads(raw)["error"]

        json_reqs = server.requests_for("GET", "/json")
        assert len(json_reqs) == 1
        assert json_reqs[0].query == {"a": ["1"], "b": ["two"]}
        assert json_reqs[0].header("host") is not None
        assert json_reqs[0].header("nonexistent", "fallback") == "fallback"
        assert len(server.requests) == 8

        server.assert_called("GET", "/json", min_count=1)
        server.assert_not_called("POST", "/json")


def test_sequential_queue_fallback_to_handler_and_verbs() -> None:
    """Drain queued retry responses first, then delegate to dynamic handler."""
    with ScriptedHttpServer() as server:
        server.enqueue(
            "POST",
            "/items",
            [
                ScriptedResponse.json({"error": "retry"}, status=503),
                ScriptedResponse.json({"error": "slow"}, status=429),
            ],
        )

        def echo_handler(req: RecordedRequest) -> ScriptedResponse:
            return ScriptedResponse.json({"method": req.method, "payload": req.json()})

        server.register_handler("POST", "/items", echo_handler)
        server.register_handler("PUT", "/items", echo_handler)
        server.register_handler("PATCH", "/items", echo_handler)
        server.register_handler("OPTIONS", "/items", lambda _: ScriptedResponse(status=204))
        server.register_handler("HEAD", "/items", lambda _: ScriptedResponse.text("ignored"))
        server.register_handler("*", "/any", lambda req: ScriptedResponse.text(req.method))

        body = json.dumps({"id": "123"}).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        assert (
            _http_request(server.url("/items"), method="POST", body=body, headers=headers)[0] == 503
        )
        assert (
            _http_request(server.url("/items"), method="POST", body=body, headers=headers)[0] == 429
        )
        st, _, raw = _http_request(server.url("/items"), method="POST", body=body, headers=headers)
        assert st == 200
        assert json.loads(raw) == {"method": "POST", "payload": {"id": "123"}}

        assert (
            _http_request(server.url("/items"), method="PUT", body=body, headers=headers)[0] == 200
        )
        assert (
            _http_request(server.url("/items"), method="PATCH", body=body, headers=headers)[0]
            == 200
        )
        assert _http_request(server.url("/items"), method="OPTIONS")[0] == 204
        st, hdrs, raw = _http_request(server.url("/items"), method="HEAD")
        assert st == 200
        assert hdrs["content-length"] == "7"
        assert raw == b""
        assert _http_request(server.url("/any"), method="GET")[2] == b"GET"

        recorded = server.assert_called("POST", "/items", min_count=3)
        assert recorded[2].text() == '{"id": "123"}'
        assert recorded[2].json() == {"id": "123"}

        server.reset()
        assert server.requests == []
        # Dynamic handlers stay registered by default unless clear_handlers=True.
        assert (
            _http_request(server.url("/items"), method="POST", body=body, headers=headers)[0] == 200
        )
        server.reset(clear_handlers=True)
        assert (
            _http_request(server.url("/items"), method="POST", body=body, headers=headers)[0] == 404
        )


def test_latency_drop_connection_chunked_and_body_draining() -> None:
    """Verify latency injection, dropped connections, chunked input, and body drain."""
    with ScriptedHttpServer(max_body_bytes=64) as server:
        server.enqueue("GET", "/slow", ScriptedResponse.text("late", delay_seconds=0.05))
        t0 = time.monotonic()
        st, _, raw = _http_request(server.url("/slow"))
        elapsed = time.monotonic() - t0
        assert st == 200
        assert raw == b"late"
        assert elapsed >= 0.04

        server.enqueue("GET", "/drop", ScriptedResponse(drop_connection=True))
        with pytest.raises(
            (urllib.error.URLError, http.client.RemoteDisconnected, ConnectionError)
        ):
            _http_request(server.url("/drop"))

        # Drain a valid body even on an unmatched 404 route so no TCP RST occurs.
        st, _, _ = _http_request(
            server.url("/unknown"),
            method="POST",
            body=b"x" * 32,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert st == 404

        # Reject oversized Content-Length cleanly with 413.
        conn = http.client.HTTPConnection(server.host, server.port, timeout=5)
        conn.putrequest("POST", "/big")
        conn.putheader("Content-Length", "1024")
        conn.endheaders()
        resp = conn.getresponse()
        assert resp.status == 413
        resp.read()
        conn.close()

        # Reject invalid Content-Length cleanly with 400.
        conn = http.client.HTTPConnection(server.host, server.port, timeout=5)
        conn.putrequest("POST", "/badlen")
        conn.putheader("Content-Length", "nope")
        conn.endheaders()
        resp = conn.getresponse()
        assert resp.status == 400
        resp.read()
        conn.close()

        # Reject negative Content-Length cleanly with 400.
        conn = http.client.HTTPConnection(server.host, server.port, timeout=5)
        conn.putrequest("POST", "/neglen")
        conn.putheader("Content-Length", "-1")
        conn.endheaders()
        resp = conn.getresponse()
        assert resp.status == 400
        resp.read()
        conn.close()

        # Accept valid chunked Transfer-Encoding request body.
        server.register_handler("POST", "/chunked", lambda r: ScriptedResponse.text(r.text()))
        conn = http.client.HTTPConnection(server.host, server.port, timeout=5)
        conn.putrequest("POST", "/chunked")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        conn.send(b"5\r\nhello\r\n1\r\n!\r\n0\r\n\r\n")
        resp = conn.getresponse()
        assert resp.status == 200
        assert resp.read() == b"hello!"
        conn.close()

        # Reject malformed chunked body cleanly with 413.
        conn = http.client.HTTPConnection(server.host, server.port, timeout=5)
        conn.putrequest("POST", "/chunked")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        conn.send(b"zz\r\n")
        resp = conn.getresponse()
        assert resp.status == 413
        resp.read()
        conn.close()

        # Reject oversized chunked body cleanly with 413.
        conn = http.client.HTTPConnection(server.host, server.port, timeout=5)
        conn.putrequest("POST", "/chunked")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        conn.send(b"80\r\n" + b"a" * 128 + b"\r\n0\r\n\r\n")
        resp = conn.getresponse()
        assert resp.status == 413
        resp.read()
        conn.close()


def test_validation_and_assertion_errors() -> None:
    """Fail loudly on invalid config, empty queues, stopped port, and failed assertions."""
    stopped = ScriptedHttpServer()
    with pytest.raises(RuntimeError, match="not started"):
        _ = stopped.port

    with pytest.raises(ValueError, match="default_status"):
        ScriptedHttpServer(default_status=999)
    with pytest.raises(ValueError, match="max_body_bytes"):
        ScriptedHttpServer(max_body_bytes=0)
    with pytest.raises(ValueError, match="HTTP status"):
        ScriptedResponse(status=True)
    with pytest.raises(ValueError, match="delay_seconds"):
        ScriptedResponse(delay_seconds=-0.1)

    with ScriptedHttpServer() as server:
        # Calling start() twice is a safe no-op.
        assert server.start() is server
        with pytest.raises(ValueError, match="empty"):
            server.enqueue("GET", "/x", [])
        with pytest.raises(ValueError, match="HTTP method"):
            server.enqueue("   ", "/x", ScriptedResponse())
        with pytest.raises(ValueError, match="min_count"):
            server.assert_called("GET", "/x", min_count=0)
        with pytest.raises(AssertionError, match="at least 1"):
            server.assert_called("GET", "/x")
        server.enqueue("GET", "no-leading-slash", ScriptedResponse.text("ok"))
        assert _http_request(server.url("/no-leading-slash"))[2] == b"ok"
        with pytest.raises(AssertionError, match="not to be called"):
            server.assert_not_called("GET", "/no-leading-slash")
