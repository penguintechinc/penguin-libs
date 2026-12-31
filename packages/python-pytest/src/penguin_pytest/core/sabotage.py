"""Mutation-proof sabotage runner proving gates fail when invariants break.

Python port of `admin/test/sabotage-*.sh`: runs a gate against an unmutated
baseline copy (must pass with items > 0), applies one mutant at a time to
fresh copies, and fails on any `NO-OP`, `SURVIVED`, or broken baseline.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport


@dataclass(frozen=True)
class Mutant:
    """Single mutation specification applied to a copied fixture workspace.

    Pairs a short diagnostic label with a mutator callable that modifies the
    copied directory tree in place.
    """

    label: str
    mutator: Callable[[Path], None]
    description: str = ""

    @staticmethod
    def replace_text(
        label: str,
        rel_path: str,
        old: str,
        new: str,
        *,
        description: str = "",
        count: int = -1,
    ) -> Mutant:
        """Create a Mutant that replaces `old` with `new` inside one fixture file.

        If `old` is absent, the file stays unchanged so SabotageRunner flags the
        mutant as `NO-OP` rather than silently succeeding.
        """

        def _apply(root: Path) -> None:
            target = (root / rel_path).resolve()
            root_resolved = root.resolve()
            if root_resolved not in target.parents:
                raise ValueError(f"Mutant path {rel_path!r} escapes fixture root {root_resolved}")
            if not target.is_file():
                raise FileNotFoundError(f"Mutant target file not found: {rel_path!r}")
            original = target.read_text(encoding="utf-8")
            mutated = original.replace(old, new) if count < 0 else original.replace(old, new, count)
            target.write_text(mutated, encoding="utf-8")

        return Mutant(label=label, mutator=_apply, description=description)


def tree_digest(root: str | Path) -> str:
    """Compute a deterministic SHA-256 digest of files and symlinks under `root`.

    Used right after applying a mutant to catch NO-OP mutations that failed to
    alter the copied workspace.
    """
    base = Path(root).resolve()
    hasher = hashlib.sha256()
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
            hasher.update(f"L:{rel}->{os.readlink(item)}\n".encode())
        else:
            file_hash = hashlib.sha256(item.read_bytes()).hexdigest()
            hasher.update(f"F:{rel}:{file_hash}\n".encode())
    return hasher.hexdigest()


class SabotageRunner:
    """Execute a gate against an unmutated baseline and a sequence of mutants.

    Returns a GateReport summarizing baseline verification plus KILLED,
    SURVIVED, NO-OP, and ERROR outcomes for every mutant.
    """

    def __init__(self, *, prefix: str = "ptf-sabotage-") -> None:
        """Configure the temporary directory prefix used for isolated copies."""
        self._prefix = prefix

    def _copy_fixture(self, source_dir: Path, dest_dir: Path) -> None:
        """Copy the fixture tree preserving symlinks without mutating the source."""
        shutil.copytree(source_dir, dest_dir, symlinks=True)

    def _run_mutant(
        self,
        source_dir: Path,
        baseline_digest: str,
        gate: Callable[[Path], GateReport],
        mutant: Mutant,
        work_root: Path,
        index: int,
    ) -> CheckResult:
        """Copy the source tree, apply one mutant, and require the gate to fail."""
        mutant_dir = work_root / f"mutant-{index}"
        self._copy_fixture(source_dir, mutant_dir)
        start = time.monotonic()

        try:
            mutant.mutator(mutant_dir)
        except Exception as exc:
            duration_ms = (time.monotonic() - start) * 1000.0
            return CheckResult(
                name=f"mutant:{mutant.label}",
                status=CheckStatus.ERROR,
                items_checked=1,
                message=f"MUTATOR-ERROR: {type(exc).__name__}: {exc}",
                details={"outcome": "MUTATOR-ERROR", "description": mutant.description},
                duration_ms=duration_ms,
            )

        mutated_digest = tree_digest(mutant_dir)
        if mutated_digest == baseline_digest:
            duration_ms = (time.monotonic() - start) * 1000.0
            return CheckResult(
                name=f"mutant:{mutant.label}",
                status=CheckStatus.FAIL,
                items_checked=1,
                message=f"NO-OP: mutant {mutant.label!r} did not alter fixture tree",
                details={"outcome": "NO-OP", "description": mutant.description},
                duration_ms=duration_ms,
            )

        try:
            mutant_report = gate(mutant_dir)
        except AssertionError as exc:
            duration_ms = (time.monotonic() - start) * 1000.0
            return CheckResult(
                name=f"mutant:{mutant.label}",
                status=CheckStatus.PASS,
                items_checked=1,
                message=f"KILLED: gate raised AssertionError ({exc})",
                details={"outcome": "KILLED", "description": mutant.description},
                duration_ms=duration_ms,
            )
        except Exception as exc:
            duration_ms = (time.monotonic() - start) * 1000.0
            return CheckResult(
                name=f"mutant:{mutant.label}",
                status=CheckStatus.ERROR,
                items_checked=1,
                message=f"GATE-ERROR: unexpected {type(exc).__name__}: {exc}",
                details={"outcome": "GATE-ERROR", "description": mutant.description},
                duration_ms=duration_ms,
            )

        duration_ms = (time.monotonic() - start) * 1000.0
        if not mutant_report.passed:
            return CheckResult(
                name=f"mutant:{mutant.label}",
                status=CheckStatus.PASS,
                items_checked=1,
                message=(f"KILLED: gate failed {len(mutant_report.failed_checks)} check(s)"),
                details={
                    "outcome": "KILLED",
                    "description": mutant.description,
                    "gate_failed_checks": len(mutant_report.failed_checks),
                    "gate_items_checked": mutant_report.total_items_checked,
                },
                duration_ms=duration_ms,
            )
        return CheckResult(
            name=f"mutant:{mutant.label}",
            status=CheckStatus.FAIL,
            items_checked=1,
            message=f"SURVIVED: gate still passed after mutation {mutant.label!r}",
            details={
                "outcome": "SURVIVED",
                "description": mutant.description,
                "gate_items_checked": mutant_report.total_items_checked,
            },
            duration_ms=duration_ms,
        )

    def run(
        self,
        source_dir: str | Path,
        gate: Callable[[Path], GateReport],
        mutants: Sequence[Mutant],
        *,
        gate_name: str = "sabotage",
    ) -> GateReport:
        """Verify baseline passes with items > 0, then verify every mutant fails.

        Records NO-OP, SURVIVED, and broken baselines as failures in the
        returned GateReport.
        """
        report = GateReport(gate=gate_name)
        src = Path(source_dir).resolve()
        if not src.is_dir():
            report.add(
                CheckResult(
                    name="source-dir",
                    status=CheckStatus.FAIL,
                    items_checked=0,
                    message=f"Fixture source directory does not exist: {src}",
                )
            )
            return report
        if not mutants:
            report.add(
                CheckResult(
                    name="mutants-present",
                    status=CheckStatus.FAIL,
                    items_checked=0,
                    message="At least one mutant is required for a sabotage proof",
                )
            )
            return report

        with tempfile.TemporaryDirectory(prefix=self._prefix) as tmp:
            work_root = Path(tmp).resolve()
            baseline_dir = work_root / "baseline"
            self._copy_fixture(src, baseline_dir)
            baseline_digest = tree_digest(baseline_dir)

            base_start = time.monotonic()
            try:
                baseline_report = gate(baseline_dir)
            except Exception as exc:
                base_ms = (time.monotonic() - base_start) * 1000.0
                report.add(
                    CheckResult(
                        name="baseline",
                        status=CheckStatus.ERROR,
                        items_checked=0,
                        message=f"Baseline gate raised {type(exc).__name__}: {exc}",
                        duration_ms=base_ms,
                    )
                )
                return report

            base_ms = (time.monotonic() - base_start) * 1000.0
            if not baseline_report.passed:
                report.add(
                    CheckResult(
                        name="baseline",
                        status=CheckStatus.FAIL,
                        items_checked=baseline_report.total_items_checked,
                        message=(
                            f"Baseline gate failed ({len(baseline_report.failed_checks)} "
                            f"failed check(s), items={baseline_report.total_items_checked})"
                        ),
                        details={"baseline_passed": False},
                        duration_ms=base_ms,
                    )
                )
                return report

            report.add(
                CheckResult(
                    name="baseline",
                    status=CheckStatus.PASS,
                    items_checked=baseline_report.total_items_checked,
                    message=(
                        f"Baseline passed ({len(baseline_report.checks)} check(s), "
                        f"items={baseline_report.total_items_checked})"
                    ),
                    details={"baseline_checks": len(baseline_report.checks)},
                    duration_ms=base_ms,
                )
            )

            outcomes: dict[str, int] = {
                "KILLED": 0,
                "SURVIVED": 0,
                "NO-OP": 0,
                "MUTATOR-ERROR": 0,
                "GATE-ERROR": 0,
            }
            for idx, mutant in enumerate(mutants):
                result = self._run_mutant(src, baseline_digest, gate, mutant, work_root, idx)
                report.add(result)
                outcome = str(result.details.get("outcome", ""))
                if outcome in outcomes:
                    outcomes[outcome] += 1

            report.metadata.update(
                {
                    "baseline_items_checked": baseline_report.total_items_checked,
                    "mutants_total": len(mutants),
                    "killed": outcomes["KILLED"],
                    "survived": outcomes["SURVIVED"],
                    "noop": outcomes["NO-OP"],
                    "errors": outcomes["MUTATOR-ERROR"] + outcomes["GATE-ERROR"],
                }
            )
        return report
