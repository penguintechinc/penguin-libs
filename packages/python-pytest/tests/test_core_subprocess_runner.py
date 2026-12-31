"""Unit tests for hermetic SubprocessRunner, env scrubbing, and redaction."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from penguin_pytest.core.subprocess_runner import (
    CommandResult,
    SubprocessRunner,
    redact_env,
    redact_text,
)


def _fake_secret(label: str) -> str:
    """Assemble a synthetic secret string at runtime so scanners stay clean."""
    return f"synth-{label}-" + "9f8e7d6c5b"


def test_redact_env_and_text() -> None:
    """Verify secret-named env values and overlapping substrings are redacted."""
    secret = _fake_secret("main")
    long_secret = f"{secret}-extended"
    env = {"API_TOKEN": secret, "CUSTOM_KEY": "abcd1234", "SAFE_VAR": "ok"}
    redacted = redact_env(env, extra_secret_keys={"CUSTOM_KEY"})
    assert redacted == {
        "API_TOKEN": "[REDACTED]",
        "CUSTOM_KEY": "[REDACTED]",
        "SAFE_VAR": "ok",
    }
    cleaned = redact_text(f"a={long_secret} b={secret} c=xy", [secret, long_secret, "xy"])
    assert secret not in cleaned
    assert long_secret not in cleaned
    assert "c=xy" in cleaned


def test_command_result_repr_and_assert_ok() -> None:
    """Verify CommandResult repr stays safe and assert_ok reports failures."""
    res = CommandResult(
        args=("tool", "arg"),
        returncode=0,
        stdout="ok",
        stderr="",
        duration_ms=3.2,
        env_keys=("PATH", "SECRET_TOKEN"),
        redacted_env={"PATH": "/bin", "SECRET_TOKEN": "[REDACTED]"},
    )
    assert res.assert_ok() is res
    assert "env_keys=2" in repr(res)
    assert "SECRET_TOKEN" not in repr(res)

    bad = CommandResult(
        args=("tool", "arg"),
        returncode=2,
        stdout="out",
        stderr="err",
        duration_ms=1.0,
    )
    with pytest.raises(AssertionError, match="ctx: command tool arg exited with 2"):
        bad.assert_ok(context="ctx")


def test_runner_scrubs_git_env_and_prefixes_and_allowlist() -> None:
    """Verify build_env enforces allowlists, GIT_* stripping, and prefix scrubbing."""
    runner = SubprocessRunner(
        base_env={
            "PATH": "/usr/bin:/bin",
            "GIT_DIR": "/repo/.git",
            "DROP_ME_ONE": "1",
            "KEEP": "yes",
            "OTHER": "no",
        },
        scrub_git_env=True,
        scrub_prefixes=("DROP_ME_",),
        allow_env_keys={"KEEP", "GIT_DIR", "DROP_ME_ONE"},
    )
    built = runner.build_env({"EXTRA": "added"})
    assert built == {"PATH": "/usr/bin:/bin", "KEEP": "yes", "EXTRA": "added"}


def test_runner_executes_redacts_and_handles_timeouts(tmp_path: Path) -> None:
    """Verify real subprocess execution redacts secrets and handles timeouts."""
    secret = _fake_secret("run")
    base_env: dict[str, str] = {"PATH": "/usr/bin:/bin", "MY_TOKEN": secret}
    for lib_var in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
        if lib_var in os.environ:
            base_env[lib_var] = os.environ[lib_var]
    runner = SubprocessRunner(base_env=base_env)
    res = runner.run(
        [
            sys.executable,
            "-c",
            "import os, sys; print(os.environ['MY_TOKEN'], sys.stdin.read()); "
            "print(os.environ['MY_TOKEN'], file=sys.stderr)",
        ],
        cwd=tmp_path,
        stdin="hello",
        check=True,
    )
    assert res.ok is True
    assert secret not in res.stdout
    assert secret not in res.stderr
    assert "[REDACTED] hello" in res.stdout
    assert "[REDACTED]" in res.stderr
    assert res.redacted_env["MY_TOKEN"] == "[REDACTED]"

    # Secret passed in argv must be redacted on failure as well.
    with pytest.raises(AssertionError) as exc_info:
        runner.run(
            [sys.executable, "-c", "import sys; sys.exit(3)", secret],
            check=True,
        )
    assert secret not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)

    timed = runner.run(
        [
            sys.executable,
            "-c",
            "import sys, time; sys.stdout.write('partial'); sys.stdout.flush(); time.sleep(10)",
        ],
        timeout=1.0,
    )
    assert timed.timed_out is True
    assert timed.ok is False
    assert timed.returncode == -1
    assert "partial" in timed.stdout


def test_runner_validation_and_missing_executable(tmp_path: Path) -> None:
    """Verify runner rejects empty argv, bad timeouts, and missing programs."""
    with pytest.raises(ValueError, match="default_timeout"):
        SubprocessRunner(default_timeout=0)
    with pytest.raises(ValueError, match="default_timeout"):
        SubprocessRunner(default_timeout=True)

    runner = SubprocessRunner(base_env={"PATH": ""})
    with pytest.raises(ValueError, match="args must not be empty"):
        runner.run([])
    with pytest.raises(ValueError, match="timeout must be positive"):
        runner.run([sys.executable], timeout=0)
    with pytest.raises(ValueError, match="timeout must be positive"):
        runner.run([sys.executable], timeout=False)
    with pytest.raises(FileNotFoundError, match="Executable not found"):
        runner.run(["definitely-no-such-binary-ptf"])

    # Explicit executable file path resolves even with empty PATH.
    script = tmp_path / "echo-ok.sh"
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    script.chmod(0o755)
    assert runner.run([str(script)]).stdout.strip() == "ok"
