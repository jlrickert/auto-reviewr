#!/usr/bin/env bash
set -euo pipefail

# Create a PR in jlrickert/pr-dummy by applying one or more diffs from examples/.
#
# Default:
#   ./apply_pr_dummy_example_patches.sh
#
# applies examples/04-readme.diff. Against the fixtures from
# ./apply_pr_dummy_fixtures.sh, that default diff produces exactly one
# deterministic review finding: docs.link-target.
#
# Pass explicit patch paths to apply a different set:
#   ./apply_pr_dummy_example_patches.sh examples/01-user-search.diff

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${REPO:-jlrickert/pr-dummy}"
REPO_URL="${REPO_URL:-git@github.com:jlrickert/pr-dummy.git}"
BRANCH_PREFIX="${BRANCH_PREFIX:-pr-review-agent-example}"
WORKDIR="${WORKDIR:-}"

die() {
  echo "$*" >&2
  exit 1
}

require_tools() {
  if ! command -v gh >/dev/null 2>&1; then
    die "GitHub CLI is required. Install gh, then run: gh auth login -h github.com"
  fi
  if ! auth_status="$(gh auth status -h github.com 2>&1)"; then
    echo "GitHub CLI is not authenticated for github.com." >&2
    echo "$auth_status" >&2
    echo "Run: gh auth login -h github.com" >&2
    exit 1
  fi
  if ! command -v git >/dev/null 2>&1; then
    die "git is required to clone, commit, and push the PR branch."
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    die "python3 is required to verify the default example finding count."
  fi
}

default_branch() {
  if [[ -n "${BASE_BRANCH:-}" ]]; then
    echo "$BASE_BRANCH"
    return
  fi
  gh repo view "$REPO" --json defaultBranchRef --jq '.defaultBranchRef.name'
}

prepare_workdir() {
  if [[ -z "$WORKDIR" ]]; then
    workdir="$(mktemp -d "${TMPDIR:-/tmp}/pr-dummy-example.XXXXXX")"
    cleanup_workdir=true
  else
    workdir="$WORKDIR"
    cleanup_workdir=false
    mkdir -p "$workdir"
  fi
}

cleanup() {
  if [[ "${cleanup_workdir:-false}" == true ]]; then
    rm -rf "$workdir"
  fi
}

resolve_patch() {
  local patch_path="$1"
  if [[ -f "$patch_path" ]]; then
    cd "$(dirname "$patch_path")"
    printf '%s/%s\n' "$(pwd)" "$(basename "$patch_path")"
    return
  fi
  if [[ -f "$SCRIPT_DIR/$patch_path" ]]; then
    cd "$(dirname "$SCRIPT_DIR/$patch_path")"
    printf '%s/%s\n' "$(pwd)" "$(basename "$patch_path")"
    return
  fi
  die "Patch not found: $patch_path"
}

review_finding_count() {
  local diff_path="$1"
  PYTHONPATH="$SCRIPT_DIR" python3 - "$diff_path" <<'PY'
import sys
from pathlib import Path

from pr_review_agent import DEFAULT_RULES, ReviewEngine, load_diff_file

review = ReviewEngine(DEFAULT_RULES).review(load_diff_file(Path(sys.argv[1])))
for finding in review.findings:
    print(f"{finding.rule_id} {finding.location}", file=sys.stderr)
print(len(review.findings))
PY
}

require_tools
BASE_BRANCH="$(default_branch)"
if [[ -z "$BASE_BRANCH" ]]; then
  die "Could not determine the default branch for $REPO. Set BASE_BRANCH explicitly."
fi

default_patch=false
if [[ "$#" -eq 0 ]]; then
  default_patch=true
  patch_args=("examples/04-readme.diff")
else
  patch_args=("$@")
fi

patch_files=()
for patch_arg in "${patch_args[@]}"; do
  patch_files+=("$(resolve_patch "$patch_arg")")
done

expected_findings="${EXPECTED_FINDINGS:-}"
if [[ "$default_patch" == true && -z "$expected_findings" ]]; then
  expected_findings=1
fi

timestamp="$(date -u +%Y%m%d-%H%M%S)"
branch="${BRANCH_PREFIX}-${timestamp}"
patch_names="$(printf '%s\n' "${patch_args[@]}" | paste -sd ', ' -)"
title="Apply PR review example patch ${timestamp}"

prepare_workdir
trap cleanup EXIT

echo "Cloning $REPO_URL into $workdir"
if ! git clone "$REPO_URL" "$workdir/repo"; then
  echo "Could not clone $REPO_URL." >&2
  echo "Confirm SSH access works: ssh -T git@github.com" >&2
  echo "Or override REPO_URL with an HTTPS URL for this run." >&2
  exit 1
fi
cd "$workdir/repo"

git fetch origin "$BASE_BRANCH"
git switch -c "$branch" "origin/$BASE_BRANCH"

if ! git config user.name >/dev/null; then
  git config user.name "PR Review Agent Smoke"
fi
if ! git config user.email >/dev/null; then
  git config user.email "pr-review-agent-smoke@users.noreply.github.com"
fi

for patch_file in "${patch_files[@]}"; do
  echo "Applying $patch_file"
  if ! git apply --check --recount "$patch_file"; then
    echo "Patch failed to apply: $patch_file" >&2
    echo "Run ./apply_pr_dummy_fixtures.sh first and merge that PR, or set BASE_BRANCH to a fixture branch." >&2
    exit 1
  fi
  git apply --recount "$patch_file"
done

if git diff --quiet; then
  echo "Example patches produced no changes; no PR created."
  exit 0
fi

review_diff="$workdir/review.diff"
git diff "origin/$BASE_BRANCH"...HEAD >"$review_diff"

if [[ -n "$expected_findings" ]]; then
  echo "Verifying deterministic review finding count is $expected_findings"
  finding_count="$(review_finding_count "$review_diff")"
  if [[ "$finding_count" != "$expected_findings" ]]; then
    echo "Expected $expected_findings finding(s), got $finding_count." >&2
    exit 1
  fi
fi

git add -A
git commit -m "Apply PR review example patches"
git push --set-upstream origin "$branch"

gh pr create \
  --repo "$REPO" \
  --base "$BASE_BRANCH" \
  --head "$branch" \
  --title "$title" \
  --body "Applies example patch(es): ${patch_names}. Default patch is expected to produce one deterministic review finding."
