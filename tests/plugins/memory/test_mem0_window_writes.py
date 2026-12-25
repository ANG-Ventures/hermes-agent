"""The maintenance window holds every tool that writes, and a write the store did not take says so.

Real local HTTP stores (see test_mem0_hindsight_backend); a tool is held with the store down and its
circuit breaker open, the way a maintenance finds it.
"""

import json
import time

import pytest

from plugins.memory.mem0 import _BREAKER_THRESHOLD, readdress, window
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _drain, make, stores  # noqa: F401

READS = {"mem0_profile", "mem0_search"}
# case -> (tool, what the agent asks for, the one write the store must then receive)
WRITES = {
    "conclude": ("mem0_conclude", {"conclusion": "the UPS is a PR3000"}, ("POST", "/memories")),
    "remember": ("mem0_remember", {"fact": "the UPS is a PR3000"}, ("POST", "/memories")),
    "supersede": ("mem0_remember", {"fact": "the NAS is at .20", "supersedes": "the NAS is at .10"},
                  ("POST", "/memories")),
    "forget": ("mem0_forget", {"memory_id": "live", "reason": "moved"}, ("PUT", "/memories/live")),
    "restore": ("mem0_forget", {"memory_id": "gone", "restore": True}, ("PUT", "/memories/gone")),
    "delete": ("mem0_delete", {"memory_id": "live"}, ("DELETE", "/memories/live")),
}


def _use(p, tool, args):
    # mem0_remember is dispatched by tools/mem0_remember_tool.py, straight to the provider.
    return p.remember(**args) if tool == "mem0_remember" else _call(p, tool, **args)


def _seed(mem0):
    mem0.seed("live", "the NAS is at .10")
    mem0.seed("gone", "[FORGOTTEN] old", forgotten=True, original_text="the DNS is AdGuard")


def _writes(store):
    return [(c[0], c[1]) for c in store.calls if c[0] in ("PUT", "DELETE") or c[:2] == ("POST", "/memories")]


def _trip(p):
    p._consecutive_failures, p._breaker_open_until = _BREAKER_THRESHOLD, time.monotonic() + 60


def _journal():
    path = window.journal_path()
    return path.read_text(encoding="utf-8") if path.exists() else ""


@pytest.fixture
def open_window(stores, make):  # noqa: F811
    mem0, _, home = stores
    _seed(mem0)
    p = make()
    assert window.main(["open", "--minutes", "5"]) == 0
    return p, mem0


def test_every_tool_that_writes_is_covered_here(make):  # noqa: F811
    from tools import mem0_remember_tool  # noqa: F401
    from tools.registry import registry
    names = {s["name"] for s in make().get_tool_schemas()}
    names |= {n for n in registry.get_all_tool_names() if n.startswith("mem0_")}
    assert names - READS == {tool for tool, _, _ in WRITES.values()}


@pytest.mark.parametrize("case", WRITES)
def test_a_held_write_reaches_the_store_once_at_close(open_window, case):
    p, mem0 = open_window
    tool, args, write = WRITES[case]
    mem0.stop()
    _trip(p)
    out = _use(p, tool, args)
    assert "journaled" in out["result"] and "Do not re-issue" in out["result"] and "error" not in out
    assert mem0.calls == [] and len(_journal().splitlines()) == 1
    held = _journal()

    mem0.start()
    assert window.main(["close"]) == 0
    assert _writes(mem0) == [write]
    # A replay that crashed before it removed the journal runs again: no second write.
    window.journal_path().write_text(held, encoding="utf-8")
    assert window.main(["replay"]) == 0
    assert _writes(mem0) == [write]


def test_the_replayed_writes_have_the_effect_the_tool_promises(open_window, stores):  # noqa: F811
    p, mem0 = open_window
    _, _, home = stores
    mem0.seed("wrong", "a wrong fact")
    p.remember("the NAS is at .20", supersedes="the NAS is at .10")
    for case in ("forget", "restore"):
        _use(p, *WRITES[case][:2])
    _call(p, "mem0_delete", memory_id="wrong")
    assert _writes(mem0) == []
    assert window.main(["close"]) == 0
    assert _writes(mem0) == [("POST", "/memories"), ("PUT", "/memories/live"), ("PUT", "/memories/gone"),
                             ("DELETE", "/memories/wrong")]
    live, gone = mem0.rows["live"], mem0.rows["gone"]
    assert live["memory"] == "[FORGOTTEN] moved" and live["metadata"]["original_text"] == "the NAS is at .10"
    assert live["metadata"]["forgotten_by"] == "apollo"
    assert gone["memory"] == "the DNS is AdGuard" and gone["metadata"]["forgotten"] is False
    new = next(r for r in mem0.rows.values() if r["memory"].startswith("the NAS is at .20"))
    assert new["metadata"]["supersedes"] == "the NAS is at .10"
    assert new["metadata"]["write_origin"] == "background_review"
    ledger = [json.loads(ln) for ln in (home / "mem0-destructive-ledger.jsonl").read_text().splitlines()]
    assert [r["op"] for r in ledger if r["outcome"] == "ok"] == ["forget", "restore", "delete"]


def test_a_forget_before_a_remember_of_the_same_fact_replays_in_that_order(open_window):
    p, mem0 = open_window
    _call(p, "mem0_forget", memory_id="live")
    p.remember("the NAS is at .10")
    assert window.main(["close"]) == 0
    assert _writes(mem0) == [("PUT", "/memories/live"), ("POST", "/memories")]
    # The other order would skip the save as already stored, then hide the only copy.
    assert [r["memory"] for r in mem0.rows.values()].count("the NAS is at .10") == 1


@pytest.mark.parametrize("tool,verb", [("mem0_forget", "PUT"), ("mem0_delete", "DELETE")])
def test_a_confirmed_by_filter_change_is_held_as_its_ids(open_window, monkeypatch, tool, verb):
    p, mem0 = open_window
    mem0.seed("other", "the DNS is AdGuard")
    monkeypatch.setattr(p, "_read_scope", lambda client: list(mem0.rows.values()))
    dry = _call(p, tool, filter="NAS")  # a preview changes nothing: it is answered, not held
    assert dry["count"] == 1 and _journal() == ""
    assert "journaled" in _call(p, tool, filter="NAS", confirm_token=dry["confirm_token"])["result"]
    mem0.seed("later", "another NAS")  # matches the filter, was never confirmed
    assert _writes(mem0) == []
    assert window.main(["close"]) == 0
    assert _writes(mem0) == [(verb, "/memories/live")]


def test_a_refused_change_is_refused_now_not_at_the_replay(open_window):
    p, _ = open_window
    p._destructive_cfg["max_forget_per_hour"] = 1
    assert "velocity" in _call(p, "mem0_forget", memory_ids=["live", "gone"])["error"]
    assert "needs" in _call(p, "mem0_forget")["error"]
    p._destructive_enabled = False
    assert "Unknown tool" in _call(p, "mem0_forget", memory_id="live")["error"]
    assert "secret" in p.remember("the key is ghp_" + "a1B2" * 8)["error"]
    assert _journal() == ""


def test_nothing_passes_a_change_that_failed(open_window, caplog, capsys):
    p, mem0 = open_window
    _call(p, "mem0_conclude", conclusion="the UPS is a PR3000")
    _call(p, "mem0_forget", memory_id="live")
    p.remember("the NAS is at .10")
    _call(p, "mem0_forget", memory_id="live", restore=True)
    real = mem0.handle
    mem0.handle = lambda m, *a: (503, {}) if m == "PUT" else real(m, *a)
    assert window.main(["close"]) == 1
    assert "journaled=4 replayed=1" in capsys.readouterr().out
    assert _writes(mem0) == [("POST", "/memories"), ("PUT", "/memories/live")]
    logged = " ".join(r.getMessage() for r in caplog.records if "window replay" in r.getMessage())
    assert "HTTP 503" in logged and "live" not in logged and "NAS" not in logged

    mem0.handle = real
    mem0.calls.clear()
    assert window.main(["replay"]) == 0
    assert _writes(mem0) == [("PUT", "/memories/live"), ("POST", "/memories"), ("PUT", "/memories/live")]


def test_an_unread_store_at_the_replay_keeps_the_change(open_window):
    p, mem0 = open_window
    _call(p, "mem0_delete", memory_id="live")
    mem0.fail_status = 401  # not "no such memory"
    assert window.main(["close"]) == 1
    mem0.fail_status = None
    assert window.main(["replay"]) == 0
    assert "live" not in mem0.rows


# ---- readdress: the same writes, handed to Hindsight ----------------------------------------------
def test_readdress_sends_the_held_writes_to_hindsight_once_and_in_order(open_window, stores, make, capsys):  # noqa: F811
    p, mem0 = open_window
    _, hs, _ = stores
    for doc, text in (("live", "the NAS is at .10"), ("wrong", "a wrong fact")):  # imported: same id
        hs.retain({"document_id": doc, "content": text, "tags": []})
    _call(p, "mem0_forget", memory_id="live")
    p.remember("the NAS is at .20", supersedes="the NAS is at .10")
    _call(p, "mem0_delete", memory_id="wrong")
    _call(p, "mem0_forget", memory_id="live", restore=True)
    held = _journal()
    h = make("hindsight", pin_user_id=True)
    assert readdress.main([]) == 0
    assert "moved=4 already_there=0" in capsys.readouterr().out and _journal() == ""
    window.journal_path().write_text(held, encoding="utf-8")  # crashed before it removed the journal
    assert readdress.main([]) == 0
    assert "moved=0 already_there=4" in capsys.readouterr().out
    window.pause_flag_path().unlink()

    order, real = [], hs.handle

    def handle(method, path, body, params):
        if method in ("PATCH", "DELETE") or (method == "POST" and path.endswith("/memories")):
            order.append((method, (body or {}).get("state")))
            if len(order) == 1:
                return 503, {}  # the first change fails once: the rest must wait for it
        return real(method, path, body, params)
    hs.handle = handle
    pipe = h._get_capture_pipeline()
    assert pipe._worker.drain_once() is True
    assert pipe._worker.drain_once() is False  # it waits out its backoff; no later write passes it
    _drain(pipe)
    assert order == [("PATCH", "invalidated"), ("PATCH", "invalidated"), ("POST", None), ("DELETE", None),
                     ("PATCH", "valid")]
    assert hs.live("live") == ["the NAS is at .10"] and "wrong" not in hs.docs
    saved = next(d for d in hs.docs.values() if d["content"].startswith("the NAS is at .20"))
    assert saved["metadata"]["supersedes"] == "the NAS is at .10" and saved["timestamp"]
    assert _writes(mem0) == []


# ---- outside a window -----------------------------------------------------------------------------
@pytest.mark.parametrize("backend", [None, "hindsight"])
@pytest.mark.parametrize("outage", ["503", "refused", "breaker"])
@pytest.mark.parametrize("case", [c for c in WRITES if c != "conclude"])
def test_a_write_the_store_did_not_take_says_so(stores, make, backend, outage, case):  # noqa: F811
    mem0, hs, _ = stores
    store = hs if backend else mem0
    _seed(mem0)
    p = make(backend)
    if outage == "503":
        store.fail_status = 503
    elif outage == "refused":
        store.stop()
    else:
        _trip(p)
    out = _use(p, *WRITES[case][:2])
    assert "NOT applied" in out["error"] and "Re-issue it" in out["error"]
    assert "not_found" not in json.dumps(out)


def test_a_write_that_cannot_be_queued_says_so(stores, make, monkeypatch):  # noqa: F811
    mem0, _, _ = stores
    p = make()
    mem0.fail_status = 503
    assert _call(p, "mem0_conclude", conclusion="x")["queued"] is True  # kept and sent later: as before
    monkeypatch.setattr(p, "_get_capture_pipeline", lambda: None)
    assert "was NOT applied" in _call(p, "mem0_conclude", conclusion="x")["error"]


def test_an_answer_that_leaves_it_open_is_not_called_unapplied(stores, make):  # noqa: F811
    mem0, _, _ = stores
    _seed(mem0)
    p = make()
    mem0.fail_status = 504
    assert "may NOT have been applied" in _call(p, "mem0_forget", memory_id="live")["error"]
    mem0.fail_status = 403
    assert "rejected" in _call(p, "mem0_forget", memory_id="live")["error"]
