"""Unit tests for SabotageRunner mutation proofs and NO-OP detection."""

from __future__ import annotations

from pathlib import Path

from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport
from penguin_pytest.core.sabotage import Mutant, SabotageRunner, tree_digest


def _policy_gate(root: Path) -> GateReport:
    """Sample gate verifying `policy.txt` requires `allow=false`."""
    policy = root / "policy.txt"
    text = policy.read_text(encoding="utf-8")
    ok = "allow=false" in text
    return GateReport(
        gate="policy",
        checks=[
            CheckResult(
                name="deny-by-default",
                status=CheckStatus.PASS if ok else CheckStatus.FAIL,
                items_checked=1,
                message="ok" if ok else "policy allows access",
            )
        ],
    )


def test_sabotage_runner_kills_mutants_and_detects_links(tmp_path: Path) -> None:
    """Verify baseline passes and effective mutants are reported as KILLED."""
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    (fixture / "policy.txt").write_text("allow=false\n", encoding="utf-8")
    (fixture / "link").symlink_to("policy.txt")
    assert len(tree_digest(fixture)) == 64

    def _overwrite_broken(root: Path) -> None:
        (root / "policy.txt").write_text("broken\n", encoding="utf-8")

    runner = SabotageRunner()
    report = runner.run(
        fixture,
        _policy_gate,
        [
            Mutant.replace_text("allow-true", "policy.txt", "allow=false", "allow=true"),
            Mutant(label="raises-assertion", mutator=_overwrite_broken),
        ],
        gate_name="policy-sabotage",
    )
    assert report.passed is True
    assert report.metadata["killed"] == 2
    assert report.metadata["survived"] == 0
    assert report.metadata["noop"] == 0

    def _asserting_gate(root: Path) -> GateReport:
        if "allow=false" not in (root / "policy.txt").read_text(encoding="utf-8"):
            raise AssertionError("denied missing")
        return _policy_gate(root)

    killed_by_exc = runner.run(
        fixture,
        _asserting_gate,
        [Mutant.replace_text("exc-kill", "policy.txt", "allow=false", "allow=true")],
    )
    assert killed_by_exc.passed is True
    assert killed_by_exc.metadata["killed"] == 1


def test_sabotage_runner_flags_noop_survivor_and_errors(tmp_path: Path) -> None:
    """Verify NO-OP, SURVIVED, mutator crashes, and gate crashes all fail."""
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    (fixture / "policy.txt").write_text("allow=false\ncomment=keep\n", encoding="utf-8")

    def _bad_mutator(_root: Path) -> None:
        raise RuntimeError("mutator boom")

    def _crashing_gate(root: Path) -> GateReport:
        if "crash" in (root / "policy.txt").read_text(encoding="utf-8"):
            raise ValueError("unexpected crash")
        return _policy_gate(root)

    runner = SabotageRunner()
    report = runner.run(
        fixture,
        _crashing_gate,
        [
            Mutant.replace_text("noop", "policy.txt", "does-not-exist", "x"),
            Mutant.replace_text("survivor", "policy.txt", "comment=keep", "comment=changed"),
            Mutant.replace_text("mut-escape", "../outside.txt", "a", "b"),
            Mutant(label="mut-crash", mutator=_bad_mutator),
            Mutant.replace_text("gate-crash", "policy.txt", "comment=keep", "crash"),
        ],
    )
    assert report.passed is False
    assert report.metadata["noop"] == 1
    assert report.metadata["survived"] == 1
    assert report.metadata["errors"] == 3


def test_sabotage_runner_fails_bad_inputs_and_broken_baseline(tmp_path: Path) -> None:
    """Verify missing dirs, empty mutants, and failing/crashing baselines fail closed."""
    runner = SabotageRunner()
    missing = runner.run(tmp_path / "missing", _policy_gate, [])
    assert missing.passed is False
    assert missing.checks[0].name == "source-dir"

    fixture = tmp_path / "fixture"
    fixture.mkdir()
    empty_mutants = runner.run(fixture, _policy_gate, [])
    assert empty_mutants.passed is False
    assert empty_mutants.checks[0].name == "mutants-present"

    (fixture / "policy.txt").write_text("allow=true\n", encoding="utf-8")
    bad_base = runner.run(
        fixture,
        _policy_gate,
        [Mutant.replace_text("m", "policy.txt", "true", "false")],
    )
    assert bad_base.passed is False
    assert bad_base.checks[0].name == "baseline"
    assert bad_base.checks[0].status is CheckStatus.FAIL

    def _boom(_root: Path) -> GateReport:
        raise RuntimeError("baseline crashed")

    crash_base = runner.run(
        fixture,
        _boom,
        [Mutant.replace_text("m", "policy.txt", "true", "false")],
    )
    assert crash_base.passed is False
    assert crash_base.checks[0].status is CheckStatus.ERROR
