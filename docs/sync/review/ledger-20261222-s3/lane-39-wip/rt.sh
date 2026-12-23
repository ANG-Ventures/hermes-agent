#!/bin/bash
# rt.sh FILE... : one pytest process per file, 16 cores, summary only
cd /Volumes/fleet-scratch/workspaces/default/t_73425a23/tt; . .venv/bin/activate
export TOKIO_WORKER_THREADS=4
mkdir -p ../logs
one(){ l=../logs/$(echo "$1"|tr / _).log; timeout 380 taskset -c 0-15 python -m pytest -q --no-header -p no:cacheprovider "$1" >"$l" 2>&1; rc=$?; echo "rc=$rc $1 :: $(grep -aE '[0-9]+ (passed|failed|error)' "$l"|tail -1)"; }
export -f one
printf '%s\n' "$@" | xargs -P 6 -I{} bash -c 'one {}'
