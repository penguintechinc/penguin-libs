#!/usr/bin/env bash
# Pre-push gate: offline Helm validation only. There is no local alpha cluster;
# alpha deploys happen in the CI deploy path (dal2alpha), never from a push hook.
set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "$REPO_ROOT"

echo "=== Pre-push: Helm validation (offline) ==="

if ! command -v helm &>/dev/null; then
  echo "ERROR: helm not found; install helm to push."
  exit 1
fi

make helm-lint
make helm-template-alpha >/dev/null
make helm-template-beta >/dev/null

echo "=== Pre-push checks passed ==="
