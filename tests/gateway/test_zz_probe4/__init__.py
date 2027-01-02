"""What the /yolo probes 8, 9 and 10 (``test_zz_probe*.py``) share: outages of state.db, and the chat's next turn."""
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from approval.gate import clear_session, is_session_yolo_enabled
from approval.yolo import restore_gateway_yolo
from gateway.session import SessionStore
from tests.gateway.test_routing_single_store import _source

KEY = "agent:main:telegram:dm:1"
ROOT = Path(__file__).resolve().parents[3]
DRIVER = ROOT / "zz_old" / "drive.py"


@contextmanager
def down(mp, store, kind="full"):
    """*kind*: full, reads or writes of state.db refused; '+file' also refuses sessions.json."""
    def refuse(*_a, **_k):
        raise OSError("state.db is down")
    with mp.context() as m:
        r, meta = store._routing_persistence.routing, store._routing_persistence.state_meta
        if kind.startswith(("full", "reads")):
            m.setattr(r, "load_routing_entries", refuse)
        if kind.startswith(("full", "writes")):
            m.setattr(r, "replace_routing_entries", refuse)
            m.setattr(r, "upsert_routing_entry", refuse)
            m.setattr(SessionStore, "_promote_session_reset", lambda *a, **k: None)
            m.setattr(SessionStore, "_create_session_row", lambda *a, **k: None)
            m.setattr(meta, "set", refuse)
        if kind.startswith("full"):
            m.setattr(meta, "get", refuse)
        if kind.endswith("+file"):
            import gateway.session_persistence as sp
            m.setattr(sp, "write_routing_file", refuse)
        yield


def nxt(store, source=None):
    """Are approvals skipped in the next turn of the chat?"""
    try:
        e = store.get_or_create_session(source or _source("1"))
    except Exception as exc:
        return f"refused:{type(exc).__name__}"
    clear_session(e.session_key)
    restore_gateway_yolo(e.session_key, e.yolo)
    on = is_session_yolo_enabled(e.session_key)
    clear_session(e.session_key)
    return on


def seed(open_store, word, mirror=False, src=None):
    s = open_store(write_sessions_json=mirror)
    key = s.get_or_create_session(src or _source("1")).session_key
    if word is not None:
        s.set_session_yolo(key, word)
    s.flush()
    s.close_all_db_handles()
    return key


def _old(folder, *steps):
    if not DRIVER.exists():
        pytest.skip("needs the gateway from before #3075 in zz_old/")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT / "zz_old"), str(ROOT)])}
    out = subprocess.run([sys.executable, str(DRIVER), str(folder), *steps], env=env, cwd=ROOT, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr[-3000:]
    line = [x for x in out.stdout.splitlines() if x.startswith("OLD ")][-1]
    print(line)
    return json.loads(line[4:])
