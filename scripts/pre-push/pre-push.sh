#!/usr/bin/env bash
# Pre-push gate (heavier): for every ref being pushed, secret-scan the pushed
# commits and run build/lint/security/test for every package they touch.
# Reads git's pre-push stdin: <local ref> <local sha> <remote ref> <remote sha>.
set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "$REPO_ROOT"
# shellcheck source=scripts/lib/hook-common.sh
. "$REPO_ROOT/scripts/lib/hook-common.sh"

ZERO="0000000000000000000000000000000000000000"
ALL_PKGS="$(discover_packages)"
TOTAL_PKGS="$(echo "$ALL_PKGS" | wc -l | tr -d ' ')"
echo "packages discovered: $TOTAL_PKGS"

# base_for prints the commit a pushed sha is compared against: the remote sha
# when the branch exists remotely, else its merge-base with the branch's
# configured upstream tracking branch, else origin's default branch.
base_for() {
  local local_ref="$1" local_sha="$2" remote_sha="$3" branch_name upstream def
  if [ "$remote_sha" != "$ZERO" ] && git cat-file -e "$remote_sha^{commit}" 2>/dev/null; then
    echo "$remote_sha"
    return
  fi
  branch_name="${local_ref#refs/heads/}"
  upstream="$(git rev-parse --abbrev-ref "${branch_name}@{upstream}" 2>/dev/null || true)"
  if [ -n "$upstream" ] && git cat-file -e "$upstream^{commit}" 2>/dev/null; then
    git merge-base "$local_sha" "$upstream" || fail "no merge-base between $local_sha and $upstream"
    return
  fi
  def="$(git symbolic-ref -q --short refs/remotes/origin/HEAD || echo origin/main)"
  git merge-base "$local_sha" "$def" || fail "no merge-base between $local_sha and $def"
}

REFS=0
CHANGED_FILES=""
while read -r local_ref local_sha remote_ref remote_sha; do
  [ -n "${local_ref:-}" ] || continue
  if [ "$local_sha" = "$ZERO" ]; then
    echo "ref $remote_ref: deletion, nothing to check"
    REFS=$((REFS + 1))
    continue
  fi
  base="$(base_for "$local_ref" "$local_sha" "$remote_sha")"
  commits="$(git rev-list --count "$base..$local_sha")"
  echo "ref $local_ref -> $remote_ref: $commits commit(s) since ${base:0:12}"
  echo "=== Step: secrets (gitleaks, pushed commits) ==="
  require_tool gitleaks
  gitleaks git --no-banner --redact --log-opts="$base..$local_sha" "$REPO_ROOT"
  CHANGED_FILES="$CHANGED_FILES
$(git diff --name-only --diff-filter=ACMR "$base" "$local_sha")"
  REFS=$((REFS + 1))
done
[ "$REFS" -gt 0 ] || fail "pre-push received 0 refs on stdin — nothing was examined"

CHANGED="$(echo "$CHANGED_FILES" | changed_packages)"
if [ -z "$CHANGED" ]; then
  echo "changed packages: 0 of $TOTAL_PKGS — package steps not applicable"
  echo "=== Pre-push checks passed (refs=$REFS, packages=0/$TOTAL_PKGS) ==="
  exit 0
fi
CHANGED_COUNT="$(echo "$CHANGED" | wc -l | tr -d ' ')"
echo "changed packages: $CHANGED_COUNT of $TOTAL_PKGS: $(echo "$CHANGED" | tr '\n' ' ')"

# shellcheck disable=SC2086
run_steps "build lint security test" $CHANGED

# K8s alpha E2E removed: library repo, no deployable service; the old step
# called k8s-alpha-deploy whose tests/k8s/alpha/ scripts do not exist.
echo "=== Pre-push checks passed (refs=$REFS, packages=$CHANGED_COUNT/$TOTAL_PKGS) ==="
