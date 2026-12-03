#!/usr/bin/env bash
# Write the runner's GIT_ALTERNATE_OBJECT_DIRECTORIES into the checkout's
# objects/info/alternates, so git can still read borrowed objects after
# run_tests.sh starts the suite under `env -i` (which drops the variable).
#
# Self-hosted runners check out with that variable pointing at a host mirror.
# A shallow fetch then stores only the objects the mirror lacks: for a squash
# commit whose tree is already in the mirror (the PR head had the same tree),
# that is the commit object alone. Without the alternate, `git merge-base HEAD`
# still works and `git archive HEAD` fails "not a tree object"
# (test_kanban_lineage_reap, main CI runs 47004351074 and 46476654249).
#
# Usage: persist_git_alternates.sh <repo>. No-op when the variable is unset or
# <repo> is not a git checkout; idempotent (adds only missing lines).
set -u
repo="${1:?usage: persist_git_alternates.sh <repo>}"
[ -n "${GIT_ALTERNATE_OBJECT_DIRECTORIES:-}" ] || exit 0
alt_file="$(git -C "$repo" rev-parse --path-format=absolute --git-path objects/info/alternates 2>/dev/null)" || exit 0
mkdir -p "$(dirname "$alt_file")" || exit 0
touch "$alt_file" || exit 0
printf '%s\n' "$GIT_ALTERNATE_OBJECT_DIRECTORIES" | tr ':' '\n' | while IFS= read -r dir; do
  [ -n "$dir" ] || continue
  grep -qxF -- "$dir" "$alt_file" || printf '%s\n' "$dir" >> "$alt_file"
done
exit 0
