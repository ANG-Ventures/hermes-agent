#!/bin/bash
# After `git merge --no-commit` is staged and the wip files are copied in, run in the clone root. Never commit the result.
# Needs scaffold.sh (cut from the brief), t_dd7f_shims.py beside the clone, uv 0.13.5.
set -eu
bash ../scaffold.sh 06
python3 ../t_dd7f_shims.py
python3 - <<'P'
p='persistence/authority/coordination.py'; s=open(p).read()
s=s.replace('DELEGATION_MAX_DELIVERY_ATTEMPTS = 8','DELEGATION_MAX_DELIVERY_ATTEMPTS = 10')
if 'PARKED = "parked"' not in s: s=s.replace('    DROPPED = "dropped"\n','    DROPPED = "dropped"\n    PARKED = "parked"\n',1)
open(p,'w').write(s)
p='tests/conftest.py'; s=open(p).read()
if 'TEST_PLACEMENT_ROOT_RECEIPT' not in s: s+='\nTEST_PLACEMENT_ROOT_RECEIPT = "/nonexistent/hermes-tests/placement-root-receipt"\n'
open(p,'w').write(s)
# the shim copies the fork's `logger = logging.getLogger(...)` into session_context without its import
p='gateway/session_context.py'; s=open(p).read()
if '\nimport logging\n' not in s: s=s.replace('\nlogger = logging.getLogger(__name__)','\nimport logging\nlogger = logging.getLogger(__name__)',1)
open(p,'w').write(s)
P
~/.hermes-worker/tools/uv-0.13.5-linux-x64/uv sync --locked --extra all --group dev --python 3.14
