"""Loopback webhook receiver verifying HMAC-SHA256 signatures and PII hygiene.

Reuses `WebhookVerifier` for constant-time signature checks and
`assert_no_pii_leak` for UUID-only payload validation, with scripted HTTP
status sequences to test retry/backoff behavior across any language client.
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any

from penguin_pytest.api.contracts import WebhookVerifier
from penguin_pytest.core.assertions import assert_no_pii_leak
from penguin_pytest.mocks.http_server import (
    RecordedRequest,
    ScriptedHttpServer,
    ScriptedResponse,
)


@dataclass(frozen=True)
class CapturedWebhook:
    """Immutable snapshot of one webhook delivery received by MockWebhookSink.

    Stores the raw request bytes so HMAC-SHA256 verification checks the exact
    wire payload before any JSON parsing or re-serialization.
    """

    method: str
    path: str
    headers: dict[str, str]
    raw_body: bytes
    status_returned: int
    timestamp: float

    def header(self, name: str, default: str | None = None) -> str | None:
        """Return a header value using case-insensitive lookup."""
        return self.headers.get(name.lower(), default)

    def text(self, encoding: str = "utf-8") -> str:
        """Decode the captured raw webhook body using the given encoding."""
        return self.raw_body.decode(encoding)

    def json(self) -> Any:
        """Parse the captured raw webhook body as UTF-8 JSON."""
        return json.loads(self.raw_body.decode("utf-8"))


class MockWebhookSink:
    """Context-managed loopback webhook sink with retry scripting and PII gates.

    Accepts POST and PUT webhook deliveries on a configurable path, returns
    queued status codes (such as 500/429/200) for retry testing, and exposes
    constant-time HMAC verification plus recursive PII scanning helpers.
    """

    def __init__(self, *, path: str = "/webhook", default_status: int = 200) -> None:
        """Configure receiver path and default response code before start."""
        if isinstance(default_status, bool) or not 100 <= default_status <= 599:
            raise ValueError(f"default_status must be in 100..599, got {default_status!r}")
        cleaned = path.split("?", 1)[0].strip()
        if not cleaned.startswith("/"):
            cleaned = f"/{cleaned}"
        self._path = cleaned if cleaned == "/" else cleaned.rstrip("/")
        self._default_status = default_status
        self._lock = threading.Lock()
        self._events: list[CapturedWebhook] = []
        self._statuses: deque[int] = deque()
        self._http = ScriptedHttpServer()
        self._http.register_handler("POST", self._path, self._handle_webhook)
        self._http.register_handler("PUT", self._path, self._handle_webhook)

    @property
    def url(self) -> str:
        """Return the full loopback webhook endpoint URL."""
        return self._http.url(self._path)

    @property
    def base_url(self) -> str:
        """Return the underlying server base URL."""
        return self._http.base_url

    @property
    def events(self) -> list[CapturedWebhook]:
        """Return a copied list of captured webhook events in arrival order."""
        with self._lock:
            return list(self._events)

    def set_response_sequence(self, statuses: Sequence[int]) -> None:
        """Queue HTTP status codes returned sequentially for retry/backoff tests."""
        validated: list[int] = []
        for status in statuses:
            if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
                raise ValueError(f"Invalid webhook HTTP status {status!r}; expected 100..599")
            validated.append(status)
        if not validated:
            raise ValueError("statuses sequence must not be empty")
        with self._lock:
            self._statuses.clear()
            self._statuses.extend(validated)

    def _handle_webhook(self, req: RecordedRequest) -> ScriptedResponse:
        """Record one webhook delivery and answer with the next scripted status."""
        with self._lock:
            status = self._statuses.popleft() if self._statuses else self._default_status
            self._events.append(
                CapturedWebhook(
                    method=req.method,
                    path=req.path,
                    headers=dict(req.headers),
                    raw_body=req.body,
                    status_returned=status,
                    timestamp=time.time(),
                )
            )
        return ScriptedResponse.json(
            {"received": 200 <= status < 300, "status": status}, status=status
        )

    def verify_hmac(
        self,
        event: CapturedWebhook,
        secret: bytes | str,
        header: str = "X-Webhook-Signature",
    ) -> bool:
        """Verify an event's HMAC-SHA256 header against raw bytes in constant time.

        Accepts either raw hex digests or `sha256=<hex>` prefixes and delegates
        constant-time comparison to `penguin_pytest.api.contracts.WebhookVerifier`.
        """
        raw_sig = event.header(header)
        if not raw_sig:
            return False
        candidate = raw_sig.strip()
        if candidate.lower().startswith("sha256="):
            candidate = candidate[7:].strip()
        secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else secret
        verifier = WebhookVerifier(algorithm="HMAC-SHA256", secret=secret_bytes)
        return verifier.verify_signature(event.raw_body, candidate.lower())

    def assert_received(self, min_count: int = 1) -> list[CapturedWebhook]:
        """Assert at least `min_count` webhooks were captured and return them."""
        if isinstance(min_count, bool) or min_count < 1:
            raise ValueError(f"min_count must be >= 1, got {min_count!r}")
        captured = self.events
        if len(captured) < min_count:
            raise AssertionError(
                f"Expected at least {min_count} webhook event(s), got {len(captured)}"
            )
        return captured

    def wait_for(
        self,
        min_count: int = 1,
        *,
        timeout: float = 5.0,
        poll_interval: float = 0.02,
    ) -> list[CapturedWebhook]:
        """Poll captured webhook events until `min_count` arrive or timeout elapses."""
        deadline = time.monotonic() + timeout
        captured = self.events
        while len(captured) < min_count and time.monotonic() < deadline:
            time.sleep(poll_interval)
            captured = self.events
        return captured

    def assert_no_pii(
        self,
        extra_keys: Collection[str] = (),
        allow_keys: Collection[str] = (),
    ) -> int:
        """Assert every captured webhook payload is free of raw PII.

        Fails loudly if zero events were captured so an empty sink can never
        report a vacuous pass. Returns the total keys and values examined.
        """
        captured = self.assert_received(min_count=1)
        examined = 0
        for idx, event in enumerate(captured):
            try:
                payload: Any = event.json()
            except ValueError:
                payload = event.text()
            examined += assert_no_pii_leak(
                payload,
                extra_keys=extra_keys,
                allow_keys=allow_keys,
                context=f"webhook[{idx}]",
            )
        return examined

    def reset(self) -> None:
        """Clear all captured webhook events and queued response statuses."""
        with self._lock:
            self._events.clear()
            self._statuses.clear()
        self._http.reset()

    def start(self) -> MockWebhookSink:
        """Bind 127.0.0.1:0 and start listening for webhook deliveries."""
        self._http.start()
        return self

    def close(self) -> None:
        """Stop the loopback webhook receiver cleanly."""
        self._http.close()

    def __enter__(self) -> MockWebhookSink:
        """Start the webhook sink on entering a `with` block."""
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Shut down the webhook sink on exiting a `with` block."""
        self.close()
