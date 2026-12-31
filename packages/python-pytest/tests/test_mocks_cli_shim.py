"""Offline subprocess tests for penguin_pytest.mocks.cli_shim."""

from __future__ import annotations

import os
import stat
import subprocess

import pytest

from penguin_pytest.mocks import FakeBinaryDir, FakeBinarySpec


def test_cli_shim_execution_sequence_redaction_and_assertions() -> None:
    """Run real subprocesses against fake PATH shims and verify call logging/redaction."""
    secret_env_val = "".join(("gh", "p_", "0000000000", "aaaaaaaaaa", "bbbbbb"))
    custom_secret_val = "super-sensitive-runtime-value-99"
    with FakeBinaryDir() as fake_bin:
        shim_path = fake_bin.add(
            "gh",
            stdout="ok\n",
            stderr="warn\n",
            exit_code=0,
            echo_stdin=True,
        )
        mode = stat.S_IMODE(shim_path.stat().st_mode)
        assert mode == 0o700

        fake_bin.add(
            "kubectl",
            sequence=[
                {"stdout": "", "stderr": "temporary error\n", "exit_code": 1},
                {"stdout": "deployment ready\n", "stderr": "", "exit_code": 0},
            ],
        )

        env = fake_bin.env(
            {
                "PATH": os.environ.get("PATH", ""),
                "MY_API_TOKEN": custom_secret_val,
                "ODD_NAME": secret_env_val,
                "HEADER_VAL": "Bearer eyJhbGciOiJIUzI1NiJ9.abcdefghij.klmnop",
                "SAFE_FLAG": "yes",
            }
        )
        res1 = subprocess.run(
            ["gh", "pr", "view", "42"],
            input="payload-in",
            text=True,
            capture_output=True,
            env=env,
            check=False,
        )
        assert res1.returncode == 0
        assert res1.stdout == "ok\npayload-in"
        assert res1.stderr == "warn\n"

        k1 = subprocess.run(
            ["kubectl", "get", "pods"], text=True, capture_output=True, env=env, check=False
        )
        k2 = subprocess.run(
            ["kubectl", "get", "pods"], text=True, capture_output=True, env=env, check=False
        )
        k3 = subprocess.run(
            ["kubectl", "get", "pods"], text=True, capture_output=True, env=env, check=False
        )
        assert k1.returncode == 1
        assert "temporary error" in k1.stderr
        assert k2.returncode == 0
        assert k2.stdout == "deployment ready\n"
        # Sequence clamps to final element after exhaustion.
        assert k3.returncode == 0

        gh_calls = fake_bin.assert_called("gh", min_count=1)
        assert gh_calls[0].argv == ("pr", "view", "42")
        assert gh_calls[0].stdin == "payload-in"
        assert gh_calls[0].exit_code == 0
        assert "MY_API_TOKEN" in gh_calls[0].env_keys
        assert gh_calls[0].env_redacted["MY_API_TOKEN"] == "[REDACTED]"
        assert gh_calls[0].env_redacted["ODD_NAME"] == "[REDACTED]"
        assert gh_calls[0].env_redacted["HEADER_VAL"] == "[REDACTED]"
        assert gh_calls[0].env_redacted["SAFE_FLAG"] == "yes"

        # Secret values must never appear anywhere in the JSONL log file on disk.
        raw_log = fake_bin.log_path.read_text(encoding="utf-8")
        assert custom_secret_val not in raw_log
        assert secret_env_val not in raw_log

        assert fake_bin.assert_no_secret_in_argv([custom_secret_val, secret_env_val]) >= 9
        assert len(fake_bin.calls("kubectl")) == 3
        assert len(fake_bin.calls()) == 4
        fake_bin.assert_not_called("docker")

        # Secret appearing in argv must fail loudly without printing the raw secret.
        subprocess.run(
            ["gh", "--bad", custom_secret_val],
            text=True,
            capture_output=True,
            env=env,
            check=False,
        )
        with pytest.raises(AssertionError) as exc_info:
            fake_bin.assert_no_secret_in_argv([custom_secret_val])
        assert "Secret #0" in str(exc_info.value)
        assert custom_secret_val not in str(exc_info.value)

        fake_bin.reset()
        assert fake_bin.calls() == []
        # Sequence counter resets cleanly too.
        k_after = subprocess.run(
            ["kubectl", "get", "pods"], text=True, capture_output=True, env=env, check=False
        )
        assert k_after.returncode == 1

    assert not shim_path.exists()


def test_cli_shim_validation_and_stopped_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject unsafe binary names, bad specs, stopped dir, and empty secret checks."""
    stopped = FakeBinaryDir()
    with pytest.raises(RuntimeError, match="not started"):
        _ = stopped.bin_dir

    with pytest.raises(ValueError, match="Invalid fake binary name"):
        FakeBinarySpec(name="../evil")
    with pytest.raises(ValueError, match="exit_code"):
        FakeBinarySpec(name="ok", exit_code=True)
    with pytest.raises(ValueError, match="sequence"):
        FakeBinarySpec(name="ok", sequence=())

    with FakeBinaryDir() as fake_bin:
        assert fake_bin.start() is fake_bin
        assert fake_bin.calls() == []
        assert fake_bin.env({"SAFE": "1"})["PATH"] == str(fake_bin.bin_dir)
        with monkeypatch.context() as mp:
            mp.setenv("LD_LIBRARY_PATH", "/opt/python/lib")
            assert fake_bin.env({"SAFE": "1"})["LD_LIBRARY_PATH"] == "/opt/python/lib"
            assert fake_bin.env({"LD_LIBRARY_PATH": "/custom"})["LD_LIBRARY_PATH"] == "/custom"

        with pytest.raises(ValueError, match="min_count"):
            fake_bin.assert_called("gh", min_count=0)
        with pytest.raises(AssertionError, match="at least 1"):
            fake_bin.assert_called("gh")
        with pytest.raises(ValueError, match="at least one non-empty secret"):
            fake_bin.assert_no_secret_in_argv([])

        fake_bin.add("tool", stdout="hi")
        env = fake_bin.env()
        tool_res = subprocess.run(["tool"], env=env, capture_output=True, check=False)
        assert tool_res.returncode == 0
        with pytest.raises(AssertionError, match="not to be called"):
            fake_bin.assert_not_called("tool")

        # Exercise Windows .cmd wrapper creation branch cleanly on POSIX hosts.
        monkeypatch.setattr(os, "name", "nt")
        fake_bin.add("wintool", stdout="win")
        assert (fake_bin.bin_dir / "wintool.cmd").is_file()
