#!/bin/bash
# usage: t.sh file...  one file per invocation; summary to ref/results.txt
cd /Volumes/fleet-scratch/workspaces/default/t_09a2b7c1/${TREE:-repo}
RT=/Volumes/fleet-scratch/workspaces/default/t_09a2b7c1/tmp; mkdir -p $RT ../ref/logs${TAG}
for f in "$@"; do
 SB=$(mktemp -d $RT/h.XXXX); mkdir $SB/.hermes $SB/tmp
 L=../ref/logs${TAG}/$(basename $f .py).log
 TEST_GATE_NO_CACHE=1 ~/.hermes/scripts/test-gate --local env -i HOME=$SB TMPDIR=$SB/tmp PATH=$PWD/.venv/bin:/usr/local/bin:/usr/bin:/bin TZ=UTC LANG=C.UTF-8 PYTHONHASHSEED=0 TOKIO_WORKER_THREADS=8 taskset -c 32-47 timeout 380 .venv/bin/python -m pytest $f -q -p no:cacheprovider -p no:randomly > $L 2>&1
 rc=$?
 echo "$f rc=$rc $(grep -E '^(=+ )?[0-9]+ (passed|failed|skipped|error)|no tests ran| (passed|failed|error)s?.* in [0-9]' $L | tail -1)" | tee -a ../ref/results${TAG}.txt
 rm -rf -- "$SB"
done
