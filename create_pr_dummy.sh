#!/usr/bin/env bash
set -euo pipefail

# Create a small random smoke-test PR in jlrickert/pr-dummy.
#
# This intentionally does not install fixtures or apply the sample diffs. Use:
#   ./apply_pr_dummy_fixtures.sh
#   ./apply_pr_dummy_example_patches.sh
# for the deterministic fixture and example-patch flows.

REPO="${REPO:-jlrickert/pr-dummy}"
REPO_URL="${REPO_URL:-git@github.com:jlrickert/pr-dummy.git}"
BRANCH_PREFIX="${BRANCH_PREFIX:-pr-review-agent-smoke}"
WORKDIR="${WORKDIR:-}"

die() {
  echo "$*" >&2
  exit 1
}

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

if [[ -z "${BASE_BRANCH:-}" ]]; then
  if ! BASE_BRANCH="$(gh repo view "$REPO" --json defaultBranchRef --jq '.defaultBranchRef.name' 2>/dev/null)"; then
    echo "Cannot access GitHub repository $REPO with the current gh account." >&2
    echo "Confirm the repository exists and your account has access." >&2
    echo "To create the expected test repo, run: gh repo create $REPO --public" >&2
    exit 1
  fi
fi

if [[ -z "$BASE_BRANCH" ]]; then
  die "Could not determine the default branch for $REPO. Set BASE_BRANCH explicitly."
fi

timestamp="$(date -u +%Y%m%d-%H%M%S)"
branch="${BRANCH_PREFIX}-${timestamp}"
title="Smoke PR for PR review agent ${timestamp}"

if [[ -z "$WORKDIR" ]]; then
  workdir="$(mktemp -d "${TMPDIR:-/tmp}/pr-dummy.XXXXXX")"
  cleanup_workdir=true
else
  workdir="$WORKDIR"
  cleanup_workdir=false
  mkdir -p "$workdir"
fi

cleanup() {
  if [[ "$cleanup_workdir" == true ]]; then
    rm -rf "$workdir"
  fi
}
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

smoke_dir="smoke-tests/${timestamp}"
mkdir -p "$smoke_dir"

created_files=(
  "$smoke_dir/README.md"
  "$smoke_dir/metadata.json"
  "$smoke_dir/review-target.txt"
)

cat >"${created_files[0]}" <<EOF
# PR Review Agent Smoke Test

Created at: ${timestamp} UTC

This throwaway change exists to trigger the local PR review webhook flow.
EOF

cat >"${created_files[1]}" <<EOF
{
  "createdAt": "${timestamp} UTC",
  "repository": "${REPO}",
  "baseBranch": "${BASE_BRANCH}",
  "headBranch": "${branch}"
}
EOF

cat >"${created_files[2]}" <<EOF
Smoke review target
===================

This additional file makes the generated PR change multiple files so the
webhook path exercises multi-file PR loading.
EOF

git add "${created_files[@]}"
git commit -m "$title"
git push --set-upstream origin "$branch"

gh pr create \
  --repo "$REPO" \
  --base "$BASE_BRANCH" \
  --head "$branch" \
  --title "$title" \
  --body "Smoke-test PR created to trigger the local PR review webhook flow."
