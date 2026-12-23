#!/bin/bash
# t.sh file...   one gated hermetic invocation per file
cd /Volumes/fleet-scratch/workspaces/default/t_702c8a4b/${TREE:-repo}
for f in "$@"; do
  n=$(echo $f|tr / _); SB=$(mktemp -d /tmp/t702-XXXXXX); mkdir -p $SB/.hermes
  TEST_GATE_NO_CACHE=1 TEST_GATE_REMOTE=0 timeout 380 taskset -c ${CORES:-0-15} ~/.hermes-worker/repo/scripts/test-gate --local env -u HERMES_HOME -u HERMES_KANBAN_TASK -u HERMES_KANBAN_DB -u HERMES_KANBAN_BOARD -u HERMES_KANBAN_WORKSPACE -u HERMES_KANBAN_RUN_ID HOME=$SB $PWD/.venv/bin/python -m pytest -q -p no:cacheprovider --tb=short $f > ../ref/log-${TREE:-repo}-$n.txt 2>&1; rc=$?
  rm -rf -- $SB
  echo "$rc $f :: $(grep -aE '[0-9]+ (passed|failed|error|skipped)' ../ref/log-${TREE:-repo}-$n.txt | tail -1)"
done
