#!/usr/bin/env bash
set -euo pipefail

# Create a PR in jlrickert/pr-dummy by applying one or more diffs from examples/.
#
# Default:
#   ./apply_pr_dummy_example_patches.sh
#
# applies examples/04-readme.diff. Against the fixtures from
# ./apply_pr_dummy_fixtures.sh, that default diff produces exactly one local
# fixture issue: README.md links to docs/environment-setup.md, which is absent.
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
    die "python3 is required to verify the default example fixture issue count."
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

fixture_issue_count() {
  local diff_path="$1"
  python3 - "$diff_path" <<'PY'
import os
import posixpath
import re
import sys
from pathlib import PurePosixPath

diff_path = sys.argv[1]
link_re = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
changed_paths = set()
added_links = []
current_path = ""

with open(diff_path, "r", encoding="utf-8") as handle:
    for raw_line in handle:
        line = raw_line.rstrip("\n")
        if line.startswith("diff --git "):
            parts = line.split()
            current_path = parts[3][2:] if len(parts) >= 4 and parts[3].startswith("b/") else ""
            if current_path:
                changed_paths.add(current_path)
            continue
        if line.startswith("+++ "):
            path = line[4:].strip()
            current_path = "" if path == "/dev/null" else path.removeprefix("b/")
            if current_path:
                changed_paths.add(current_path)
            continue
        if not current_path.endswith(".md") or not line.startswith("+") or line.startswith("+++"):
            continue
        for target in link_re.findall(line[1:]):
            if target.startswith(("http://", "https://", "#", "mailto:")):
                continue
            base = str(PurePosixPath(current_path).parent)
            normalized = posixpath.normpath(posixpath.join("" if base == "." else base, target))
            if normalized in changed_paths or os.path.exists(normalized):
                continue
            added_links.append((current_path, target, normalized))

for source, target, normalized in added_links:
    print(f"missing-doc-link {source} -> {target} ({normalized})", file=sys.stderr)
print(len(added_links))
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
  echo "Verifying local fixture issue count is $expected_findings"
  finding_count="$(fixture_issue_count "$review_diff")"
  if [[ "$finding_count" != "$expected_findings" ]]; then
    echo "Expected $expected_findings fixture issue(s), got $finding_count." >&2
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
  --body "Applies example patch(es): ${patch_names}. Default patch is expected to produce one local README fixture issue."
