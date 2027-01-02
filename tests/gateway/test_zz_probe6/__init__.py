"""What the /yolo probes 8, 9 and 10 (``test_zz_probe*.py``) share: the owner's words, restarts and the record files."""
import asyncio
import json
import pathlib
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from agent.i18n import t
from approval.gate import clear_session
from approval.yolo import switch_gateway_yolo
from gateway.slash_yolo import unsaved_off_note
from tests.gateway.test_routing_single_store import _routes
from tests.gateway.test_zz_probe4 import KEY, nxt, seed

DISK = "writes+file"


def reply(store, on, key=KEY):
    out = switch_gateway_yolo(key, on, store)
    clear_session(key)
    return out


def new(store, key=KEY):
    """As /new: the reset, then the boundary's clear; returns what the reply to /new then adds (``_handle_reset_command``)."""
    for call in (lambda: store.reset_session(key), lambda: store.set_session_yolo(key, None)):
        try:
            call()
        except Exception as exc:
            print("NEW FAILED", type(exc).__name__, exc)
    runner = SimpleNamespace(session_store=store)
    with ThreadPoolExecutor(1) as own_loop:  # some callers have a loop running
        note = own_loop.submit(lambda: asyncio.run(unsaved_off_note(runner, key))).result()
    return "disabled_unsaved" if note == "\n\n" + t("gateway.yolo.disabled_unsaved") else note or None


def folder(store):
    return store.sessions_dir / ".yolo"


def names(store):
    return sorted(p.name for p in folder(store).glob("*")) if folder(store).exists() else []


def row(store, key=KEY):
    raw = store._routing_persistence.routing.load_routing_entries(routing_scope=store._routing_scope()).get(key)
    return {k: v for k, v in json.loads(raw).items() if k.startswith("yolo")} if raw else None


def restart(open_store, store, n=2, src=None):
    got = []
    for _ in range(n):
        store.close_all_db_handles()
        store = open_store()
        got.append(nxt(store, src))
    print("AFTER", got, "ROW", row(store), "FILES", names(store))
    return got


def on(open_store):
    seed(open_store, True)
    s = open_store()
    _routes(s)
    return s


def ok(got, said=None, told=False):
    print("SAID", said)
    if told and said == "disabled_unsaved":
        return
    assert True not in got, ("WRONGLY ON", said)


def _stuck(mp, _store):
    def refuse(self, *a, **k):
        raise PermissionError("read-only folder")
    real = pathlib.Path.unlink
    mp.setattr(pathlib.Path, "unlink", lambda p, *a, **k: refuse(p) if p.parent.name == ".yolo" else real(p, *a, **k))


def _ons(open_store, s):
    got = []
    for _ in range(2):
        s.close_all_db_handles(); s = open_store(); _routes(s)
        got.append(any(e.yolo for e in s._entries.values()))
    print("AFTER", got)
    return got
