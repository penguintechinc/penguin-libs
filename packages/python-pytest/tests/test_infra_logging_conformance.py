"""Offline self-tests for penguin_pytest.infra.logging_conformance."""

from __future__ import annotations

from pathlib import Path

from penguin_pytest.infra import check_logging_conformance


def test_logging_conformance_passes_all_languages_and_prunes(tmp_path: Path) -> None:
    """Compliant Python, Go, Rust, and JS/TS service files pass while tests/worktrees prune."""
    py_dir = tmp_path / "services" / "api"
    py_dir.mkdir(parents=True)
    (py_dir / "app.py").write_text(
        "from penguintechinc_utils.logging import get_logger\nlogger = get_logger(__name__)\n",
        encoding="utf-8",
    )
    (py_dir / "helper.py").write_text("import penguin_logging\n", encoding="utf-8")
    (py_dir / "test_ignored.py").write_text("print('allowed in tests')\n", encoding="utf-8")

    go_dir = tmp_path / "services" / "worker"
    go_dir.mkdir(parents=True)
    (go_dir / "main.go").write_text(
        'package main\nimport "github.com/penguintechinc/penguin-libs/packages/go-logging"\n'
        '// fmt.Println("commented")\nfunc main() { _ = "log.Print(ignored)" }\n',
        encoding="utf-8",
    )
    (go_dir / "main_test.go").write_text('package main\nfunc T() { fmt.Println("ok") }\n')

    rs_dir = tmp_path / "src"
    rs_dir.mkdir(parents=True)
    (rs_dir / "lib.rs").write_text(
        'use tracing::info;\n/* println!("block"); */\npub fn run() { info!("ok"); }\n',
        encoding="utf-8",
    )

    js_dir = tmp_path / "services" / "web"
    js_dir.mkdir(parents=True)
    (js_dir / "index.ts").write_text(
        '// console.log("ignored")\nexport const ready = true;\n',
        encoding="utf-8",
    )

    for ignored in (".worktrees", "node_modules", "vendor", ".venv", "__pycache__", "tests"):
        bad_dir = tmp_path / "services" / ignored
        bad_dir.mkdir(parents=True)
        (bad_dir / "bad.py").write_text("print('must be pruned')\n", encoding="utf-8")

    report = check_logging_conformance(tmp_path, check_js_ts=True)
    assert report.passed, report.to_table()
    assert report.metadata["counts"] == {"python": 2, "go": 1, "rust": 1, "js_ts": 1}


def test_logging_conformance_fails_on_zero_files(tmp_path: Path) -> None:
    """Missing source directories fail loudly with items_checked == 0."""
    report = check_logging_conformance(tmp_path, source_dirs=("missing",))
    assert not report.passed
    assert report.total_items_checked == 0


def test_logging_conformance_catches_missing_imports_and_banned_calls(tmp_path: Path) -> None:
    """Missing sanctioned imports, banned calls, and syntax errors all fail loudly."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "bad.py").write_text(
        "import logging\nlogging.basicConfig(level=10)\nprint('nope')\n",
        encoding="utf-8",
    )
    (src / "broken.py").write_text("def broken(:\n", encoding="utf-8")
    (src / "bad.go").write_text('package main\nfunc f() { fmt.Println("hi") }\n')
    (src / "bad.rs").write_text('fn main() { eprintln!("err"); }\n')
    (src / "bad.js").write_text("console.log('hi');\n")

    report = check_logging_conformance(tmp_path, source_dirs=("src",), check_js_ts=True)
    assert not report.passed
    failed = {c.name for c in report.failed_checks}
    assert {
        "logging-python-parse",
        "logging-python-imports",
        "logging-python-banned",
        "logging-go-imports",
        "logging-go-banned",
        "logging-rust-imports",
        "logging-rust-banned",
        "logging-js-ts-banned",
    }.issubset(failed)
