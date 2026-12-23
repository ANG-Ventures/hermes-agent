env -i PATH="$PATH" HOME=$PWD/../sbh TZ=UTC LANG=C.UTF-8 HERMES_DISABLE_LAZY_INSTALLS=1 .venv/bin/python ../impcheck.py "$@" 2>&1
