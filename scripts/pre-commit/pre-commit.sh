#!/usr/bin/env bash
# Pre-commit gate (fast): secret scan + shellcheck on staged files, then
# build/lint/security for every package touched by the staged change.
# Package set is derived from packages/ on disk; every step reports counts.
# Tests run in pre-push (heavier stage).
set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "$REPO_ROOT"
# shellcheck source=scripts/lib/hook-common.sh
. "$REPO_ROOT/scripts/lib/hook-common.sh"

ALL_PKGS="$(discover_packages)"
TOTAL_PKGS="$(echo "$ALL_PKGS" | wc -l | tr -d ' ')"
echo "packages discovered: $TOTAL_PKGS"

STAGED="$(git diff --cached --name-only --diff-filter=ACMR)"
STAGED_COUNT=0
[ -z "$STAGED" ] || STAGED_COUNT="$(echo "$STAGED" | wc -l | tr -d ' ')"
echo "staged files: $STAGED_COUNT"

echo "=== Step: secrets (gitleaks, staged) ==="
require_tool gitleaks
gitleaks git --staged --no-banner --redact "$REPO_ROOT"

echo "=== Step: shell scripts (staged) ==="
SHELL_FILES=""
if [ -n "$STAGED" ]; then
  SHELL_FILES="$(echo "$STAGED" | awk '/\.sh$/')"
fi
# shellcheck disable=SC2086
check_shell_scripts $SHELL_FILES
[ -n "$SHELL_FILES" ] || echo "shell scripts checked: 0 (none staged)"

CHANGED=""
[ -z "$STAGED" ] || CHANGED="$(echo "$STAGED" | changed_packages)"
if [ -z "$CHANGED" ]; then
  echo "changed packages: 0 of $TOTAL_PKGS — package steps not applicable"
  echo "=== All pre-commit checks passed (staged=$STAGED_COUNT, packages=0/$TOTAL_PKGS) ==="
  exit 0
fi
CHANGED_COUNT="$(echo "$CHANGED" | wc -l | tr -d ' ')"
echo "changed packages: $CHANGED_COUNT of $TOTAL_PKGS: $(echo "$CHANGED" | tr '\n' ' ')"

# shellcheck disable=SC2086
run_steps "build lint security" $CHANGED

# K8s smoke step removed: penguin-libs is a library repo with no deployable
# service; the old step called a k8s-alpha-deploy target whose scripts
# (tests/k8s/alpha/) do not exist, so it could only fail or be skipped.
echo "=== All pre-commit checks passed (staged=$STAGED_COUNT, packages=$CHANGED_COUNT/$TOTAL_PKGS) ==="
