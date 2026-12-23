# one test file through the gate, hermetic
S=/Volumes/fleet-scratch/workspaces/default/t_fde56f72/sbh; mkdir -p $S/.hermes
TEST_GATE_NO_CACHE=1 ~/.hermes/scripts/test-gate --local taskset -c 12-27 env -i TOKIO_WORKER_THREADS=16 TMPDIR=$S/../tmp PATH="$PATH" HOME=$S TZ=UTC LANG=C.UTF-8 PYTHONHASHSEED=0 HERMES_DISABLE_LAZY_INSTALLS=1 $PWD/.venv/bin/python -m pytest -q -p no:cacheprovider --tb=short "$@" 
