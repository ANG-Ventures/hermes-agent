# t.sh <test files>: one file at a time through the gate, hermetic
. /Volumes/fleet-scratch/workspaces/default/t_e4eb0c02/env.sh
for f in "$@"; do
  o=$(env -u HERMES_HOME -u __HERMES_ACTIVATED -u HERMES_KANBAN_DB -u HERMES_KANBAN_TASK -u INVOCATION_ID HOME=$SB HERMES_DISABLE_LAZY_INSTALLS=1 timeout 380 test-gate .venv/bin/python -m pytest $f -q -p no:randomly -x --maxfail=1000 --tb=short 2>&1)
  mkdir -p $W/logs; echo "$o" > $W/logs/$(basename $f).log
  echo "== $f :: $(echo "$o" | grep -E '^(=+ )?[0-9]+ (passed|failed|error|skipped)|passed|failed|error' | tail -1)"; echo "$o" | grep -E '^(FAILED|ERROR)' | cut -c1-200 | head -${N:-14}
done
