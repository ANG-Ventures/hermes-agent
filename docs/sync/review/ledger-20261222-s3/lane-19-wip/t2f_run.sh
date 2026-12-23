#!/bin/bash
# usage: t2f_run.sh <listfile> <results>
cd /Volumes/fleet-scratch/workspaces/default/t_2f5d4cfa/repo
W=/Volumes/fleet-scratch/workspaces/default/t_2f5d4cfa
export TMPDIR=$W/tmp TEST_GATE_NO_CACHE=1
mkdir -p $W/logs $W/tmp/h
while read -r f; do
  l=$W/logs/$(echo $f | tr / _).log
  timeout 600 ~/.hermes/scripts/test-gate --local env -u HERMES_HOME HOME=$W/tmp/h $PWD/.venv/bin/python -m pytest -q -rfE -p no:cacheprovider $f > $l 2>&1
  rc=$?
  echo "$rc $f :: $(grep -E '(passed|failed|error|skipped|no tests ran).* in ' $l | tail -1)" >> $2
done < $1
echo DONE >> $2
