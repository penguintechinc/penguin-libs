"""Unit tests for GitSandbox isolation, tamper detection, and decoy hashing."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from penguin_pytest.core.sandbox import (
    POISON_GIT_VARS,
    GitSandbox,
    RepoSnapshot,
    SandboxEscapeError,
    snapshot_repo,
)


def test_sandbox_requires_context_manager() -> None:
    """Verify accessing root or git before entering GitSandbox raises RuntimeError."""
    sb = GitSandbox()
    with pytest.raises(RuntimeError, match="must be entered"):
        _ = sb.root
    with pytest.raises(RuntimeError, match="must be entered"):
        sb._active_runner()
    sb.verify_guarded_repo()  # no-op when unguarded


def test_sandbox_repo_lifecycle_and_decoy_hash(tmp_path: Path) -> None:
    """Verify init, bare, clone, worktree, commit, and decoy byte-identity checks."""
    plain_dir = tmp_path / "not-a-repo"
    plain_dir.mkdir()
    norepo = snapshot_repo(plain_dir)
    assert norepo == RepoSnapshot(config="NOREPO", refs="NOREPO", worktrees="NOREPO")

    with GitSandbox() as sb:
        bare = sb.init_bare("origin.git")
        assert (bare / "HEAD").is_file()

        decoy = sb.create_decoy("decoy")
        before = sb.decoy_hash(decoy)
        # Adding a symlink inside the decoy worktree must change its digest.
        link = decoy.worktree / "extra-link"
        link.symlink_to("missing-target")
        assert sb.decoy_hash(decoy) != before
        link.unlink()
        assert sb.decoy_hash(decoy) == before

        # Confirm commit_all works for non-empty commits inside sandbox repos.
        (decoy.repo / "note.txt").write_text("changed\n", encoding="utf-8")
        sb.commit_all(decoy.repo, "update")
        assert sb.decoy_hash(decoy) != before


def test_sandbox_refuses_escape_and_poison_git_vars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify sandbox blocks paths outside root and rejects poison GIT_* env vars."""
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("GIT_DIR", str(outside / ".git"))

    with GitSandbox() as sb:
        # __enter__ scrubs inherited GIT_* vars while active.
        assert "GIT_DIR" not in os.environ
        repo = sb.init_repo("safe")

        with pytest.raises(SandboxEscapeError, match="outside sandbox root"):
            sb.git(outside, "status")

        escape_link = sb.root / "escape-link"
        escape_link.symlink_to(outside)
        with pytest.raises(SandboxEscapeError, match="outside sandbox root"):
            sb.git(escape_link, "status")

        with pytest.raises(SandboxEscapeError, match="outside sandbox root"):
            sb.clone(outside, "bad-clone")

        with pytest.raises(SandboxEscapeError, match="poison env var GIT_DIR"):
            sb.git(repo, "status", env={"GIT_DIR": str(outside / ".git")})

        for var in POISON_GIT_VARS[:1]:
            monkeypatch.setenv(var, "/tmp/poison")
            with pytest.raises(SandboxEscapeError, match=f"poison env var {var}"):
                sb.git(repo, "status")
            monkeypatch.delenv(var)

    # Original GIT_DIR is restored cleanly on exit.
    assert os.environ.get("GIT_DIR") == str(outside / ".git")


def test_sandbox_detects_guarded_repo_tamper_and_masks_urls(tmp_path: Path) -> None:
    """Verify guarded repo tamper raises AssertionError with credential masking."""
    with GitSandbox() as setup_sb:
        real_repo = tmp_path / "real-repo"
        real_repo.mkdir()
        setup_sb.git(setup_sb.root, "init", "-q", "-b", "main", str(real_repo))
        (real_repo / "a.txt").write_text("hello\n", encoding="utf-8")
        # Create commit with credentialed remote URL to test masking.
        cfg_file = real_repo / ".git" / "config"
        cfg_file.write_text(
            cfg_file.read_text(encoding="utf-8")
            + '[remote "origin"]\n\turl = https://user:pw@example.invalid/repo.git\n',
            encoding="utf-8",
        )

    snap = snapshot_repo(real_repo)
    assert "user:pw@" not in snap.config
    assert "://***@" in snap.config

    with (
        pytest.raises(AssertionError, match="changed during test"),
        GitSandbox(guarded_repo=real_repo) as sb,
    ):
        assert sb.is_inside(sb.root)
        (real_repo / ".git" / "config").write_text(
            (real_repo / ".git" / "config").read_text(encoding="utf-8") + "# mutated\n",
            encoding="utf-8",
        )

    # Verify tamper note is attached when body also raised an exception.
    with (
        pytest.raises(RuntimeError, match="body failed") as exc_info,
        GitSandbox(guarded_repo=real_repo),
    ):
        (real_repo / ".git" / "config").write_text(
            (real_repo / ".git" / "config").read_text(encoding="utf-8") + "# mutated2\n",
            encoding="utf-8",
        )
        raise RuntimeError("body failed")
    assert any("changed during test" in note for note in exc_info.value.__notes__)
