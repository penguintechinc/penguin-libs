"""Unit tests for built-in repository profiles and YAML rendering."""

from __future__ import annotations

from pathlib import Path

import pytest

from penguin_pytest.core.config import load_config
from penguin_pytest.core.profiles import (
    PROFILES,
    STANDARD_SUITE_IDS,
    RepoProfile,
    get_profile,
    list_profiles,
    render_profile_yaml,
)


def test_standard_suite_ids_are_unique_and_canonical() -> None:
    """Confirm all 16 canonical suite IDs are declared without duplicates."""
    assert len(STANDARD_SUITE_IDS) == 16
    assert len(set(STANDARD_SUITE_IDS)) == 16
    assert "repo_hygiene" in STANDARD_SUITE_IDS
    assert "coverage" in STANDARD_SUITE_IDS


def test_builtin_profiles_complete_and_valid() -> None:
    """Verify all 7 built-in profiles exist and reference only valid suite IDs."""
    expected = {
        "quart-service",
        "rust-daemon",
        "go-service",
        "flutter-app",
        "static-site",
        "library",
        "admin-ops",
    }
    assert set(PROFILES.keys()) == expected
    profiles = list_profiles()
    assert len(profiles) == 7
    for profile in profiles:
        assert get_profile(profile.name) is profile
        assert set(profile.required_suites) <= set(STANDARD_SUITE_IDS)
        assert set(profile.optional_suites) <= set(STANDARD_SUITE_IDS)
        assert not (set(profile.required_suites) & set(profile.optional_suites))


def test_get_profile_unknown_raises_key_error() -> None:
    """Ensure unknown profile lookups fail loudly listing valid profile names."""
    with pytest.raises(KeyError, match="quart-service"):
        get_profile("nonexistent-profile")


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        (
            {
                "name": "   ",
                "description": "desc",
                "required_suites": ("repo_hygiene",),
                "optional_suites": (),
            },
            "name must not be empty",
        ),
        (
            {
                "name": "p",
                "description": "   ",
                "required_suites": ("repo_hygiene",),
                "optional_suites": (),
            },
            "description must not be empty",
        ),
        (
            {
                "name": "p",
                "description": "d",
                "required_suites": ("bogus",),
                "optional_suites": (),
            },
            "Unknown suite ID",
        ),
        (
            {
                "name": "p",
                "description": "d",
                "required_suites": ("repo_hygiene", "repo_hygiene"),
                "optional_suites": (),
            },
            "Duplicate required",
        ),
        (
            {
                "name": "p",
                "description": "d",
                "required_suites": ("repo_hygiene",),
                "optional_suites": ("cli", "cli"),
            },
            "Duplicate optional",
        ),
        (
            {
                "name": "p",
                "description": "d",
                "required_suites": ("cli",),
                "optional_suites": ("cli",),
            },
            "both required and optional",
        ),
    ],
)
def test_repo_profile_validation_errors(kwargs: dict[str, object], match: str) -> None:
    """Reject malformed RepoProfile definitions at construction time."""
    with pytest.raises(ValueError, match=match):
        RepoProfile(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize("profile_name", tuple(PROFILES.keys()))
def test_render_profile_yaml_roundtrips_through_load_config(
    tmp_path: Path, profile_name: str
) -> None:
    """Confirm every rendered profile YAML passes strict load_config validation."""
    rendered = render_profile_yaml(profile_name, repo_name="demo-repo")
    cfg_path = tmp_path / f"{profile_name}.yaml"
    cfg_path.write_text(rendered, encoding="utf-8")

    cfg = load_config(cfg_path, environ={})
    profile = get_profile(profile_name)
    assert cfg.repo.name == "demo-repo"
    assert cfg.suites.profile == profile_name
    assert cfg.suites.enabled == profile.required_suites
    assert cfg.suites.not_applicable == {}
    assert cfg.suites.require_dockerfiles is ("containers" in profile.required_suites)


def test_render_profile_yaml_rejects_empty_repo_name() -> None:
    """Reject empty or whitespace-only repo names in render_profile_yaml."""
    with pytest.raises(ValueError, match="repo_name must not be empty"):
        render_profile_yaml("library", repo_name="   ")
