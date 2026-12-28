"""Kill a cron store operation in a child process behind each of its writes."""
import json
import os
import subprocess
import sys

_KILL_CHILD = """
import os, sys
os.environ['HERMES_HOME'], mode, at = sys.argv[1], sys.argv[2], int(sys.argv[3])
import json
from cron import jobs as cj
from cron import runtime_state as rs
os.environ['HERMES_CRON_OVERRIDES'] = mode
step = 0
def write(fn):
    def run(*a, **kw):
        global step
        out = fn(*a, **kw)
        step += 1
        if step == at:
            os._exit(31)
        return out
    return run
import contextlib
real = rs.transaction
@contextlib.contextmanager
def transaction(cron_dir):
    with real(cron_dir) as conn:
        yield conn
    write(lambda: None)()
rs.transaction = transaction
cj.atomic_replace = write(cj.atomic_replace)
from cron import store_pair as pair
pair._restore_db = write(pair._restore_db)
pair._copy_db = write(pair._copy_db)
from pathlib import Path
unlink = Path.unlink
def unlink_mirror(path, *a, **kw):
    unlink(path, *a, **kw)
    if path.name == rs.RUNTIME_MIRROR_NAME:
        write(lambda: None)()
Path.unlink = unlink_mirror
if sys.argv[4] in ("full", "json"):
    home = Path(sys.argv[1])
    pair.restore(home / "backup", home)
elif sys.argv[4] == "remove":
    cj.remove_job(json.loads(sys.argv[6])[0])
elif sys.argv[4] != "repair":
    cj.save_jobs(json.loads(sys.argv[5]), replace=True, removed_ids=json.loads(sys.argv[6]),
                 prune_runtime=sys.argv[4] == "prune")
else:
    cj.load_jobs()
"""


def _kill_at_every_step(tmp_path, mode, definitions_only, op, supplied, removed, seed, observe):
    """``observe`` after a kill behind each committed write of *op* and behind the unlink of the
    runtime mirror; the last entry is the full run."""
    seen = []
    for step in range(1, 30):
        home = tmp_path / f"{op}-{step}"
        seed(home)
        (home / ".env").write_text(f"HERMES_CRON_OVERRIDES={mode}\nHERMES_CRON_DEFINITIONS_ONLY={definitions_only}\n")
        proc = subprocess.run(
            [sys.executable, "-c", _KILL_CHILD, str(home), mode, str(step), op, json.dumps(supplied),
             json.dumps(removed)],
            stdin=subprocess.DEVNULL, timeout=60, capture_output=True, text=True,
            env={**os.environ, "HERMES_CRON_DEFINITIONS_ONLY": definitions_only, "HERMES_HOME": str(home)})
        assert proc.returncode in (0, 31), proc.stderr
        seen.append(observe(home))
        if proc.returncode == 0:
            return seen
    raise AssertionError("the operation never finished")
