. /Volumes/fleet-scratch/workspaces/default/t_e4eb0c02/env.sh
O=3307790714c38b4fbfd7e05aa9ec56c32ab7f6eb; REF=refs/heads/parity/s3/lane-12-wip
bash $W/save.sh; export GIT_INDEX_FILE=$W/wip.index; rm -f $GIT_INDEX_FILE; git read-tree $O
for f in $(cd $W/save && find . -type f | sed 's|^\./||'); do h=$(git hash-object -w $W/save/$f); m=$(git ls-files -s $f | cut -d' ' -f1); git update-index --add --cacheinfo ${m:-100644},$h,$f; done
t=$(git write-tree); unset GIT_INDEX_FILE
p=$(git ls-remote origin $REF | cut -f1); [ -n "$p" ] && git fetch -q origin $REF
c=$(git commit-tree $t -p ${p:-$O} -m "wip parity s3 lane 12 (t_e4eb0c02): checkpoint, not for assembly")
git push -q --no-verify origin $c:$REF 2>&1 | tail -3; git ls-remote origin $REF; git diff --stat $O $c | tail -1
