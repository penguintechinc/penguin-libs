"""Offline tests for `penguin_pytest.web_cli.css_bundle`."""

from __future__ import annotations

import threading
from collections.abc import Iterator, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from penguin_pytest.web_cli import (
    check_computed_styles,
    check_css_bundle_classes,
    check_element_dimensions,
    extract_stylesheet_urls,
)


class _CssHandler(BaseHTTPRequestHandler):
    """Loopback server serving HTML linking a compiled stylesheet."""

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress noisy test stderr HTTP access logs."""

    def do_GET(self) -> None:
        """Serve fixture HTML, CSS bundle, and a 404 secondary sheet."""
        if self.path == "/":
            html = (
                b'<html><head><link rel="stylesheet" href="/app.css">'
                b'<link rel="stylesheet" href="/missing.css"></head></html>'
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(html)
        elif self.path == "/app.css":
            css = (
                b"/* fixed-comment */\n"
                b".left-0{left:0}.w-64{width:16rem}.border-r{border-right-width:1px}"
                b".fixed{position:fixed}.hover\\:bg-blue-500:hover{color:#fff}"
                b".w-1\\/2{width:50%}.fixed-header{position:sticky}"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/css")
            self.end_headers()
            self.wfile.write(css)
        else:
            self.send_response(404)
            self.end_headers()


@pytest.fixture
def css_server_url() -> Iterator[str]:
    """Run an ephemeral loopback server for Pattern A CSS bundle checks."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _CssHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_extract_stylesheet_urls() -> None:
    """extract_stylesheet_urls resolves relative links, dedups, and skips data URIs."""
    html = """
    <head>
      <link rel="preload stylesheet" href="/assets/main.css" />
      <link REL="stylesheet" href="theme.css">
      <link rel="stylesheet" href="/assets/main.css">
      <link rel="icon" href="/favicon.ico">
      <link rel="stylesheet" href="data:text/css,.x{}">
      <link rel="stylesheet" href="   ">
    </head>
    """
    urls = extract_stylesheet_urls(html, "https://example.com/app/index.html")
    assert urls == [
        "https://example.com/assets/main.css",
        "https://example.com/app/theme.css",
    ]


def test_check_css_bundle_classes_loopback_and_edge_cases(css_server_url: str) -> None:
    """Pattern A matches plain and Tailwind-escaped selectors while rejecting missing sheets."""
    ok = check_css_bundle_classes(
        css_server_url,
        ("left-0", "w-64", "border-r", "fixed", "hover:bg-blue-500", "w-1/2"),
    )
    assert ok.passed
    assert ok.items_checked == 6
    assert ok.details["stylesheets_fetched"] == 1
    assert len(ok.details["fetch_errors"]) == 1

    # Ensure comment-only or prefix-only selectors do not false-pass.
    missing = check_css_bundle_classes(css_server_url, ("fixed-comment", "w-6"))
    assert not missing.passed
    assert missing.details["missing_classes"] == ["fixed-comment", "w-6"]

    assert not check_css_bundle_classes(css_server_url, ()).passed
    assert not check_css_bundle_classes(css_server_url, ("w-64",), html="<html></html>").passed

    def _fail_fetch(url: str) -> str:
        raise RuntimeError(f"down: {url}")

    all_failed = check_css_bundle_classes(
        "http://example.local",
        ("w-64",),
        html='<link rel="stylesheet" href="/a.css">',
        fetcher=_fail_fetch,
    )
    assert not all_failed.passed
    assert "Failed to fetch all" in all_failed.message


class _StyleLocator:
    """Playwright locator double for Pattern B and Pattern C tests."""

    def __init__(
        self,
        *,
        count: int = 1,
        visible: bool = True,
        styles: Any = None,
        box: dict[str, float] | None = None,
    ) -> None:
        self._count = count
        self._visible = visible
        self._styles = styles
        self._box = box

    @property
    def first(self) -> _StyleLocator:
        return self

    def count(self) -> int:
        return self._count

    def is_visible(self) -> bool:
        return self._visible

    def click(self) -> None:
        pass

    def fill(self, value: str) -> None:
        pass

    def text_content(self) -> str | None:
        return None

    def evaluate(self, expression: str, arg: Any = None) -> Any:
        return self._styles

    def bounding_box(self) -> dict[str, float] | None:
        return self._box


class _StylePage:
    """Playwright page double exposing configured locators."""

    def __init__(self, locators: dict[str, _StyleLocator]) -> None:
        self._locators = locators

    @property
    def url(self) -> str:
        return "http://127.0.0.1/"

    def goto(self, url: str, *, wait_until: str = "load") -> None:
        return None

    def on(self, event: str, handler: Any) -> None:
        pass

    def locator(self, selector: str) -> _StyleLocator:
        return self._locators.get(selector, _StyleLocator(count=0))

    def evaluate(self, expression: str, arg: Any = None) -> Any:
        return None

    def title(self) -> str:
        return "test"

    def set_viewport_size(self, viewport_size: Mapping[str, int]) -> None:
        pass

    def wait_for_load_state(self, state: str = "load") -> None:
        pass


def test_check_computed_styles_and_dimensions() -> None:
    """Patterns B and C verify style values, visibility, bounds, and error reporting."""
    page = _StylePage(
        {
            "nav": _StyleLocator(
                styles={"position": "fixed", "left": "0px", "background-color": "rgb(0, 0, 0)"},
                box={"x": 0.0, "y": 0.0, "width": 256.0, "height": 800.0},
            ),
            ".hidden": _StyleLocator(visible=False, styles={}),
            ".bad-payload": _StyleLocator(styles="not-a-dict"),
            ".no-box": _StyleLocator(box=None),
        }
    )

    assert check_computed_styles(
        page, "nav", {"position": "fixed", "left": "0px", "backgroundColor": "rgb(0, 0, 0)"}
    ).passed
    assert not check_computed_styles(page, "nav", {}).passed
    assert not check_computed_styles(page, ".missing", {"position": "fixed"}).passed
    assert not check_computed_styles(page, ".hidden", {"position": "fixed"}).passed
    assert not check_computed_styles(page, ".bad-payload", {"position": "fixed"}).passed
    mismatch = check_computed_styles(page, "nav", {"position": "static", "left": "10px"})
    assert not mismatch.passed
    assert len(mismatch.details["mismatches"]) == 2

    dims_ok = check_element_dimensions(
        page, "nav", min_width=252, max_width=260, min_height=700, max_height=900
    )
    assert dims_ok.passed
    assert dims_ok.items_checked == 4

    dims_bad = check_element_dimensions(
        page, "nav", min_width=300, max_width=320, min_height=900, max_height=1000
    )
    assert not dims_bad.passed
    assert len(dims_bad.details["violations"]) == 2

    dims_high = check_element_dimensions(page, "nav", max_width=100, max_height=100)
    assert not dims_high.passed
    assert len(dims_high.details["violations"]) == 2

    assert not check_element_dimensions(page, "nav").passed
    assert not check_element_dimensions(page, ".missing", min_width=10).passed
    assert not check_element_dimensions(page, ".no-box", min_width=10).passed

    with pytest.raises(ValueError, match="non-negative"):
        check_element_dimensions(page, "nav", min_width=-1)
    with pytest.raises(ValueError, match="cannot exceed"):
        check_element_dimensions(page, "nav", min_width=200, max_width=100)
