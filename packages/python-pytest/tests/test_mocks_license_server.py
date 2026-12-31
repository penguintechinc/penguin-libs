"""Offline loopback tests for penguin_pytest.mocks.license_server."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
import uuid

import pytest

from penguin_pytest.api import DEFAULT_STATUTORY_RIGHTS
from penguin_pytest.mocks import OVERAGE_AXES, MockLicenseServer


def _req(
    url: str,
    *,
    method: str = "GET",
    body: object | None = None,
) -> tuple[int, dict[str, object]]:
    """Perform one loopback JSON request and return `(status, json_body)`."""
    encoded = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if encoded is not None else {}
    request = urllib.request.Request(url, data=encoded, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return int(exc.code), json.loads(exc.read().decode("utf-8"))


def test_entitlements_flags_overage_bypass_and_outage() -> None:
    """Exercise tiers, default-OFF flags, kill-switches, overage axes, and 503 outages."""
    with MockLicenseServer() as server:
        tenant_id = str(uuid.uuid4())
        st, ent = _req(f"{server.base_url}/api/v1/entitlements?tenant_id={tenant_id}")
        assert st == 200
        assert ent["tier"] == "free"
        assert ent["tier_rank"] == 0
        assert ent["tenant_id"] == tenant_id
        assert ent["statutory_rights"] == list(DEFAULT_STATUTORY_RIGHTS)
        overage = ent["overage"]
        assert isinstance(overage, dict)
        assert overage["node"]["policy"] == "burst"
        assert overage["seat"]["policy"] == "block"
        assert overage["team"]["policy"] == "block"

        # Unseen flags default OFF on both /decide and /flags.
        st, decide = _req(
            f"{server.base_url}/decide",
            method="POST",
            body={"flags": ["demo.feature-a", "demo.disable-cache"]},
        )
        assert st == 200
        assert decide["featureFlags"] == {"demo.feature-a": False, "demo.disable-cache": False}

        server.set_tier("enterprise")
        server.set_flag("demo.feature-a", True)
        server.set_flag("demo.disable-cache", True)

        st, flags_v2 = _req(
            f"{server.base_url}/flags",
            method="POST",
            body={"flags": ["demo.feature-a", "demo.unseen"]},
        )
        assert st == 200
        flag_map = flags_v2["flags"]
        assert isinstance(flag_map, dict)
        assert flag_map["demo.feature-a"]["enabled"] is True
        assert flag_map["demo.feature-a"]["reason"] == {"code": "mock_override"}
        assert flag_map["demo.unseen"]["enabled"] is False
        assert flag_map["demo.unseen"]["reason"] == {"code": "default_off"}

        # Node overage bursts freely while seat and paid-team overage block by default.
        st, node_ok = _req(
            f"{server.base_url}/api/v1/validate",
            method="POST",
            body={
                "domain": "api.penguintech.cloud",
                "flag": "demo.feature-a",
                "axis": "node",
                "current_count": 10,
                "limit": 5,
            },
        )
        assert st == 200
        assert node_ok["bypass_domain"] is True
        assert node_ok["flag_enabled"] is True
        assert node_ok["allowed"] is True
        assert node_ok["reason"] == "node_overage_burst_allowed"

        st, seat_blk = _req(
            f"{server.base_url}/api/v1/validate",
            method="POST",
            body={"axis": "seat", "current_count": 5, "limit": 5},
        )
        assert st == 200
        assert seat_blk["allowed"] is False
        assert seat_blk["reason"] == "seat_overage_blocked"

        st, seat_ok = _req(
            f"{server.base_url}/api/v1/validate",
            method="POST",
            body={"axis": "seat", "current_count": 2, "limit": 5},
        )
        assert st == 200
        assert seat_ok["allowed"] is True
        assert seat_ok["reason"] == "seat_within_limit"

        st, free_team = _req(
            f"{server.base_url}/api/v1/validate",
            method="POST",
            body={"axis": "team", "team_tier": "free", "current_count": 99, "limit": 0},
        )
        assert st == 200
        assert free_team["allowed"] is True
        assert free_team["reason"] == "team_free_never_blocked"

        st, bad_axis = _req(
            f"{server.base_url}/api/v1/validate",
            method="POST",
            body={"axis": "widget"},
        )
        assert st == 200
        assert bad_axis["allowed"] is False
        assert bad_axis["reason"] == "unknown_axis:widget"

        st, bare_val = _req(f"{server.base_url}/api/v1/validate")
        assert st == 200
        assert bare_val["reason"] == "entitlement_valid"

        # Toggle overage policies dynamically.
        server.set_overage("node", True)
        st, node_blk = _req(
            f"{server.base_url}/api/v1/validate",
            method="POST",
            body={"axis": "node", "current_count": 10, "limit": 5},
        )
        assert st == 200
        assert node_blk["allowed"] is False

        # Outage mode returns HTTP 503 on every endpoint.
        server.set_outage(True)
        for path in ("/api/v1/entitlements", "/api/v1/validate", "/decide", "/flags"):
            st, err = _req(f"{server.base_url}{path}")
            assert st == 503
            assert err["error"] == "license_server_unavailable"

        server.reset()
        assert server.requests == []
        st, reset_ent = _req(f"{server.base_url}/api/v1/entitlements")
        assert st == 200
        assert reset_ent["tier"] == "free"
        assert reset_ent["flags"] == {}
        assert tuple(OVERAGE_AXES) == ("node", "seat", "team")


def test_license_server_validation_and_malformed_body() -> None:
    """Reject invalid tiers/flags/axes and tolerate non-JSON query payloads."""
    with pytest.raises(ValueError, match="Unknown license tier"):
        MockLicenseServer(tier="platinum")

    with MockLicenseServer() as server:
        with pytest.raises(ValueError, match="Unknown license tier"):
            server.set_tier("invalid")
        with pytest.raises(ValueError, match="flag key"):
            server.set_flag("   ", True)
        with pytest.raises(ValueError, match="Unknown overage axis"):
            server.set_overage("cpu", True)

        raw_req = urllib.request.Request(
            f"{server.base_url}/decide",
            data=b"not-json",
            headers={"Content-Type": "text/plain"},
            method="POST",
        )
        with urllib.request.urlopen(raw_req, timeout=5) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["featureFlags"] == {}
