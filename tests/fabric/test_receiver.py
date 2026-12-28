"""The receiver (card t_8269172e): the central store's one writer. What a push must pass to be applied, what is
filed as a tail instead, what a kill leaves behind, and how a tail ends."""
from __future__ import annotations

import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.client import HTTPConnection
from pathlib import Path

import pytest

from fabric.contracts import wire
from fabric.receiver import CentralStore, StoreLocked, call, listen, service
from fabric.receiver.__main__ import main
from persistence import ProfileScope
from persistence.conversation.messages import NewMessage
from persistence.sqlite import SQLiteBackend
from persistence.sqlite.admin import SQLiteProfileRepairAdmin
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.session_move import export_session_tree, import_session_tree
from sqlite_support import WalUnsupportedError
from tests.fixtures.storage_seed import seed_messages, seed_session

REPO = Path(wire.__file__).resolve().parents[2]
VECTORS = json.loads((Path(wire.__file__).parent / "vectors.json").read_text(encoding="utf-8"))
KEYS = {key_id: text.encode("utf-8") for key_id, text in VECTORS["keys"].items()}
MANIFEST = VECTORS["shapes"]["carry_manifest"]["valid"]
SESSION = "20261225_063000_0c1c1c1c"
DAY_MS = 86_400_000
T0 = 1_798_200_000_000


class Host:
    """A session host's side of the copy stream: its own row ids, a write counter that stamps every row it writes,
    and the position the receiver last answered with."""

    def __init__(self, name, epoch, *, first_row_id=1, key_id="test-1", session=SESSION):
        self.name, self.epoch, self.key_id, self.session = name, epoch, key_id, session
        self.rows, self.writes, self.next_id = {}, 0, first_row_id
        self.head, self.sent, self.title, self.base, self.base_version = "", 0, "flaky test", 0, 0

    def write(self, uid, content="", **columns):
        self.writes, row_id, self.next_id = self.writes + 1, self.next_id, self.next_id + 1
        self.rows[row_id] = {"row_id": row_id, "version": self.writes, "row": {
            "message_uid": uid, "role": "user", "content": content or uid, "active": 1, "compacted": 0, **columns}}
        return row_id

    def change(self, row_id, **columns):
        self.writes += 1
        self.rows[row_id] = dict(self.rows[row_id], version=self.writes, row=dict(self.rows[row_id]["row"], **columns))

    def compact(self):
        """In-place compaction as the store does it: every live row is archived, a summary is written, and the
        newest live row is written again under its own message_uid."""
        live = [entry for _, entry in sorted(self.rows.items()) if entry["row"]["active"]]
        for entry in live:
            self.change(entry["row_id"], active=0, compacted=1)
        self.write(f"summary-{self.writes}", "[CONTEXT COMPACTION] summary")
        self.write(live[-1]["row"]["message_uid"], live[-1]["row"]["content"])

    def adopt(self, copy):
        """Take over a conversation pulled from the central copy (``export_session``'s answer): the same messages
        under this store's row ids, built on the position they were read at."""
        self.base, self.base_version = copy["position"]["epoch"], copy["position"]["version"]
        for row in copy["messages"]:
            self.write(row["message_uid"], **{name: value for name, value in row.items() if name != "message_uid"})

    def history(self):
        return [entry["row"] for _, entry in sorted(self.rows.items())]

    def batch(self, *, whole=False, lcm=None, **changed):
        after = 0 if whole else self.sent
        grant = wire.sign_grant({"session_id": self.session, "host": self.name, "epoch": self.epoch,
                                 "expires_at_ms": T0 + 60_000, "coordinator_epoch": 3, "held_until_ms": 0,
                                 "hold_reason": ""}, self.key_id, KEYS[self.key_id])
        batch = {"v": 1, "session_id": self.session, "host": self.name, "epoch": self.epoch, "base_epoch": self.base,
                 "base_version": self.base_version, "prev_hash": self.head,
                 "after_version": after, "through_version": self.writes, "row_count": len(self.rows),
                 "rows": [entry for _, entry in sorted(self.rows.items()) if entry["version"] > after],
                 "session_export": {"session": {"id": self.session, "title": self.title}, "system_prompt": "sys"},
                 "manifest": MANIFEST, "grant": grant}
        if lcm is not None:
            batch["session_export"]["lcm"] = lcm
        return dict(batch, **changed)

    def send(self, store, **how):
        answer = store.push(self.batch(**how))
        assert wire.validate("push_answer", answer) == []
        if answer["result"] == "applied":
            self.head, self.sent = answer["position"]["head"], answer["position"]["version"]
        return answer


@pytest.fixture
def clock():
    return [T0]


@pytest.fixture
def store(tmp_path, clock):
    opened = CentralStore(tmp_path / "central.db", KEYS, now_ms=lambda: clock[0])
    yield opened
    opened.close()


def _held(store, session=SESSION):
    """What the copy holds of a conversation: its message rows in order."""
    return store.export_session(session)["messages"]


def _first_push(store, *uids, name="gpu-box", epoch=7):
    host = Host(name, epoch)
    for uid in uids:
        host.write(uid)
    assert host.send(store, whole=True)["result"] == "applied"
    return host


# ---- a conversation restored from the copy equals its source

def _real_store(path: Path):
    path.parent.mkdir(parents=True)
    scope = ProfileScope(profile_dir=path.parent, name="default")
    return SQLiteBackend({scope.hermes_home_key: path}), scope


def _comparable(payload):
    """A move payload's message rows without the per-store counters ``import_moved_session`` itself leaves out."""
    return [wire.row_to_wire({name: value for name, value in row.items() if name not in ("id", "display_order")})
            for row in payload["messages"]]


def test_a_real_session_pushed_and_restored_into_an_empty_store_has_the_same_rows(tmp_path, store):
    """export_session_for_move on a compacted session -> one whole-session batch -> the receiver -> the copy's
    export -> import_moved_session into an empty store: the rows there are the source's, by message_uid and by
    digest. The compaction makes one message_uid name two rows, so the uid cannot be the receiver's key."""
    source, restored = tmp_path / "source" / "state.db", tmp_path / "restored" / "state.db"
    backend, scope = _real_store(source)
    try:
        opened = backend.open(scope)
        seed_session(opened, SESSION, "cli", system_prompt="sys")
        seed_messages(opened, SESSION, *({"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i} caf\u00e9"}
                                         for i in range(4)))
        opened.messages.compact(SESSION, [NewMessage.from_live({"role": "user", "content": "summary"})],
                                carried_tail_count=0)
        seed_messages(opened, SESSION, {"role": "assistant", "content": "after the compaction"})
    finally:
        backend.close()
    sent = SQLiteProfileRepairAdmin(source, read_only=True).export_session_for_move(SESSION)
    uids = [row["message_uid"] for row in sent["messages"]]
    assert len(sent["messages"]) >= 6 and {row["active"] for row in sent["messages"]} == {0, 1}

    host = Host("gpu-box", 7)
    assert all(isinstance(row["display_identity"], bytes) for row in sent["messages"])
    rows = [{"row_id": row["id"], "version": at, "row": wire.row_to_wire(row)}
            for at, row in enumerate(sent["messages"], start=1)]
    export = {name: sent[name] for name in wire.SESSION_EXPORT_KEYS}
    batch = host.batch(whole=True, rows=rows, through_version=len(rows), row_count=len(rows), session_export=export)
    answer = store.push(batch)
    assert answer["result"] == "applied", answer["reason"]

    backend, scope = _real_store(restored)
    backend.close()
    target = SQLiteProfileRepairAdmin(restored, read_only=False)
    copy = store.export_session(SESSION)
    assert copy.pop("position") == store.position(SESSION)          # where a host that continues from it builds on
    copy["messages"] = [wire.row_from_wire(row) for row in copy["messages"]]
    assert target.import_moved_session(copy, profile_name="default") == "imported"
    back = target.export_session_for_move(SESSION)
    assert [row["message_uid"] for row in back["messages"]] == uids
    assert wire.rows_digest(_comparable(back)) == wire.rows_digest(_comparable(sent))
    assert back["system_prompt"] == sent["system_prompt"] == "sys"
    assert back["session"]["id"] == SESSION


def test_a_compaction_sends_the_rows_it_wrote_and_the_copy_matches(store):
    host = _first_push(store, "u1", "u2", "u3", "u4")
    host.compact()
    batch = host.batch()
    assert len(batch["rows"]) == 6 and batch["row_count"] == 6      # 4 archived, the summary, the copy of u4
    assert [entry["row"]["message_uid"] for entry in batch["rows"]].count("u4") == 2
    assert host.send(store)["result"] == "applied"
    assert _held(store) == host.history()
    assert wire.rows_digest(_held(store)) == wire.rows_digest(host.history())

    host.write("u5")
    assert len(host.batch()["rows"]) == 1                           # the next batch is the one new row
    position = host.send(store)["position"]
    assert wire.validate("copy_position", position) == []
    assert position == {"v": 1, "session_id": SESSION, "host": "gpu-box", "epoch": 7, "head": host.head,
                        "version": host.writes, "row_count": 7}
    assert position == store.position(SESSION) and _held(store) == host.history()
    assert store.export_session(SESSION)["session"] == {"id": SESSION, "title": "flaky test"}

    host.write("u6")                                                # a batch may carry part of the export
    assert host.send(store, session_export={"session": {"id": SESSION, "title": "renamed"}})["result"] == "applied"
    copy = store.export_session(SESSION)
    assert (copy["session"]["title"], copy["system_prompt"], len(copy["messages"])) == ("renamed", "sys", 8)
    assert store.position("no-such-session") is None and store.export_session("no-such-session") is None
    assert "lcm" not in store.export_session(SESSION)               # no summary tree was ever sent


# ---- the epoch

def test_a_push_under_an_old_epoch_lands_as_a_tail_and_the_conversation_is_unchanged(store):
    old = _first_push(store, "u1", "u2")
    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    new.write("u3-on-ci-box")
    assert new.send(store, whole=True)["result"] == "applied"
    before = (_held(store), store.position(SESSION))
    assert before[0] == new.history() and before[1]["epoch"] == 8 and before[1]["host"] == "ci-box"

    old.write("late-1")
    old.write("late-2")
    answer = old.send(store)
    assert answer["result"] == "tail" and "epoch 7 is below the current epoch 8" in answer["reason"]
    assert answer["position"] == before[1]                          # the stale host is told who holds it now
    assert (_held(store), store.position(SESSION)) == before
    [tail] = store.tails()
    assert (tail["session_id"], tail["host"], tail["epoch"], tail["rows"], tail["kept"]) == (
        SESSION, "gpu-box", 7, 2, False)
    assert [row["message_uid"] for row in store.tail_rows(tail["tail_id"])] == ["late-1", "late-2"]

    old.write("late-3")
    assert old.send(store)["result"] == "tail"
    [again] = store.tails()                                         # one tail per host and epoch
    assert again["tail_id"] == tail["tail_id"] and again["rows"] == 3
    assert (_held(store), store.position(SESSION)) == before


def test_one_epoch_has_one_host_and_a_new_epoch_starts_with_the_whole_session(store):
    held = _first_push(store, "u1", "u2")
    before = (_held(store), store.position(SESSION))

    rival = Host("ci-box", 7, first_row_id=100)
    rival.write("from-a-second-host")
    answer = rival.send(store, whole=True)
    assert answer["result"] == "tail" and "epoch 7 is held by gpu-box" in answer["reason"]

    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    new.sent = new.writes - 1
    answer = new.send(store)
    assert answer["result"] == "resend" and "epoch 8 starts with the whole session" in answer["reason"]
    assert (_held(store), store.position(SESSION)) == before
    assert new.send(store, whole=True)["result"] == "applied"

    new.write("u3")                                                 # epoch 8's chain holds epoch 8's batches only
    assert new.send(store, prev_hash=held.head)["result"] == "gap" and store.tails() == [store.tails()[0]]
    assert new.send(store)["result"] == "applied" and _held(store) == new.history()


def test_a_new_epoch_replaces_the_history_and_files_what_it_does_not_carry(store):
    """The old host's last rows reach the copy after the new host pulled: they are in the copy, not in the new
    history. The new history replaces the old one whole, and those rows go to the old host's tail."""
    old = _first_push(store, "u1", "u2")
    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    old.write("u3-never-pulled")
    assert old.send(store)["result"] == "applied"                   # epoch 7 is still the current one
    new.write("u4-on-ci-box")
    assert new.send(store, whole=True)["result"] == "applied"
    assert _held(store) == new.history()
    assert [row["message_uid"] for row in _held(store)] == ["u1", "u2", "u4-on-ci-box"]
    [tail] = store.tails()
    assert (tail["host"], tail["epoch"]) == ("gpu-box", 7) and "epoch 8's history does not carry" in tail["reason"]
    assert [row["message_uid"] for row in store.tail_rows(tail["tail_id"])] == ["u3-never-pulled"]


def test_a_computer_that_comes_back_with_its_old_copy_must_pull_before_it_pushes(store):
    """A writes m1 and m2 under epoch 1. B continues under epoch 2 with m3 and m4. A is granted epoch 3 and still
    holds what it had, plus m5. Its history was built on epoch 1 and the copy is at epoch 2: nothing is applied or
    filed, and A is told to pull. Epochs are compared, not rows."""
    first = Host("gpu-box", 1)
    for uid in ("m1", "m2"):
        first.write(uid)
    assert first.send(store, whole=True)["result"] == "applied"
    other = Host("ci-box", 2, first_row_id=100)
    other.adopt(store.export_session(SESSION))
    for uid in ("m3", "m4"):
        other.write(uid)
    assert other.send(store, whole=True)["result"] == "applied"
    before = (_held(store), store.position(SESSION))
    assert [row["message_uid"] for row in before[0]] == ["m1", "m2", "m3", "m4"]

    back = Host("gpu-box", 3)
    for uid in ("m1", "m2", "m5"):
        back.write(uid)
    for built_on in (1, 0):                                         # its own old lease, or a claim to be new
        back.base, back.base_version = built_on, 2 * built_on
        answer = back.send(store, whole=True)
        assert answer["result"] == "resend" and answer["position"] == before[1]
        assert f"built on epoch {built_on}, the copy is at epoch 2: pull it, then push" in answer["reason"]
    assert (_held(store), store.position(SESSION)) == before and store.tails() == []

    pulled = Host("gpu-box", 3, first_row_id=200)
    pulled.adopt(store.export_session(SESSION))
    pulled.write("m5")
    assert pulled.send(store, whole=True)["result"] == "applied"
    assert [row["message_uid"] for row in _held(store)] == ["m1", "m2", "m3", "m4", "m5"]
    assert store.tails() == [] and store.position(SESSION)["epoch"] == 3


def test_what_the_old_host_wrote_after_the_new_host_pulled_is_filed_even_for_a_message_both_hold(store):
    """The old host rewrites a message the new host already pulled, and pushes it while its epoch is still the
    current one. The new history holds that message as it was pulled, so the message is in both: the rewrite is
    filed in the old host's tail, with the row the new host never saw, and not dropped."""
    old = _first_push(store, "u1", "u2")
    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    assert (new.base, new.base_version) == (7, 2)
    old.change(2, content="u2, rewritten after the pull")
    old.write("u3-never-pulled")
    assert old.send(store)["result"] == "applied"                   # epoch 7 is still the current one
    new.write("u4-on-ci-box")
    assert new.send(store, whole=True)["result"] == "applied"
    assert [(row["message_uid"], row["content"]) for row in _held(store)] == [
        ("u1", "u1"), ("u2", "u2"), ("u4-on-ci-box", "u4-on-ci-box")]
    [tail] = store.tails()
    assert (tail["host"], tail["epoch"], tail["rows"]) == ("gpu-box", 7, 2)
    assert [row["content"] for row in store.tail_rows(tail["tail_id"])] == [
        "u2, rewritten after the pull", "u3-never-pulled"]

    # A host that names no version of the copy it was built on has seen none of it: all of it is filed, none lost.
    blind = Host("msa2-3", 9, first_row_id=200)
    blind.adopt(store.export_session(SESSION))
    blind.base_version = 0
    assert blind.send(store, whole=True)["result"] == "applied" and _held(store) == blind.history()
    filed = {tail["host"]: store.tail_rows(tail["tail_id"]) for tail in store.tails()}
    assert [row["message_uid"] for row in filed["ci-box"]] == ["u1", "u2", "u4-on-ci-box"]

    # A history built on an epoch this copy never held names no version of this copy, whatever number it carries: the
    # copy is filed whole, a message both hold included.
    elsewhere = SESSION + "-copy-behind"
    behind = Host("gpu-box", 7, session=elsewhere)
    ahead = Host("ci-box", 9, session=elsewhere, first_row_id=100)
    for uid in ("u1", "u2"):
        behind.write(uid)
        ahead.write(uid)
    behind.change(2, content="u2, as only this copy has it")
    assert behind.send(store, whole=True)["result"] == "applied"
    ahead.base, ahead.base_version = 8, 99
    assert ahead.send(store, whole=True)["result"] == "applied"
    [tail] = [tail for tail in store.tails() if tail["session_id"] == elsewhere]
    assert (tail["host"], tail["epoch"]) == ("gpu-box", 7) and "built on epoch 8, not on this copy" in tail["reason"]
    assert [row["content"] for row in store.tail_rows(tail["tail_id"])] == ["u1", "u2, as only this copy has it"]


def test_a_batch_that_does_not_fit_the_copy_is_not_applied_and_the_whole_session_is_asked_for(store):
    host = _first_push(store, "u1", "u2", "u3")
    before = (_held(store), store.position(SESSION))

    deleted = host.rows.pop(2)["row"]                               # a delete: no version sees it
    host.write("u4")
    answer = host.send(store)
    assert answer["result"] == "resend" and "would hold 4 rows, the session holds 3" in answer["reason"]
    assert (_held(store), store.position(SESSION)) == before == (_held(store), answer["position"])

    host.sent += 1                                                  # a sender that skipped a write
    host.write("u5")
    answer = host.send(store)
    assert answer["result"] == "resend" and "the batch follows 4" in answer["reason"]
    assert (_held(store), store.position(SESSION)) == before

    assert host.send(store, whole=True)["result"] == "applied"
    assert _held(store) == host.history() and store.position(SESSION)["row_count"] == 4
    [tail] = store.tails()                                          # what the whole batch dropped is filed, not lost
    assert store.tail_rows(tail["tail_id"]) == [deleted] and (tail["host"], tail["epoch"]) == ("gpu-box", 7)


def test_a_store_that_went_back_in_time_cannot_overwrite_a_row_with_another_message(store):
    """A host restored from an older copy of its store reuses row ids for other messages under the same epoch. That
    is a second history: the batch is not applied, and the whole session that follows files the first history."""
    host = _first_push(store, "u1", "u2", "u3")
    before = (_held(store), store.position(SESSION))
    restored = Host("gpu-box", 7)
    for uid in ("u1", "u2", "u3-rewritten"):
        restored.write(uid)
    restored.head, restored.sent = host.head, host.sent              # it takes the copy's position as its own
    restored.change(2, content="u2 again")
    restored.change(3, content="u3 rewritten again")
    assert [entry["row_id"] for entry in restored.batch()["rows"]] == [2, 3]
    answer = restored.send(store)
    assert answer["result"] == "resend" and "row 3 is another message in the copy" in answer["reason"]
    assert (_held(store), store.position(SESSION)) == before        # row 2, written before row 3 failed, is undone

    assert restored.send(store, whole=True)["result"] == "applied"
    assert _held(store) == restored.history()
    [tail] = store.tails()
    # u2 as held is filed too: the store went back, so what it changed may be a write from before that
    assert [row["message_uid"] for row in store.tail_rows(tail["tail_id"])] == ["u2", "u3"]


def _went_back(host, *uids):
    """*host*'s store restored from an older copy and written again: the same row ids, from the first, now name
    *uids*. It takes the copy's position as its own."""
    restored = Host(host.name, host.epoch)
    for uid in uids:
        restored.write(uid)
    restored.head, restored.sent = host.head, host.sent
    return restored


@pytest.mark.parametrize("kept", [False, True], ids=["a tail", "a tail marked kept"])
def test_a_tail_holds_every_message_that_a_whole_session_batch_dropped_from_one_row_id(store, kept):
    """Three chained whole-session batches under one host and epoch whose row 6 is A, then B, then C: the
    conversation holds C, and the tail holds A and B. Nothing applied is dropped unfiled."""
    first = _first_push(store, "u1", "u2", "u3", "u4", "u5", "A")
    second = _went_back(first, "u1", "u2", "u3", "u4", "u5", "B")
    assert second.send(store, whole=True)["result"] == "applied"
    [tail] = store.tails()
    assert [row["message_uid"] for row in store.tail_rows(tail["tail_id"])] == ["A"]
    if kept:
        assert store.keep_tail(tail["tail_id"]) is True

    third = _went_back(second, "u1", "u2", "u3", "u4", "u5", "C")
    assert third.send(store, whole=True)["result"] == "applied"
    assert [row["message_uid"] for row in _held(store)] == ["u1", "u2", "u3", "u4", "u5", "C"]
    [tail] = store.tails()                                          # one tail per host and epoch, both rows in it
    assert (tail["rows"], tail["kept"], tail["host"], tail["epoch"]) == (2, kept, "gpu-box", 7)
    assert store.tail_rows(tail["tail_id"]) == [first.history()[5], second.history()[5]]

    again = _went_back(third, "u1", "u2", "u3", "u4", "u5", "A")    # the message A once more, under row 6 again
    again.change(6, content="A, a newer copy")
    assert again.send(store, whole=True)["result"] == "applied"
    assert again.send(store, whole=True, rows=again.batch(whole=True)["rows"][:5], row_count=5)["result"] == "applied"
    # Dropped in its turn, it is filed beside its older copy: nothing in a tail is replaced by another write.
    assert [(row["message_uid"], row["content"]) for row in store.tail_rows(tail["tail_id"])] == [
        ("A", "A"), ("B", "B"), ("C", "C"), ("A", "A, a newer copy")]


def test_a_whole_session_batch_with_an_older_version_of_a_row_files_the_newer_one(store):
    """Under one host and epoch the copy holds version 2 of row 1, and a whole-session batch brings version 1 of
    it (the host's store went back to before the edit): the conversation holds version 1, the tail version 2."""
    host = _first_push(store, "u1")
    first = host.history()[0]
    host.change(1, content="u1, edited")
    assert host.send(store)["result"] == "applied"
    edited = host.history()[0]
    assert _held(store) == [edited] and store.tails() == []

    restored = _went_back(host, "u1")
    assert [entry["version"] for entry in restored.batch(whole=True)["rows"]] == [1]
    assert restored.send(store, whole=True)["result"] == "applied"
    assert _held(store) == [first]
    [tail] = store.tails()
    assert (tail["host"], tail["epoch"], tail["rows"]) == ("gpu-box", 7, 1)
    assert store.tail_rows(tail["tail_id"]) == [edited]

    assert restored.send(store, whole=True)["result"] == "applied"  # the same version again files nothing more
    assert _held(store) == [first] and store.tail_rows(tail["tail_id"]) == [edited]


def test_two_writes_of_a_row_under_one_version_are_both_kept(store):
    """A store put back to one backup twice gives its next write the same version each time. The conversation holds the
    last of them, the tail the others, each once however often it is sent."""
    host = _first_push(store, "u1")
    for text in ("first", "second", "third"):
        host = _went_back(host, "u1")
        host.change(1, content=text)
        assert host.rows[1]["version"] == 2
        for _ in range(2):
            assert host.send(store, whole=True)["result"] == "applied"
    assert _held(store) == host.history()
    [tail] = store.tails()
    assert [row["content"] for row in store.tail_rows(tail["tail_id"])] == ["first", "second"]
    host = _went_back(host, "u1")
    host.change(1, content="first")
    assert host.send(store, whole=True)["result"] == "applied"
    assert _went_back(host, "u1").send(store, whole=True)["result"] == "applied"
    assert [row["content"] for row in store.tail_rows(tail["tail_id"])] == ["first", "second", "third"]


def test_a_new_epoch_files_a_write_whose_version_was_given_twice(store):
    """The new host pulls at version 2. The old host's store goes back and gives version 2 to another write of the same
    message, which reaches the copy before the new history does: version 2 does not say which of the two the new host
    saw, and the one it does not hold is filed. A message both hold alike is not, whatever id each store gives it."""
    old = _first_push(store, "u1")
    old.write("u2", id=2)
    assert old.send(store)["result"] == "applied"
    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    new.change(101, id=101)
    restored = Host("gpu-box", 7)
    restored.write("u1")
    restored.head, restored.sent = old.head, old.sent
    restored.write("u2", "u2, the second write", id=2)
    assert restored.send(store, whole=True)["result"] == "applied"
    [tail] = store.tails()
    assert [row["content"] for row in store.tail_rows(tail["tail_id"])] == ["u2"]
    assert new.send(store, whole=True)["result"] == "applied" and _held(store) == new.history()
    assert [row["content"] for row in store.tail_rows(tail["tail_id"])] == ["u2", "u2, the second write"]


def test_a_new_epoch_files_a_twice_given_version_above_every_version_in_the_tail(store):
    """The restore files only row 2, at version 2, and gives version 3 to an edit of row 1. The new host pulled at
    version 4, before the restore, so it never saw that edit: it is filed, though no row in the tail has version 3."""
    old = _first_push(store, "A", "X", "B")
    old.change(3, content="B, edited")
    assert old.send(store)["result"] == "applied"
    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    restored = _went_back(old, "A", "Y")
    restored.change(1, content="A, edited after the restore")
    restored.write("B", "B, edited")
    assert restored.send(store, whole=True)["result"] == "applied"
    [tail] = store.tails()                                          # a batch that shows a restore files what it changes
    assert [row["message_uid"] for row in store.tail_rows(tail["tail_id"])] == ["A", "X"]
    assert new.send(store, whole=True)["result"] == "applied" and _held(store) == new.history()
    assert [row["content"] for row in store.tail_rows(tail["tail_id"])] == [
        "A", "A, edited after the restore", "X", "Y"]


def test_a_write_under_a_version_given_twice_is_filed_when_the_restore_left_no_tail(store):
    """The new host pulls at version 3. The old host's store goes back to version 2 and gives version 3 to an edit of
    another row. The new host never saw that edit, though its version says it did: it is filed when the new epoch
    takes over. The restored store's push gives a version a second time, so what it changes is filed when it
    arrives: the edit from before the restore among it. (Before, that push left no tail and the edit was dropped.)"""
    old = _first_push(store, "A", "B")
    old.change(1, content="A, edited")
    assert old.send(store)["result"] == "applied"
    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    assert new.base_version == 3
    restored = _went_back(old, "A", "B")
    restored.change(2, content="B, written after the restore")
    restored.change(1, content="A, edited again")
    assert [entry["version"] for entry in restored.batch(whole=True)["rows"]] == [4, 3]
    assert restored.send(store, whole=True)["result"] == "applied"
    assert new.send(store, whole=True)["result"] == "applied" and _held(store) == new.history()
    assert [(tail["host"], tail["epoch"], [row["content"] for row in store.tail_rows(tail["tail_id"])])
            for tail in store.tails()] == [
        ("gpu-box", 7, ["A, edited", "A, edited again", "B", "B, written after the restore"])]


def test_with_a_tail_a_twice_given_version_is_filed_and_the_new_host_s_own_edit_is_not(store):
    """The old host has a tail (a whole-session batch dropped a row). The new host pulls and edits a message before
    its first push: the copy's row is the one it pulled and wrote over, and it is not filed as a write it never saw.
    A write the old host gave a version twice for, after that pull, still is."""
    old = _first_push(store, "A", "B", "C")
    dropped = old.rows.pop(3)["row"]
    assert old.send(store, whole=True)["result"] == "applied"
    [tail] = store.tails()
    assert store.tail_rows(tail["tail_id"]) == [dropped]
    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    new.change(101, content="B, edited on ci-box")
    assert new.send(store, whole=True)["result"] == "applied" and _held(store) == new.history()
    assert store.tail_rows(tail["tail_id"]) == [dropped]

    third = Host("msa2-3", 9, first_row_id=200)
    third.adopt(store.export_session(SESSION))
    restored = Host("ci-box", 8, first_row_id=100)                  # ci-box put back to what it had pulled
    for uid in ("A", "B"):
        restored.write(uid)
    restored.base, restored.base_version, restored.head, restored.sent = new.base, new.base_version, new.head, new.sent
    restored.change(101, content="B, written after the restore")
    assert restored.rows[101]["version"] == new.rows[101]["version"]
    assert restored.send(store, whole=True)["result"] == "applied"
    third.change(201, content="B, edited on msa2-3")
    assert third.send(store, whole=True)["result"] == "applied" and _held(store) == third.history()
    filed = {tail["host"]: [row["content"] for row in store.tail_rows(tail["tail_id"])] for tail in store.tails()}
    assert filed == {"gpu-box": ["C"], "ci-box": ["B, edited on ci-box", "B, written after the restore"]}


def test_a_store_from_before_the_added_columns_is_opened_and_goes_on(tmp_path, clock):
    """An old store gets the columns when it is opened. Its rows carry no note of a version given twice, and are
    judged as before: by content when their host has a tail."""
    path = tmp_path / "old.db"
    store = CentralStore(path, KEYS, now_ms=lambda: clock[0])
    old = _first_push(store, "A", "B", "C")
    dropped = old.rows.pop(3)["row"]
    assert old.send(store, whole=True)["result"] == "applied"
    store.close()
    with sqlite3.connect(path) as conn:
        for table, column in (("copy_rows", "again"), ("copy_tails", "manifest"), ("copy_manifest_marks", "went_back")):
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    conn.close()
    store = CentralStore(path, KEYS, now_ms=lambda: clock[0])
    try:
        [tail] = store.tails()
        assert tail["manifest"] is None and store.tail_rows(tail["tail_id"]) == [dropped]
        new = Host("ci-box", 8, first_row_id=100)
        new.adopt(store.export_session(SESSION))
        new.change(101, content="B, edited on ci-box")
        assert new.send(store, whole=True)["result"] == "applied" and _held(store) == new.history()
        assert [row["content"] for row in store.tail_rows(tail["tail_id"])] == ["B", "C"]
        old.write("late")
        assert old.send(store, manifest=_made(1))["result"] == "tail"
        assert store.manifest(SESSION, 7)["manifest"] == _made(1)
    finally:
        store.close()


def test_a_tail_holds_every_late_message_that_one_row_id_named(store):
    """A stale host files row 3, goes back in time and files another message as row 3, then writes that one again:
    the tail has all three. A batch delivered a second time, after a newer one, changes nothing."""
    old = _first_push(store, "u1", "u2")
    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    assert new.send(store, whole=True)["result"] == "applied"
    before = (_held(store), store.position(SESSION))

    old.write("late-a")
    assert old.send(store)["result"] == "tail"
    restored = _went_back(old, "u1", "u2", "late-b")
    assert [entry["row_id"] for entry in restored.batch()["rows"]] == [3]
    assert restored.send(store)["result"] == "tail"
    [tail] = store.tails()
    assert [row["message_uid"] for row in store.tail_rows(tail["tail_id"])] == ["late-a", "late-b"]

    older = restored.batch()
    restored.change(3, content="late-b, edited")
    assert restored.send(store)["result"] == "tail"
    filed = ["late-a", "late-b", "late-b, edited"]
    assert [row["content"] for row in store.tail_rows(tail["tail_id"])] == filed
    assert store.push(older)["result"] == "tail"                    # the older batch again: no newer row is lost
    assert store.push(restored.batch())["result"] == "tail"         # and the newer one again: no row is added
    assert [row["content"] for row in store.tail_rows(tail["tail_id"])] == filed
    assert (_held(store), store.position(SESSION)) == before


# ---- the LCM summary tree

def _tree(whole, stores=(), nodes=(), lifecycle=None, files=()):
    """An ``lcm`` value: LCM message rows and nodes under the numbers of the computer that sends them."""
    return {"whole": whole, "messages": [{"store_id": n, "content": f"lcm message {n}"} for n in stores],
            "nodes": [{"node_id": n, "summary": f"node {n}"} for n in nodes],
            "lifecycle": lifecycle and {"current_frontier_store_id": lifecycle},
            "files": {name: {"content": name} for name in files}}


def _pulled(store):
    """The tree a pull gives, without the session's name that ``import_session_tree`` reads in it."""
    tree = store.export_session(SESSION)["lcm"]
    assert tree.pop("session_id") == SESSION
    return tree


def test_a_pulled_summary_tree_can_be_imported_as_it_is(tmp_path, store):
    """The rows and the node reach the other computer's lcm.db under new numbers (card t_14ebdae0)."""
    host = Host("gpu-box", 7)
    host.write("u1")
    tree = {"whole": True, "messages": [{"store_id": 5, "session_id": SESSION, "role": "user", "content": "raw", "timestamp": 1.0}],
            "nodes": [{"node_id": 4, "session_id": SESSION, "depth": 0, "summary": "short", "source_ids": "[5]",
                       "source_type": "messages", "created_at": 1.0}], "lifecycle": None, "files": {}}
    assert host.send(store, whole=True, lcm=tree)["result"] == "applied"
    database = tmp_path / "lcm.db"
    LCMEngine(config=LCMConfig(database_path=str(database)), hermes_home=str(tmp_path))      # makes the tables
    assert list(import_session_tree(database, tmp_path / "files", store.export_session(SESSION)["lcm"])) == [4]
    moved = export_session_tree(database, tmp_path / "files", SESSION)
    assert [row["content"] for row in moved["messages"]] == ["raw"] and [n["summary"] for n in moved["nodes"]] == ["short"]


def test_the_summary_tree_is_kept_with_its_numbers_and_returned_whole_on_a_pull(store):
    host = Host("gpu-box", 7)
    host.write("u1")
    first = _tree(True, stores=(5, 9), nodes=(4,), lifecycle=9, files=("a.json",))
    assert host.send(store, whole=True, lcm=first)["result"] == "applied"
    assert _pulled(store) == first

    host.write("u2")                                                # rows above the last sent are added
    assert host.send(store, lcm=_tree(False, stores=(12,), nodes=(7,), files=("b.json",)))["result"] == "applied"
    host.write("u3")                                                # a batch with no tree leaves it alone
    assert host.send(store)["result"] == "applied"
    assert _pulled(store) == _tree(True, stores=(5, 9, 12), nodes=(4, 7), lifecycle=9,
                                                         files=("a.json", "b.json"))

    host.write("u4")                                                # a whole tree replaces all of it
    replacement = _tree(True, stores=(20,), nodes=(8,), files=("c.json",))
    assert host.send(store, lcm=replacement)["result"] == "applied"
    copy = store.export_session(SESSION)
    assert _pulled(store) == replacement and copy["messages"] == host.history() and copy["system_prompt"] == "sys"
    assert set(copy) == {"session", "system_prompt", "messages", "position", "lcm"}

    host.write("u5")                                                # and a whole one without a row leaves none
    assert host.send(store, lcm=_tree(True))["result"] == "applied"
    assert "lcm" not in store.export_session(SESSION)
    host.write("u6")
    assert host.send(store, lcm=_tree(False, stores=(21,)))["result"] == "resend"


def test_rows_are_added_to_a_tree_of_the_same_epoch_only_and_a_tail_brings_none(store):
    """Another computer's store_id and node_id name other rows, so its first tree is whole."""
    old = _first_push(store, "u1")
    old.write("u2")
    held = _tree(True, stores=(5,), nodes=(4,), lifecycle=5)
    assert old.send(store, lcm=held)["result"] == "applied"

    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    assert new.send(store, whole=True)["result"] == "applied"      # no tree yet: epoch 7's is still the copy's
    assert _pulled(store) == held
    before = (store.export_session(SESSION), store.position(SESSION))

    new.write("u3")
    answer = new.send(store, lcm=_tree(False, stores=(6,), nodes=(5,)))
    assert answer["result"] == "resend" and "no summary tree of epoch 8" in answer["reason"]
    old.write("late")
    assert old.send(store, lcm=_tree(True, stores=(77,), nodes=(70,)))["result"] == "tail"
    assert (store.export_session(SESSION), store.position(SESSION)) == before

    moved = _tree(True, stores=(1, 2), nodes=(1,), lifecycle=2)
    assert new.send(store, whole=True, lcm=moved)["result"] == "applied"
    new.write("u4")
    assert new.send(store, lcm=_tree(False, stores=(3,)))["result"] == "applied"
    assert _pulled(store) == _tree(True, stores=(1, 2, 3), nodes=(1,), lifecycle=2)
    assert store.export_session(SESSION)["messages"] == new.history()


# ---- the hash chain

def test_a_dropped_batch_is_named_by_the_chain_and_asked_for_again(store):
    host = _first_push(store, "u1")
    at_first = store.position(SESSION)
    host.write("u2")
    dropped = host.batch()                                          # never reaches the receiver
    host.head, host.sent = wire.batch_hash(dropped), dropped["through_version"]
    host.write("u3")
    answer = host.send(store)
    assert answer["result"] == "gap" and answer["position"] == at_first
    assert _held(store) == host.history()[:1]

    host.head, host.sent = answer["position"]["head"], answer["position"]["version"]
    assert [entry["row"]["message_uid"] for entry in host.batch()["rows"]] == ["u2", "u3"]
    assert host.send(store)["result"] == "applied"
    assert _held(store) == host.history()


def test_two_batches_after_the_same_one_give_one_applied_and_one_tail(store):
    host = _first_push(store, "u1")
    fork_point = host.head
    host.write("u2")
    first = host.batch()
    assert store.push(first)["result"] == "applied"
    before = (_held(store), store.position(SESSION))

    second = dict(first, rows=[dict(first["rows"][0], row=dict(first["rows"][0]["row"], content="the other u2"))])
    assert second["prev_hash"] == first["prev_hash"] == fork_point
    answer = store.push(second)
    assert answer["result"] == "tail" and "a second batch after " + fork_point in answer["reason"]
    assert (_held(store), store.position(SESSION)) == before
    [tail] = store.tails()
    assert [row["content"] for row in store.tail_rows(tail["tail_id"])] == ["the other u2"]

    assert store.push(first) == {"v": 1, "result": "repeat", "reason": "", "position": before[1]}
    assert (_held(store), store.position(SESSION)) == before and len(store.tails()) == 1


# ---- the grant

def test_a_grant_signed_with_the_wrong_key_is_refused_and_nothing_is_written(store):
    host = Host("gpu-box", 7)
    host.write("u1")
    good = host.batch(whole=True)
    forged = dict(good, grant=wire.sign_grant(
        {name: value for name, value in good["grant"].items() if name not in ("v", "alg", "key_id", "signature")},
        "test-1", KEYS["test-2"]))
    unknown_key = dict(good, grant=dict(good["grant"], key_id="test-9"))
    for another_session in (dict(good, session_id=SESSION + "x"), dict(good, epoch=8), dict(good, host="ci-box")):
        assert store.push(another_session)["reason"] == (
            "grant: must be the grant for this batch's session_id, host and epoch")
    assert store.push(forged) == {"v": 1, "result": "refused", "reason": "signature: does not match",
                                  "position": None}
    assert store.push(unknown_key)["reason"] == "key_id: no such key"
    assert store.push({"v": 1})["result"] == "refused"
    assert store.position(SESSION) is None and store.tails() == []
    assert store.push(good)["result"] == "applied"


# ---- one writer, and a kill

_OPEN = "import sys; from pathlib import Path; from fabric.receiver import CentralStore; CentralStore(Path(sys.argv[1]), {})"


def _child(script, *args):
    return subprocess.run([sys.executable, "-c", script, *map(str, args)], cwd=REPO, capture_output=True, text=True,
                          timeout=30, check=False)


def test_a_second_writer_is_refused_at_start(tmp_path, store):
    path = tmp_path / "central.db"
    with pytest.raises(StoreLocked):
        CentralStore(path, KEYS)
    refused = _child(_OPEN, path)
    assert refused.returncode != 0 and "StoreLocked" in refused.stderr
    store.close()
    assert _child(_OPEN, path).returncode == 0


def test_a_sqlite_with_the_wal_reset_bug_is_refused_before_a_file_is_opened(tmp_path, keys_file, monkeypatch, capsys):
    """The central store is a WAL database, and SQLite 3.7.0 to 3.51.2 can corrupt one: the receiver does not start on
    such a build, and says which one it runs on."""
    path = tmp_path / "new" / "central.db"
    path.parent.mkdir()
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 46, 1))
    monkeypatch.setattr(sqlite3, "sqlite_version", "3.46.1")
    with pytest.raises(WalUnsupportedError, match="SQLite 3.46.1 "):
        CentralStore(path, KEYS)
    assert main(["serve", "--store", str(path), "--keys", keys_file, "--listen", "0"]) == 1
    [line] = capsys.readouterr().err.splitlines()
    assert line.startswith("serve: SQLite 3.46.1 ")
    assert list(path.parent.iterdir()) == []
    monkeypatch.undo()
    CentralStore(path, KEYS).close()


_DIE_BETWEEN_ROWS = """
import json, os, signal, sys
from pathlib import Path
from fabric.receiver import CentralStore

class Dying(CentralStore):
    written = 0
    def _put_row(self, *args):
        super()._put_row(*args)
        Dying.written += 1
        if Dying.written == 2:
            os.kill(os.getpid(), signal.SIGKILL)

keys = {key_id: text.encode() for key_id, text in json.loads(sys.argv[2]).items()}
Dying(Path(sys.argv[1]), keys).push(json.loads(Path(sys.argv[3]).read_text()))
"""


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("already_held", [True, False], ids=["a session already held", "a new session"])
def test_a_receiver_killed_between_rows_leaves_no_half_session(tmp_path, already_held):
    path, host = tmp_path / "central.db", Host("gpu-box", 7)
    before = (None, None)
    if already_held:
        opened = CentralStore(path, KEYS)
        host = _first_push(opened, "u1", "u2")
        before = (opened.export_session(SESSION), opened.position(SESSION))
        opened.close()
    for uid in ("u3", "u4", "u5"):
        host.write(uid)
    host.title = "a title only the killed batch carries"
    batch = host.batch(whole=not already_held)
    assert len(batch["rows"]) == 3
    (tmp_path / "batch.json").write_text(json.dumps(batch), encoding="utf-8")

    killed = _child(_DIE_BETWEEN_ROWS, path, json.dumps(VECTORS["keys"]), tmp_path / "batch.json")
    assert killed.returncode == -signal.SIGKILL, killed.stderr

    opened = CentralStore(path, KEYS)                               # the dead writer's lock went with it
    try:
        assert (opened.export_session(SESSION), opened.position(SESSION)) == before
        assert opened.tails() == []
        assert opened.push(batch)["result"] == "applied"
        assert opened.export_session(SESSION)["messages"] == host.history()
    finally:
        opened.close()


# ---- tails have an end

def test_a_tail_older_than_thirty_days_is_purged_unless_it_is_kept(store, clock):
    sessions = [f"{SESSION}-{name}" for name in ("old", "kept", "refiled", "young")]
    stale = {}
    for session in sessions:
        Host("ci-box", 8, session=session).send(store, whole=True)
        stale[session] = Host("gpu-box", 7, session=session)

    def file_tail(session):
        stale[session].write(f"late-{clock[0]}")
        assert stale[session].send(store, whole=True)["result"] == "tail"

    for session in sessions[:3]:
        file_tail(session)
    old, kept, refiled = (tail["tail_id"] for tail in store.tails())
    assert store.keep_tail(kept) is True and store.keep_tail(999) is False
    clock[0] = T0 + 25 * DAY_MS
    file_tail(sessions[2])                                          # more late rows reach an old tail
    file_tail(sessions[3])
    clock[0] = T0 + 31 * DAY_MS

    listed = {tail["tail_id"]: tail for tail in store.tails()}
    assert [(tail["age_ms"] // DAY_MS, tail["kept"]) for tail in listed.values()] == [
        (31, False), (31, True), (6, False), (6, False)]
    assert store.purge_tails(30 * DAY_MS) == 1
    assert [tail["tail_id"] for tail in store.tails()] == [kept, refiled, max(listed)]
    assert store.tail_rows(old) == [] and len(store.tail_rows(kept)) == 1 and len(store.tail_rows(refiled)) == 2
    assert all(store.position(session)["epoch"] == 8 for session in sessions)
    assert store.purge_tails(30 * DAY_MS) == 0

    clock[0] = T0 + 400 * DAY_MS
    for under_a_day in (DAY_MS - 1, 0, -DAY_MS, True, 30.0 * DAY_MS, "30d", None):
        with pytest.raises(ValueError, match="at least 86400000"):
            store.purge_tails(under_a_day)
    assert len(store.tails()) == 3
    assert store.purge_tails(DAY_MS) == 2
    assert [tail["tail_id"] for tail in store.tails()] == [kept]    # a kept tail is never deleted


# ---- the carry manifest

def test_the_last_carry_manifest_of_each_epoch_is_returned(store):
    def manifest(at):
        return dict(MANIFEST, at_ms=MANIFEST["at_ms"] + at)

    old = _first_push(store, "u1")
    old.write("u2")
    assert old.send(store, manifest=manifest(1))["result"] == "applied"
    assert store.manifest(SESSION) == {"session_id": SESSION, "epoch": 7, "host": "gpu-box", "manifest": manifest(1)}

    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    assert new.send(store, whole=True, manifest=manifest(2))["result"] == "applied"
    old.write("late")
    assert old.send(store, manifest=manifest(3))["result"] == "tail"
    # The move note is written from what the computer that held the session carried off: epoch 7's, latest.
    assert store.manifest(SESSION, 7)["manifest"] == manifest(3) and store.manifest(SESSION, 7)["host"] == "gpu-box"
    assert store.manifest(SESSION) == {"session_id": SESSION, "epoch": 8, "host": "ci-box", "manifest": manifest(2)}
    assert store.manifest(SESSION, 9) is None and store.manifest("no-such-session") is None


def test_an_early_batch_delivered_again_does_not_bring_back_its_older_manifest(store):
    """Epoch 7's host pushes late twice, each batch with the manifest of its time, and the first of the two
    arrives once more: epoch 7's manifest is still the second's. Which came later is read from the batches'
    ``through_version``, the host's own write counter, not from a clock."""
    def manifest(at):
        return dict(MANIFEST, at_ms=MANIFEST["at_ms"] + at)

    old = _first_push(store, "u1")
    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    assert new.send(store, whole=True)["result"] == "applied"

    old.write("late-1")
    early = old.batch(manifest=manifest(1))
    assert store.push(early)["result"] == "tail"
    old.write("late-2")
    assert old.send(store, manifest=manifest(2))["result"] == "tail"
    assert store.manifest(SESSION, 7)["manifest"] == manifest(2)

    assert store.push(early)["result"] == "tail"
    assert store.manifest(SESSION, 7)["manifest"] == manifest(2)
    old.write("late-3")                                             # a later batch still replaces it
    assert old.send(store, manifest=manifest(0))["result"] == "tail"
    assert store.manifest(SESSION, 7)["manifest"] == manifest(0)
    assert store.manifest(SESSION)["epoch"] == 8


def test_of_two_manifests_made_in_one_millisecond_the_later_batch_keeps_its_own(store):
    """The times say nothing here, the write counter does: the first batch, delivered again, changes nothing."""
    first, second = dict(MANIFEST, files=[]), dict(MANIFEST, trees=[], files=[])
    assert first != second
    old = _first_push(store, "u1")
    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    assert new.send(store, whole=True)["result"] == "applied"
    old.write("late-1")
    early = old.batch(manifest=first)
    assert store.push(early)["result"] == "tail"
    old.write("late-2")
    assert old.send(store, manifest=second)["result"] == "tail"
    assert store.push(early)["result"] == "tail"
    assert store.manifest(SESSION, 7)["manifest"] == second


def test_a_restored_old_host_brings_its_newer_manifest(store):
    """Epoch 7's host pushes late, is put back from a backup and pushes again: its write counter is lower than
    before, and what it carried off is what the manifest it made last says. The batch from before the restore,
    delivered again, still changes nothing."""
    def manifest(at):
        return dict(MANIFEST, at_ms=MANIFEST["at_ms"] + at)

    old = _first_push(store, "u1")
    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    assert new.send(store, whole=True)["result"] == "applied"
    for uid in ("late-1", "late-2", "late-3"):
        old.write(uid)
    early = dict(old.batch(manifest=manifest(1)), through_version=3, rows=old.batch()["rows"][:2])
    assert store.push(early)["result"] == "tail"
    last = old.batch(manifest=manifest(2))
    assert store.push(last)["result"] == "tail"

    restored = _went_back(old, "u1", "late-after-the-restore")
    assert restored.writes < old.writes
    assert restored.send(store, manifest=manifest(3))["result"] == "tail"
    assert store.manifest(SESSION, 7)["manifest"] == manifest(3)
    for before_the_restore in (early, last):
        assert store.push(before_the_restore)["result"] == "tail"
        assert store.manifest(SESSION, 7)["manifest"] == manifest(3)


def _retired_epoch(store, *first):
    """gpu-box pushes under epoch 7, one batch for each manifest in *first*, and ci-box takes the session over."""
    old = Host("gpu-box", 7)
    batches = []
    for number, manifest in enumerate(first or (MANIFEST,)):
        old.write(f"u{number}")
        batches.append(old.batch(whole=not number, manifest=manifest))
        assert old.send(store, whole=not number, manifest=manifest)["result"] == "applied"
    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    assert new.send(store, whole=True)["result"] == "applied"
    return old, batches


def _made(at, *files):
    """A manifest made *at* ms after ``MANIFEST``; *files* tells apart two made in one millisecond."""
    return dict(MANIFEST, at_ms=MANIFEST["at_ms"] + at, files=[
        {"path": name, "size": 1, "sha256": "0" * 64} for name in files])


def test_a_rival_host_does_not_replace_the_manifest_of_the_host_that_held_the_epoch(store):
    """Another host pushes late under the epoch gpu-box held, once with a lower write counter and a newer manifest and
    once with both higher: its rows are filed under its own name, and epoch 7's manifest is still gpu-box's."""
    old, _ = _retired_epoch(store)
    old.write("late")
    assert old.send(store, manifest=_made(1))["result"] == "tail"
    rival = Host("rival-box", 7, first_row_id=200)
    for number in range(5):
        rival.write(f"rival-{number}")
        assert rival.send(store, whole=True, manifest=_made(2 + number))["result"] == "tail"
        assert store.manifest(SESSION, 7) == {"session_id": SESSION, "epoch": 7, "host": "gpu-box",
                                              "manifest": _made(1)}
    assert {(tail["host"], tail["rows"]) for tail in store.tails()} == {("gpu-box", 1), ("rival-box", 5)}


def test_a_restored_host_s_later_manifest_of_the_same_millisecond_replaces_its_earlier_one(store):
    """After the restore the write counter starts again below where it was: the second manifest made after it is
    ordered against the first one made after it, not against the counter from before the restore."""
    old, _ = _retired_epoch(store)
    for uid in ("late-1", "late-2", "late-3"):
        old.write(uid)
    before = old.batch(manifest=_made(0, "before"))
    assert store.push(before)["result"] == "tail"
    restored = _went_back(old, "u0", "after-1")
    first = restored.batch(manifest=_made(1, "first"))
    assert store.push(first)["result"] == "tail"
    restored.write("after-2")
    assert restored.writes < old.writes
    assert restored.send(store, manifest=_made(1, "second"))["result"] == "tail"
    assert store.manifest(SESSION, 7)["manifest"] == _made(1, "second")
    for again in (before, first):
        assert store.push(again)["result"] == "tail"
        assert store.manifest(SESSION, 7)["manifest"] == _made(1, "second")


@pytest.mark.parametrize("applied", [False, True], ids=["pushed late", "applied while the epoch was current"])
def test_a_batch_delivered_again_after_the_host_s_clock_went_back_changes_no_manifest(store, applied):
    """The later batch has the higher write counter and the earlier time. The first, delivered again, has the later
    time of the two, and it is still the older manifest."""
    if applied:
        old, [first, _] = _retired_epoch(store, _made(1000), _made(0))
    else:
        old, _ = _retired_epoch(store)
        old.write("late-1")
        first = old.batch(manifest=_made(1000))
        assert store.push(first)["result"] == "tail"
        old.write("late-2")
        assert old.send(store, manifest=_made(0))["result"] == "tail"
    assert store.manifest(SESSION, 7)["manifest"] == _made(0)
    assert store.push(first)["result"] == "tail"
    assert store.manifest(SESSION, 7)["manifest"] == _made(0)


def test_a_store_written_before_the_manifest_marks_keeps_the_order_of_its_manifests(store):
    """A store from before the marks has the manifest held and its version: they are the marks to start from."""
    old, _ = _retired_epoch(store)
    old.write("late-1")
    old.write("late-2")
    last = old.batch(manifest=_made(1))
    assert store.push(last)["result"] == "tail"
    store._conn.execute("DELETE FROM copy_manifest_marks")
    restored = _went_back(old, "u0", "after")
    assert restored.writes < old.writes
    assert restored.send(store, manifest=_made(2))["result"] == "tail"
    assert store.push(last)["result"] == "tail"
    assert store.manifest(SESSION, 7)["manifest"] == _made(2)


@pytest.mark.parametrize("before, lost, backup, after", [(2, 1, 0, 1), (1, 2, 0, 2), (1, 3, 2, 1)], ids=[
    "its counter was seen to go back", "it gave a row id to a second message",
    "known only when the batch from before the restore arrives"])
def test_a_batch_from_before_a_restore_that_arrives_first_after_it_does_not_bring_back_its_manifest(
        store, before, lost, backup, after):
    """Epoch 7's host pushes late, writes more (that batch is delayed), is put back from a backup and pushes again.
    Then the delayed batch arrives, for the first time, with the highest version seen: its rows are filed and the
    manifest is still the one made after the restore."""
    old, _ = _retired_epoch(store)
    late = [f"late-{number}" for number in range(1, before + lost + 1)]
    for uid in late[:before]:
        old.write(uid)
    early = old.batch(manifest=_made(1))
    assert store.push(early)["result"] == "tail"
    for uid in late[before:]:
        old.write(uid)
    delayed = old.batch(manifest=_made(2))
    restored = _went_back(old, "u0", *late[:backup])
    for number in range(after):
        restored.write(f"after-{number}")
    assert restored.send(store, manifest=_made(3))["result"] == "tail"
    assert store.manifest(SESSION, 7)["manifest"] == _made(3)

    assert delayed["through_version"] > restored.writes
    for batch in (delayed, early, delayed):
        assert store.push(batch)["result"] == "tail"
        assert store.manifest(SESSION, 7)["manifest"] == _made(3)
    [tail] = store.tails()
    assert {row["message_uid"] for row in store.tail_rows(tail["tail_id"])} == {
        *late, *(f"after-{number}" for number in range(after))}
    restored.write("after-that")                                    # a later one of the restored host still replaces it
    assert restored.send(store, manifest=_made(4))["result"] == "tail"
    assert store.manifest(SESSION, 7)["manifest"] == _made(4)


@pytest.mark.parametrize("first, backup, rewritten", [(1, 0, 1), (5, 2, 0)], ids=[
    "it gave a version a second time", "it pushed its whole session below the version it had reached"])
def test_a_restore_seen_while_the_host_holds_the_epoch_is_known_when_a_batch_from_before_it_arrives(
        store, first, backup, rewritten):
    """Epoch 7's host writes one more row (that batch is delayed), is put back from a backup and pushes its whole
    session while it still holds the epoch. After epoch 8 takes over the delayed batch arrives, with the highest
    version seen and a row id no tail holds: the manifest is still the one made after the restore."""
    old = _first_push(store, *(f"u{number}" for number in range(first)))
    old.write("delayed")
    delayed = old.batch(manifest=_made(2))
    restored = _went_back(old, *(f"u{number}" for number in range(backup)))
    for number in range(rewritten):
        restored.write(f"u{number}", "written after the restore")
    assert restored.send(store, whole=True, manifest=_made(3))["result"] == "applied"
    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    assert new.send(store, whole=True)["result"] == "applied"

    assert delayed["through_version"] > max(first, restored.writes)
    assert store.push(delayed)["result"] == "tail"
    assert store.manifest(SESSION, 7)["manifest"] == _made(3)
    assert "delayed" in {row["message_uid"] for tail in store.tails() for row in store.tail_rows(tail["tail_id"])}


def test_a_restore_that_shows_only_in_a_row_id_given_to_another_message_is_known_and_drops_no_edit(store):
    """Epoch 7's host is put back from a backup, and writes until every version it gives is above the highest the
    copy reached. Its whole session gives no version a second time, but row 2 now names another message: its store
    went back. The edit of row 1 from before the restore is filed, and a batch from before the restore that arrives
    after epoch 8 took over, with the highest version seen, does not bring the older manifest back."""
    old = Host("gpu-box", 7)
    edited = old.write("U")
    old.write("A")
    old.change(edited, content="edited before the restore")
    assert old.send(store, whole=True)["result"] == "applied"
    for number in range(3):
        old.write(f"delayed-{number}")
    delayed = old.batch(manifest=_made(2))
    restored = _went_back(old, "U")
    restored.writes = old.sent                      # the versions have caught up with the copy's
    restored.write("B")
    restored.change(edited, content="edited after the restore")
    assert min(entry["version"] for entry in restored.rows.values()) > old.sent
    assert restored.send(store, whole=True, manifest=_made(3))["result"] == "applied"

    [tail] = store.tails()
    assert sorted((row["message_uid"], row["content"]) for row in store.tail_rows(tail["tail_id"])) == [
        ("A", "A"), ("U", "edited before the restore")]
    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    assert new.send(store, whole=True)["result"] == "applied"
    assert delayed["through_version"] > restored.writes
    assert store.push(delayed)["result"] == "tail"
    assert store.manifest(SESSION, 7)["manifest"] == _made(3)


def test_a_restore_that_shows_only_in_a_row_id_the_host_s_tail_holds_is_known_and_drops_no_edit(store):
    """Epoch 7's host deletes row 2 (X goes to its tail) and edits row 1, then is put back from before X and writes
    until its versions are above the copy's. Its whole session gives row 2 to another message, and the copy no
    longer holds row 2: only the tail shows that its store went back. The edit of row 1 from before the restore is
    filed, not written over."""
    old = Host("gpu-box", 7)
    edited = old.write("A")
    deleted = old.write("X")
    assert old.send(store, whole=True)["result"] == "applied"
    old.rows.pop(deleted)
    old.change(edited, content="edited before the restore")
    assert old.send(store, whole=True)["result"] == "applied"
    restored = _went_back(old, "A")
    restored.writes = old.sent                      # the versions have caught up with the copy's
    assert restored.write("Y") == deleted
    restored.change(edited, content="edited after the restore")
    assert min(entry["version"] for entry in restored.rows.values()) > old.sent
    assert restored.send(store, whole=True)["result"] == "applied"

    assert [(row["message_uid"], row["content"]) for row in _held(store)] == [
        ("A", "edited after the restore"), ("Y", "Y")]
    [tail] = store.tails()
    assert sorted((row["message_uid"], row["content"]) for row in store.tail_rows(tail["tail_id"])) == [
        ("A", "edited before the restore"), ("X", "X")]


def test_a_manifest_for_an_epoch_the_copy_never_held_is_filed_with_its_tail_not_as_the_epoch_s(store):
    """No batch of epoch 7 was applied here, so the store does not know which computer held it. The first to push
    late under it may be a rival: neither its manifest nor the next host's becomes epoch 7's. Each is with its tail."""
    first = _first_push(store, "u1", epoch=6)
    new = Host("ci-box", 8, first_row_id=100)
    new.adopt(store.export_session(SESSION))
    assert new.send(store, whole=True)["result"] == "applied"
    for name, made in (("rival-box", 5), ("msa2-3", 1), ("msa2-3", 2), ("msa2-3", 1)):
        late = Host(name, 7, first_row_id=200)
        late.write(f"late-on-{name}")
        assert late.send(store, whole=True, manifest=_made(made))["result"] == "tail"
        assert store.manifest(SESSION, 7) is None
    assert {(tail["host"], tail["epoch"]): (tail["rows"], tail["manifest"]) for tail in store.tails()} == {
        ("rival-box", 7): (1, _made(5)), ("msa2-3", 7): (1, _made(2))}
    assert store.manifest(SESSION)["host"] == "ci-box" and store.manifest(SESSION, 6)["host"] == first.name

    rival = Host("rival-box", 8, first_row_id=300)                  # a rival under the current epoch: the same
    rival.write("rival-under-8")
    assert rival.send(store, whole=True, manifest=_made(6))["result"] == "tail"
    assert store.manifest(SESSION, 8)["host"] == "ci-box"
    assert [tail["manifest"] for tail in store.tails() if tail["epoch"] == 8] == [_made(6)]


# ---- the door and the commands

@pytest.fixture
def url(store, clock, monkeypatch):
    monkeypatch.setattr(service, "_now_ms", lambda: clock[0])      # a caller's clock is the store's
    server = listen(store, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()
    thread.join(timeout=10)


@pytest.fixture
def keys_file(tmp_path):
    path = tmp_path / "keys.json"
    path.write_text(json.dumps({key_id: key.hex() for key_id, key in KEYS.items()}), encoding="utf-8")
    return str(path)


def _ask(url, name, args, key_id="test-1"):
    return call(url, name, args, key_id, KEYS[key_id])


def test_the_door_takes_a_push_and_answers_for_the_store(store, url):
    host = Host("gpu-box", 7)
    host.write("u1")
    answer = _ask(url, "push", host.batch(whole=True))
    assert wire.validate("push_answer", answer) == [] and answer["result"] == "applied"
    assert _ask(url, "position", {"session_id": SESSION}) == answer["position"] == store.position(SESSION)
    assert _ask(url, "session", {"session_id": SESSION}, "test-2")["messages"] == host.history()
    assert _ask(url, "manifest", {"session_id": SESSION})["manifest"] == MANIFEST
    host.head, host.sent = answer["position"]["head"], answer["position"]["version"]
    host.write("u2")
    tree = _tree(True, stores=(5,), nodes=(4,), files=("a.json",))
    assert _ask(url, "push", host.batch(lcm=tree))["result"] == "applied"
    assert _ask(url, "session", {"session_id": SESSION})["lcm"] == {"session_id": SESSION, **tree}
    assert _ask(url, "position", {"session_id": "no-such-session"}) is None
    assert _ask(url, "push", {"v": 1})["result"] == "refused"
    for name, args, status in (("position", {}, 400), ("drop-everything", {}, 404),
                               ("purge", {"older_than_ms": DAY_MS - 1}, 400), ("purge", {"older_than_ms": -1}, 400)):
        with pytest.raises(urllib.error.HTTPError) as refused:
            _ask(url, name, args)
        assert refused.value.code == status


def _post(url, name, args, credential=None):
    """A call of the door made by hand; (the status, the answer)."""
    headers = {wire.CALL_HEADER: credential} if credential is not None else {}
    request = urllib.request.Request(f"{url}/{name}", data=json.dumps(args).encode("ascii"), headers=headers,
                                     method="POST")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def test_every_call_of_the_door_needs_a_credential_and_one_without_it_touches_nothing(store, url, clock):
    """A computer that can reach the port and holds no fleet key reads no conversation, lists no tail and deletes
    none: each call is answered 401 with the reason alone, and the store is as it was."""
    Host("ci-box", 8).send(store, whole=True)
    stale = Host("gpu-box", 7)
    stale.write("late")
    assert stale.send(store, whole=True)["result"] == "tail"
    other = Host("gpu-box", 7, session=SESSION + "-unsent")
    other.write("u1")
    clock[0] = T0 + 45 * DAY_MS
    before = (store.tails(), store.export_session(SESSION), store.position(SESSION))
    calls = {"push": other.batch(whole=True), "position": {"session_id": SESSION}, "session": {"session_id": SESSION},
             "manifest": {"session_id": SESSION}, "tails": {}, "tail": {"tail_id": 1}, "tail_tree": {"tail_id": 1},
             "keep": {"tail_id": 1},
             "purge": {"older_than_ms": 30 * DAY_MS}}
    assert set(calls) == set(service.CALLS)
    malformed = "credential: must be '<key_id> <at_ms> <body_bytes> <body_sha256> <mac>'"
    for name, args in calls.items():
        body = json.dumps(args).encode("ascii")
        signed = wire.sign_call(name, body, clock[0], "test-1", KEYS["test-1"])
        assert _post(url, name, args) == (401, {"error": malformed}), name
        assert _post(url, name, args, "") == (401, {"error": malformed}), name
        for why, credential in (
                ("key_id: no such key", signed.replace("test-1", "test-9")),
                ("signature: does not match", wire.sign_call(name, body, clock[0], "test-1", KEYS["test-2"])),
                ("signature: does not match", wire.sign_call(name + "s", body, clock[0], "test-1", KEYS["test-1"])),
                ("body_bytes: is not the length of this body",
                 wire.sign_call(name, body + b" ", clock[0], "test-1", KEYS["test-1"])),
                ("body_sha256: is not the digest of this body",
                 wire.sign_call(name, body[:-1] + b" ", clock[0], "test-1", KEYS["test-1"])),
                ("at_ms: must be within 60000 ms of the clock here",
                 wire.sign_call(name, body, clock[0] - 60_001, "test-1", KEYS["test-1"])),
                ("at_ms: must be within 60000 ms of the clock here",
                 wire.sign_call(name, body, clock[0] + 60_001, "test-1", KEYS["test-1"]))):
            assert _post(url, name, args, credential) == (401, {"error": why}), (name, why)
    assert (store.tails(), store.export_session(SESSION), store.position(SESSION)) == before
    assert store.position(other.session) is None                    # the push, the keep and the purge did nothing

    for name, args in calls.items():                                # the same calls, signed a minute ago, are let in
        body = json.dumps(args).encode("ascii")
        assert _post(url, name, args, wire.sign_call(name, body, clock[0] - 60_000, "test-1", KEYS["test-1"]))[0] == 200
    assert store.position(other.session)["row_count"] == 1 and store.tails()[0]["kept"] is True


@pytest.mark.parametrize("length, status", [
    (None, 400), ("-1", 400), ("", 400), ("12 bytes", 400), (str(service.MAX_BODY_BYTES + 1), 413),
    ("9" * 5000, 413)],
    ids=["no length", "a negative length", "an empty length", "not a number", "over the limit", "5000 digits"])
def test_the_door_refuses_a_body_of_no_stated_or_too_great_a_length_before_reading_it(store, url, length, status):
    """No byte of a body is sent here: an answer at all means the door did not wait to read one."""
    address, port = url.removeprefix("http://").split(":")
    door = HTTPConnection(address, int(port), timeout=30)
    try:
        door.putrequest("POST", "/push")
        if length is not None:
            door.putheader("Content-Length", length)
        door.endheaders()
        response = door.getresponse()
        assert response.status == status and "Content-Length" in json.loads(response.read())["error"]
    finally:
        door.close()
    assert store.position(SESSION) is None
    host = Host("gpu-box", 7)                                       # a body of exactly the stated length is let in
    host.write("u1")
    assert _ask(url, "push", host.batch(whole=True))["result"] == "applied"


def _door(url):
    """A connection to the door that sends only what the test writes to it."""
    address, port = url.removeprefix("http://").split(":")
    return socket.create_connection((address, int(port)), timeout=30)


def _rest(door, within_s):
    """Everything the door still sends on *door* until it closes it, which it must within *within_s*."""
    door.settimeout(within_s)
    received = b""
    while True:
        part = door.recv(65536)
        if not part:
            return received
        received += part


def test_a_caller_that_sends_nothing_is_cut_off_while_a_signed_call_beside_it_is_answered(store, url, clock):
    """A computer with no key states a length, or half a header, and sends no more. It holds neither the door nor
    the store: a signed call made meanwhile is answered at once, and the silent one is dropped within seconds. A
    caller whose header verified and whose body does not come holds nothing either."""
    body = json.dumps({"session_id": SESSION}).encode("ascii")
    signed = wire.sign_call("position", body, clock[0], "test-1", KEYS["test-1"])
    silent = {"half a header": b"POST /push HTTP/1.1\r\nContent-Length: 1",
              "a length and no credential": b"POST /push HTTP/1.1\r\nContent-Length: 1000\r\n\r\n",
              "a signed header and no body": (f"POST /position HTTP/1.1\r\nContent-Length: {len(body)}\r\n"
                                              f"{wire.CALL_HEADER}: {signed}\r\n\r\n").encode("ascii")}
    doors = {why: _door(url) for why in silent}
    try:
        started = time.monotonic()
        for why, sent in silent.items():
            doors[why].sendall(sent)
        assert call(url, "position", {"session_id": SESSION}, "test-1", KEYS["test-1"], timeout_s=2) is None
        assert _rest(doors["half a header"], 5) == b""
        assert _rest(doors["a length and no credential"], 5).startswith(b"HTTP/1.0 401 ")
        assert time.monotonic() - started < 5
        doors["a signed header and no body"].sendall(body)          # it was let in: its body is still waited for
        assert _rest(doors["a signed header and no body"], 5).endswith(b"\r\n\r\nnull")
    finally:
        for door in doors.values():
            door.close()


@pytest.mark.parametrize("credential", [None, "test-9", "another key", "a smaller body"])
def test_a_gigabyte_from_a_caller_without_a_key_is_refused_unread(store, url, clock, credential):
    """The door knows the caller from the header alone. No byte of the body is sent here, so an answer at all
    means the door did not wait for one, and it reads none: a credential made for a small body, sent again in
    front of a gigabyte, does not let the gigabyte in."""
    gigabyte, small = 1024 ** 3, b"{}"
    if credential == "test-9":
        credential = wire.sign_call("push", small, clock[0], "test-9", KEYS["test-1"]).replace(" 2 ", f" {gigabyte} ")
    elif credential == "another key":
        credential = wire.sign_call("push", small, clock[0], "test-1", KEYS["test-2"]).replace(" 2 ", f" {gigabyte} ")
    elif credential:
        credential = wire.sign_call("push", small, clock[0], "test-1", KEYS["test-1"])
    door = _door(url)
    try:
        header = f"{wire.CALL_HEADER}: {credential}\r\n" if credential else ""
        door.sendall(f"POST /push HTTP/1.1\r\nContent-Length: {gigabyte}\r\n{header}\r\n".encode("ascii"))
        assert _rest(door, 5).startswith(b"HTTP/1.0 401 ")
    finally:
        door.close()
    assert store.position(SESSION) is None


def test_calls_that_arrive_together_reach_the_store_one_at_a_time(store, url, monkeypatch):
    """The store's one connection has one user at a time, however many callers the door is reading from."""
    alone, together, arrived = threading.Lock(), threading.Event(), threading.Barrier(4)

    def slow(store, args):
        if not alone.acquire(blocking=False):
            together.set()
            return
        try:
            together.wait(timeout=0.05)                             # room for another caller to come in beside it
        finally:
            alone.release()

    monkeypatch.setitem(service.CALLS, "position", slow)

    def ask():
        arrived.wait(timeout=10)
        _ask(url, "position", {})

    callers = [threading.Thread(target=ask) for _ in range(4)]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join(timeout=30)
    assert not together.is_set()


def test_a_body_over_the_limit_is_refused_in_words_the_caller_reads(store, url, monkeypatch):
    """The door's own client does not send such a body, and one sent anyway is answered 413, not a broken
    connection: the door takes what the caller is still sending, for a few seconds, and throws it away."""
    monkeypatch.setattr(service, "MAX_BODY_BYTES", 64 * 1024)
    host = Host("gpu-box", 7)
    host.write("u1", "x" * 8 * 1024 ** 2)
    with pytest.raises(OSError, match="at most 65536 bytes"):
        _ask(url, "push", host.batch(whole=True))
    status, answer = _post(url, "push", host.batch(whole=True))
    assert status == 413 and "at most 65536 bytes" in answer["error"]
    assert store.position(SESSION) is None


def test_the_door_listens_beyond_loopback_only_with_a_key(tmp_path, store, keys_file, capsys):
    keyless = CentralStore(tmp_path / "keyless.db", {})
    try:
        for host in ("0.0.0.0", "192.0.2.7", "nas-fleet", ""):
            with pytest.raises(ValueError, match="is not loopback"):
                listen(keyless, host, 0)
        for host in ("127.0.0.1", "localhost"):
            listen(keyless, host, 0).server_close()                 # loopback: it answers 401 to everyone
    finally:
        keyless.close()
    listen(store, "0.0.0.0", 0).server_close()                      # a keyring: every call is checked

    empty = tmp_path / "no-keys.json"
    empty.write_text("{}", encoding="utf-8")
    serve = ["serve", "--store", str(tmp_path / "served.db"), "--keys", str(empty), "--listen"]
    assert main(serve + ["0.0.0.0:0"]) == 1
    assert "serve: 0.0.0.0 is not loopback" in capsys.readouterr().err
    assert main(["tails", "list", "--url", "http://127.0.0.1:9", "--keys", str(empty)]) == 1    # nothing to sign with
    assert "at least 32 bytes" in capsys.readouterr().err


def test_the_tails_commands_list_keep_and_purge(store, url, keys_file, clock, capsys):
    Host("ci-box", 8).send(store, whole=True)
    stale = Host("gpu-box", 7)
    stale.write("late")
    assert stale.send(store, whole=True)["result"] == "tail"
    clock[0] = T0 + 45 * DAY_MS

    assert main(["tails", "list", "--url", url, "--keys", keys_file]) == 0
    listed = capsys.readouterr().out
    # No batch of epoch 7 was applied here: gpu-box's manifest is not the epoch's, and is listed with its tail.
    assert listed.startswith("1\t45.0d\t-\t1 rows and a manifest\ttail from gpu-box, epoch 7\t" + SESSION)
    assert main(["tails", "keep", "1", "--url", url, "--keys", keys_file]) == 0 and main(["tails", "keep", "7", "--url", url, "--keys", keys_file]) == 1
    assert main(["tails", "purge", "--older-than", "30d", "--url", url, "--keys", keys_file]) == 0
    assert "0 tails deleted" in capsys.readouterr().out and store.tails()[0]["kept"] is True

    stale.session = other = SESSION + "-other"
    Host("ci-box", 8, session=other).send(store, whole=True)
    assert stale.send(store, whole=True)["result"] == "tail"
    clock[0] += 31 * DAY_MS
    assert main(["tails", "purge", "--older-than", "30d", "--url", url, "--keys", keys_file]) == 0
    assert "1 tails deleted" in capsys.readouterr().out
    assert main(["tails", "list", "--url", url, "--keys", keys_file]) == 0
    assert capsys.readouterr().out.startswith("1\t76.0d\tkept\t")
    assert main(["tails", "purge", "--older-than", "23h", "--url", url, "--keys", keys_file]) == 1
    assert "tails: HTTP Error 400" in capsys.readouterr().err and len(store.tails()) == 1
    with pytest.raises(SystemExit):
        main(["tails", "purge", "--older-than", "soon", "--url", url, "--keys", keys_file])
    with pytest.raises(SystemExit):
        main(["tails", "list", "--url", url])                       # no key file: nothing is called


def _serve(tmp_path, keys_file, listen_at="127.0.0.1:0"):
    return subprocess.Popen([sys.executable, "-m", "fabric.receiver", "serve", "--store", tmp_path / "central.db",
                             "--keys", keys_file, "--listen", listen_at], cwd=REPO, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)


def _stop(process):
    process.kill()
    process.wait(timeout=30)


@pytest.mark.platforms("posix")
def test_serve_is_the_one_writer_and_a_killed_one_can_be_started_again(tmp_path, keys_file):
    first = _serve(tmp_path, keys_file)
    try:
        url = "http://" + first.stdout.readline().split(" on ")[1].strip()
        host = Host("gpu-box", 7)
        host.write("u1")
        assert _ask(url, "push", host.batch(whole=True))["result"] == "applied"
        assert _post(url, "session", {"session_id": SESSION})[0] == 401     # the real process checks the call too

        second = _serve(tmp_path, keys_file)
        try:
            assert second.wait(timeout=30) != 0 and "StoreLocked" in second.stderr.read()
        finally:
            _stop(second)
        assert _ask(url, "position", {"session_id": SESSION})["row_count"] == 1
    finally:
        _stop(first)
    third = _serve(tmp_path, keys_file, "0")                        # a port with no host is loopback
    try:
        where = third.stdout.readline().split(" on ")[1].strip()
        assert where.startswith("127.0.0.1:")
        assert _ask("http://" + where, "session", {"session_id": SESSION})["messages"] == host.history()
    finally:
        _stop(third)


def test_nothing_runs_until_serve_is_started(tmp_path, keys_file):
    """The receiver ships off: no caller exists until card FAB-C2, and without `serve` the module opens no file and
    binds no port."""
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    done = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                           "import fabric.receiver.__main__ as m; sys.exit(m.main(sys.argv[2:]))", str(REPO)],
                          cwd=cwd, capture_output=True, text=True, timeout=30, check=False)
    assert done.returncode == 2 and "serve" in done.stderr
    assert main(["tails", "list", "--url", "http://127.0.0.1:9", "--keys", keys_file]) == 1     # no receiver: said
    assert list(cwd.iterdir()) == []