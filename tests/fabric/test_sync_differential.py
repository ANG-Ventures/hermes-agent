"""The sync loop against everything a store and a receiver do to it (card t_5a2fe582): a random run of writes, faults,
restarts and restores on two real stores, and then the copy is the store, row for row.

A failure prints the run's seed and steps. That seed alone, or many more: ``python -m
tests.fabric.test_sync_differential FIRST LAST``.
"""
from __future__ import annotations

import json
import os
import random
import shutil
import sqlite3
import sys
import tempfile
import types
import urllib.error
from contextlib import closing
from pathlib import Path

import pytest

from fabric.contracts import wire
from fabric.receiver import CentralStore
from fabric.sync import SyncLoop, SyncState, single_writer
from fabric.sync.__main__ import _source
from persistence import PersistenceError
from persistence.conversation.usage import TokenCounts
from persistence.sqlite.admin import SQLiteProfileRepairAdmin, session_copy
from tests.fabric.test_sync_loop import KEYS, Computer, NewMessage, _granted, said
from tests.fixtures.storage_seed import seed_messages, seed_session

SEEDS, BLOCK = 200, 25
_LCM = """CREATE TABLE messages (store_id INTEGER PRIMARY KEY, session_id TEXT, content TEXT, tool_calls TEXT);
CREATE TABLE summary_nodes (node_id INTEGER PRIMARY KEY, session_id TEXT, summary TEXT);
CREATE TABLE lcm_lifecycle_state (current_session_id TEXT PRIMARY KEY, frontier INTEGER);"""
#: Each run draws its steps from the plain ones and a few of the others, so that a rare pair meets often enough.
PLAIN = ("append", "append", "append", "edit", "compact", "compact", "usage", "title", "ticks", "ticks", "ticks", "seed")
RARE = ("delete", "evict", "restart", "respelled", "restore", "prepare_again", "silent", "lost", "too_big",
        "receiver_loses", "receiver_restored", "tree_broken", "choke", "moved", "rewritten", "profile_moved",
        "usage_deleted", "usage_moved", "renumbered", "trigger_lost", "new_triggers")
_TRIGGERS = session_copy._TRIGGERS


def _copy_db(source: Path, target: Path) -> None:
    """Put *source*'s content into the file at *target*, under whoever has it open."""
    with closing(sqlite3.connect(source)) as from_, closing(sqlite3.connect(target)) as to:
        from_.backup(to)


class Home(Computer):
    """A session host whose store goes back to its first state for each run, with the summary store beside it."""

    def __init__(self, home: Path):
        super().__init__(home)
        self.conn = None        # the test's own, kept open: the schema takes a while to read
        self.lcm, self.first = home / "lcm.db", home.with_suffix(".first")
        _copy_db(self.db, self.first)

    def begin(self, names):
        self.sessions = names
        self.saved = None
        self.lcm.unlink(missing_ok=True)
        _copy_db(self.first, self.db)

    def sql(self, statement, *args):
        if self.conn is None:
            self.conn = sqlite3.connect(self.db, timeout=10, isolation_level=None)
            self.conn.row_factory = sqlite3.Row
        return self.conn.execute(statement, args).fetchall()

    def close(self):
        self.backend.close()
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def ids(self):
        return [row[0] for row in self.sql("SELECT id FROM sessions ORDER BY id")]

    def exported(self, session):
        """What the copy must hold of *session*, read past the loop's own reader."""
        one, usage, rows = ([wire.row_to_wire(dict(row)) for row in self.sql(
            f"SELECT * FROM {table} WHERE {column} = ? ORDER BY {order}", session)] for table, column, order in (
                ("sessions", "id", "id"), ("session_model_usage", "session_id", "rowid"), ("messages", "session_id", "id")))
        return one[0], usage, rows

    def tree(self, session):
        if not self.lcm.is_file():
            return None
        with closing(sqlite3.connect(self.lcm)) as conn:
            conn.row_factory = sqlite3.Row
            nodes, messages, lifecycle = ([dict(row) for row in conn.execute(
                f"SELECT * FROM {table} WHERE {column} = ? ORDER BY 1", (session,))] for table, column in (
                    ("summary_nodes", "session_id"), ("messages", "session_id"),
                    ("lcm_lifecycle_state", "current_session_id")))
        return (messages, nodes, lifecycle[0]) if nodes else None

    def tree_broken(self, broken):
        if self.lcm.is_file():
            with closing(sqlite3.connect(self.lcm)) as conn:
                there = conn.execute("SELECT 1 FROM sqlite_schema WHERE name = 'summary_nodes'").fetchone() is not None
                if there == broken:
                    conn.execute("ALTER TABLE {} RENAME TO {}".format(
                        *(("summary_nodes", "gone") if broken else ("gone", "summary_nodes"))))


class Run:
    def __init__(self, seed: int, folder: Path, homes: list[Home], monkeypatch):
        self.random, self.folder, self.homes, self.steps = random.Random(seed), folder, homes, []
        self.now, self.serial = 1000.0, 0
        self.chunk = self.random.choice((500, 2000, 8 << 20))
        # The stores' clock stands nearly still, as it does for a store with many rows: versions of two preparations
        # overlap.
        monkeypatch.setattr(session_copy, "time", types.SimpleNamespace(
            time_ns=lambda: (1_800_000_000_000 + int(self.now) // 100) * 1_000_000))
        self.patch = monkeypatch
        monkeypatch.setattr(session_copy, "_TRIGGERS", _TRIGGERS)
        self.fail, self.fail_after, self.fail_left, self.choked = None, 0, 0, None
        self.lossy = False          # a step that may rightly file a tail was taken
        self.excused = set()        # the sessions a whole copy may be sent of although the receiver holds one
        self.unasked = False        # the receiver lost something since the loop's start, which is when it asks
        self.moved = {}             # session -> the copy another computer left, which must not be touched
        self.kept = {}              # session -> (the home a profile repair moved it to, the tree the copy held then)
        self.copy_of = {}           # session -> the home its copy was read in, and the one the copy's tree was
        self.undone = set()         # the rows the copy held of a store when that store was put back
        self.unstamped = None       # the home whose store lost a trigger
        self.central_path = folder / "central.db"
        self.central, self.central_saved = CentralStore(self.central_path, KEYS), None
        for number, home in enumerate(homes):
            home.begin([f"h{number}s{n}" for n in range(self.random.choice((1, 2)))])
            if number == 0:
                assert not SQLiteProfileRepairAdmin(home.db, read_only=False).prepare_session_copy()
        self.leases = single_writer("ci-box", "test-1", KEYS["test-1"])
        self.start()

    # ---- the loop and its receiver

    def start(self, respelled=False):
        self.state = SyncState(self.folder / "sync.db")
        paths = [Path(os.path.relpath(home.home)) if respelled else home.home for home in self.homes]
        self.sources = [_source(path) for path in paths]
        self.loop = SyncLoop(self.sources, self.state, self.send, self.lease, clock=lambda: self.now,
                             chunk_bytes=self.chunk, answers=self.answers)
        self.unasked, self.running = False, True

    def stop(self):
        self.running = False
        self.loop.close()
        self.state.close()

    def lease(self, session):
        return _granted("ci-box", 3)(session) if session in self.moved else self.leases(session)

    def answers(self):
        """The loop's ask whether a receiver that gave no answer answers again, through ``send`` as its pushes go."""
        try:
            self.send("position", {"session_id": ""}, 0)
        except urllib.error.HTTPError:
            return True
        except OSError:
            return False
        return True

    def send(self, name, args, size):
        args = json.loads(json.dumps(args))
        session = args["session_id"]
        if session == self.choked:
            raise TimeoutError("no answer")
        fail = self.fail if self.fail_left > 0 and (name == "push" or self.fail == "silent") else None
        if fail and self.fail_after:
            self.fail_after, fail = self.fail_after - 1, None
        elif fail:
            self.fail_left -= 1
        if fail == "silent":
            raise ConnectionRefusedError("no receiver")
        if fail == "too_big":
            raise urllib.error.HTTPError("", 413, "too large", None, None)
        if name == "position":
            return self.central.position(session)
        if name == "session":
            return self.central.export_session(session)
        assert self.unstamped is None or session not in self.unstamped.ids(), \
            f"{session} is sent from a store that does not stamp every write"
        held = self.central.position(session)
        assert args["after_version"] or held is None or held["version"] == 0 or session in self.excused, \
            f"{session} is sent whole again for no reason"
        answer = self.central.push(args)
        assert answer["result"] != "refused", answer
        home = self.state.get(session).home
        if (args["session_export"].get("lcm") or {}).get("messages"):
            self.copy_of[session] = home, home
            if session in self.kept:
                self.kept[session] = self.kept[session][0], None        # the new home has a tree of its own
        elif self.copy_of.get(session, ("",))[0] != home:
            self.copy_of[session] = home, ""
        if fail == "lost":
            raise TimeoutError("the answer never came")
        return answer

    def ticks(self, count, step=5.0):
        for _ in range(count):
            if self.running:
                self.loop.tick()
            self.now += step

    # ---- the steps

    def step(self, name):
        self.steps.append(name)
        getattr(self, "do_" + name)()

    def pick(self):
        """A home, and one of its sessions that is there; the session is made when it is not."""
        home = self.random.choice(self.homes)
        session = self.random.choice(home.sessions)
        if session not in home.ids():
            seed_session(home.store, session, "cli", system_prompt=f"prompt {session}")
            self.do_append(home, session)
        self.steps[-1] += f" {session}"
        return home, session

    def do_append(self, home=None, session=None):
        if home is None:
            home, session = self.pick()
        for _ in range(self.random.choice((1, 1, 2, 5))):
            self.serial += 1
            text = f"m{self.serial} " + "x" * self.random.choice((3, 200, 900))
            seed_messages(home.store, session, said(self.random.choice(("user", "assistant")), text))

    def row(self, home, session):
        return self.random.choice([row[0] for row in home.sql(
            "SELECT id FROM messages WHERE session_id = ? ORDER BY id", session)] or [0])

    def do_edit(self, home=None, session=None):
        if home is None:
            home, session = self.pick()
        self.serial += 1
        home.sql("UPDATE messages SET content = ? WHERE id = ?", f"edit {self.serial}", self.row(home, session))

    def do_compact(self, home=None, session=None):
        if home is None:
            home, session = self.pick()
        self.serial += 20
        fresh = not home.lcm.is_file()
        with closing(sqlite3.connect(home.lcm)) as conn, conn:      # the engine writes its nodes first
            if fresh:
                conn.executescript(_LCM)
            broken = conn.execute("SELECT 1 FROM sqlite_schema WHERE name = 'gone'").fetchone()
            conn.executemany("INSERT INTO messages VALUES (?, ?, ?, NULL)", [
                (self.serial + n, session, f"raw {self.serial + n} " + "y" * 200) for n in range(self.random.choice((1, 5, 12)))])
            conn.execute(f"INSERT INTO {'gone' if broken else 'summary_nodes'} VALUES (?, ?, ?)",
                         (self.serial, session, f"node {self.serial}"))
            conn.execute("INSERT OR REPLACE INTO lcm_lifecycle_state VALUES (?, ?)", (session, self.serial))
            if self.random.random() < 0.2:
                conn.execute("UPDATE messages SET content = 'moved to a file' WHERE store_id = "
                             "(SELECT MIN(store_id) FROM messages WHERE session_id = ?)", (session,))
        home.store.messages.compact(session, [NewMessage.from_live(said("user", f"summary {self.serial}", _compressed_summary=True))], carried_tail_count=0)
        if self.random.random() < 0.3:
            self.steps[-1] += " and soon again"
            self.ticks(self.random.choice((1, 2)))
            self.do_compact(home, session)

    def do_usage(self, home=None, session=None):
        if home is None:
            home, session = self.pick()
        home.store.usage.record_auxiliary_usage(session, "title", model="m", tokens=TokenCounts(input_tokens=7))

    def do_title(self):
        home, session = self.pick()
        self.serial += 1
        home.store.sessions.set_title(session, f"title {self.serial}")

    def do_ticks(self):
        self.ticks(*self.random.choice(((1,), (2,), (4,), (25, 15.0))))

    def do_seed(self):
        """``seed`` says that everything is copied only when it is, also when the receiver refuses a batch of it."""
        if self.random.random() < 0.3:
            self._failing("too_big")
            self.steps[-1] += " refused"
        try:
            said_so = self.loop.drain() and not any(count["behind"] for count in self.loop.counts())
        except (OSError, PersistenceError):
            said_so = False
        if said_so:
            self.compare("seed reported success")

    def do_delete(self):
        home, session = self.pick()
        self.lossy = True
        self.excused.add(session)
        # Not a summary: that row is how the loop knows of a compaction.
        home.sql("DELETE FROM messages WHERE id = ? AND NOT COALESCE(_compressed_summary, 0)", self.row(home, session))

    def do_evict(self):
        home, session = self.pick()
        self.lossy = True
        home.store.sessions.delete(session, media_root=str(self.folder))
        self.serial += 1
        home.sessions[home.sessions.index(session)] = f"{session}-{self.serial}"     # the store retires an evicted id

    def do_restart(self, respelled=False):
        self.stop()
        self.start(respelled)

    def do_respelled(self):
        self.do_restart(respelled=True)

    def write_on(self, home, most):
        """What is done between a backup and its return, or after it."""
        for _ in range(self.random.randrange(1, most) if home.ids() else 0):
            step = self.random.choice(("append", "edit", "edit", "edit", "usage", "compact"))
            self.steps[-1] += f" +{step}"
            getattr(self, "do_" + step)(home, self.random.choice(home.ids()))

    def save(self, home):
        """A backup of a store and its summary store."""
        home.saved = home.home.with_suffix(".saved"), home.lcm.is_file()
        _copy_db(home.db, home.saved[0])
        if home.saved[1]:
            shutil.copy(home.lcm, home.home.with_suffix(".lcm-saved"))

    def goes_back(self, home):
        """The backup is about to be put back: what the copy holds by now is all that is left of the later writes."""
        self.lossy = True
        self.excused.update(home.sessions + home.ids())
        for session in home.ids():
            self.undone.update((session, *row) for row in self.central._conn.execute(
                "SELECT row_id, message_uid, version, row FROM copy_rows WHERE session_id = ? AND tail_id = 0", (session,)))

    def back(self, home):
        """The rest of the backup: the summary store, which at times cannot be read at first."""
        home.lcm.unlink(missing_ok=True)
        if home.saved[1]:
            shutil.copy(home.home.with_suffix(".lcm-saved"), home.lcm)
            home.tree_broken(self.random.random() < 0.3)

    def is_back(self, home):
        """A session that comes back to a store it was moved out of is in two: the copy, and its tree, are of either."""
        self.excused.update(home.ids())
        self.kept.update((session, (None, None)) for session in home.ids()
                         if self.kept.get(session, (home,))[0] is not home)

    def do_restore(self):
        """A backup is put back, with the loop running or not, and the store is written on from there."""
        home = self.random.choice(self.homes)
        if home.saved is None or self.random.random() < 0.5:
            self.save(home)
            self.write_on(home, 4)
            self.ticks(4, step=15.0)
        self.goes_back(home)
        stopped, how = self.random.random() < 0.4, self.random.random()
        self.steps[-1] += f" {home.home.name}" + " stopped" * stopped
        if stopped:
            self.stop()
        if how < 0.2:               # the file itself is replaced: the gateway must be down for that
            home.close()
            for suffix in ("-wal", "-shm"):
                Path(f"{home.db}{suffix}").unlink(missing_ok=True)
            os.replace(shutil.copy(home.saved[0], home.home.with_suffix(".new")), home.db)
            self.steps[-1] += " replaced"
        else:
            _copy_db(home.saved[0], home.db)
        self.back(home)
        if home.conn is None:
            if not stopped:
                self.ticks(5)       # the gateway refuses to start while anyone holds the old file's log
            home.open()
        self.is_back(home)
        self.admin(home).prepare_session_copy()     # the triggers may have changed since the backup
        self.write_on(home, 6)
        if stopped:
            self.start()

    def do_rewritten(self):
        """One backup is put back time and again, and the same row is edited first each time, at the same version."""
        home, _session = self.pick()
        if home.saved is None:
            self.save(home)
        self.goes_back(home)
        _copy_db(home.saved[0], home.db)
        self.back(home)
        self.is_back(home)
        self.admin(home).prepare_session_copy()
        if home.ids():
            self.serial += 1
            home.sql("UPDATE messages SET content = ? WHERE id = (SELECT MIN(id) FROM messages)", f"again {self.serial}")
        self.ticks(4, step=15.0)

    def do_profile_moved(self):
        """What ``sessions repair-profiles`` does with a session that is in the wrong profile's store. Its summary tree
        stays behind, so the one in the copy is the only one the session still has."""
        home, session = self.pick()
        other = self.homes[home is self.homes[0]]
        if session in self.moved or session in other.ids():
            return
        if self.random.random() < 0.7:
            self.do_compact(home, session)
            self.ticks(self.random.choice((1, 4)), step=15.0)
        self.lossy = True           # its rows get new ids, so the old ones are filed
        self.excused.add(session)
        self.serial += 1
        home.sessions[home.sessions.index(session)] = f"{session}-{self.serial}"
        other.sessions.append(session)
        payload = self.admin(home).export_session_for_move(session)
        assert self.admin(other).import_moved_session(payload, profile_name=other.home.name) == "imported"
        self.ticks(self.random.choice((0, 0, 3)))       # in both for a while
        assert self.admin(home).delete_moved_session(session)
        # Moved there and back before the loop noticed, it left its tree nowhere.
        back = self.copy_of.get(session) == (str(other.home.resolve()),) * 2
        self.kept[session] = other, None if back else self.copied_tree(self.central.export_session(session) or {})

    def do_usage_deleted(self):
        home, session = self.pick()
        self.do_usage(home, session)
        self.ticks(self.random.choice((0, 4)))
        home.sql("DELETE FROM session_model_usage WHERE session_id = ?", session)

    def do_usage_moved(self):
        home, session = self.pick()
        self.do_usage(home, session)
        self.ticks(self.random.choice((0, 4)))
        for other in [name for name in home.ids() if name != session][:1]:
            home.sql("UPDATE OR REPLACE session_model_usage SET session_id = ? WHERE session_id = ?", other, session)

    def do_renumbered(self):
        """A message gets another row id."""
        home, session = self.pick()
        self.lossy = True
        self.excused.add(session)
        home.sql("UPDATE messages SET id = (SELECT MAX(id) + 1 FROM messages) WHERE id = ?", self.row(home, session))

    def do_trigger_lost(self):
        """A rebuilt table lost its trigger under the running loop. Until the store is prepared again nothing of it is
        sent, whatever is written."""
        home, _session = self.pick()
        self.lossy = True
        self.excused.update(home.sessions + home.ids())
        gone = self.random.choice(sorted(_TRIGGERS))
        home.sql(f"DROP TRIGGER {gone}")
        self.steps[-1] += f" {gone}"
        self.unstamped = home
        self.write_on(home, 4)
        self.ticks(4)
        self.unstamped = None
        assert self.admin(home).prepare_session_copy()

    def do_new_triggers(self):
        """A release words the triggers anew. The operator prepares each store again, and nothing is copied twice."""
        self.stop()
        self.serial += 1
        self.patch.setattr(session_copy, "_TRIGGERS", {
            name: sql.replace("BEGIN", f"BEGIN /* {self.serial} */", 1) for name, sql in _TRIGGERS.items()})
        for home in self.homes:
            self.write_on(home, 3)
            assert self.admin(home).prepare_session_copy()
        self.start()

    @staticmethod
    def admin(home):
        return SQLiteProfileRepairAdmin(home.db, read_only=False)

    def do_prepare_again(self):
        home = self.random.choice(self.homes)
        self.lossy = True
        self.excused.update(home.sessions)
        admin = self.admin(home)
        running = self.random.random() < 0.5
        if not running:
            self.stop()
        admin.prepare_session_copy(remove=True)
        self.write_on(home, 4)      # what no stamp tells of
        admin.prepare_session_copy()
        if not running:
            self.start()

    def _failing(self, how):
        self.fail, self.fail_after, self.fail_left = how, self.random.choice((0, 0, 1, 2)), self.random.choice((1, 1, 2, 5))

    def do_silent(self):
        self._failing("silent")

    def do_lost(self):
        self._failing("lost")

    def do_too_big(self):
        self._failing("too_big")

    def do_receiver_loses(self):
        session = self.random.choice([name for home in self.homes for name in home.sessions])
        if session in self.moved:
            return
        for table in ("copy_sessions", "copy_lcm", "copy_rows", "copy_chain", "copy_manifests", "copy_tails"):
            self.central._conn.execute(f"DELETE FROM {table} WHERE session_id = ?", (session,))
        self.undone = {row for row in self.undone if row[0] != session}
        if session in self.kept:
            self.kept[session] = self.kept[session][0], None
        self.steps[-1] += f" {session}"
        self.unasked = True

    def do_receiver_restored(self):
        """The central store is backed up, or an earlier backup of it is put back."""
        if self.central_saved is None:
            self.central_saved = self.folder / "central.saved"
            with closing(sqlite3.connect(self.central_saved)) as to:
                self.central._conn.backup(to)
            return
        if self.moved:
            return
        with closing(sqlite3.connect(self.central_saved)) as from_:
            from_.backup(self.central._conn)
        self.unasked, self.undone = True, set()
        self.kept = {session: (home, tree and self.copied_tree(self.central.export_session(session) or {}))
                     for session, (home, tree) in self.kept.items()}
        self.excused.update(name for home in self.homes for name in home.sessions)

    def do_tree_broken(self):
        self.random.choice(self.homes).tree_broken(True)

    def do_choke(self):
        """One live session is never answered. The others get through."""
        if self.unasked:
            self.do_restart()
        home, self.choked = self.pick()
        self.fail_left = 0
        for one in self.homes:
            one.tree_broken(False)
        for _ in range(200):
            self.do_append(home, self.choked)
            self.ticks(1, step=16.0)
            if not self.wrong():
                break
        self.compare("while one session got no answer")
        self.choked = None
        self.settle()

    def do_moved(self):
        """Another computer took a session over and wrote to it; it is granted to this one again."""
        self.settle()
        session = next((name for home in self.homes for name in home.ids() if name not in self.moved), None)
        held = self.central.export_session(session) if session else None
        if not held or not held["messages"]:
            return
        position = held.pop("position")
        rows = [{"row_id": 1000 + n, "version": position["version"], "row": row}
                for n, row in enumerate([*held["messages"], held["messages"][0]])]     # one message in two rows
        answer = self.central.push({
            "v": wire.VERSION, "session_id": session, "host": "gpu-box", "epoch": 2, "base_epoch": 1,
            "base_version": position["version"], "prev_hash": "", "after_version": 0,
            "through_version": position["version"], "row_count": len(rows), "rows": rows,
            "session_export": {"session": held["session"]}, "grant": dict(_granted("gpu-box", 2)(session)),
            "manifest": {"v": wire.VERSION, "at_ms": 1_800_000_000_000, "trees": [], "files": [], "not_carried": []}})
        assert answer["result"] == "applied", answer
        self.moved[session] = self.central.export_session(session)
        self.undone = {row for row in self.undone if row[0] != session}
        self.do_restart()

    # ---- the end

    def wrong(self):
        """What of the copy is not the store's. A session that a restore brought back to the store it had been moved
        out of is in two of them: the copy is of either."""
        found = [f"{session}: touched, and it moved away" for session, held in self.moved.items()
                 if self.central.export_session(session) != held]
        differs = {}
        for home in self.homes:
            for session in home.ids():
                if session not in self.moved and session != self.choked:
                    differs.setdefault(session, []).append(self.differs(home, session))
        found += [homes[0] for homes in differs.values() if all(homes)]
        found += [f"{session}: a write the store lost in a restore is lost in the copy too: row {row_id} {row[:60]}"
                  for session, row_id, uid, version, row in sorted(self.undone) if not self.central._conn.execute(
                      "SELECT 1 FROM copy_rows WHERE session_id = ? AND row_id = ? AND message_uid = ? "
                      "AND (version > ? OR row = ?)", (session, row_id, uid, version, row)).fetchone()]
        return found

    @staticmethod
    def copied_tree(copy):
        held = copy.get("lcm")
        return held and (held["messages"], held["nodes"], held["lifecycle"])

    def differs(self, home, session):
        copy, (row, usage, messages) = self.central.export_session(session), home.exported(session)
        if copy is None:
            return f"{session}: not copied"
        held, tree = self.copied_tree(copy), home.tree(session)
        if tree is None and session in self.kept:
            moved_to, tree = self.kept[session]
            tree = tree if moved_to is home else held
        return "; ".join(f"{session}: {part} differs" for part, there, here in (
            ("rows", copy["messages"], messages), ("session", copy["session"], row), ("usage", copy["usage"], usage),
            ("system prompt", copy["system_prompt"], f"prompt {session}"),
            ("tree", held, tree)) if there != here)

    def compare(self, when):
        for home in self.homes:         # an unreadable tree is not a missing one
            broken = home.lcm.is_file() and closing(sqlite3.connect(home.lcm))
            if broken:
                with broken as conn:
                    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name = 'gone'").fetchone():
                        home.tree_broken(False)
        wrong = self.wrong()
        if wrong:
            raise AssertionError(f"{when}: {'; '.join(wrong)}")

    def settle(self):
        """The faults end; the loop, started again only if the receiver lost something, has two sweeps' time."""
        self.fail_left = 0
        for home in self.homes:
            home.tree_broken(False)
        if self.unasked:
            self.do_restart()
        self.ticks(45, step=15.0)
        for _ in range(100):            # a batch a tick, and the smallest are small
            if not self.wrong():
                break
            self.ticks(10, step=0.1)
        self.compare("two sweeps after the last step")

    def finish(self):
        self.settle()
        assert self.loop.drain()
        there = [session for home in self.homes for session in home.ids()]
        assert sum(count["behind"] for count in self.loop.counts()) == sum(
            session in self.moved or session in there[:n] for n, session in enumerate(there)), "seed's own count"
        assert self.lossy or self.moved or self.central.tails() == []


def run(seed, folder, homes, monkeypatch):
    one = Run(seed, folder, homes, monkeypatch)
    steps = PLAIN + tuple(one.random.sample(RARE, one.random.choice((2, 3, 4)))) * 3
    try:
        for _ in range(one.random.randrange(5, 25)):
            one.step(one.random.choice(steps))
        one.finish()
    except Exception as error:
        raise AssertionError(f"seed {seed}, chunks of {one.chunk}: {type(error).__name__}: {error}\nsteps: "
                             + ", ".join(one.steps)) from error
    finally:
        one.stop()
        one.central.close()


@pytest.fixture(scope="module")
def homes(tmp_path_factory):
    folder = tmp_path_factory.mktemp("homes")
    homes = [Home(folder / name) for name in ("first", "second")]
    yield homes
    for home in homes:
        home.close()


@pytest.mark.parametrize("first", range(0, SEEDS, BLOCK))
def test_the_copy_is_the_store_after_any_run(first, tmp_path, homes, monkeypatch):
    for seed in range(first, first + BLOCK):
        (folder := tmp_path / str(seed)).mkdir()
        run(seed, folder, homes, monkeypatch)


if __name__ == "__main__":
    first, last = map(int, sys.argv[1:3])
    with tempfile.TemporaryDirectory() as folder, pytest.MonkeyPatch.context() as patch:
        both, failed = [Home(Path(folder) / name) for name in ("first", "second")], 0
        for number in range(first, last):
            (place := Path(folder) / str(number)).mkdir()
            try:
                run(number, place, both, patch)
            except AssertionError as error:
                failed += 1
                print(error, flush=True)
            shutil.rmtree(place)
        print(f"{last - first} runs, {failed} failed")
