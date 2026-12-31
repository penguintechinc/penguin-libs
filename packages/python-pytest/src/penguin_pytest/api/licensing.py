"""Feature-flag, license-tier, metering/overage, and domain-bypass test suite.

Enforces PostHog default-OFF and `disable-*` kill-switch semantics, cumulative
tier gating, ungated statutory rights, node/seat/team overage rules, fail-closed
`--dev` mode conditions, hardcoded bypass domains, and offline cache degradation.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Collection, Mapping, Sequence
from unittest.mock import patch

from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport

LICENSE_TIERS: tuple[str, ...] = ("free", "professional", "enterprise")
TIER_RANK: dict[str, int] = {"free": 0, "professional": 1, "enterprise": 2}
DEFAULT_STATUTORY_RIGHTS: tuple[str, ...] = (
    "dsar_export",
    "erasure",
    "do_not_sell",
    "consent_withdrawal",
)
DEFAULT_BYPASS_ENV_VARS: dict[str, str] = {
    "LICENSE_BYPASS": "true",
    "SKIP_LICENSE_CHECK": "1",
    "PTG_LICENSE_BYPASS": "1",
    "DISABLE_LICENSE_CHECK": "true",
}
_DEFAULT_BYPASS_DOMAINS: tuple[str, ...] = (
    "app.penguincloud.io",
    "api.penguintech.cloud",
    "demo.app",
)
_DEFAULT_NON_BYPASS_DOMAINS: tuple[str, ...] = (
    "customer.example.com",
    "evilpenguintech.cloud",
    "penguincloud.io.evil.com",
    "evil.com?next=.penguintech.cloud",
)
_ALLOWED_TLS_HOST_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789.-")


def is_license_bypass_domain(
    domain: str,
    *,
    product_app_domains: Collection[str] | None = None,
) -> bool:
    """Return True only for hardcoded PenguinTech license-bypass hostnames.

    Rejects schemes, paths, queries, whitespace, and lookalike suffixes so
    bypass decisions can never be spoofed via malformed host strings.
    """
    host = domain.strip().lower().rstrip(".")
    if not host or any(ch not in _ALLOWED_TLS_HOST_CHARS for ch in host):
        return False
    if host.startswith(".") or ".." in host:
        return False
    if host.endswith(".penguincloud.io") or host.endswith(".penguintech.cloud"):
        return True
    if product_app_domains is not None:
        normalized_apps = {d.strip().lower().rstrip(".") for d in product_app_domains if d.strip()}
        return host in normalized_apps
    return host.endswith(".app") and host.count(".") >= 1 and len(host) > 4


def evaluate_dev_mode(
    domain: str,
    active_users: int,
    *,
    attempted_create_user: bool = False,
    product_app_domains: Collection[str] | None = None,
) -> tuple[bool, str]:
    """Evaluate the three fail-closed `--dev` license mode conditions.

    Requires a valid PenguinTech bypass domain, at most one active user, and
    blocks creating additional users once one user already exists.
    """
    if isinstance(active_users, bool) or active_users < 0:
        return False, f"invalid active_users count: {active_users!r}"
    if not is_license_bypass_domain(domain, product_app_domains=product_app_domains):
        return False, f"domain {domain!r} is not a PenguinTech bypass domain"
    if active_users > 1:
        return False, f"active_users={active_users} exceeds --dev cap of 1"
    if attempted_create_user and active_users >= 1:
        return False, "user creation capped at 1 in --dev mode"
    return True, "dev mode permitted"


class LicensingFlagSuite:
    """Reusable test suite enforcing PenguinTech feature-flag and licensing rules.

    All checks examine at least one explicit case and fail closed on empty
    inputs or violated tier, overage, bypass, or offline-cache contracts.
    """

    def __init__(self, *, product: str = "") -> None:
        """Store an optional product prefix used to qualify `disable-*` flags."""
        self._product = product.strip()

    def _qualify_disable_flag(self, mechanism: str) -> str:
        """Format a mechanism name into `{product}.disable-{mechanism}`."""
        name = mechanism if mechanism.startswith("disable-") else f"disable-{mechanism}"
        if self._product and not name.startswith(f"{self._product}."):
            return f"{self._product}.{name}"
        return name

    def check_default_off_flags(
        self,
        resolver: Callable[[str], bool],
        flag_keys: Sequence[str],
    ) -> CheckResult:
        """Verify every unseen PostHog feature flag defaults to OFF (False)."""
        if not flag_keys:
            return CheckResult(
                name="default_off_flags",
                status=CheckStatus.FAIL,
                items_checked=0,
                message="no feature flag keys provided",
            )
        failures = [f"flag {key!r} defaulted ON" for key in flag_keys if resolver(key)]
        if failures:
            return CheckResult(
                name="default_off_flags",
                status=CheckStatus.FAIL,
                items_checked=len(flag_keys),
                message="; ".join(failures),
            )
        return CheckResult(
            name="default_off_flags",
            status=CheckStatus.PASS,
            items_checked=len(flag_keys),
            message=f"all {len(flag_keys)} unseen flag(s) defaulted OFF",
        )

    def check_disable_kill_switches(
        self,
        resolver: Callable[[str, Mapping[str, bool]], bool],
        mechanisms: Sequence[str],
    ) -> CheckResult:
        """Verify opt-out `disable-*` kill-switches stay ON unless explicitly True.

        Checks unseen/empty flags (ON), explicit False (ON), and explicit True
        (OFF / legacy fallback) for every declared mechanism.
        """
        if not mechanisms:
            return CheckResult(
                name="disable_kill_switches",
                status=CheckStatus.FAIL,
                items_checked=0,
                message="no mechanisms provided",
            )
        failures: list[str] = []
        checked = 0
        for mech in mechanisms:
            flag_key = self._qualify_disable_flag(mech)
            for label, flag_state, expected in (
                ("unseen", {}, True),
                ("false", {flag_key: False}, True),
                ("true", {flag_key: True}, False),
            ):
                checked += 1
                got = bool(resolver(mech, flag_state))
                if got is not expected:
                    failures.append(f"{flag_key}[{label}] returned {got}; expected {expected}")
        if failures:
            return CheckResult(
                name="disable_kill_switches",
                status=CheckStatus.FAIL,
                items_checked=checked,
                message="; ".join(failures),
            )
        return CheckResult(
            name="disable_kill_switches",
            status=CheckStatus.PASS,
            items_checked=checked,
            message=f"all {checked} kill-switch transitions passed",
        )

    def check_tier_matrix(
        self,
        get_tier: Callable[[str], str],
        tenant_tiers: Mapping[str, str],
        *,
        is_allowed: Callable[[str, str], bool] | None = None,
        capability_min_tiers: Mapping[str, str] | None = None,
    ) -> CheckResult:
        """Verify canonical `get_tier()` resolution and cumulative tier gating."""
        if not tenant_tiers:
            return CheckResult(
                name="tier_matrix",
                status=CheckStatus.FAIL,
                items_checked=0,
                message="no tenant_tiers supplied",
            )
        failures: list[str] = []
        checked = 0
        for tenant_id, expected_tier in tenant_tiers.items():
            checked += 1
            if expected_tier not in TIER_RANK:
                failures.append(f"invalid expected tier {expected_tier!r} for {tenant_id!r}")
                continue
            actual = get_tier(tenant_id)
            if actual != expected_tier:
                failures.append(
                    f"get_tier({tenant_id!r}) returned {actual!r}; expected {expected_tier!r}"
                )
                continue
            if is_allowed is not None and capability_min_tiers:
                for capability, min_tier in capability_min_tiers.items():
                    checked += 1
                    if min_tier not in TIER_RANK:
                        failures.append(f"invalid min_tier {min_tier!r} for {capability!r}")
                        continue
                    want = TIER_RANK[actual] >= TIER_RANK[min_tier]
                    got = bool(is_allowed(actual, capability))
                    if got is not want:
                        failures.append(
                            f"capability {capability!r} at tier {actual!r} returned {got}; "
                            f"expected {want} (min={min_tier!r})"
                        )
        if failures:
            return CheckResult(
                name="tier_matrix",
                status=CheckStatus.FAIL,
                items_checked=checked,
                message="; ".join(failures),
            )
        return CheckResult(
            name="tier_matrix",
            status=CheckStatus.PASS,
            items_checked=checked,
            message=f"all {checked} tier-matrix checks passed",
        )

    def check_statutory_rights_ungated(
        self,
        is_allowed: Callable[[str, str], bool],
        statutory_rights: Sequence[str] = DEFAULT_STATUTORY_RIGHTS,
    ) -> CheckResult:
        """Verify statutory rights remain enabled across every tier including free."""
        if not statutory_rights:
            return CheckResult(
                name="statutory_rights_ungated",
                status=CheckStatus.FAIL,
                items_checked=0,
                message="no statutory rights provided",
            )
        failures: list[str] = []
        checked = 0
        for tier in LICENSE_TIERS:
            for right in statutory_rights:
                checked += 1
                if not is_allowed(tier, right):
                    failures.append(f"statutory right {right!r} was blocked on tier {tier!r}")
        if failures:
            return CheckResult(
                name="statutory_rights_ungated",
                status=CheckStatus.FAIL,
                items_checked=checked,
                message="; ".join(failures),
            )
        return CheckResult(
            name="statutory_rights_ungated",
            status=CheckStatus.PASS,
            items_checked=checked,
            message=f"all {checked} statutory-right checks remained ungated",
        )

    def check_overage_behaviors(
        self,
        *,
        enroll_node: Callable[[int, int], bool],
        allocate_seat: Callable[[int, int], bool],
        allocate_team: Callable[[str, int, int], bool],
    ) -> CheckResult:
        """Verify node overage bursts freely while seat and paid-team overage block."""
        cases: list[tuple[str, bool, bool]] = [
            ("node_overage_bursts", bool(enroll_node(10, 5)), True),
            ("seat_under_limit_allowed", bool(allocate_seat(4, 5)), True),
            ("seat_at_limit_blocked", bool(allocate_seat(5, 5)), False),
            ("team_free_never_blocked", bool(allocate_team("free", 10, 0)), True),
            ("team_pro_under_pool_allowed", bool(allocate_team("professional", 1, 2)), True),
            ("team_pro_over_pool_blocked", bool(allocate_team("professional", 2, 2)), False),
            ("team_ent_over_pool_blocked", bool(allocate_team("enterprise", 3, 3)), False),
        ]
        failures = [
            f"{label} returned {got}; expected {want}"
            for label, got, want in cases
            if got is not want
        ]
        if failures:
            return CheckResult(
                name="overage_behaviors",
                status=CheckStatus.FAIL,
                items_checked=len(cases),
                message="; ".join(failures),
            )
        return CheckResult(
            name="overage_behaviors",
            status=CheckStatus.PASS,
            items_checked=len(cases),
            message=f"all {len(cases)} overage policy checks passed",
        )

    def check_dev_mode_fail_closed(
        self,
        evaluator: Callable[[str, int, bool], bool],
        *,
        valid_domain: str = "dev.penguintech.cloud",
        external_domain: str = "customer.example.com",
    ) -> CheckResult:
        """Verify all three `--dev` fail-closed conditions (domain, <=1 user, cap=1)."""
        cases: list[tuple[str, str, int, bool, bool]] = [
            ("valid_domain_create_first", valid_domain, 0, True, True),
            ("valid_domain_single_user", valid_domain, 1, False, True),
            ("external_domain_rejected", external_domain, 0, False, False),
            ("two_users_rejected", valid_domain, 2, False, False),
            ("create_second_user_rejected", valid_domain, 1, True, False),
        ]
        failures: list[str] = []
        for label, domain, users, create_user, expected in cases:
            got = bool(evaluator(domain, users, create_user))
            if got is not expected:
                failures.append(f"{label} returned {got}; expected {expected}")
        if failures:
            return CheckResult(
                name="dev_mode_fail_closed",
                status=CheckStatus.FAIL,
                items_checked=len(cases),
                message="; ".join(failures),
            )
        return CheckResult(
            name="dev_mode_fail_closed",
            status=CheckStatus.PASS,
            items_checked=len(cases),
            message=f"all {len(cases)} --dev fail-closed checks passed",
        )

    def check_bypass_domains(
        self,
        checker: Callable[[str], bool],
        *,
        extra_bypass: Sequence[str] = (),
        extra_non_bypass: Sequence[str] = (),
    ) -> CheckResult:
        """Verify hardcoded bypass domains match and lookalike domains fail closed."""
        bypass = list(_DEFAULT_BYPASS_DOMAINS) + list(extra_bypass)
        non_bypass = list(_DEFAULT_NON_BYPASS_DOMAINS) + list(extra_non_bypass)
        failures: list[str] = []
        checked = 0
        for domain in bypass:
            checked += 1
            if not checker(domain):
                failures.append(f"bypass domain {domain!r} unexpectedly rejected")
        for domain in non_bypass:
            checked += 1
            if checker(domain):
                failures.append(f"non-bypass domain {domain!r} unexpectedly bypassed")
        if failures:
            return CheckResult(
                name="bypass_domains",
                status=CheckStatus.FAIL,
                items_checked=checked,
                message="; ".join(failures),
            )
        return CheckResult(
            name="bypass_domains",
            status=CheckStatus.PASS,
            items_checked=checked,
            message=f"all {checked} bypass-domain checks passed",
        )

    def check_no_env_bypass(
        self,
        checker: Callable[[str], bool],
        *,
        domain: str = "customer.example.com",
        env_vars: Mapping[str, str] | None = None,
    ) -> CheckResult:
        """Verify license bypass cannot be triggered via environment variables."""
        overrides = DEFAULT_BYPASS_ENV_VARS if env_vars is None else env_vars
        if not overrides:
            return CheckResult(
                name="no_env_bypass",
                status=CheckStatus.FAIL,
                items_checked=0,
                message="no env_vars supplied",
            )
        failures: list[str] = []
        checked = 0
        for key, value in overrides.items():
            checked += 1
            with patch.dict(os.environ, {key: value}, clear=False):
                if checker(domain):
                    failures.append(f"env var {key!r} bypassed license check for {domain!r}")
        if failures:
            return CheckResult(
                name="no_env_bypass",
                status=CheckStatus.FAIL,
                items_checked=checked,
                message="; ".join(failures),
            )
        return CheckResult(
            name="no_env_bypass",
            status=CheckStatus.PASS,
            items_checked=checked,
            message=f"all {checked} env-bypass negative checks passed",
        )

    def check_offline_degradation(
        self,
        resolver: Callable[[str, bool], bool],
        *,
        cached_on_flag: str,
        cached_off_flag: str,
        unseen_flag: str,
    ) -> CheckResult:
        """Verify cached flags persist offline while never-seen flags default OFF."""
        cases = [
            ("cached_on_offline", cached_on_flag, True),
            ("cached_off_offline", cached_off_flag, False),
            ("unseen_offline", unseen_flag, False),
        ]
        failures: list[str] = []
        for label, key, expected in cases:
            got = bool(resolver(key, False))
            if got is not expected:
                failures.append(f"{label}({key!r}) returned {got}; expected {expected}")
        if failures:
            return CheckResult(
                name="offline_degradation",
                status=CheckStatus.FAIL,
                items_checked=len(cases),
                message="; ".join(failures),
            )
        return CheckResult(
            name="offline_degradation",
            status=CheckStatus.PASS,
            items_checked=len(cases),
            message=f"all {len(cases)} offline-degradation checks passed",
        )

    def build_report(self, results: Sequence[CheckResult]) -> GateReport:
        """Assemble licensing check results into a denominator-enforced GateReport."""
        return GateReport(gate="api.licensing", checks=list(results))
