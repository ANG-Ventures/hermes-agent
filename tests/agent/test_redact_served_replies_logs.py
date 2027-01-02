"""t_6561e4ed: values scripts/op-cached-read served a session are masked in that session's assistant rows
as the session store WRITES them (one choke point, ``_message_row_params`` in persistence/sqlite/conversation/_store/messages.py) and in gateway
file-log lines formatted on the listener thread. Nothing sent or shown on a platform is changed, streamed or
not (Apollo design cut, Prism round 2 on #832).

Same per-session set and marker as t_14d686fc (agent/secret_served.py); one switch,
``security.redact_served_in_replies_and_logs``, default on.
"""

import functools
import json
import logging
import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent import secret_served
from agent.secret_served import MASK
from persistence.sqlite.conversation._store.messages import append_messages_batch, replace_messages
from persistence.sqlite.conversation._store.served_mask import _mask_served_secrets
from tests.fixtures.storage_holder import raw_holder

SID = "20261209_170000_abcdef"
VALUE = "BerryHex42"
REPLY = f"Your recovery code is {VALUE}"
MASKED = f"Your recovery code is {MASK}"


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    root = tmp_path / "fleet"
    (root / "state" / "secret-served").mkdir(parents=True)
    (root / "secrets" / "op-cache").mkdir(parents=True)
    (root / "profiles" / "worker").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root / "profiles" / "worker"))
    monkeypatch.setenv("HERMES_SESSION_ID", SID)
    monkeypatch.delenv("HERMES_SESSION_KEY", raising=False)
    monkeypatch.delenv("OP_CACHE_DIR", raising=False)
    secret_served.clear_served_values()
    yield root
    secret_served.clear_served_values()


_TICK = [0]


def _serve(root, value, cls="recovery", name=None, sid=SID):
    name = name or f"rec{_TICK[0]}.json"
    rec = root / "secrets" / "op-cache" / name
    rec.write_text(json.dumps({"ref": "op://v/i/f", "value": value, "fetched_at": time.time()}))
    p = root / "state" / "secret-served" / f"{sid}.jsonl"
    with open(p, "a") as f:
        f.write(json.dumps({"cache_file": name, "class": cls, "ts": int(time.time())}) + "\n")
    _TICK[0] += 1
    st = os.stat(p)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + _TICK[0] * 1_000_000_000))


def _switch(monkeypatch, value):
    import hermes_cli.config as cfg
    monkeypatch.setattr(cfg, "load_config_readonly",
                        lambda: {"security": {} if value is None else {"redact_served_in_replies_and_logs": value}})


# ── 1. the model's own reply, as stored ───────────────────────────────────────


def _fake_completion(text):
    def create(**kwargs):
        msg = SimpleNamespace(content=text, tool_calls=None, reasoning=None)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=msg, finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15), model="fake/model",
        )
    return create


def _tool_output_pass():
    """What a served value's tool output does in the turn: the redactor loads this session's list."""
    assert VALUE not in secret_served.redact_served_values(REPLY)


@pytest.fixture
def db(fleet):
    from hermes_state import SessionDB
    d = SessionDB(db_path=fleet / "profiles" / "worker" / "state.db")
    d.create_session(SID, source="cli")
    return d


@pytest.fixture
def db_agent(fleet, db):
    from run_agent import AIAgent
    with (
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        agent = AIAgent(
            api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1", model="fake/model",
            quiet_mode=True, skip_context_files=True, skip_memory=True, platform="cli",
            session_id=SID, session_db=db,
        )
    agent.client = MagicMock()
    return agent, db


def _holder(db):
    return raw_holder(db._store)


def _stored(db, sid=SID):
    return [r["content"] for r in db.get_messages(sid) if r["role"] == "assistant"]


def test_non_streamed_reply_is_masked_in_the_stored_row_and_the_send_is_untouched(fleet, db_agent):
    """Prism repro: the value was served, the provider returns it in the reply; the session row does not
    keep it. The text handed to the platform is not changed (Apollo cut: no outbound change)."""
    agent, db = db_agent
    _serve(fleet, VALUE)
    _tool_output_pass()
    agent.client.chat.completions.create = _fake_completion(REPLY)

    result = agent.run_conversation("what is my recovery code")

    assert _stored(db) == [MASKED]
    assert result["final_response"] == REPLY
    assert result["response_transformed"] is False


def test_streamed_reply_split_across_chunks_is_masked_in_the_stored_row(fleet, db_agent):
    """The value arrives split over two deltas, both already handed to the platform (not recalled on any
    platform); the stored row is masked."""
    from tests.run_agent._run_agent_helpers import _make_chunk
    agent, db = db_agent
    _serve(fleet, VALUE)
    _tool_output_pass()
    deltas = []
    agent.stream_delta_callback = deltas.append
    chunks = [_make_chunk(content="Your recovery code is Berry"), _make_chunk(content="Hex42"),
              _make_chunk(finish_reason="stop")]
    agent.client.chat.completions.create = lambda **kw: iter(chunks) if kw.get("stream") else _fake_completion(REPLY)()

    result = agent.run_conversation("what is my recovery code")

    assert "Hex42" in deltas and not any(VALUE in d for d in deltas)  # split: no single delta holds it
    assert _stored(db) == [MASKED]
    assert result["final_response"] == "".join(deltas) == REPLY
    assert result["response_transformed"] is False


def test_interrupted_reply_is_masked_in_the_stored_row(fleet, db_agent, monkeypatch):
    """Prism 582bee094adc: an interrupt skips the output hook; the store still masks what it writes."""
    import agent.turn_final_response as tfr
    agent, db = db_agent
    _serve(fleet, VALUE)
    _tool_output_pass()
    agent.client.chat.completions.create = _fake_completion(REPLY)
    real_gates = tfr.apply_stop_gates

    def gates(a, *args, **kw):
        out = real_gates(a, *args, **kw)
        a._interrupt_requested = True
        return out
    monkeypatch.setattr(tfr, "apply_stop_gates", gates)

    agent.run_conversation("what is my recovery code")

    assert _stored(db), "the interrupted reply was persisted"
    assert not any(VALUE in (c or "") for c in _stored(db))


def test_every_store_writer_masks_assistant_rows(fleet, db):
    """Prism 87dae602c040 (a budget summary / stop-during-stream row appended outside finalization) and
    ae5c38e187aa (the Responses-API codex_message_items copy): every writer binds through one place."""
    _serve(fleet, VALUE)
    _tool_output_pass()
    items = [{"type": "message", "role": "assistant", "id": "msg_1",
              "content": [{"type": "output_text", "text": REPLY}]}]
    db.append_message(SID, "assistant", content=REPLY, codex_message_items=items, api_content=REPLY)
    append_messages_batch(_holder(db), SID, [{"role": "user", "content": REPLY},
                                            {"role": "assistant", "content": "summary: " + REPLY}])
    rows = db.get_messages(SID)
    assert [r["content"] for r in rows if r["role"] == "assistant"] == [MASKED, "summary: " + MASKED]
    raw = _holder(db)._read_all("SELECT role, content, api_content, codex_message_items FROM messages WHERE session_id = ?",
                       (SID,))
    assistant_bytes = json.dumps([[r[k] for k in ("content", "api_content", "codex_message_items")]
                                  for r in raw if r["role"] == "assistant"])
    assert VALUE not in assistant_bytes and MASK in json.loads(raw[0]["codex_message_items"])[0]["content"][0]["text"]
    # User and tool rows are the tool-result path's business (t_14d686fc), not this one.
    assert any(r["role"] == "user" and VALUE in r["content"] for r in raw)
    # Replace/compaction re-inserts keep it masked and never reintroduce the raw text.
    replace_messages(_holder(db), SID, db.get_messages(SID))
    assert VALUE not in json.dumps([r["content"] for r in db.get_messages(SID) if r["role"] == "assistant"])


def test_a_mirror_waiting_for_the_turn_to_end_is_masked_while_it_waits(fleet, db):
    """The waiting copy in ``state_meta`` is the first durable write of the text, and a crash can leave it there."""
    _serve(fleet, VALUE)
    _tool_output_pass()
    store = db._store
    assert store.coordination.try_acquire_turn_lease(session_id=SID, holder="turn", ttl_seconds=300.0) is True
    assert store.messages.append_outside_turn(SID, "assistant", REPLY) is None
    waiting = store.state_meta.get(f"after_turn_rows:{SID}")
    assert VALUE not in waiting and json.loads(waiting)[0]["content"] == MASKED
    store.coordination.release_turn_lease(session_id=SID, holder="turn")
    assert _stored(db) == [MASKED]


def test_compaction_recognises_a_masked_row_from_the_callers_unmasked_copy(fleet, db):
    """The live message keeps what the model said while its row is masked; carrying it through a compaction
    must still name that row, not leave the old copy beside the carried one."""
    from persistence.conversation.messages import HeldMessage, NewMessage
    _serve(fleet, VALUE)
    _tool_output_pass()
    db.append_message(SID, "user", content="old question")
    live = NewMessage("assistant", REPLY, message_uid="uid-reply")
    db._store.messages.append_batch(SID, [live])
    held = HeldMessage("assistant", REPLY, message_uid="uid-reply", persisted=True)
    db._store.messages.compact(SID, [NewMessage("user", "summary"), live], carried=[held])
    rows = _holder(db)._read_all("SELECT content, active, compacted FROM messages WHERE session_id = ? "
                                 "AND role = 'assistant' ORDER BY id", (SID,))
    assert [tuple(r) for r in rows] == [(MASKED, 0, 0), (MASKED, 1, 0)]


def test_row_uses_its_own_session_and_its_gateway_key_not_process_state(fleet, db, monkeypatch):
    """Apollo item 2: the set is the row's own session's (store argument), never ambient state. A gateway
    turn's list is named after its session key; the key and the session id were loaded together."""
    import gateway.session_context as ctx
    other = "20261209_170001_999999"
    db.create_session(other, source="discord")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    tokens = ctx.set_session_vars(session_key="agent:main:discord:dm:77", session_id=other)
    try:
        _serve(fleet, VALUE, sid="agent_main_discord_dm_77")
        assert VALUE not in secret_served.redact_served_values(REPLY)  # the turn's tool output
    finally:
        ctx.clear_session_vars(tokens)
    db.append_message(other, "assistant", content=REPLY)
    db.append_message(SID, "assistant", content=REPLY)  # nothing was served to this session
    assert _stored(db, other) == [MASKED]
    assert _stored(db, SID) == [REPLY]


def test_reply_without_a_served_value_is_byte_identical(fleet, db):
    _serve(fleet, VALUE)
    _tool_output_pass()
    text = "Nothing secret here: Berry and Hex are words, 42 a number."
    assert secret_served.redact_served_in_stored(text, SID, str(fleet / "profiles" / "worker")) is text
    msg = {"role": "assistant", "content": text}
    _mask_served_secrets(_holder(db), SID, msg)
    assert msg["content"] is text


def test_session_with_no_ledger_costs_one_stat_and_no_load(fleet, db, monkeypatch):
    """Nothing served to this session: the store does one stat of its ledger, no load, no switch read."""
    monkeypatch.setattr(secret_served, "_collect", lambda *a, **k: pytest.fail("loaded with no ledger"))
    monkeypatch.setattr(secret_served, "_switch_on", lambda home="": pytest.fail("switch read"))
    db.append_message(SID, "assistant", content=REPLY)
    assert _stored(db) == [REPLY]


# ── Apollo final read at the cap (0cdf4e341b) ────────────────────────────────


def test_codex_items_mask_only_text_fields_never_protocol_fields(fleet, db):
    """c49fe08a39ad: a served value equal to a protocol value (``output_text``) must not rewrite ``type``;
    only string values under ``text`` / ``content`` are masked, for list and string items alike."""
    _serve(fleet, "output_text")
    secret_served.served_values()  # the turn's tool output loads the list
    items = [{"type": "message", "role": "assistant", "id": "msg_1", "status": "completed",
              "content": [{"type": "output_text", "text": "the word output_text here"}]}]
    db.append_message(SID, "assistant", content="ok", codex_message_items=items)
    db.append_message(SID, "assistant", content="ok", codex_message_items=json.dumps(items, separators=(",", ":")))
    raw = _holder(db)._read_all("SELECT codex_message_items FROM messages WHERE session_id = ? ORDER BY id", (SID,))
    for row in raw:
        got = json.loads(row["codex_message_items"])
        assert got[0]["type"] == "message" and got[0]["content"][0]["type"] == "output_text"
        assert got[0]["content"][0]["text"] == f"the word {MASK} here"
    assert raw[1]["codex_message_items"] == json.dumps(json.loads(raw[1]["codex_message_items"]),
                                                       separators=(",", ":"))  # same separators
    # A string that does not parse is left unmasked and counted.
    before = secret_served.WARNINGS.get("stored_items_unparsed", 0)
    assert secret_served.mask_stored_items("{not json output_text", ("output_text",)) == "{not json output_text"
    assert secret_served.WARNINGS["stored_items_unparsed"] == before + 1


def test_store_reloads_an_evicted_session_from_its_ledger(fleet, db):
    """c764b04c635a: load A, evict it with 256 populated sessions, append an assistant row for A: masked.
    The log path stays memory-only."""
    _serve(fleet, VALUE)
    _tool_output_pass()
    for i in range(secret_served._MAX_SESSIONS):
        sid = f"other_{i}"
        _serve(fleet, f"OtherValue{i:04d}", sid=sid)
        secret_served._collect("values", [sid])
    assert not any(k.endswith(f"{SID}.jsonl") for k in secret_served._SESSIONS), "A was evicted"
    assert VALUE in secret_served.redact_served_in_log(REPLY, (SID,), str(fleet / "profiles" / "worker"))
    db.append_message(SID, "assistant", content=REPLY)
    assert _stored(db) == [MASKED]


def test_fleet_roots_compare_by_realpath_with_a_symlinked_home(tmp_path, monkeypatch):
    """9bdb1649f24a: the set loaded under a symlinked home is found by the real path and vice versa."""
    real = tmp_path / "real"
    (real / "state" / "secret-served").mkdir(parents=True)
    (real / "secrets" / "op-cache").mkdir(parents=True)
    (real / "profiles" / "worker").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real)
    monkeypatch.setenv("HERMES_HOME", str(link / "profiles" / "worker"))
    monkeypatch.setenv("HERMES_SESSION_ID", SID)
    monkeypatch.delenv("HERMES_SESSION_KEY", raising=False)
    monkeypatch.delenv("OP_CACHE_DIR", raising=False)
    secret_served.clear_served_values()
    try:
        _serve(real, VALUE)
        _tool_output_pass()  # loaded through the symlinked home
        assert secret_served.redact_served_in_log(REPLY, (SID,), str(real / "profiles" / "worker")) == MASKED
        assert secret_served.redact_served_in_log(REPLY, (SID,), str(link / "profiles" / "worker")) == MASKED
    finally:
        secret_served.clear_served_values()


def test_a_masking_fault_never_fails_the_row_write(fleet, db, monkeypatch, caplog):
    """Item 4: the masker raising does not raise out of append_message; the row is written unmasked."""
    from persistence.sqlite.conversation._store import served_mask as vsm
    _serve(fleet, VALUE)
    _tool_output_pass()

    def boom(*a, **k):
        raise RuntimeError("masker fault")
    monkeypatch.setattr(secret_served, "_reply_set", boom)
    monkeypatch.setattr(vsm, "_SERVED_MASK_FAULTS", [0], raising=False)
    with caplog.at_level(logging.WARNING):
        db.append_message(SID, "assistant", content=REPLY)
        db.append_message(SID, "assistant", content=REPLY)
    assert _stored(db) == [REPLY, REPLY]
    assert vsm._SERVED_MASK_FAULTS[0] == 2
    assert sum("masking an assistant row failed" in r.getMessage() for r in caplog.records) == 1


def test_a_batch_append_reads_the_served_values_before_it_holds_the_writer_mutex(fleet, db, monkeypatch):
    """The read takes a lock every log line also takes; under the mutex all writers waited for it (t_985f22c7)."""
    from persistence.sqlite.conversation.messages import _append_chunk
    _serve(fleet, VALUE)
    _tool_output_pass()
    holder, real, under_mutex = _holder(db), secret_served.stored_reply_values, []

    def read(*args):
        under_mutex.append(holder._writer_owner is not None)
        return real(*args)
    monkeypatch.setattr(secret_served, "stored_reply_values", read)
    append_messages_batch(holder, SID, [{"role": "assistant", "content": REPLY}, {"role": "assistant", "content": REPLY}])
    _append_chunk(holder, SID, [{"role": "assistant", "content": REPLY}])
    assert under_mutex == [False, False]
    assert _stored(db) == [MASKED] * 3
    _serve(fleet, "OtherHex77")  # the next write reads again
    secret_served.served_values()
    append_messages_batch(holder, SID, [{"role": "assistant", "content": "now OtherHex77"}])
    assert _stored(db)[-1] == f"now {MASK}"


def test_values_under_eight_characters_are_not_masked(fleet):
    _serve(fleet, "4821")
    _serve(fleet, "ab12c-7")
    secret_served.served_values()
    text = "Order 4821 shipped; ref ab12c-7."
    assert secret_served.redact_served_in_stored(text, SID, str(fleet / "profiles" / "worker")) is text


def test_notes_tokens_are_left_out_of_replies_but_the_whole_note_is_masked(fleet):
    """Measured: tokens of a free-text note are ordinary words (1,973 of 50,610 replies over 7 days)."""
    note = "Account recovery: question answer Wombat-77"
    _serve(fleet, note, cls="notes")
    _serve(fleet, "k7Qp2xRa m3Vt9LzB", cls="otp")
    assert "recovery:" not in secret_served.served_values()  # nor in tool results (t_0c30bfb4)
    out = secret_served.redact_served_in_stored(f"The account recovery steps. Code m3Vt9LzB. Note: {note}", SID,
                                                str(fleet / "profiles" / "worker"))
    assert out == f"The account recovery steps. Code {MASK}. Note: {MASK}"


def test_unknown_class_prose_leaves_stored_replies_alone_but_its_code_is_masked(fleet, db):
    """t_c1db3ed9: a prose field nobody classed (class ``unknown``) was word-tokenised, so a stored reply lost
    ordinary words ("Two <mask>, both checked just now."). The row the store writes keeps its words; a code
    inside the same value, and a one-token ``unknown`` value, are still masked."""
    _serve(fleet, "Old login revoked, new one printed and rotated; holds the answers. Code k7Qp2xRa here.", cls="unknown")
    _serve(fleet, "zzTOKENzz0123456789", cls="unknown")
    plain = "Two answers, both checked just now: printed, rotated and revoked."
    db.append_message(SID, "assistant", content=plain, api_content=plain)
    db.append_message(SID, "assistant", content="use k7Qp2xRa or zzTOKENzz0123456789")
    assert _stored(db) == [plain, f"use {MASK} or {MASK}"]
    for word in ("answers", "answers.", "printed", "rotated", "rotated;", "revoked", "revoked,"):
        assert word not in secret_served.served_values()


@pytest.mark.parametrize("value, masked", [(None, True), (True, True), (False, False), ("off", False)])
def test_switch_turns_off_stored_replies_and_logs(fleet, db, monkeypatch, value, masked):
    _switch(monkeypatch, value)
    _serve(fleet, VALUE)
    _tool_output_pass()
    db.append_message(SID, "assistant", content=REPLY)
    assert (VALUE not in _stored(db)[0]) is masked
    assert (VALUE not in secret_served.redact_served_in_log(REPLY, (SID,))) is masked


def test_switch_default_is_on_in_config_defaults():
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    assert DEFAULT_CONFIG["security"]["redact_served_in_replies_and_logs"] is True


# ── 2. gateway file-log lines formatted on the listener thread ───────────────


def test_listener_thread_log_line_is_masked_with_the_records_session(fleet, monkeypatch):
    """Prism repro (c4780ca1793b): the gateway formats file-log lines on the QueueListener thread, where no
    session context exists. The record carries the session key, so the formatter finds the set."""
    import gateway.session_context as ctx
    from agent.redact import RedactingFormatter
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    key = "agent:main:discord:dm:1234"
    tokens = ctx.set_session_vars(session_key=key)
    try:
        _serve(fleet, VALUE, sid="agent_main_discord_dm_1234")
        assert VALUE not in secret_served.redact_served_values(REPLY)  # loaded on the agent thread
        record = logging.getLogRecordFactory()("gateway.run", logging.INFO, __file__, 1, "reply: %s", (REPLY,), None)
    finally:
        ctx.clear_session_vars(tokens)
    out = {}
    fmt = RedactingFormatter("%(message)s")
    t = threading.Thread(target=lambda: out.setdefault("line", fmt.format(record)))
    t.start()
    t.join()
    assert out["line"] == f"reply: Your recovery code is {MASK}"


def test_log_record_carries_no_ids_while_nothing_was_served(fleet):
    record = logging.getLogRecordFactory()("gateway.run", logging.INFO, __file__, 1, "x", (), None)
    assert not hasattr(record, "hermes_session_ids")
    assert secret_served.redact_served_in_log("some log line text", ("anything",)) == "some log line text"


def test_two_fleet_roots_reusing_a_session_id_keep_their_own_sets(tmp_path, monkeypatch):
    """Prism c764b04c635a: root A served BerryHex42 to session-1, root B served another value to its
    session-1; a record from root A is masked with root A's set."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    secret_served.clear_served_values()
    monkeypatch.delenv("OP_CACHE_DIR", raising=False)
    monkeypatch.delenv("HERMES_SESSION_KEY", raising=False)
    monkeypatch.setenv("HERMES_SESSION_ID", "session-1")
    homes = {}
    for name, value in (("a", VALUE), ("b", "OtherVal99")):
        root = tmp_path / f"home-{name}"
        (root / "state" / "secret-served").mkdir(parents=True)
        (root / "secrets" / "op-cache").mkdir(parents=True)
        _serve(root, value, sid="session-1")
        tok = set_hermes_home_override(str(root))
        try:
            secret_served.served_values()
        finally:
            reset_hermes_home_override(tok)
        homes[name] = str(root)
    try:
        assert secret_served.redact_served_in_log(REPLY, ("session-1",), homes["a"]) == MASKED
        assert secret_served.redact_served_in_log(REPLY, ("session-1",), homes["b"]) == REPLY
    finally:
        secret_served.clear_served_values()


def test_log_switch_is_read_from_the_emitting_profile_two_profiles_one_process(fleet, monkeypatch):
    """Prism 9bdb1649f24a / a7ce970155eb: the listener's own profile has the switch off, the emitting job
    profile has it on; the line is masked by the job profile's switch (and the converse is not)."""
    import gateway.session_context as ctx
    from agent.redact import RedactingFormatter
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    default = fleet / "profiles" / "worker"
    job = fleet / "profiles" / "job"
    job.mkdir()
    (default / "config.yaml").write_text("security:\n  redact_served_in_replies_and_logs: false\n")
    (job / "config.yaml").write_text("security:\n  redact_served_in_replies_and_logs: true\n")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)

    def record_from(home, key):
        tok = set_hermes_home_override(str(home))
        tokens = ctx.set_session_vars(session_key=key)
        try:
            assert VALUE not in secret_served.redact_served_values(REPLY)  # loads that session's set
            return logging.getLogRecordFactory()("gateway.run", logging.INFO, __file__, 1, "r: %s", (REPLY,), None)
        finally:
            ctx.clear_session_vars(tokens)
            reset_hermes_home_override(tok)

    _serve(fleet, VALUE, sid="job_sess")
    _serve(fleet, VALUE, sid="default_sess")
    job_rec = record_from(job, "job_sess")
    default_rec = record_from(default, "default_sess")
    fmt = RedactingFormatter("%(message)s")
    out = {}

    def listener():  # runs in the default (listener) profile, switch off there
        out["job"] = fmt.format(job_rec)
        out["default"] = fmt.format(default_rec)
    t = threading.Thread(target=listener)
    t.start()
    t.join()
    assert out["job"] == f"r: Your recovery code is {MASK}"
    assert VALUE in out["default"]
