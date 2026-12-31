"""Independent expected inventory for explicitly opted-in Linear boards.

Lock order: board sync lock (when needed), SQLite write transaction, then
witness flock. Recovery takes only its stage lock and the witness flock, never
an execution DB lock. The witness is replaced and fsynced before a covered
SQLite statement can finish. Rollbacks may leave a conservative pending state.
"""
from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import logging
import os
import re
import sqlite3
import stat
import tempfile
import time
import uuid
from pathlib import Path

_log = logging.getLogger(__name__)


def _lock(path):
    from hermes_cli.kanban_linear_rebuild import board_sync_lock

    return board_sync_lock(str(path))

KEY = "recovery_checkpoint"
SUFFIX = ".linear-checkpoint.json"
TABLE = "kanban_linear_checkpoint_local"
PROOF = "kanban_linear_checkpoint_proof"
REMOVALS = "kanban_linear_checkpoint_retired_removals"
LINK_STAMPS = "kanban_linear_out_link_kind"
DOMAIN = "hermes.linear.recovery-checkpoint.v1"


class CheckpointError(ValueError):
    pass


def _require(ok, why):
    if not ok:
        raise CheckpointError(why)


def _json(obj):
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("ascii")


def scope(board, settings):
    return [board, *(settings[k] for k in ("workspace_id", "team_id", "namespace"))]


def _secure_io():
    return all(hasattr(os, flag) for flag in ('O_NOFOLLOW', 'O_NONBLOCK', 'O_DIRECTORY'))


# A bootstrap names the mapped cards it left out by identity only: [task id, issue id], sorted, at most
# EXCLUDED_MAX, no text and no execution data. A cold reader has no map, and a record's own status cannot say
# which cards are excluded (a card archived after its last send keeps an active status in its record).
EXCLUDED_MAX = 32
_TASK = re.compile(r"t_[0-9a-f]{4,64}")
_ISSUE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _excluded_ok(pairs):
    return (isinstance(pairs, list) and 1 <= len(pairs) <= EXCLUDED_MAX
            and all(isinstance(p, list) and len(p) == 2 and all(isinstance(x, str) for x in p)
                    and _TASK.fullmatch(p[0]) and _ISSUE.fullmatch(p[1]) for p in pairs)
            and all(a < b for a, b in zip(pairs, pairs[1:]))
            and len({p[0] for p in pairs}) == len({p[1] for p in pairs}) == len(pairs))


# The links the outbound side withholds as history (``kanban_linear_out.LINK_WITHHELD``; t_0a2d99f7): a count per kind
# and one digest over the sorted ``parent>child:kind`` keys, no ids. Absent: none. Only a clean witness carries it.
def _withheld_ok(held):
    from hermes_cli import kanban_db as kb

    return (isinstance(held, dict) and set(held) == {"kinds", "digest"} and isinstance(held["kinds"], dict)
            and held["kinds"] and set(held["kinds"]) <= set(kb.VALID_LINK_KINDS)
            and all(type(n) is int and n >= 1 for n in held["kinds"].values())
            and isinstance(held["digest"], str) and re.fullmatch(r"[0-9a-f]{64}", held["digest"]))


def withheld_count(obj):
    return sum(obj["withheld"]["kinds"].values()) if "withheld" in obj else 0


# t_21816ec3: the texts the send filter refuses, so Linear does not hold them. ``texts``: ``[card, field, code, sha256 of
# the local text]``, the field as ``linear-release-secret --field`` names it; ``codes``: how many per code; ``waiting``:
# per card whose own title or body is refused, the comment ids and link parents that wait behind it; ``issues``: the
# issue id of each such card Linear has confirmed, which a rebuild must find. Otherwise a cold rebuild ignores whatever
# Linear holds under one of these names and reports the name instead. Absent: none, and the witness reads and digests as
# before. Only a clean witness carries it, and only such a witness may pass the 4096-byte bound.
# Code from before the field refuses the witness and every write to its board, so it is written only where the board
# owner's ``kanban.linear.boards.<slug>`` has this same key ``true``. Without it a refused text keeps the checkpoint
# pending. Reading the field needs no switch.
TEXTS = "withheld_texts"
# t_e4777f23: the comments a split board keeps local (``kanban_linear_out.comments_past_cap``): how many per card and one
# digest over their ids. Absent: none. Only a clean witness carries it.
PAST_CAP = "comments_past_cap"
# t_721ce4c3: a board that is written all the time. Such a witness says what Linear held ``at`` one time, and what was
# sent to it since. ``at`` is never later than the last successful poll: what a person changed in Linear after it is
# unread. It names what the board had changed when it was written that is not in Linear: ``cards``, per card whether the
# card itself, how many comments and how many links; ``unread``, the names whose content in Linear is not known, which a
# rebuild ignores. A write on the board does not change what Linear holds, so it leaves the witness clean; before a flush sends,
# it is marked pending, until the end of that flush. Its digest is over the receipts of the read-backs, not over the
# rows: of a card that has changed since, the board has no copy of what Linear holds. Only a clean witness carries it.
# Code from before the field refuses the witness and every write to its board, so as with :data:`TEXTS` it is written
# only where the board's config has this same key ``true``.
AS_OF = "checkpoint_as_of"
# t_1e895c38: the texts Linear holds up to a mark, the rest withheld (:mod:`hermes_cli.kanban_linear_mask`):
# ``[card, field, sha256 of the local text, marks]``, the field as in :data:`TEXTS`. The rows carry the masked
# form. Absent: none. Written only where the board's config has this same key ``true``, as :data:`TEXTS` is.
MASKED = "masked_texts"
_CLEAN_ONLY = ("withheld", TEXTS, PAST_CAP, AS_OF, MASKED)
# t_3ef6fab5: the second bounds the cards of a board. A re-enrolment that the quota stops early names each one as changed
# and as unread, 38 bytes a card: with some withheld texts about 6,000 fill it. ``lo.SPLIT_MAX_CARDS`` is asked for at enrolment
# only and stays below that: a card that closes stays in scope, so an enrolled board goes on growing.
MAX_BYTES, TEXTS_MAX_BYTES = 4096, 262_144
_FIELD = re.compile(r"title|body|(?:comment|author|created_at):[1-9][0-9]{0,18}")
_CODE = re.compile(r"egress:[a-z_]+")
_HASH = re.compile(r"[0-9a-f]{64}")
STUB_TITLE = "[withheld: the send filter refuses this card's title or body]"


class Withheld:
    """The names in a witness's :data:`TEXTS` field (``None``: no names), for both sides of the comparison, and for a
    rebuild the ``unread`` ones of :data:`AS_OF`."""

    def __init__(self, held=None, as_of=None):
        held = held or {"texts": [], "waiting": {}, "issues": {}}
        self.waiting, self.issues = held["waiting"], held["issues"]
        self.by_card, self.stubs, self.comments = {}, set(), set()
        for card, field, code, _ in held["texts"]:
            self.by_card.setdefault(card, []).append([field, code])
            if field in ("title", "body"):
                self.stubs.add(card)
            else:
                self.comments.add(field.partition(":")[2])
        self.comments |= {str(c) for w in self.waiting.values() for c in w["comments"]}
        self.links = {f"{parent}>{card}" for card, w in self.waiting.items() for parent in w["links"]}
        unread = as_of["unread"] if as_of else {"cards": [], "comments": [], "links": []}
        self.unread_cards = set(unread["cards"])
        self.comments |= {str(c) for c in unread["comments"]}
        self.links |= set(unread["links"])

    def detail(self, card):
        """What the rebuilt ``card`` says about itself; None when nothing of it is withheld."""
        if card not in self.by_card:
            return None
        return {"texts": self.by_card[card], "stub": card in self.stubs,
                **self.waiting.get(card, {"comments": [], "links": []})}


def _texts_ok(held):
    from collections import Counter

    if not (isinstance(held, dict) and set(held) == {"codes", "texts", "waiting", "issues"}
            and isinstance(held["texts"], list) and held["texts"] and isinstance(held["waiting"], dict)
            and isinstance(held["issues"], dict)
            and all(isinstance(t, list) and len(t) == 4 and all(isinstance(x, str) for x in t)
                    and _TASK.fullmatch(t[0]) and _FIELD.fullmatch(t[1]) and _CODE.fullmatch(t[2])
                    and _HASH.fullmatch(t[3]) for t in held["texts"])
            and all(a[:2] < b[:2] for a, b in zip(held["texts"], held["texts"][1:]))
            and isinstance(held["codes"], dict) and all(type(n) is int for n in held["codes"].values())
            and held["codes"] == Counter(t[2] for t in held["texts"])):
        return False
    stubs = {t[0] for t in held["texts"] if t[1] in ("title", "body")}
    if not all(card in stubs and isinstance(iid, str) and _ISSUE.fullmatch(iid) for card, iid in held["issues"].items()):
        return False
    return all(card in stubs and isinstance(w, dict) and set(w) == {"comments", "links"}
               and isinstance(w["comments"], list) and isinstance(w["links"], list) and (w["comments"] or w["links"])
               and all(type(c) is int and c >= 1 for c in w["comments"]) and w["comments"] == sorted(set(w["comments"]))
               and all(isinstance(p, str) and _TASK.fullmatch(p) for p in w["links"])
               and w["links"] == sorted(set(w["links"])) for card, w in held["waiting"].items())


def _masked_ok(masked):
    return (isinstance(masked, list) and masked
            and all(isinstance(m, list) and len(m) == 4 and all(isinstance(x, str) for x in m[:3])
                    and _TASK.fullmatch(m[0]) and re.fullmatch(r"title|body|comment:[1-9][0-9]{0,18}", m[1])
                    and _HASH.fullmatch(m[2]) and type(m[3]) is int and m[3] >= 1 for m in masked)
            and all(a[:2] < b[:2] for a, b in itertools.pairwise(masked)))


def _past_cap_ok(past):
    return (isinstance(past, dict) and set(past) == {"cards", "digest"} and isinstance(past["cards"], dict)
            and past["cards"] and all(_TASK.fullmatch(card) and type(n) is int and n >= 1
                                      for card, n in past["cards"].items())
            and isinstance(past["digest"], str) and _HASH.fullmatch(past["digest"]))


def _as_of_ok(as_of):
    def increasing(names, ok):
        return isinstance(names, list) and all(map(ok, names)) and all(a < b for a, b in itertools.pairwise(names))

    def task(name):
        return isinstance(name, str) and _TASK.fullmatch(name)

    def count(n):
        return type(n) is int and n >= 0

    return (isinstance(as_of, dict) and set(as_of) == {"at", "cards", "unread"} and count(as_of["at"])
            and isinstance(as_of["cards"], dict) and all(
                task(card) and isinstance(n, list) and len(n) == 3 and all(map(count, n)) and any(n)
                for card, n in as_of["cards"].items())
            and isinstance(as_of["unread"], dict) and set(as_of["unread"]) == {"cards", "comments", "links"}
            and increasing(as_of["unread"]["cards"], task)
            and increasing(as_of["unread"]["comments"], lambda c: count(c) and c > 0)
            and increasing(as_of["unread"]["links"], lambda key: isinstance(key, str) and len(key.split(">")) == 2
                           and all(map(task, key.split(">")))))


def _size_ok(obj, size):
    return size <= (TEXTS_MAX_BYTES if isinstance(obj, dict) and obj.keys() & {TEXTS, PAST_CAP, AS_OF, MASKED}
                    else MAX_BYTES)


# Version 2 digests bind the informational record rows (status/priority). A version 1 witness, written before them,
# is read but never confirmed, published or rebuilt from: only an explicit bootstrap recertifies it as version 2.
FORMAT = 2
LEGACY_FORMAT = "checkpoint predates record rows (version 1); recertify with linear-sync --checkpoint-bootstrap"


def excluded_pairs(obj):
    return {tuple(p) for p in (obj or {}).get("excluded", ())}


def read(path):
    if not _secure_io():
        try:
            os.lstat(path)
        except FileNotFoundError:
            return None
        raise CheckpointError('secure checkpoint I/O unsupported')
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as f:
        _require(stat.S_ISREG(os.fstat(f.fileno()).st_mode), "checkpoint is not a regular file")
        data = f.read(TEXTS_MAX_BYTES + 1)
    _require(len(data) <= TEXTS_MAX_BYTES, "checkpoint exceeds its size bound")
    try:
        obj = json.loads(data)
    except (ValueError, UnicodeError) as exc:
        raise CheckpointError("invalid checkpoint") from exc
    _require(_size_ok(obj, len(data)), "checkpoint exceeds its size bound")
    _require(isinstance(obj, dict) and ("previous" not in obj or (
                 obj.get("state") == "pending" and isinstance(obj["previous"], str)
                 and re.fullmatch(r"[0-9a-f]{32}", obj["previous"])))
             and ("excluded" not in obj or _excluded_ok(obj["excluded"]))
             and ("withheld" not in obj or (obj.get("state") == "clean" and _withheld_ok(obj["withheld"])))
             and (TEXTS not in obj or (obj.get("state") == "clean" and _texts_ok(obj[TEXTS])))
             and (PAST_CAP not in obj or (obj.get("state") == "clean" and _past_cap_ok(obj[PAST_CAP])))
             and (AS_OF not in obj or (obj.get("state") == "clean" and _as_of_ok(obj[AS_OF])))
             and (MASKED not in obj or (obj.get("state") == "clean" and _masked_ok(obj[MASKED])))
             and set(obj) - {"previous", "excluded", *_CLEAN_ONLY} == {
                 "version", "scope", "incarnation", "file", "generation", "state", "digest", "serial"}
             and obj["version"] in (1, FORMAT) and isinstance(obj["scope"], list) and len(obj["scope"]) == 4
             and all(isinstance(x, str) and x for x in obj["scope"])
             and isinstance(obj["incarnation"], str) and re.fullmatch(r"[0-9a-f]{32}", obj["incarnation"])
             and isinstance(obj["serial"], str) and re.fullmatch(r"[0-9a-f]{32}", obj["serial"])
             and isinstance(obj["file"], list) and len(obj["file"]) == 2 and all(type(x) is int for x in obj["file"])
             and type(obj["generation"]) is int and obj["generation"] >= 1
             and obj["state"] in ("pending", "clean", "retired")
             and (isinstance(obj["digest"], str) and re.fullmatch(r"[0-9a-f]{64}", obj["digest"])
                  if obj["state"] == "clean" else obj["digest"] is None), "invalid checkpoint")
    return obj


def _store(path, obj, written_ns=None):
    _require(_secure_io(), 'secure checkpoint I/O unsupported')
    data = _json(obj)
    _require(_size_ok(obj, len(data)), "checkpoint exceeds its size bound")
    fd, tmp = tempfile.mkstemp(prefix=".linear-checkpoint-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            if written_ns is not None:
                os.utime(f.fileno(), ns=(written_ns, written_ns))
            os.fsync(f.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def _changed(path, obj, state, **fields):
    new = {**obj, **fields, "state": state, "serial": uuid.uuid4().hex}
    if state != "clean":
        new["digest"] = None
        for field in _CLEAN_ONLY:
            new.pop(field, None)
    if state != "pending":
        new.pop("previous", None)
    _store(path, new)
    return new


def _refiled(path, obj, file):
    """The same witness for the same board file under its new number: nothing is confirmed anew, so the file keeps the
    time it was written at (:func:`published_at`)."""
    new = {**obj, "file": file, "serial": uuid.uuid4().hex}
    _store(path, new, os.stat(path).st_mtime_ns)
    return new


def published_at(board, witness):
    """When the clean ``witness`` that :func:`publish` returned was written, by this sync or an earlier one; None: it has
    ended since."""
    from hermes_cli import kanban_db as kb
    path = _path(operational_path(kb.kanban_db_path(board)))
    with _now(path) as last:
        return int(os.stat(path).st_mtime) if last is not None and last["serial"] == witness["serial"] else None


def _mark_pending(path, obj):
    if obj["state"] != "pending":
        _changed(path, obj, "pending")
    else:
        # A previous writer may have died after rename but before directory fsync.
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def _end(path, obj):
    """:data:`AS_OF`: pending from now on, under a new serial also when it was pending already: a :func:`publish` that is
    still reading sees by the serial that what it read may be old."""
    _changed(path, obj, "pending")


# Separate persistent triggers, not a change to the legacy capture wire/SQL.
# UPDATE OF deliberately leaves heartbeat/run pointers untouched. A raw writer
# lacks the UDF and SQLite refuses the covered statement at prepare time.
_GUARDED = {
    "tasks": "id,title,body,status,assignee,priority",
    "task_comments": "id,task_id,author,body",
    "task_links": "parent_id,child_id,kind",
    "kanban_capture_retained": "comment_id,task_id,author,body",
    "kanban_linear_out_excluded": "card",
    "kanban_linear_out_conflict": "kind,key,generation,reason,comment_handle",
    "kanban_capture_meta": "enrollment_id,namespace,paused",
    "kanban_capture_dirty": "kind,key,generation,removed_kind",
    "kanban_linear_out_sent": "kind,key,remote_id",
    "kanban_linear_out_confirmed": "kind,key,generation",
}
# t_aa79af1e: the tables of kanban_linear_parts. A board has them from the first card that needs a part, so their triggers
# are apart: a board without them keeps exactly the set it has.
_GUARDED_PARTS = {
    "kanban_linear_out_parts": "card,part,remote_id,full,made,pointer",
    "kanban_linear_out_comment_part": "comment,card,part",
    "kanban_linear_out_part_gate": "closed",
}


def _triggers(guarded):
    out = {}
    for table, columns in guarded.items():
        # On comment tables an integer primary key can also be named rowid.
        update = f"UPDATE OF {columns}" if table in ("tasks", "kanban_capture_meta") else "UPDATE"
        for event in ("INSERT", update, "DELETE"):
            name = f"kanban_checkpoint_{table}_{event.split()[0].lower()}"
            when = (" WHEN " + " OR ".join(f"OLD.{c} IS NOT NEW.{c}" for c in columns.split(","))
                    if event.startswith("UPDATE") else "")
            out[name] = (f"CREATE TRIGGER {name} BEFORE {event} ON {table}{when} BEGIN "
                         f"SELECT hermes_linear_checkpoint_dirty(incarnation, scope) FROM {TABLE}; END")
    return out


TRIGGERS, PART_TRIGGERS = _triggers(_GUARDED), _triggers(_GUARDED_PARTS)


def _has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name=? AND type='table'", (name,)).fetchone()


def _present(conn):
    return _has_table(conn, TABLE)


def _archived_owner(conn, obj):
    incarnation = obj["incarnation"]  # read() already validated the hex identifier
    name = f"kanban_capture_unenrolled_{incarnation}_meta"
    return _has_table(conn, name) and conn.execute(
        f"SELECT 1 FROM {name} WHERE enrollment_id=? AND namespace=?",
        (incarnation, obj["scope"][3])).fetchone()


def _file(db):
    s = db.stat()
    _require(s.st_nlink == 1, "checkpoint board file must not have hard links")
    return [s.st_dev, s.st_ino]


def operational_path(db):
    """The writer and the cold reader name the witness by the same DB target, even when absent."""
    try:
        return db.resolve(strict=False)
    except RuntimeError as exc:
        raise CheckpointError("cannot resolve checkpoint operational path") from exc


def _path(db):
    return db.with_name(db.name + SUFFIX)


def _bound(conn):
    db = getattr(conn, "_hermes_checkpoint_path", None)
    opened = getattr(conn, "_hermes_open_identity", None)
    _require(db is not None and opened is not None and _file(db) == list(opened),
             "checkpoint board file changed or writer is unbound")
    return db, list(opened)


def _same_file(obj, file):
    """Is ``file`` ([st_dev, st_ino] now) the board file the witness was written for? The inode decides.

    st_dev is assigned at mount: a reboot renumbers an unchanged volume (t_5f9ca23d), and statfs f_fsid is that same
    number on macOS and on some Linux filesystems. A token stored in the file would add nothing: like the incarnation,
    it travels with a copy. A copy put in the board's place has another inode. Where the number is equal anyway (an
    overwrite in place, a reused number, another volume) the callers' scope, incarnation and generation checks remain.
    """
    return obj["file"][1] == file[1]


def _check_owner(path, obj, incarnation, expected_scope, file):
    """The owned witness, its st_dev rewritten when the volume was renumbered. Caller holds the witness lock.

    The [st_dev, st_ino] shape stays: a process still on the old code compares both numbers.
    """
    _require(obj is not None and obj["incarnation"] == incarnation and obj["scope"] == expected_scope
             and _same_file(obj, file), "checkpoint owner or board file does not match (missing, moved, or restored)")
    return obj if obj["file"] == file else _refiled(path, obj, file)


def rebind_moved(board, inode):
    """A planned move put a verified copy of the board at ``board`` while no home could write: its witness, written for
    the old home's file ``inode``, is now this file's. A witness of any other file is left, and refuses as before."""
    db = operational_path(board)
    path = _path(db)
    if not path.is_file():
        return
    with _lock(path):
        try:
            obj = read(path)
        except CheckpointError as exc:
            _log.warning("linear checkpoint of the moved board %s was not readable: %s", db, exc)
            return
        if obj["file"][1] == inode:
            _refiled(path, obj, _file(db))


def bind_writer(conn, db):
    # Bound by the connection factory, never by a SQL argument. The trigger's
    # parameters only attest to the enrollment of the already-open file.
    conn._hermes_checkpoint_path = db
    opened = getattr(conn, "_hermes_open_identity", None)

    def mark(incarnation, scoped):
        _require(opened is not None and _file(db) == list(opened), "checkpoint board file changed or writer is unbound")
        path = _path(db)
        with _lock(path):
            obj = read(path)
            obj = _check_owner(path, obj, incarnation, json.loads(scoped), list(opened))
            _require(obj["state"] != "retired", "checkpoint enrollment is retired")
            if AS_OF not in obj:
                _mark_pending(path, obj)
        return 1

    def dirty(incarnation, scoped):
        try:
            return mark(incarnation, scoped)
        except BaseException as exc:
            # SQLite refuses the statement but reports only "user-defined function raised exception". BaseException:
            # an interrupt delivered here (Ctrl-C, a test harness stop) is swallowed by SQLite the same way.
            _log.error("linear checkpoint refused a board write: %s: %s", type(exc).__name__, exc, exc_info=True)
            conn._hermes_checkpoint_refusal = str(exc) or type(exc).__name__
            raise

    conn.create_function("hermes_linear_checkpoint_dirty", 2, dirty)


def name_refusal(conn, exc):
    """Add the reason to the generic error SQLite raises for a write this connection's witness refused."""
    reason = getattr(conn, "_hermes_checkpoint_refusal", None)
    if reason and str(exc) == "user-defined function raised exception":
        exc.args = (f"{exc}: linear checkpoint refused the write: {reason}",)


def _guard_intact(conn):
    have = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
    want = {**TRIGGERS, **PART_TRIGGERS} if _has_table(conn, "kanban_linear_out_part_gate") else TRIGGERS
    _require(all(have.get(n) == sql for n, sql in want.items()), "checkpoint writer triggers missing or changed")


def guard_parts(conn):
    """The write guard of the part tables, once both they and the checkpoint are there. Caller holds the write lock."""
    if _present(conn) and _has_table(conn, "kanban_linear_out_part_gate"):
        have = {name for name, in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        for name, sql in PART_TRIGGERS.items():
            if name not in have:
                conn.execute(sql)


def _disagrees(obj, revision):
    """The clean witness ``obj`` was not written for this file at ``revision``. Local writes leave an :data:`AS_OF` one
    as it is, so there only a revision before it (a restored file) says so."""
    return revision < obj["generation"] if AS_OF in obj else revision != obj["generation"]


def prepare(conn, board, settings, enrollment):
    """Called before any poll or flush. The activation commit comes after durable pending."""
    from hermes_cli import kanban_db as kb, kanban_db_capture as cap, kanban_linear_out as lo

    configured = operational_path(kb.kanban_db_path(board))
    if not settings.get(KEY) and not _present(conn) and not os.path.lexists(_path(configured)):
        return False  # default-off, including ordinary legacy syncs
    _require(_secure_io(), 'secure checkpoint I/O unsupported')
    db, opened = _bound(conn)
    _require(configured == db, "checkpoint operational path changed")
    path, expected_scope = _path(db), scope(board, settings)
    with lo.board_sync_lock(conn), kb.write_txn(conn):
        now = cap._verify(conn, enrollment.namespace, enrollment.enrollment_id)
        with _lock(path):
            obj = read(path)
            if (obj is not None and obj["state"] == "clean" and obj["scope"] == expected_scope
                    and (not _same_file(obj, opened) or obj["incarnation"] != now.enrollment_id
                         or _disagrees(obj, now.revision) or not _present(conn))):
                # A restored/replaced operational file cannot republish the
                # old generation; once observed, cold recovery must refuse it too.
                _mark_pending(path, obj)
                raise CheckpointError("checkpoint owner or board file does not match (missing, moved, or restored)")
            if _present(conn):
                _guard_intact(conn)
                _require(settings.get(KEY), "checkpoint is already active; unenrol before disabling it")
                _require(tuple(conn.execute(f"SELECT incarnation, scope FROM {TABLE}").fetchone() or ()) ==
                         (now.enrollment_id, _json(expected_scope).decode()), "checkpoint scope or incarnation changed")
                obj = _check_owner(path, obj, now.enrollment_id, expected_scope, opened)
                _require(obj["state"] != "retired" and now.revision >= obj["generation"],
                         "checkpoint enrollment retired or local generation went backwards")
                _require(obj["state"] != "clean" or not _disagrees(obj, now.revision),
                         "clean checkpoint and local generation disagree")
                if any(key in obj and not settings.get(key) for key in (TEXTS, AS_OF, MASKED)):
                    _mark_pending(path, obj)   # switched off again: the next sync drops the field
                return True
            if obj is not None and obj["state"] == "retired":
                _require(obj["scope"] == expected_scope and obj["incarnation"] != now.enrollment_id
                         and _same_file(obj, opened) and _archived_owner(conn, obj),
                         "checkpoint re-enrollment scope or file changed")
            if not settings.get(KEY) and (obj is None or obj["state"] == "retired"):
                return False
            _require(settings.get(KEY), "checkpoint opt-in is required for this board file")
            if obj is not None and obj["state"] != "retired":
                obj = _check_owner(path, obj, now.enrollment_id, expected_scope, opened)
                _require(obj["state"] == "pending" and now.revision >= obj["generation"],
                         "checkpoint activation cannot adopt a clean or newer witness")
                _mark_pending(path, obj)
            # Keep the archive pointer across a crash before SQLite commits.
            old = obj["incarnation"] if obj and obj["state"] == "retired" else (obj or {}).get("previous")
            if old:
                _require(_archived_owner(conn, {"incarnation": old, "scope": expected_scope}),
                         "missing previous enrollment")
            if obj is None or obj["state"] == "retired":
                _changed(path, {"version": FORMAT, "scope": expected_scope, "incarnation": now.enrollment_id,
                                "file": opened, "generation": now.revision,
                                **({"previous": old} if old else {})}, "pending")
            conn.execute(f"CREATE TABLE {TABLE} (incarnation TEXT PRIMARY KEY, scope TEXT NOT NULL)")
            conn.execute(f"INSERT INTO {TABLE} VALUES (?, ?)", (now.enrollment_id, _json(expected_scope).decode()))
            conn.execute(f"CREATE TABLE {PROOF} (kind TEXT NOT NULL, key TEXT NOT NULL, generation INTEGER NOT NULL,"
                         " digest TEXT NOT NULL, PRIMARY KEY (kind,key))")
            conn.execute(f"CREATE TABLE {REMOVALS} (key TEXT PRIMARY KEY, kind TEXT NOT NULL, digest TEXT NOT NULL)")
            if old:
                conn.executemany(f"INSERT INTO {REMOVALS} VALUES (?, ?, ?)", _proven_removals(conn, old))
            # Requeue mapped retained comments for actual provider readback, not inherited proof.
            for name in retained_before(conn):
                cap.linear_take_over_retained(conn, name)
            conn.execute("INSERT OR IGNORE INTO kanban_capture_dirty(kind,key,generation) "
                         "SELECT 'comment',CAST(comment_id AS TEXT),? FROM kanban_capture_retained", (now.revision,))
            for sql in TRIGGERS.values():
                conn.execute(sql)
            guard_parts(conn)
    return True


def retained_before(conn):
    """The tables in which the earlier, rolled-back enrollments kept the comments deleted under them, the newest first.
    One that had no checkpoint kept them too (t_48f28107)."""
    names = [name for name, in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'kanban_capture_unenrolled_*_retained'")]
    at = {name: conn.execute(f'SELECT MAX(enrolled_at) FROM "{name.removesuffix("retained")}meta"').fetchone()[0] for name in names}
    return sorted(names, key=lambda name: at[name] or 0, reverse=True)


def _drop_guard(conn):
    for name in (*TRIGGERS, *PART_TRIGGERS):   # one may be gone already: that must not keep the others in place
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    conn.execute(f"DROP TABLE {TABLE}")


def detach(conn):
    """Only the explicitly detached dry-run SQLite backup, never the board. The receipts stay, to read: by them a moved
    comment comes back there as it does on the board (:func:`proven_comments`). Nothing writes one without the guard."""
    if _present(conn):
        _drop_guard(conn)
        conn.execute(f"DROP TABLE IF EXISTS {REMOVALS}")


def _removal(key, kind):
    parent, _, child = key.partition(">")
    return ["removed", parent, child, kind]


def _proven_removals(conn, old):
    """Typed tombstones the retired same-scope incarnation proved by exact readback; never invented.

    A removal qualifies only if its archived typed stamp, confirmed generation and exact proof agree,
    its remote id is still mapped, and no local link of that key exists now. Unknown history stays out.
    """
    from hermes_cli import kanban_db as kb, kanban_db_capture as cap

    stamps_t, confirmed_t = (f"kanban_linear_out_unenrolled_{old}_{x}" for x in ("link_kind", "confirmed"))
    proof_t, carried_t = f"{PROOF}_{old}", f"{REMOVALS}_{old}"
    mapped = {key for (key,) in conn.execute("SELECT key FROM kanban_linear_out_sent WHERE kind='link'")}
    live = {f"{p}>{c}" for p, c, _ in cap.checkpoint_projection(conn).links}
    found = {}
    if _has_table(conn, carried_t):
        for key, kind, value in conn.execute(f"SELECT key, kind, digest FROM {carried_t}"):
            if kind in kb.VALID_LINK_KINDS and value == projection_proof(_removal(key, kind)):
                found[key] = (kind, value)
    if _has_table(conn, stamps_t):
        proofs = dict(((key), (gen, value)) for key, gen, value in conn.execute(
            f"SELECT key, generation, digest FROM {proof_t} WHERE kind='link'")) if _has_table(conn, proof_t) else {}
        confirmed = dict(conn.execute(f"SELECT key, generation FROM {confirmed_t} WHERE kind='link'")) \
            if _has_table(conn, confirmed_t) else {}
        for key, gen, stamp in conn.execute(f"SELECT key, generation, kind FROM {stamps_t}"):
            found.pop(key, None)  # the newer incarnation's record supersedes a carried one
            mode, _, kind = stamp.partition(":")
            value = projection_proof(_removal(key, kind))
            if (mode == "deleted" and kind in kb.VALID_LINK_KINDS and confirmed.get(key) == gen
                    and proofs.get(key) == (gen, value)):
                found[key] = (kind, value)
    return sorted((key, kind, value) for key, (kind, value) in found.items() if key in mapped and key not in live)


def retire(conn, enrollment):
    """Caller owns the SQLite write lock and board sync lock; never delete the witness."""
    if not _present(conn):
        # Activation persisted pending but the guard transaction rolled back.
        db = getattr(conn, "_hermes_checkpoint_path", None)
        if db is None or not os.path.lexists(_path(db)):
            return
        db, opened = _bound(conn)
        path = _path(db)
        with _lock(path):
            obj = read(path)
            if obj is None or obj["state"] == "retired":
                return
            _require(obj["state"] == "pending" and obj["incarnation"] == enrollment.enrollment_id
                     and _same_file(obj, opened) and obj["scope"][3] == enrollment.namespace,
                     "cannot retire an unrelated activation")
            if "previous" in obj:
                # Restore the last committed archive pointer, not the aborted enrollment.
                obj["incarnation"] = obj["previous"]
                _require(_archived_owner(conn, obj), "missing previous enrollment")
            _changed(path, obj, "retired")
        return
    db, opened = _bound(conn)
    path = _path(db)
    with _lock(path):
        obj = read(path)
        row = conn.execute(f"SELECT scope FROM {TABLE} WHERE incarnation=?", (enrollment.enrollment_id,)).fetchone()
        _require(row is not None, "checkpoint incarnation changed")
        obj = _check_owner(path, obj, enrollment.enrollment_id, json.loads(row[0]), opened)
        # Retire before SQLite commits. If that commit fails, recovery
        # continues to refuse and the operator can retry unenrol.
        _changed(path, obj, "retired")
        archive_local(conn, enrollment.enrollment_id)


def archive_local(conn, incarnation):
    """The board's own side of :func:`retire`: from here on no write asks the witness. ``linear-off`` takes this step also
    when the witness is lost or not the board's: until then every write to such a board is refused."""
    if not _present(conn):
        return
    # Archive the exact proofs with the outbound tables so a same-scope
    # re-enrollment can revalidate proven typed removals; cold recovery
    # never reads these archives.
    _drop_guard(conn)
    conn.execute(f"ALTER TABLE {PROOF} RENAME TO {PROOF}_{incarnation}")
    if _has_table(conn, REMOVALS):
        conn.execute(f"ALTER TABLE {REMOVALS} RENAME TO {REMOVALS}_{incarnation}")


_SPENT = re.compile(rf"(?:{PROOF}|{REMOVALS})_[0-9a-f]{{32}}|kanban_linear_out_unenrolled_[0-9a-f]{{32}}_excluded")


def _never_read_back(conn, keys):
    """Those of the comments ``keys`` that this enrollment never sends, so it never gets a receipt of them: their card is
    out of its scope, or they hold a known secret value, which bars a text for good. A refusal the operator can release is
    not one of them."""
    from hermes_cli import kanban_db_capture as cap, kanban_linear_out as lo, kanban_linear_secret_release as sr

    if not keys:
        return []
    excluded = cap.linear_excluded_cards(conn)
    barred = {h for h, in conn.execute(f"SELECT hash FROM {sr.KNOWN_TABLE}")} if _has_table(conn, sr.KNOWN_TABLE) else ()
    return [key for key in keys if (now := cap._state(conn, "comment", key)) and (now["task_id"] in excluded or (
        barred and any(lo.text_hash(now[text]) in barred for text in ("body", "author") if now[text])))]


def drop_spent(conn):
    """Drop what no code reads of the earlier enrollments once this one is active: their exact proofs, of which
    :func:`prepare` took the removals it could prove in the transaction that activated this one, and their exclusions,
    which each enrollment works out anew. Of the proofs the receipts of sent comments this enrollment has yet to read back
    stay (t_89ff1ee3), the newest of each, in one table: after a roll back only they say whose such a comment is
    (:func:`proven_before`). Not one it never reads back (:func:`_never_read_back`). Caller holds the write lock. Returns
    the names."""
    if not _present(conn):   # an unenrolled board: the next activation reads the newest ones
        return []

    def enrolled(name):
        meta = f"kanban_capture_unenrolled_{name[-32:]}_meta"
        return (conn.execute(f'SELECT MAX(enrolled_at) FROM "{meta}"').fetchone()[0] or 0) if _has_table(conn, meta) else 0

    # A table keeps its rowid when it is renamed: of two enrollments in one second the later one has the higher.
    spent = [name for name, in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY rowid DESC")
             if _SPENT.fullmatch(name)]
    proofs = sorted((name for name in spent if name.startswith(f"{PROOF}_")), key=enrolled, reverse=True)
    needed = ("kind = 'comment' AND EXISTS (SELECT 1 FROM kanban_linear_out_sent s WHERE s.kind = 'comment' AND s.key = old.key) "
              f"AND NOT EXISTS (SELECT 1 FROM {PROOF} p WHERE p.kind = 'comment' AND p.key = old.key)")
    waiting = {key for name in proofs for key, in conn.execute(f'SELECT key FROM "{name}" AS old WHERE {needed}')}
    needed += " AND old.key NOT IN (SELECT value FROM json_each(?))"
    never, kept = (json.dumps(_never_read_back(conn, waiting)),), None
    for name in proofs:
        if kept:
            conn.execute(f'INSERT OR IGNORE INTO "{kept}" (kind, key, generation, digest) '
                         f'SELECT kind, key, generation, digest FROM "{name}" AS old WHERE {needed}', never)
        elif conn.execute(f'SELECT 1 FROM "{name}" AS old WHERE {needed} LIMIT 1', never).fetchone():
            conn.execute(f'DELETE FROM "{name}" AS old WHERE NOT ({needed})', never)
            kept = name
    dropped = sorted(name for name in spent if name != kept)
    for name in dropped:
        conn.execute(f'DROP TABLE "{name}"')
    return dropped


def invalidate(conn):
    """Mark an active witness pending before a provider write that no local SQL statement covers (t_d94d416c:
    the attribution upgrade). Caller holds the board sync lock; same lock order as every writer. Returns the time of
    the :data:`AS_OF` witness it ended, for :func:`publish`."""
    from hermes_cli import kanban_db as kb

    if not _present(conn):
        return
    db, _ = _bound(conn)
    with kb.write_txn(conn), _lock(_path(db)):
        obj = read(_path(db))
        _require(obj is not None and obj["state"] != "retired", "checkpoint enrollment is retired")
        _end(_path(db), obj)
        return obj[AS_OF]["at"] if AS_OF in obj else None


def before_send(conn, tr):
    """Before a flush sends: mark a clean witness pending unless its names are still exactly what is refused. A release
    moves no generation, and a send that then fails changes no guarded row. A witness without names needs no look: it is
    clean only while nothing is unsent. One :data:`AS_OF` a time ends here and only linear-sync's :func:`publish`
    writes the next: that reads every receipt of the board, and a claim's flush, one of many threads
    in the gateway, must cost what its card costs (t_a7f3c5ae). Caller holds the board sync lock."""
    from hermes_cli import kanban_db as kb

    if not _present(conn) or not hasattr(tr, "refused_texts"):   # a transport that could not be built sends nothing
        return
    db, _ = _bound(conn)
    with kb.write_txn(conn), _lock(_path(db)):
        obj = read(_path(db))
        if obj is not None and (AS_OF in obj or getattr(tr, "as_of", False) and obj["state"] == "pending"):
            return _end(_path(db), obj)
        if obj is None or TEXTS not in obj:
            return
        try:
            current = _refused_texts(conn, tr)
        except CheckpointError:
            current = None
        if current != obj[TEXTS]:
            _mark_pending(_path(db), obj)


def forget(conn, kind, keys):
    """t_d94d416c: drop the exact receipts of ``keys``, committed BEFORE a provider write that changes their record
    (the attribution upgrade). Until a fresh scoped read-back confirms the new record no publication can certify the
    old one: ``publish`` refuses a record with no receipt, a bootstrap compares it with the provider. Caller holds
    the board sync lock and a write transaction."""
    if _present(conn):
        conn.executemany(f"DELETE FROM {PROOF} WHERE kind=? AND key=?", [(kind, key) for key in keys])


def take_receipts(conn, tr, revs):
    """:data:`AS_OF` boards, right before ``revs`` go out: their receipts, taken out of the board. Until a read-back
    proves the new content (:func:`confirm`) or the old one (:func:`put_back`) nobody knows which of the two Linear
    holds, also after a crash, and :func:`publish` certifies neither."""
    from hermes_cli import kanban_db as kb

    if not getattr(tr, "as_of", False) or not _present(conn):
        return {}
    keys = [(kind, rev.key) for rev in revs for kind in (("card", "record") if rev.kind == "card" else (rev.kind,))]
    with kb.write_txn(conn):
        taken = {k: tuple(row) for k in keys if (row := conn.execute(
            f"SELECT generation, digest FROM {PROOF} WHERE kind=? AND key=?", k).fetchone())}
        conn.executemany(f"DELETE FROM {PROOF} WHERE kind=? AND key=?", taken)
    return taken


def put_back(conn, taken, rev, remote):
    """``rev`` was not applied and Linear said so: when the read-back is what its receipts were for, they stand."""
    from hermes_cli import kanban_db as kb

    now = {rev.kind: getattr(remote, "checkpoint_record", None), "record": getattr(remote, "checkpoint_state", None)}
    mine = {kind: taken[(kind, rev.key)] for kind in now if (kind, rev.key) in taken}
    if mine and all(now[kind] and projection_proof(now[kind]) == value for kind, (_, value) in mine.items()):
        with kb.write_txn(conn):
            conn.executemany(f"INSERT OR REPLACE INTO {PROOF} VALUES (?, ?, ?, ?)",
                             [(kind, rev.key, *row) for kind, row in mine.items()])


def projection_proof(record):
    return hashlib.sha256(_json([DOMAIN, "readback", record])).hexdigest()


def _receipt_of(row, remote_id, values, *, attributed=False):
    """One of the receipts ``values`` is of comment ``row``: its card, id and exact text, and with ``attributed`` also its
    author and time."""
    from hermes_cli import kanban_linear_transport as lt

    label = (row["author"], row["created_at"])
    return isinstance(row["body"], str) and any(
        projection_proof(lt.comment_record(row["task_id"], row["id"], lt.linear_id(remote_id), row["body"], attr)) in values
        for attr in ((label,) if attributed else (None, label)))


def proven_comments(conn, rows, *, attributed=False):
    """The ids of those comment ``rows`` whose text is exactly what the last read-back found in Linear; ``attributed``:
    with author and time."""
    if not _has_table(conn, PROOF):
        return set()
    have = {key: (rid, value) for key, rid, value in conn.execute(
        f"SELECT p.key, s.remote_id, p.digest FROM {PROOF} p JOIN kanban_linear_out_sent s USING (kind, key) "
        "JOIN kanban_linear_out_confirmed c USING (kind, key) WHERE p.kind = 'comment' AND p.generation = c.generation "
        "AND p.key IN (SELECT CAST(value AS TEXT) FROM json_each(?))", (json.dumps([r["id"] for r in rows]),))}
    return {r["id"] for r in rows if (got := have.get(str(r["id"]))) and _receipt_of(r, got[0], {got[1]}, attributed=attributed)}


def proven_before(conn, rows):
    """The ids of those comment ``rows`` that a receipt of an earlier, rolled-back enrollment is of. A receipt names the
    card, so it says whose a comment is that the board has no row of any more."""
    ids = json.dumps([r["id"] for r in rows])
    only = "kind = 'comment' AND key IN (SELECT CAST(value AS TEXT) FROM json_each(?))"
    rid = dict(conn.execute(f"SELECT key, remote_id FROM kanban_linear_out_sent WHERE {only}", (ids,)).fetchall())
    values = {}
    for name, in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        if re.fullmatch(rf"{PROOF}_[0-9a-f]{{32}}", name):
            for key, value in conn.execute(f'SELECT key, digest FROM "{name}" WHERE {only}', (ids,)):
                values.setdefault(key, set()).add(value)
    return {r["id"] for r in rows if (key := str(r["id"])) in rid and _receipt_of(r, rid[key], values.get(key, ()))}


def confirm(conn, kind, key, generation, record, remote=None):
    """Only called by outbound confirmation, and atomically with its generation CAS. ``remote``: the read ``record`` is
    of. It has when the card's issue was last changed and, on an :data:`AS_OF` board, the card's status and priority row."""
    if kind == "card" and (at := getattr(remote, "updated_at", "")):
        from hermes_cli.kanban_linear_in import mark_confirmed
        mark_confirmed(conn, record[2], at)
    state = getattr(remote, "checkpoint_state", None)
    if _present(conn):
        conn.executemany(f"INSERT OR REPLACE INTO {PROOF} VALUES (?, ?, ?, ?)",
                         [(k, key, generation, projection_proof(r)) for k, r in ((kind, record), ("record", state)) if r])


def last_proven(conn, card, remote):
    """Linear shows ``card``, its texts and our record alike, exactly as its last confirmation read it."""
    record = getattr(remote, "checkpoint_record", None)
    if not record or not _present(conn):
        return False
    row = conn.execute(f"SELECT digest FROM {PROOF} WHERE kind='card' AND key=?", (card,)).fetchone()
    return row is not None and row[0] == projection_proof(record)


def _stored_form(conn, iid, body):
    """sha256 of the description form Linear returned for our exact write (W7), else of the exact source.

    The confirmation proof was written only when the provider held exactly this form for this source.
    """
    from hermes_cli import kanban_linear_out as lo

    sent = lo.text_hash(body)
    row = conn.execute("SELECT sent_hash, stored_hash FROM kanban_linear_out_stored WHERE kind='card' AND linear_id=?",
                       (iid,)).fetchone() if _has_table(conn, "kanban_linear_out_stored") else None
    return row[1] if row is not None and row[0] == sent else sent


def visible_rows(bindings, relations, texts, details):
    by_issue = {b.issue_id: b.task_id for b in bindings}
    for iid, tid in by_issue.items():
        if not details[iid].get("withheld", {}).get("stub"):   # a stub's text and record are named, not compared
            stored = details[iid]["checkpoint_stored_description"]
            yield ["card", tid, iid, *texts[iid], hashlib.sha256((stored or "").encode("utf-8")).hexdigest()]
            yield ["record", tid, details[iid]["record_status"], details[iid]["record_priority"]]
        for comment in details[iid]["comments"]:
            # The provider's exact body bytes. A legacy {id, h} index only located the comment: the bytes are
            # certified by the digest (exact local source or exact bootstrap comparison), never by the index.
            # t_d94d416c: an attributed index entry's author/created_at are part of the row, so the digest binds them.
            yield ["comment", tid, comment["id"], comment["remote_id"], comment["body"],
                   *((comment["a"], comment["t"]) if "a" in comment else ())]
        for link in details[iid]["removed_links"]:
            _require(link["kind"] is not None, "untyped link removal is not checkpoint evidence")
            yield ["removed", link["id"], tid, link["kind"]]
    for r in relations:
        yield ["active", by_issue[r.parent_issue_id], by_issue[r.child_issue_id], r.kind]


def _withheld(links, excluded, cards, sent, known, *, conn=None):
    """The witness field for the links between an included card and excluded history; {} when there are none.

    Only a link that was never sent and gates no included card may be withheld: any other crossing is refused by name.
    """
    from hermes_cli import kanban_db as kb

    kinds, keys = {}, []
    for parent, child, kind in links:
        if not ((parent in cards and child in excluded) or (parent in excluded and child in cards)):
            continue
        key, kind = f"{parent}>{child}", kb.DEFAULT_LINK_KIND if kind is None else kind
        _require(("link", key) not in sent, f"link {key}: crosses the excluded identity set")
        _require(kind in kb.VALID_LINK_KINDS, f"link {key}: invalid link kind")
        _require(parent in cards or kind not in kb.GATING_LINK_KINDS or
                 (conn is not None and parent not in kb.gating_parents(conn, child)),
                 f"link {key}: excluded parent gates an included card")
        _require(parent in known and child in known, f"link {key}: withheld link names a missing card")
        kinds[kind] = kinds.get(kind, 0) + 1
        keys.append(f"{key}:{kind}")
    if not keys:
        return {}
    return {"kinds": kinds, "digest": hashlib.sha256(_json([DOMAIN, "withheld", sorted(keys)])).hexdigest()}


def _refused_texts(conn, tr, unsent=None):
    """The witness's :data:`TEXTS` field; {} when Linear has confirmed every local change.

    Each unconfirmed key must be a refused text, or a comment or link that a card's refused title or body stops. Anything
    else unconfirmed (a failed send, a refusal that is not of a text, a newer change) refuses the checkpoint, or goes to
    ``unsent`` when that is a dict: ``{"kind:key": its cards}``.
    """
    from collections import Counter
    from hermes_cli import kanban_db_capture as cap, kanban_linear_out as lo, kanban_linear_transport as lt
    from hermes_cli.kanban_linear_rebuild import unconfirmed

    pending, judged, texts, waiting = unconfirmed(conn, draining=True), {}, set(), {}
    if not pending:
        return {}
    issues = {card: lt.linear_id(rid) for card, rid in conn.execute(
        "SELECT key, remote_id FROM kanban_linear_out_sent JOIN kanban_linear_out_confirmed USING (kind, key) "
        "WHERE kind = 'card'")}

    def order(kind, key):
        return (*conn.execute("SELECT generation FROM kanban_capture_dirty WHERE kind=? AND key=?", (kind, key)).fetchone(),
                kind, key)

    def refused(kind, key, state):
        if (kind, key) not in judged:
            try:
                judged[(kind, key)] = tr.refused_texts(kind, key, state, f"{kind}:{key}" in pending) if state else []
            except lt.TransportRefused as exc:
                raise CheckpointError(f"{kind} {key}: {exc.code}") from exc
        return judged[(kind, key)]

    def card_texts(card):
        return refused("card", card, cap._state(conn, "card", card))

    def stopped(card, ref, ends):
        """Is ``ref``, a comment or link on the refused ``card``, stopped by a refused text (``kanban_linear_out.flush``)?
        Without an issue in Linear, or with a record there that cannot be written again: yes. Else it goes out on the
        card's old record, unless it is newer than the refused revision of every card in ``ends``, whose queues hold it.
        Not stopped and still unsent: its own send failed."""
        return (card not in issues or f"card:{card}" not in pending or tr.pending_issue_ack(card)
                or any(lo.sr.known(conn, lo.confirmed_guard(conn, card, f) or "") for f in lo.TEXT_FIELDS)
                or all(f"card:{end}" in pending and order(*ref) > order("card", end) and card_texts(end) for end in ends))

    for ref in sorted(pending):
        kind, _, key = ref.partition(":")
        if kind == "link":
            parent, _, card = key.partition(">")
            mine, wait = [], ("links", parent)
            settled = not lo.link_scope(conn, key, allow_removed=True)
        else:
            state = cap._state(conn, kind, key)
            card = key if kind == "card" else (state or {}).get("task_id")
            mine, wait, settled = refused(kind, key, state), ("comments", int(key) if kind == "comment" else 0), True
        if not mine:
            mine = card_texts(card) if settled and card and kind != "card" else []
            settled = mine and stopped(card, (kind, key), key.split(">") if kind == "link" else [card])
            if not settled and unsent is not None:
                unsent[ref] = pending[ref]
                continue
            _require(settled, UNSETTLED)
            waiting.setdefault(card, {"comments": [], "links": []})[wait[0]].append(wait[1])
        texts.update((card, *text) for text in mine)
    if not texts:
        return {}
    # A size refusal never asks the secret stores, and stores that cannot be read say nothing about any text.
    _require(lo.sr.verdict("") != lo.sr.UNREADABLE, lo.sr.UNREADABLE)
    return {"codes": dict(Counter(t[2] for t in texts)), "texts": [list(t) for t in sorted(texts)],
            "waiting": {card: {k: sorted(v) for k, v in w.items()} for card, w in waiting.items()},
            "issues": {t[0]: issues[t[0]] for t in texts if t[1] in ("title", "body") and t[0] in issues}}


def _past_cap(conn):
    """The witness's :data:`PAST_CAP` field; {} when no included card has such comments."""
    from hermes_cli import kanban_linear_out as lo

    past = {tid: keys for tid, keys in lo.comments_past_cap(conn).items() if lo.included(conn, tid)}
    return {PAST_CAP: {"cards": {tid: len(keys) for tid, keys in past.items()}, "digest": hashlib.sha256(_json(
        [DOMAIN, PAST_CAP, sorted(key for keys in past.values() for key in keys)])).hexdigest()}} if past else {}


def _masked(conn, tr, refused, unread=None):
    """The witness's :data:`MASKED` field; {} when a rebuild gets no masked text. What the other fields say a rebuild does
    not take from Linear is not named here."""
    from hermes_cli import kanban_db_capture as cap, kanban_linear_mask as km, kanban_linear_out as lo

    if not tr.masking:
        return {}
    gone, names = Withheld(refused, {"unread": unread} if unread else None), []
    for kind, key, field, value, marks in km.confirmed(conn):
        card = key if kind == "card" else (cap._state(conn, kind, key) or {}).get("task_id")
        if (card and lo.included(conn, card) and card not in gone.unread_cards
                and (card not in gone.stubs if kind == "card" else key not in gone.comments)):
            names.append([card, field if kind == "card" else f"comment:{key}", value, marks])
    return {MASKED: sorted(names)} if names else {}


def _sent_comments(conn, comments):
    """``comments`` without the ones a split board keeps local: those have no row, only the field above."""
    from hermes_cli import kanban_linear_out as lo

    past = lo.comments_past_cap(conn)
    return (c for c in comments if str(c[0]) not in past.get(c[1], ()))


def _rows(conn, tr, carried=frozenset(), unproven=None, attributed=frozenset(), withheld=None, refused=None):
    """The projected rows of this exact SQLite snapshot.

    ``carried``: the witness's excluded identity set; the mapped excluded cards must be exactly that set.
    ``unproven``: bootstrap only. A record without an exact receipt is collected for the caller's provider
    comparison instead of refused; its confirmed identity and generation are still required.
    ``attributed``: bootstrap only, the comment keys whose provider index entry carries attribution: their
    unproven record is projected with the local author and created_at (the comparison then decides).
    ``withheld``: a dict that receives the :func:`_withheld` field of the same snapshot.
    ``refused``: the :func:`_refused_texts` field of the same snapshot; what it names has no row here. A row is compared
    with the receipt of what Linear holds, so its text is not judged again: a text that was sent and would be refused
    today is still in Linear, and nothing is sent on this answer. None (the board has no :data:`TEXTS` switch): every
    text is judged again, and one that would be refused today refuses the checkpoint.
    """
    from hermes_cli import kanban_db as kb, kanban_db_capture as cap
    from hermes_cli import kanban_linear_mask as km, kanban_linear_transport as lt, kanban_linear_out as lo

    # Read all supported projections from this exact SQLite snapshot. The
    # outbound observations are receipts, not a source for building the rows.
    source = cap.checkpoint_projection(conn)
    evidence = {(kind, key): (rev, value) for kind, key, rev, value in conn.execute(
        f"SELECT kind,key,generation,digest FROM {PROOF}")}
    sent = {(kind, key): rid for kind, key, rid in conn.execute("SELECT * FROM kanban_linear_out_sent")}
    confirmed = {(kind, key): rev for kind, key, rev in conn.execute("SELECT * FROM kanban_linear_out_confirmed")}
    excluded = lo.excluded_cards(conn)
    named = Withheld(refused)
    cards = set()
    comments = set()

    def projected(kind, key, field, text, large=False):
        if refused is not None:
            return lt.wire_text(field, text)
        return lt._project(field, text, tr.real_text, large=large, released=tr._released(kind, key))

    def exact(record, kind, key):
        if unproven is not None and evidence.get((kind, key)) != (confirmed.get((kind, key)), projection_proof(record)):
            _require(confirmed.get((kind, key)) is not None, f"{kind} {key}: unconfirmed projection")
            unproven.append((kind, key, confirmed[(kind, key)], record))
            return record
        _require(evidence.get((kind, key)) == (confirmed.get((kind, key)), projection_proof(record)),
                 f"{kind} {key}: missing exact outbound readback (legacy or unconfirmed projection)")
        return record

    mapped_out = {key: lt.linear_id(rid) for (kind, key), rid in sent.items() if kind == "card" and key in excluded}
    allowed = dict(carried)
    if allowed:
        _require(mapped_out == allowed and all(key in source.records for key in allowed),
                 "excluded identities changed since the checkpoint bootstrap; bootstrap again")

    for tid, title, body in source.cards:
        if tid in excluded:
            continue
        cards.add(tid)
        if tid in named.stubs:
            continue
        rid = sent.get(("card", tid))
        _require(rid, f"card {tid}: missing confirmed issue identity")
        try:
            title, body = tr._wire(tid, title, body)
            title = projected("card", tid, "title", title, tr.large)
            body = projected("card", tid, "body", body, tr.large)
        except lt.TransportRefused as exc:
            raise CheckpointError(f"card {tid}: unsupported projection ({exc.code})") from exc
        iid = lt.linear_id(rid)
        yield exact(["card", tid, iid, title, body, _stored_form(conn, iid, body)], "card", tid)
        # Informational status/priority as the record names them; bound by the digest only, never an execution state.
        yield ["record", tid, *source.records[tid]]
    _require(cards, "no supported cards")
    _require(all(kind != "card" or key in cards or key in allowed for kind, key in sent), _left_behind(conn))

    for cid, tid, body, *stored in _sent_comments(conn, source.comments):   # stored: the exact author label and created_at
        key = str(cid)
        rid = sent.get(("comment", key))
        if tid in allowed:
            comments.add(key)   # on an excluded record: identity-skipped with it, never staged
            continue
        if tid not in cards or (rid is None and conn.execute(
            "SELECT 1 FROM linear_in_comments WHERE local_id=? AND external=1", (cid,)
        ).fetchone()):
            continue  # provider-native comments have no migrated identity/index
        if key in named.comments:
            comments.add(key)
            continue
        _require(rid, f"comment {key}: missing confirmed identity")
        try:
            body = projected("comment", key, "comment", km.sent_form(conn, "comment", key, "comment", body))
        except lt.TransportRefused as exc:
            raise CheckpointError(f"comment {key}: unsupported projection ({exc.code})") from exc
        comments.add(key)
        plain = lt.comment_record(tid, cid, lt.linear_id(rid), body)
        record = plain
        # An attributed record only where its receipt (or, in a bootstrap, the provider entry) says so; never
        # inferred from the board's current opt-in, so a missing or changed attribution never certifies.
        if ((unproven is not None and key in attributed)
                or evidence.get(("comment", key)) == (confirmed.get(("comment", key)),
                                                      projection_proof(lt.comment_record(
                                                          tid, cid, lt.linear_id(rid), body, tuple(stored))))):
            try:
                record = lt.comment_record(tid, cid, lt.linear_id(rid), body, lt.attribution_shape(*stored)
                                           if refused is not None else lt.attribution(*stored, tr._released("comment", key)))
            except lt.TransportRefused as exc:
                raise CheckpointError(f"comment {key}: unsupported attribution") from exc
        yield exact(record, "comment", key)
    _require(all(kind != "comment" or key in comments for kind, key in sent), _comment_missing(conn))

    stamps = dict((key, (generation, stamp)) for key, generation, stamp in conn.execute(
        f"SELECT * FROM {LINK_STAMPS}")) if _has_table(conn, LINK_STAMPS) else {}
    carried_removals = {key: (kind, value) for key, kind, value in conn.execute(
        f"SELECT key, kind, digest FROM {REMOVALS}")} if _has_table(conn, REMOVALS) else {}
    # Check before filtering: withheld links may never have entered the sent map.
    held = _withheld(source.links, excluded, cards, sent, source.records, conn=conn)
    if withheld is not None:
        withheld.update(held)
    active = {f"{parent}>{child}": (parent, child, kind) for parent, child, kind in source.links
              if parent in cards and child in cards and f"{parent}>{child}" not in named.links}
    _require(all(("link", key) in sent for key in active), "active link has no confirmed identity")
    for kind, key in sent:
        if kind != "link":
            continue
        parent, _, child = key.partition(">")
        # Before active or deleted handling: exactly one excluded endpoint, in either direction, is refused.
        _require((parent in allowed) == (child in allowed), f"link {key}: crosses the excluded identity set")
        if child in allowed:
            continue   # its record lives on the excluded issue; the edge is wholly inside the excluded set
        if key in named.links:
            continue
        if key not in stamps and key in carried_removals and key not in active:
            # A typed removal proven by a retired same-scope incarnation.
            link_kind, value = carried_removals[key]
            record = _removal(key, link_kind)
            _require(record[2] in cards and link_kind in kb.VALID_LINK_KINDS and value == projection_proof(record),
                     f"link {key}: unsupported or changed link projection")
            yield record
            continue
        if key not in stamps and key in active:
            # Pre-stamp enrollment: only an active typed source row can be compared.
            # exact() requires a generation-bound proof or a full bootstrap comparison.
            _require(active[key][2] in kb.VALID_LINK_KINDS, "invalid active link kind")
            yield exact(["active", *active[key]], "link", key)
            continue
        generation, stamp = stamps.get(key, (None, ""))
        _require(generation is not None and generation == confirmed.get(("link", key)),
                 f"link {key}: missing confirmed typed record")
        mode, _, link_kind = stamp.partition(":")
        _require(child in cards and link_kind in kb.VALID_LINK_KINDS and (
            (mode == "active" and active.get(key) == (parent, child, link_kind))
            or (mode == "deleted" and key not in active)), f"link {key}: unsupported or changed link projection")
        yield exact(["active" if mode == "active" else "removed", parent, child, link_kind], "link", key)


def _comment_missing(conn):
    from hermes_cli import kanban_comment_archive as ca

    n = len(ca.moved(conn))
    return "a mapped comment is missing or excluded" + (
        f"; the comments of {n} card(s) are in {ca.ARCHIVE_NAME}, and this compares their text: run `hermes kanban "
        "comment-archive restore --all`, then again" if n else "")


def _left_behind(conn):
    from hermes_cli import kanban_db_capture as cap, kanban_linear_out as lo

    left = list(cap.linear_left_behind(conn))
    return "a mapped card is missing or excluded" + (f": {lo.first_ids(left)}" if left else "")


UNSETTLED = "local changes, pause or conflicts remain"
UNPOLLED = "no successful poll says when Linear was last read; run an ordinary linear-sync"


def _owned(conn, board, settings, enrollment):
    """Inside the board sync lock, a transaction and the witness lock: (capture, witness path, witness)."""
    from hermes_cli import kanban_db_capture as cap, kanban_linear_out as lo

    now = cap._verify(conn, enrollment.namespace, enrollment.enrollment_id)
    _guard_intact(conn)
    db, opened = _bound(conn)
    path, expected_scope = _path(db), scope(board, settings)
    obj = read(path)
    obj = _check_owner(path, obj, now.enrollment_id, expected_scope, opened)
    _require(now.revision >= obj["generation"] and obj["state"] != "retired",
             "checkpoint enrollment retired or local generation went backwards")
    end = _end if settings.get(AS_OF) else _mark_pending
    refused = lo.unrecoverable_cards(conn)
    if refused:   # t_7cf15b0c: a rebuild would refuse this board, also when an older run certified it clean
        end(path, obj)
        raise CheckpointError("; ".join(f"card {card}: {lo.CARD_ID}" for card in refused))
    held = now.paused or conn.execute("SELECT 1 FROM kanban_linear_out_conflict LIMIT 1").fetchone()
    if held and settings.get(AS_OF):   # no local write says so there: Linear may hold another text than at that time
        _end(path, obj)
    _require(not held, UNSETTLED)
    return now, path, obj


def _ready(conn, board, settings, enrollment, tr):
    """:func:`_owned` and the refused texts, once every other local change is confirmed. They are None without the
    :data:`TEXTS` switch: then there may be none either."""
    from hermes_cli.kanban_linear_rebuild import unconfirmed

    owned, named = _owned(conn, board, settings, enrollment), settings.get(TEXTS)
    _require(named or not unconfirmed(conn, draining=True), UNSETTLED)
    return *owned, _refused_texts(conn, tr) if named else None


def _receipts(conn, obj, refused, unsent):
    """:data:`AS_OF`: ``(digests, unread, withheld)`` of this snapshot. ``digests``: the receipt of everything Linear is
    known to hold, by its last read-back, also of a card in ``unsent``. ``unread``: the names a send may have put in
    Linear with no receipt since. A card whose earlier content is in doubt refuses the checkpoint: its next send
    settles it."""
    from hermes_cli import kanban_db_capture as cap, kanban_linear_transport as lt

    named, allowed, scope_ = Withheld(refused), dict(excluded_pairs(obj)), cap.linear_included_cards(conn)
    have = {(kind, key): (rev, value) for kind, key, rev, value in conn.execute(
        f"SELECT kind,key,generation,digest FROM {PROOF}")}
    confirmed = {(kind, key): rev for kind, key, rev in conn.execute("SELECT * FROM kanban_linear_out_confirmed")}
    sent = {(kind, key): rid for kind, key, rid in conn.execute("SELECT * FROM kanban_linear_out_sent")}
    removed = {key: value for key, value in conn.execute(
        f"SELECT key, digest FROM {REMOVALS}")} if _has_table(conn, REMOVALS) else {}
    stamps = dict(conn.execute(f"SELECT key, kind FROM {LINK_STAMPS}")) if _has_table(conn, LINK_STAMPS) else {}
    out, unread = [], {"card": [], "comment": [], "link": []}

    def receipt(kind, key):
        """Is there one, of the confirmed content?"""
        ok = (kind, key) in have and have[(kind, key)][0] == confirmed.get((kind, key))
        never = (kind, key) not in confirmed
        _require(ok or (f"{kind}:{key}" in unsent and (kind != "card" or never)),
                 f"{kind} {key}: no exact read-back of what Linear holds")
        if ok:
            out.append(have[(kind, key)][1])
        else:
            unread[kind].append(key)
        return ok

    mapped = {key: lt.linear_id(rid) for (kind, key), rid in sent.items() if kind == "card" and key not in scope_}
    _require(mapped == allowed, _left_behind(conn))
    there = set(named.stubs)
    for (kind, key) in sent:
        if kind == "card" and key not in allowed and key not in named.stubs and receipt("card", key):
            there.add(key)
            rev, value = have.get(("record", key), (None, None))
            if rev != confirmed[("card", key)]:   # confirmed before the board had the switch: the card is what was sent
                _require(f"card:{key}" not in unsent, f"card {key}: no exact read-back of its status")
                now = cap._state(conn, "card", key) or {}
                value = projection_proof(["record", key, now.get("status"), now.get("priority")])
            out.append(value)
    _require(there, "no supported cards")
    skipped = cap.linear_comment_ids(conn, {*allowed, *unread["card"]})
    for (kind, key) in sent:
        parent, _, child = key.partition(">")
        if kind == "comment" and key not in named.comments and key not in skipped:
            receipt("comment", key)
        elif kind == "link":
            _require((parent in allowed) == (child in allowed), f"link {key}: crosses the excluded identity set")
            if child in allowed or child in unread["card"] or key in named.links:
                continue
            if ("link", key) not in confirmed and key in removed and f"link:{key}" not in unsent:
                out.append(removed[key])   # a typed removal proven by a retired same-scope incarnation
            elif parent not in there and stamps.get(key, "").startswith("active:"):
                unread["link"].append(key)   # a rebuild has no card to hang it on
            else:
                receipt("link", key)
    links = cap.linear_crossing_links(conn)
    ends = {end for parent, child, _ in links for end in (parent, child)}
    return out, {"cards": sorted(unread["card"]), "comments": sorted(map(int, unread["comment"])),
                 "links": sorted(unread["link"])}, _withheld(links, ends - scope_, scope_, sent, ends | scope_, conn=conn)


def _unsent_by_card(unsent):
    """``{card: [1 when the card itself changed, comments, links]}``; a link is its child's."""
    cards = {}
    for ref, touched in unsent.items():
        kind, _, key = ref.partition(":")
        for card in [key.partition(">")[2]] if kind == "link" else touched:
            cards.setdefault(card, [0, 0, 0])[("card", "comment", "link").index(kind)] += 1
    return cards


def _certify_as_of(conn, tr, obj, refused, unsent, at):
    """``obj`` as the clean :data:`AS_OF` witness of this snapshot."""
    receipts, unread, held = _receipts(conn, obj, refused, unsent)
    named = _unsent_by_card(unsent)
    for key in unread["links"]:   # one in Linear whose parent is not: a rebuild lacks it too
        if f"link:{key}" not in unsent:
            named.setdefault(key.partition(">")[2], [0, 0, 0])[2] += 1
    new = {**{k: v for k, v in obj.items() if k not in _CLEAN_ONLY}, **({"withheld": held} if held else {}),
           **({TEXTS: refused} if refused else {}), **_past_cap(conn), **_masked(conn, tr, refused, unread),
           AS_OF: {"at": at, "cards": named, "unread": unread}}
    return {**new, "digest": digest(new, receipts=receipts)}


@contextlib.contextmanager
def _now(path):
    """Under the witness lock, the witness as it is now. None: ``linear-unenrol`` and ``boards rm`` took the board away
    since, with ``--delete`` the directory of the lock file too."""
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(_lock(path))
        except FileNotFoundError:
            last = None
        else:
            last = read(path)
        yield last


def _publish_as_of(conn, board, settings, enrollment, tr, at):
    """:func:`publish` for a board with :data:`AS_OF`. It takes one snapshot between two flushes, under the board sync
    lock, and reads the whole board from it without that lock, the write lock or the witness lock: that takes seconds on a
    big board, and the claims wait for the sync lock (t_40ee483b). A flush that began to send since has ended the witness
    (:func:`_end`), as it does one that is there already: this one is then not written, and returned with the state of
    the one that is there, ``retired`` when none is. A clean one that another publish wrote since stands, also when this
    read fails. With no ``at`` (no poll dates what Linear holds) nothing is certified and a clean witness stands."""
    from hermes_cli import kanban_db as kb, kanban_linear_out as lo
    from hermes_cli.kanban_linear_rebuild import unconfirmed

    db, _ = _bound(conn)
    kb._assert_not_delegated_child_mutation(str(db))
    try:
        with lo.board_sync_lock(conn):
            conn.execute("BEGIN")
            with _lock(_path(db)):
                now, path, obj = _owned(conn, board, settings, enrollment)
                if obj["version"] != FORMAT:
                    _end(path, obj)
                    raise CheckpointError(LEGACY_FORMAT)
        _require(at is not None, UNPOLLED)
        unsent = {} if settings.get(TEXTS) else unconfirmed(conn, draining=True)
        refused = _refused_texts(conn, tr, unsent) if settings.get(TEXTS) else None
        try:
            new = _certify_as_of(conn, tr, {**obj, "generation": now.revision}, refused, unsent, at)
        except CheckpointError:
            with _now(path) as last:   # ended, unenrolled, removed or published anew since: that stays
                if last is not None and last["serial"] == obj["serial"]:
                    _end(path, last)
            raise
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
    with _now(path) as last:
        if last is None:
            return {**new, "state": "retired"}
        if last["serial"] != obj["serial"]:
            return last if last["state"] == "clean" else {**new, "state": last["state"]}
        return _changed(path, new, "clean")


def _certify(path, conn, tr, obj, excluded, refused):
    """Publish ``obj`` clean: the strict projection's rows and withheld sets, from one snapshot, under one digest."""
    held = {}
    rows = list(_rows(conn, tr, excluded, withheld=held, refused=refused))
    obj = {**obj, **({"withheld": held} if held else {}), **({TEXTS: refused} if refused else {}), **_past_cap(conn),
           **_masked(conn, tr, refused)}
    return _changed(path, obj, "clean", digest=digest(obj, rows))


def publish(conn, board, settings, enrollment, tr, at=None):
    """The clean witness, now or already published for this generation; for :data:`AS_OF` one that is not ``clean`` was not
    written (:func:`_publish_as_of`). ``at``: for :data:`AS_OF`, when the last successful poll began, or a time before
    it."""
    from hermes_cli import kanban_db as kb, kanban_linear_out as lo

    if settings.get(AS_OF):
        with lo.sr.one_store_reading():
            return _publish_as_of(conn, board, settings, enrollment, tr, at)
    with lo.board_sync_lock(conn), lo.sr.one_store_reading(), kb.write_txn(conn):
        db, _ = _bound(conn)
        with _lock(_path(db)):
            now, path, obj, refused = _ready(conn, board, settings, enrollment, tr)
            if obj["version"] != FORMAT:
                _mark_pending(path, obj)   # never confirm or republish an old-format digest on an ordinary tick
                raise CheckpointError(LEGACY_FORMAT)
            # A stable idle sync does not scan the provider or re-hash the board.
            if obj["state"] == "clean":
                if now.revision != obj["generation"]:
                    _mark_pending(path, obj)
                    raise CheckpointError("clean checkpoint and local generation disagree")
                if obj.get(TEXTS, {}) == (refused or {}) and {MASKED: obj.get(MASKED)} == (
                        _masked(conn, tr, refused) or {MASKED: None}):
                    return obj
                obj = _changed(path, obj, "pending")   # a release moves no generation: certify today's names
            return _certify(path, conn, tr, {**obj, "generation": now.revision}, excluded_pairs(obj), refused)


def _local_excluded(conn):
    from hermes_cli import kanban_linear_out as lo, kanban_linear_transport as lt

    excluded = lo.excluded_cards(conn)
    return sorted([key, lt.linear_id(rid)] for kind, key, rid in conn.execute("SELECT * FROM kanban_linear_out_sent")
                  if kind == "card" and key in excluded)


def bootstrap(conn, board, settings, enrollment, tr):
    """Explicit, operator-run certification of an existing enrollment's pending witness.

    One paged provider read (never on an ordinary tick), compared row by row against the exact local projection:
    expected issue identities, exact src, stored description (W7 pair or byte-identical), title, record status and
    priority, actual comment remote ids and exact bytes, typed edges and removals. Mapped excluded cards are
    committed by identity only and must be read back as exactly that set. On any difference nothing is written:
    the witness stays pending and no receipt is added. On agreement the exact receipts are added to the checkpoint's
    own proof table (no execution, mapping or provider write) and the witness is published clean.
    Returns a dict of counts.
    """
    from collections import Counter
    from hermes_cli import kanban_db as kb, kanban_linear_out as lo
    from hermes_cli import kanban_linear_intake as intake, kanban_linear_recovery as recovery

    _require(settings.get(KEY), "checkpoint opt-in is required for this board file")
    with lo.board_sync_lock(conn):
        db, _ = _bound(conn)
        with kb.write_txn(conn), _lock(_path(db)):
            now, path, obj, refused = _ready(conn, board, settings, enrollment, tr)
            if obj["state"] == "clean" and obj["version"] == FORMAT and now.revision == obj["generation"]:
                return {"generation": now.revision, "already_clean": True}
            # A version 1 witness, clean or pending, is recertified by the full comparison below.
            _require(obj["state"] == "pending" or (obj["state"] == "clean" and obj["version"] != FORMAT),
                     f"checkpoint is {obj['state']}")
            pairs = _local_excluded(conn)
            _require(len(pairs) <= EXCLUDED_MAX,
                     f"{len(pairs)} mapped excluded cards exceed the bound of {EXCLUDED_MAX}; operator decision needed")
            base, revision = obj, now.revision
        # The provider read holds the board sync lock (no sync of ours can write) but not the SQLite write lock.
        at = int(time.time())
        inventory = intake.Enrollment(settings["namespace"], settings["workspace_id"], settings["team_id"])
        try:
            _, bindings, relations, texts, details, unscoped = recovery._inventory(
                tr, inventory, True, {tuple(p) for p in pairs}, Withheld(refused))
        except recovery.RecoveryRefused as exc:
            raise CheckpointError(str(exc)) from exc
        remote = Counter(_json(r) for r in visible_rows(bindings, relations, texts, details))
        with kb.write_txn(conn), _lock(_path(db)):
            now, path, obj, again = _ready(conn, board, settings, enrollment, tr)
            _require(now.revision == revision and obj == base and again == refused,
                     "local board or checkpoint changed during bootstrap")
            unproven = []
            attributed = {str(r[2]) for r in visible_rows(bindings, relations, texts, details)
                          if r[0] == "comment" and len(r) == 7}
            local = Counter(_json(r) for r in _rows(conn, tr, {tuple(p) for p in pairs}, unproven, attributed,
                                                       refused=refused))
            missing, extra = local - remote, remote - local
            _require(not missing and not extra,
                     f"provider inventory does not match local source (missing={sum(missing.values())} "
                     f"extra={sum(extra.values())}); nothing certified")
            for kind, key, generation, record in unproven:
                conn.execute(f"INSERT OR REPLACE INTO {PROOF} VALUES (?, ?, ?, ?)",
                             (kind, key, generation, projection_proof(record)))
        # Commit receipts before publishing clean. Recheck under the same lock order:
        # a local writer can commit between transactions even with the sync lock held.
        with kb.write_txn(conn), _lock(_path(db)):
            now, path, obj, again = _ready(conn, board, settings, enrollment, tr)
            _require(now.revision == revision and obj == base and again == refused,
                     "board changed before checkpoint publication")
            next_obj = {**obj, "version": FORMAT, "generation": now.revision}
            for field in ("excluded", *_CLEAN_ONLY):
                next_obj.pop(field, None)
            if pairs:
                next_obj["excluded"] = pairs
            # The ordinary strict projection now holds on its own receipts.
            if settings.get(AS_OF):
                next_obj = _changed(path, _certify_as_of(conn, tr, next_obj, refused, {}, at), "clean")
            else:
                next_obj = _certify(path, conn, tr, next_obj, {tuple(p) for p in pairs}, refused)
            kinds = Counter(json.loads(r)[0] for r in local.elements())
            return {"generation": now.revision, "already_clean": False, "cards": kinds["card"],
                    "comments": kinds["comment"], "links": kinds["active"] + kinds["removed"],
                    "receipts": len(unproven), "excluded": len(pairs), "unscoped": unscoped,
                    "withheld": withheld_count(next_obj), TEXTS: next_obj.get(TEXTS)}


def digest(witness, rows=(), receipts=None):
    """``receipts``: of the rows, where the publisher of an :data:`AS_OF` witness has no rows."""
    h = hashlib.sha256()
    head = [DOMAIN, witness["scope"], witness["incarnation"], witness["generation"]]
    if "excluded" in witness:   # the excluded identity set is committed with the rows, separately from them
        head += ["excluded", len(witness["excluded"]), witness["excluded"]]
    if "withheld" in witness:
        head += ["withheld", witness["withheld"]]
    if TEXTS in witness:
        head += [TEXTS, witness[TEXTS]]
    if PAST_CAP in witness:
        head += [PAST_CAP, witness[PAST_CAP]]
    if MASKED in witness:
        head += [MASKED, witness[MASKED]]
    if AS_OF in witness:
        head += [AS_OF, witness[AS_OF]]
        lines = [r.encode("ascii") for r in (map(projection_proof, rows) if receipts is None else receipts)]
    else:
        lines = map(_json, rows)
    h.update(_json(head) + b"\n")
    for row in sorted(lines):
        h.update(row + b"\n")
    return h.hexdigest()
