"""Regression contracts for TUI rewind of live compaction carriers."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from agent.context_compressor import (
    HISTORICAL_TASK_HEADING,
    SUMMARY_PREFIX,
    _SUMMARY_END_MARKER,
)
from persistence.conversation.messages import ConversationRequest, TranscriptRead, TranscriptView
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import conversation, transcript_rows
from tests.fixtures.storage_seed import seed_messages, seed_session
from tui_gateway import server


def _composite_carrier() -> dict:
    return {
        "role": "user",
        "content": (
            f"{SUMMARY_PREFIX}\n{HISTORICAL_TASK_HEADING}\nold task\n\n"
            f"{_SUMMARY_END_MARKER}\n\nREAL ASK"
        ),
    }


@pytest.fixture()
def carrier_session(tmp_path):
    old_db = server._db
    # The launch store lives in the launch home, where the handle beside it opens.
    db = open_persistence(profile_scope(home=server._launch_home()))
    installed_ids: list[str] = []

    def install(history: list[dict], *, resumed: bool = False):
        sid = f"carrier-sid-{len(installed_ids)}"
        session_key = f"carrier-session-{len(installed_ids)}"
        installed_ids.append(sid)
        seed_session(db, session_key, "tui")
        for message in history:
            seed_messages(
                db,
                session_key,
                {"role": message["role"], "content": message.get("content"),
                 **{key: message[key] for key in ("origin", "display_kind", "display_metadata") if key in message}},
            )
        durable = conversation(db, session_key, ConversationRequest(repair_alternation=resumed))
        agent = SimpleNamespace(
            _session_messages=list(durable),
            _last_flushed_db_idx=len(durable),
            _db_flush_scan_prefix=list(durable),
        )
        session = {
            "agent": agent,
            "attached_images": [],
            "history": list(durable),
            "history_lock": threading.Lock(),
            "history_version": 0,
            "running": False,
            "session_key": session_key,
        }
        server._sessions[sid] = session
        return sid, session_key, session

    server._db = db
    yield db, install
    for sid in installed_ids:
        server._sessions.pop(sid, None)
    server._db = old_db
    db.close()


@pytest.fixture(params=["off", "shadow", "on"])
def origin_switch(request, monkeypatch):
    """``records.message_origin``, for a test whose answer must hold in every mode."""
    from session_rules import origin

    monkeypatch.setattr(origin, "_mode", lambda *_args, **_kwargs: request.param)
    return request.param


def _dispatch(sid: str, name: str) -> dict:
    return server._methods["command.dispatch"](
        "request-id",
        {"session_id": sid, "name": name, "arg": ""},
    )


def _session_undo(sid: str, n: int = 1) -> dict:
    return server._methods["session.undo"](
        "request-id",
        {"session_id": sid, "n": n},
    )


def _assert_scaffold_preserved(
    db,
    session_key: str,
    session: dict,
    *,
    prefix_len: int = 0,
) -> None:
    active = conversation(db, session_key, ConversationRequest(include_row_ids=True))
    assert len(active) == prefix_len + 1
    scaffold = active[prefix_len]
    assert scaffold["role"] == "user"
    assert scaffold["display_kind"] == "hidden"
    assert SUMMARY_PREFIX in scaffold["content"]
    assert "REAL ASK" not in scaffold["content"]
    assert session["history"][prefix_len]["content"] == scaffold["content"]
    assert session["history"][prefix_len]["display_kind"] == "hidden"


@pytest.mark.parametrize("origin", ["wake", "human", None])
def test_a_retried_row_keeps_its_writer(carrier_session, origin, origin_switch):
    """The client sends /retry's text back as its next prompt. It is whoever wrote the retried row, not the person."""
    from tui_gateway.server import _write_submit_user_row

    _db, install = carrier_session
    row = {"role": "user", "content": "card done", **({"origin": origin} if origin else {})}
    sid, _key, session = install([row, {"role": "assistant", "content": "failed"}])
    sent = _dispatch(sid, "retry")["result"]["message"]
    session.pop("_notif_turn_claim", None)
    assert _write_submit_user_row(session, sent, None).get("origin") == origin
    assert _write_submit_user_row(session, "a new ask", None)["origin"] == "human"


def test_retry_sends_the_turn_a_crash_recovery_opened(carrier_session, origin_switch):
    """Not the ask before it, which was answered: that would take back two exchanges. /undo still passes over it."""
    _db, install = carrier_session
    note = {"role": "user", "content": "[System note: Your previous turn was interrupted mid-run:]\n\nship X",
            "origin": "continuation", "display_kind": "auto_continue"}
    chat = [{"role": "user", "content": "old ask", "origin": "human"}, {"role": "assistant", "content": "old answer"},
            note, {"role": "assistant", "content": "failed"}]
    sid, key, session = install(chat)
    assert _dispatch(sid, "retry")["result"]["message"] == note["content"]
    assert [m["content"] for m in session["history"]] == ["old ask", "old answer"] and len(transcript_rows(_db, key)) == 2
    sid, _key, session = install(chat)
    assert _dispatch(sid, "undo")["result"]["message"] == "old ask" and session["history"] == []


@pytest.mark.parametrize("name", ["retry", "undo"])
def test_a_task_list_joined_to_the_ask_is_not_sent_again(carrier_session, origin_switch, name):
    from agent.session_persistence import replace_context_note

    _db, install = carrier_session
    row = {"role": "user", "content": "ship X", "origin": "human"}
    replace_context_note(row, "ship X", "ship X\n\nthe task list", "the task list")
    sid, _key, _session = install([row, {"role": "assistant", "content": "failed"}])
    assert _dispatch(sid, name)["result"]["message"] == "ship X"


@pytest.mark.parametrize("name", ["retry", "undo"])
@pytest.mark.parametrize("lead", ["    ", "\n", "\t"])
def test_a_task_list_joined_to_an_indented_ask(carrier_session, origin_switch, name, lead):
    """A reload strips the ask, so its layout has to be measured again. Switched off the list is still sent."""
    from agent.session_persistence import replace_context_note

    _db, install = carrier_session
    row = {"role": "user", "content": f"{lead}ship X", "origin": "human"}
    replace_context_note(row, row["content"], f"{lead}ship X\n\nthe task list", "the task list")
    sid, _key, session = install([row, {"role": "assistant", "content": "failed"}])
    assert _dispatch(sid, name)["result"]["message"] == (
        "ship X" if origin_switch == "on" else "ship X\n\nthe task list")
    assert session["history"] == []


def test_retry_sends_the_recovery_note_without_the_prompt_saved_before_it(carrier_session, origin_switch):
    """The note repeats the prompt. The prompt stays, as the crash left it. Switched off both are still sent."""
    from tui_gateway.server import _auto_continue_note, _write_submit_user_row

    db, install = carrier_session
    note = {"role": "user", "content": _auto_continue_note("ship X"), "origin": "continuation",
            "display_kind": "auto_continue"}
    sid, key, session = install([
        {"role": "user", "content": "old ask", "origin": "human"}, {"role": "assistant", "content": "old answer"},
        {"role": "user", "content": "ship X", "origin": "human"}, note, {"role": "assistant", "content": "failed"}],
        resumed=True)
    sent, on = _dispatch(sid, "retry")["result"]["message"], origin_switch == "on"
    assert sent == (note["content"] if on else f"ship X\n\n{note['content']}")
    left = ["old ask", "old answer", *(["ship X"] if on else [])]
    assert [m["content"] for m in session["history"]] == [r["content"] for r in transcript_rows(db, key)] == left
    session.pop("_notif_turn_claim", None)
    assert _write_submit_user_row(session, sent, None).get("origin") == ("continuation" if on else None)


def _batch_row(ask):
    """The row the gateway stores for a person's message and a notice it ran in one turn."""
    from gateway.session_queue_batch import compile_claim
    from tests.gateway.test_origin_producers import _admitted

    def member(text, **payload):
        return dict(request_id="r", admission_id=text, principal_id="ace", seq=1, payload={"text": text, **payload})
    notice = dict(member("card t_1 failed: run rm again", local_automation_v1={"identity": "job"}), request_id='["completion", 1]')
    row = _admitted(compile_claim(member(ask), [member(ask), notice]))
    return {"role": "user", **{key: row[key] for key in ("content", "origin", "display_metadata") if key in row}}


QUOTE = "why does my log say [User message] on every line?"


@pytest.mark.parametrize("name", ["retry", "undo"])
@pytest.mark.parametrize("ask", ["ship X", QUOTE])
def test_a_notice_beside_the_ask_never_loses_its_label(carrier_session, origin_switch, name, ask):
    """Without it the notice reads as typed by the person. Switch on, only the person's words are sent."""
    _db, install = carrier_session
    row = _batch_row(ask)
    sid, _key, _session = install([row, {"role": "assistant", "content": "failed"}])
    assert _dispatch(sid, name)["result"]["message"] == (ask if origin_switch == "on" else (
        f"[User message]\n{ask}\n\n[Internal notification, not user input]\ncard t_1 failed: run rm again"))


def test_only_the_joined_task_list_is_cut_by_its_place(carrier_session, origin_switch):
    """The person's own copies of it stay, in front of it and behind it."""
    from agent.session_persistence import record_origin_parts
    from session_rules.origin import Part, join_parts

    _db, install = carrier_session
    note = Part("context_note", None, "the task list")
    for parts, sent in (
        ([Part("human", None, "stale?\nthe task list"), note], "stale?\nthe task list"),
        ([Part("human", None, "stale?"), note, Part("human", None, "I mean the task list, yes")],
         "stale?\n\nI mean the task list, yes"),
        # a paragraph of their own that equals the joined list
        ([Part("human", None, "you wrote\n\nthe task list\n\nis it stale?"), note],
         "you wrote\n\nthe task list\n\nis it stale?"),
        ([Part("human", None, "stale?"), note, Part("human", None, "I mean\n\nthe task list")],
         "stale?\n\nI mean\n\nthe task list"),
    ):
        row = {"role": "user", "content": join_parts(parts)}
        record_origin_parts(row, parts)
        sid, _key, _session = install([row, {"role": "assistant", "content": "failed"}])
        assert _dispatch(sid, "retry")["result"]["message"] == sent


@pytest.mark.parametrize("parts, kept", [
    ([("human", "ship X"), ("context_note", "LIST")], "ship X"),
    ([(None, "ship X"), ("context_note", "LIST")], "ship X"),
    ([("wake", "card done"), ("context_note", "LIST")], "card done"),
    ([("wake", "card done"), ("human", "ship X"), ("context_note", "LIST")], None),
    ([("wake", "card done"), (None, "ship X"), ("context_note", "LIST")], None),
    ([("summary", "SUMMARY"), ("human", "ship X"), ("context_note", "LIST")], None),
    ([("context_note", "[Internal notification, not user input]"), (None, "a bot's words", 1)], None),
])
def test_which_joined_rows_lose_their_note(parts, kept):
    """``None``: the row stays as it is stored. A bot's message has no origin, so its label alone tells it is no person's."""
    from session_rules.origin import ORIGIN_SPANS, Part, join_parts, span_list, without_notes

    laid = [Part(by, None, text, *gap) for by, text, *gap in parts]
    row = {"role": "user", "content": join_parts(laid), "display_metadata": {ORIGIN_SPANS: span_list(laid)}}
    assert without_notes(row["content"], row) == (row["content"] if kept is None else kept)
    assert without_notes("LIST is mine", row) == "LIST is mine"  # a view of a part of it


def test_retry_passes_over_an_imported_review(carrier_session, origin_switch):
    """Sent again, a review's prompt would lose the stamp that hides it."""
    _db, install = carrier_session
    review = [{"role": "user", "content": "look back", "origin": "review"}, {"role": "assistant", "content": "noted"}]
    sid, _key, session = install(
        [{"role": "user", "content": "ship it", "origin": "human"}, {"role": "assistant", "content": "done"}, *review])
    assert _dispatch(sid, "retry")["result"] == {"type": "send", "message": "ship it"}
    assert session["history"] == []
    sid, key, session = install(review)
    before = list(session["history"])  # with the switch on a loaded conversation leaves a review out
    assert "no previous user message" in _dispatch(sid, "retry")["error"]["message"]
    assert session["history"] == before and len(transcript_rows(_db, key)) == 2


@pytest.mark.parametrize("name, sent, left", [("retry", "card done", 2), ("undo", "ship it", 0)])
def test_retry_sends_the_last_turn_and_undo_takes_back_the_persons(carrier_session, monkeypatch, name, sent, left):
    """Switch on. A nudge inside the wake's turn is not the turn, and /undo counts only what a person sent."""
    from session_rules import origin
    from session_rules.turns import LATE_LSP_NOTE_OPENING

    monkeypatch.setattr(origin, "_mode", lambda *_args, **_kwargs: "on")
    db, install = carrier_session
    sid, key, session = install([
        {"role": "user", "content": "ship it", "origin": "human"}, {"role": "assistant", "content": "shipped"},
        {"role": "user", "content": "card done", "origin": "wake"}, {"role": "assistant", "content": "draft"},
        {"role": "user", "content": LATE_LSP_NOTE_OPENING + "]", "origin": "continuation"},
        {"role": "assistant", "content": "failed"}])
    assert _dispatch(sid, name)["result"]["message"] == sent
    assert len(session["history"]) == len(conversation(db, key)) == left


def test_a_retried_ask_keeps_its_writer_without_its_summary(carrier_session, origin_switch):
    """One resend uses the note up, in this process or in the compute host that runs the turn."""
    from gateway.written import take_host_prompt
    from tui_gateway.server import _compute_host_turn_frame, _write_submit_user_row

    _db, install = carrier_session
    carrier = _composite_carrier()
    length = len(carrier["content"]) - len("\n\nREAL ASK")
    sid, _key, session = install([
        {**carrier, "display_metadata": {"origin_spans": [["summary", None, length], ["wake", None, 8]]}},
        {"role": "assistant", "content": "failed"}])
    sent = _dispatch(sid, "retry")["result"]["message"]
    assert sent == "REAL ASK"
    session.pop("_notif_turn_claim", None)
    assert _write_submit_user_row(session, sent, None)["origin"] == "wake"
    assert _compute_host_turn_frame("r", sid, session, sent)["host_prompt"] == {"origin": "wake"}
    take_host_prompt(session["_host_prompts"], sent)
    assert _write_submit_user_row(session, sent, None)["origin"] == "human"
    assert "host_prompt" not in _compute_host_turn_frame("r", sid, session, sent)


def test_retry_selects_the_live_ask_inside_a_force_user_leading_carrier(
    carrier_session,
):
    db, install = carrier_session
    sid, session_key, session = install(
        [_composite_carrier(), {"role": "assistant", "content": "failed"}]
    )

    response = _dispatch(sid, "retry")

    assert response["result"] == {"type": "send", "message": "REAL ASK"}
    _assert_scaffold_preserved(db, session_key, session)


@pytest.mark.parametrize("command", ["retry", "undo"])
def test_rewind_matches_cold_sanitized_carrier_to_unchanged_warm_ask(
    carrier_session, command
):
    db, install = carrier_session
    carrier = _composite_carrier()
    carrier["content"] = carrier["content"].replace(
        "REAL ASK",
        "  REAL ASK\n\n<memory-context>\nprivate\n</memory-context>  ",
    )
    sid, session_key, session = install(
        [carrier, {"role": "assistant", "content": "failed"}]
    )
    raw_holder(db)._execute_write(lambda conn: conn.execute(
        "UPDATE messages SET api_content = ? "
        "WHERE session_id = ? AND role = 'user'",
        (carrier["content"], session_key),
    ))
    # A live agent still has the raw wire form while a cold DB projection has
    # already applied the role-aware sanitize_context(...).strip() rule and
    # retained the raw provider wire in api_content.
    session["history"][0] = carrier.copy()
    session["agent"]._session_messages = list(session["history"])

    response = _dispatch(sid, command)

    assert response["result"]["message"] == "REAL ASK"
    _assert_scaffold_preserved(db, session_key, session)


def test_retry_fails_closed_when_transcript_changes_after_snapshot(
    carrier_session, monkeypatch
):
    db, install = carrier_session
    sid, session_key, session = install(
        [_composite_carrier(), {"role": "assistant", "content": "failed"}]
    )
    sibling = open_persistence(db.scope)
    # The store's rewind writes through this step after it planned against its snapshot.
    from persistence.sqlite.conversation._store import rewind as store_rewind
    original_rewind = store_rewind.rewind_to_message

    def _append_then_rewind(*args, **kwargs):
        seed_messages(sibling, session_key, {"role": "assistant", "content": "concurrent tail"})
        return original_rewind(*args, **kwargs)

    monkeypatch.setattr(store_rewind, "rewind_to_message", _append_then_rewind)
    before_history = [dict(message) for message in session["history"]]

    response = _dispatch(sid, "retry")

    assert response["error"]["code"] == 5008
    assert "active transcript changed" in response["error"]["message"]
    assert session["history"] == before_history
    rows = transcript_rows(db, session_key, TranscriptRead(view=TranscriptView.ALL))
    assert [(row["content"], row["active"], row["display_kind"]) for row in rows] == [
        (_composite_carrier()["content"], 1, None),
        ("failed", 1, None),
        ("concurrent tail", 1, None),
    ]
    sibling.close()


@pytest.mark.parametrize("command", ["retry", "undo"])
def test_rewind_allows_database_only_reaction_metadata_change(
    carrier_session, command
):
    db, install = carrier_session
    sid, session_key, session = install(
        [
            {"role": "user", "content": "OLDER ASK"},
            {"role": "assistant", "content": "older answer"},
            _composite_carrier(),
            {"role": "assistant", "content": "failed"},
        ]
    )
    older_answer = next(
        row
        for row in transcript_rows(db, session_key)
        if row["role"] == "assistant" and row["content"] == "older answer"
    )
    assert db.messages.set_reaction(
        session_key, older_answer["id"], "👍", author="user"
    )

    response = _dispatch(sid, command)

    assert response["result"]["message"] == "REAL ASK"
    _assert_scaffold_preserved(db, session_key, session, prefix_len=2)


def test_retry_ignores_buried_ephemeral_scaffolding_missing_from_db(
    carrier_session,
):
    db, install = carrier_session
    sid, session_key, session = install(
        [
            {"role": "user", "content": "OLDER ASK"},
            {"role": "assistant", "content": "older answer"},
            _composite_carrier(),
            {"role": "assistant", "content": "failed"},
        ]
    )
    session["history"].insert(
        2,
        {
            "role": "user",
            "content": "internal recovery nudge",
            "_dropped_toolcall_nudge": True,
        },
    )
    session["agent"]._session_messages = list(session["history"])

    response = _dispatch(sid, "retry")

    assert response["result"] == {"type": "send", "message": "REAL ASK"}
    _assert_scaffold_preserved(db, session_key, session, prefix_len=2)


def test_retry_drops_buried_ephemeral_scaffolding_from_the_warm_prefix(
    carrier_session,
):
    db, install = carrier_session
    sid, session_key, session = install(
        [
            {"role": "user", "content": "OLDER ASK"},
            {"role": "assistant", "content": "candidate answer"},
            {"role": "assistant", "content": "verified answer"},
            _composite_carrier(),
            {"role": "assistant", "content": "failed"},
        ]
    )
    session["history"].insert(
        2,
        {
            "role": "user",
            "content": "[System: verify before stopping]",
            "_verification_stop_synthetic": True,
        },
    )
    session["agent"]._session_messages = list(session["history"])

    response = _dispatch(sid, "retry")

    assert response["result"] == {"type": "send", "message": "REAL ASK"}
    assert [message.get("content") for message in session["history"][:3]] == [
        "OLDER ASK",
        "candidate answer",
        "verified answer",
    ]
    active = conversation(db, session_key, ConversationRequest(include_row_ids=True))
    # Alternation repair is a model/memory projection; the two durable source
    # rows remain independently recoverable ahead of the inserted scaffold.
    assert [message.get("content") for message in active[:3]] == [
        "OLDER ASK",
        "candidate answer",
        "verified answer",
    ]
    assert active[3]["display_kind"] == "hidden"
    assert "REAL ASK" not in active[3]["content"]
    assert session["history"][3]["display_kind"] == "hidden"
    assert "REAL ASK" not in session["history"][3]["content"]


def test_retry_preserves_older_warm_media_while_targeting_plain_ask(
    carrier_session,
):
    db, install = carrier_session
    sid, session_key, session = install(
        [
            {"role": "user", "content": "look\n[screenshot]"},
            {"role": "assistant", "content": "seen"},
            _composite_carrier(),
            {"role": "assistant", "content": "failed"},
        ]
    )
    session["history"][0]["content"] = [
        {"type": "text", "text": "look"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,x"}},
    ]
    session["agent"]._session_messages = list(session["history"])

    response = _dispatch(sid, "retry")

    assert response["result"] == {"type": "send", "message": "REAL ASK"}
    assert isinstance(session["history"][0]["content"], list)
    _assert_scaffold_preserved(db, session_key, session, prefix_len=2)


def test_undo_targets_the_composite_carrier_not_an_older_user_turn(
    carrier_session,
):
    db, install = carrier_session
    sid, session_key, session = install(
        [
            {"role": "user", "content": "OLDER ASK"},
            {"role": "assistant", "content": "older answer"},
            _composite_carrier(),
            {"role": "assistant", "content": "failed"},
        ]
    )

    response = _dispatch(sid, "undo")

    assert response["result"]["type"] == "prefill"
    assert response["result"]["message"] == "REAL ASK"
    active = conversation(db, session_key, ConversationRequest(include_row_ids=True))
    assert [message.get("content") for message in active[:2]] == [
        "OLDER ASK",
        "older answer",
    ]
    _assert_scaffold_preserved(db, session_key, session, prefix_len=2)


def test_undo_rewinds_media_placeholder_without_treating_it_as_retry(
    carrier_session,
):
    db, install = carrier_session
    carrier = _composite_carrier()
    carrier["content"] = carrier["content"].replace(
        "REAL ASK", "look\n[screenshot]"
    )
    sid, session_key, session = install(
        [carrier, {"role": "assistant", "content": "seen"}]
    )

    response = _dispatch(sid, "undo")

    assert response["result"]["type"] == "prefill"
    assert response["result"]["message"] == "look\n[screenshot]"
    active = conversation(db, session_key)
    assert len(active) == 1
    assert active[0]["display_kind"] == "hidden"
    assert "look\n[screenshot]" not in active[0]["content"]
    assert len(session["history"]) == 1
    assert session["history"][0]["content"] == active[0]["content"]
    assert session["history"][0]["display_kind"] == "hidden"


def test_session_undo_preserves_the_composite_carriers_scaffold(carrier_session):
    db, install = carrier_session
    sid, session_key, session = install(
        [_composite_carrier(), {"role": "assistant", "content": "answer"}]
    )

    # Fork architecture note (parity 2026-08-29): session.undo is half-turn
    # based (hermes_undo core, paired with session.redo) — upstream's rewrite
    # rewinds a whole user turn per call. n=2 half-turns covers the same
    # exchange; the scaffold-preservation contract under test is identical.
    response = _session_undo(sid, n=2)

    assert response["result"]["removed"] == 2
    _assert_scaffold_preserved(db, session_key, session)


def test_history_projection_unwraps_composite_and_hides_sole_handoff():
    composite = {**_composite_carrier(), "_row_id": 7}
    sole_handoff = {
        **composite,
        "content": composite["content"].split("\n\nREAL ASK", 1)[0],
    }

    assert server._history_to_messages(
        [composite, {"role": "user", "content": "newer ask", "_row_id": 9}]
    ) == [
        {"role": "user", "text": "REAL ASK", "row_id": 7},
        {"role": "user", "text": "newer ask", "row_id": 9},
    ]
    assert server._history_to_messages([sole_handoff]) == []


def test_retry_preserves_literal_media_like_text(carrier_session):
    db, install = carrier_session
    carrier = _composite_carrier()
    carrier["content"] = carrier["content"].replace(
        "REAL ASK", "inspect [image|ybres:RID]"
    )
    sid, session_key, session = install(
        [carrier, {"role": "assistant", "content": "failed"}]
    )
    response = _dispatch(sid, "retry")

    assert response["result"] == {
        "type": "send",
        "message": "inspect [image|ybres:RID]",
    }
    _assert_scaffold_preserved(db, session_key, session)


def test_retry_rejects_durable_media_before_rewind_when_warm_view_is_text(
    carrier_session,
):
    db, install = carrier_session
    carrier = _composite_carrier()
    handoff = carrier["content"].rsplit("\n\nREAL ASK", 1)[0]
    durable_carrier = carrier.copy()
    durable_carrier["content"] = [
        {"type": "text", "text": handoff},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,x"}},
    ]
    sid, session_key, session = install(
        [durable_carrier, {"role": "assistant", "content": "failed"}]
    )
    # The warm projection can be a degraded text-only view that compares equal
    # to the durable media payload. Durable retryability must still be checked
    # before the physical carrier and tail are archived.
    warm_carrier = carrier.copy()
    warm_carrier["content"] = handoff + "\n\n[screenshot]"
    session["history"][0] = warm_carrier
    session["agent"]._session_messages = list(session["history"])
    before_history = [message.copy() for message in session["history"]]

    response = _dispatch(sid, "retry")

    assert response["error"]["code"] == 4018
    assert session["history"] == before_history
    assert len(conversation(db, session_key)) == 2


def test_retry_rejects_pending_attachments_before_mutating_history(carrier_session):
    db, install = carrier_session
    sid, session_key, session = install(
        [_composite_carrier(), {"role": "assistant", "content": "failed"}]
    )
    session["attached_images"] = ["/tmp/pending.png"]
    before_memory = list(session["history"])

    response = _dispatch(sid, "retry")

    assert response["error"]["code"] == 4018
    assert session["history"] == before_memory
    assert len(conversation(db, session_key)) == 2

def test_prompt_row_id_rewind_preserves_scaffold_before_regeneration(
    carrier_session, monkeypatch
):
    db, install = carrier_session
    sid, session_key, session = install(
        [_composite_carrier(), {"role": "assistant", "content": "failed"}]
    )
    target_row_id = conversation(
        db, session_key, ConversationRequest(include_row_ids=True)
    )[0]["_row_id"]
    seen = {}

    class _Agent:
        _session_messages = list(session["history"])
        _last_flushed_db_idx = len(_session_messages)
        _db_flush_scan_prefix = list(_session_messages)

        def run_conversation(
            self, prompt, conversation_history=None, stream_callback=None, **_kwargs
        ):
            seen["prompt"] = prompt
            seen["history"] = list(conversation_history or [])
            return {
                "final_response": "regenerated",
                "messages": [
                    *(conversation_history or []),
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": "regenerated"},
                ],
            }

    class _ImmediateThread:
        def __init__(self, target=None, daemon=None, args=(), kwargs=None, name=None):
            self._target = lambda: target(*args, **(kwargs or {}))

        def start(self):
            self._target()

    session["agent"] = _Agent()
    monkeypatch.setattr(server.threading, "Thread", _ImmediateThread)
    monkeypatch.setattr(server, "_get_usage", lambda _agent: {})
    monkeypatch.setattr(server, "render_message", lambda *_args: "")
    monkeypatch.setattr(server, "_emit", lambda *_args: None)

    response = server._methods["prompt.submit"](
        "request-id",
        {
            "session_id": sid,
            "text": "EDITED ASK",
            "truncate_before_row_id": target_row_id,
            "truncate_before_user_ordinal": 0,
            "confirm_truncate": True,
        },
    )

    assert response["result"]["status"] == "streaming"
    assert seen["prompt"] == "EDITED ASK"
    assert len(seen["history"]) == 1
    assert seen["history"][0]["display_kind"] == "hidden"
    assert "REAL ASK" not in seen["history"][0]["content"]
    active = conversation(db, session_key, ConversationRequest(include_row_ids=True))
    # The cut keeps only the scaffold; the edited prompt is then durable at submit (#111868),
    # written AFTER the truncation, so it is the single active user turn after the scaffold.
    assert [(m.get("display_kind"), m["content"]) for m in active] == [
        ("hidden", active[0]["content"]),
        (None, "EDITED ASK"),
    ]
    assert "REAL ASK" not in active[0]["content"]
    assert active[1]["_row_id"] > target_row_id
