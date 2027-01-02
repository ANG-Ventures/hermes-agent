"""Which replayed rows are already stored, decided by the host's message id (t_9b324ade; ontology A1, slice U2).

``lcm.replay_identity``: ``content`` compares text, ``shadow`` does the same and logs where the ids disagree, ``uid``
lets the ids decide. Each test drives the real engine through ``ingest``, with a restart where a gateway has one.
"""
import json
import logging
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.context_compressor import _TOOL_RESULT_SUMMARIZERS, _summarize_tool_result
from agent.context_compressor_prune import unread_excerpt_stub
from agent.replay_cleanup import _INTERRUPTED_NOTICES
from agent.tool_dispatch_helpers import make_tool_result_message
from persistence_assembly import open_persistence, profile_scope
from plugins.context_engine.lcm import command, engine as lcm_engine, reconcile
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from session_rules.recovery import DANGLING_NOTICES
from session_rules.turns import ABSORBED_MESSAGE_UIDS, MESSAGE_UID, record_absorbed_message
from tools.results import maybe_persist_tool_result

SID = "s"
SUMMARY = "[Recent Summary (d0, node 1)] foo [Expand for details: bar]"


def row(uid, content, role="user", **extra):
    return {"role": role, "content": content, **({MESSAGE_UID: uid} if uid else {}), **extra}


def turns(n):
    return [row(f"u{i}", f"text {i}", "assistant" if i % 2 else "user") for i in range(n)]


def merged(*rows):
    first = dict(rows[0])
    for other in rows[1:]:
        record_absorbed_message(first, other)
        first["content"] += "\n\n" + other["content"]
    return first


class Rig:
    """One lcm.db and the engine bound to it."""

    def __init__(self, home: Path, mode: str):
        self.home, self.mode, self.engine = home, mode, None
        home.mkdir(parents=True, exist_ok=True)

    def start(self, session_id=SID, **kwargs):
        """A new process: a fresh engine on the same file."""
        self.stop()
        self.engine = LCMEngine(config=LCMConfig(database_path=str(self.home / "lcm.db"), replay_identity=self.mode,
                                                 **kwargs), hermes_home=str(self.home))
        self.engine.update_model(model="m", context_length=200_000)
        self.engine.on_session_start(session_id, platform="cli", context_length=200_000)
        return self

    def send(self, messages):
        self.engine.ingest([dict(m) for m in messages])
        return self

    def stop(self):
        if self.engine is not None:
            self.engine.shutdown()
            self.engine = None

    def rows(self, session_id=SID):
        with sqlite3.connect(self.home / "lcm.db") as conn:
            return conn.execute("SELECT host_uid, content FROM messages WHERE session_id = ? ORDER BY store_id",
                                (session_id,)).fetchall()


@pytest.fixture
def rig(tmp_path):
    made = []

    def make(mode="uid", name="home"):
        made.append(Rig(tmp_path / name, mode))
        return made[-1]

    yield make
    for one in made:
        one.stop()


def without(rows, *indexes):
    return [r for i, r in enumerate(rows) if i not in indexes]


REPLAYS = {
    "unchanged": lambda s: s,
    "a middle row is missing": lambda s: without(s, 7),
    "the last row is missing": lambda s: s[:-1],
    "one text was rewritten": lambda s: [*s[:7], {**s[7], "content": "[shortened]"}, *s[8:]],
    "the middle was trimmed, one new row": lambda s: [*s[:3], *s[12:], row("new", "a new message")],
}


@pytest.mark.parametrize("replay", REPLAYS)
def test_a_replay_stores_only_rows_with_an_unknown_id(rig, replay):
    stored = turns(16)
    after = REPLAYS[replay](stored)
    r = rig().start().send(stored).start().send(after)
    want = [(m[MESSAGE_UID], m["content"]) for m in stored]
    assert r.rows() == want + [(m[MESSAGE_UID], m["content"]) for m in after if m[MESSAGE_UID] == "new"]
    r.start().send(after)  # a second restart adds nothing
    assert len(r.rows()) == len(want) + (after[-1][MESSAGE_UID] == "new")


def test_a_repeated_yes_with_a_new_id_is_stored(rig):
    """Only the new turn arrives after a restart. Its text equals the stored session's, so text calls it a replay."""
    first = [row("u1", "yes"), row("u2", "ok", "assistant")]
    again = [row("u3", "yes"), row("u4", "ok", "assistant")]
    assert [u for u, _ in rig().start().send(first).start().send(again).rows()] == ["u1", "u2", "u3", "u4"]


def test_rows_dropped_from_the_live_list_do_not_hide_a_new_one(rig):
    """No restart: the host shortened its list, so the engine's cursor points past the new message."""
    stored = turns(8)
    r = rig().start().send(stored).send([*stored[:2], *stored[6:], row("new", "a new message")])
    assert [u for u, _ in r.rows()] == [m[MESSAGE_UID] for m in stored] + ["new"]


def test_a_partly_known_merged_row_is_stored_once(rig):
    one, two, three = row("u1", "one"), row("u2", "two"), row("u3", "three")
    answer = row("a1", "answer", "assistant")
    r = rig().start().send([answer, one]).start()
    for _ in range(2):
        r.send([answer, merged(one, two, three)]).start()
    assert r.rows() == [("a1", "answer"), ("u1", "one"), ("u1", "one\n\ntwo\n\nthree")]
    r.send([answer, one, two, three])  # the host has them apart again
    assert len(r.rows()) == 3


def test_a_row_absorbed_by_one_the_host_dropped_is_known(rig):
    both = merged(row("u1", "one"), row("u2", "two"))
    r = rig().start().send([both, row("a1", "answer", "assistant")]).start()
    r.send([row("u2", "two"), row("a1", "answer", "assistant"), row("u3", "three")])
    assert [u for u, _ in r.rows()] == ["u1", "a1", "u3"]


def test_a_row_without_an_id_takes_todays_path(rig):
    stored = [row(None, f"text {i}", "assistant" if i % 2 else "user") for i in range(8)]
    counts = {}
    for mode in ("content", "uid"):
        r = rig(mode, mode).start().send(stored).start().send([*without(stored, 3), row(None, "new")])
        counts[mode] = r.rows()
    assert counts["uid"] == counts["content"]


def test_rows_stored_before_the_ids_are_matched_by_text(rig):
    """The stored rows have no id yet (U3 binds them), the replayed ones do."""
    stored = turns(8)
    r = rig().start().send([{k: v for k, v in m.items() if k != MESSAGE_UID} for m in stored]).start().send(stored)
    assert len(r.rows()) == 8


def test_uid_is_refused_for_a_session_with_rows_without_ids(rig, caplog):
    """A history where only some rows have ids stores rows again when the ids decide, so such a session keeps comparing
    text. What text misses is stored again, but never a row whose id is stored."""
    stored = [row(None if i % 3 == 0 else f"u{i}", f"text {i}", "assistant" if i % 2 else "user") for i in range(12)]
    kept, returned = {}, {}
    for mode in ("content", "uid"):
        r = rig(mode, mode).start().send(stored)
        for _ in range(2):
            r.start()
            returned[mode] = r.engine._ingest_messages([dict(m) for m in [*without(stored, 5), row("new", "later")]])
        kept[mode] = r.rows()
    assert returned["uid"] == returned["content"]
    with_id = [uid for uid, _ in kept["uid"] if uid]
    assert with_id == [*(m[MESSAGE_UID] for m in stored if MESSAGE_UID in m), "new"]
    assert [r for r in kept["uid"] if not r[0]] == [r for r in kept["content"] if not r[0]]
    assert len(kept["uid"]) < len(kept["content"])
    assert len([m for m in caplog.messages if "replay_identity=uid is refused for session=s" in m]) == 1
    # The parent's rows count too.
    r.engine.on_session_start("child", boundary_reason="compression", old_session_id=SID, platform="cli")
    r.send([row("c1", "in the child")])
    assert len([m for m in caplog.messages if "is refused for session=child" in m]) == 1


def test_a_hidden_row_with_an_id_does_not_make_up_for_a_row_without_one(rig, caplog):
    """The store does not count a superseded row, so its id must not make the session read as fully bound."""
    first, *known = turns(4)
    kept = {}
    for mode in ("content", "uid"):
        r = rig(mode, mode).start().send([row(None, first["content"]), *known])
        put(r, "UPDATE messages SET superseded_by = '3' WHERE host_uid = 'u1'")
        r.send([row("u90", first["content"]), *known, row("u4", "text 4")])
        kept[mode] = r.rows()
    assert kept["uid"] == kept["content"]
    assert [u for u, _ in kept["uid"]] == [None, "u1", "u2", "u3", "u4"]
    assert len([m for m in caplog.messages if "replay_identity=uid is refused for session=s" in m]) == 1


NOT_IDS = ["42", "4.5", "true", '"s"', "null", '{"s": 1}', "[1, 2]", '["s", null]', '[["s"]]', '[{"s": []}]', '[""]', "{bad",
           "[" * 100_000, json.dumps(["x"] * 9)]


def put(r, sql, *args):
    r.engine._store.connection.execute(sql, args)
    r.engine._store.connection.commit()


@pytest.mark.parametrize("value", NOT_IDS, ids=lambda v: v[:12])
def test_an_unreadable_chain_changes_nothing_in_shadow(rig, caplog, monkeypatch, value):
    """Ingest, compaction, boundary and the child's first ingest, with a value extend_chain never writes."""
    monkeypatch.setattr(lcm_engine, "summarize_with_escalation", lambda *a, **k: ("summary of older turns", 1))
    stored = [{**m, "content": m["content"] + " blah" * 160} for m in turns(20)]
    seen = {}
    for mode in ("content", "shadow"):
        r = rig(mode, mode).start(leaf_chunk_tokens=800, fresh_tail_count=4, fresh_tail_token_budget_enabled=False)
        r.send(stored)
        for sid in (SID, "child"):
            put(r, "INSERT INTO metadata(key, value) VALUES (?, ?)", f"host_uid_chain:{sid}", value)
        live = [row("other", stored[0]["content"]), *stored[1:], row("new", "new")]
        r.send(live)
        summary = r.engine.compress([dict(m) for m in live], current_tokens=180_000, force=True)
        put(r, "UPDATE metadata SET value = ? WHERE key = 'host_uid_chain:s'", value)
        r.engine.on_session_start("child", boundary_reason="compression", old_session_id=SID, platform="cli")
        put(r, "UPDATE metadata SET value = ? WHERE key = 'host_uid_chain:child'", value)
        r.engine._host_uid_seen = None
        returned = r.engine._ingest_messages([dict(m) for m in [*summary, row("c1", "in the child")]])
        nodes = r.engine._store.connection.execute("SELECT summary FROM summary_nodes").fetchall()
        assert nodes and len(r.rows()) == 21
        seen[mode] = (r.rows(), r.rows("child"), nodes, summary, returned)
    assert seen["shadow"] == seen["content"]
    warned = [m for m in caplog.messages if "compaction chain" in m and "host_uid_chain:s" in m]
    assert len(warned) == (value != "null")  # the store reads JSON null as "no value"


@pytest.mark.parametrize("mode", ["shadow", "uid"])
@pytest.mark.parametrize("value", [*NOT_IDS[:-1], b"\xff", 7], ids=lambda v: str(v)[:12])
def test_unreadable_merged_ids_change_nothing(rig, caplog, mode, value):
    stored = turns(6)
    r = rig(mode).start().send(stored)
    put(r, "UPDATE messages SET host_absorbed_uids = ? WHERE host_uid = 'u2'", value)
    r.start().send([*stored, row("new", "new")]).send([*stored, row("new", "new"), row("next", "next")])
    assert [u for u, _ in r.rows()] == [m[MESSAGE_UID] for m in stored] + ["new", "next"]
    assert len([m for m in caplog.messages if "host_absorbed_uids" in m]) == 1


ERRORS = [TypeError, AttributeError, KeyError, ValueError, OSError, sqlite3.Error]
# What ``shadow`` calls and ``content`` does not. The store and identity helpers both use are covered by the sweep below.
ADDED = [(reconcile.host_uid, name) for name in (
    "uids_of", "known", "new_rows", "has_unbound_rows", "extend_chain", "first_time", "Seen", "_chain", "_connection",
    "_merged", "_merged_ids", "_marks", "_batches")]
ADDED += [(LCMEngine, name) for name in (
    "_log_id_differences", "_rows_missed_by_text", "_is_left_out_of_the_store", "_is_ignored_row", "_count_changed_texts",
    "_count_changed_text")]


def history(r):
    """Every branch of the comparison: repeats, a changed text, merged ids, unknown ids, a compaction, a restart."""
    stored = [*turns(7), merged(row("m1", "one", "assistant"), row("m2", "two", "assistant")), *turns(12)[8:]]
    r.start().send(stored)
    r.start().send([row("x0", "text 0"), *stored[1:]])
    child = rotated(r, stored)
    r.start("child").send([child[0], {**child[1], "content": "[shortened]"}, *child[3:], row("c2", "again")])
    r.start().send([*without(stored, 3), row("m2", "two", "assistant"), row("n1", "new")])
    r.stop()
    return r.rows(), r.rows("child")


@pytest.fixture(scope="module")
def todays_rows(tmp_path_factory):
    return history(Rig(tmp_path_factory.mktemp("content"), "content"))


@pytest.mark.parametrize("error", ERRORS)
@pytest.mark.parametrize("owner, name", ADDED, ids=[name for _, name in ADDED])
def test_no_error_in_shadow_changes_what_is_stored(rig, monkeypatch, caplog, todays_rows, owner, name, error):
    calls = []

    def fail(*_, **__):
        calls.append(1)
        raise error("private text")

    monkeypatch.setattr(owner, name, fail)
    assert history(rig("shadow")) == todays_rows
    assert calls and "private" not in "".join(m for m in caplog.messages if "sqlite" not in m and "Error private" not in m)
    assert not [m for m in caplog.messages if "ingest failed" in m]


def call_site(frame, event, arg):
    """The file, line and name of a call made from the engine's own files, C calls included."""
    name, caller = (frame.f_code.co_name, frame.f_back) if event == "call" else (getattr(arg, "__name__", ""), frame)
    if event not in ("call", "c_call") or name in ("__exit__", "release", "setprofile"):  # not failure points
        return None
    package = str(Path(reconcile.__file__).parent)
    return (caller.f_code.co_filename, caller.f_lineno, name) if caller.f_code.co_filename.startswith(package) else None


def profiled_history(home, hook):
    """``history`` in ``shadow``, with *hook* told of every call the comparison makes."""
    def watched(real):
        def call(*args):
            old = sys.getprofile()
            sys.setprofile(hook)
            try:
                return real(*args)
            finally:
                sys.setprofile(old)
        return call

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(LCMEngine, "_log_id_differences", watched(LCMEngine._log_id_differences))
        patched.setattr(reconcile.host_uid, "extend_chain", watched(reconcile.host_uid.extend_chain))
        return history(Rig(home, "shadow"))


@pytest.fixture(scope="module")
def shadow_sites(tmp_path_factory, todays_rows):
    """Every call site inside the comparison, in the order of its first call."""
    sites = {}
    assert profiled_history(tmp_path_factory.mktemp("record"),
                            lambda *event: (at := call_site(*event)) and sites.setdefault(at)) == todays_rows
    return list(sites)


SWEEP_PARTS = 16  # one part of 3 took up to 77 s on a loaded host; the per-test limit is 60 s


def sweep_part(sites, part):
    return list(enumerate(sites))[part::SWEEP_PARTS]


def test_the_sweep_parts_cover_every_call_inside_shadow(shadow_sites):
    assert len(shadow_sites) > 60 and {"commit", "get_batch", "read_metadata_json"} <= {name for _, _, name in shadow_sites}
    swept = [target for part in range(SWEEP_PARTS) for _, target in sweep_part(shadow_sites, part)]
    assert sorted(swept) == sorted(shadow_sites)


@pytest.mark.parametrize("part", range(SWEEP_PARTS))
def test_a_failure_at_any_call_inside_shadow_changes_nothing(tmp_path, todays_rows, shadow_sites, part):
    """The sweep finds the calls itself, C calls included: a new call in the comparison is covered without a new case.
    Each call made from the engine's own files fails once."""
    for number, target in sweep_part(shadow_sites, part):
        error, hit = ERRORS[number // 3 % len(ERRORS)], []

        def inject(*event):
            if not hit and call_site(*event) == target:
                hit.append(1)
                raise error("injected")

        assert profiled_history(tmp_path / str(number), inject) == todays_rows, (target, error)
        assert hit, target


def test_a_shadow_turn_looks_up_only_its_new_row(rig, monkeypatch):
    """The cost of one more message must not grow with the transcript."""
    live, asked = turns(300), []
    r = rig("shadow").start().send(live)
    real = reconcile.host_uid.known
    monkeypatch.setattr(reconcile.host_uid, "known", lambda store, sid, uids, *seen:
                        real(store, sid, asked.append(list(uids)) or asked[-1], *seen))
    for i in range(3):
        live = [*live, row(f"n{i}", f"new {i}")]
        r.send(live)
    assert asked == [["n0"], ["n1"], ["n2"]]
    r.engine._ingest_cursor = 0  # today would store the old rows again: they are looked up again
    r.send(live)
    assert len(asked[-1]) == 303


def test_shadow_sees_a_merge_stored_after_its_first_read(rig, caplog):
    first = turns(4)
    both = merged(row("m1", "one"), row("m2", "two"))
    with caplog.at_level(logging.INFO):
        r = rig("shadow").start().send(first).send([*first, both])
        r.send([*first, both, row("a", "answer", "assistant"), row("m2", "two")])
    lines = [m for m in caplog.messages if "record_mismatch" in m]
    assert len(lines) == 1 and "key=m2 " in lines[0] and "today=new by_id=stored" in lines[0] and "via=absorbed" in lines[0]


@pytest.mark.parametrize("mode", ["shadow", "uid"])
def test_a_failed_lookup_loses_nothing(rig, monkeypatch, caplog, mode):
    stored, new = turns(6), row("new", "a private new message")
    r = rig(mode).start().send(stored).start()

    def broken(*_):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(reconcile.host_uid, "known", broken)
    with caplog.at_level(logging.WARNING):
        r.send([*stored, new])
    assert [u for u, _ in r.rows()] == [m[MESSAGE_UID] for m in stored] + ["new"]
    assert "LCM host id" in caplog.text and "failed" in caplog.text and "private" not in caplog.text
    monkeypatch.undo()
    r.send([*stored, new, row("next", "later")])
    assert [u for u, _ in r.rows()][-2:] == ["new", "next"]


@pytest.mark.parametrize("mode, rows", [("shadow", 11), ("uid", 6)])
def test_a_failed_text_comparison_loses_only_the_count(rig, monkeypatch, mode, rows):
    stored = turns(6)
    r = rig(mode).start().send(stored).start()

    def broken(*_):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(r.engine._store, "get_batch", broken)
    r.send(without(stored, 3))
    assert len(r.rows()) == rows and r.engine._uid_text_changed_count == 0


@pytest.mark.parametrize("replay", REPLAYS)
def test_shadow_stores_what_content_stores_and_logs_each_difference_once(rig, caplog, replay):
    stored = turns(16)
    after = REPLAYS[replay](stored)
    seen = {}
    for mode in ("content", "shadow"):
        caplog.clear()
        with caplog.at_level(logging.INFO):
            r = rig(mode, mode).start().send(stored).start()
            before = r.engine._store.get_session_count(SID)
            returned = r.engine._ingest_messages([dict(m) for m in after])
            seen[mode] = (r.rows(), returned, r.engine._ingest_cursor, r.engine._last_ingest_reconciliation)
            lines = [m for m in caplog.messages if "record_mismatch" in m]
            again = [u for u, _ in r.rows()[before:] if u != "new"]
            assert len(lines) == (len(again) if mode == "shadow" else 0)
            r.start().send(after)
            assert [m for m in caplog.messages if "record_mismatch" in m] == lines or mode == "shadow"
            keys = [m.split("key=")[1].split()[0] for m in caplog.messages if "record_mismatch" in m]
            assert len(keys) == len(set(keys))
            assert not [m for m in lines if "text" in m or "shortened" in m]
    assert seen["shadow"] == seen["content"]


def test_shadow_logs_a_message_text_would_lose(rig, caplog):
    first = [row("u1", "yes"), row("u2", "ok", "assistant")]
    with caplog.at_level(logging.INFO):
        r = rig("shadow").start().send(first).start().send([row("u3", "yes"), row("u4", "ok", "assistant")])
    assert len(r.rows()) == 2
    lines = [m for m in caplog.messages if "record_mismatch" in m]
    assert [("key=u3 " in m, "today=stored" in m, "by_id=new" in m) for m in lines[:1]] == [(True, True, True)]
    assert len(lines) == 2


def test_a_changed_text_keeps_the_first_and_is_counted_once(rig, caplog):
    stored = turns(6)
    changed = [*stored[:3], {**stored[3], "content": "[a shorter secret]"}, *stored[4:]]
    with caplog.at_level(logging.INFO):
        r = rig().start().send(stored).start().send(changed)
        assert r.engine._uid_text_changed_count == 1
        r.start().send(changed)
    assert [c for _, c in r.rows()] == [m["content"] for m in stored]
    lines = [m for m in caplog.messages if "uid_text_changed" in m]
    assert len(lines) == 1 and "key=u3" in lines[0] and "secret" not in lines[0]


@pytest.mark.parametrize("note", [*_INTERRUPTED_NOTICES, *DANGLING_NOTICES])
def test_the_result_takes_the_place_of_the_note_that_stood_in_for_it(rig, note):
    """A restart shows the engine a recovery note under the id of a tool result; the next one shows the result."""
    def history(text):
        return [row("u1", "go"), row("a1", "", "assistant", tool_calls=[{"id": "c1", "function": {"name": "terminal"}}]),
                row("t1", text, "tool", tool_call_id="c1"), row("u2", "and now?")]
    r = rig().start().send(history(note)).start().send(history("42 files copied"))
    assert r.rows() == [("u1", "go"), ("a1", ""), ("t1", "42 files copied"), ("u2", "and now?")]
    assert [hit["store_id"] for hit in r.engine._store.search("copied", session_id=SID)] == [3]
    r.start().send(history(note))  # a note never replaces a result
    assert r.rows()[2] == ("t1", "42 files copied") and len(r.rows()) == 4


@pytest.mark.parametrize("before", [(), (DANGLING_NOTICES[0],)], ids=["stored first", "after a note"])
def test_a_result_that_only_begins_like_a_note_is_kept(rig, before):
    """A tool can print the note's first words; the host's shorter text must not replace that result."""
    printed, short = "[Orphan recovery: log heading]\nCopied 42 files", "[Old tool output cleared to save context space]"
    call = row("a1", "", "assistant", tool_calls=[{"id": "c1", "function": {"name": "terminal"}}])
    r = rig().start()
    for text in (*before, printed, short):
        r.send([row("u1", "go"), call, row("t1", text, "tool", tool_call_id="c1"), row("u2", "and now?")]).start()
    assert r.rows()[2] == ("t1", printed) and len(r.rows()) == 4


def noted_call(*results, tool="terminal"):
    """One tool call and the rows the host shows for its result, all under the id ``t1``."""
    call = row("a1", "", "assistant", tool_calls=[{"id": "c1", "function": {"name": tool}}])
    return [row("u1", "go"), call, *(row("t1", text, "tool", tool_call_id="c1") for text in results), row("u2", "next")]


def test_of_two_rows_with_the_id_of_a_note_the_first_is_kept(rig):
    r = rig().start().send(noted_call(DANGLING_NOTICES[0])).start().send(noted_call("42 files copied", "other text"))
    assert r.rows()[2] == ("t1", "42 files copied") and len(r.rows()) == 4


@pytest.mark.parametrize("stub", [
    "[Old tool output cleared to save context space]", "[terminal] ran `cp` -> exit 0 (9,000 chars)",
    "[Duplicate tool output — same content as a more recent call]"])
def test_what_the_host_leaves_for_a_cleared_result_does_not_replace_a_note(rig, stub):
    r = rig().start().send(noted_call(DANGLING_NOTICES[0])).start().send(noted_call(stub))
    assert r.rows()[2] == ("t1", DANGLING_NOTICES[0])
    r.start().send(noted_call("42 files copied"))
    assert r.rows()[2] == ("t1", "42 files copied") and len(r.rows()) == 4


@pytest.mark.parametrize("tool", [*_TOOL_RESULT_SUMMARIZERS, "some_plugin_tool"])
def test_no_summary_the_host_writes_for_a_cleared_result_replaces_a_note(rig, tool):
    result = json.dumps({"output": "42 files\ncopied", "exit_code": 0})
    summary = _summarize_tool_result(tool, '{"command": "cp -v"}', result)
    r = rig().start().send(noted_call(DANGLING_NOTICES[0], tool=tool)).start().send(noted_call(summary, tool=tool))
    assert r.rows()[2] == ("t1", DANGLING_NOTICES[0])
    r.start().send(noted_call(result, tool=tool))
    assert r.rows()[2] == ("t1", result) and len(r.rows()) == 4


@pytest.mark.parametrize("result, summarize", [
    ("BLOCKED: the user has NOT consented", _summarize_tool_result),
    (json.dumps({"status": "pending_approval"}), _summarize_tool_result),
    ("a line of the result\n" * 400, unread_excerpt_stub)], ids=["refused", "waits for approval", "excerpt"])
@pytest.mark.parametrize("args", ["{}", '{"command": "cp a b\\ncp c d"}'])
def test_no_other_line_for_a_plugin_tool_replaces_a_note(rig, result, summarize, args):
    summary = summarize("build_report", args, result)
    r = rig().start().send(noted_call(DANGLING_NOTICES[0], tool="build_report")).start()
    r.send(noted_call(summary, tool="build_report"))
    assert r.rows()[2] == ("t1", DANGLING_NOTICES[0])


@pytest.mark.parametrize("tool, result", [
    ("terminal", "[term] 42 files copied"), ("build_report", "[build_report] 42 files copied"),
    ("build_report", "[build] 42 files copied"), ("build_report", "[build_report] copied\n2 files BLOCKED, not run")])
def test_a_result_that_starts_with_a_name_in_brackets_replaces_a_note(rig, tool, result):
    r = rig().start().send(noted_call(DANGLING_NOTICES[0], tool=tool)).start().send(noted_call(result, tool=tool))
    assert r.rows()[2] == ("t1", result)


@pytest.mark.parametrize("externalized", [False, True])
@pytest.mark.parametrize("shape", ["bare", "untrusted", "with a hint", "with an image"])
def test_the_preview_of_a_spilled_result_does_not_replace_a_note(rig, monkeypatch, shape, externalized):
    """The local host writes the file under the profile, where LCM does not look for it: it would save the preview."""
    r, config = rig(), {"large_output_externalization_enabled": externalized,
                        "large_output_externalization_threshold_chars": 1000}
    monkeypatch.setenv("HERMES_HOME", str(r.home))
    full = "a line of the result\n" * 9000
    shown = maybe_persist_tool_result(full, "web_extract", "c1", threshold=1000)
    spill, = (r.home / "cache" / "spillover").iterdir()
    assert str(spill) in shown and spill.read_text() == full
    shown = {"bare": shown, "untrusted": make_tool_result_message("web_extract", shown, "c1")["content"],
             "with a hint": shown + "\n\n[Subdirectory context discovered: AGENTS.md]\nread this",
             "with an image": [{"type": "text", "text": shown}, {"type": "image_url", "image_url": {"url": "https://x/y.png"}}],
             }[shape]
    r.start(**config).send(noted_call(DANGLING_NOTICES[0])).start(**config).send(noted_call(shown))
    assert r.rows()[2] == ("t1", DANGLING_NOTICES[0])
    r.start().send(noted_call("the whole result"))
    assert r.rows()[2] == ("t1", "the whole result") and len(r.rows()) == 4


@pytest.mark.parametrize("ignored", [False, True])
def test_a_spilled_result_with_a_secret_replaces_a_note_whole(rig, tmp_path, monkeypatch, ignored):
    """The host's marker shows the start of a file; the secret in it is redacted only after the file is found."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    secret, spill = "sk-" + "a1B2" * 10, tmp_path / "hermes-results" / "c1.txt"
    spill.parent.mkdir()
    start = f"api_key={secret}\n" + "line\n" * 20
    full = start + "only in the file\n" * 200
    spill.write_text(full)
    marker = (f"<persisted-output>\nThis tool result was too large ({len(full):,} characters, 3.4 KB).\n"
              f"Full output saved to: {spill}\nPreview (first {len(start)} chars):\n{start}\n...\n</persisted-output>")
    config = {"sensitive_patterns_enabled": True, "large_output_externalization_enabled": True}
    monkeypatch.setattr(LCMEngine, "_matches_ignore_message_patterns",
                        lambda self, msg: ignored and "too large" in str(msg.get("content")))
    r = rig().start(**config).send(noted_call(DANGLING_NOTICES[0])).start(**config).send(noted_call(marker))
    stored = r.rows()[2][1]
    if ignored:
        assert stored == DANGLING_NOTICES[0]
        return
    saved = [text for f in r.home.rglob("*.json") if "only in the file" in (text := f.read_text())]
    assert stored.startswith("[Externalized") and len(saved) == 1
    assert secret not in stored + saved[0]


def test_two_rows_with_one_id_in_one_batch(rig):
    r = rig().start().send([row("u1", "first"), row("u1", "second"), row("u2", "x", "assistant")])
    assert r.rows() == [("u1", "first"), ("u2", "x")]
    assert r.engine._uid_text_changed_count == 1


def rotated(r, stored):
    """Compaction ended session ``s`` and opened ``child``: a summary, the kept tail, then a new turn."""
    r.start().send(stored)
    child = [row(None, SUMMARY), *stored[-4:]]
    r.engine._ingest_cursor = len(child)  # what compress() leaves
    r.engine.on_session_start("child", boundary_reason="compression", old_session_id=SID, platform="cli")
    child = [{**child[0], MESSAGE_UID: "sum"}, *child[1:], row("c1", "asked in the child")]  # the host's commit
    r.send(child)
    return child


def test_a_compaction_child_knows_its_parents_rows(rig):
    """The boundary leaves raw rows with the parent session, so the child's kept tail is stored there."""
    stored = turns(12)
    r = rig()
    child = rotated(r, stored)
    assert r.rows("child") == [("c1", "asked in the child")]
    r.start("child").send(child)
    r.start("child").send([*without(child, 2), row("c2", "after a restart")])
    assert [u for u, _ in r.rows("child")] == ["c1", "c2"]
    assert len(r.rows()) == 12
    # The next compaction: the grandchild follows both.
    r.engine.on_session_start("grandchild", boundary_reason="compression", old_session_id="child", platform="cli")
    r.start("grandchild").send([child[3], child[-1], row("g1", "in the grandchild")])
    r.start("grandchild").send([child[3], child[-1], row("g1", "in the grandchild")])
    assert [u for u, _ in r.rows("grandchild")] == ["g1"]


def test_rows_reassigned_to_another_session_are_known_there(rig):
    stored = turns(6)
    r = rig().start().send(stored)
    assert r.engine._store.reassign_session_messages(SID, "moved") == 6
    r.start("moved").send([*without(stored, 2), row("new", "n")])
    assert [u for u, _ in r.rows("moved")] == [m[MESSAGE_UID] for m in stored] + ["new"]


def test_a_branch_keeps_its_own_copy(rig):
    """A branch copies rows with their ids into another session of the same chat; it is not a compaction child."""
    stored = turns(6)
    r = rig().start()
    r.engine.on_session_start(SID, platform="cli", conversation_id="chat")
    r.send(stored)
    r.engine.on_session_start("branch", platform="cli", conversation_id="chat")
    r.send([*stored[:4], row("b1", "in the branch")])
    assert [u for u, _ in r.rows("branch")] == ["u0", "u1", "u2", "u3", "b1"]


def test_rows_the_engine_leaves_out_stay_out(rig):
    """An ignored message and a summary have ids the store never gets; that must not make them new on each pass."""
    r = rig().start()
    # A compiled ignore_message_patterns entry; the real ones need the optional ``regex`` package.
    r.engine._compiled_ignore_message_patterns = [
        SimpleNamespace(pattern="^HEARTBEAT", search=lambda text, timeout: text.startswith("HEARTBEAT"))]
    live = [row("sum", SUMMARY), row("h", "HEARTBEAT ok"), *turns(3)]
    r.engine._ingest_cursor = 1  # the summary came out of compress()
    r.send(live).send([*live, row("n1", "one more")]).send([*live, row("n1", "one more"), row("n2", "another")])
    assert [u for u, _ in r.rows()] == ["u0", "u1", "u2", "n1", "n2"]
    assert r.engine._ignored_message_count == 1


def test_an_ignored_row_does_not_reserve_its_id(rig):
    r = rig().start()
    r.engine._compiled_ignore_message_patterns = [
        SimpleNamespace(pattern="^heartbeat$", search=lambda text, timeout: text == "heartbeat")]
    r.send([row("u1", "heartbeat"), row("u1", "Keep this note")])
    assert r.rows() == [("u1", "Keep this note")]


@pytest.mark.parametrize("already_passed", [False, True], ids=["new rows", "rows before the cursor"])
def test_a_row_ignored_through_its_stored_copy_does_not_reserve_its_id(rig, caplog, already_passed):
    """The row's own text matches no pattern; the stored row its ``store_id`` names does, so it is dropped."""
    kept = {}
    for mode in ("content", "shadow", "uid"):
        r = rig(mode, mode).start().send([row("seed", "heartbeat"), *turns(6)])
        seed, = r.engine._store.connection.execute("SELECT store_id FROM messages WHERE host_uid = 'seed'").fetchone()
        r.engine._compiled_ignore_message_patterns = [
            SimpleNamespace(pattern="^heartbeat$", search=lambda text, timeout: text == "heartbeat")]
        pair = [row("fresh", "placeholder", store_id=seed), row("fresh", "Keep this note")]
        with caplog.at_level(logging.INFO):
            for _ in range(2):
                r.send(pair if already_passed else [row("seed", "heartbeat"), *turns(6), *pair])
        kept[mode] = [c for u, c in r.rows() if u == "fresh"]
    assert kept["uid"] == ["Keep this note"]
    assert kept["shadow"] == kept["content"] == ([] if already_passed else ["Keep this note"])
    logged = [m for m in caplog.messages if "record_mismatch" in m]
    assert len(logged) == already_passed and all("today=stored by_id=new" in m for m in logged)


def test_a_chain_write_leaves_another_transaction_alone(rig, caplog):
    """``/lcm doctor clean apply`` deletes in one transaction on the same connection, without the store's write lock.
    A compaction boundary in the middle must not commit it: when the cleanup then fails, its deletes roll back."""
    r = rig("shadow").start("old").send(turns(4)).start("current")

    def boundary_then_failure(*_, **__):
        assert r.engine._store.connection.execute("SELECT COUNT(*) FROM messages").fetchone() == (0,)
        r.engine._record_compaction_child("parent", "child")
        raise sqlite3.OperationalError("disk I/O error")

    r.engine._archive_chunks_for_messages = boundary_then_failure
    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
        command._delete_clean_candidates_atomically(r.engine, {"old"})
    assert len(r.rows("old")) == 4
    assert len([m for m in caplog.messages if "compaction chain write failed" in m]) == 1
    r.engine._record_compaction_child("parent", "child")  # the connection is free again
    assert r.engine._store.read_metadata_json("host_uid_chain:child") == ["parent"]


def test_no_transaction_can_start_inside_a_chain_write(rig, monkeypatch):
    r = rig("shadow").start()
    store = r.engine._store
    conn, real, started = store.connection, store.write_metadata_json, threading.Event()

    def begin():
        conn.execute("BEGIN IMMEDIATE")
        started.set()

    cleanup = threading.Thread(target=begin)

    def write(*args, **kwargs):
        cleanup.start()
        assert not started.wait(0.2)
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "write_metadata_json", write)
    reconcile.host_uid.extend_chain(store, "parent", "child")
    cleanup.join(10)
    assert started.is_set() and conn.in_transaction  # the cleanup's own, not committed by the chain write
    conn.rollback()
    assert store.read_metadata_json("host_uid_chain:child") == ["parent"]


def test_new_rows_with_the_text_of_cached_ones_keep_their_own_ids(rig):
    """No restart: the engine reuses its cached copy of rows with equal text, and that copy has the old ids."""
    r = rig().start().send([row("u1", "yes"), row("a1", "ok", "assistant")])
    for _ in range(2):
        r.send([row("u2", "yes"), row("a2", "ok", "assistant")])
    assert [u for u, _ in r.rows()] == ["u1", "a1", "u2", "a2"]


@pytest.mark.parametrize("mode", ["content", "shadow", "uid"])
def test_a_damaged_payload_file_does_not_stop_a_new_row(rig, mode):
    """The parent's tool result was moved to a file that now holds a JSON array: reading its text back raises."""
    moved = {"large_output_externalization_enabled": True}
    call = [{"id": "c", "type": "function", "function": {"name": "t", "arguments": "{}"}}]
    r = rig(mode).start(**moved).send([row("u1", "go"), row("a1", "", "assistant", tool_calls=call),
                                       row("t1", "long output " * 4000, "tool", tool_call_id="c")])
    r.engine.on_session_start("child", boundary_reason="compression", old_session_id=SID, platform="cli")
    files = [f for f in r.home.rglob("*.json") if "long output" in f.read_text(encoding="utf-8")]
    assert files
    for file in files:
        file.write_text("[]", encoding="utf-8")
    r.start("child", **moved).send([row("t1", "shortened", "tool", tool_call_id="c"), row("n1", "new question")])
    assert r.rows("child")[-1] == ("n1", "new question")


def test_a_new_message_merged_into_a_summary_is_stored_once(rig):
    """The host joins neighbouring user rows, so a person's new words can arrive inside the engine's own summary row."""
    stored = turns(4)
    r = rig().start().send(stored)
    r.engine._ingest_cursor = 2  # what compress() leaves: the summary and one kept row
    r.engine.on_session_start("child", boundary_reason="compression", old_session_id=SID, platform="cli")
    live = [merged(row("sum", SUMMARY), row("new", "please keep this")), stored[-1]]
    for _ in range(2):
        r.send(live)
        assert [(u, "please keep this" in c) for u, c in r.rows("child")] == [("sum", True)]
        r.start("child")
    r.send(live)
    # Only a stored row merged in: its words are safe, so the summary is not stored for them.
    r.engine._ingest_cursor = 2
    r.engine.on_session_start("grandchild", boundary_reason="compression", old_session_id="child", platform="cli")
    r.send([merged(row("sum2", SUMMARY), stored[2]), stored[-1]])
    assert r.rows("grandchild") == []


def test_masking_and_moved_payloads_still_happen_first(rig):
    secret = "sk-proj-" + "a1B2" * 12
    big = "long output " * 4000
    live = [row("u1", f"my key is {secret}"),
            row("a1", "", "assistant", tool_calls=[{"id": "c", "type": "function",
                                                    "function": {"name": "t", "arguments": "{}"}}]),
            row("t1", big, "tool", tool_call_id="c")]
    content = {}
    for mode in ("content", "uid"):
        masking = {"sensitive_patterns_enabled": True, "sensitive_patterns": ["all"]}
        r = rig(mode, mode).start(**masking, large_output_externalization_enabled=True).send(live[:1])
        r.start(**masking, large_output_externalization_enabled=True).send(live)
        content[mode] = [c for _, c in r.rows()]
        assert secret not in json.dumps(content[mode]) and big not in content[mode]
    assert len(content["uid"]) == 3 and content["uid"][0] == content["content"][0]


def test_the_lookup_only_ever_reads_lcm_db(rig, monkeypatch):
    """``state.db`` has a ``messages`` table too. Every connection the module uses, on every path that reaches it, is
    the one MessageStore opened on lcm.db, and the module's own SQL cannot write to it."""
    host_uid, files, statements = reconcile.host_uid, set(), []
    real = host_uid._connection

    def watched(store):
        conn = real(store)
        files.update(Path(name).name for _, _, name in conn.execute("PRAGMA database_list").fetchall())
        return SimpleNamespace(execute=lambda sql, args: statements.append(sql) or conn.execute(sql, args),
                               in_transaction=conn.in_transaction, _guard_lock=conn._guard_lock)

    monkeypatch.setattr(host_uid, "_connection", watched)
    for mode in ("uid", "shadow"):
        r = rig(mode, mode)
        child = rotated(r, turns(12))
        r.start("child").send([*without(child, 2), row("c2", "after a restart")])
        r.start("child").send([row("c3", "asked in the child"), row("c4", "after a restart")])
        assert r.engine._store.read_metadata_json("host_uid_chain:child") == [SID]  # the ancestors were looked up too
    assert files == {"lcm.db"}
    assert any("COUNT(*)" in s for s in statements) and all(s.startswith("SELECT ") for s in statements)


def test_a_state_db_is_refused(tmp_path):
    """Handed the session store's file, every query fails instead of answering from the wrong ``messages`` table."""
    open_persistence(profile_scope(home=tmp_path), eager=True).close()
    with sqlite3.connect(tmp_path / "state.db") as conn:
        store = SimpleNamespace(connection=conn, db_path=tmp_path / "state.db", read_metadata_json=lambda key: None,
                                get_session_count=lambda sid: 0)
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone() == (0,)
        for query in (lambda: reconcile.host_uid.known(store, SID, ["u1"]),
                      lambda: reconcile.host_uid.has_unbound_rows(store, SID)):
            with pytest.raises(sqlite3.OperationalError, match="host_uid"):
                query()


def test_the_default_is_shadow():
    assert LCMConfig().replay_identity == "shadow"


def test_the_pinned_interface():
    host_uid = reconcile.host_uid
    assert host_uid.MODES == ("content", "shadow", "uid")
    assert host_uid.uids_of({MESSAGE_UID: "a", ABSORBED_MESSAGE_UIDS: ["b", "", 3, "a", "b", "c"]}) == ("a", "b", "c")
    assert host_uid.uids_of({"role": "user"}) == host_uid.uids_of({ABSORBED_MESSAGE_UIDS: ["b"]}) == ()
    stored = {"a": host_uid.Known(1, "uid"), "b": host_uid.Known(1, "absorbed")}
    rows = [row("a", ""), row(None, ""), row("b", ""), {MESSAGE_UID: "a", ABSORBED_MESSAGE_UIDS: ["z"]}, row("z", "")]
    assert host_uid.new_rows(rows, stored) == [3]


def test_the_change_is_listed_as_fork_surface():
    listed = (Path(reconcile.__file__).parent / "VENDORED_FROM.txt").read_text(encoding="utf-8")
    assert "host_uid.py" in listed and Path(__file__).name in listed
