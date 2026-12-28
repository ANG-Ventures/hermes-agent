"""A Hindsight maintenance window holds every write verb and replays each once, in order (hindsight_hold.py).

Real local HTTP stores (test_mem0_hindsight_backend). A write is held with the store down and the circuit breaker open,
as a maintenance finds it.

revert-fails: yes -- without the plugin change ``window open --store hindsight`` does not exist, so every test errors.
"""

import json
import time

import pytest

from plugins.memory.mem0 import _BREAKER_THRESHOLD, Mem0MemoryProvider, hindsight_hold, window
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _chain, make, stores  # noqa: F401

READS = {"memory_profile", "memory_search"}
OLD, NEW, HID, UPS = "the NAS is at .10", "the NAS is at .20", "the DNS is AdGuard", "the UPS is a PR3000"
# case -> (tool, what the agent asks for, the one write the store must then receive)
WRITES = {
    "conclude": ("memory_conclude", {"conclusion": UPS}, ("POST", None)),
    "remember": ("memory_remember", {"fact": UPS}, ("POST", None)),
    "supersede": ("memory_remember", {"fact": NEW, "supersedes": OLD}, ("POST", None)),
    "forget": ("memory_forget", {"memory_id": "live", "reason": "moved"}, ("PATCH", "invalidated")),
    "restore": ("memory_forget", {"memory_id": "gone", "restore": True}, ("PATCH", "valid")),
    "delete": ("memory_delete", {"memory_id": "live"}, ("DELETE", None)),
}


def _use(p, tool, args):
    # memory_remember is dispatched by tools/mem0_remember_tool.py, straight to the provider.
    return p.remember(**args) if tool == "memory_remember" else _call(p, tool, **args)


def _writes(hs):
    return [(m, (b or {}).get("state")) for m, path, b, *_ in hs.calls
            if m in ("PATCH", "DELETE") or (m == "POST" and path.endswith("/memories"))]


def _close(*extra):
    return window.main(["close", "--store", "hindsight", *extra])


@pytest.fixture
def opened(stores, make):  # noqa: F811
    _, hs, _ = stores
    hs.retain({"document_id": "live", "content": OLD})
    hs.retain({"document_id": "gone", "content": HID})
    next(f for f in hs.facts.values() if f["document_id"] == "gone").update(
        state="invalidated", invalidation_reason="[FORGOTTEN] old")
    p = make("hindsight", pin_user_id=True)
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    return p, hs


def test_every_tool_that_writes_is_covered_here(make):  # noqa: F811
    from tools import mem0_remember_tool  # noqa: F401
    from tools.registry import registry
    names = {s["name"] for s in make("hindsight").get_tool_schemas()}
    names |= {n for n in registry.get_all_tool_names() if n.startswith("memory_")}
    assert names - READS == {tool for tool, _, _ in WRITES.values()}


@pytest.mark.parametrize("case", WRITES)
def test_a_held_write_says_held_and_reaches_the_store_once(opened, case, capsys):
    p, hs = opened
    tool, args, write = WRITES[case]
    hs.stop()
    p._consecutive_failures, p._breaker_open_until = _BREAKER_THRESHOLD, time.monotonic() + 60
    out = _use(p, tool, args)
    assert out["result"].startswith("held") and out["held"] is True and "Do not re-issue" in out["result"]
    assert hs.calls == [] and len(hindsight_hold.held()) == 1
    assert hindsight_hold._journal().stat().st_mode & 0o777 == 0o600
    row = hindsight_hold._journal().read_text()

    hs.start()
    assert _close() == 0
    assert "applied=1 rejected=0 still_held=0" in capsys.readouterr().out
    assert _writes(hs) == [write] and not hindsight_hold.active() and hindsight_hold.held() == []
    # The process died after the store took the row and before the journal said so.
    docs = len(hs.docs)
    hindsight_hold._replaying().write_text(row)
    assert window.main(["replay", "--store", "hindsight"]) == 0
    assert len(hs.docs) == docs
    if case != "supersede":  # that one sends the same document id again
        assert _writes(hs) == [write]


@pytest.mark.parametrize("case", WRITES)
def test_a_write_held_under_its_old_tool_name_is_replayed(opened, case, capsys):
    p, hs = opened
    tool, args, write = WRITES[case]
    _use(p, tool, args)
    journal = hindsight_hold._journal()
    old = journal.read_text().replace(f'"{tool}"', f'"{tool.replace("memory_", "mem0_")}"')
    assert '"mem0_' in old
    journal.write_text(old)
    assert _close() == 0
    assert "applied=1 rejected=0 still_held=0" in capsys.readouterr().out
    assert _writes(hs) == [write]


def test_the_replayed_writes_do_what_the_tools_promise_in_order(opened, stores):  # noqa: F811
    p, hs = opened
    home = stores[2]
    hs.retain({"document_id": "wrong", "content": "a wrong fact"})
    said = time.time()
    p.remember(NEW, supersedes=OLD)
    _call(p, "memory_conclude", conclusion=UPS)
    for case in ("forget", "restore"):
        _use(p, *WRITES[case][:2])
    _call(p, "memory_delete", memory_id="wrong")
    assert _writes(hs) == [] and p.remember(UPS)["verdict"] == "held"
    assert _close() == 0
    assert _writes(hs) == [WRITES[c][2] for c in ("supersede", "conclude", "forget", "restore", "delete")]
    assert hs.live("live") == [] and hs.live("gone") == [HID] and "wrong" not in hs.docs
    new = next(d for d in hs.docs.values() if d["content"].startswith(NEW))
    assert new["metadata"]["supersedes"] == OLD and new["metadata"]["write_origin"] == "background_review"
    assert {t for t in new["tags"] if t.startswith("agent_id")} == {"agent_id:apollo"}
    ups = next(d for d in hs.docs.values() if d["content"] == UPS)
    for doc in (new, ups):  # the day it was said, not the day it landed
        assert abs(window._parse_ts(doc["timestamp"]) - said) < 5
    ledger = [json.loads(ln) for ln in (home / "mem0-destructive-ledger.jsonl").read_text().splitlines()]
    assert [r["op"] for r in ledger if r["outcome"] == "ok"] == ["forget", "restore", "delete"]


def test_a_write_made_during_the_replay_waits_its_turn(opened, monkeypatch):
    p, hs = opened
    _call(p, "memory_forget", memory_id="live")
    real, late = hs.handle, []

    def handle(method, *a):
        if method == "PATCH" and not late:
            late.append(_call(p, "memory_forget", memory_id="live", restore=True))
        return real(method, *a)
    monkeypatch.setattr(hs, "handle", handle)
    assert _close() == 0
    assert late[0]["held"] is True
    assert _writes(hs) == [("PATCH", "invalidated"), ("PATCH", "valid")] and hs.live("live") == [OLD]
    assert _call(p, "memory_forget", memory_id="live")["forgotten"] == 1  # the window is over: straight to the store


def test_a_write_held_just_before_the_window_ends_is_not_left_behind(opened, monkeypatch):
    p, hs = opened
    real, calls = hindsight_hold.replay, []

    def replay():
        out = real()
        if not calls:  # the journal was empty, and the flag is still up
            _call(p, "memory_forget", memory_id="live")
        calls.append(out)
        return out
    monkeypatch.setattr(hindsight_hold, "replay", replay)
    assert _close() == 0
    assert len(calls) == 2 and hs.live("live") == [] and hindsight_hold.held() == []


@pytest.mark.parametrize("status", [401, 503])
def test_nothing_passes_a_row_the_store_did_not_take(opened, capsys, status):
    p, hs = opened
    _call(p, "memory_forget", memory_id="live")
    p.remember(OLD)
    hs.fail_status = status
    assert _close() == 1
    out = capsys.readouterr().out
    assert "applied=0 rejected=0 still_held=2 stopped: " in out and "still open" in out
    assert _call(p, "memory_conclude", conclusion=UPS)["held"] is True
    hs.fail_status = None
    hs.calls.clear()
    assert _close() == 0
    # The other order would skip the save as already stored, then hide the only copy.
    assert _writes(hs) == [("PATCH", "invalidated"), ("POST", None), ("POST", None)]
    assert sorted(f["text"] for f in hs.facts.values() if f["state"] == "valid") == [OLD, UPS]


@pytest.mark.parametrize("cmd", ["close", "replay"])
def test_unknown_delete_requires_reconciliation(stores, make, monkeypatch, capsys, cmd):  # noqa: F811
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    doc = "private-document"
    hs.retain({"document_id": doc, "content": OLD})
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    assert _call(p, "memory_delete", memory_id=doc)["held"]
    assert _call(p, "memory_conclude", conclusion=UPS)["held"]
    real = hs.handle

    def lost(method, path, *a):
        result = real(method, path, *a)
        return (200, {}) if path == "/ext/fleet/memory-delete" and a[0]["action"] != "inspect" else result

    with monkeypatch.context() as m:
        m.setattr(hs, "handle", lost)
        assert window.main([cmd, "--store", "hindsight"]) == 1
    assert not hs.docs and len(hindsight_hold.held()) == 2 and hindsight_hold.active()
    first = capsys.readouterr().out
    hs.retain({"document_id": doc, "content": NEW})
    hs.calls.clear()
    assert _close("--dry-run") == 1 and "reconcile" in capsys.readouterr().out.lower()
    with monkeypatch.context() as m:
        m.setattr(hs, "handle", lost)
        rc = _close()
    assert (rc, len(hs.calls), len(hindsight_hold.held())) == (1, 1, 2), first
    assert hs.calls[0][2]["action"] == "receipt"
    assert hs.live(doc) == [NEW]
    for out in (first, capsys.readouterr().out):
        assert "delete outcome unknown" in out and "reconcile" in out.lower()
        assert "run the same command" not in out and doc not in out and OLD not in out


def test_a_failure_on_this_machine_is_not_blamed_on_the_store(opened, capsys, monkeypatch):
    import agent.secret_scope as scope
    from hermes_constants import get_hermes_home
    p, _ = opened
    _call(p, "memory_forget", memory_id="live")
    home = get_hermes_home()

    def broken(*a):
        raise ModuleNotFoundError("no dotenv")
    monkeypatch.setattr(scope, "build_profile_secret_scope", broken)
    real, other = hindsight_hold._parse, home / "other"
    other.mkdir()
    monkeypatch.setattr(hindsight_hold, "_parse", lambda line: {**real(line), "home": str(other)})
    assert _close() == 1
    assert "stopped: ModuleNotFoundError" in capsys.readouterr().out
    assert get_hermes_home() == home  # nor does it leave the process in the other profile


def test_a_row_that_can_never_land_is_set_aside_and_kept(opened, capsys, monkeypatch):
    p, hs = opened
    _call(p, "memory_forget", memory_id="live")
    _call(p, "memory_conclude", conclusion=UPS)
    with hindsight_hold._journal().open("a") as f:
        f.write("{half a li\n")
    real = hs.handle
    monkeypatch.setattr(hs, "handle", lambda m, *a: (422, {}) if m == "PATCH" else real(m, *a))
    assert _close("--dry-run") == 1
    assert _close() == 1
    assert "applied=1 rejected=2 still_held=0" in capsys.readouterr().out
    assert not hindsight_hold.active() and len(hindsight_hold._lines(hindsight_hold._rejected())) == 2


def test_a_refused_change_is_refused_now_and_held_ids_count_against_the_cap(opened):
    p, _ = opened
    p._destructive_cfg.update(max_forget_per_hour=1, max_bulk=1)
    assert "velocity" in _call(p, "memory_forget", memory_ids=["live", "gone"])["error"]
    assert "soft review cap" in _call(p, "memory_delete", memory_ids=["live", "gone"])["error"]
    assert "secret" in p.remember("the key is ghp_" + "a1B2" * 8)["error"]
    assert hindsight_hold.held() == []
    assert _call(p, "memory_forget", memory_id="live")["held"] is True
    assert "velocity exceeded: 1/1" in _call(p, "memory_forget", memory_id="gone")["error"]
    p._destructive_enabled = False
    assert "Unknown tool" in _call(p, "memory_delete", memory_id="live")["error"]


@pytest.mark.parametrize("tool", ["memory_forget", "memory_delete"])
def test_a_confirmed_by_filter_change_is_held_as_its_ids(opened, tool):
    p, hs = opened
    p._destructive_cfg["unscoped_ratio"] = 0.9
    dry = _call(p, tool, filter="NAS")  # a preview changes nothing: it is answered, not held
    assert dry["count"] == 1 and hindsight_hold.held() == []
    assert _call(p, tool, filter="NAS", confirm_token=dry["confirm_token"])["held"] is True
    hs.retain({"document_id": "later", "content": "another NAS"})  # matches the filter, was never confirmed
    assert _close() == 0
    assert hs.live("live") == [] and hs.live("later") == ["another NAS"]


def test_a_confirmed_linked_delete_is_held_as_its_ids(stores, make):  # noqa: F811
    _, hs, home = stores
    _chain(hs)
    p = make("hindsight", pin_user_id=True, hindsight_curate=True, max_bulk=2)
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    args = {"memory_id": "new", "delete_linked": True, "force": True}
    dry = _call(p, "memory_delete", **args)
    assert dry["count"] == 3 and hindsight_hold.held() == []
    out = _call(p, "memory_delete", **args, confirm_token=dry["confirm_token"])
    assert out["held"] is True and out["linked"] == 2 and len(hs.docs) == 3
    hs.retain({"document_id": "later", "content": "x"})   # joined the chain after it was confirmed
    hs.links["new"]["ids"].insert(0, "later")
    assert _close() == 0
    assert list(hs.docs) == ["later"]
    ledger = [json.loads(ln) for ln in (home / "mem0-destructive-ledger.jsonl").read_text().splitlines()]
    assert [r["force"] for r in ledger if r["outcome"] == "pending"] == [True] * 3   # it lifted the soft cap of 2


def _held_linked_delete(hs, p):
    _chain(hs)
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    args = {"memory_id": "new", "delete_linked": True}
    token = _call(p, "memory_delete", **args)["confirm_token"]
    assert _call(p, "memory_delete", **args, confirm_token=token)["held"] is True


def test_a_held_linked_delete_of_a_memory_that_changed_since_deletes_nothing(stores, make, capsys):  # noqa: F811
    _, hs, _ = stores
    _held_linked_delete(hs, make("hindsight", pin_user_id=True, hindsight_curate=True))
    hs.version["old-1"] = "written anew"
    assert _close() == 1
    assert "applied=0 rejected=1 still_held=0" in capsys.readouterr().out and len(hs.docs) == 3
    row, = hindsight_hold._lines(hindsight_hold._rejected())
    assert set(json.loads(row)["args"]["versions"]) == {"old-0", "old-1", "new"}


def test_a_held_linked_delete_still_leaves_what_is_live(stores, make, capsys):  # noqa: F811
    """Which ids delete_linked had added is kept with the held call."""
    _, hs, _ = stores
    _chain(hs)
    for f in hs.facts.values():
        f["state"] = "valid" if f["document_id"] == "old-1" else f["state"]
    p = make("hindsight", pin_user_id=True, hindsight_curate=True)
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    args = {"memory_id": "new", "delete_linked": True}
    assert _call(p, "memory_delete", **args, confirm_token=_call(p, "memory_delete", **args)["confirm_token"])["held"] is True
    assert _close() == 0
    assert "applied=1 rejected=0" in capsys.readouterr().out and list(hs.docs) == ["old-1"]


@pytest.mark.parametrize("when", ["before the replay", "during the replay"])
def test_a_held_delete_by_id_takes_the_memory_as_it_was(stores, make, capsys, monkeypatch, when):  # noqa: F811
    _, hs, _ = stores
    for doc in ("live", "other"):
        hs.retain({"document_id": doc, "content": OLD})
    p = make("hindsight", pin_user_id=True, hindsight_curate=True)
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    for doc in ("live", "other"):
        assert _call(p, "memory_delete", memory_id=doc)["held"] is True
    real = hs.handle

    def handle(method, path, body, params):
        if path == "/ext/fleet/memory-delete" and body["id"] == "live":
            hs.version["live"] = "written anew"
        return real(method, path, body, params)
    if when == "before the replay":
        hs.version["live"] = "written anew"
    else:
        monkeypatch.setattr(hs, "handle", handle)
    assert _close() == 1
    assert "applied=1 rejected=1 still_held=0" in capsys.readouterr().out and list(hs.docs) == ["live"]


def test_a_held_delete_after_a_held_forget_of_the_same_memory_is_applied(stores, make):  # noqa: F811
    """The forget changes the memory, and that was asked for: the delete is not bound to the state before it."""
    _, hs, _ = stores
    hs.retain({"document_id": "live", "content": OLD})
    p = make("hindsight", pin_user_id=True, hindsight_curate=True)
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    _call(p, "memory_forget", memory_id="live")
    _call(p, "memory_delete", memory_id="live")
    assert ["versions" in json.loads(row)["args"] for row in hindsight_hold.held()] == [False, False]
    assert _close() == 0 and hs.docs == {}


def test_a_held_delete_by_filter_of_a_fact_that_changed_since_deletes_nothing(stores, make, capsys):  # noqa: F811
    _, hs, home = stores
    for i in range(30):
        hs.retain({"document_id": f"d{i}", "content": f"fact {i}"})
    p = make("hindsight", pin_user_id=True, hindsight_curate=True, max_bulk=1)
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    for text in ("fact 1", "fact 2"):   # 11 facts each, over the soft cap
        token = _call(p, "memory_delete", filter=text)["confirm_token"]
        assert _call(p, "memory_delete", filter=text, confirm_token=token, force=True)["held"] is True
    hs.version[next(f"fact:{k}" for k, f in hs.facts.items() if f["text"] == "fact 1")] = "written anew"
    assert _close() == 1
    assert "applied=1 rejected=1 still_held=0" in capsys.readouterr().out
    assert len(hs.facts) == 19 and "fact 1" in {f["text"] for f in hs.facts.values()}
    ledger = [json.loads(ln) for ln in (home / "mem0-destructive-ledger.jsonl").read_text().splitlines()]
    assert [r["force"] for r in ledger if r["outcome"] == "pending"] == [True] * 11


def test_a_held_forget_by_filter_of_a_fact_that_changed_since_hides_nothing(stores, make, capsys):  # noqa: F811
    _, hs, _ = stores
    for i in range(30):
        hs.retain({"document_id": f"d{i}", "content": f"fact {i}"})
    p = make("hindsight", pin_user_id=True, hindsight_curate=True)
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    for text in ("fact 1", "fact 2"):
        token = _call(p, "memory_forget", filter=text)["confirm_token"]
        assert _call(p, "memory_forget", filter=text, confirm_token=token)["held"] is True
    hs.version[next(f"fact:{k}" for k, f in hs.facts.items() if f["text"] == "fact 1")] = "restored since"
    assert _close() == 1
    assert "applied=1 rejected=1 still_held=0" in capsys.readouterr().out
    assert {f["text"] for f in hs.facts.values() if f["state"] == "invalidated"} == {"fact 2", *(f"fact 2{i}" for i in range(10))}


def test_a_held_linked_delete_that_was_cut_off_is_finished_by_the_next_close(stores, make):  # noqa: F811
    _, hs, _ = stores
    _held_linked_delete(hs, make("hindsight", pin_user_id=True, hindsight_curate=True))
    hs.memory_delete("old-0")   # the process died after the first of the three
    assert _close() == 0 and hs.docs == {}


@pytest.mark.parametrize("broken", ["fsync", "lock"])
@pytest.mark.parametrize("case", ["conclude", "remember", "forget"])
def test_a_write_that_cannot_be_held_says_it_was_not_applied(opened, monkeypatch, broken, case):
    p, hs = opened

    def full(*a):
        raise OSError("disk full")
    if broken == "fsync":
        monkeypatch.setattr(hindsight_hold.os, "fsync", full)
    else:
        monkeypatch.setattr(window, "_journal_lock", full)
    out = _use(p, *WRITES[case][:2])
    assert "It was NOT applied" in out["error"] and "held" not in out
    monkeypatch.undo()
    assert hindsight_hold.held() == [] and _writes(hs) == []  # nor is it applied later


def test_dry_run_names_verbs_and_counts_and_changes_nothing(opened, make, stores, capsys):  # noqa: F811
    p, hs = opened
    _call(p, "memory_forget", memory_ids=["live", "gone"])
    for text in (NEW, UPS):
        _call(p, "memory_conclude", conclusion=text)
    before = hindsight_hold.held()
    capsys.readouterr()
    assert _close("--dry-run") == 0
    out = capsys.readouterr().out
    assert out.splitlines() == ["verb=forget agent=apollo bank=ace rows=1 ids=2",
                                "verb=conclude agent=apollo bank=ace rows=2 ids=0",
                                "held=3 dry run: nothing was sent or changed"]
    assert hindsight_hold.held() == before and hs.calls == [] and hindsight_hold.active()
    make()  # the profile goes back to mem0: its held writes must not land there
    assert _close("--dry-run") == 1 and "PROBLEM rows=3 its profile no longer writes" in capsys.readouterr().out
    assert _close() == 1 and hindsight_hold.held() == before
    assert stores[0].calls == []


def test_a_row_is_replayed_under_the_profile_that_made_it(opened, stores):  # noqa: F811
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    p, hs = opened
    home = stores[2]
    aegis = home / "profiles" / "aegis"
    aegis.mkdir(parents=True)
    cfg = {**json.loads((home / "mem0.json").read_text()), "agent_id": "aegis", "hindsight_api_key": "aegis-key"}
    (aegis / "mem0.json").write_text(json.dumps(cfg))
    token = set_hermes_home_override(str(aegis))
    try:
        q = Mem0MemoryProvider()
        q.initialize("s")
        assert _call(q, "memory_forget", memory_id="live")["held"] is True
    finally:
        reset_hermes_home_override(token)
    assert len(hindsight_hold.held()) == 1  # one journal for the machine
    assert _close() == 0
    patch, = [c for c in hs.calls if c[0] == "PATCH"]
    assert patch[4]["Authorization"] == "Bearer aegis-key" and patch[4]["X-Fleet-Caller"] == "aegis"
    assert (aegis / "mem0-destructive-ledger.jsonl").exists() and not (home / "mem0-destructive-ledger.jsonl").exists()


def test_a_replayed_near_duplicate_is_stored(opened, monkeypatch):
    p, hs = opened
    monkeypatch.setattr(Mem0MemoryProvider, "_bgr_nearest", lambda *a: (OLD, 0.99))
    p.remember(NEW)
    assert _close() == 0
    assert any(d["content"] == NEW for d in hs.docs.values())
    assert p.remember("the NAS is at .30")["verdict"] == "deduped_similar"  # outside a replay: as before


def _correcting(make):  # noqa: F811
    p = make("hindsight", pin_user_id=True, supersedes_retires=True)
    p._get_client().add([{"content": OLD}], metadata={"write_kind": "deliberate"}, wait=True)
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    assert p.remember(NEW, supersedes=OLD)["verdict"] == "held"
    return p


def test_a_held_correction_that_retires_is_done_once(stores, make):  # noqa: F811
    _, hs, _ = stores
    _correcting(make)
    row = hindsight_hold._journal().read_text()
    assert _close() == 0
    live = [f["text"] for f in hs.facts.values() if f["state"] == "valid"]
    assert live == [NEW] and len(hs.docs) == 2
    hindsight_hold._replaying().write_text(row)  # died before the journal said so
    assert window.main(["replay", "--store", "hindsight"]) == 0
    assert [f["text"] for f in hs.facts.values() if f["state"] == "valid"] == live and len(hs.docs) == 2


def _valid(hs):
    return [f["text"] for f in hs.facts.values() if f["state"] == "valid"]


def test_a_held_correction_whose_hide_failed_is_stored_once_and_hidden_by_the_next_close(  # noqa: F811
        stores, make, monkeypatch, capsys):  # noqa: F811
    _, hs, _ = stores
    _correcting(make)
    hs.calls.clear()
    real = hs.handle
    monkeypatch.setattr(hs, "handle", lambda m, *a: (503, {}) if m == "PATCH" else real(m, *a))
    assert _close() == 1 and len(hindsight_hold.held()) == 1
    assert "applied=0 rejected=0 still_held=1 stopped: HTTP 503" in capsys.readouterr().out
    monkeypatch.setattr(hs, "handle", real)
    assert _close() == 0
    assert _valid(hs) == [NEW] and len(hs.docs) == 2
    assert [m for m, _ in _writes(hs)].count("POST") == 1  # the second close did not store it again
    new, = [d["document_id"] for d in hs.docs.values() if d["content"] == NEW]
    old, = [f for f in hs.facts.values() if f["text"] == OLD]
    assert old["invalidation_reason"] == f"[FORGOTTEN] superseded_by:{new}"


def test_a_held_correction_retires_whatever_the_hourly_forget_cap_says_by_then(stores, make):  # noqa: F811
    _, hs, _ = stores
    p = _correcting(make)
    p._ledger_append({"op": "forget", "outcome": "ok", "rows": 10_000})
    assert _close() == 0
    assert _valid(hs) == [NEW] and hindsight_hold.held() == []
    # Outside a replay the cap holds.
    assert "hourly forget limit" in p.remember("the NAS is at .30", supersedes=NEW)["not_retired"]


def test_a_correction_that_can_retire_nothing_is_stored_and_counted_by_reason(stores, make, capsys):  # noqa: F811
    _, hs, _ = stores
    p = _correcting(make)
    p.remember(UPS, supersedes="the UPS is a PR9999")
    p.remember("the UPS has two batteries", supersedes="the UPS has one battery")
    tags = next(f for f in hs.facts.values() if f["text"] == OLD)["tags"]
    hs.retain({"document_id": "twin", "content": OLD, "tags": tags})
    capsys.readouterr()
    assert _close() == 0
    out = capsys.readouterr().out
    assert "applied=3 rejected=0 still_held=0" in out
    assert "corrections stored, old fact still live: 1 (several stored memories have that text)" in out
    assert "corrections stored, old fact still live: 2 (no live stored fact has that text)" in out
    assert OLD not in out and UPS not in out and hindsight_hold.held() == []
    assert _valid(hs).count(OLD) == 2


def test_the_mem0_window_does_not_hold_hindsight_writes_and_the_other_way_round(stores, make, capsys):  # noqa: F811
    mem0, hs, _ = stores
    h = make("hindsight")
    assert window.main(["open", "--minutes", "5"]) == 0  # as before this window existed
    assert _call(h, "memory_conclude", conclusion=UPS) == {"result": "Fact stored."}
    assert "hindsight" not in json.dumps(window.status(queue_path="/nonexistent"))
    window.window_flag_path().unlink()
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    assert _call(make(), "memory_conclude", conclusion=UPS) == {"result": "Fact stored."}
    assert len(_writes(hs)) == 1 and hindsight_hold.held() == []
    with pytest.raises(SystemExit):
        window.main(["close", "--dry-run"])


def test_a_window_that_ran_out_is_reported(opened, make, caplog, capsys):  # noqa: F811
    p, hs = opened
    _call(p, "memory_forget", memory_id="live")
    window.write_flag(hindsight_hold.flag_path(), minutes=-1, reason="t")
    assert _call(p, "memory_conclude", conclusion=UPS) == {"result": "Fact stored."}
    assert window.main(["status", "--check", "--queue", "/nonexistent"]) == 2
    out = capsys.readouterr().out
    assert "hindsight_window_flag_expired" in out and "hindsight_journal_unreplayed" in out
    make("hindsight", pin_user_id=True)
    assert any("1 writes are still held" in r.getMessage() for r in caplog.records)
    assert _close() == 0 and hs.live("live") == []
