"""HTTP/HTML and Playwright smoke suites for PenguinTech web applications.

Provides a zero-dependency HTTP smoke runner (page loads, auth protection,
security headers/CSP, GDPR banner presence, `data-testid` markers) plus a
typed Playwright protocol wrapper with guaranteed artifact-dir cleanup.
"""

from __future__ import annotations

import importlib
import re
import shutil
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from penguin_pytest.core.assertions import assert_status_code
from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport

PLAYWRIGHT_INSTALL_HINT = (
    "Playwright is not installed. Install optional dependency with: "
    "pip install 'penguin-pytest[web]' && playwright install chromium"
)
DEFAULT_SECURITY_HEADERS: tuple[str, ...] = (
    "x-content-type-options",
    "content-security-policy",
    "x-frame-options",
    "referrer-policy",
)
_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_HTML_MARKER_RE = re.compile(r"(?i)(?:<!doctype\s+html|<html\b|<body\b)")
_TEST_ID_RE = re.compile(r"""data-testid\s*=\s*(?:"([^"]+)"|'([^']+)')""", re.IGNORECASE)
_GDPR_BANNER_RE = re.compile(
    r"""(?i)(?:data-testid|id|aria-label|role)\s*=\s*["'][^"']*(?:gdpr|cookie|consent)[^"']*["']"""
)
_LOGIN_FORM_RE = re.compile(r"""(?i)<input[^>]*type\s*=\s*["']password["']""")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def validate_http_url(url: str) -> str:
    """Validate that `url` uses strictly the http or https scheme with a host.

    Rejects file://, javascript:, data:, and malformed URLs before any network
    fetch occurs.
    """
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Only http/https URLs with a host are allowed, got {url!r}")
    return url


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler that returns 3xx responses directly without following."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        """Suppress automatic redirect following to inspect Location headers."""
        return None


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler permitting redirects only to http or https URLs."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        """Validate the redirect target scheme before following the redirect."""
        validate_http_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)

    def http_error_302(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
    ) -> Any:
        """Reject non-http(s) Location targets before stdlib handles the redirect."""
        location = headers.get("location") or headers.get("uri")
        if location:
            target = urllib.parse.urljoin(req.full_url, location)
            validate_http_url(target)
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_302
    http_error_303 = http_error_302
    http_error_307 = http_error_302
    http_error_308 = http_error_302


@dataclass(frozen=True)
class HttpResponse:
    """Normalized HTTP response returned by stdlib fetchers or test doubles.

    Stores lowercased header keys so header checks remain case-insensitive.
    """

    url: str
    status_code: int
    headers: dict[str, str]
    body: str
    final_url: str


HttpFetcher = Callable[[str, bool], HttpResponse]


def fetch_http_url(
    url: str,
    *,
    timeout: float = 10.0,
    follow_redirects: bool = True,
    headers: Mapping[str, str] | None = None,
) -> HttpResponse:
    """Fetch an http/https URL using stdlib urllib with strict scheme checks.

    Returns an HttpResponse for HTTP error codes (4xx/5xx) and 3xx redirects so
    smoke checks can assert expected statuses explicitly.
    """
    validated = validate_http_url(url)
    request = urllib.request.Request(validated, headers=dict(headers or {}))
    handler = _SafeRedirectHandler() if follow_redirects else _NoRedirectHandler()
    opener = urllib.request.build_opener(handler)
    try:
        with opener.open(request, timeout=timeout) as resp:  # nosec B310
            raw_body = resp.read()
            charset = resp.headers.get_content_charset() or "utf-8"
            norm_headers = {k.lower(): v for k, v in resp.headers.items()}
            return HttpResponse(
                url=validated,
                status_code=int(resp.getcode()),
                headers=norm_headers,
                body=raw_body.decode(charset, errors="replace"),
                final_url=str(resp.geturl()),
            )
    except urllib.error.HTTPError as exc:
        raw_body = exc.read()
        charset = exc.headers.get_content_charset() or "utf-8"
        norm_headers = {k.lower(): v for k, v in exc.headers.items()}
        return HttpResponse(
            url=validated,
            status_code=int(exc.code),
            headers=norm_headers,
            body=raw_body.decode(charset, errors="replace"),
            final_url=str(exc.geturl() or validated),
        )


def _join_url(base_url: str, path: str) -> str:
    """Join a base URL and route path while keeping scheme strictly http/https."""
    if path.startswith(("http://", "https://")):
        return validate_http_url(path)
    joined = urllib.parse.urljoin(base_url.rstrip("/") + "/", path.lstrip("/"))
    return validate_http_url(joined)


def _extract_test_ids(html: str) -> set[str]:
    """Extract all `data-testid` attribute values from an HTML document."""
    found: set[str] = set()
    for match in _TEST_ID_RE.finditer(html):
        found.add(match.group(1) or match.group(2))
    return found


class HttpWebSmokeSuite:
    """Pure-Python HTTP/HTML smoke suite for deployed or loopback web apps.

    Verifies page loads, auth redirects/401s, security headers and CSP, GDPR
    consent banner presence, and required `data-testid` markers without browser
    dependencies.
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 10.0,
        headers: Mapping[str, str] | None = None,
        fetcher: HttpFetcher | None = None,
    ) -> None:
        """Initialize the HTTP smoke suite with a validated base URL."""
        self._base_url = validate_http_url(base_url).rstrip("/")
        if isinstance(timeout, bool) or timeout <= 0:
            raise ValueError(f"timeout must be positive, got {timeout!r}")
        self._timeout = float(timeout)
        self._headers = dict(headers or {})
        self._fetcher = fetcher or self._default_fetch

    def _default_fetch(self, url: str, follow_redirects: bool) -> HttpResponse:
        """Fetch via stdlib urllib using suite timeout and default headers."""
        return fetch_http_url(
            url,
            timeout=self._timeout,
            follow_redirects=follow_redirects,
            headers=self._headers,
        )

    def _fetch(self, path: str, *, follow_redirects: bool) -> HttpResponse:
        """Resolve a route path against base_url and perform the fetch."""
        return self._fetcher(_join_url(self._base_url, path), follow_redirects)

    def check_page_load(
        self,
        path: str = "/",
        *,
        expected_status: int | Collection[int] = 200,
        min_bytes: int = 1,
        require_html: bool = True,
        check_name: str | None = None,
    ) -> CheckResult:
        """Verify a page returns expected status with non-empty HTML content."""
        name = check_name or f"page-load:{path}"
        resp = self._fetch(path, follow_redirects=True)
        failures: list[str] = []
        items = 2 + (1 if require_html else 0)
        try:
            assert_status_code(resp.status_code, expected_status, context=name)
        except AssertionError as exc:
            failures.append(str(exc))

        body_bytes = len(resp.body.encode("utf-8"))
        if body_bytes < min_bytes:
            failures.append(f"body too small: {body_bytes} bytes < {min_bytes}")

        if require_html:
            content_type = resp.headers.get("content-type", "")
            has_html_marker = _HTML_MARKER_RE.search(resp.body) is not None
            if not has_html_marker:
                failures.append("response body lacks HTML document markers")
            elif content_type and "html" not in content_type.lower():
                failures.append(f"unexpected content-type {content_type!r} for HTML page")

        details: dict[str, Any] = {
            "url": resp.final_url,
            "status_code": resp.status_code,
            "body_bytes": body_bytes,
        }
        if failures:
            return CheckResult(
                name=name,
                status=CheckStatus.FAIL,
                items_checked=items,
                message="; ".join(failures),
                details=details,
            )
        return CheckResult(
            name=name,
            status=CheckStatus.PASS,
            items_checked=items,
            message=f"Loaded {path} (HTTP {resp.status_code}, {body_bytes} bytes)",
            details=details,
        )

    def check_auth_protected(
        self,
        path: str,
        *,
        login_path_markers: Sequence[str] = ("/login", "/signin", "/auth"),
        allowed_statuses: Collection[int] = (401, 403),
        allow_login_page_200: bool = True,
        check_name: str | None = None,
    ) -> CheckResult:
        """Verify an unauthenticated request to a protected route is rejected.

        Accepts 401/403, a 3xx redirect to a login marker, or (when enabled) a
        200 response containing an explicit password login form.
        """
        name = check_name or f"auth-protected:{path}"
        resp = self._fetch(path, follow_redirects=False)
        details: dict[str, Any] = {"url": resp.url, "status_code": resp.status_code}
        if resp.status_code in allowed_statuses:
            return CheckResult(
                name=name,
                status=CheckStatus.PASS,
                items_checked=2,
                message=(
                    f"Protected route {path} rejected unauthenticated call ({resp.status_code})"
                ),
                details=details,
            )
        if resp.status_code in _REDIRECT_STATUSES:
            location = resp.headers.get("location", "")
            details["location"] = location
            if any(marker in location for marker in login_path_markers):
                return CheckResult(
                    name=name,
                    status=CheckStatus.PASS,
                    items_checked=2,
                    message=f"Protected route {path} redirected to login ({location})",
                    details=details,
                )
            return CheckResult(
                name=name,
                status=CheckStatus.FAIL,
                items_checked=2,
                message=(
                    f"Redirect location {location!r} lacks login markers {list(login_path_markers)}"
                ),
                details=details,
            )
        if allow_login_page_200 and resp.status_code == 200 and _LOGIN_FORM_RE.search(resp.body):
            return CheckResult(
                name=name,
                status=CheckStatus.PASS,
                items_checked=2,
                message=f"Protected route {path} rendered login form (HTTP 200)",
                details=details,
            )
        return CheckResult(
            name=name,
            status=CheckStatus.FAIL,
            items_checked=2,
            message=f"Protected route {path} did not enforce auth (HTTP {resp.status_code})",
            details=details,
        )

    def check_security_headers(
        self,
        path: str = "/",
        *,
        required_headers: Sequence[str] = DEFAULT_SECURITY_HEADERS,
        csp_forbidden_directives: Sequence[str] = ("'unsafe-eval'",),
        check_name: str | None = None,
    ) -> CheckResult:
        """Verify required HTTP security headers and basic CSP directive hygiene.

        Fails closed when `required_headers` is empty and checks header names
        case-insensitively.
        """
        name = check_name or f"security-headers:{path}"
        if not required_headers:
            return CheckResult(
                name=name,
                status=CheckStatus.FAIL,
                items_checked=0,
                message="No required security headers configured",
            )
        resp = self._fetch(path, follow_redirects=True)
        missing: list[str] = []
        csp_issues: list[str] = []
        for header in required_headers:
            key = header.lower()
            value = resp.headers.get(key, "").strip()
            if not value:
                missing.append(header)
        csp = resp.headers.get("content-security-policy", "")
        if csp:
            for token in csp_forbidden_directives:
                if token.lower() in csp.lower():
                    csp_issues.append(f"CSP contains forbidden token {token!r}")

        failures: list[str] = []
        if missing:
            failures.append(f"missing headers={missing}")
        failures.extend(csp_issues)
        details: dict[str, Any] = {
            "url": resp.final_url,
            "missing": missing,
            "csp_issues": csp_issues,
        }
        if failures:
            return CheckResult(
                name=name,
                status=CheckStatus.FAIL,
                items_checked=len(required_headers),
                message=f"Security header failure on {path}: {'; '.join(failures)}",
                details=details,
            )
        return CheckResult(
            name=name,
            status=CheckStatus.PASS,
            items_checked=len(required_headers),
            message=f"All {len(required_headers)} security header(s) verified on {path}",
            details=details,
        )

    def check_gdpr_banner(
        self,
        path: str = "/",
        *,
        markers: Sequence[str] = (),
        check_name: str | None = None,
    ) -> CheckResult:
        """Verify a GDPR/cookie consent banner indicator is present in HTML.

        Matches structural banner attributes (id/data-testid/aria-label/role)
        rather than bare footer links, or caller-supplied marker substrings.
        """
        name = check_name or f"gdpr-banner:{path}"
        resp = self._fetch(path, follow_redirects=True)
        matched_marker: str | None = None
        if markers:
            for marker in markers:
                if marker in resp.body:
                    matched_marker = marker
                    break
        else:
            match = _GDPR_BANNER_RE.search(resp.body)
            if match is not None:
                matched_marker = match.group(0)

        checked = max(1, len(markers))
        if matched_marker is None:
            return CheckResult(
                name=name,
                status=CheckStatus.FAIL,
                items_checked=checked,
                message=f"No GDPR/consent banner marker found on {path}",
                details={"url": resp.final_url},
            )
        return CheckResult(
            name=name,
            status=CheckStatus.PASS,
            items_checked=checked,
            message=f"GDPR/consent banner marker found on {path}",
            details={"url": resp.final_url, "marker": matched_marker},
        )

    def check_test_ids(
        self,
        path: str = "/",
        required_test_ids: Sequence[str] = (),
        *,
        check_name: str | None = None,
    ) -> CheckResult:
        """Verify all required `data-testid` attributes appear in rendered HTML."""
        name = check_name or f"test-ids:{path}"
        if not required_test_ids:
            return CheckResult(
                name=name,
                status=CheckStatus.FAIL,
                items_checked=0,
                message="No required data-testid markers provided",
            )
        resp = self._fetch(path, follow_redirects=True)
        present = _extract_test_ids(resp.body)
        missing = sorted(set(required_test_ids) - present)
        details: dict[str, Any] = {
            "url": resp.final_url,
            "present_count": len(present),
            "missing": missing,
        }
        if missing:
            return CheckResult(
                name=name,
                status=CheckStatus.FAIL,
                items_checked=len(required_test_ids),
                message=f"Missing data-testid marker(s) on {path}: {missing}",
                details=details,
            )
        return CheckResult(
            name=name,
            status=CheckStatus.PASS,
            items_checked=len(required_test_ids),
            message=f"All {len(required_test_ids)} data-testid marker(s) found on {path}",
            details=details,
        )

    def run_smoke(
        self,
        *,
        page_paths: Sequence[str] = ("/",),
        auth_paths: Sequence[str] = (),
        required_headers: Sequence[str] = DEFAULT_SECURITY_HEADERS,
        check_gdpr: bool = False,
        required_test_ids: Sequence[str] = (),
        gate_name: str = "http-web-smoke",
    ) -> GateReport:
        """Run configured HTTP smoke checks and return an aggregated GateReport."""
        report = GateReport(gate=gate_name, metadata={"base_url": self._base_url})
        if not page_paths and not auth_paths:
            report.add(
                CheckResult(
                    name="paths-configured",
                    status=CheckStatus.FAIL,
                    items_checked=0,
                    message="No page_paths or auth_paths configured",
                )
            )
            return report
        for path in page_paths:
            report.add(self.check_page_load(path))
            if required_headers:
                report.add(self.check_security_headers(path, required_headers=required_headers))
            if check_gdpr:
                report.add(self.check_gdpr_banner(path))
        for auth_path in auth_paths:
            report.add(self.check_auth_protected(auth_path))
        if required_test_ids and page_paths:
            report.add(self.check_test_ids(page_paths[0], required_test_ids))
        return report


def load_playwright_sync_api() -> Any:
    """Lazily import `playwright.sync_api` or fail loudly with install guidance.

    Keeps Playwright optional so pure-Python HTTP and static-site suites run
    without browser packages installed.
    """
    try:
        return importlib.import_module("playwright.sync_api")
    except ModuleNotFoundError as exc:
        raise ImportError(PLAYWRIGHT_INSTALL_HINT) from exc


@contextmanager
def playwright_artifact_dir(repo_name: str) -> Iterator[Path]:
    """Yield `/tmp/playwright-{repo_name}` and delete it on exit unconditionally.

    Validates `repo_name` against path traversal and guarantees cleanup on both
    passing and failing test runs per repository testing policy.
    """
    if not _REPO_NAME_RE.fullmatch(repo_name) or repo_name in (".", ".."):
        raise ValueError(
            f"repo_name must contain only [A-Za-z0-9._-] without traversal, got {repo_name!r}"
        )
    artifact_dir = Path(tempfile.gettempdir()) / f"playwright-{repo_name}"
    if artifact_dir.exists():
        shutil.rmtree(artifact_dir)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    try:
        yield artifact_dir
    finally:
        if artifact_dir.exists():
            shutil.rmtree(artifact_dir)


class PlaywrightLocatorProtocol(Protocol):
    """Minimal structural protocol matching Playwright's Locator interface."""

    @property
    def first(self) -> PlaywrightLocatorProtocol:
        """Return a locator pointing to the first matching DOM element."""
        ...

    def count(self) -> int:
        """Return the number of elements matching this locator."""
        ...

    def is_visible(self) -> bool:
        """Return True when the targeted element is visible."""
        ...

    def click(self) -> None:
        """Click the targeted element."""
        ...

    def fill(self, value: str) -> None:
        """Populate an input element with `value`."""
        ...

    def text_content(self) -> str | None:
        """Return the element text content, or None if unavailable."""
        ...

    def evaluate(self, expression: str, arg: Any = None) -> Any:
        """Execute a JavaScript expression against the matched DOM element."""
        ...

    def bounding_box(self) -> dict[str, float] | None:
        """Return the element bounding rectangle, or None if not rendered."""
        ...


class PlaywrightResponseProtocol(Protocol):
    """Minimal structural protocol matching Playwright's navigation Response."""

    @property
    def status(self) -> int:
        """HTTP status code returned by the response."""
        ...

    @property
    def ok(self) -> bool:
        """True when the response status lies in 200-299."""
        ...

    def text(self) -> str:
        """Return decoded response body text."""
        ...


class PlaywrightPageProtocol(Protocol):
    """Minimal structural protocol matching Playwright's synchronous Page."""

    @property
    def url(self) -> str:
        """Current page URL."""
        ...

    def goto(self, url: str, *, wait_until: str = ...) -> PlaywrightResponseProtocol | None:
        """Navigate to `url` and return the main document response."""
        ...

    def on(self, event: str, handler: Callable[..., Any]) -> None:
        """Register an event listener for console, pageerror, or requestfailed."""
        ...

    def locator(self, selector: str) -> PlaywrightLocatorProtocol:
        """Return a locator matching `selector`."""
        ...

    def evaluate(self, expression: str, arg: Any = None) -> Any:
        """Execute a JavaScript expression in the page context."""
        ...

    def title(self) -> str:
        """Return the document title string."""
        ...

    def set_viewport_size(self, viewport_size: Mapping[str, int]) -> None:
        """Resize the browser viewport to the given width and height."""
        ...

    def wait_for_load_state(self, state: str = ...) -> None:
        """Wait for the document to reach the given load state."""
        ...


class PlaywrightSmokeSuite:
    """Browser-driven smoke suite operating against `PlaywrightPageProtocol`.

    Captures console errors, uncaught page errors, and failed requests while
    running page-load, tab-navigation, and credential-safe login checks.
    """

    def __init__(self, page: PlaywrightPageProtocol, base_url: str) -> None:
        """Attach error listeners to `page` and validate the target base URL."""
        self._page = page
        self._base_url = validate_http_url(base_url).rstrip("/")
        self._console_errors: list[str] = []
        self._page_errors: list[str] = []
        self._request_failures: list[str] = []
        self._navigations = 0
        self._page.on("console", self._on_console)
        self._page.on("pageerror", self._on_page_error)
        self._page.on("requestfailed", self._on_request_failed)

    def _on_console(self, message: Any) -> None:
        """Record browser console messages whose level is `error`."""
        msg_type = getattr(message, "type", "")
        if callable(msg_type):
            msg_type = msg_type()
        if str(msg_type).lower() == "error":
            text = getattr(message, "text", "")
            if callable(text):
                text = text()
            self._console_errors.append(str(text))

    def _on_page_error(self, error: Any) -> None:
        """Record uncaught JavaScript runtime errors emitted by the page."""
        self._page_errors.append(str(error))

    def _on_request_failed(self, request: Any) -> None:
        """Record failed network requests observed while loading pages."""
        req_url = getattr(request, "url", "")
        if callable(req_url):
            req_url = req_url()
        self._request_failures.append(str(req_url or request))

    @property
    def console_errors(self) -> tuple[str, ...]:
        """Return captured browser console error messages."""
        return tuple(self._console_errors)

    @property
    def page_errors(self) -> tuple[str, ...]:
        """Return captured uncaught page error messages."""
        return tuple(self._page_errors)

    @property
    def request_failures(self) -> tuple[str, ...]:
        """Return captured failed request URLs or descriptions."""
        return tuple(self._request_failures)

    def reset_errors(self) -> None:
        """Clear accumulated console, page, and network failure buffers."""
        self._console_errors.clear()
        self._page_errors.clear()
        self._request_failures.clear()

    def check_page_load(
        self,
        path: str = "/",
        *,
        expected_status: int | Collection[int] = 200,
        expected_title_substring: str | None = None,
        wait_until: str = "networkidle",
        check_name: str | None = None,
    ) -> CheckResult:
        """Navigate to `path` and assert HTTP status and optional title text."""
        name = check_name or f"pw-page-load:{path}"
        target = _join_url(self._base_url, path)
        response = self._page.goto(target, wait_until=wait_until)
        self._navigations += 1
        failures: list[str] = []
        items = 1
        if response is None:
            failures.append(f"navigation to {target} returned no response")
        else:
            try:
                assert_status_code(response.status, expected_status, context=name)
            except AssertionError as exc:
                failures.append(str(exc))

        if expected_title_substring is not None:
            items += 1
            title = self._page.title()
            if expected_title_substring not in title:
                failures.append(f"title {title!r} missing {expected_title_substring!r}")

        if failures:
            return CheckResult(
                name=name,
                status=CheckStatus.FAIL,
                items_checked=items,
                message="; ".join(failures),
                details={"url": self._page.url},
            )
        return CheckResult(
            name=name,
            status=CheckStatus.PASS,
            items_checked=items,
            message=f"Loaded {path} via Playwright",
            details={"url": self._page.url},
        )

    def check_zero_console_errors(
        self,
        *,
        allow_patterns: Sequence[str] = (),
        check_name: str = "pw-zero-console-errors",
    ) -> CheckResult:
        """Assert zero console errors, page errors, and failed requests occurred.

        Fails closed if no navigation has run yet so an unvisited page cannot
        pass silently.
        """
        if self._navigations == 0:
            return CheckResult(
                name=check_name,
                status=CheckStatus.FAIL,
                items_checked=0,
                message="No page navigation recorded before console-error check",
            )
        compiled = [re.compile(pat) for pat in allow_patterns]

        def _unallowed(entries: Sequence[str]) -> list[str]:
            return [e for e in entries if not any(rx.search(e) for rx in compiled)]

        console_bad = _unallowed(self._console_errors)
        page_bad = _unallowed(self._page_errors)
        request_bad = _unallowed(self._request_failures)
        channels = 3
        details = {
            "console_errors": console_bad,
            "page_errors": page_bad,
            "request_failures": request_bad,
        }
        if console_bad or page_bad or request_bad:
            return CheckResult(
                name=check_name,
                status=CheckStatus.FAIL,
                items_checked=channels,
                message=(
                    f"Browser errors detected: console={len(console_bad)}, "
                    f"page={len(page_bad)}, request_failed={len(request_bad)}"
                ),
                details=details,
            )
        return CheckResult(
            name=check_name,
            status=CheckStatus.PASS,
            items_checked=channels,
            message="Zero console errors, page errors, or failed requests",
            details=details,
        )

    def check_tab_navigation(
        self,
        tabs: Sequence[tuple[str, str]],
        *,
        check_name: str = "pw-tab-navigation",
    ) -> CheckResult:
        """Click each `(tab_selector, panel_selector)` pair and assert visibility."""
        if not tabs:
            return CheckResult(
                name=check_name,
                status=CheckStatus.FAIL,
                items_checked=0,
                message="No tab navigation pairs provided",
            )
        failures: list[str] = []
        for tab_sel, panel_sel in tabs:
            tab = self._page.locator(tab_sel).first
            if tab.count() == 0:
                failures.append(f"tab selector not found: {tab_sel}")
                continue
            tab.click()
            panel = self._page.locator(panel_sel).first
            if panel.count() == 0 or not panel.is_visible():
                failures.append(f"panel not visible after clicking {tab_sel}: {panel_sel}")
        if failures:
            return CheckResult(
                name=check_name,
                status=CheckStatus.FAIL,
                items_checked=len(tabs),
                message="; ".join(failures),
            )
        return CheckResult(
            name=check_name,
            status=CheckStatus.PASS,
            items_checked=len(tabs),
            message=f"Verified {len(tabs)} tab navigation transition(s)",
        )

    def check_login_flow(
        self,
        login_path: str,
        *,
        username_selector: str,
        password_selector: str,
        submit_selector: str,
        username: str,
        password: str,
        post_login_url_contains: str | None = None,
        post_login_selector: str | None = None,
        wait_until: str = "networkidle",
        check_name: str = "pw-login-flow",
    ) -> CheckResult:
        """Exercise a UI login form without logging or returning credential values.

        Requires at least one post-login assertion (URL substring or selector).
        """
        if post_login_url_contains is None and post_login_selector is None:
            raise ValueError("Provide post_login_url_contains and/or post_login_selector")
        target = _join_url(self._base_url, login_path)
        self._page.goto(target, wait_until=wait_until)
        self._navigations += 1

        user_input = self._page.locator(username_selector).first
        pass_input = self._page.locator(password_selector).first
        submit_btn = self._page.locator(submit_selector).first
        if user_input.count() == 0 or pass_input.count() == 0 or submit_btn.count() == 0:
            return CheckResult(
                name=check_name,
                status=CheckStatus.FAIL,
                items_checked=3,
                message="Login form controls missing on login page",
            )

        user_input.fill(username)
        pass_input.fill(password)
        submit_btn.click()

        items = 3
        failures: list[str] = []
        if post_login_url_contains is not None:
            items += 1
            if post_login_url_contains not in self._page.url:
                failures.append(
                    f"post-login URL {self._page.url!r} missing {post_login_url_contains!r}"
                )
        if post_login_selector is not None:
            items += 1
            marker = self._page.locator(post_login_selector).first
            if marker.count() == 0 or not marker.is_visible():
                failures.append(f"post-login selector not visible: {post_login_selector}")
        if failures:
            return CheckResult(
                name=check_name,
                status=CheckStatus.FAIL,
                items_checked=items,
                message="; ".join(failures),
            )
        return CheckResult(
            name=check_name,
            status=CheckStatus.PASS,
            items_checked=items,
            message="Login flow succeeded with post-login checks verified",
        )

    def run_smoke(
        self,
        *,
        path: str = "/",
        tabs: Sequence[tuple[str, str]] = (),
        expected_title_substring: str | None = None,
        gate_name: str = "playwright-smoke",
    ) -> GateReport:
        """Execute page-load, zero-error, and optional tab checks into a report."""
        report = GateReport(gate=gate_name, metadata={"base_url": self._base_url})
        report.add(self.check_page_load(path, expected_title_substring=expected_title_substring))
        if tabs:
            report.add(self.check_tab_navigation(tabs))
        report.add(self.check_zero_console_errors())
        return report
