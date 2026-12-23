#!/bin/bash
# hermetic single-file test run in the scaffolded tree
cd $HERMES_KANBAN_WORKSPACE/repo
SB=$(mktemp -d); mkdir -p $SB/.hermes
timeout 380 env -i PATH="$PWD/.venv/bin:/usr/bin:/bin" HOME="$SB" TZ=UTC LANG=C.UTF-8 PYTHONHASHSEED=0 TMPDIR=$HERMES_KANBAN_WORKSPACE/tmp .venv/bin/python -m pytest -q -p no:cacheprovider -o addopts= --tb=short "$@" 2>&1
rm -rf "$SB"
