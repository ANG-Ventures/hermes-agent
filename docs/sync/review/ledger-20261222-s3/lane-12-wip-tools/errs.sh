W=/Volumes/fleet-scratch/workspaces/default/t_e4eb0c02
for f in "$@"; do grep -hE "^E   +[A-Za-z.]*(Error|Exception|Interrupted)?:" $W/logs/$(basename $f).log; done | sed 's/0x[0-9a-f]*//g;s#/srv/ci[^ ]*trees/[^/]*/##g' | cut -c1-200 | sort | uniq -c | sort -rn | head -${K:-30}
