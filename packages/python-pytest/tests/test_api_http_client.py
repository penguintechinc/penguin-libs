"""Offline tests for HttpClient and HttpResponse using a loopback HTTP server."""

from __future__ import annotations

import json
import threading
import urllib.error
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import patch

import pytest

from penguin_pytest.api import (
    DEFAULT_INTERNAL_LB_HOST,
    HttpClient,
    HttpResponse,
)
from penguin_pytest.core import AuthConfig, ServiceConfig


class _RecorderState:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        self.sequence: list[int] = []
        self.lock = threading.Lock()


def _make_handler(state: _RecorderState) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length else b""
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            with state.lock:
                state.requests.append((self.command, self.path, hdrs, raw_body))
                status = state.sequence.pop(0) if state.sequence else 200
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/echo")
                self.end_headers()
                return
            if self.path == "/bad-redirect":
                self.send_response(302)
                self.send_header("Location", "file:///etc/passwd")
                self.end_headers()
                return
            payload = json.dumps(
                {
                    "method": self.command,
                    "path": self.path,
                    "host": hdrs.get("host", ""),
                    "has_cf_id": "cf-access-client-id" in hdrs,
                    "has_cf_secret": "cf-access-client-secret" in hdrs,
                    "content_type": hdrs.get("content-type", ""),
                }
            ).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            self._handle()

        def do_POST(self) -> None:
            self._handle()

        def do_PUT(self) -> None:
            self._handle()

        def do_PATCH(self) -> None:
            self._handle()

        def do_DELETE(self) -> None:
            self._handle()

    return _Handler


@pytest.fixture
def loopback_server() -> Generator[tuple[str, _RecorderState]]:
    state = _RecorderState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_http_response_helpers_and_redacted_repr() -> None:
    resp = HttpResponse(
        method="GET",
        url="https://example.test/api",
        status_code=200,
        headers={"X-Custom": "ok", "Authorization": "Bearer secret-value-123"},
        body=b'{"ok": true}',
        duration_ms=12.5,
        attempts=2,
    )
    assert resp.ok is True
    assert resp.header("x-custom") == "ok"
    assert resp.header("missing", "fallback") == "fallback"
    assert resp.text == '{"ok": true}'
    assert resp.json() == {"ok": True}
    assert resp.assert_status(200) is resp
    assert "secret-value-123" not in repr(resp)
    assert "ok" not in repr(resp)


def test_host_header_and_cf_access_env_only(loopback_server: tuple[str, _RecorderState]) -> None:
    base_url, state = loopback_server
    cf_id_val = "cf-id-value-987"
    cf_secret_val = "cf-secret-value-654"
    env = {
        "CF_ACCESS_CLIENT_ID": cf_id_val,
        "CF_ACCESS_CLIENT_SECRET": cf_secret_val,
    }
    client = HttpClient(
        base_url,
        host_header=DEFAULT_INTERNAL_LB_HOST,
        auth_config=AuthConfig(),
        environ=env,
        default_headers={"X-Trace": "t1"},
    )
    assert client.base_url == base_url
    assert client.host_header == DEFAULT_INTERNAL_LB_HOST
    assert client.verify_tls is True
    assert client.cf_access_configured is True
    assert cf_id_val not in repr(client)
    assert cf_secret_val not in repr(client)

    resp = client.get("/api/v1/items?a=1", params={"b": "2"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["host"] == DEFAULT_INTERNAL_LB_HOST
    assert body["has_cf_id"] is True
    assert body["has_cf_secret"] is True
    assert state.requests[-1][1] == "/api/v1/items?a=1&b=2"
    assert state.requests[-1][2]["cf-access-client-id"] == cf_id_val
    assert state.requests[-1][2]["x-trace"] == "t1"


def test_from_service_and_verb_helpers(loopback_server: tuple[str, _RecorderState]) -> None:
    base_url, state = loopback_server
    svc = ServiceConfig(name="api", base_url=base_url, timeout_seconds=5.0, verify_tls=True)
    client = HttpClient.from_service(svc, environ={})
    assert client.post("echo", json_body={"x": 1}).json()["content_type"] == "application/json"
    assert client.put("/echo", body=b"raw").json()["method"] == "PUT"
    assert client.patch("/echo", json_body={"y": 2}).json()["method"] == "PATCH"
    assert client.delete("/echo").json()["method"] == "DELETE"
    assert len(state.requests) == 4


def test_retry_backoff_and_no_retry_on_auth(loopback_server: tuple[str, _RecorderState]) -> None:
    base_url, state = loopback_server
    sleeps: list[float] = []
    client = HttpClient(
        base_url,
        environ={},
        max_retries=2,
        backoff_base_seconds=0.1,
        sleep_fn=sleeps.append,
    )
    state.sequence.extend([503, 502, 200])
    ok_resp = client.get("/flaky")
    assert ok_resp.status_code == 200
    assert ok_resp.attempts == 3
    assert sleeps == pytest.approx([0.1, 0.2])

    sleeps.clear()
    for code in (401, 403):
        state.sequence.clear()
        state.sequence.append(code)
        resp = client.get("/protected")
        assert resp.status_code == code
        assert resp.attempts == 1
    assert sleeps == []


def test_retry_on_transport_error_then_raise(loopback_server: tuple[str, _RecorderState]) -> None:
    base_url, _ = loopback_server
    sleeps: list[float] = []
    client = HttpClient(
        base_url,
        environ={},
        max_retries=1,
        backoff_base_seconds=0.05,
        sleep_fn=sleeps.append,
    )
    with (
        patch.object(
            client,
            "_send_urllib",
            side_effect=urllib.error.URLError("boom"),
        ),
        pytest.raises(urllib.error.URLError),
    ):
        client.get("/down")
    assert sleeps == [0.05]


def test_redirects_disabled_and_safe_redirect(loopback_server: tuple[str, _RecorderState]) -> None:
    base_url, _ = loopback_server
    no_follow = HttpClient(base_url, environ={}, follow_redirects=False)
    assert no_follow.get("/redirect").status_code == 302

    follow = HttpClient(base_url, environ={}, follow_redirects=True)
    resp = follow.get("/redirect")
    assert resp.status_code == 200
    assert resp.json()["path"] == "/echo"

    with pytest.raises(ValueError, match="http or https"):
        follow.get("/bad-redirect")


def test_httpx_transport_and_missing_optional_dep(
    loopback_server: tuple[str, _RecorderState],
) -> None:
    base_url, _ = loopback_server
    client = HttpClient(base_url, environ={}, transport="httpx")
    resp = client.get("/echo")
    assert resp.status_code == 200
    assert resp.json()["path"] == "/echo"

    with (
        patch(
            "penguin_pytest.api.http_client.importlib.import_module",
            side_effect=ModuleNotFoundError("httpx"),
        ),
        pytest.raises(RuntimeError, match="httpx"),
    ):
        client.get("/echo")


def test_validation_rejects_unsafe_inputs(loopback_server: tuple[str, _RecorderState]) -> None:
    base_url, _ = loopback_server
    with pytest.raises(ValueError, match="http or https"):
        HttpClient("file:///etc/passwd", environ={})
    with pytest.raises(ValueError, match="positive"):
        HttpClient(base_url, timeout_seconds=0, environ={})
    with pytest.raises(ValueError, match="non-negative"):
        HttpClient(base_url, max_retries=-1, environ={})
    with pytest.raises(ValueError, match="non-negative"):
        HttpClient(base_url, backoff_base_seconds=-1, environ={})
    with pytest.raises(ValueError, match="transport"):
        HttpClient(base_url, transport="ftp", environ={})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="401"):
        HttpClient(base_url, retry_statuses=(401, 503), environ={})
    with pytest.raises(ValueError, match="environment variables"):
        HttpClient(base_url, default_headers={"CF-Access-Client-Id": "literal"}, environ={})
    with pytest.raises(ValueError, match="together"):
        HttpClient(base_url, environ={"CF_ACCESS_CLIENT_ID": "only-id"})

    client = HttpClient(base_url, environ={})
    with pytest.raises(ValueError, match="environment variables"):
        client.get("/x", headers={"CF-Access-Client-Secret": "literal"})
    with pytest.raises(ValueError, match="at most one"):
        client.post("/x", body=b"a", json_body={"b": 1})
    with pytest.raises(ValueError, match="positive"):
        client.get("/x", timeout_seconds=0)
    with pytest.raises(ValueError, match="http or https"):
        client.get("ftp://example.com/file")


def test_ssl_context_builder_branches() -> None:
    from penguin_pytest.api.http_client import _build_ssl_context

    strict = _build_ssl_context(True, None)
    assert strict.verify_mode != 0
    insecure = _build_ssl_context(False, None)
    assert insecure.check_hostname is False
    assert insecure.verify_mode == 0
