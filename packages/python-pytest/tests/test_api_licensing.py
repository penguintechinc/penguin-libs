"""Offline tests for LicensingFlagSuite, bypass domains, and --dev fail-closed rules."""

from __future__ import annotations

import os
from collections.abc import Mapping

from penguin_pytest.api import (
    DEFAULT_STATUTORY_RIGHTS,
    TIER_RANK,
    LicensingFlagSuite,
    evaluate_dev_mode,
    is_license_bypass_domain,
)
from penguin_pytest.core import CheckStatus


def test_bypass_domains_and_dev_mode_policy() -> None:
    assert is_license_bypass_domain("app.penguincloud.io") is True
    assert is_license_bypass_domain("api.penguintech.cloud.") is True
    assert is_license_bypass_domain("waddles.app") is True
    assert is_license_bypass_domain("waddles.app", product_app_domains=("waddles.app",)) is True
    assert is_license_bypass_domain("other.app", product_app_domains=("waddles.app",)) is False
    assert is_license_bypass_domain("https://app.penguintech.cloud") is False
    assert is_license_bypass_domain(".penguincloud.io") is False
    assert is_license_bypass_domain("a..penguincloud.io") is False
    assert is_license_bypass_domain("evilpenguintech.cloud") is False
    assert is_license_bypass_domain("") is False

    assert evaluate_dev_mode("dev.penguintech.cloud", 0, attempted_create_user=True)[0] is True
    assert evaluate_dev_mode("dev.penguintech.cloud", 1, attempted_create_user=False)[0] is True
    assert evaluate_dev_mode("dev.penguintech.cloud", 1, attempted_create_user=True)[0] is False
    assert evaluate_dev_mode("dev.penguintech.cloud", 2)[0] is False
    assert evaluate_dev_mode("customer.example.com", 0)[0] is False
    assert evaluate_dev_mode("dev.penguintech.cloud", -1)[0] is False
    assert evaluate_dev_mode("dev.penguintech.cloud", True)[0] is False


def test_licensing_suite_all_passing() -> None:
    suite = LicensingFlagSuite(product="waddles")
    capability_mins = {"sso": "enterprise", "oauth_google": "professional", "core": "free"}

    def kill_switch(mech: str, flags: Mapping[str, bool]) -> bool:
        return not flags.get(f"waddles.disable-{mech}", False)

    def is_allowed(tier: str, capability: str) -> bool:
        if capability in DEFAULT_STATUTORY_RIGHTS:
            return True
        return TIER_RANK[tier] >= TIER_RANK[capability_mins[capability]]

    cache = {"cached_on": True, "cached_off": False}
    results = [
        suite.check_default_off_flags(lambda _k: False, ["waddles.new_ui", "waddles.ai"]),
        suite.check_disable_kill_switches(kill_switch, ["oidc", "audit"]),
        suite.check_tier_matrix(
            {"t-free": "free", "t-pro": "professional", "t-ent": "enterprise"}.__getitem__,
            {"t-free": "free", "t-pro": "professional", "t-ent": "enterprise"},
            is_allowed=is_allowed,
            capability_min_tiers=capability_mins,
        ),
        suite.check_statutory_rights_ungated(is_allowed),
        suite.check_overage_behaviors(
            enroll_node=lambda used, limit: True,
            allocate_seat=lambda used, limit: used < limit,
            allocate_team=lambda tier, used, limit: tier == "free" or used < limit,
        ),
        suite.check_dev_mode_fail_closed(
            lambda domain, users, create: evaluate_dev_mode(
                domain,
                users,
                attempted_create_user=create,
            )[0]
        ),
        suite.check_bypass_domains(is_license_bypass_domain),
        suite.check_no_env_bypass(is_license_bypass_domain),
        suite.check_offline_degradation(
            lambda key, online: False if not online and key not in cache else cache.get(key, False),
            cached_on_flag="cached_on",
            cached_off_flag="cached_off",
            unseen_flag="never_seen",
        ),
    ]
    report = suite.build_report(results)
    assert report.passed is True
    assert report.total_items_checked == 58


def test_licensing_suite_failure_and_empty_branches() -> None:
    suite = LicensingFlagSuite(product="elder")
    assert suite.check_default_off_flags(lambda _k: False, []).status is CheckStatus.FAIL
    assert suite.check_default_off_flags(lambda _k: True, ["f1"]).status is CheckStatus.FAIL

    assert suite.check_disable_kill_switches(lambda _m, _f: True, []).status is CheckStatus.FAIL
    assert (
        suite.check_disable_kill_switches(lambda _m, _f: False, ["oidc"]).status is CheckStatus.FAIL
    )

    assert suite.check_tier_matrix(lambda _t: "free", {}).status is CheckStatus.FAIL
    bad_tier = suite.check_tier_matrix(
        lambda _t: "free",
        {"t1": "ultra", "t2": "professional"},
    )
    assert bad_tier.status is CheckStatus.FAIL
    bad_cap = suite.check_tier_matrix(
        lambda _t: "free",
        {"t1": "free"},
        is_allowed=lambda _t, _c: True,
        capability_min_tiers={"sso": "enterprise", "bogus": "platinum"},
    )
    assert bad_cap.status is CheckStatus.FAIL

    assert suite.check_statutory_rights_ungated(lambda _t, _r: True, ()).status is CheckStatus.FAIL
    assert (
        suite.check_statutory_rights_ungated(lambda tier, _r: tier != "free").status
        is CheckStatus.FAIL
    )

    bad_overage = suite.check_overage_behaviors(
        enroll_node=lambda used, limit: used < limit,
        allocate_seat=lambda used, limit: True,
        allocate_team=lambda tier, used, limit: False,
    )
    assert bad_overage.status is CheckStatus.FAIL

    assert suite.check_dev_mode_fail_closed(lambda _d, _u, _c: True).status is CheckStatus.FAIL
    assert suite.check_bypass_domains(lambda _d: True).status is CheckStatus.FAIL
    assert suite.check_bypass_domains(lambda _d: False).status is CheckStatus.FAIL

    assert (
        suite.check_no_env_bypass(is_license_bypass_domain, env_vars={}).status is CheckStatus.FAIL
    )
    assert (
        suite.check_no_env_bypass(lambda _d: os.environ.get("LICENSE_BYPASS") == "true").status
        is CheckStatus.FAIL
    )
    assert (
        suite.check_offline_degradation(
            lambda _k, _online: True,
            cached_on_flag="on",
            cached_off_flag="off",
            unseen_flag="unseen",
        ).status
        is CheckStatus.FAIL
    )
