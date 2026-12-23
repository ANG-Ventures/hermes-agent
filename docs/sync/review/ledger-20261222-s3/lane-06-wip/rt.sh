#!/bin/bash
# hermetic single-file runner
cd /Volumes/fleet-scratch/workspaces/default/t_dd7fefd8/r
H=$(mktemp -d /Volumes/fleet-scratch/workspaces/default/t_dd7fefd8/h/XXXX); mkdir -p $H/.hermes
env -u HERMES_HOME -u HERMES_KANBAN_TASK -u HERMES_KANBAN_DB HOME=$H HERMES_PYTHON=$PWD/.venv/bin/python HERMES_DISABLE_LAZY_INSTALLS=1 TEST_GATE_NO_CACHE=1 taskset -c 0-15 /home/ace/.hermes/scripts/test-gate --local .venv/bin/python -m pytest -q -p no:cacheprovider -o addopts= "$@"
