W=/Volumes/fleet-scratch/workspaces/default/t_e4eb0c02
export SB=$W/sbhome; mkdir -p $SB/.hermes
cd $W/va
py() { env -u HERMES_HOME -u __HERMES_ACTIVATED -u HERMES_KANBAN_DB -u HERMES_KANBAN_TASK HOME=$SB HERMES_DISABLE_LAZY_INSTALLS=1 .venv/bin/python "$@"; }
