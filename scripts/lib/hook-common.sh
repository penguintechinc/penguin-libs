#!/usr/bin/env bash
# Shared helpers for the pre-commit and pre-push hooks.
# Package lists are derived from what exists under packages/ (never hardcoded),
# and every step counts what it examined: zero examined is a FAILURE.
# Bash 3.2 compatible (no associative arrays, no mapfile).

# fail prints an error and exits non-zero; used for every gate violation.
fail() {
  echo "FAIL: $*" >&2
  exit 1
}

# require_tool fails loudly when a gating tool is missing instead of skipping it.
require_tool() {
  command -v "$1" >/dev/null 2>&1 || fail "required tool '$1' not found on PATH (install it; gates never skip)"
}

# pkg_kind prints the toolchain kind of a package directory from its manifest.
pkg_kind() {
  local dir="$1"
  if [ -f "$dir/go.mod" ]; then echo go
  elif [ -f "$dir/Cargo.toml" ]; then echo rust
  elif [ -f "$dir/pubspec.yaml" ]; then echo flutter
  elif [ -f "$dir/package.json" ]; then echo node
  elif [ -f "$dir/pyproject.toml" ]; then echo python
  else echo unknown
  fi
}

# discover_packages prints every packages/<name> dir that has a known manifest;
# fails if none are found (a scanner pointed at the wrong root must not pass).
discover_packages() {
  local d found=0
  for d in packages/*/; do
    d="${d%/}"
    [ -d "$d" ] || continue
    if [ "$(pkg_kind "$d")" != unknown ]; then
      echo "$d"
      found=$((found + 1))
    fi
  done
  [ "$found" -gt 0 ] || fail "discovered 0 packages under packages/ — wrong root?"
}

# changed_packages maps a newline-separated file list (stdin) to the existing
# package dirs it touches, deduplicated; packages removed by the change are ignored.
changed_packages() {
  local f pkg
  while IFS= read -r f; do
    case "$f" in
      packages/*/*) pkg="packages/$(echo "$f" | cut -d/ -f2)" ;;
      *) continue ;;
    esac
    if [ -d "$pkg" ] && [ "$(pkg_kind "$pkg")" != unknown ]; then
      echo "$pkg"
    fi
  done | sort -u
}

# py_dirs prints which of src/ and tests/ exist in the current python package.
py_dirs() {
  local d out=""
  for d in src tests; do
    [ -d "$d" ] && out="$out $d"
  done
  [ -n "$out" ] || fail "$(pwd): no src/ or tests/ directory to check"
  echo "$out"
}

# node_ready fails unless the node package has dependencies installed.
node_ready() {
  [ -d node_modules ] || fail "$(pwd): node_modules missing — run 'npm ci' in this package first"
}

# run_step runs one named step (build|lint|security|test) inside one package.
# Each tool invocation propagates its exit status (set -e); nothing is masked.
run_step() {
  local step="$1" pkg="$2" kind dirs
  kind="$(pkg_kind "$pkg")"
  echo "--- $step: $pkg ($kind)"
  (
    cd "$pkg" || fail "cannot cd into $pkg"
    case "$kind:$step" in
      go:build) require_tool go; go build ./... ;;
      go:lint) require_tool golangci-lint; golangci-lint run ./... ;;
      go:security) require_tool gosec; require_tool govulncheck; gosec -quiet ./... && govulncheck ./... ;;
      go:test) require_tool go; go test -race ./... ;;
      python:build)
        require_tool python3
        dirs="$(py_dirs)"
        # shellcheck disable=SC2086
        python3 -m compileall -q $dirs ;;
      python:lint)
        require_tool ruff
        dirs="$(py_dirs)"
        # shellcheck disable=SC2086
        ruff check $dirs && ruff format --check $dirs ;;
      python:security)
        require_tool bandit
        [ -d src ] || fail "$pkg: no src/ to scan"
        if grep -q '^\[tool\.bandit\]' pyproject.toml; then
          bandit -q -r src -c pyproject.toml
        else
          bandit -q -r src -ll
        fi ;;
      python:test)
        require_tool pytest
        [ -d tests ] || fail "$pkg: no tests/ directory"
        pytest tests/ -q --tb=short ;;
      node:build) require_tool npm; node_ready; npm run --silent build ;;
      node:lint) require_tool npm; node_ready; npm run --silent lint ;;
      node:security) require_tool npm; npm audit --omit=dev ;;
      node:test) require_tool npm; node_ready; npm test --silent ;;
      rust:build) require_tool cargo; cargo check --workspace --all-targets --quiet ;;
      rust:lint) require_tool cargo; cargo fmt --all --check && cargo clippy --workspace --all-targets --quiet -- -D warnings ;;
      rust:security) require_tool cargo-deny; cargo deny check ;;
      rust:test) require_tool cargo; cargo test --workspace --quiet ;;
      flutter:build) require_tool flutter; flutter pub get >/dev/null ;;
      flutter:lint) require_tool flutter; flutter analyze ;;
      flutter:security) require_tool gitleaks; gitleaks dir --no-banner --redact . ;;
      flutter:test) require_tool flutter; flutter test ;;
      *) fail "$pkg: no '$step' implementation for kind '$kind'" ;;
    esac
  )
}

# run_steps runs each named step over every package given and asserts the
# examined count equals the package count (and is non-zero).
run_steps() {
  local steps="$1"; shift
  local step pkg n
  [ "$#" -gt 0 ] || fail "run_steps called with an empty package set"
  for step in $steps; do
    echo "=== Step: $step ==="
    n=0
    for pkg in "$@"; do
      run_step "$step" "$pkg"
      n=$((n + 1))
    done
    if [ "$n" -ne "$#" ] || [ "$n" -eq 0 ]; then fail "$step examined $n of $# packages"; fi
    echo "=== $step: $n package(s) examined, all passed ==="
  done
}

# check_shell_scripts runs bash -n and shellcheck over the given shell files.
check_shell_scripts() {
  local f n=0
  [ "$#" -gt 0 ] || return 0
  require_tool shellcheck
  for f in "$@"; do
    bash -n "$f"
    shellcheck -x "$f"
    n=$((n + 1))
  done
  echo "shell scripts checked: $n"
}
