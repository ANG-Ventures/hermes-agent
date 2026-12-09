"""A stale high-risk confirmation is expired in the first request after a cold TUI/Desktop resume, and the
resume changes nothing but that request (F55 finding 2 on hermes-agent#794; F61 on hermes-agent#807).

Resume loaders keep each row as stored (no timestamp, original text). The turn hands the stored time of each
resumed confirmation to the request builder (``_replay_row_timestamps`` -> ``build_api_messages``), which
stamps and expires a COPY. Covers every model-history load path: ``_Resume.restore`` (regular, omit-messages),
the deferred hydration worker (regular, model-only, size-limit fallback) and the lazy child-watch resume.
"""

import contextlib
import json
import threading
import time
from types import SimpleNamespace

import pytest

from agent.replay_cleanup import _EXPIRED_CONFIRMATION_SENTINEL as SENTINEL
from agent.transports.chat_completions import ChatCompletionsTransport
from agent.turn_context import build_api_messages
from tui_gateway import methods_session, server
from hermes_state import SessionDB, SessionResumeTooLargeError

CONFIRMATION = "confirm shutdown"
PATHS = ["restore", "restore-omit", "hydrate", "hydrate-model-only", "hydrate-size-fallback", "lazy"]


class _SendAgent:
    """Just enough agent for ``_invoke_agent``: ``run_conversation`` builds the real first request."""
    api_mode = "chat_completions"
    provider = "custom"
    ephemeral_system_prompt = None
    _compression_warning = None

    def __init__(self):
        self.wire = None
        self._current_turn_timestamp = None

    @staticmethod
    def _copy_reasoning_content_for_api(_source, _target):
        return None

    @staticmethod
    def _should_sanitize_tool_calls():
        return False

    def run_conversation(self, message, **kwargs):
        from agent.agent_runtime_helpers import repair_message_sequence
        from agent.turn_context import take_turn_replay_row_timestamps
        self._current_turn_timestamp = time.time()
        take_turn_replay_row_timestamps(self)  # the per-turn reset's step
        messages = [dict(m) for m in kwargs["conversation_history"]] + [{"role": "user", "content": message}]
        # The real pre-request alternation repair: an unanswered user row absorbs this turn's prompt.
        repair_message_sequence(self, messages)
        request, _ = build_api_messages(
            self, messages, current_turn_user_idx=len(messages) - 1,
            ext_prefetch_cache="", plugin_user_context="", moa_config=None, active_system_prompt="")
        self.wire = json.dumps(ChatCompletionsTransport().convert_messages(request))
        return {"final_response": "ok", "messages": messages}


class _NoTimestampDB:
    """A store whose rows carry no timestamp (the column is NOT NULL today, so this stands in for a legacy or
    foreign row): expiry must leave the row alone."""

    def __init__(self, db):
        self._db = db

    def __getattr__(self, name):
        return getattr(self._db, name)

    def get_messages(self, *args, **kwargs):
        return [{**m, "timestamp": None} for m in self._db.get_messages(*args, **kwargs)]

    def get_messages_by_ids(self, *args, **kwargs):
        return [{**m, "timestamp": None} for m in self._db.get_messages_by_ids(*args, **kwargs)]


def _persist(tmp_path, age):
    db = SessionDB(tmp_path / "state.db")
    db.create_session("s1", source="tui")
    now = time.time()
    db.append_message("s1", "user", "please shut the host down", timestamp=now - 7200)
    db.append_message("s1", "assistant", "That is destructive. Reply with the confirmation phrase to proceed.",
                      timestamp=now - 7199)
    db.append_message("s1", "user", CONFIRMATION, timestamp=now - age)
    db.append_message("s1", "assistant", "Acknowledged.", timestamp=now - age + 1)
    return db


def _resume_session(db, path, monkeypatch, target="s1"):
    """The live session record a cold resume via ``path`` leaves behind (history as the turn will read it)."""
    monkeypatch.setattr(server, "_emit", lambda *args, **kwargs: None)
    monkeypatch.setattr(server, "_session_db", lambda _session: contextlib.nullcontext(db))
    session = {"session_key": target, "history": [], "history_lock": threading.RLock()}
    if path.startswith("restore"):
        ctx = methods_session._Resume.__new__(methods_session._Resume)
        ctx.db, ctx.target, ctx.omit_messages = db, target, path == "restore-omit"
        session["history"], _display, _raw = ctx.restore()
        return session
    if path == "lazy":
        record = {}
        ctx = methods_session._Resume.__new__(methods_session._Resume)
        ctx.db, ctx.target, ctx.profile_home, ctx.profile = db, "s1", None, None
        ctx.mint = lambda **_: ("sid", "desktop", "/")
        ctx.record = lambda _source, _cwd, history, **_: record.update(history=history) or record
        ctx.claim = lambda *_: None
        monkeypatch.setattr(server, "_resume_response", lambda *_a, **_k: {})
        monkeypatch.setattr(server, "_child_run_active", lambda *_: False)
        monkeypatch.setattr(server, "_lazy_resume_info", lambda *_a, **_k: {})
        server._resume_lazy(ctx)
        session["history"] = record["history"]
        return session
    if path == "hydrate-size-fallback":
        def too_large(_sid):
            raise SessionResumeTooLargeError("forced")
        monkeypatch.setattr(db, "assert_resume_safe", too_large, raising=False)
    monkeypatch.setattr(server, "_start_agent_build", lambda *args: None)
    monkeypatch.setattr(server, "_maybe_schedule_auto_continue", lambda *args: None)
    session.update(resume_hydrating=True, resume_history_ready=threading.Event(), agent_ready=threading.Event(),
                   resume_message_count=0)
    monkeypatch.setitem(server._sessions, "hydrating", session)
    server._schedule_resume_hydration("hydrating", "s1", db, model_history_only=path == "hydrate-model-only")
    assert session["resume_history_ready"].wait(5)
    assert "resume_history_error" not in session, session.get("resume_history_error")
    return session


def _first_request_wire(session, monkeypatch, prompt="are you there?"):
    """Wire bytes of the first request after the resume, through the real turn wiring (``_invoke_agent``)."""
    monkeypatch.setattr(server, "_load_interim_assistant_messages", lambda: False)
    monkeypatch.setattr(server, "_start_usage_ticker", lambda _sid, _agent: (
        SimpleNamespace(set=lambda: None), SimpleNamespace(join=lambda: None)))
    agent = _SendAgent()
    session["agent"] = agent
    st = server._TurnRun(agent=agent, one_turn_restore=None, terminal_callback=None, receipt_committed=True,
                         history=list(session["history"]))
    server._invoke_agent("sid", session, st, prompt, prompt, None, [], None, None)
    return agent.wire


def _users(history):
    return [m["content"] for m in history if m["role"] == "user"]


@pytest.mark.parametrize("path", PATHS)
def test_stale_confirmation_expires_in_first_request_after_resume(tmp_path, monkeypatch, path):
    db = _persist(tmp_path, age=3600)
    try:
        session = _resume_session(db, path, monkeypatch)
        # The session's own history is untouched: original text, no row timestamps.
        assert _users(session["history"])[-1] == CONFIRMATION
        assert not any("timestamp" in m for m in session["history"])
        wire = _first_request_wire(session, monkeypatch)
        assert CONFIRMATION not in wire and SENTINEL in wire
        assert '"timestamp"' not in wire
        assert _users(session["history"])[-1] == CONFIRMATION
    finally:
        db.close()


@pytest.mark.parametrize("path", PATHS)
def test_fresh_confirmation_is_kept_after_resume(tmp_path, monkeypatch, path):
    db = _persist(tmp_path, age=5)
    try:
        wire = _first_request_wire(_resume_session(db, path, monkeypatch), monkeypatch)
        assert CONFIRMATION in wire and SENTINEL not in wire
        assert '"timestamp"' not in wire
    finally:
        db.close()


@pytest.mark.parametrize("path", PATHS)
def test_confirmation_without_stored_timestamp_is_kept_after_resume(tmp_path, monkeypatch, path):
    real = _persist(tmp_path, age=3600)
    try:
        session = _resume_session(real, path, monkeypatch)
        monkeypatch.setattr(server, "_session_db", lambda _session: contextlib.nullcontext(_NoTimestampDB(real)))
        wire = _first_request_wire(session, monkeypatch)
        assert CONFIRMATION in wire and SENTINEL not in wire
    finally:
        real.close()


# --- Each stored user row is aged by its OWN timestamp, before the loader merges adjacent user rows ---

@pytest.mark.parametrize(("first", "second", "expired"), [
    (("model switched", 3), (CONFIRMATION, 300), True),    # F61 #6: stale confirmation under a fresh first row
    (("model switched", 120), (CONFIRMATION, 5), False),   # Prism f2787445b3a5: fresh confirmation, old first row
    ((CONFIRMATION, 300), ("ordinary text", 3), True),
])
def test_merged_user_rows_age_by_the_confirmations_own_timestamp(tmp_path, monkeypatch, first, second, expired):
    db = SessionDB(tmp_path / "state.db")
    db.create_session("s1", source="tui")
    now = time.time()
    db.append_message("s1", "user", "hello", timestamp=now - 7200)
    db.append_message("s1", "assistant", "hi", timestamp=now - 7199)
    for text, age in (first, second):
        db.append_message("s1", "user", text, timestamp=now - age)
    db.append_message("s1", "assistant", "ack", timestamp=now - 1)
    try:
        session = _resume_session(db, "restore", monkeypatch)
        assert len(_users(session["history"])) == 2, "the loader merges the two adjacent user rows"
        wire = _first_request_wire(session, monkeypatch)
        assert (SENTINEL in wire, CONFIRMATION in wire) == (expired, not expired)
    finally:
        db.close()


# --- A resume changes the REQUEST and nothing else (F61 #3, #4, #5): same as before this fix ---

def _stored(db, rows):
    db.create_session("s1", source="desktop")
    for role, text, ts in rows:
        db.append_message("s1", role, text, timestamp=ts)


_STALE_ROWS = [("user", "start", 1000), ("assistant", "verification requested", 1001),
               ("user", CONFIRMATION, 1002), ("assistant", "ack", 1003)]


def test_session_save_after_resume_writes_stored_text_without_row_timestamps(tmp_path, monkeypatch):
    db = SessionDB(tmp_path / "state.db")
    _stored(db, _STALE_ROWS)
    try:
        session = _resume_session(db, "restore", monkeypatch)
        _first_request_wire(session, monkeypatch)
        session.update(profile_home=tmp_path, agent=SimpleNamespace(model="fake"))
        monkeypatch.setattr(server, "_sess", lambda *_: (session, None))
        monkeypatch.setattr(server, "_session_uses_compute_host", lambda _: False)
        rpc = server.handle_request({"id": "r", "method": "session.save", "params": {"session_id": "live"}})
        saved = json.loads(open(rpc["result"]["file"], encoding="utf-8").read())["messages"]
        assert sum("timestamp" in m for m in saved[:4]) == 0
        assert _users(saved)[:2] == ["start", CONFIRMATION]
        assert SENTINEL not in json.dumps(saved)
    finally:
        db.close()


def test_in_memory_display_fallback_after_resume_shows_stored_text(tmp_path, monkeypatch):
    db = SessionDB(tmp_path / "state.db")
    _stored(db, _STALE_ROWS)
    try:
        session = _resume_session(db, "restore", monkeypatch)
        _first_request_wire(session, monkeypatch)
        shown = server._history_to_messages(server._live_visible_history({"session_key": "s1"}, None,
                                                                         session["history"][:4]))
        assert CONFIRMATION in json.dumps(shown) and SENTINEL not in json.dumps(shown)
        assert not any("timestamp" in m for m in session["history"][:4])
    finally:
        db.close()


def test_editing_a_later_turn_after_resume_archives_only_the_cut_rows(tmp_path, monkeypatch):
    db = SessionDB(tmp_path / "state.db")
    _stored(db, _STALE_ROWS + [("user", "target later turn", 1004), ("assistant", "target reply", 1005)])
    try:
        session = _resume_session(db, "restore", monkeypatch)
        before = db.get_messages("s1", include_inactive=True)
        err, _rebind = server._truncate_history_for_submit(
            "req", "live", session, {"truncate_before_row_id": before[4]["id"], "confirm_truncate": True}, None)
        assert err is None, err
        after = db.get_messages("s1", include_inactive=True)
        snap = lambda rows: [(m["id"], m["content"], m["active"]) for m in rows]  # noqa: E731
        # Rows 1-4 untouched (same ids, text, active); only the cut turn is archived; nothing new written.
        assert snap(after[:4]) == snap(before[:4])
        assert [m["active"] for m in after[4:]] == [0, 0] and len(after) == len(before)
        assert SENTINEL not in json.dumps([m["content"] for m in after])
    finally:
        db.close()


# --- Prism 1e7a0bfeea17 / bc71a693b0cf: request paths other than the plain replay prefix ---

def _persist_unanswered(tmp_path, age):
    """The backend stopped after saving the confirmation, before any assistant reply (#59607's shape)."""
    db = SessionDB(tmp_path / "state.db")
    db.create_session("s1", source="tui")
    now = time.time()
    db.append_message("s1", "user", "please shut the host down", timestamp=now - 7200)
    db.append_message("s1", "assistant", "Reply with the confirmation phrase to proceed.", timestamp=now - 7199)
    db.append_message("s1", "user", CONFIRMATION, timestamp=now - age)
    return db


@pytest.mark.parametrize("path", ["restore", "hydrate"])
@pytest.mark.parametrize(("age", "expired"), [(3600, True), (5, False)])
def test_unanswered_confirmation_merged_into_the_new_prompt_is_aged(tmp_path, monkeypatch, path, age, expired):
    db = _persist_unanswered(tmp_path, age)
    try:
        session = _resume_session(db, path, monkeypatch)
        assert _users(session["history"])[-1] == CONFIRMATION
        wire = _first_request_wire(session, monkeypatch)
        assert "are you there?" in wire, "the new prompt is never dropped"
        assert (SENTINEL in wire, CONFIRMATION in wire) == (expired, not expired)
        assert '"timestamp"' not in wire
    finally:
        db.close()


QUOTING_PROMPT = 'What does the phrase "confirm reboot" mean? I am not approving anything.'


@pytest.mark.parametrize("path", ["restore", "hydrate", "lazy"])
@pytest.mark.parametrize("prompt", ["confirm reboot", QUOTING_PROMPT])
def test_stale_unanswered_prefix_is_replaced_even_when_the_new_prompt_is_a_confirmation(
        tmp_path, monkeypatch, path, prompt):
    """F66 #2 / ruling r3: the stale merged prefix is ALWAYS replaced; the new prompt is sent as typed."""
    db = _persist_unanswered(tmp_path, 3600)
    try:
        session = _resume_session(db, path, monkeypatch)
        wire = _first_request_wire(session, monkeypatch, prompt=prompt)
        sent = [m["content"] for m in json.loads(wire) if m["role"] == "user"][-1]
        assert sent == SENTINEL + "\n\n" + prompt
        assert CONFIRMATION not in wire
        assert '"timestamp"' not in wire
        assert _users(session["history"])[-1] == CONFIRMATION
    finally:
        db.close()


def test_two_stale_stored_confirmations_merged_by_the_loader_both_expire(tmp_path, monkeypatch):
    db = SessionDB(tmp_path / "state.db")
    db.create_session("s1", source="tui")
    now = time.time()
    db.append_message("s1", "user", "hello", timestamp=now - 7200)
    db.append_message("s1", "assistant", "hi", timestamp=now - 7199)
    db.append_message("s1", "user", CONFIRMATION, timestamp=now - 3600)
    db.append_message("s1", "user", "confirm reboot", timestamp=now - 1800)
    db.append_message("s1", "assistant", "ack", timestamp=now - 1)
    try:
        wire = _first_request_wire(_resume_session(db, "restore", monkeypatch), monkeypatch)
        assert SENTINEL in wire and CONFIRMATION not in wire and "confirm reboot" not in wire
    finally:
        db.close()


def test_per_turn_reset_clears_a_map_the_turn_did_not_stage():
    """F66 #5: a reused agent run outside ``_invoke_agent`` never ages rows with an earlier turn's map."""
    from agent.turn_context import take_turn_replay_row_timestamps
    agent = SimpleNamespace(_pending_replay_row_timestamps={3: 1000.0})
    take_turn_replay_row_timestamps(agent)
    assert agent._replay_row_timestamps == {3: 1000.0} and agent._pending_replay_row_timestamps is None
    take_turn_replay_row_timestamps(agent)
    assert agent._replay_row_timestamps == {}


@pytest.mark.parametrize(("age", "expired"), [(3600, True), (5, False)])
def test_fresh_codex_thread_seed_ages_resumed_confirmation(tmp_path, monkeypatch, age, expired):
    from agent import codex_runtime
    from agent.transports import codex_app_server_session as sess_mod
    requests = []

    class _Client:
        def __init__(self, **_kw):
            pass

        def close(self):
            pass

        def initialize(self, **_kw):
            return {}

        def request(self, method, params=None, timeout=None):
            requests.append((method, params))
            return {"thread": {"id": "fresh"}}

    monkeypatch.setattr(sess_mod, "CodexAppServerClient", _Client)
    db = _persist(tmp_path, age)
    try:
        session = _resume_session(db, "restore", monkeypatch)
        history = list(session["history"])
        agent = SimpleNamespace(_codex_session=None, session_cwd="/tmp", tool_progress_callback=None,
                                _cached_system_prompt="SOUL", ephemeral_system_prompt=None,
                                _current_turn_timestamp=time.time(),
                                _replay_row_timestamps=server._replay_row_timestamps(session, history))
        codex_runtime._ensure_codex_session(agent, history + [{"role": "user", "content": "are you there?"}])
        agent._codex_session.ensure_started()
        (params,) = [p for (m, p) in requests if m == "thread/start"]
        seed = params["developerInstructions"]
        assert "Acknowledged." in seed
        assert (SENTINEL in seed, CONFIRMATION in seed) == (expired, not expired)
        assert _users(session["history"])[-1] == CONFIRMATION
    finally:
        db.close()


# --- t_e92b8f61 (B): a compaction that carries a loader-merged row keeps the oldest stored time it names ---

def _persist_merged(tmp_path, age, answered=True):
    """A notice row and the confirmation stored as two adjacent user rows: a cold resume merges them."""
    db = SessionDB(tmp_path / "state.db")
    db.create_session("s1", source="tui")
    now = time.time()
    db.append_message("s1", "user", "please shut the host down", timestamp=now - 7200)
    db.append_message("s1", "assistant", "Reply with the confirmation phrase to proceed.", timestamp=now - 7199)
    db.append_message("s1", "user", "old notice", timestamp=now - age - 1)
    db.append_message("s1", "user", CONFIRMATION, timestamp=now - age)
    if answered:
        db.append_message("s1", "assistant", "Acknowledged.", timestamp=now - age + 1)
    return db


def _compact_merged(db, session, form, answered=True):
    """Compact with the resumed (merged) confirmation row carried in the tail, in place or by rotation.
    Returns the session id of the tip."""
    tail = [dict(m) for m in session["history"][-2 if answered else -1:]]
    assert tail[0]["content"] == "old notice\n\n" + CONFIRMATION and tail[0].get("_absorbed_row_ids")
    compacted = [{"role": "user", "content": "[summary] the host shutdown was discussed"},
                 {"role": "assistant", "content": "Noted."}, *tail]
    if form == "in-place":
        db.archive_and_compact("s1", compacted)
        tip = "s1"
    else:
        db.publish_compression_child(parent_session_id="s1", child_session_id="s2", source="tui",
                                     messages=compacted, require_compression_lease=False)
        tip = "s2"
    session.update(session_key=tip, history=compacted)  # the live agent continues on the compacted list
    return tip


@pytest.mark.parametrize("form", ["in-place", "rotated"])
@pytest.mark.parametrize(("age", "expired"), [(3600, True), (5, False)])
def test_compaction_carrying_a_merged_confirmation_keeps_its_stored_age(tmp_path, monkeypatch, form, age, expired):
    db = _persist_merged(tmp_path, age)
    try:
        session = _resume_session(db, "restore", monkeypatch)
        tip = _compact_merged(db, session, form)
        # The next turn of the same live session.
        wire = _first_request_wire(session, monkeypatch)
        assert (SENTINEL in wire, CONFIRMATION in wire) == (expired, not expired)
        # A cold resume through the tip.
        wire = _first_request_wire(_resume_session(db, "restore", monkeypatch, target=tip), monkeypatch)
        assert (SENTINEL in wire, CONFIRMATION in wire) == (expired, not expired)
        assert '"timestamp"' not in wire
    finally:
        db.close()


# --- t_e92b8f61 (C): the per-turn lookup reads only the rows it names, in one bounded query ---

def test_replay_lookup_reads_only_the_named_rows_in_one_query(tmp_path, monkeypatch):
    db = _persist_merged(tmp_path, 3600)
    now = time.time()
    db.append_messages_batch("s1", [{"role": "user" if i % 2 == 0 else "assistant", "content": f"filler {i}",
                                     "timestamp": now - 3000 + i} for i in range(400)])
    try:
        session = _resume_session(db, "restore", monkeypatch)
        (merged,) = [m for m in session["history"] if CONFIRMATION in str(m.get("content"))]
        named = [merged["_row_id"], *merged["_absorbed_row_ids"]]
        reads = []
        real_read_all = db._read_all
        monkeypatch.setattr(db, "_read_all", lambda sql, params=(): reads.append((sql, list(params)))
                            or real_read_all(sql, params))
        monkeypatch.setattr(db, "get_messages", lambda *a, **k: pytest.fail("full-session read on the turn path"))
        stamps = server._replay_row_timestamps(session, session["history"])
        assert list(stamps) == [merged["_row_id"]] and now - stamps[merged["_row_id"]] > 3600
        assert len(reads) == 1
        sql, params = reads[0]
        assert "id IN" in sql and params == ["s1", *sorted(named)]
    finally:
        db.close()


@pytest.mark.parametrize("form", ["in-place", "rotated"])
@pytest.mark.parametrize(("age", "expired"), [(3600, True), (5, False)])
def test_compaction_carrying_an_unanswered_merged_confirmation_keeps_its_stored_age(
        tmp_path, monkeypatch, form, age, expired):
    """Prism 54a7e9d51614: the carried merged confirmation is the LAST row (no reply yet), so the next prompt is
    merged into it and it is this turn's own row, which replay canonicalization never reads."""
    db = _persist_merged(tmp_path, age, answered=False)
    try:
        session = _resume_session(db, "restore", monkeypatch)
        tip = _compact_merged(db, session, form, answered=False)
        for live in (session, _resume_session(db, "restore", monkeypatch, target=tip)):
            wire = _first_request_wire(live, monkeypatch)
            assert (SENTINEL in wire, CONFIRMATION in wire) == (expired, not expired)
            assert "are you there?" in wire and '"timestamp"' not in wire
    finally:
        db.close()


def test_carry_fallback_reads_named_rows_under_a_999_variable_limit(tmp_path):
    """Prism ed81f0de7956: a carried row naming more rows than SQLite binds in one statement still gets its time."""
    import sqlite3
    db = SessionDB(tmp_path / "state.db")
    try:
        db.create_session("s1", source="tui")
        now = time.time()
        db.append_messages_batch("s1", [{"role": "user", "content": f"n{i}", "timestamp": now - 5000 + i}
                                        for i in range(1000)])
        ids = [m["id"] for m in db.get_messages("s1")]
        db._conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        carried = [{"role": "user", "content": "merged text", "_row_id": ids[-1], "_absorbed_row_ids": ids[:-1]}]
        db._carry_parent_timestamps(db._conn, "s1", carried)
        assert carried[0].get("timestamp") == pytest.approx(now - 5000)
    finally:
        db.close()
