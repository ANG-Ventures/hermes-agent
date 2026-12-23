W=/Volumes/fleet-scratch/workspaces/default/t_e4eb0c02
cd $W/save && for f in $(find . -type f | sed 's|^\./||'); do cp $f $W/va/$f; done
