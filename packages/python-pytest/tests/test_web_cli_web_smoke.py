"""Offline tests for `penguin_pytest.web_cli.web_smoke`."""

from __future__ import annotations

import tempfile
import threading
import types
from collections.abc import Callable, Iterator, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from penguin_pytest.web_cli import (
    PLAYWRIGHT_INSTALL_HINT,
    HttpResponse,
    HttpWebSmokeSuite,
    PlaywrightSmokeSuite,
    fetch_http_url,
    load_playwright_sync_api,
    playwright_artifact_dir,
    validate_http_url,
)


class _SmokeHandler(BaseHTTPRequestHandler):
    """Minimal loopback HTTP handler serving smoke fixture routes."""

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress noisy test stderr HTTP access logs."""

    def do_GET(self) -> None:
        """Return deterministic HTML, redirects, 401, and header fixtures."""
        if self.path == "/":
            body = (
                b"<!doctype html><html><head><title>Home</title></head><body>"
                b'<div data-testid="app-shell">Hello</div>'
                b'<div data-testid="gdpr-banner">Cookies</div>'
                b"</body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/protected-401":
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b"unauthorized")
        elif self.path == "/protected-redirect":
            self.send_response(302)
            self.send_header("Location", "/login")
            self.end_headers()
        elif self.path == "/login":
            body = b'<html><body><form><input type="password" name="pw"></form></body></html>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/bad-redirect":
            self.send_response(302)
            self.send_header("Location", "file:///etc/passwd")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"missing")


@pytest.fixture
def loopback_url() -> Iterator[str]:
    """Start an ephemeral loopback HTTP server on 127.0.0.1:0."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SmokeHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_validate_http_url_and_fetch(loopback_url: str) -> None:
    """URL validation blocks non-http schemes and redirect downgrade attempts."""
    assert validate_http_url("https://example.com/a") == "https://example.com/a"
    for bad in ("file:///etc/passwd", "javascript:alert(1)", "http://", "/relative"):
        with pytest.raises(ValueError, match="http/https"):
            validate_http_url(bad)

    ok_resp = fetch_http_url(f"{loopback_url}/")
    assert ok_resp.status_code == 200
    assert ok_resp.headers["x-content-type-options"] == "nosniff"

    not_found = fetch_http_url(f"{loopback_url}/does-not-exist")
    assert not_found.status_code == 404

    redir_nofollow = fetch_http_url(f"{loopback_url}/protected-redirect", follow_redirects=False)
    assert redir_nofollow.status_code == 302
    assert redir_nofollow.headers["location"] == "/login"

    redir_follow = fetch_http_url(f"{loopback_url}/protected-redirect", follow_redirects=True)
    assert redir_follow.status_code == 200
    assert redir_follow.final_url.endswith("/login")

    with pytest.raises(ValueError, match="http/https"):
        fetch_http_url(f"{loopback_url}/bad-redirect", follow_redirects=True)


def test_http_web_smoke_suite_loopback(loopback_url: str) -> None:
    """HttpWebSmokeSuite verifies live loopback routes, auth, headers, GDPR, and test IDs."""
    with pytest.raises(ValueError, match="timeout"):
        HttpWebSmokeSuite(loopback_url, timeout=0)

    suite = HttpWebSmokeSuite(loopback_url)
    report = suite.run_smoke(
        page_paths=("/",),
        auth_paths=("/protected-401", "/protected-redirect", "/login"),
        check_gdpr=True,
        required_test_ids=("app-shell", "gdpr-banner"),
    )
    assert report.passed
    assert report.total_items_checked >= 10
    assert suite.check_page_load(f"{loopback_url}/").passed


def test_http_web_smoke_suite_failure_modes() -> None:
    """HttpWebSmokeSuite fails loudly on empty bodies, bad headers, missing GDPR, and 200 auth."""
    responses = {
        "http://app.local/empty": HttpResponse(
            "http://app.local/empty",
            500,
            {"content-type": "application/json"},
            "",
            "http://app.local/empty",
        ),
        "http://app.local/text": HttpResponse(
            "http://app.local/text",
            200,
            {"content-type": "application/json"},
            "<html>ok</html>",
            "http://app.local/text",
        ),
        "http://app.local/bad-hdr": HttpResponse(
            "http://app.local/bad-hdr",
            200,
            {"content-security-policy": "default-src 'self' 'unsafe-eval'"},
            '<html><body><a href="/privacy">Privacy</a></body></html>',
            "http://app.local/bad-hdr",
        ),
        "http://app.local/redir-home": HttpResponse(
            "http://app.local/redir-home",
            302,
            {"location": "/dashboard"},
            "",
            "http://app.local/redir-home",
        ),
        "http://app.local/open": HttpResponse(
            "http://app.local/open",
            200,
            {},
            "<html><body>secret data</body></html>",
            "http://app.local/open",
        ),
    }

    suite = HttpWebSmokeSuite("http://app.local", fetcher=lambda url, _follow: responses[url])
    assert not suite.check_page_load("/empty").passed
    assert not suite.check_page_load("/text").passed
    assert not suite.check_page_load("/bad-hdr", require_html=False, min_bytes=500).passed
    assert not suite.check_auth_protected("/redir-home").passed
    assert not suite.check_auth_protected("/open").passed
    assert not suite.check_security_headers("/bad-hdr").passed
    assert not suite.check_security_headers("/bad-hdr", required_headers=()).passed
    assert not suite.check_gdpr_banner("/bad-hdr").passed
    assert suite.check_gdpr_banner("/bad-hdr", markers=("/privacy",)).passed
    assert not suite.check_gdpr_banner("/bad-hdr", markers=("cookie-modal",)).passed
    assert not suite.check_test_ids("/bad-hdr", ()).passed
    assert not suite.check_test_ids("/bad-hdr", ("missing-id",)).passed
    assert not suite.run_smoke(page_paths=(), auth_paths=()).passed


def test_load_playwright_and_artifact_dir() -> None:
    """Lazy Playwright import fails with install hint and artifact dir always cleans up."""
    with patch("penguin_pytest.web_cli.web_smoke.importlib.import_module") as mock_imp:
        mock_imp.side_effect = ModuleNotFoundError("playwright")
        with pytest.raises(ImportError, match="penguin-pytest\\[web\\]"):
            load_playwright_sync_api()
    assert "playwright install" in PLAYWRIGHT_INSTALL_HINT

    sentinel = object()
    with patch("penguin_pytest.web_cli.web_smoke.importlib.import_module", return_value=sentinel):
        assert load_playwright_sync_api() is sentinel

    with pytest.raises(ValueError, match="traversal"), playwright_artifact_dir("../escape"):
        pass

    stale_path = None
    with playwright_artifact_dir("ptf-unit-check") as path:
        stale_path = path
        assert path == Path(tempfile.gettempdir()) / "playwright-ptf-unit-check"
        (path / "trace.zip").write_text("x", encoding="utf-8")
    assert stale_path is not None and not stale_path.exists()

    # Pre-create stale dir and verify cleanup even when body raises.
    stale_path.mkdir(parents=True, exist_ok=True)
    (stale_path / "old.txt").write_text("stale", encoding="utf-8")
    with (
        pytest.raises(RuntimeError, match="boom"),
        playwright_artifact_dir("ptf-unit-check") as path,
    ):
        assert not (path / "old.txt").exists()
        (path / "new.txt").write_text("new", encoding="utf-8")
        raise RuntimeError("boom")
    assert not stale_path.exists()


class _FakeLocator:
    """Typed Playwright locator double supporting PlaywrightSmokeSuite checks."""

    def __init__(
        self, *, count: int = 1, visible: bool = True, on_click: Callable[[], None] | None = None
    ) -> None:
        self._count = count
        self._visible = visible
        self._on_click = on_click
        self.filled: list[str] = []

    @property
    def first(self) -> _FakeLocator:
        return self

    def count(self) -> int:
        return self._count

    def is_visible(self) -> bool:
        return self._visible

    def click(self) -> None:
        if self._on_click is not None:
            self._on_click()

    def fill(self, value: str) -> None:
        self.filled.append(value)

    def text_content(self) -> str | None:
        return "ok"

    def evaluate(self, expression: str, arg: Any = None) -> Any:
        return None

    def bounding_box(self) -> dict[str, float] | None:
        return {"x": 0.0, "y": 0.0, "width": 100.0, "height": 40.0}


class _FakeResponse:
    """Minimal Playwright response double."""

    def __init__(self, status: int) -> None:
        self._status = status

    @property
    def status(self) -> int:
        return self._status

    @property
    def ok(self) -> bool:
        return 200 <= self._status < 300

    def text(self) -> str:
        return "<html></html>"


class _FakePage:
    """Minimal Playwright Page double satisfying PlaywrightPageProtocol."""

    def __init__(self, *, status: int = 200, title: str = "Penguin App") -> None:
        self._url = ""
        self._status = status
        self._title = title
        self._handlers: dict[str, list[Callable[..., Any]]] = {}
        self.locators: dict[str, _FakeLocator] = {}
        self.return_none_response = False

    @property
    def url(self) -> str:
        return self._url

    def goto(self, url: str, *, wait_until: str = "load") -> _FakeResponse | None:
        self._url = url
        if self.return_none_response:
            return None
        return _FakeResponse(self._status)

    def on(self, event: str, handler: Callable[..., Any]) -> None:
        self._handlers.setdefault(event, []).append(handler)

    def emit(self, event: str, payload: Any) -> None:
        for handler in self._handlers.get(event, []):
            handler(payload)

    def locator(self, selector: str) -> _FakeLocator:
        return self.locators.get(selector, _FakeLocator(count=0, visible=False))

    def evaluate(self, expression: str, arg: Any = None) -> Any:
        return None

    def title(self) -> str:
        return self._title

    def set_viewport_size(self, viewport_size: Mapping[str, int]) -> None:
        pass

    def wait_for_load_state(self, state: str = "load") -> None:
        pass


def test_playwright_smoke_suite_happy_and_error_paths() -> None:
    """PlaywrightSmokeSuite handles console/page/request errors, tabs, and login flows."""
    page = _FakePage()
    page.locators["#tab-1"] = _FakeLocator()
    page.locators["#panel-1"] = _FakeLocator()
    suite = PlaywrightSmokeSuite(page, "http://127.0.0.1:8080")

    assert not suite.check_zero_console_errors().passed

    report = suite.run_smoke(tabs=[("#tab-1", "#panel-1")], expected_title_substring="Penguin")
    assert report.passed

    page.emit("console", types.SimpleNamespace(type=lambda: "warning", text=lambda: "ignored"))
    page.emit("console", types.SimpleNamespace(type=lambda: "error", text=lambda: "boom console"))
    page.emit("pageerror", RuntimeError("uncaught js"))
    page.emit("requestfailed", types.SimpleNamespace(url=lambda: "http://127.0.0.1:8080/fail.js"))
    assert len(suite.console_errors) == 1
    assert len(suite.page_errors) == 1
    assert len(suite.request_failures) == 1
    assert not suite.check_zero_console_errors().passed
    assert suite.check_zero_console_errors(
        allow_patterns=("boom console", "uncaught js", "fail\\.js")
    ).passed
    suite.reset_errors()
    assert suite.check_zero_console_errors().passed

    page.return_none_response = True
    assert not suite.check_page_load("/none").passed
    page.return_none_response = False
    page._status = 500
    assert not suite.check_page_load("/err", expected_title_substring="Missing").passed
    page._status = 200

    assert not suite.check_tab_navigation([]).passed
    assert not suite.check_tab_navigation([("#missing", "#panel-1")]).passed
    page.locators["#panel-hidden"] = _FakeLocator(visible=False)
    assert not suite.check_tab_navigation([("#tab-1", "#panel-hidden")]).passed

    with pytest.raises(ValueError, match="post_login"):
        suite.check_login_flow(
            "/login",
            username_selector="#u",
            password_selector="#p",
            submit_selector="#s",
            username="alice",
            password="pw",
        )
    assert not suite.check_login_flow(
        "/login",
        username_selector="#u",
        password_selector="#p",
        submit_selector="#s",
        username="alice",
        password="pw",
        post_login_url_contains="/dashboard",
    ).passed

    page.locators["#u"] = _FakeLocator()
    page.locators["#p"] = _FakeLocator()
    page.locators["#s"] = _FakeLocator(
        on_click=lambda: setattr(page, "_url", "http://127.0.0.1:8080/dashboard")
    )
    page.locators["[data-testid='dash']"] = _FakeLocator()
    login_ok = suite.check_login_flow(
        "/login",
        username_selector="#u",
        password_selector="#p",
        submit_selector="#s",
        username="user-uuid",
        password="never-echo-this-password",
        post_login_url_contains="/dashboard",
        post_login_selector="[data-testid='dash']",
    )
    assert login_ok.passed
    assert "never-echo-this-password" not in login_ok.message

    login_bad = suite.check_login_flow(
        "/login",
        username_selector="#u",
        password_selector="#p",
        submit_selector="#s",
        username="user-uuid",
        password="pw",
        post_login_url_contains="/admin",
        post_login_selector="#missing-marker",
    )
    assert not login_bad.passed
