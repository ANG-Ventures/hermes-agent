"""The sync loop (card t_5a2fe582): what reaches the copy, when, and what a kill, a silent receiver, a delete or a
move leaves behind. Real stores, the real receiver, an injected clock."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
from contextlib import closing
from pathlib import Path

import pytest

from fabric.contracts import wire
from fabric.receiver import CentralStore, call, listen
from fabric.sync import (
    Source, StateLocked, SyncLoop, SyncState, UnpushedRows, acked, arrive, granted, home_lock, pull_session, pulled,
    sender, single_writer)
from fabric.sync import pull as pull_module
from fabric.sync.__main__ import _loop, _source, main
from fabric.sync.tree import next_piece
from persistence import PermanentStoreError, ProfileScope
from persistence.conversation.messages import NewMessage
from persistence.conversation.usage import TokenCounts
from persistence.core.admin import SessionCopyWentBack
from persistence.sqlite import SQLiteBackend
from persistence.sqlite.admin import SQLiteProfileRepairAdmin, session_copy
from tests.fixtures.storage_seed import seed_admission, seed_messages, seed_session

REPO = Path(wire.__file__).resolve().parents[2]
KEYS = {"test-1": b"the sync loop's test key, 32 byte"}
SID = "20261225_130000_0c2c2c2c"


def said(role, text, **more):
    return {"role": role, "content": text, **more}


class Computer:
    """A session host: one real store that stays open for writing, as a gateway keeps it, and the loop beside it."""

    def __init__(self, home: Path, prepared=True):
        home.mkdir(parents=True)
        self.home, self.db = home, home / "state.db"
        self.open()
        if prepared:
            assert SQLiteProfileRepairAdmin(self.db, read_only=False).prepare_session_copy()

    def open(self):
        scope = ProfileScope(profile_dir=self.home, name="default")
        self.backend = SQLiteBackend({scope.hermes_home_key: self.db})
        self.store = self.backend.open(scope)
        self.store.ready()

    def rows(self, session=SID):
        with closing(sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            return [wire.row_to_wire(dict(row)) for row in conn.execute(
                "SELECT * FROM messages WHERE session_id = ? ORDER BY id", (session,))]

    def sql(self, statement, *args):
        with closing(sqlite3.connect(self.db, timeout=10)) as conn, conn:
            conn.execute(statement, args)


class Rig:
    """The central store behind a ``send`` that can be told to fail, one computer, a clock, and the loop."""

    def __init__(self, tmp_path):
        self.tmp, self.now, self.calls, self.fail = tmp_path, 1000.0, [], None
        self.central = CentralStore(tmp_path / "central.db", KEYS)
        self.host = Computer(tmp_path / "home")
        self.options, self.leases, self.tree = {}, single_writer("ci-box", "test-1", KEYS["test-1"]), lambda _sid: None
        self.start()

    def start(self, name="sync.db"):
        self.state = SyncState(self.tmp / name)
        self.source = Source("home", SQLiteProfileRepairAdmin(self.host.db), self.tree,
                             lock=lambda: home_lock(self.host.home), acked=lambda *a: acked(self.host.home, *a))
        self.loop = SyncLoop([self.source], self.state, self.send, self.leases, clock=lambda: self.now,
                             answers=self.answers, **self.options)

    def stop(self):
        self.loop.close()
        self.state.close()

    def send(self, name, args, size):
        if self.fail == "down":
            raise ConnectionRefusedError("no receiver")
        args = json.loads(json.dumps(args))
        answer = {"push": self.central.push, "position": lambda a: self.central.position(a["session_id"]),
                  "session": lambda a: self.central.export_session(a["session_id"])}[name](args)
        self.calls.append((name, args, answer))
        if self.fail == "answer lost" and name == "push":
            raise TimeoutError("the answer never came")
        return answer

    def answers(self):
        """The loop's ask whether a receiver that gave no answer answers again (``answering``), of this one."""
        try:
            self.loop._send("position", {"session_id": ""}, 0)
        except urllib.error.HTTPError:
            return True
        except OSError:
            return False
        return True

    def pushes(self):
        return [(args, answer) for name, args, answer in self.calls if name == "push"]

    def run(self, seconds):
        for _ in range(int(seconds)):
            self.loop.tick()
            self.now += 1

    def copy(self, session=SID):
        held = self.central.export_session(session)
        return held["messages"] if held else []

    def same(self, session=SID):
        assert self.copy(session) == self.host.rows(session)
        return True


@pytest.fixture
def rig(tmp_path):
    rig = Rig(tmp_path)
    yield rig
    rig.stop()
    rig.host.backend.close()
    rig.central.close()


def _begin(rig, *messages, session=SID):
    seed_session(rig.host.store, session, "cli", system_prompt="sys")
    seed_messages(rig.host.store, session, *(messages or (said("user", "u1"), said("assistant", "a1"))))


def _compact(rig):
    rig.host.store.messages.compact(SID, [NewMessage.from_live(said("user", "summary"))], carried_tail_count=0)


# ---- when a row reaches the copy

def test_every_row_of_a_running_turn_is_in_the_copy_within_15_s_and_its_last_row_at_once(rig):
    _begin(rig)
    rig.run(1)
    assert rig.same()
    written, worst = {}, 0.0
    for second in range(60):            # a long turn: a tool call every 2 s, never an answer
        if second % 2 == 0:
            call_ = {"id": f"c{second}", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}
            seed_messages(rig.host.store, SID, said("assistant", f"step {second}", tool_calls=[call_]))
            written[f"step {second}"] = rig.now
        rig.run(1)
        held = {row["content"] for row in rig.copy()}
        for text in [text for text in written if text in held]:
            worst = max(worst, rig.now - written.pop(text))
    assert 5 < worst < 15 and len(rig.pushes()) <= 1 + 60 / 12 + 1
    seed_messages(rig.host.store, SID, said("assistant", "the answer"))
    rig.run(1)
    assert rig.same()                   # the end of the turn is not held to the interval
    before = len(rig.pushes())
    rig.run(200)
    assert len(rig.pushes()) == before  # and an idle session costs nothing


def test_a_push_carries_only_what_changed_and_a_compaction_matches(rig, caplog):
    _begin(rig, *(said("user" if i % 2 == 0 else "assistant", f"m{i}") for i in range(20)))
    seed_admission(rig.host.store, SID, "r1")       # the gateway's ledger names it: no move could export it
    rig.run(1)
    whole = rig.pushes()[-1][0]
    assert (whole["after_version"], len(whole["rows"]), whole["row_count"]) == (0, 20, 20)
    assert set(whole["session_export"]) == {"session", "system_prompt", "tool_pin", "usage"}
    seed_messages(rig.host.store, SID, said("user", "one more"))
    with caplog.at_level("INFO"):
        rig.run(15)
    small = rig.pushes()[-1][0]
    assert len(small["rows"]) == 1 and small["row_count"] == 21 and "system_prompt" not in small["session_export"]
    assert re.search(r"result=applied rows=1 bytes=\d{3,} seconds=\d+\.\d+ waited=", caplog.text)
    _compact(rig)
    seed_messages(rig.host.store, SID, said("assistant", "after it"))
    rig.run(15)
    assert rig.same() and {row["active"] for row in rig.copy()} == {0, 1}
    assert all(answer["result"] == "applied" for _, answer in rig.pushes())
    rig.host.sql("UPDATE messages SET content = 'redacted' WHERE id = 3")   # moves no count and no row id
    rig.run(15)
    assert rig.same() and len(rig.pushes()[-1][0]["rows"]) == 1


def test_a_deleted_row_sends_the_whole_session_again_and_the_copy_keeps_the_row_in_a_tail(rig):
    _begin(rig, *(said("user", f"m{i}") for i in range(6)))
    rig.run(1)
    rig.host.sql("DELETE FROM messages WHERE id = 2")
    seed_messages(rig.host.store, SID, said("assistant", "same count as before"))
    rig.run(15)
    assert rig.same() and rig.pushes()[-1][0]["after_version"] == 0
    [tail] = rig.central.tails()
    assert [row["content"] for row in rig.central.tail_rows(tail["tail_id"])] == ["m1"]
    rig.host.store.sessions.delete(SID, media_root=str(rig.tmp))         # a store may evict a session; the copy is what keeps it
    rig.run(320)
    assert len(rig.copy()) == 6


def test_big_sessions_go_in_batches_and_survive_a_stop_between_two_of_them(rig):
    rig.stop()
    rig.options = {"chunk_bytes": 3000}
    rig.start()
    _begin(rig, *(said("user", f"m{i} " + "x" * 700) for i in range(20)))
    rig.run(1)
    assert 0 < len(rig.copy()) < 20
    rig.host.sql("UPDATE messages SET content = 'rewritten' WHERE id = 1")
    rig.stop()
    rig.start("another-state-file.db")          # even without its state it asks, and goes on from there
    rig.run(20)
    assert rig.same() and rig.central.tails() == []
    assert max(len(batch["rows"]) for batch, _ in rig.pushes()) < 10


def test_a_batch_is_measured_in_bytes(rig):
    _begin(rig, *(said("user", "\u6f22" * 1000) for _ in range(6)))      # 3,000 bytes each
    delta = rig.source.reader.session_delta(SID, after=0, max_bytes=7000)
    assert len(delta.rows) == 2 and not delta.complete


def test_rows_written_again_before_they_were_ever_sent_do_not_pass_for_deleted_ones(rig):
    rig.stop()
    rig.options = {"chunk_bytes": 3000}
    rig.start()
    _begin(rig, *(said("user", f"m{i} " + "x" * 700) for i in range(20)))
    for row_id in (1, 2, 9):        # their last write is now after every other row's
        rig.host.sql("UPDATE messages SET content = content || ' again' WHERE id = ?", row_id)
    rig.run(3)
    rig.host.sql("UPDATE messages SET content = content || ' and once more' WHERE id IN (1, 20)")  # one sent, one not
    rig.run(30)
    assert rig.same() and rig.central.tails() == []
    assert [batch["after_version"] for batch, _ in rig.pushes()].count(0) == 1
    assert {answer["result"] for _, answer in rig.pushes()} == {"applied"}


# ---- kills and silences

def test_killed_at_any_point_of_a_push_it_loses_nothing_and_doubles_nothing(rig):
    _begin(rig)
    for lost in ("answer lost", "down", "answer lost"):
        seed_messages(rig.host.store, SID, said("user", f"before {lost}"), said("assistant", "ok"))
        rig.fail = lost
        rig.run(2)
        rig.stop()                              # what a kill leaves: the state as of the send, no answer noted
        seed_messages(rig.host.store, SID, said("user", "while it was dead"))
        rig.fail = None
        rig.start()
        rig.run(2)
        assert rig.same()
    assert rig.central.tails() == [] and {answer["result"] for _, answer in rig.pushes()} == {"applied"}
    with pytest.raises(StateLocked):
        SyncState(rig.tmp / "sync.db")


def test_a_silent_receiver_leaves_the_writer_alone_and_gets_the_backlog_when_it_is_back(rig):
    _begin(rig)
    rig.run(1)
    rig.fail = "down"
    for i in range(30):
        seed_messages(rig.host.store, SID, said("user", f"q{i}"), said("assistant", f"a{i}"))
        rig.run(10)
    _begin(rig, said("user", "a new session"), session="other")
    rig.run(20)
    assert len(rig.copy()) == 2
    rig.fail = None
    rig.run(16)
    assert rig.same() and rig.same("other") and rig.central.tails() == []


def test_a_receiver_that_answers_again_is_sent_what_waits_at_once(rig):
    """Run 5 of card t_2e0aaeec: a computer that died within 15 s of its link coming back took what it wrote
    since the cut with it. The copy is retried when the receiver answers, not at the next spacing."""
    _begin(rig)
    rig.run(1)
    rig.fail = "down"
    seed_messages(rig.host.store, SID, said("user", "during the cut"), said("assistant", "answered during the cut"))
    rig.run(5)
    assert len(rig.copy()) == 2
    rig.fail = None                     # the link is back
    rig.run(1)                          # and the computer is killed after one more round
    assert rig.same()


def test_what_is_written_after_the_receiver_answered_again_goes_without_the_old_spacing(rig):
    """Prism 6e45f53310f7: the round the ask let through ran, and the rounds after it waited out the spacing of
    the push that had failed. A turn that ended then was in no copy when its computer died."""
    _begin(rig)
    rig.run(1)
    rig.fail = "down"
    seed_messages(rig.host.store, SID, said("user", "during the cut"), said("assistant", "answered during the cut"))
    rig.run(5)
    rig.fail = None
    rig.run(1)
    seed_messages(rig.host.store, SID, said("user", "after the cut"), said("assistant", "answered after the cut"))
    rig.run(2)                          # and the computer is killed, 9 s after the push that failed
    assert rig.same()


def test_a_receiver_that_answers_the_ask_and_not_the_push_is_not_pushed_to_each_round(rig):
    """Prism 814ee2062fca: a push that times out on a receiver that answers the small ask was sent again at
    once, round after round. One try on the ask's word, then the spacing."""
    _begin(rig)
    rig.run(1)
    send, asked = rig.send, []

    def slow(name, args, size):
        asked.append(name)
        if name == "push" and rig.fail:
            raise TimeoutError("the answer never came")
        return send(name, args, size)
    rig.loop._send, rig.fail = slow, "slow"
    seed_messages(rig.host.store, SID, said("user", "u2"), said("assistant", "a2"))
    rig.run(14)
    assert asked.count("push") == 2     # the one that timed out, and one more when the ask was answered
    rig.fail = None
    rig.run(3)
    assert rig.same()


def test_a_receiver_that_refuses_every_call_is_not_asked_each_round(rig):
    _begin(rig)
    rig.run(1)
    rig.fail, asked = "refuses", []
    send = rig.send

    def refuse(name, args, size):
        asked.append(name)
        if rig.fail:
            raise urllib.error.HTTPError("http://receiver", 401, "not let in", None, None)
        return send(name, args, size)
    rig.loop._send = refuse
    seed_messages(rig.host.store, SID, said("user", "u2"), said("assistant", "a2"))
    rig.run(14)
    assert asked == ["push"]            # the one that was refused, and nothing until the spacing is over
    rig.fail = None
    rig.run(2)
    assert rig.same()


def test_the_ask_whether_the_receiver_answers(tmp_path):
    from fabric.sync.loop import answering
    central = CentralStore(tmp_path / "central.db", KEYS)
    server = listen(central, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert answering(url, "test-1", KEYS["test-1"])()
        assert answering(url, "nobody", b"a key the receiver does not hold")()      # refused: it answers
    finally:
        server.shutdown()
        server.server_close()
        central.close()
    assert not answering(url, "test-1", KEYS["test-1"])()


def test_a_session_the_receiver_cannot_take_does_not_hold_the_others(rig, monkeypatch, caplog):
    _begin(rig, said("user", "z" * 5000), session="big")
    _begin(rig)
    send = rig.send

    def choke(name, args, size):
        if args["session_id"] == "big" and name == "push":
            raise TimeoutError("no answer")
        return send(name, args, size)
    rig.loop._send = choke
    rig.run(40)
    assert rig.same() and rig.copy("big") == []
    monkeypatch.setattr("fabric.sync.loop.MAX_BODY_BYTES", 4000)        # call() would refuse it with an OSError
    seed_messages(rig.host.store, SID, said("assistant", "a2"))
    rig.run(40)
    assert rig.same() and "session=big: it cannot be sent" in caplog.text
    monkeypatch.undo()
    rig.loop._send = send
    rig.run(320)
    assert rig.same("big")


def test_a_live_session_the_receiver_never_answers_does_not_hold_the_backlog(rig):
    rig.stop()
    rig.options = {"chunk_bytes": 1500}
    rig.start()
    _begin(rig, *(said("user", f"m{i} " + "x" * 700) for i in range(8)), session="quiet")
    rig.run(1)
    assert 0 < len(rig.copy("quiet")) < 8
    send = rig.send

    def choke(name, args, size):
        if args["session_id"] == SID:
            raise TimeoutError("no answer")
        return send(name, args, size)
    rig.loop._send = choke
    _begin(rig)
    for _ in range(20):
        seed_messages(rig.host.store, SID, said("user", "and it goes on"))
        rig.run(15)
    assert rig.same("quiet") and rig.copy() == []


@pytest.mark.parametrize("running, lost", ((True, None), (False, None), (True, "answer lost"), (False, "answer lost")))
def test_a_store_put_back_is_noticed_although_it_wrote_as_many_versions_again(rig, running, lost, caplog):
    _begin(rig)
    _begin(rig, session="quiet")
    rig.run(2)
    with closing(sqlite3.connect(rig.host.db)) as live, closing(sqlite3.connect(rig.tmp / "backup.db")) as backup:
        live.backup(backup)
        rig.host.sql("UPDATE messages SET content = 'lost with the restore' WHERE id = 1")
        rig.fail = lost
        rig.run(13)
        assert rig.same()
        rig.fail = None
        if not running:
            rig.stop()
        backup.backup(live)
    rig.host.sql("UPDATE messages SET content = 'written after it' WHERE id = 2")
    if not running:
        rig.start()
    rig.run(20)
    assert rig.same() and rig.same("quiet") and rig.loop.counts()[0]["behind"] == 0
    assert "2 session(s) are copied whole again" in caplog.text


def test_a_store_put_back_while_only_a_part_is_copied_leaves_no_later_row_in_it(rig):
    """The part ends at a version from before the backup, but its rows were read after it."""
    rig.stop()
    _begin(rig, *(said("user", f"m{i} " + "x" * 700) for i in range(20)))
    admin = SQLiteProfileRepairAdmin(rig.host.db, read_only=False)      # rows from before it have the lowest versions
    assert admin.prepare_session_copy(remove=True) and admin.prepare_session_copy()
    rig.options = {"chunk_bytes": 3000}
    rig.start()
    with closing(sqlite3.connect(rig.host.db)) as live, closing(sqlite3.connect(":memory:")) as backup:
        live.backup(backup)
        rig.host.sql("UPDATE messages SET content = 'lost with the restore' WHERE id = 1")
        rig.run(1)
        assert 0 < len(rig.copy()) < 20
        backup.backup(live)
    rig.run(30)
    assert rig.same() and rig.loop.counts()[0]["behind"] == 0


def test_a_receiver_put_back_to_what_the_store_no_longer_is_gets_the_session_whole(rig):
    _begin(rig)
    with closing(sqlite3.connect(rig.host.db)) as live, closing(sqlite3.connect(":memory:")) as store, \
            closing(sqlite3.connect(":memory:")) as central:
        live.backup(store)
        rig.host.sql("UPDATE messages SET content = 'lost with the restore' WHERE id = 1")
        rig.run(2)
        rig.central._conn.backup(central)
        store.backup(live)
        rig.host.sql("UPDATE messages SET content = 'written after it' WHERE id = 2")     # the same version again
        rig.run(2)
        assert rig.same()
        rig.stop()
        central.backup(rig.central._conn)
    rig.start()
    assert rig.loop.drain() and rig.same() and rig.loop.counts()[0]["behind"] == 0


def test_after_a_long_stop_only_what_was_copied_last_goes_whole_again(rig):
    """The mark the loop saw last is gone by then, and it goes on from an older one that is kept for good."""
    writes = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < ?) " \
             "INSERT INTO session_model_usage (session_id, model, task) SELECT ?, 'm' || i, ? FROM n"
    _begin(rig, session="quiet")
    rig.host.sql(writes, 900, "quiet", "first")
    _begin(rig)
    rig.host.sql(writes, 200, SID, "first")
    rig.run(2)
    assert rig.same() and rig.same("quiet")
    rig.stop()
    rig.host.sql(writes, 5000, SID, "while it was away")
    before = len(rig.pushes())
    rig.start()
    rig.run(3)
    assert [(batch["session_id"], batch["after_version"]) for batch, _ in rig.pushes()[before:]] == [(SID, 0)]
    assert rig.same() and rig.central.tails() == [] and rig.loop.counts()[0]["behind"] == 0


def test_a_replaced_store_file_is_let_go_at_once(rig):
    _begin(rig)
    rig.run(1)
    first = rig.source.reader
    (rig.tmp / "copy.db").write_bytes(rig.host.db.read_bytes())
    os.rename(rig.host.db, rig.tmp / "aside.db")
    os.rename(rig.tmp / "copy.db", rig.host.db)
    rig.run(1)
    assert rig.source._open is None
    os.rename(rig.tmp / "aside.db", rig.host.db)
    rig.run(20)
    assert rig.source.reader is not first and rig.same()


def test_a_receiver_that_lost_its_copy_is_filled_again_after_a_restart(rig):
    _begin(rig)
    assert rig.loop.drain()
    rig.stop()
    rig.central.close()
    rig.central = CentralStore(rig.tmp / "another.db", KEYS)
    rig.start()
    assert rig.loop.drain() and rig.loop.counts()[0]["behind"] == 0 and rig.same()
    pushed = len(rig.pushes())
    rig.stop()
    rig.start()
    assert rig.loop.drain() and rig.loop.counts()[0]["behind"] == 0 and len(rig.pushes()) == pushed  # only asked


def test_a_store_prepared_anew_is_copied_whole_whatever_its_versions_say(rig):
    _begin(rig)
    assert rig.loop.drain()
    rig.stop()
    admin = SQLiteProfileRepairAdmin(rig.host.db, read_only=False)
    assert admin.prepare_session_copy(remove=True)
    rig.host.sql("UPDATE messages SET content = 'edited unseen' WHERE id = 1")
    assert admin.prepare_session_copy()
    with sqlite3.connect(rig.host.db) as conn:      # as after many writes: the new versions overlap the old ones
        version = rig.central.position(SID)["version"]
        conn.execute("UPDATE session_copy_clock SET base = base - 100, start = ?, version = ?", (version, version))
    rig.start()
    assert rig.loop.drain() and rig.same() and rig.loop.counts()[0]["behind"] == 0


def test_usage_written_after_the_last_row_reaches_the_copy(rig):
    _begin(rig)
    rig.run(20)
    for total in (100, 200):            # the first may touch the session's row too, the second only its usage
        rig.host.store.usage.record_auxiliary_usage(SID, "title", model="m", tokens=TokenCounts(input_tokens=100))
        rig.run(20)
        assert [row["input_tokens"] for row in rig.central.export_session(SID)["usage"]] == [total]


def test_the_sweep_offers_what_a_push_missed(rig):
    _begin(rig)
    rig.run(2)
    seed_messages(rig.host.store, SID, said("user", "missed"))
    rig.source.seen = max(rig.source.reader.session_versions().values())    # the write went by unnoticed
    rig.run(250)
    assert len(rig.copy()) == 2
    rig.run(60)
    assert rig.same()


def test_a_real_receiver_that_does_not_answer_does_not_hold_the_store_and_its_writer(tmp_path):
    """Over HTTP, on real time: while the loop is stuck in a push, the store takes its writes at once."""
    central, host = CentralStore(tmp_path / "central.db", KEYS), Computer(tmp_path / "home")
    stuck, release = threading.Event(), threading.Event()
    push = central.push

    def slow_push(batch):
        stuck.set()
        release.wait(20)
        return push(batch)
    central.push = slow_push
    server = listen(central, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    state = SyncState(tmp_path / "sync.db")
    loop = SyncLoop([Source("home", SQLiteProfileRepairAdmin(host.db))], state, sender(url, "test-1", KEYS["test-1"]),
                    single_writer("ci-box", "test-1", KEYS["test-1"]), answers=lambda: True)
    seed_session(host.store, SID, "cli")
    seed_messages(host.store, SID, said("user", "u1"))
    took = []

    def write():
        if stuck.wait(20):
            started = time.monotonic()
            seed_messages(host.store, SID, said("assistant", "a1"))
            took.append(time.monotonic() - started)
        release.set()
    writer = threading.Thread(target=write)
    try:
        writer.start()
        loop.tick()                                             # returns only once the write is done
        assert took and took[0] < 2
        assert call(url, "position", {"session_id": SID}, "test-1", KEYS["test-1"])["row_count"] == 1
    finally:
        release.set()
        writer.join(20)
        server.shutdown()
        server.server_close()
        loop.close()
        state.close()
        host.backend.close()
        central.close()


# ---- the epoch

def _granted(host, epoch):
    def lease(session_id):
        return wire.sign_grant({"session_id": session_id, "host": host, "epoch": epoch, "hold_reason": "",
                                "expires_at_ms": 1_800_000_000_000, "coordinator_epoch": 1, "held_until_ms": 0},
                               "test-1", KEYS["test-1"])
    return lease


def test_a_session_that_moved_away_is_filed_as_a_tail_and_one_that_came_back_is_held_back(rig):
    _begin(rig)
    rig.run(1)
    taken = dict(rig.pushes()[0][0], host="gpu-box", epoch=2, base_epoch=1, prev_hash="",
                 base_version=rig.central.position(SID)["version"], grant=dict(_granted("gpu-box", 2)(SID)))
    there = [dict(entry, row_id=entry["row_id"] + 100) for entry in taken["rows"]]
    there.append({"row_id": 200, "version": taken["through_version"], "row": dict(there[0]["row"], message_uid="g1")})
    assert rig.central.push(dict(taken, rows=there, row_count=3))["result"] == "applied"

    seed_messages(rig.host.store, SID, said("user", "written after the move"))
    rig.run(20)
    [tail] = rig.central.tails()
    assert (tail["host"], tail["epoch"], tail["rows"]) == ("ci-box", 1, 1) and len(rig.copy()) == 3

    before, rig.loop._leases = rig.central.position(SID), _granted("ci-box", 3)
    seed_messages(rig.host.store, SID, said("user", "granted again, but g1 was never imported here"))
    rig.run(20)
    assert rig.central.position(SID) == before and rig.loop.counts()[0]["behind"] == 1


def _pulled_copy(rig, session=SID):
    return json.loads(json.dumps(rig.central.export_session(session)))


def test_a_pulled_session_goes_on_under_the_new_epoch_and_comes_back_whole(rig):
    _begin(rig)
    rig.run(1)
    there = Computer(rig.tmp / "there")
    state = SyncState(rig.tmp / "there.db")
    source = Source("there", SQLiteProfileRepairAdmin(there.db), pulled=lambda sid: pulled(there.home, sid))
    loop = SyncLoop([source], state, rig.send, _granted("gpu-box", 2), clock=lambda: rig.now, answers=rig.answers)
    try:
        position = pull_session(there.home, _pulled_copy(rig), profile_name="default")
        assert position == rig.central.position(SID) and there.rows() == rig.host.rows()
        seed_messages(there.store, SID, said("user", "written on the new computer"))
        for _ in range(20):
            loop.tick()
            rig.now += 1
        held = rig.central.position(SID)
        assert (held["host"], held["epoch"]) == ("gpu-box", 2) and rig.central.tails() == []
        assert rig.copy() == there.rows() and len(rig.copy()) == 3

        seed_messages(rig.host.store, SID, said("user", "the old computer wrote this after the move"))
        seed_session(rig.host.store, "a-child", "cli", parent_session_id=SID)
        seed_session(rig.host.store, "a-parent", "cli")
        rig.host.sql("UPDATE sessions SET parent_session_id = 'a-parent' WHERE id = ?", SID)   # "there" has no such row
        with closing(sqlite3.connect(rig.host.home / "lcm.db")) as conn, conn:   # the tree its earlier stay left
            conn.executescript(
                "CREATE TABLE messages (store_id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, content TEXT);"
                "CREATE TABLE summary_nodes (node_id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, summary TEXT,"
                " source_ids TEXT, source_type TEXT);"
                f"INSERT INTO summary_nodes VALUES (7, '{SID}', 'node 7', '[]', 'messages');")
        nodes = lambda: [n for n, in sqlite3.connect(rig.host.home / "lcm.db").execute("SELECT node_id FROM summary_nodes")]
        late = rig.host.rows()
        # Card t_8ce58cd5 (Prism ae6eb08d4d8f, 4588e20842f7): its loop has not sent that row, so a pull replaces nothing.
        with pytest.raises(UnpushedRows):
            arrive(rig.host.home, SID, 3, lambda _sid: _pulled_copy(rig), profile_name="default", wait_s=0)
        assert rig.host.rows() == late and pulled(rig.host.home, SID) is None
        rig.run(20)     # the loop, under the grant this computer held last: the receiver files the row beside the copy
        filed = [row["content"] for tail in rig.central.tails() for row in rig.central.tail_rows(tail["tail_id"])]
        assert filed == ["the old computer wrote this after the move"] and rig.copy() == there.rows()
        rig.loop._leases, rig.source.pulled = _granted("ci-box", 3), lambda sid: pulled(rig.host.home, sid)
        with pytest.raises(PermanentStoreError):     # a pull that fails leaves no note for the loop to start the epoch on
            pull_session(rig.host.home, {**_pulled_copy(rig), "messages": [{}]}, profile_name="default")
        assert pulled(rig.host.home, SID) is None and nodes() == [7]     # and the old rows keep their tree
        pull_session(rig.host.home, {**_pulled_copy(rig), "session": {
            **_pulled_copy(rig)["session"], "parent_session_id": "b-parent"}}, profile_name="default")
        with closing(sqlite3.connect(f"file:{rig.host.db}?mode=ro", uri=True)) as conn:  # a parent that is not here
            assert conn.execute("SELECT parent_session_id FROM sessions WHERE id = ?", (SID,)).fetchone() == (None,)
        rig.host.sql("UPDATE sessions SET parent_session_id = 'a-parent' WHERE id = ?", SID)
        with pytest.raises(UnpushedRows):   # what the last pull brought and that change are not sent yet either
            pull_session(rig.host.home, _pulled_copy(rig), profile_name="default")
        rig.run(20)
        pull_session(rig.host.home, _pulled_copy(rig), profile_name="default")
        assert nodes() == []
        assert [row["content"] for row in rig.host.rows()] == [row["content"] for row in there.rows()]
        with closing(sqlite3.connect(f"file:{rig.host.db}?mode=ro", uri=True)) as conn:     # the row was not deleted
            assert conn.execute("SELECT parent_session_id FROM sessions WHERE id = 'a-child'").fetchone() == (SID,)
            assert conn.execute("SELECT parent_session_id FROM sessions WHERE id = ?", (SID,)).fetchone() == ("a-parent",)
        seed_messages(rig.host.store, SID, said("user", "back on the first computer"))
        rig.run(20)
        held = rig.central.position(SID)
        assert (held["host"], held["epoch"]) == ("ci-box", 3) and rig.same() and len(rig.copy()) == 4
        # Nothing was lost. The second tail is this test's doing: it pulled again under one epoch after the loop had
        # sent the rows, so they were written anew and the receiver filed the ones it held (``arrive`` pulls once).
        assert [(tail["epoch"], [row["content"] for row in rig.central.tail_rows(tail["tail_id"])])
                for tail in rig.central.tails()] == [
            (1, ["the old computer wrote this after the move"]), (3, ["u1", "a1", "written on the new computer"])]
    finally:
        loop.close()
        state.close()
        there.backend.close()


@pytest.mark.parametrize("dies_at", ["before the rows", "between the rows and the tree", "between the rows and the note"])
def test_a_pull_that_dies_pushes_nothing_over_the_copy_and_the_next_start_pulls_again(rig, monkeypatch, caplog, dies_at):
    """Card t_8ce58cd5: the pull replaces the rows, commits the summary tree, then notes the copy's position. Killed
    before the rows, the home keeps what an earlier stay left; after them, it has the copy's rows, with the old tree
    when the tree's commit was still to come. None has the note of this pull."""
    _begin(rig)
    rig.run(1)
    there = Computer(rig.tmp / "there")
    seed_session(there.store, SID, "cli", system_prompt="sys")
    seed_messages(there.store, SID, said("user", "left here by an earlier stay; the receiver has it as a tail"))
    stale = there.rows()
    with closing(sqlite3.connect(there.home / "lcm.db")) as conn, conn:     # the tree that earlier stay left
        conn.executescript(
            "CREATE TABLE messages (store_id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, content TEXT);"
            "CREATE TABLE summary_nodes (node_id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, summary TEXT,"
            " source_ids TEXT, source_type TEXT);"
            f"INSERT INTO summary_nodes VALUES (7, '{SID}', 'node 7', '[]', 'messages');")
    nodes = lambda: [n for n, in sqlite3.connect(there.home / "lcm.db").execute("SELECT node_id FROM summary_nodes")]
    state = SyncState(rig.tmp / "there.db")
    source = Source("there", SQLiteProfileRepairAdmin(there.db), pulled=lambda sid: pulled(there.home, sid),
                    lock=lambda: home_lock(there.home), acked=lambda *a: acked(there.home, *a))
    loop = SyncLoop([source], state, rig.send, _granted("gpu-box", 1), clock=lambda: rig.now, answers=rig.answers)
    for _ in range(20):                     # its loop sent that row under the grant it held last
        loop.tick()
        rig.now += 1
    assert len(rig.central.tails()) == 1
    loop._leases = _granted("gpu-box", 2)
    copy, before = _pulled_copy(rig), _pulled_copy(rig)
    rows, note = SQLiteProfileRepairAdmin.import_moved_session, pull_module._note

    def dies(*_args, **_more):
        raise OSError("killed")

    def dies_after_the_rows(admin, payload, **more):
        rows(admin, payload, **more)
        raise OSError("killed")

    def dies_at_the_note(home, session_id, value, *more, **named):
        if value is not True:       # True: the mark that the pull began, written before anything is replaced
            raise OSError("killed")
        note(home, session_id, value, *more, **named)
    try:
        with monkeypatch.context() as killed:
            if dies_at == "before the rows":
                killed.setattr(SQLiteProfileRepairAdmin, "import_moved_session", dies)
            elif dies_at == "between the rows and the tree":
                killed.setattr(SQLiteProfileRepairAdmin, "import_moved_session", dies_after_the_rows)
            else:
                killed.setattr(pull_module, "_note", dies_at_the_note)
            with pytest.raises(OSError):
                arrive(there.home, SID, 2, lambda _sid: copy, profile_name="default")
        assert pulled(there.home, SID) is None
        if dies_at == "before the rows":
            assert there.rows() == stale and nodes() == [7]
        else:
            assert [row["content"] for row in there.rows()] == [row["content"] for row in rig.host.rows()]
            assert nodes() == ([7] if dies_at == "between the rows and the tree" else [])
        sent = len(rig.pushes())
        for _ in range(400):                # past a sweep, which offers every session of the store again
            loop.tick()
            rig.now += 1
        assert len(rig.pushes()) == sent, "the loop pushed for a session whose pull did not finish"
        assert _pulled_copy(rig) == before
        # Rows the store did not have before are offered, and held back; with none changed there is nothing to offer.
        assert ("held back" in caplog.text) == (dies_at != "before the rows")
        # The epoch was not recorded as arrived, so the next turn's start pulls again, and only once.
        assert arrive(there.home, SID, 2, lambda _sid: copy, profile_name="default", wait_s=0) is True
        assert [row["content"] for row in there.rows()] == [row["content"] for row in rig.host.rows()]
        assert pulled(there.home, SID) == copy["position"] and nodes() == []
        assert arrive(there.home, SID, 2, lambda _sid: pytest.fail("pulled twice"), profile_name="default") is False
        seed_messages(there.store, SID, said("user", "written on the new computer"))
        for _ in range(20):
            loop.tick()
            rig.now += 1
        held = rig.central.position(SID)
        assert (held["host"], held["epoch"]) == ("gpu-box", 2) and rig.copy() == there.rows()
    finally:
        loop.close()
        state.close()
        there.backend.close()


def test_a_row_written_here_while_the_copy_goes_in_is_sent_before_the_pull_replaces_anything(rig, monkeypatch):
    """The store refuses the import, and the pull is not one that died: its rows here are this computer's, unsent."""
    from persistence.sqlite.admin import moved_import
    _begin(rig)
    rig.source.pulling = lambda sid: pull_module.pulling(rig.host.home, sid)
    rig.run(5)
    monkeypatch.setattr(moved_import, "STEP_S", 0)
    with monkeypatch.context() as patched:
        late = iter([said("user", "written meanwhile")])
        patched.setattr(moved_import.time, "sleep", lambda _s: seed_messages(rig.host.store, SID, *late))
        with pytest.raises(UnpushedRows):
            arrive(rig.host.home, SID, 3, lambda _sid: _pulled_copy(rig), profile_name="default", wait_s=0)
    assert rig.host.rows()[-1]["content"] == "written meanwhile" and not pull_module.pulling(rig.host.home, SID)
    rig.run(20)
    assert arrive(rig.host.home, SID, 3, lambda _sid: _pulled_copy(rig), profile_name="default", wait_s=0) is True
    assert rig.host.rows()[-1]["content"] == "written meanwhile"


@pytest.mark.parametrize("dies", ["before the rows are replaced", "after them"])
def test_a_row_written_while_a_dead_pull_is_done_again_is_not_lost(rig, monkeypatch, dies):
    """Prism f7cae7b9f55f. Before: the row is unsent like any other, and the loop sends it. After: the rows here are the
    dead pull's, which the loop must not send, so the next pull keeps the one the copy lacks."""
    from persistence.sqlite.admin import moved_import
    _begin(rig)
    rig.source.pulling = lambda sid: pull_module.pulling(rig.host.home, sid)
    rig.run(5)
    monkeypatch.setattr(moved_import, "STEP_S", 0)

    def again():
        return arrive(rig.host.home, SID, 3, lambda _sid: _pulled_copy(rig), profile_name="default", wait_s=0)

    def killed(*_args, **_more):
        raise KeyboardInterrupt
    with monkeypatch.context() as patched:
        if dies == "after them":
            note = pull_module._note
            patched.setattr(pull_module, "_note", lambda *a, **k: note(*a, **k) if a[2] is True else killed())
        else:
            patched.setattr(moved_import.time, "sleep", killed)
        with pytest.raises(KeyboardInterrupt):
            again()
    with monkeypatch.context() as patched:
        late = iter([said("user", "late")])
        patched.setattr(moved_import.time, "sleep", lambda _s: seed_messages(rig.host.store, SID, *late))
        with pytest.raises(UnpushedRows):
            again()
    rig.run(20)
    assert again() is True and not pull_module.pulling(rig.host.home, SID)
    assert [row["content"] for row in rig.host.rows()].count("late") == 1 and rig.host.rows()[-1]["content"] == "late"
    rig.loop._leases = _granted("ci-box", 3)
    rig.source.pulled = lambda sid: pulled(rig.host.home, sid)
    seed_messages(rig.host.store, SID, said("user", "the next turn"))
    rig.run(20)
    assert [row["content"] for row in rig.copy()][-2:] == ["late", "the next turn"]


def test_a_pull_that_dies_while_this_computers_older_grant_is_in_force_pushes_nothing(rig, monkeypatch):
    """07194fd6bbdd: a returning computer keeps the grant it held last published until ``arrive`` returns. The copy
    is still of that epoch here, so the receiver would apply the half-pulled rows under it."""
    _begin(rig)
    rig.source.pulling = lambda sid: pull_module.pulling(rig.host.home, sid)
    rig.run(1)
    before, sent = _pulled_copy(rig), len(rig.pushes())
    rows = SQLiteProfileRepairAdmin.import_moved_session

    def dies_after_the_rows(admin, payload, **more):
        rows(admin, payload, **more)
        raise OSError("killed")
    with monkeypatch.context() as killed:
        killed.setattr(SQLiteProfileRepairAdmin, "import_moved_session", dies_after_the_rows)
        with pytest.raises(OSError):
            arrive(rig.host.home, SID, 3, lambda _sid: _pulled_copy(rig), profile_name="default")
    rig.run(400)                # the loop, with the epoch-1 grant, past a sweep
    assert len(rig.pushes()) == sent and _pulled_copy(rig) == before
    assert arrive(rig.host.home, SID, 3, lambda _sid: _pulled_copy(rig), profile_name="default", wait_s=0) is True
    assert not pull_module.pulling(rig.host.home, SID)


def test_a_pull_whose_arrived_epoch_could_not_be_written_is_pulled_again_not_refused_as_unsent(rig, monkeypatch):
    """4351ca25aeda: on a computer that never held the session, the imported rows look like unsent local writes; the
    mark that the pull began stays until the epoch is recorded."""
    _begin(rig)
    rig.run(1)
    there, note = Computer(rig.tmp / "there"), pull_module._note

    def arrived_is_not_written(home, session_id, value, name=pull_module.PULLED_FILE, **named):
        if name == pull_module.ARRIVED_FILE:
            raise OSError("disk full")
        note(home, session_id, value, name, **named)
    try:
        with monkeypatch.context() as full:
            full.setattr(pull_module, "_note", arrived_is_not_written)
            with pytest.raises(OSError):
                arrive(there.home, SID, 2, lambda _sid: _pulled_copy(rig), profile_name="default")
        assert arrive(there.home, SID, 2, lambda _sid: _pulled_copy(rig), profile_name="default", wait_s=0) is True
        assert arrive(there.home, SID, 2, lambda _sid: pytest.fail("pulled twice"), profile_name="default") is False
        # Died after the epoch was recorded, before the mark was cleared: the next start clears it and pulls nothing.
        note(there.home, SID, True, pull_module.PULLING_FILE)
        assert arrive(there.home, SID, 2, lambda _sid: pytest.fail("pulled twice"), profile_name="default") is True
        assert not pull_module.pulling(there.home, SID)
    finally:
        there.backend.close()


def test_the_pull_notes_keep_the_newest_thousand_and_the_arrived_epochs_keep_all(tmp_path):
    """Operator note on card t_8ce58cd5: a note is read until the first push of its epoch; an arrived epoch that was
    forgotten would pull over a session that is at home here."""
    position = {"v": 1, "host": "ci-box", "epoch": 1, "head": "h", "version": 1, "row_count": 1}
    for number in range(pull_module.KEEP_PULLED + 5):
        pull_module._note(tmp_path, f"s{number}", position, keep=pull_module.KEEP_PULLED)
        pull_module._note(tmp_path, f"s{number}", 1, pull_module.ARRIVED_FILE)
    assert pulled(tmp_path, "s4") is None and pulled(tmp_path, "s5") == position
    pull_module._note(tmp_path, "s5", position, keep=pull_module.KEEP_PULLED)     # noted again, it is the newest
    pull_module._note(tmp_path, "s-new", position, keep=pull_module.KEEP_PULLED)
    assert pulled(tmp_path, "s5") == position and pulled(tmp_path, "s6") is None
    assert len(json.loads((tmp_path / pull_module.PULLED_FILE).read_text())) == pull_module.KEEP_PULLED
    assert len(json.loads((tmp_path / pull_module.ARRIVED_FILE).read_text())) == pull_module.KEEP_PULLED + 5


def test_a_session_with_no_grant_waits_and_the_lease_clients_file_gives_one(rig):
    grants = rig.tmp / "grants.json"
    rig.loop._leases = granted(grants)
    _begin(rig)
    rig.run(20)
    assert rig.pushes() == []
    grants.write_text(json.dumps({SID: _granted("ci-box", 4)(SID)}))
    rig.run(400)                        # the next sweep offers it again
    assert rig.central.position(SID)["epoch"] == 4 and rig.same()
    other = granted(grants, single_writer("ci-box", "test-1", KEYS["test-1"]))("a-session-with-no-lease")
    assert other is not None and other["epoch"] == 1


def test_the_loop_process_takes_the_grants_file_in_place_of_single_writer(rig):
    for wrong in ({"single_writer": False}, {"single_writer": False, "grants": ""}):
        with pytest.raises(ValueError, match="single_writer"):
            _loop(json.loads(_config(rig.tmp, "http://127.0.0.1:9", [rig.host.home], **wrong).read_text()), [rig.host.home])
    grants = rig.tmp / "grants.json"
    grants.write_text(json.dumps({SID: _granted("ci-box", 7)(SID)}))
    config = json.loads(_config(rig.tmp, "http://127.0.0.1:9", [rig.host.home], single_writer=False,
                                grants=str(grants)).read_text())
    loop, state = _loop(config, [rig.host.home])
    try:
        assert loop._leases(SID)["epoch"] == 7 and loop._leases("another") is None
    finally:
        loop.close()
        state.close()


def test_arrive_reads_the_copy_again_after_it_waited_for_unsent_rows(tmp_path, monkeypatch):
    """34119e62953b: the rows the loop sent during the wait may be in the copy itself; the copy read before is stale."""
    from fabric.sync import pull
    copies, pulled = [{"n": 1}, {"n": 2}], []

    def pull_session(_home, copy, **_options):
        if not pulled:
            pulled.append("refused")
            raise pull.UnpushedRows("unsent")
        pulled.append(copy)
    monkeypatch.setattr(pull, "pull_session", pull_session)
    monkeypatch.setattr(pull.time, "sleep", lambda _s: None)
    assert pull.arrive(tmp_path, SID, 2, lambda _sid: copies.pop(0), profile_name="default")
    assert pulled == ["refused", {"n": 2}]


def test_a_copy_read_before_the_loop_sent_this_homes_last_rows_is_read_again_not_imported(rig, monkeypatch):
    """1c8dd56a4b51: the copy was read before the pull took the home's lock. Rows the loop sent in between were
    acknowledged by then, so the pull replaced them with a copy that lacked them."""
    _begin(rig)
    rig.run(1)
    seed_messages(rig.host.store, SID, said("user", "written here, not sent yet"))
    reads = []

    def read(_sid):
        reads.append(_pulled_copy(rig))
        if len(reads) == 1:
            rig.run(20)         # the loop sends the row between this read and the pull's lock
        return reads[-1]
    monkeypatch.setattr(pull_module.time, "sleep", lambda _s: None)
    assert arrive(rig.host.home, SID, 3, read, profile_name="default") is True
    assert len(reads) == 2 and rig.host.rows()[-1]["content"] == "written here, not sent yet"


# ---- the summary tree and the carry hook

def _tree(messages, nodes, **files):
    return {"v": 1, "session_id": SID, "lifecycle": {"frontier": messages}, "files": files,
            "messages": [{"store_id": 10 + i, "content": f"row {i} " + "y" * 50} for i in range(messages)],
            "nodes": [{"node_id": 5 + i, "summary": f"node {i}"} for i in range(nodes)]}


def test_the_summary_tree_follows_a_compaction_and_only_its_new_rows_go(rig):
    trees = [_tree(3, 1)]
    rig.source.tree = lambda _sid: trees[-1]
    _begin(rig)
    rig.run(1)
    held = lambda: {name: value for name, value in trees[-1].items() if name not in ("v", "session_id")}
    copied = lambda: {name: value for name, value in rig.central.export_session(SID)["lcm"].items()
                      if name not in ("whole", "session_id")}
    assert copied() == held()
    trees.append(_tree(6, 2, **{"big.json": {"content": "z"}}))
    seed_messages(rig.host.store, SID, said("assistant", "no compaction yet"))
    rig.run(15)
    assert "lcm" not in rig.pushes()[-1][0]["session_export"]
    _compact(rig)
    rig.run(15)
    piece = rig.pushes()[-1][0]["session_export"]["lcm"]
    assert (piece["whole"], len(piece["messages"]), len(piece["nodes"])) == (False, 3, 1) and copied() == held()
    trees.append(_tree(6, 2))
    trees[-1]["messages"][0]["content"] = "externalized since"
    _compact(rig)
    rig.run(15)
    assert rig.pushes()[-1][0]["session_export"]["lcm"]["whole"] and copied() == held()


def test_a_compaction_while_a_big_tree_is_on_its_way_sends_the_newer_tree(rig):
    trees = [_tree(40, 2)]
    rig.stop()
    rig.tree, rig.options = lambda _sid: trees[-1], {"chunk_bytes": 1000}
    rig.start()
    _begin(rig)
    rig.run(1)
    assert 0 < len(rig.central.export_session(SID)["lcm"]["messages"]) < 40
    trees.append(_tree(44, 3))
    _compact(rig)
    rig.run(40)
    held = rig.central.export_session(SID)["lcm"]
    assert (held["messages"], held["nodes"]) == (trees[-1]["messages"], trees[-1]["nodes"]) and rig.same()


def test_a_tree_that_could_not_be_read_or_sent_is_owed_until_it_is_there(rig, caplog):
    tree, broken = _tree(40, 2), [True]

    def read(_sid):
        if broken[0]:
            raise PermissionError("not now")
        return tree
    rig.stop()
    rig.tree, rig.options = read, {"chunk_bytes": 1000}
    rig.start()
    _begin(rig)
    rig.run(400)                        # the rows go at once; the sweep tries the tree again, and sends nothing without it
    assert rig.same() and len(rig.pushes()) == 1 and caplog.text.count("cannot be sent yet") == 2
    assert rig.loop.counts()[0]["behind"] == 1
    # c737c90b5a9a: the rows are in the copy and its tree is not, so nothing is acknowledged to a pull or a move.
    assert rig.central.position(SID)["version"] and pull_module._acked(rig.host.home, SID) == 0
    broken[0], send = False, rig.send

    def one_piece(name, args, size):    # a tree-only batch after the first piece is not let in
        if name == "push" and args["after_version"] and len(rig.pushes()) >= 2:
            raise urllib.error.HTTPError("", 413, "too large", None, None)
        return send(name, args, size)
    rig.loop._send = one_piece
    assert rig.loop.drain() and rig.loop.counts()[0]["behind"] == 1
    rig.loop._send = send
    assert rig.loop.drain() and rig.loop.counts()[0]["behind"] == 0
    assert rig.central.export_session(SID)["lcm"]["messages"] == tree["messages"]
    assert pull_module._acked(rig.host.home, SID) == rig.central.position(SID)["version"]


def test_a_tail_is_not_acknowledged_while_this_store_has_a_tree_the_copy_never_got(rig):
    """42ee0e54a41f; model `tail-acked-without-tree` (card t_f608c341): a tail carries rows only, and filing one
    dropped the owed tree, so the version was acknowledged and a pull here could replace the only copy of it."""
    trees = [None]
    rig.source.tree = lambda _sid: trees[-1]
    _begin(rig)
    rig.run(1)
    acknowledged = pull_module._acked(rig.host.home, SID)
    assert acknowledged == rig.central.position(SID)["version"]
    taken = dict(rig.pushes()[0][0], host="gpu-box", epoch=2, base_epoch=1, prev_hash="",
                 base_version=rig.central.position(SID)["version"], grant=dict(_granted("gpu-box", 2)(SID)))
    assert rig.central.push(taken)["result"] == "applied"           # the session moved; this computer was silent

    trees.append(_tree(3, 1))                                       # what it compacted before it noticed
    _compact(rig)
    rig.run(20)
    assert rig.central.tails()                                      # the rows are filed; the tree is in no copy
    assert pull_module._acked(rig.host.home, SID) in (0, acknowledged)
    with pytest.raises(UnpushedRows):
        arrive(rig.host.home, SID, 3, lambda _sid: _pulled_copy(rig), profile_name="default", wait_s=0.0)
    assert rig.host.rows()[-1]["content"] == "summary"              # nothing here was replaced


def test_a_tail_of_a_store_with_no_tree_is_acknowledged(rig):
    """The other side of 42ee0e54a41f: with no tree to lose, the tail is all there is and a return is not held."""
    _begin(rig)
    rig.run(1)
    acknowledged = pull_module._acked(rig.host.home, SID)
    taken = dict(rig.pushes()[0][0], host="gpu-box", epoch=2, base_epoch=1, prev_hash="",
                 base_version=rig.central.position(SID)["version"], grant=dict(_granted("gpu-box", 2)(SID)))
    assert rig.central.push(taken)["result"] == "applied"
    _compact(rig)                                                   # a compaction, in a home with no summary tree
    rig.run(20)
    assert rig.central.tails() and pull_module._acked(rig.host.home, SID) > acknowledged
    assert arrive(rig.host.home, SID, 3, lambda _sid: _pulled_copy(rig), profile_name="default", wait_s=0.0) is True


def test_an_lcm_store_made_while_the_loop_runs_is_read(rig):
    (rig.tmp / "alias").symlink_to(rig.host.home)
    source = _source(rig.tmp / "alias")
    assert source.name == str(rig.host.home.resolve()) and source.tree(SID) is None
    with sqlite3.connect(rig.host.home / "lcm.db") as conn:
        conn.executescript("CREATE TABLE messages (store_id INTEGER, session_id TEXT, content TEXT, tool_calls TEXT);"
                           "CREATE TABLE summary_nodes (node_id INTEGER, session_id TEXT);"
                           "CREATE TABLE lcm_lifecycle_state (current_session_id TEXT);")
        conn.execute("INSERT INTO summary_nodes VALUES (7, ?)", (SID,))
    assert [node["node_id"] for node in source.tree(SID)["nodes"]] == [7]


def test_a_big_tree_goes_in_pieces_and_one_that_cannot_be_read_does_not_stop_the_rows(rig):
    tree, sent, got, done = _tree(40, 9, **{"a.json": {"c": 1}}), None, {"messages": [], "nodes": [], "files": {}}, False
    pieces = 0
    while not done:
        piece, sent, done = next_piece(tree, sent, 600)
        assert piece["whole"] == (pieces == 0) and (piece["lifecycle"] is not None) == done
        got["messages"] += piece["messages"]
        got["nodes"] += piece["nodes"]
        got["files"].update(piece["files"])
        pieces += 1
    assert pieces > 3 and got == {name: tree[name] for name in got}
    assert next_piece(tree, sent, 600)[0] is None

    def encrypted(_sid):
        raise ValueError("its rows are encrypted with this home's key")
    rig.source.tree = encrypted
    _begin(rig)
    rig.run(1)
    assert rig.same()


def test_the_hook_runs_before_each_push_and_its_failure_does_not_stop_one(rig):
    manifest = json.loads((REPO / "fabric/contracts/vectors.json").read_text(encoding="utf-8"))[
        "shapes"]["carry_manifest"]["valid"]
    rig.stop()
    asked = []
    rig.options = {"before_push": lambda sid: asked.append(sid) or manifest}
    rig.start()
    _begin(rig)
    rig.run(1)
    assert asked == [SID] and rig.central.manifest(SID)["manifest"] == manifest
    rig.loop._before_push = lambda _sid: 1 / 0
    seed_messages(rig.host.store, SID, said("assistant", "a2"))
    rig.run(1)
    assert rig.same() and rig.central.manifest(SID)["manifest"]["trees"] == []


# ---- the store: prepared on request, then only read

def test_a_store_nobody_prepared_has_no_stamp_and_is_refused(tmp_path):
    host = Computer(tmp_path / "home", prepared=False)
    try:
        with sqlite3.connect(host.db) as conn:
            assert conn.execute("SELECT name FROM sqlite_schema WHERE name GLOB 'session_copy*'").fetchall() == []
        with pytest.raises(PermanentStoreError, match="not prepared"):
            Source("home", SQLiteProfileRepairAdmin(host.db)).reader  # noqa: B018
        seed_session(host.store, SID, "cli")
        seed_messages(host.store, SID, said("user", "older than the stamps"))
        admin = SQLiteProfileRepairAdmin(host.db, read_only=False)
        assert admin.prepare_session_copy() and not admin.prepare_session_copy()
        with admin.session_copy_reader() as reader:
            first = reader.session_delta(SID, after=0)
        assert (first.held, first.new, first.complete) == (0, 1, True)
        host.sql("DROP TRIGGER session_copy_message_update")        # an interrupted rebuild of the table
        host.sql('CREATE TRIGGER "session_copy_a ""b""" AFTER INSERT ON sessions BEGIN SELECT 1; END')
        with pytest.raises(PermanentStoreError):
            Source("home", SQLiteProfileRepairAdmin(host.db)).reader  # noqa: B018
        assert admin.prepare_session_copy()
        with admin.session_copy_reader() as reader:                 # every version is above the ones it gave before
            again = reader.session_delta(SID, after=first.version)
        assert (again.held, again.new) == (0, 1)
        assert admin.prepare_session_copy(remove=True) and not admin.prepare_session_copy(remove=True)
        seed_messages(host.store, SID, said("assistant", "and the store still takes writes"))
    finally:
        host.backend.close()


def test_new_triggers_go_on_from_the_stamps_and_a_new_format_starts_over(rig, monkeypatch):
    """What the differential test's ``new_triggers`` cannot tell apart: whether the versions were kept."""
    _begin(rig)
    admin, marks = SQLiteProfileRepairAdmin(rig.host.db, read_only=False), lambda: rig.source.reader.marks
    rig.run(1)
    before = marks()
    monkeypatch.setattr(session_copy, "_TRIGGERS", {
        name: sql.replace("BEGIN", "BEGIN -- worded anew\n", 1) for name, sql in session_copy._TRIGGERS.items()})
    with pytest.raises(PermanentStoreError, match="not prepared"):
        rig.source.reader.session_versions()            # until the operator prepares it
    assert admin.prepare_session_copy() and not admin.prepare_session_copy()
    rig.source.reader.session_versions()
    assert marks() == before
    monkeypatch.setattr(session_copy, "_FORMAT", session_copy._FORMAT + 1)
    assert admin.prepare_session_copy() and not admin.prepare_session_copy()
    with pytest.raises(SessionCopyWentBack):
        rig.source.reader.session_versions()


@pytest.mark.platforms("posix")
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root writes through file modes")
def test_the_loop_reads_a_store_it_has_no_right_to_write(rig):
    """The store's folder and files are read-only to the loop, as on a read-only mount; the gateway's open handle is
    what still writes it."""
    _begin(rig)
    files = [path for path in rig.host.home.iterdir() if path.name.startswith("state.db")]
    try:
        for path in files:
            path.chmod(0o444)
        rig.host.home.chmod(0o555)
        with pytest.raises(sqlite3.OperationalError):
            sqlite3.connect(rig.host.db).execute("CREATE TABLE t (x)")
        rig.run(1)
        assert len(rig.copy()) == 2
        assert sorted(path.name for path in rig.host.home.iterdir() if path in files) == sorted(p.name for p in files)
    finally:
        rig.host.home.chmod(0o755)
        for path in files:
            path.chmod(0o644)
    assert rig.same()


# ---- the commands

@pytest.mark.parametrize("name, default", (("LCM_DATABASE_PATH", "lcm.db"),
                                           ("LCM_LARGE_OUTPUT_EXTERNALIZATION_PATH", "lcm-large-outputs")))
def test_a_home_with_its_summary_store_elsewhere_is_refused(rig, monkeypatch, capsys, name, default):
    config, env = _config(rig.tmp, "http://127.0.0.1:9", [rig.host.home]), rig.host.home / ".env"
    env.write_text(f"{name}={rig.host.home / default}\n")
    assert _source(rig.host.home)                       # the default, spelled out
    env.write_text(f"A_SECRET=s3cret\nexport {name}='/srv/elsewhere'\n")
    for verb in ("run", "seed"):
        assert main([verb, "--config", str(config)]) == 2
        said_so = capsys.readouterr().err
        assert f"{name} is set" in said_so and "s3cret" not in said_so
    env.unlink()
    monkeypatch.setenv(name, "/srv/elsewhere")
    assert main(["run", "--config", str(config)]) == 2


def _config(tmp_path, url, homes, **changed):
    keys = tmp_path / "keys.json"
    keys.write_text(json.dumps({"test-1": KEYS["test-1"].hex()}))
    config = {"enabled": True, "host": "ci-box", "receiver": url, "keys": str(keys), "state": str(tmp_path / "s.db"),
              "homes": [str(home) for home in homes], "single_writer": True, **changed}
    path = tmp_path / "session-sync.json"
    path.write_text(json.dumps(config))
    return path


@pytest.mark.parametrize("verb", ("run", "seed"))
def test_a_home_that_is_not_prepared_is_refused_at_the_start(rig, capsys, verb):
    other = Computer(rig.tmp / "other", prepared=False)
    try:
        config = _config(rig.tmp, "http://127.0.0.1:9", [rig.host.home, other.home])
        assert main([verb, "--config", str(config)]) == 1
        assert f"{other.db} is not prepared" in capsys.readouterr().err and not (rig.tmp / "s.db").exists()
    finally:
        other.backend.close()


@pytest.mark.parametrize("name", ("state.db", "lcm.db"))
def test_a_state_file_that_is_a_store_is_refused_before_it_is_touched(rig, capsys, name):
    (rig.tmp / "alias").symlink_to(rig.host.home)
    (rig.host.home / "lcm.db").symlink_to(rig.tmp / "elsewhere.db")     # to a file LCM has yet to make
    config = _config(rig.tmp, "http://127.0.0.1:9", [rig.host.home], state=str(rig.tmp / "alias" / name))
    for verb in ("run", "seed"):
        assert main([verb, "--config", str(config)]) == 2 and '"state" names' in capsys.readouterr().err
    with closing(sqlite3.connect(rig.host.db)) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_schema WHERE name IN ('sent', 'stores')").fetchall() == []
    assert not (rig.host.home / "lcm.db").exists()


def test_switched_off_it_opens_nothing_and_calls_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("fabric.sync.__main__._loop", lambda *_: pytest.fail("the loop was built"))
    assert main(["run", "--config", str(tmp_path / "absent.json")]) == 0
    for enabled in (False, "true", None):
        config = _config(tmp_path, "http://127.0.0.1:9", [tmp_path / "home"], enabled=enabled)
        assert main(["run", "--config", str(config)]) == 0
    assert capsys.readouterr().out.count("switched off") == 4 and not (tmp_path / "s.db").exists()


def test_the_seed_of_three_stores_is_stopped_resumed_and_ends_with_equal_counts(tmp_path, capsys):
    central = CentralStore(tmp_path / "central.db", KEYS)
    hosts = [Computer(tmp_path / f"home{n}", prepared=False) for n in range(3)]
    server = listen(central, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    push, left = central.push, [4]

    def push_four(batch):
        left[0] -= 1
        if left[0] < 0:
            raise ConnectionAbortedError("the receiver goes away")
        return push(batch)
    try:
        for n, host in enumerate(hosts):
            for s in range(3):
                seed_session(host.store, f"s{n}{s}", "cli")
                seed_messages(host.store, f"s{n}{s}", *(said("user", f"m{i}") for i in range(n + s + 1)))
            assert main(["prepare", "--home", str(host.home)]) == 0
        url = f"http://127.0.0.1:{server.server_address[1]}"
        config = _config(tmp_path, url, [host.home for host in hosts])

        def copy(session):      # through the door: the store has one connection and the server's thread uses it
            return call(url, "session", {"session_id": session}, "test-1", KEYS["test-1"])["messages"]
        central.push = push_four
        assert main(["seed", "--config", str(config)]) == 1
        central.push = push
        capsys.readouterr()
        assert main(["seed", "--config", str(config)]) == 0
        counts = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert [(c["sessions"], c["rows"], c["copied_sessions"], c["copied_rows"], c["behind"]) for c in counts] == [
            (3, 6, 3, 6, 0), (3, 9, 3, 9, 0), (3, 12, 3, 12, 0)]
        for n, host in enumerate(hosts):
            assert copy(f"s{n}2") == host.rows(f"s{n}2")

        # The loop as a process goes on from the seed, and a killed one is replaced by the next.
        env = {**os.environ, "PYTHONPATH": str(REPO)}
        for text in ("first", "second"):
            process = subprocess.Popen([sys.executable, "-m", "fabric.sync", "run", "--config", str(config)], env=env,
                                       cwd=tmp_path, stderr=subprocess.DEVNULL)
            try:
                seed_messages(hosts[0].store, "s00", said("assistant", text))
                deadline = time.monotonic() + 20
                while len(copy("s00")) < len(hosts[0].rows("s00")):
                    assert time.monotonic() < deadline
                    time.sleep(0.05)
            finally:
                process.kill()
                process.wait(10)
        assert copy("s00") == hosts[0].rows("s00") and call(
            url, "tails", {}, "test-1", KEYS["test-1"]) == []
    finally:
        server.shutdown()
        server.server_close()
        central.close()
        for host in hosts:
            host.backend.close()
