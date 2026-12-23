#!/bin/bash
# sweep.sh LIST: one gated file at a time; results in ../res/
cd /Volumes/fleet-scratch/workspaces/default/t_dd7fefd8; mkdir -p res
while read -r f; do n=$(echo $f | tr / _); timeout 300 ./rt.sh $f > res/$n.txt 2>&1; echo "$f rc=$? $(grep -E '^[0-9]+ (passed|failed|error|skipped)|^=+ .*(passed|failed|error)|no tests ran' res/$n.txt | tail -1)"; done < $1
echo SWEEP-DONE
