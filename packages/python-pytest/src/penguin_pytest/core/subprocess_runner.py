"""Hermetic subprocess execution with env scrubbing, timeouts, and redaction.

Prevents inherited GIT_* variables or leaked secret environment values from
contaminating test commands, captured output, or failure messages.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess  # nosec B404
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_SECRET_KEY_PATTERN = re.compile(
    r"(?:TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|PRIVATE_KEY|ACCESS_KEY|"
    r"CREDENTIAL|AUTHORIZATION|COOKIE|BEARER|WEBHOOK_URL|DSN)",
    re.IGNORECASE,
)
_REDACTED = "[REDACTED]"
_MIN_SECRET_LEN = 4


def _is_secret_key(key: str, extra_keys: Collection[str]) -> bool:
    """Return True when an environment variable name may hold a secret."""
    if key in extra_keys:
        return True
    return DEFAULT_SECRET_KEY_PATTERN.search(key) is not None


def redact_env(
    env: Mapping[str, str],
    extra_secret_keys: Collection[str] = (),
) -> dict[str, str]:
    """Return a copy of `env` with secret-named values replaced by `[REDACTED]`.

    Preserves key names and non-secret values for diagnostics without exposing
    credentials in logs or serialized results.
    """
    extra = frozenset(extra_secret_keys)
    return {k: _REDACTED if _is_secret_key(k, extra) else v for k, v in env.items()}


def redact_text(text: str, secrets: Collection[str]) -> str:
    """Replace any non-trivial secret value found inside `text` with `[REDACTED]`.

    Sorts longest secrets first so overlapping prefixes are scrubbed completely.
    """
    cleaned = text
    candidates = sorted(
        {s for s in secrets if len(s) >= _MIN_SECRET_LEN},
        key=len,
        reverse=True,
    )
    for secret in candidates:
        cleaned = cleaned.replace(secret, _REDACTED)
    return cleaned


@dataclass(frozen=True)
class CommandResult:
    """Captured outcome of a single subprocess execution with safe repr.

    Stores redacted stdout/stderr, return code, elapsed milliseconds, timeout
    state, and a redacted view of the environment used for the invocation.
    """

    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    duration_ms: float
    timed_out: bool = False
    env_keys: tuple[str, ...] = ()
    redacted_env: dict[str, str] = field(default_factory=dict)

    def __repr__(self) -> str:
        """Render a concise summary that never exposes raw environment values."""
        return (
            f"CommandResult(args={self.args!r}, returncode={self.returncode}, "
            f"timed_out={self.timed_out}, duration_ms={self.duration_ms:.1f}, "
            f"stdout_len={len(self.stdout)}, stderr_len={len(self.stderr)}, "
            f"env_keys={len(self.env_keys)})"
        )

    @property
    def ok(self) -> bool:
        """Return True when the command exited zero without timing out."""
        return self.returncode == 0 and not self.timed_out

    def assert_ok(self, context: str = "") -> CommandResult:
        """Raise AssertionError if the command timed out or exited non-zero.

        Includes return code and bounded stdout/stderr previews for triage.
        """
        if self.ok:
            return self
        prefix = f"{context}: " if context else ""
        reason = "timed out" if self.timed_out else f"exited with {self.returncode}"
        stdout_tail = self.stdout[-600:]
        stderr_tail = self.stderr[-600:]
        raise AssertionError(
            f"{prefix}command {' '.join(self.args)} {reason}\n"
            f"stdout: {stdout_tail}\n"
            f"stderr: {stderr_tail}"
        )


def _decode_partial(data: str | bytes | None) -> str:
    """Convert optional TimeoutExpired stdout/stderr buffers into UTF-8 text."""
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def _resolve_executable(program: str, path_env: str | None) -> str:
    """Resolve an executable strictly via PATH or an explicit executable file.

    Raises FileNotFoundError immediately when the command cannot be located.
    """
    resolved = shutil.which(program, path=path_env)
    if resolved is not None:
        return resolved
    candidate = Path(program)
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate.resolve())
    raise FileNotFoundError(f"Executable not found: {program!r}")


class SubprocessRunner:
    """Execute CLI commands hermetically with scrubbed env and secret redaction.

    Never invokes a shell, enforces explicit timeouts, and scrubs secret env
    values from captured stdout, stderr, args summaries, and raised errors.
    """

    def __init__(
        self,
        *,
        base_env: Mapping[str, str] | None = None,
        scrub_git_env: bool = True,
        scrub_prefixes: Collection[str] = (),
        secret_keys: Collection[str] = (),
        default_timeout: float = 30.0,
        allow_env_keys: Collection[str] | None = None,
    ) -> None:
        """Initialize the runner with environment scrubbing and timeout policy."""
        if isinstance(default_timeout, bool) or default_timeout <= 0:
            raise ValueError(f"default_timeout must be positive, got {default_timeout!r}")
        self._base_env = dict(os.environ if base_env is None else base_env)
        self._scrub_git_env = scrub_git_env
        self._scrub_prefixes = tuple(scrub_prefixes)
        self._secret_keys = frozenset(secret_keys)
        self._default_timeout = float(default_timeout)
        self._allow_env_keys = None if allow_env_keys is None else frozenset(allow_env_keys)

    def build_env(self, extra_env: Mapping[str, str] | None = None) -> dict[str, str]:
        """Construct the scrubbed environment dictionary for one invocation.

        Applies allowlisting (when configured), GIT_* stripping, prefix
        scrubbing, and caller-supplied overrides in deterministic order.
        """
        if self._allow_env_keys is not None:
            env = {
                k: v for k, v in self._base_env.items() if k in self._allow_env_keys or k == "PATH"
            }
        else:
            env = dict(self._base_env)

        if self._scrub_git_env:
            env = {k: v for k, v in env.items() if not k.startswith("GIT_")}
        if self._scrub_prefixes:
            env = {
                k: v
                for k, v in env.items()
                if not any(k.startswith(prefix) for prefix in self._scrub_prefixes)
            }
        if extra_env:
            env.update(extra_env)
        return env

    def _collect_secret_values(self, env: Mapping[str, str]) -> list[str]:
        """Gather values of secret-named keys from both base and invocation env."""
        values: list[str] = []
        for source in (self._base_env, env):
            for key, val in source.items():
                if _is_secret_key(key, self._secret_keys) and len(val) >= _MIN_SECRET_LEN:
                    values.append(val)
        return values

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: str | Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        stdin: str | None = None,
        check: bool = False,
    ) -> CommandResult:
        """Run a command directly (`shell=False`) and return a redacted result.

        Raises ValueError on empty argv or non-positive timeout, and
        AssertionError when `check=True` and the command fails or times out.
        """
        if not args:
            raise ValueError("args must not be empty")
        effective_timeout = self._default_timeout if timeout is None else float(timeout)
        if isinstance(timeout, bool) or effective_timeout <= 0:
            raise ValueError(f"timeout must be positive, got {timeout!r}")

        run_env = self.build_env(env)
        executable = _resolve_executable(args[0], run_env.get("PATH"))
        full_args = (executable, *args[1:])
        secrets = self._collect_secret_values(run_env)
        safe_args = tuple(redact_text(str(part), secrets) for part in args)
        env_keys = tuple(sorted(run_env.keys()))
        redacted = redact_env(run_env, self._secret_keys)

        start = time.monotonic()
        timed_out = False
        try:
            completed = subprocess.run(  # nosec B603
                full_args,
                cwd=str(cwd) if cwd is not None else None,
                env=run_env,
                input=stdin,
                capture_output=True,
                text=True,
                timeout=effective_timeout,
                shell=False,
                check=False,
            )
            returncode = completed.returncode
            raw_stdout = completed.stdout
            raw_stderr = completed.stderr
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            returncode = -1
            raw_stdout = _decode_partial(exc.stdout)
            raw_stderr = _decode_partial(exc.stderr)
        duration_ms = (time.monotonic() - start) * 1000.0

        result = CommandResult(
            args=safe_args,
            returncode=returncode,
            stdout=redact_text(raw_stdout, secrets),
            stderr=redact_text(raw_stderr, secrets),
            duration_ms=duration_ms,
            timed_out=timed_out,
            env_keys=env_keys,
            redacted_env=redacted,
        )
        if check:
            result.assert_ok()
        return result
