. /Volumes/fleet-scratch/workspaces/default/t_e4eb0c02/env.sh
while read -r f; do git checkout -q --merge -- "$f" 2>/dev/null; done < $W/unmerged.txt
echo conflicted gateway files: $(grep -rlE '^<<<<<<< ' gateway | wc -l)
bash $W/restore.sh; cd $W/va; python3 $W/scaf.py
