"""Loopback mock license and PostHog feature-flag server for client tests.

Simulates free/professional/enterprise tiers, default-OFF feature flags with
`disable-*` opt-out kill-switches, node-burst vs seat/team-block overage
policies, hardcoded bypass domains, and HTTP 503 outage toggles.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from typing import Any

from penguin_pytest.api.licensing import (
    DEFAULT_STATUTORY_RIGHTS,
    LICENSE_TIERS,
    TIER_RANK,
    is_license_bypass_domain,
)
from penguin_pytest.mocks.http_server import (
    RecordedRequest,
    ScriptedHttpServer,
    ScriptedResponse,
)

OVERAGE_AXES: tuple[str, ...] = ("node", "seat", "team")


def _extract_params(req: RecordedRequest) -> dict[str, Any]:
    """Merge URL query params with an optional JSON object request body."""
    merged: dict[str, Any] = {k: vals[0] for k, vals in req.query.items() if vals}
    if req.body:
        try:
            decoded = req.json()
        except ValueError:
            return merged
        if isinstance(decoded, Mapping):
            merged.update(decoded)
    return merged


class MockLicenseServer:
    """Context-managed loopback mock for `license.penguintech.io` and PostHog flags.

    Reuses canonical tier definitions and bypass-domain matching from
    `penguin_pytest.api.licensing` so contract tests never drift from policy.
    """

    def __init__(
        self,
        *,
        tier: str = "free",
        flags: Mapping[str, bool] | None = None,
        outage: bool = False,
    ) -> None:
        """Initialize mock license tier, flags, overage defaults, and outage state."""
        if tier not in TIER_RANK:
            allowed = ", ".join(LICENSE_TIERS)
            raise ValueError(f"Unknown license tier {tier!r}; expected one of {allowed}")
        self._lock = threading.Lock()
        self._tier = tier
        self._flags: dict[str, bool] = {str(k): bool(v) for k, v in (flags or {}).items()}
        self._overage_blocked: dict[str, bool] = {
            "node": False,
            "seat": True,
            "team": True,
        }
        self._outage = bool(outage)
        self._http = ScriptedHttpServer()
        self._register_routes()

    def _register_routes(self) -> None:
        """Register entitlement, validation, and PostHog flag endpoints."""
        for method in ("GET", "POST"):
            self._http.register_handler(method, "/api/v1/entitlements", self._handle_entitlements)
            self._http.register_handler(method, "/api/v1/validate", self._handle_validate)
            self._http.register_handler(method, "/decide", self._handle_decide)
            self._http.register_handler(method, "/flags", self._handle_flags)

    @property
    def base_url(self) -> str:
        """Return the running server base URL."""
        return self._http.base_url

    @property
    def requests(self) -> list[RecordedRequest]:
        """Return a copied list of requests captured by the mock license server."""
        return self._http.requests

    def set_tier(self, tier: str) -> None:
        """Update the active license tier (`free`, `professional`, or `enterprise`)."""
        if tier not in TIER_RANK:
            allowed = ", ".join(LICENSE_TIERS)
            raise ValueError(f"Unknown license tier {tier!r}; expected one of {allowed}")
        with self._lock:
            self._tier = tier

    def set_flag(self, key: str, enabled: bool) -> None:
        """Set a PostHog flag override (unseen flags remain defaulted OFF)."""
        flag_key = key.strip()
        if not flag_key:
            raise ValueError("flag key must not be empty")
        with self._lock:
            self._flags[flag_key] = bool(enabled)

    def set_overage(self, axis: str, blocked: bool) -> None:
        """Toggle whether overage on `node`, `seat`, or `team` is blocked."""
        norm = axis.strip().lower()
        if norm not in OVERAGE_AXES:
            allowed = ", ".join(OVERAGE_AXES)
            raise ValueError(f"Unknown overage axis {axis!r}; expected one of {allowed}")
        with self._lock:
            self._overage_blocked[norm] = bool(blocked)

    def set_outage(self, enabled: bool) -> None:
        """Enable or disable simulated HTTP 503 outages across all endpoints."""
        with self._lock:
            self._outage = bool(enabled)

    def reset(self) -> None:
        """Clear recorded requests and restore default free/OFF/no-outage state."""
        with self._lock:
            self._tier = "free"
            self._flags.clear()
            self._overage_blocked = {"node": False, "seat": True, "team": True}
            self._outage = False
        self._http.reset()

    def _outage_response(self) -> ScriptedResponse | None:
        """Return a 503 outage payload when outage simulation is active."""
        with self._lock:
            if not self._outage:
                return None
        return ScriptedResponse.json(
            {"error": "license_server_unavailable", "message": "simulated outage"},
            status=503,
        )

    def _snapshot_state(self) -> tuple[str, dict[str, bool], dict[str, bool]]:
        """Read tier, flags, and overage settings atomically under lock."""
        with self._lock:
            return self._tier, dict(self._flags), dict(self._overage_blocked)

    def _handle_entitlements(self, req: RecordedRequest) -> ScriptedResponse:
        """Serve tenant entitlement details, statutory rights, and overage policies."""
        outage = self._outage_response()
        if outage is not None:
            return outage
        params = _extract_params(req)
        tier, flags, overage = self._snapshot_state()
        return ScriptedResponse.json(
            {
                "tier": tier,
                "tier_rank": TIER_RANK[tier],
                "tenant_id": params.get("tenant_id"),
                "valid": True,
                "flags": flags,
                "overage": {
                    axis: {
                        "blocked": overage[axis],
                        "policy": "block" if overage[axis] else "burst",
                    }
                    for axis in OVERAGE_AXES
                },
                "statutory_rights": list(DEFAULT_STATUTORY_RIGHTS),
                "issued_at": int(time.time()),
            }
        )

    def _evaluate_overage(
        self,
        params: Mapping[str, Any],
        overage: Mapping[str, bool],
    ) -> tuple[bool, str]:
        """Evaluate whether a requested metered allocation is allowed or blocked."""
        raw_axis = params.get("axis")
        if raw_axis is None:
            return True, "entitlement_valid"
        axis = str(raw_axis).strip().lower()
        if axis not in OVERAGE_AXES:
            return False, f"unknown_axis:{axis}"
        team_tier = str(params.get("team_tier", "")).strip().lower()
        if axis == "team" and team_tier == "free":
            return True, "team_free_never_blocked"
        current_count = params.get("current_count")
        limit = params.get("limit")
        at_or_over = (
            isinstance(current_count, int)
            and not isinstance(current_count, bool)
            and isinstance(limit, int)
            and not isinstance(limit, bool)
            and current_count >= limit
        )
        if at_or_over and overage[axis]:
            return False, f"{axis}_overage_blocked"
        if at_or_over and not overage[axis]:
            return True, f"{axis}_overage_burst_allowed"
        return True, f"{axis}_within_limit"

    def _handle_validate(self, req: RecordedRequest) -> ScriptedResponse:
        """Validate domain bypass, requested flag state, and overage admission."""
        outage = self._outage_response()
        if outage is not None:
            return outage
        params = _extract_params(req)
        tier, flags, overage = self._snapshot_state()
        domain = str(params.get("domain", ""))
        bypass = is_license_bypass_domain(domain) if domain else False
        allowed, reason = self._evaluate_overage(params, overage)
        requested_flag = params.get("flag")
        flag_state = flags.get(str(requested_flag), False) if requested_flag is not None else None
        return ScriptedResponse.json(
            {
                "valid": True,
                "allowed": allowed,
                "reason": reason,
                "tier": tier,
                "bypass_domain": bypass,
                "flag_enabled": flag_state,
                "flags": flags,
                "overage_blocked": overage,
            }
        )

    def _resolve_flags(self, params: Mapping[str, Any]) -> dict[str, bool]:
        """Resolve configured overrides plus default-OFF entries for requested flags."""
        _, flags, _ = self._snapshot_state()
        requested = params.get("flags")
        if isinstance(requested, list):
            for key in requested:
                key_str = str(key)
                if key_str not in flags:
                    flags[key_str] = False
        return flags

    def _handle_decide(self, req: RecordedRequest) -> ScriptedResponse:
        """Serve PostHog `/decide` feature-flag payloads (unseen flags default OFF)."""
        outage = self._outage_response()
        if outage is not None:
            return outage
        resolved = self._resolve_flags(_extract_params(req))
        return ScriptedResponse.json(
            {
                "config": {"enable_collect_everything": False},
                "featureFlags": resolved,
                "featureFlagPayloads": {},
                "errorsWhileComputingFlags": False,
            }
        )

    def _handle_flags(self, req: RecordedRequest) -> ScriptedResponse:
        """Serve PostHog `/flags` v2 payloads while retaining `featureFlags` compat."""
        outage = self._outage_response()
        if outage is not None:
            return outage
        _, overrides, _ = self._snapshot_state()
        resolved = self._resolve_flags(_extract_params(req))
        flag_entries = {
            key: {
                "key": key,
                "enabled": enabled,
                "variant": None,
                "reason": {"code": "mock_override" if key in overrides else "default_off"},
            }
            for key, enabled in resolved.items()
        }
        return ScriptedResponse.json(
            {
                "flags": flag_entries,
                "featureFlags": resolved,
                "errorsWhileComputingFlags": False,
            }
        )

    def start(self) -> MockLicenseServer:
        """Bind 127.0.0.1:0 and start serving mock license/flag responses."""
        self._http.start()
        return self

    def close(self) -> None:
        """Stop the mock license server cleanly."""
        self._http.close()

    def __enter__(self) -> MockLicenseServer:
        """Start the server on entering a `with` block."""
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Stop the server on exiting a `with` block."""
        self.close()
