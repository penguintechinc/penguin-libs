"""Temporary PATH directory of cross-platform fake CLI shim executables.

Writes Python shim scripts with chmod 0o700 that record argv, stdin, cwd, and
redacted environment keys/values to a JSONL log while supporting scripted
multi-call sequences and exit-code fault injection without leaking secrets.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SHIM_TEMPLATE = """#!/usr/bin/env python3
import json
import os
import re
import sys
import time
from pathlib import Path

_SECRET_KEY_RE = re.compile(
    r"(?:token|secret|password|passwd|api_?key|private_key|access_key|authorization|cookie|credential)",
    re.IGNORECASE,
)
_SECRET_VAL_RE = re.compile(
    r"(?:\\beyJ[A-Za-z0-9_-]{8,}\\.[A-Za-z0-9_-]{8,}\\.[A-Za-z0-9_-]{4,}\\b"
    r"|\\b(?:ghp|gho|ghs|ghr)_[A-Za-z0-9]{20,}\\b"
    r"|\\bgithub_pat_[A-Za-z0-9_]{20,}\\b"
    r"|\\bsk-[A-Za-z0-9_-]{16,}\\b"
    r"|\\bAKIA[0-9A-Z]{16}\\b"
    r"|\\bxox[baprs]-[A-Za-z0-9-]{16,}\\b"
    r"|(?i:\\bbearer\\s+[A-Za-z0-9._~+/=-]{20,}))",
)

_SPEC_PATH = Path(__SPEC_PATH__)
_LOG_PATH = Path(__LOG_PATH__)
_COUNTER_PATH = Path(__COUNTER_PATH__)


def _next_index() -> int:
    _COUNTER_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(_COUNTER_PATH, "a+", encoding="utf-8") as fh:
        try:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        except ImportError:
            pass
        fh.seek(0)
        raw = fh.read().strip()
        idx = int(raw) if raw.isdigit() else 0
        fh.seek(0)
        fh.truncate()
        fh.write(str(idx + 1))
        fh.flush()
    return idx


def _main() -> int:
    spec = json.loads(_SPEC_PATH.read_text(encoding="utf-8"))
    stdin_data = sys.stdin.read()
    seq = spec.get("sequence")
    if seq:
        idx = _next_index()
        step = seq[idx] if idx < len(seq) else seq[-1]
        stdout_text = str(step.get("stdout", ""))
        stderr_text = str(step.get("stderr", ""))
        exit_code = int(step.get("exit_code", 0))
    else:
        stdout_text = str(spec.get("stdout", ""))
        stderr_text = str(spec.get("stderr", ""))
        exit_code = int(spec.get("exit_code", 0))

    env_keys = sorted(os.environ.keys())
    env_redacted = {}
    for key in env_keys:
        val = os.environ[key]
        if _SECRET_KEY_RE.search(key) or _SECRET_VAL_RE.search(val):
            env_redacted[key] = "[REDACTED]"
        else:
            env_redacted[key] = val

    entry = {
        "name": spec["name"],
        "argv": sys.argv[1:],
        "stdin": stdin_data,
        "cwd": os.getcwd(),
        "env_keys": env_keys,
        "env_redacted": env_redacted,
        "timestamp": time.time(),
        "exit_code": exit_code,
    }
    _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(entry) + "\\n").encode("utf-8")
    fd = os.open(str(_LOG_PATH), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)

    if stdout_text:
        sys.stdout.write(stdout_text)
    if spec.get("echo_stdin") and stdin_data:
        sys.stdout.write(stdin_data)
    if stderr_text:
        sys.stderr.write(stderr_text)
    sys.stdout.flush()
    sys.stderr.flush()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(_main())
"""


def _validate_binary_name(name: str) -> str:
    """Validate that a shim name is a single safe filename without separators."""
    cleaned = name.strip()
    if not cleaned or cleaned in (".", "..") or "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"Invalid fake binary name {name!r}")
    return cleaned


@dataclass(frozen=True)
class FakeBinarySpec:
    """Declarative behavior specification for one fake CLI shim executable.

    Supports static stdout/stderr/exit_code outputs, optional stdin echoing,
    and sequential per-invocation overrides for retry or fault-injection tests.
    """

    name: str
    stdout: str = ""
    stderr: str = ""
    exit_code: int = 0
    sequence: tuple[dict[str, Any], ...] | None = None
    echo_stdin: bool = False

    def __post_init__(self) -> None:
        """Validate binary name, exit code type, and optional response sequence."""
        _validate_binary_name(self.name)
        if isinstance(self.exit_code, bool) or not isinstance(self.exit_code, int):
            raise ValueError(f"exit_code must be an int, got {self.exit_code!r}")
        if self.sequence is not None and not self.sequence:
            raise ValueError("sequence must not be empty when provided")

    def to_dict(self) -> dict[str, Any]:
        """Serialize this spec into JSON-compatible metadata consumed by the shim."""
        return {
            "name": self.name,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "exit_code": self.exit_code,
            "sequence": list(self.sequence) if self.sequence is not None else None,
            "echo_stdin": self.echo_stdin,
        }


@dataclass(frozen=True)
class FakeBinaryCall:
    """Recorded invocation of a fake CLI shim loaded from the JSONL call log.

    Secret-bearing environment variable values are redacted inside the shim
    before writing to disk so credentials never land in temporary logs.
    """

    name: str
    argv: tuple[str, ...]
    stdin: str
    cwd: str
    env_keys: tuple[str, ...]
    env_redacted: dict[str, str]
    timestamp: float
    exit_code: int


class FakeBinaryDir:
    """Context-managed temporary `PATH` directory containing executable CLI shims.

    Isolates subprocess tests from host-installed tools (`gh`, `kubectl`, `git`,
    `docker`, etc.) and captures auditable argv/stdin/redacted-env call logs.
    """

    def __init__(self) -> None:
        """Initialize directory paths without creating temp files until start/enter."""
        self._root: Path | None = None

    def _require_root(self) -> Path:
        """Return the active temp root directory or raise if not started."""
        if self._root is None:
            raise RuntimeError("FakeBinaryDir is not started")
        return self._root

    @property
    def bin_dir(self) -> Path:
        """Return the directory containing executable fake binary shims."""
        return self._require_root() / "bin"

    @property
    def log_path(self) -> Path:
        """Return the JSONL file path capturing all shim invocations."""
        return self._require_root() / "state" / "calls.jsonl"

    def start(self) -> FakeBinaryDir:
        """Create the private (0o700) temporary bin and state directories."""
        if self._root is not None:
            return self
        root = Path(tempfile.mkdtemp(prefix="ptf-fake-bin-"))
        os.chmod(root, stat.S_IRWXU)
        for sub in (
            root / "bin",
            root / "state",
            root / "state" / "specs",
            root / "state" / "counters",
        ):
            sub.mkdir(mode=stat.S_IRWXU, parents=True, exist_ok=True)
        self._root = root
        return self

    def close(self) -> None:
        """Remove the temporary shim directory and all recorded state."""
        root = self._root
        self._root = None
        if root is not None and root.exists():
            shutil.rmtree(root)

    def __enter__(self) -> FakeBinaryDir:
        """Create the temp shim directory on entering a `with` block."""
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Delete the temp shim directory on exiting a `with` block."""
        self.close()

    def env(self, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
        """Return a copied environment dict with `bin_dir` prepended to `PATH`."""
        merged = dict(os.environ if base_env is None else base_env)
        existing_path = merged.get("PATH", "")
        merged["PATH"] = (
            f"{self.bin_dir}{os.pathsep}{existing_path}" if existing_path else str(self.bin_dir)
        )
        for lib_var in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
            if lib_var not in merged and lib_var in os.environ:
                merged[lib_var] = os.environ[lib_var]
        return merged

    def add_spec(self, spec: FakeBinarySpec) -> Path:
        """Write spec metadata and an executable chmod 0o700 Python shim script."""
        root = self._require_root()
        spec_path = root / "state" / "specs" / f"{spec.name}.json"
        counter_path = root / "state" / "counters" / f"{spec.name}.idx"
        shim_path = root / "bin" / spec.name

        spec_path.write_text(json.dumps(spec.to_dict()), encoding="utf-8")
        os.chmod(spec_path, stat.S_IRUSR | stat.S_IWUSR)

        script = (
            _SHIM_TEMPLATE.replace("__SPEC_PATH__", repr(str(spec_path)))
            .replace("__LOG_PATH__", repr(str(self.log_path)))
            .replace("__COUNTER_PATH__", repr(str(counter_path)))
        )
        shim_path.write_text(script, encoding="utf-8")
        os.chmod(shim_path, stat.S_IRWXU)
        if os.name == "nt":
            cmd_path = root / "bin" / f"{spec.name}.cmd"
            cmd_path.write_text(f'@echo off\r\npython3 "%~dp0{spec.name}" %*\r\n', encoding="utf-8")
        return shim_path

    def add(
        self,
        name: str,
        *,
        stdout: str = "",
        stderr: str = "",
        exit_code: int = 0,
        sequence: Sequence[Mapping[str, Any]] | None = None,
        echo_stdin: bool = False,
    ) -> Path:
        """Install one executable fake binary shim and return its file path."""
        seq_tuple = tuple(dict(item) for item in sequence) if sequence is not None else None
        spec = FakeBinarySpec(
            name=name,
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
            sequence=seq_tuple,
            echo_stdin=echo_stdin,
        )
        return self.add_spec(spec)

    def calls(self, name: str | None = None) -> list[FakeBinaryCall]:
        """Load recorded shim invocations, optionally filtered by binary name."""
        log = self.log_path
        if not log.is_file():
            return []
        records: list[FakeBinaryCall] = []
        for raw_line in log.read_text(encoding="utf-8").splitlines():
            if not raw_line.strip():
                continue
            item = json.loads(raw_line)
            if name is not None and item["name"] != name:
                continue
            records.append(
                FakeBinaryCall(
                    name=str(item["name"]),
                    argv=tuple(str(arg) for arg in item["argv"]),
                    stdin=str(item["stdin"]),
                    cwd=str(item["cwd"]),
                    env_keys=tuple(str(k) for k in item["env_keys"]),
                    env_redacted={str(k): str(v) for k, v in item["env_redacted"].items()},
                    timestamp=float(item["timestamp"]),
                    exit_code=int(item["exit_code"]),
                )
            )
        return records

    def assert_called(self, name: str, min_count: int = 1) -> list[FakeBinaryCall]:
        """Assert fake binary `name` was executed at least `min_count` times."""
        if isinstance(min_count, bool) or min_count < 1:
            raise ValueError(f"min_count must be >= 1, got {min_count!r}")
        matched = self.calls(name)
        if len(matched) < min_count:
            raise AssertionError(
                f"Expected fake binary {name!r} to be called at least {min_count} time(s), "
                f"got {len(matched)}"
            )
        return matched

    def assert_not_called(self, name: str) -> None:
        """Assert fake binary `name` was never invoked."""
        matched = self.calls(name)
        if matched:
            raise AssertionError(
                f"Expected fake binary {name!r} not to be called, got {len(matched)} call(s)"
            )

    def assert_no_secret_in_argv(self, secret_values: Collection[str]) -> int:
        """Assert none of the given secret literals appear in any recorded argv entry.

        Never includes raw secret values in raised assertion diagnostics and
        rejects empty secret collections to prevent vacuous passes.
        """
        secrets_clean = [s for s in secret_values if s]
        if not secrets_clean:
            raise ValueError("secret_values must contain at least one non-empty secret string")
        examined = 0
        for call in self.calls():
            for arg_idx, arg in enumerate(call.argv):
                examined += 1
                for secret_idx, secret in enumerate(secrets_clean):
                    if secret in arg:
                        raise AssertionError(
                            f"Secret #{secret_idx} leaked in argv[{arg_idx}] "
                            f"of fake binary {call.name!r}"
                        )
        return examined

    def reset(self) -> None:
        """Clear the call log and sequence counters while keeping installed shims."""
        root = self._require_root()
        if self.log_path.exists():
            self.log_path.unlink()
        counters_dir = root / "state" / "counters"
        if counters_dir.is_dir():
            for entry in counters_dir.iterdir():
                if entry.is_file():
                    entry.unlink()
