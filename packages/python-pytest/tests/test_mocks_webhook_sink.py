"""Offline loopback tests for penguin_pytest.mocks.webhook_sink."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import urllib.error
import urllib.request
import uuid

import pytest

from penguin_pytest.mocks import MockWebhookSink


def _send_webhook(
    url: str,
    body: bytes,
    *,
    headers: dict[str, str] | None = None,
    method: str = "POST",
) -> tuple[int, dict[str, object]]:
    """Deliver a raw webhook request to the loopback receiver."""
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return int(exc.code), json.loads(exc.read().decode("utf-8"))


def test_webhook_capture_retry_sequence_hmac_and_pii_checks() -> None:
    """Verify retry status scripting, constant-time HMAC, and PII scanning."""
    signing_key = secrets.token_bytes(32)
    with MockWebhookSink(path="hooks/events/") as sink:
        assert sink.url == f"{sink.base_url}/hooks/events"
        sink.set_response_sequence([500, 429, 202])

        payload = json.dumps(
            {
                "event_id": str(uuid.uuid4()),
                "tenant_id": str(uuid.uuid4()),
                "kind": "node.enrolled",
            }
        ).encode("utf-8")
        sig = hmac.new(signing_key, payload, hashlib.sha256).hexdigest()

        assert _send_webhook(sink.url, payload, headers={"X-Webhook-Signature": sig})[0] == 500
        assert (
            _send_webhook(
                sink.url,
                payload,
                headers={"X-Webhook-Signature": f"sha256={sig}"},
            )[0]
            == 429
        )
        st, body = _send_webhook(
            sink.url,
            payload,
            headers={"X-Webhook-Signature": sig.upper()},
            method="PUT",
        )
        assert st == 202
        assert body["received"] is True

        # Fourth call falls back to default 200 status.
        assert _send_webhook(sink.url, b"plain text event")[0] == 200

        events = sink.wait_for(min_count=4, timeout=1.0)
        assert len(events) == 4
        assert sink.assert_received(min_count=4)
        assert events[0].status_returned == 500
        assert events[0].json()["kind"] == "node.enrolled"
        assert events[3].text() == "plain text event"

        assert sink.verify_hmac(events[0], signing_key) is True
        assert sink.verify_hmac(events[1], signing_key.decode("latin-1").encode("latin-1")) is True
        assert sink.verify_hmac(events[2], signing_key) is True
        assert sink.verify_hmac(events[0], b"wrong-key") is False
        assert sink.verify_hmac(events[3], signing_key) is False
        assert sink.verify_hmac(events[0], "str-key") is False

        examined = sink.assert_no_pii()
        assert examined >= 4

        sink.reset()
        assert sink.events == []


def test_webhook_pii_failure_and_validation_guards() -> None:
    """Fail loudly on empty sink, leaked PII, and invalid constructor/status args."""
    with pytest.raises(ValueError, match="default_status"):
        MockWebhookSink(default_status=99)

    with MockWebhookSink() as sink:
        with pytest.raises(ValueError, match="statuses"):
            sink.set_response_sequence([])
        with pytest.raises(ValueError, match="Invalid webhook HTTP status"):
            sink.set_response_sequence([True])
        with pytest.raises(ValueError, match="min_count"):
            sink.assert_received(min_count=0)
        with pytest.raises(AssertionError, match="at least 1"):
            sink.assert_received()
        with pytest.raises(AssertionError, match="at least 1"):
            sink.assert_no_pii()

        leaky = json.dumps({"email": "alice@example.com"}).encode("utf-8")
        _send_webhook(sink.url, leaky)
        with pytest.raises(AssertionError, match="PII leak"):
            sink.assert_no_pii()

        assert sink.assert_no_pii(allow_keys=("email",)) >= 1
        assert sink.wait_for(min_count=5, timeout=0.05, poll_interval=0.01)
