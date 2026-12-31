"""Isolated git sandbox and decoy-repository tamper guard for test fixtures.

Python port of `admin/test/lib/git-sandbox.sh` and `decoy.sh`: scrubs GIT_*
variables, snapshots a guarded real repository before/after use, refuses git
operations outside the sandbox root, and provides byte-identity decoy hashing.
"""

from __future__ import annotations

import difflib
import hashlib
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType

from penguin_pytest.core.subprocess_runner import CommandResult, SubprocessRunner

POISON_GIT_VARS: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
)
_URL_CRED_RE = re.compile(r"://[^/@\s]*@")
_HERMETIC_GIT_ENV: dict[str, str] = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "HERMETIC": "1",
}


class SandboxEscapeError(AssertionError):
    """Raised when a git call tries to leave the sandbox or sees poison env.

    Subclasses AssertionError so both sandbox-specific handlers and generic test
    assertions catch escape attempts loudly.
    """


@dataclass(frozen=True)
class RepoSnapshot:
    """Captured config, refs, and worktree list for a guarded git repository.

    URL credentials inside config are redacted before storage so snapshots never
    expose tokens in tamper diffs.
    """

    config: str
    refs: str
    worktrees: str

    def diff(self, other: RepoSnapshot) -> dict[str, str]:
        """Return unified diffs for any snapshot fields that changed.

        An empty dictionary indicates the guarded repository is unchanged.
        """
        diffs: dict[str, str] = {}
        for field_name in ("config", "refs", "worktrees"):
            before = getattr(self, field_name)
            after = getattr(other, field_name)
            if before != after:
                text = "".join(
                    difflib.unified_diff(
                        before.splitlines(keepends=True),
                        after.splitlines(keepends=True),
                        fromfile=f"before/{field_name}",
                        tofile=f"after/{field_name}",
                    )
                )
                diffs[field_name] = text
        return diffs


@dataclass(frozen=True)
class DecoyRepo:
    """Realistic clone, hooks, and linked worktree fixture inside a sandbox.

    Mirrors `admin/test/lib/decoy.sh` so tests can verify via `decoy_hash()`
    that code under test left the decoy completely untouched.
    """

    name: str
    source: Path
    repo: Path
    worktree: Path


def _scrubbed_snapshot_runner() -> SubprocessRunner:
    """Build a minimal `env -i`-equivalent runner for snapshotting real repos."""
    minimal_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": "/nonexistent",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    return SubprocessRunner(
        base_env=minimal_env,
        scrub_git_env=False,
        default_timeout=15.0,
    )


def snapshot_repo(repo_path: str | Path) -> RepoSnapshot:
    """Snapshot config, refs, and linked worktrees of a git repository.

    Returns sentinel `NOREPO` entries when the path is not inside a git repo,
    while raising RuntimeError on unexpected git failures.
    """
    target = Path(repo_path).resolve()
    runner = _scrubbed_snapshot_runner()
    common_res = runner.run(
        ["git", "-C", str(target), "rev-parse", "--path-format=absolute", "--git-common-dir"]
    )
    if not common_res.ok:
        if "not a git repository" in common_res.stderr.lower() or not target.exists():
            return RepoSnapshot(config="NOREPO", refs="NOREPO", worktrees="NOREPO")
        raise RuntimeError(f"git snapshot failed for {target}: {common_res.stderr.strip()}")

    common_dir = Path(common_res.stdout.strip())
    if not common_dir.is_dir():
        return RepoSnapshot(config="NOREPO", refs="NOREPO", worktrees="NOREPO")

    config_path = common_dir / "config"
    raw_config = (
        config_path.read_text(encoding="utf-8", errors="replace") if config_path.is_file() else ""
    )
    masked_config = _URL_CRED_RE.sub("://***@", raw_config)

    refs_res = runner.run(["git", f"--git-dir={common_dir}", "for-each-ref"])
    if not refs_res.ok:
        raise RuntimeError(f"git for-each-ref failed for {common_dir}: {refs_res.stderr.strip()}")

    wt_res = runner.run(["git", f"--git-dir={common_dir}", "worktree", "list", "--porcelain"])
    if not wt_res.ok:
        raise RuntimeError(f"git worktree list failed for {common_dir}: {wt_res.stderr.strip()}")

    return RepoSnapshot(
        config=masked_config,
        refs=refs_res.stdout,
        worktrees=wt_res.stdout,
    )


class GitSandbox:
    """Context manager supplying an isolated git workspace with tamper checks.

    Scrubs inherited GIT_* variables while active, snapshots an optional guarded
    repository on entry and exit, and blocks git commands outside its temp root.
    """

    def __init__(
        self,
        guarded_repo: str | Path | None = None,
        *,
        prefix: str = "ptf-gs-",
    ) -> None:
        """Configure a sandbox optionally guarding an existing repository path."""
        self._guarded_repo = Path(guarded_repo).resolve() if guarded_repo is not None else None
        self._prefix = prefix
        self._tempdir: tempfile.TemporaryDirectory[str] | None = None
        self._root: Path | None = None
        self._before_snapshot: RepoSnapshot | None = None
        self._saved_env: dict[str, str | None] = {}
        self._runner: SubprocessRunner | None = None

    def __enter__(self) -> GitSandbox:
        """Snapshot the guarded repo, create the sandbox dir, and scrub GIT_* env."""
        if self._guarded_repo is not None:
            self._before_snapshot = snapshot_repo(self._guarded_repo)

        self._tempdir = tempfile.TemporaryDirectory(prefix=self._prefix)
        self._root = Path(self._tempdir.name).resolve()

        self._saved_env = {}
        for key in list(os.environ):
            if key.startswith("GIT_") or key == "HERMETIC":
                self._saved_env[key] = os.environ.pop(key)
        for key, val in _HERMETIC_GIT_ENV.items():
            self._saved_env.setdefault(key, None)
            os.environ[key] = val
        self._saved_env.setdefault("GIT_CEILING_DIRECTORIES", None)
        ceiling = str(self._root.parent)
        if self._guarded_repo is not None:
            ceiling = f"{self._guarded_repo.parent}{os.pathsep}{ceiling}"
        os.environ["GIT_CEILING_DIRECTORIES"] = ceiling

        self._runner = SubprocessRunner(
            base_env=dict(os.environ),
            scrub_git_env=False,
            default_timeout=30.0,
        )
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Verify the guarded repo is unchanged, restore env, and clean up temp dir."""
        tamper_error: AssertionError | None = None
        try:
            if self._guarded_repo is not None and self._before_snapshot is not None:
                try:
                    self.verify_guarded_repo()
                except AssertionError as err:
                    tamper_error = err
        finally:
            for key, old_val in self._saved_env.items():
                if old_val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old_val
            self._saved_env = {}
            if self._tempdir is not None:
                self._tempdir.cleanup()
            self._tempdir = None
            self._root = None
            self._runner = None

        if tamper_error is not None:
            if exc_val is not None:
                exc_val.add_note(str(tamper_error))
            else:
                raise tamper_error

    @property
    def root(self) -> Path:
        """Return the resolved root directory of the active sandbox."""
        if self._root is None:
            raise RuntimeError("GitSandbox must be entered via a context manager before use")
        return self._root

    def _active_runner(self) -> SubprocessRunner:
        """Return the active SubprocessRunner or fail if not entered."""
        if self._runner is None:
            raise RuntimeError("GitSandbox must be entered via a context manager before use")
        return self._runner

    def is_inside(self, path: str | Path) -> bool:
        """Return True only when `path` physically resolves inside the sandbox."""
        resolved = Path(path).resolve()
        root = self.root
        return resolved == root or root in resolved.parents

    def assert_inside(self, path: str | Path) -> Path:
        """Validate that `path` physically resolves inside the sandbox root."""
        resolved = Path(path).resolve()
        if not self.is_inside(resolved):
            raise SandboxEscapeError(f"Refusing path {resolved} outside sandbox root {self.root}")
        return resolved

    def _check_poison_env(self, extra_env: Mapping[str, str] | None) -> None:
        """Refuse execution if any poison GIT_* variable is set in env."""
        for var in POISON_GIT_VARS:
            if os.environ.get(var):
                raise SandboxEscapeError(f"Refusing git call: poison env var {var} is set")
            if extra_env and extra_env.get(var):
                raise SandboxEscapeError(f"Refusing git call: poison env var {var} in extra env")

    def git(
        self,
        repo_dir: str | Path,
        *args: str,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        timeout: float = 30.0,
    ) -> CommandResult:
        """Run git inside `repo_dir` with hooks disabled and fixed test identity.

        Refuses poison GIT_* variables and any target resolving outside the
        sandbox root.
        """
        self._check_poison_env(env)
        target = self.assert_inside(repo_dir)
        cmd = [
            "git",
            "-C",
            str(target),
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "init.defaultBranch=main",
            *args,
        ]
        return self._active_runner().run(cmd, env=env, timeout=timeout, check=check)

    def assert_git_dir_inside(self, repo_dir: str | Path) -> Path:
        """Verify a repository's resolved `--absolute-git-dir` lies in the sandbox."""
        res = self.git(repo_dir, "rev-parse", "--absolute-git-dir")
        git_dir = Path(res.stdout.strip()).resolve()
        if not self.is_inside(git_dir):
            raise SandboxEscapeError(f"Git dir {git_dir} escaped sandbox root {self.root}")
        return git_dir

    def _target_path(self, name: str) -> Path:
        """Resolve a relative sandbox child path and forbid escape attempts."""
        candidate = self.root / name
        return self.assert_inside(candidate)

    def init_repo(self, name: str, *, default_branch: str = "main") -> Path:
        """Create a new non-bare git repository inside the sandbox."""
        repo_dir = self._target_path(name)
        repo_dir.mkdir(parents=True, exist_ok=True)
        self.git(repo_dir, "init", "-q", "-b", default_branch)
        self.assert_git_dir_inside(repo_dir)
        return repo_dir

    def init_bare(self, name: str) -> Path:
        """Create a new bare git repository inside the sandbox."""
        repo_dir = self._target_path(name)
        repo_dir.mkdir(parents=True, exist_ok=True)
        self.git(repo_dir, "init", "-q", "--bare")
        self.assert_git_dir_inside(repo_dir)
        return repo_dir

    def clone(self, src: str | Path, name: str) -> Path:
        """Clone an in-sandbox source repository to `root/name`."""
        src_dir = self.assert_inside(src)
        dest_dir = self._target_path(name)
        self.git(self.root, "clone", "-q", str(src_dir), str(dest_dir))
        self.assert_git_dir_inside(dest_dir)
        return dest_dir

    def add_worktree(self, repo: str | Path, name: str, branch: str) -> Path:
        """Attach a new linked worktree on a newly created branch inside the sandbox."""
        repo_dir = self.assert_inside(repo)
        wt_dir = self._target_path(name)
        self.git(repo_dir, "worktree", "add", "-q", str(wt_dir), "-b", branch)
        self.assert_git_dir_inside(wt_dir)
        return wt_dir

    def commit_all(
        self,
        repo: str | Path,
        message: str,
        *,
        allow_empty: bool = False,
        author_name: str | None = None,
        author_email: str | None = None,
    ) -> CommandResult:
        """Stage all changes in `repo` and create a commit with deterministic flags."""
        repo_dir = self.assert_inside(repo)
        if not allow_empty:
            self.git(repo_dir, "add", "-A")
        args: list[str] = []
        if author_name is not None:
            args.extend(["-c", f"user.name={author_name}"])
        if author_email is not None:
            args.extend(["-c", f"user.email={author_email}"])
        args.extend(["commit", "-q", "-m", message])
        if allow_empty:
            args.append("--allow-empty")
        return self.git(repo_dir, *args)

    def create_decoy(self, name: str = "decoy") -> DecoyRepo:
        """Build a decoy clone with remote, hooks, and linked worktree in the sandbox.

        Mirrors `admin/test/lib/decoy.sh` for proving commands leave unrelated
        repositories byte-for-byte unchanged.
        """
        src = self.init_repo(f"{name}-src")
        (src / "f").write_text("base\n", encoding="utf-8")
        self.commit_all(src, "base", author_name="Real", author_email="real@penguintech.io")

        repo = self.clone(src, name)
        self.git(repo, "remote", "set-url", "origin", "https://github.com/example/decoy.git")
        hooks_dir = repo / ".git" / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        for hook_name in ("pre-commit", "pre-push"):
            hook_path = hooks_dir / hook_name
            hook_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            hook_path.chmod(0o755)

        worktree = self.add_worktree(repo, f"{name}-wt", "feature/a")
        self.commit_all(
            worktree,
            "a",
            allow_empty=True,
            author_name="Real",
            author_email="real@penguintech.io",
        )
        return DecoyRepo(name=name, source=src, repo=repo, worktree=worktree)

    def decoy_hash(self, decoy: DecoyRepo) -> str:
        """Compute a deterministic SHA-256 digest over a decoy repo and worktree.

        Hashes sorted relative paths, symlink targets, and file bytes to detect
        any mutation inside either tree.
        """
        hasher = hashlib.sha256()
        for label, tree_root in (("repo", decoy.repo), ("worktree", decoy.worktree)):
            base = self.assert_inside(tree_root)
            entries: list[Path] = []
            for current, dirnames, filenames in os.walk(base, followlinks=False):
                dirnames.sort()
                filenames.sort()
                current_path = Path(current)
                for dname in dirnames:
                    candidate = current_path / dname
                    if candidate.is_symlink():
                        entries.append(candidate)
                for fname in filenames:
                    entries.append(current_path / fname)
            entries.sort(key=lambda p: p.relative_to(base).as_posix())
            for item in entries:
                rel = item.relative_to(base).as_posix()
                if item.is_symlink():
                    target = os.readlink(item)
                    hasher.update(f"{label}:L:{rel}->{target}\n".encode())
                else:
                    digest = hashlib.sha256(item.read_bytes()).hexdigest()
                    hasher.update(f"{label}:F:{rel}:{digest}\n".encode())
        return hasher.hexdigest()

    def verify_guarded_repo(self) -> None:
        """Compare the guarded repository against its entry snapshot.

        Raises AssertionError with unified diffs if config, refs, or worktrees
        changed during sandbox execution.
        """
        if self._guarded_repo is None or self._before_snapshot is None:
            return
        after = snapshot_repo(self._guarded_repo)
        diffs = self._before_snapshot.diff(after)
        if diffs:
            details = "\n".join(f"[{name}]\n{patch}" for name, patch in sorted(diffs.items()))
            raise AssertionError(
                f"Guarded repository {self._guarded_repo} changed during test:\n{details}"
            )
