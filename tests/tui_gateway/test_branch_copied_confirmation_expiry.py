"""An approval phrase in a row a branch COPIED from its parent is never sent as fresh on the branch (t_99358386).

Both branch writers stamp the copies "now" (they keep that time: list order, last-active and auto-archive read
it). The request copy alone treats a copied confirmation as older than any expiry, on the branch's first request
and on a cold resume of it; a confirmation typed on the branch afterwards is aged by its own time, as before.
Writers: /branch (``_persist_branch`` + ``_BRANCH_COPY_FIELDS``), the Desktop seeded ``session.create``
(``_seed_branch_row``), and its first-submit fallback (``_ensure_session_db_row`` + ``_persist_branch_seed``).
"""

import contextlib
import json
import threading
import time

import pytest

from agent.replay_cleanup import _EXPIRED_CONFIRMATION_SENTINEL as SENTINEL
from tests.tui_gateway.test_resume_confirmation_expiry import CONFIRMATION, PATHS, _first_request_wire, _resume_session
from tui_gateway import server
from hermes_state import SessionDB

WRITERS = ["branch", "seeded", "seed-fallback"]
TYPED = "confirm reboot"
DAY = 86400.0


def _parent(db, age, *, confirm=True):
    db.create_session("P", source="tui")
    now = time.time()
    rows = [("user", "please shut the host down", 7200), ("assistant", "Reply with the confirmation phrase.", 7199),
            ("user", CONFIRMATION if confirm else "thanks, not now", age), ("assistant", "Acknowledged.", age - 1)]
    for role, text, row_age in rows:
        db.append_message("P", role, text, timestamp=now - row_age)


def _branch(db, writer, monkeypatch):
    """Branch P into ``s1`` through ``writer``; returns the live history the new session starts with."""
    monkeypatch.setattr(server, "_session_db", lambda _session: contextlib.nullcontext(db))
    monkeypatch.setattr(server, "_workdir_owner_db", lambda _session, _msg=None: contextlib.nullcontext(db))
    if writer == "branch":
        parent = {"session_key": "P", "history": [], "history_lock": threading.RLock()}
        history = server._branch_source_history(db, parent, "P")
        server._persist_branch(db, "s1", "P", "branch", history, source="tui", cwd=None, profile_name=None,
                               model="m", copy_fields=server._BRANCH_COPY_FIELDS)
        return history
    # The Desktop client sends role + content only: no source row identity, no time.
    history = [{"role": m["role"], "content": m["content"]} for m in db.get_messages("P")]
    if writer == "seeded":
        record = {"session_key": "s1", "cwd": "/tmp"}
        server._seed_branch_row(record, "s1", "P", history, "desktop", None)
        assert record.get("_branch_seed_persisted"), "the seeded branch row was written at create"
        return history
    session = {"session_key": "s1", "parent_session_id": "P", "seeded": True, "history": history,
               "history_lock": threading.RLock(), "source": "desktop", "cwd": "/tmp"}
    assert server._ensure_session_db_row(session) is not False
    server._persist_branch_seed(session)
    assert session.get("_branch_seed_persisted")
    return history


def _warm(history):
    return {"session_key": "s1", "history": history, "history_lock": threading.RLock()}


def _type_on_branch(db, history, age):
    """The person types a new approval on the branch after it was made (stored and live, as a turn leaves it)."""
    now = time.time()
    for role, text, row_age in (("user", "now reboot it", age + 2), ("assistant", "Reply with the phrase.", age + 1),
                                ("user", TYPED, age), ("assistant", "Rebooting.", age - 1)):
        row_id = db.append_message("s1", role, text, timestamp=now - row_age)
        history.append({"role": role, "content": text, "timestamp": now - row_age, "_row_id": row_id})


@pytest.mark.parametrize("writer", WRITERS)
@pytest.mark.parametrize("age", [3600, 5])
def test_copied_confirmation_is_never_fresh_on_the_branch_first_request(tmp_path, monkeypatch, writer, age):
    db = SessionDB(tmp_path / "state.db")
    try:
        _parent(db, age)
        history = _branch(db, writer, monkeypatch)
        wire = _first_request_wire(_warm(history), monkeypatch)
        assert CONFIRMATION not in wire and SENTINEL in wire
        assert '"timestamp"' not in wire
        # Nothing stored changes: the copies keep the time the branch gave them, the text stays as typed.
        assert [m["content"] for m in db.get_messages("s1")][2] == CONFIRMATION
        assert all(time.time() - m["timestamp"] < 60 for m in db.get_messages("s1"))
    finally:
        db.close()


@pytest.mark.parametrize("writer", WRITERS)
@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("age", [3600, 5])
def test_copied_confirmation_is_never_fresh_after_a_cold_resume_of_the_branch(tmp_path, monkeypatch, writer, path, age):
    db = SessionDB(tmp_path / "state.db")
    try:
        _parent(db, age)
        _branch(db, writer, monkeypatch)
        wire = _first_request_wire(_resume_session(db, path, monkeypatch), monkeypatch)
        assert CONFIRMATION not in wire and SENTINEL in wire
        assert '"timestamp"' not in wire
    finally:
        db.close()


@pytest.mark.parametrize("writer", WRITERS)
@pytest.mark.parametrize("cold", [False, True])
@pytest.mark.parametrize(("age", "expired"), [(5, False), (120, True)])
def test_confirmation_typed_on_the_branch_is_aged_as_today(tmp_path, monkeypatch, writer, cold, age, expired):
    db = SessionDB(tmp_path / "state.db")
    try:
        _parent(db, 3600)
        history = _branch(db, writer, monkeypatch)
        _type_on_branch(db, history, age)
        session = _resume_session(db, "restore", monkeypatch) if cold else _warm(history)
        wire = _first_request_wire(session, monkeypatch)
        assert (TYPED in wire) == (not expired)
        assert CONFIRMATION not in wire, "the copied one is still expired"
    finally:
        db.close()


def test_compaction_child_inheriting_the_branch_marker_is_not_a_branch(tmp_path, monkeypatch):
    """A continuation copies model_config verbatim; its own first rows are not branch copies."""
    db = SessionDB(tmp_path / "state.db")
    try:
        _parent(db, 3600)
        db.create_session("s1", source="tui", parent_session_id="P",
                          model_config={"_branched_from": "OTHER", "_branch_copied_rows": 4})
        now = time.time()
        row_id = None
        for role, text, row_age in (("user", "reboot", 7), ("assistant", "phrase?", 6), ("user", TYPED, 5)):
            row_id = db.append_message("s1", role, text, timestamp=now - row_age)
        history = [{"role": "user", "content": TYPED, "timestamp": now - 5, "_row_id": row_id}]
        monkeypatch.setattr(server, "_session_db", lambda _session: contextlib.nullcontext(db))
        assert server._replay_row_timestamps({"session_key": "s1"}, history) == {}
    finally:
        db.close()


# --- Controls: the branch's stored times are what they are on main, so their readers agree with main ---

def test_new_branch_of_a_40_day_old_chat_keeps_main_list_order_last_active_and_archive(tmp_path, monkeypatch):
    db = SessionDB(tmp_path / "state.db")
    try:
        now = time.time()
        db.create_session("P", source="tui")
        db.append_messages_batch("P", [{"role": "user", "content": CONFIRMATION, "timestamp": now - 40 * DAY},
                                       {"role": "assistant", "content": "ack", "timestamp": now - 40 * DAY + 5}])
        db.create_session("X", source="tui")
        db.append_messages_batch("X", [{"role": "user", "content": "x q", "timestamp": now - 3600},
                                       {"role": "assistant", "content": "x a", "timestamp": now - 3590}])
        _branch(db, "branch", monkeypatch)
        rows = db.list_sessions_rich(limit=10, order_by_last_active=True)
        assert [r["id"] for r in rows] == ["s1", "X", "P"]
        assert now - next(r for r in rows if r["id"] == "s1")["last_active"] < 60
        db.archive_stale_sessions(30)
        with db._read_ctx() as conn:
            assert [r[0] for r in conn.execute("SELECT id FROM sessions WHERE archived=1 ORDER BY id")] == ["P"]
    finally:
        db.close()


@pytest.mark.parametrize("writer", WRITERS)
def test_branch_without_approval_rows_sends_the_same_bytes(tmp_path, monkeypatch, writer):
    db = SessionDB(tmp_path / "state.db")
    try:
        _parent(db, 3600, confirm=False)
        history = _branch(db, writer, monkeypatch)
        opened = []
        monkeypatch.setattr(server, "_session_db", lambda _s: opened.append(1) or contextlib.nullcontext(db))
        assert server._replay_row_timestamps(_warm(history), history) == {}
        assert opened == [], "no confirmation row: the store is not read for the request copy"
        wire = _first_request_wire(_warm([dict(m) for m in history]), monkeypatch)
        monkeypatch.setattr(server, "_replay_row_timestamps", lambda *_a: {})
        assert _first_request_wire(_warm([dict(m) for m in history]), monkeypatch) == wire
        assert json.loads(wire)[-1]["content"] == "are you there?"
    finally:
        db.close()


# --- Prism round 1 (#815 @19c83ae899): an approval the agent's alternation repair absorbed is still a copy ---

@pytest.mark.parametrize("writer", WRITERS)
def test_copied_confirmation_absorbed_by_alternation_repair_is_never_fresh(tmp_path, monkeypatch, writer):
    """Warm: the agent merges a copied plain user row with the copied approval after the gateway staged the map;
    the merged row keeps the plain row's id and lists the approval's id as absorbed (Prism 7cb089980d58)."""
    db = SessionDB(tmp_path / "state.db")
    try:
        db.create_session("P", source="tui")
        now = time.time()
        for role, text in (("user", "review this"), ("user", CONFIRMATION), ("assistant", "noted")):
            db.append_message("P", role, text, timestamp=now - 5)
        history = _branch(db, writer, monkeypatch)
        wire = _first_request_wire(_warm(history), monkeypatch)
        assert CONFIRMATION not in wire and SENTINEL in wire
    finally:
        db.close()


# --- F77 finding 2 (#815 @20818d39de): the branch-marker read cannot change the untimed-row lookup ---

class _RaisingDB:
    """Delegates to the real store; ``fail`` names the one marker-read method that raises."""

    def __init__(self, db, fail):
        self._db, self._fail = db, fail

    def __getattr__(self, name):
        attr = getattr(self._db, name)
        if name == "get_session" and self._fail == "get_session":
            def boom(*_a, **_k):
                raise RuntimeError("forced get_session failure")
            return boom
        if name == "get_messages" and self._fail == "first-n":
            def first_n(*a, **k):
                if k.get("include_inactive") and k.get("limit"):
                    raise RuntimeError("forced first-N read failure")
                return attr(*a, **k)
            return first_n
        return attr


def _set_raw_model_config(tmp_path, key, raw):
    import sqlite3
    conn = sqlite3.connect(tmp_path / "state.db")
    try:
        conn.execute("UPDATE sessions SET model_config=? WHERE id=?", (raw, key))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("raw", [
    "{not json", '"a string"', "[4]", "4",
    json.dumps({"_branch_copied_rows": "4"}), json.dumps({"_branch_copied_rows": -1}),
    json.dumps({"_branch_copied_rows": True}), json.dumps({"_branch_copied_rows": 2.5}),
])
@pytest.mark.parametrize("path", ["restore", "hydrate"])
def test_odd_marker_on_a_non_branch_session_still_sends_the_sentinel(tmp_path, monkeypatch, raw, path):
    from tests.tui_gateway.test_resume_confirmation_expiry import _persist
    db = _persist(tmp_path, age=3600)
    try:
        _set_raw_model_config(tmp_path, "s1", raw)
        wire = _first_request_wire(_resume_session(db, path, monkeypatch), monkeypatch)
        assert CONFIRMATION not in wire and SENTINEL in wire
    finally:
        db.close()


def test_get_session_raising_on_a_non_branch_session_still_sends_the_sentinel(tmp_path, monkeypatch):
    from tests.tui_gateway.test_resume_confirmation_expiry import _persist
    db = _persist(tmp_path, age=3600)
    try:
        session = _resume_session(db, "restore", monkeypatch)
        monkeypatch.setattr(server, "_session_db", lambda _s: contextlib.nullcontext(_RaisingDB(db, "get_session")))
        wire = _first_request_wire(session, monkeypatch)
        assert CONFIRMATION not in wire and SENTINEL in wire
    finally:
        db.close()


@pytest.mark.parametrize("writer", WRITERS)
def test_first_n_read_raising_on_a_branch_falls_back_to_the_main_lookup(tmp_path, monkeypatch, writer):
    """The marker read fails: no copied rows, and the untimed lookup ages the hour-old row as on main."""
    db = SessionDB(tmp_path / "state.db")
    try:
        _parent(db, 3600)
        _branch(db, writer, monkeypatch)
        session = _resume_session(db, "restore", monkeypatch)
        monkeypatch.setattr(server, "_session_db", lambda _s: contextlib.nullcontext(_RaisingDB(db, "first-n")))
        rows = {m["_row_id"]: m for m in session["history"] if m.get("_row_id")}
        stamps = server._replay_row_timestamps(session, session["history"])
        assert stamps and all(v > 0 for v in stamps.values()), "main's lookup ran: the stored copy time, not 0.0"
        assert set(stamps) <= set(rows)
    finally:
        db.close()


@pytest.mark.parametrize("writer", WRITERS)
def test_branch_with_a_good_marker_still_expires_its_copies(tmp_path, monkeypatch, writer):
    db = SessionDB(tmp_path / "state.db")
    try:
        _parent(db, 3600)
        _branch(db, writer, monkeypatch)
        session = _resume_session(db, "restore", monkeypatch)
        assert set(server._replay_row_timestamps(session, session["history"]).values()) == {0.0}
        wire = _first_request_wire(session, monkeypatch)
        assert CONFIRMATION not in wire and SENTINEL in wire
    finally:
        db.close()
