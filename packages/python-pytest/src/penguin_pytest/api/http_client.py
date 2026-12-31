"""HTTP test client with strict TLS, Host routing, and safe retry semantics.

Uses stdlib `urllib` by default with optional `httpx` transport support,
reads Cloudflare Access credentials strictly from environment variables, and
never retries authentication failures (401/403).
"""

from __future__ import annotations

import importlib
import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from penguin_pytest.core.assertions import assert_status_code
from penguin_pytest.core.config import AuthConfig, ServiceConfig

DEFAULT_INTERNAL_LB_HOST = "dal2.penguintech.cloud"
FORBIDDEN_RETRY_STATUSES = frozenset({401, 403})
_FORBIDDEN_DEFAULT_HEADERS = frozenset({"cf-access-client-id", "cf-access-client-secret"})
_ALLOWED_SCHEMES = frozenset({"http", "https"})


def _validate_http_url(url: str) -> str:
    """Validate that a target URL uses strictly http or https with a host.

    Prevents unsafe schemes such as file:// or ftp:// from reaching urlopen
    and fails loudly on malformed base URLs.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in _ALLOWED_SCHEMES or not parts.netloc:
        raise ValueError(f"URL must use http or https with a non-empty host, got {url!r}")
    return url


def _join_url(base_url: str, path: str, params: Mapping[str, str] | None = None) -> str:
    """Join a validated base URL, relative path, and optional query mapping.

    Rejects paths that introduce a non-HTTP scheme while preserving existing
    query parameters when present.
    """
    if "://" in path:
        target = _validate_http_url(path)
    else:
        rel = path if path.startswith("/") else f"/{path}"
        target = f"{base_url.rstrip('/')}{rel}"
    if params:
        parts = urllib.parse.urlsplit(target)
        existing = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        merged = existing + list(params.items())
        query = urllib.parse.urlencode(merged, doseq=True)
        target = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))
    return _validate_http_url(target)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disable automatic redirects so callers observe raw 3xx responses.

    Prevents silent redirects to login pages from masquerading as 200 API
    successes during smoke and auth checks.
    """

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        """Return None so urllib raises HTTPError with the raw 3xx response."""
        return None


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate that redirect targets remain strictly http or https."""

    def _validate_location(self, req: urllib.request.Request, headers: Any) -> None:
        """Reject redirect Location/URI headers pointing outside http/https."""
        target = headers.get("location") or headers.get("uri")
        if target:
            resolved = urllib.parse.urljoin(req.full_url, str(target))
            _validate_http_url(resolved)

    def http_error_302(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
    ) -> Any:
        """Reject unsafe redirect schemes before urllib handles Location."""
        self._validate_location(req, headers)
        return super().http_error_302(req, fp, code, msg, headers)

    def http_error_301(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
    ) -> Any:
        """Delegate 301 redirects through http_error_302 scheme validation."""
        return self.http_error_302(req, fp, code, msg, headers)

    def http_error_303(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
    ) -> Any:
        """Delegate 303 redirects through http_error_302 scheme validation."""
        return self.http_error_302(req, fp, code, msg, headers)

    def http_error_307(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
    ) -> Any:
        """Delegate 307 redirects through http_error_302 scheme validation."""
        return self.http_error_302(req, fp, code, msg, headers)


@dataclass(frozen=True)
class HttpResponse:
    """Normalized HTTP response with latency timing and safe repr output.

    Stores lowercase header keys for case-insensitive lookup and omits raw
    headers and body content from `__repr__` to prevent accidental secret leaks.
    """

    method: str
    url: str
    status_code: int
    headers: dict[str, str]
    body: bytes
    duration_ms: float
    attempts: int = 1

    def __post_init__(self) -> None:
        """Normalize header names to lowercase for deterministic lookups."""
        normalized = {str(k).lower(): str(v) for k, v in self.headers.items()}
        object.__setattr__(self, "headers", normalized)

    def __repr__(self) -> str:
        """Return a redacted summary without headers or response body bytes."""
        return (
            f"HttpResponse(method={self.method!r}, url={self.url!r}, "
            f"status_code={self.status_code}, duration_ms={self.duration_ms:.2f}, "
            f"attempts={self.attempts})"
        )

    @property
    def ok(self) -> bool:
        """Return True when the status code is in the 2xx-3xx range."""
        return 200 <= self.status_code < 400

    @property
    def text(self) -> str:
        """Decode the response body bytes as UTF-8 with replacement."""
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        """Parse and return the UTF-8 response body as JSON."""
        return json.loads(self.body.decode("utf-8"))

    def header(self, name: str, default: str | None = None) -> str | None:
        """Look up a response header value case-insensitively."""
        return self.headers.get(name.lower(), default)

    def assert_status(
        self,
        expected: int | Collection[int],
        *,
        context: str = "",
    ) -> HttpResponse:
        """Assert the response status code and return self for chaining."""
        label = context or f"{self.method} {self.url}"
        assert_status_code(self.status_code, expected, context=label)
        return self


def _build_ssl_context(verify_tls: bool, ca_bundle: str | Path | None) -> ssl.SSLContext:
    """Create an SSL context enforcing TLS 1.2+ verification by default.

    Disables hostname and certificate checks only when verify_tls is False.
    """
    cafile = str(ca_bundle) if ca_bundle is not None else None
    if verify_tls:
        ctx = ssl.create_default_context(cafile=cafile)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


class HttpClient:
    """Reusable HTTP test client supporting internal LB routing and retries.

    Reads Cloudflare Access headers strictly from environment variables via
    AuthConfig, enforces TLS verification by default, measures latency in
    milliseconds, and refuses to retry HTTP 401 or 403 responses.
    """

    def __init__(
        self,
        base_url: str,
        *,
        host_header: str | None = None,
        timeout_seconds: float = 15.0,
        verify_tls: bool = True,
        ca_bundle: str | Path | None = None,
        max_retries: int = 2,
        backoff_base_seconds: float = 0.05,
        retry_statuses: Collection[int] = (429, 502, 503, 504),
        auth_config: AuthConfig | None = None,
        environ: Mapping[str, str] | None = None,
        default_headers: Mapping[str, str] | None = None,
        transport: Literal["urllib", "httpx"] = "urllib",
        follow_redirects: bool = False,
        sleep_fn: Callable[[float], None] = time.sleep,
        user_agent: str = "penguin-pytest/0.1",
    ) -> None:
        """Initialize the HTTP client and validate URL, retry, and auth rules."""
        self._base_url = _validate_http_url(base_url).rstrip("/")
        if isinstance(timeout_seconds, bool) or timeout_seconds <= 0:
            raise ValueError(f"timeout_seconds must be positive, got {timeout_seconds!r}")
        if isinstance(max_retries, bool) or max_retries < 0:
            raise ValueError(f"max_retries must be non-negative, got {max_retries!r}")
        if isinstance(backoff_base_seconds, bool) or backoff_base_seconds < 0:
            raise ValueError(
                f"backoff_base_seconds must be non-negative, got {backoff_base_seconds!r}"
            )
        if transport not in ("urllib", "httpx"):
            raise ValueError(f"transport must be 'urllib' or 'httpx', got {transport!r}")

        retry_set = frozenset(retry_statuses)
        forbidden = sorted(retry_set & FORBIDDEN_RETRY_STATUSES)
        if forbidden:
            raise ValueError(f"Authentication statuses {forbidden} must never be retried")

        clean_defaults: dict[str, str] = {}
        if default_headers:
            for key, value in default_headers.items():
                if key.lower() in _FORBIDDEN_DEFAULT_HEADERS:
                    raise ValueError(
                        f"Header {key!r} must be supplied via environment variables only"
                    )
                clean_defaults[key] = value

        auth = auth_config or AuthConfig()
        env = os.environ if environ is None else environ
        cf_id = env.get(auth.cf_access_id_env) or ""
        cf_secret = env.get(auth.cf_access_secret_env) or ""
        if bool(cf_id) != bool(cf_secret):
            raise ValueError(
                f"Both {auth.cf_access_id_env} and {auth.cf_access_secret_env} must be set together"
            )

        self._host_header = host_header
        self._timeout_seconds = float(timeout_seconds)
        self._verify_tls = verify_tls
        self._ca_bundle = ca_bundle
        self._max_retries = max_retries
        self._backoff_base_seconds = float(backoff_base_seconds)
        self._retry_statuses = retry_set
        self._auth_config = auth
        self._cf_access_id = cf_id
        self._cf_access_secret = cf_secret
        self._default_headers = clean_defaults
        self._transport = transport
        self._follow_redirects = follow_redirects
        self._sleep_fn = sleep_fn
        self._user_agent = user_agent

    @classmethod
    def from_service(
        cls,
        service: ServiceConfig,
        *,
        auth_config: AuthConfig | None = None,
        host_header: str | None = None,
        environ: Mapping[str, str] | None = None,
        **kwargs: Any,
    ) -> HttpClient:
        """Construct an HttpClient directly from a core ServiceConfig."""
        return cls(
            service.base_url,
            host_header=host_header,
            timeout_seconds=service.timeout_seconds,
            verify_tls=service.verify_tls,
            auth_config=auth_config,
            environ=environ,
            **kwargs,
        )

    @property
    def base_url(self) -> str:
        """Return the validated base URL for this client."""
        return self._base_url

    @property
    def host_header(self) -> str | None:
        """Return the optional Host header used for internal LB routing."""
        return self._host_header

    @property
    def verify_tls(self) -> bool:
        """Return whether TLS certificate verification is enabled."""
        return self._verify_tls

    @property
    def cf_access_configured(self) -> bool:
        """Return True when both CF Access env credentials were loaded."""
        return bool(self._cf_access_id and self._cf_access_secret)

    def __repr__(self) -> str:
        """Return a redacted summary without CF Access secrets or headers."""
        return (
            f"HttpClient(base_url={self._base_url!r}, host_header={self._host_header!r}, "
            f"verify_tls={self._verify_tls}, transport={self._transport!r}, "
            f"cf_access_configured={self.cf_access_configured})"
        )

    def _build_headers(
        self,
        extra: Mapping[str, str] | None,
        *,
        has_json_body: bool,
    ) -> dict[str, str]:
        """Assemble request headers including Host and env-backed CF Access."""
        headers: dict[str, str] = {"User-Agent": self._user_agent}
        headers.update(self._default_headers)
        if self._host_header:
            headers["Host"] = self._host_header
        if self._cf_access_id and self._cf_access_secret:
            headers["CF-Access-Client-Id"] = self._cf_access_id
            headers["CF-Access-Client-Secret"] = self._cf_access_secret
        if extra:
            for key, value in extra.items():
                if key.lower() in _FORBIDDEN_DEFAULT_HEADERS:
                    raise ValueError(
                        f"Header {key!r} must be supplied via environment variables only"
                    )
                headers[key] = value
        if has_json_body and not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = "application/json"
        return headers

    def _send_urllib(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, dict[str, str], bytes]:
        """Execute a single HTTP attempt using stdlib urllib."""
        _validate_http_url(url)
        handlers: list[urllib.request.BaseHandler] = []
        if url.lower().startswith("https://"):
            ctx = _build_ssl_context(self._verify_tls, self._ca_bundle)
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        handlers.append(_SafeRedirectHandler() if self._follow_redirects else _NoRedirectHandler())
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(url=url, data=body, headers=headers, method=method)
        try:
            # URL scheme is strictly validated to http/https above.
            with opener.open(req, timeout=timeout) as resp:  # nosec B310
                status = int(resp.status)
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                payload = bytes(resp.read())
                return status, resp_headers, payload
        except urllib.error.HTTPError as exc:
            try:
                payload = bytes(exc.read())
            finally:
                exc.close()
            resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            return int(exc.code), resp_headers, payload

    def _send_httpx(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, dict[str, str], bytes]:
        """Execute a single HTTP attempt using optional httpx when installed."""
        _validate_http_url(url)
        try:
            httpx_mod: Any = importlib.import_module("httpx")
        except ModuleNotFoundError as exc:
            raise RuntimeError(
                "Optional dependency 'httpx' is not installed; install penguin-pytest[http]"
            ) from exc
        verify: bool | str = (
            str(self._ca_bundle) if self._verify_tls and self._ca_bundle else self._verify_tls
        )
        with httpx_mod.Client(
            verify=verify,
            timeout=timeout,
            follow_redirects=self._follow_redirects,
        ) as client:
            resp = client.request(method, url, headers=headers, content=body)
            resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
            return int(resp.status_code), resp_headers, bytes(resp.content)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        json_body: Any = None,
        timeout_seconds: float | None = None,
    ) -> HttpResponse:
        """Send an HTTP request with latency tracking and bounded retries.

        Retries only configured transient statuses and transport errors, never
        HTTP 401 or 403 responses.
        """
        if body is not None and json_body is not None:
            raise ValueError("Pass at most one of body or json_body")
        payload = json.dumps(json_body).encode("utf-8") if json_body is not None else body
        upper_method = method.upper()
        url = _join_url(self._base_url, path, params)
        req_headers = self._build_headers(headers, has_json_body=json_body is not None)
        timeout = self._timeout_seconds if timeout_seconds is None else float(timeout_seconds)
        if timeout <= 0:
            raise ValueError(f"timeout_seconds must be positive, got {timeout!r}")

        send_fn = self._send_urllib if self._transport == "urllib" else self._send_httpx
        started = time.perf_counter()
        last_exc: Exception | None = None
        total_attempts = self._max_retries + 1

        for attempt in range(1, total_attempts + 1):
            try:
                status, resp_headers, resp_body = send_fn(
                    upper_method,
                    url,
                    req_headers,
                    payload,
                    timeout,
                )
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                if attempt >= total_attempts:
                    raise
                self._sleep_fn(self._backoff_base_seconds * (2 ** (attempt - 1)))
                continue

            should_retry = (
                status not in FORBIDDEN_RETRY_STATUSES
                and status in self._retry_statuses
                and attempt < total_attempts
            )
            if should_retry:
                self._sleep_fn(self._backoff_base_seconds * (2 ** (attempt - 1)))
                continue

            elapsed_ms = (time.perf_counter() - started) * 1000.0
            return HttpResponse(
                method=upper_method,
                url=url,
                status_code=status,
                headers=resp_headers,
                body=resp_body,
                duration_ms=elapsed_ms,
                attempts=attempt,
            )

        raise RuntimeError(f"Request {upper_method} {url} exhausted retries") from last_exc

    def get(self, path: str, **kwargs: Any) -> HttpResponse:
        """Issue an HTTP GET request through this client."""
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> HttpResponse:
        """Issue an HTTP POST request through this client."""
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> HttpResponse:
        """Issue an HTTP PUT request through this client."""
        return self.request("PUT", path, **kwargs)

    def patch(self, path: str, **kwargs: Any) -> HttpResponse:
        """Issue an HTTP PATCH request through this client."""
        return self.request("PATCH", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> HttpResponse:
        """Issue an HTTP DELETE request through this client."""
        return self.request("DELETE", path, **kwargs)
