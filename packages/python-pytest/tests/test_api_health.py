"""Offline tests for HealthProbeSuite against a loopback HTTP server."""

from __future__ import annotations

import json
import threading
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import patch

import pytest

from penguin_pytest.api import HealthProbeSuite, HttpClient
from penguin_pytest.core import CheckStatus, ServiceConfig


class _HealthState:
    def __init__(self) -> None:
        self.ready_after = 0
        self.liveness_calls = 0
        self.include_headers = True
        self.include_hsts = True
        self.health_body: bytes = json.dumps({"status": "ok"}).encode("utf-8")
        self.health_status = 200


def _make_handler(state: _HealthState) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/healthz":
                state.liveness_calls += 1
                code = 200 if state.liveness_calls >= state.ready_after else 503
                body = b'{"status":"live"}'
            elif self.path == "/readyz":
                code = 200
                body = b'{"status":"ready"}'
            elif self.path == "/extra":
                code = 200
                body = b'{"status":"ok"}'
            elif self.path == "/api/v1/health":
                code = state.health_status
                body = state.health_body
            elif self.path == "/csp-only":
                code = 200
                body = b"{}"
            else:
                code = 404
                body = b"{}"
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            if state.include_headers and self.path != "/csp-only":
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                if state.include_hsts:
                    self.send_header("Strict-Transport-Security", "max-age=31536000")
            elif self.path == "/csp-only":
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return _Handler


@pytest.fixture
def health_server() -> Generator[tuple[str, _HealthState]]:
    state = _HealthState()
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


def test_health_suite_full_run_and_from_service(health_server: tuple[str, _HealthState]) -> None:
    base_url, state = health_server
    state.ready_after = 2
    svc = ServiceConfig(name="demo", base_url=base_url)
    suite = HealthProbeSuite.from_service(
        svc,
        require_hsts=True,
        extra_paths=("/extra",),
        required_json_keys=("status",),
    )
    report = suite.run()
    assert report.passed is True
    assert report.total_items_checked >= 8
    assert suite.check_security_headers("/csp-only").passed is False

    no_hsts = HealthProbeSuite(HttpClient(base_url, environ={}), require_hsts=False)
    assert no_hsts.check_security_headers("/csp-only").passed is True


def test_health_endpoint_failure_modes(health_server: tuple[str, _HealthState]) -> None:
    base_url, state = health_server
    client = HttpClient(base_url, environ={}, max_retries=0)
    suite = HealthProbeSuite(client, required_json_keys=("status",))

    assert suite.check_endpoint("/missing").status is CheckStatus.FAIL

    state.health_body = b"not-json"
    assert "invalid JSON" in suite.check_endpoint("/api/v1/health", validate_json=True).message

    state.health_body = b'["list"]'
    assert "object" in suite.check_endpoint("/api/v1/health").message

    state.health_body = b'{"other": 1}'
    assert "missing JSON keys" in suite.check_endpoint("/api/v1/health").message

    state.include_headers = False
    sec = HealthProbeSuite(client, require_hsts=True).check_security_headers()
    assert sec.status is CheckStatus.FAIL
    assert sec.items_checked == 3


def test_latency_startup_and_error_branches(health_server: tuple[str, _HealthState]) -> None:
    base_url, state = health_server
    client = HttpClient(base_url, environ={}, max_retries=0)
    suite = HealthProbeSuite(client, latency_budget_ms=5000.0)

    state.health_status = 500
    assert suite.check_latency_budget().status is CheckStatus.FAIL

    state.health_status = 200
    assert suite.check_latency_budget(budget_ms=0.0001).status is CheckStatus.FAIL

    clock = {"t": 0.0}

    def fake_clock() -> float:
        clock["t"] += 1.0
        return clock["t"]

    state.ready_after = 99
    timeout_res = suite.check_startup_probe(
        timeout_seconds=1.5,
        poll_interval_seconds=0.0,
        sleep_fn=lambda _s: None,
        clock_fn=fake_clock,
    )
    assert timeout_res.status is CheckStatus.FAIL
    assert timeout_res.items_checked >= 1

    with patch.object(client, "get", side_effect=OSError("offline")):
        assert suite.check_endpoint("/api/v1/health").status is CheckStatus.ERROR
        assert suite.check_security_headers().status is CheckStatus.ERROR
        assert suite.check_latency_budget().status is CheckStatus.ERROR
        assert (
            suite.check_startup_probe(
                timeout_seconds=0.05,
                poll_interval_seconds=0.0,
                sleep_fn=lambda _s: None,
            ).status
            is CheckStatus.FAIL
        )

    with pytest.raises(ValueError, match="positive"):
        HealthProbeSuite(client, latency_budget_ms=0)
    with pytest.raises(ValueError, match="positive"):
        suite.check_latency_budget(budget_ms=-1)
    with pytest.raises(ValueError, match="positive"):
        suite.check_startup_probe(timeout_seconds=0)
    with pytest.raises(ValueError, match="non-negative"):
        suite.check_startup_probe(poll_interval_seconds=-1)
