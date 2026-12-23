W=/Volumes/fleet-scratch/workspaces/default/t_e4eb0c02
cd $W/va
for f in $(cat $W/files.txt $W/extra.txt); do mkdir -p $W/save/$(dirname $f); cp $f $W/save/$f; done
