#!/bin/bash
# rt.sh <outdir> <python> files...
o=$1; py=$2; shift 2; mkdir -p $o
for f in "$@"; do SB=$(mktemp -d /tmp/hooksbx-l46.XXXXXX); mkdir -p $SB/.hermes
 n=$(basename $f .py)
 env -u HERMES_HOME TEST_GATE_NO_CACHE=1 timeout 380 /home/ace/.local/bin/test-gate --local env HOME=$SB $py -m pytest -q -p no:cacheprovider $f > $o/$n.log 2>&1; rc=$?
 rm -rf -- "$SB"; echo "$n rc=$rc $(grep -E '^[0-9]+ (passed|failed|skipped)|passed|failed in|error' $o/$n.log | tail -1 | cut -c1-160)"
done
