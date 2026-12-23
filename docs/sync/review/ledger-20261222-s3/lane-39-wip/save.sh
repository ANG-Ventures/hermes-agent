#!/bin/bash
# save.sh: copy lane 39's files out of the staged merge (va) to ../out; with "push", commit them on a wip branch.
set -eu; export LC_ALL=C
W=/Volumes/fleet-scratch/workspaces/default/t_73425a23
cd "$W/va"
{ cat ../files.txt; comm -23 <(git diff --name-only | sort -u) <(git diff --name-only --diff-filter=U | sort -u); [ -f ../new_files.txt ] && cat ../new_files.txt; } | sort -u > ../changed.txt
rm -rf ../out && mkdir ../out
while read -r f; do mkdir -p "../out/$(dirname "$f")"; cp -p "$f" "../out/$f"; done < ../changed.txt
wc -l < ../changed.txt
if [ "${1:-}" = push ]; then
  [ -d ../wip ] || git worktree add -q ../wip -b parity/s3/lane-39-wip 3307790714c38b4fbfd7e05aa9ec56c32ab7f6eb 2>/dev/null || git worktree add -q ../wip -b parity/s3/lane-39-wip HEAD
  cp -a ../out/. ../wip/
  cd ../wip
  xargs git add -f -- < ../changed.txt
  git commit -q --no-verify -m "wip parity s3 lane 39 (t_73425a23)" || true
  git push -q https://github.com/ANG-Ventures/hermes-agent.git HEAD:refs/heads/parity/s3/lane-39-wip && git log -1 --oneline --stat | tail -40
fi
