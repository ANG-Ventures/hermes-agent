# SCHEDULE: manual (imported by linear_rehearse.py only)
"""For ``linear_rehearse.py``: what an earlier, rolled-back enrolment of a copied board left in Linear.

:func:`seed` puts it into the fake provider, from the id map the copy kept. The records are made by the real sync, run
over a second copy that holds only what was confirmed in Linear, so each keeps its id. The board knows today's text of a card and
only a hash of the text Linear has: where the two differ the fake gets a made-up text, and the rehearsed copy's hashes are
set to it. The same for a status: a card that is closed now was ``ready``. A revision with an id that Linear never
confirmed is taken as not there, except the card of a confirmed comment, the child of a confirmed link (both are on its
issue) and the parent of one when Linear answered a write of it. The parent of a confirmed link may never have been sent, a
refused card say: the link is there, the parent's issue is not. The hash of a text about to be sent proves no send: a parent
with only that is taken as not there and named as uncertain.
Comments people wrote in Linear are not made.

:func:`enrol_and_roll_back` gives a made-up board such an earlier enrolment.
"""
from __future__ import annotations

import contextlib
import re
import shutil
import sys
from pathlib import Path

CLOSED = ("done", "archived", "cancelled")
NOT_SENT = "a card Linear never got " + "x" * 512   # over the cap of a title: the send filter refuses it
_LIMITS = ("LARGE_MAX_CARDS", "LARGE_MAX_COMMENTS", "COMPACT_MAX_CARDS", "COMPACT_MAX_COMMENTS", "SPLIT_MAX_CARDS",
           "SPLIT_MAX_COMMENTS", "NEW_COMMENTS_PER_RUN")


class NotRepeated(Exception):
    """The earlier enrolment cannot be made in the fake; the message holds ids, counts and codes, no card text."""


@contextlib.contextmanager
def _unlimited(fake, *, issue_comments=None):
    """The earlier enrolment had other limits and many runs; here it is one."""
    from hermes_cli import kanban_linear_out as lo, kanban_mirror_egress as eg
    names = [*((lo, n) for n in _LIMITS), (eg, "MAX_CARDS"), (eg, "MAX_COMMENTS"), (fake, "hourly")]
    before = [(where, n, getattr(where, n)) for where, n in names]
    limits = fake.issue_comments, fake.comment_rate, fake.limit_fails_batch
    try:
        for where, n in names:
            setattr(where, n, sys.maxsize)
        fake.issue_comments, fake.comment_rate, fake.limit_fails_batch = issue_comments, None, False
        yield
    finally:
        for where, n, value in before:
            setattr(where, n, value)
        fake.issue_comments, fake.comment_rate, fake.limit_fails_batch = limits


def _sync(board: str, verb) -> None:
    """``linear-sync`` until a run confirms nothing more."""
    from hermes_cli import kanban_db_connect as kbc, kanban_linear_rebuild as klr
    left = None
    while True:
        rc, _, err = verb("--board", board, "linear-sync")
        if rc in (1, 2):
            refusal = next((line for line in err.splitlines() if line.startswith("kanban: ")), f"exit {rc}")
            raise NotRepeated(f"the earlier enrolment cannot be repeated: {refusal[:300]}")
        with kbc.connect_closing(board=board) as conn:
            before, left = left, set(klr.unconfirmed(conn))
        if not left or left == before:
            return


def _confirmed(conn) -> tuple[set, set, list]:
    """``(kind, key)`` of everything a rolled-back enrolment read back from Linear, and those of its cards that were sent
    and never confirmed themselves: a confirmed comment is on its card's issue and a confirmed link on its child's, so
    those issues are there. The link says nothing of its parent's: that one counts when a text of it was read back or
    Linear's reply to a write of it was kept. Last, the parents that may be there: a send was begun, no reply is known."""
    from hermes_cli import kanban_linear_transport as lt
    tables = [n for n, in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    names = [n for n in tables if re.fullmatch(r"kanban_linear_out_unenrolled_[0-9a-f]{32}_confirmed", n)]
    card_of = {str(cid): card for cid, card in conn.execute("SELECT id, task_id FROM task_comments")}
    for name in tables:   # comments deleted on the board since they were sent
        if re.fullmatch(r"kanban_capture_unenrolled_[0-9a-f]{32}_retained", name):
            card_of |= {str(cid): card for cid, card in conn.execute(f'SELECT comment_id, task_id FROM "{name}"')}
    ids = {(kind, key): rid for kind, key, rid in conn.execute("SELECT kind, key, remote_id FROM kanban_linear_out_sent")}
    sent = set(ids)
    got = {tuple(r) for n in names for r in conn.execute(f'SELECT kind, key FROM "{n}"')} & sent
    replied = {iid for iid, in conn.execute("SELECT linear_id FROM kanban_linear_out_stored WHERE kind = 'card'")
               } if "kanban_linear_out_stored" in tables else set()
    texts = conn.execute("SELECT card, hash IS NOT NULL FROM kanban_linear_out_text").fetchall()
    went = {card for card, read_back in texts if read_back} | {
        key for (kind, key), rid in ids.items() if kind == "card" and lt.linear_id(rid) in replied}
    links = [key.split(">") for kind, key in got if kind == "link"]
    held = {card_of.get(key) for kind, key in got if kind == "comment"} | {child for _, child in links}
    unread = {("card", card) for card in held | {parent for parent, _ in links if parent in went}} & sent - got
    there = got | unread
    begun = {card for card, _ in texts}   # a card the send filter refused has none, only its id
    return there, unread, sorted({p for p, _ in links if p in begun and ("card", p) in sent - there})


def _as_it_was(conn, there: set) -> tuple[list, int]:
    """Turn this copy into the board as Linear has it: ``(links removed there, cards with a made-up text)``."""
    from hermes_cli import kanban_db as kb, kanban_linear_out as lo
    cards = {key for kind, key in there if kind == "card"}
    stamps = lo.newest_link_stamps(conn)
    links = {f"{p}>{c}": f"active:{kind or kb.DEFAULT_LINK_KIND}" for p, c, kind in conn.execute(
        "SELECT parent_id, child_id, kind FROM task_links")} | stamps
    links = {key: links[key].partition(":") for kind, key in there if kind == "link" and key in links}
    links = {key: (mode, kind) for key, (mode, _, kind) in links.items() if kind and key.partition(">")[2] in cards}
    guards = {(card, field): value for card, field, value in conn.execute(
        "SELECT card, field, COALESCE(hash, sent_hash) FROM kanban_linear_out_text")}
    tables = [n for n, in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    made_up = 0
    with kb.write_txn(conn):
        conn.execute("CREATE TEMP TABLE there (kind TEXT, key TEXT, PRIMARY KEY (kind, key))")
        conn.executemany("INSERT INTO there VALUES (?, ?)", there)
        for name in tables:
            if re.fullmatch(r"kanban_capture_unenrolled_[0-9a-f]{32}_retained", name):
                conn.execute(f'INSERT OR IGNORE INTO task_comments (id, task_id, author, body, created_at) SELECT comment_id, '
                             f'task_id, author, body, created_at FROM "{name}"')
        conn.execute("DELETE FROM task_links")
        conn.execute("DELETE FROM task_comments WHERE CAST(id AS TEXT) NOT IN (SELECT key FROM there WHERE kind = 'comment')")
        conn.execute("DELETE FROM tasks WHERE id NOT IN (SELECT key FROM there WHERE kind = 'card')")
        conn.execute("DELETE FROM kanban_linear_out_sent WHERE (kind, key) NOT IN (SELECT kind, key FROM there)")
        for card in cards - {i for i, in conn.execute("SELECT id FROM tasks")}:   # deleted since
            kb._insert_task_row(conn, {"id": card, "title": "a deleted card", "status": "ready", "created_at": 0})
        for card, title, body, status, priority in conn.execute("SELECT id, title, body, status, priority FROM tasks").fetchall():
            header, text = lo.split_body(body)
            old_title = title if guards.get((card, "title")) == lo.text_hash(title) else f"earlier title of {card}"
            old_body = body if guards.get((card, "body")) == lo.text_hash(text) else f"{header}earlier text of {card}"
            made_up += (old_title, old_body) != (title, body)
            bucket = guards.get((card, "priority"))
            if bucket is not None and bucket != str(lo.priority_bucket(priority)):
                priority = {str(b): p for p, b in lo.PRIORITY_OUT}.get(bucket, 0)
            conn.execute("UPDATE tasks SET title = ?, body = ?, status = ?, priority = ? WHERE id = ?",
                         (old_title, old_body, "ready" if status in CLOSED else status, priority, card))
        for card in {key.partition(">")[0] for key in links} - cards:   # its link is in Linear, itself is not: refused again
            kb._insert_task_row(conn, {"id": card, "title": NOT_SENT, "status": "ready", "created_at": 0})
        conn.executemany("INSERT INTO task_links (parent_id, child_id, kind) VALUES (?, ?, ?)",
                         [(*key.split(">"), kind) for key, (_, kind) in links.items()])
        for name in tables:   # it was never enrolled, but the ids are there and say whose they are
            if (re.match(r"kanban_(capture|linear_out)_unenrolled_", name) and not name.endswith(("_meta", "_format"))
                    or re.match(r"kanban_linear_(checkpoint|in_unenrolled)_|linear_in_", name)
                    or name in ("kanban_linear_out_text", "kanban_linear_out_stored")):
                conn.execute(f'DROP TABLE "{name}"')
        conn.execute("DROP TRIGGER IF EXISTS linear_in_comments_gc")
    return [key.split(">") for key, (mode, _) in links.items() if mode == "deleted"], made_up


def seed(board: str, fake, home: Path, work: Path, verb, at_home) -> dict:
    """Fill ``fake`` with what the copied ``board`` in ``home`` has in Linear; the counts, and what could not be made."""
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_linear_checkpoint as cp
    from hermes_cli import kanban_comment_archive as ca, kanban_linear_transport as lt
    was = work / f"earlier-{board}"
    was.mkdir()
    shutil.copyfile(home / "config.yaml", was / "config.yaml")
    for name in ("secrets", "state", "config"):   # the same secret stores judge the texts
        if (home / name).exists():
            (was / name).symlink_to(home / name)
    with kbc.connect_closing(board=board) as conn:
        ids = {tuple(r) for r in conn.execute("SELECT kind, key FROM kanban_linear_out_sent")}
        with at_home(was):
            dest = kb.kanban_db_path(board)
        dest.parent.mkdir(parents=True, exist_ok=True)
        conn.execute("VACUUM INTO ?", (str(dest),))
        archive = kb.kanban_db_path(board).with_name(ca.ARCHIVE_NAME)
    if archive.exists():   # read only: Linear holds the comments that were moved there too
        dest.with_name(ca.ARCHIVE_NAME).symlink_to(archive)
    with at_home(was), _unlimited(fake):
        with kbc.connect_closing(board=board) as conn:
            if not ca.enrol_refusal(conn, board):   # else what is lost is named below
                with kb.write_txn(conn):
                    ca.enrol_restore(conn, board)
            there, unread, uncertain = _confirmed(conn)
            removed, made_up = _as_it_was(conn, there)
            have = {str(cid) for cid, in conn.execute("SELECT id FROM task_comments")}
        if lost := sorted(f"comment {key}" for kind, key in there if kind == "comment" and key not in have):
            return {"not_made": lost}   # Linear holds them and the copy has no text of them: nothing is worth a sync
        _sync(board, verb)
        if removed:
            with kbc.connect_closing(board=board) as conn, kb.write_txn(conn):
                conn.executemany("DELETE FROM task_links WHERE parent_id = ? AND child_id = ?", removed)
            _sync(board, verb)
        with kbc.connect_closing(board=board) as conn:
            now = {tuple(r) for r in conn.execute("SELECT kind, key FROM kanban_linear_out_confirmed")} & there
            texts = conn.execute("SELECT card, field, hash FROM kanban_linear_out_text WHERE hash IS NOT NULL").fetchall()
            stored = conn.execute("SELECT kind, linear_id, sent_hash, stored_hash FROM kanban_linear_out_stored").fetchall()
    # what Linear has of an unread card is our last send, not a confirmed text
    texts = [(card, field, *((None, value) if ("card", card) in unread else (value, None)))
             for card, field, value in texts if ("card", card) in now]
    with kbc.connect_closing(board=board) as conn, kb.write_txn(conn):
        conn.executemany("INSERT OR REPLACE INTO kanban_linear_out_text (card, field, hash, sent_hash) VALUES (?, ?, ?, ?)",
                         texts)
        conn.executemany("INSERT OR REPLACE INTO kanban_linear_out_stored VALUES (?, ?, ?, ?)", [tuple(r) for r in stored])
        issues = [lt.linear_id(rid) for key, rid in conn.execute(
            "SELECT key, remote_id FROM kanban_linear_out_sent WHERE kind = 'card'") if ("card", key) in now]
    witness = cp._path(cp.operational_path(kb.kanban_db_path(board)))
    if obj := cp.read(witness):   # it names the board file by inode, and this copy has another one
        cp._store(witness, {**obj, "file": cp._file(kb.kanban_db_path(board))})
    fake.http.clear()   # none of these requests is one of the rehearsed enrolment
    fake.sizes.clear()
    fake.quota = []
    fake.seconds = 0.0
    return {**{f"{kind}s": sum(k == kind for k, _ in now) for kind in ("card", "comment", "link")},
            "made_up_texts": made_up, "unconfirmed": len(ids - there), "uncertain": uncertain,
            "not_made": sorted(f"{k} {key}" for k, key in there - now),
            "most_comments": max((len(fake._comments_of(iid)) for iid in issues), default=0)}


def enrol_and_roll_back(board: str, fake, verb) -> None:
    """The made-up board gets an earlier enrolment: its first card up to Linear's comment limit, a card closed; then it
    is rolled back, and cards are made, commented, closed, reopened, retitled and unlinked. The ids of 40 comments that
    were never sent stay, as code from before the comment cap left them."""
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_linear_out as lo

    def status(cards, value):
        with kbc.connect_closing(board=board) as conn, kb.write_txn(conn):
            conn.executemany("UPDATE tasks SET status = ? WHERE id = ?", [(value, card) for card in cards])

    with kbc.connect_closing(board=board) as conn:
        cards = [i for i, in conn.execute("SELECT id FROM tasks WHERE status = 'ready' ORDER BY id")]
    with _unlimited(fake, issue_comments=2000):
        _sync(board, verb)
        status(cards[70:71], "done")
        _sync(board, verb)
        rc, _, err = verb("--board", board, "linear-unenrol")
        if names := re.findall(r"'((?:card|comment|link):[^']+)'", err):
            rc, _, err = verb("--board", board, "linear-unenrol", *(arg for name in names for arg in ("--name", name)))
    if rc:
        raise NotRepeated("the made-up board could not be rolled back")
    status(cards[70:71], "ready")
    status(cards[80:120], "done")
    with kbc.connect_closing(board=board) as conn:
        late = [str(kb.add_comment(conn, cards[0], "lane-b", f"not sent, number {n}")) for n in range(40)]
        with kb.write_txn(conn):
            conn.executemany("INSERT INTO kanban_linear_out_sent (kind, key, remote_id) VALUES ('comment', ?, ?)",
                             [(key, lo._derived_remote_id("earlier", "comment", key)) for key in late])
        new = [kb.create_task(conn, title=f"made while rolled back, number {n}") for n in range(30)]
        for n, card in enumerate([*cards[::4], *new]):
            kb.add_comment(conn, card, "lane-b", f"written while rolled back, number {n}")
        for card in cards[10:20]:
            kb.edit_task(conn, card, title=f"retitled while rolled back {card}")
        for parent, child in [*zip(cards[::5], cards[1::5])][3:6]:
            kb.unlink_tasks(conn, parent, child)
