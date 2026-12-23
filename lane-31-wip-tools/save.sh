cd $HERMES_KANBAN_WORKSPACE/repo; for f in $(cat ../files.txt ../extra.txt 2>/dev/null); do mkdir -p ../resolved/$(dirname $f); cp $f ../resolved/$f; done
