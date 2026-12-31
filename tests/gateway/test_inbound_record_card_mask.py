"""A Telegram inbound record holds no card number the turn text masks (t_aeb0267c).

With ``security.mask_card_numbers_user_messages`` on, the turn text was masked while the full number stayed in the
row's ``display_metadata.inbound_record``, and in the restart spool. The number is ``test_redact_cards.VISA``:
published sample numbers (4111 1111 1111 1111) are never masked.
"""

import asyncio
import json
import threading
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agent.redact_cards import card_numbers, mask_card_numbers
from gateway import drain_notice, inbound_record, written
from gateway.config import GatewayConfig
from gateway.fork_ext import restart_followups
from gateway.platforms.event import MessageEvent
from gateway.run_busy import leftover_steer_display_metadata
from gateway.session import SessionEntry, SessionSource, SessionStore
from session_rules.origin import parts_of
from tests.agent.test_redact_cards import MC, VISA, _cfg
from hermes_cli.config import FailedConfigRead
from hermes_cli.config_backend import ConfigBackendUnavailable
from tests.gateway.test_inbound_record import _event, _voice_event
from tests.gateway.test_steer_inbound_record import (
    _agent, _busy, _correction_row, _gate_reads, _redirect, _runner, _steer, _steer_row)

SAID = f"place it on {VISA}"
HIDDEN = f"XXXXXXXXXXXX{VISA[-4:]}"
MASKED = f"place it on {HIDDEN}"
KNOB = "mask_card_numbers_user_messages"


async def _idle(monkeypatch):
    return inbound_record.display_metadata(_event(text=SAID)[1])


async def _voice(monkeypatch):
    ev = _voice_event()
    path = ev.media_urls[0]
    inbound_record.attach_transcript(ev, [path], [{"path": path, "transcript": SAID, "provider": "parakeet"}])
    return inbound_record.display_metadata(ev)


async def _steered(monkeypatch):
    runner, agent = _runner(), _agent()
    await _steer(runner, agent, _event(text=SAID)[1])
    return _steer_row(agent)["display_metadata"]


async def _redirected(monkeypatch):
    runner, agent = _runner(), _agent()
    await _redirect(runner, agent, _event(text=SAID)[1])
    return _correction_row(agent)["display_metadata"]


async def _leftover(monkeypatch):
    runner, agent = _runner(), _agent()
    await _steer(runner, agent, _event(text=SAID)[1])
    return leftover_steer_display_metadata(agent, agent._drain_pending_steer())


def _command(verb):
    async def path(monkeypatch):
        runner = _runner()
        adapter = _busy(monkeypatch, runner)
        _, ev = _event(text=f"/{verb} {SAID}")
        if verb == "goal":
            runner._enqueue_goal_turn(ev, SAID, label="kickoff", kickoff=True)
        else:
            await getattr(runner, f"_busy_{verb}_command")(ev, "key", ev.source)
        return inbound_record.display_metadata(adapter._pending_messages["key"])
    return path


_PATHS = {"idle": _idle, "voice": _voice, "steer": _steered, "redirect": _redirected, "leftover": _leftover,
          **{f"/{verb}": _command(verb) for verb in ("queue", "steer", "goal")}}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _PATHS)
async def test_a_stored_record_is_masked_and_approves_nothing_when_the_setting_is_on(monkeypatch, path):
    with _cfg(**{KNOB: True}):
        meta = await _PATHS[path](monkeypatch)
    rec = meta[inbound_record.KEY]
    assert VISA not in json.dumps(meta)
    assert rec["redacted"] is True and rec["edited"] is True
    assert (rec["text"] or rec["transcript"]).endswith(MASKED)   # his other words stay readable (a later "stop")
    assert _gate_reads({"display_metadata": meta}) == "approval-edited"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _PATHS)
async def test_the_record_keeps_his_words_when_the_setting_is_off(monkeypatch, path):
    with _cfg():
        meta = await _PATHS[path](monkeypatch)
    assert "redacted" not in meta[inbound_record.KEY]
    assert _gate_reads({"display_metadata": meta}).endswith(SAID)


def test_a_message_without_a_card_still_approves_when_the_setting_is_on():
    with _cfg(**{KNOB: True}):
        meta = inbound_record.display_metadata(_event(text="place it")[1])
    assert _gate_reads({"display_metadata": meta}) == "place it"


# -- the setting is the owning profile's: a shared bot's own profile may say otherwise ----------------------------

@pytest.fixture
def routed(tmp_path, monkeypatch):
    """``routed(owner=, bot=)``: a runner in the receiving bot's profile whose chats run in another one."""
    from agent import secret_scope

    def make(*, owner, bot):
        homes = {"bot": tmp_path / "bot", "owner": tmp_path / "bot" / "profiles" / "owner"}
        for name, on in (("bot", bot), ("owner", owner)):
            homes[name].mkdir(parents=True, exist_ok=True)
            (homes[name] / "config.yaml").write_text(f"security:\n  {KNOB}: {str(on).lower()}\n", encoding="utf-8")
        monkeypatch.setenv("HERMES_HOME", str(homes["bot"]))
        runner = _runner()
        runner.config.multiplex_profiles = True
        monkeypatch.setattr(runner, "_resolve_profile_home_for_source", lambda source: homes["owner"])
        return runner

    before = secret_scope.is_multiplex_active()
    secret_scope.set_multiplex_active(True)
    yield make
    secret_scope.set_multiplex_active(before)


class _TurnStarted(BaseException):
    """The turn reached the agent."""


async def _opened_turn_metadata(runner, monkeypatch, event):
    """The ``persist_user_display_metadata`` the real handler hands the turn *event* opens; session I/O is stubbed."""
    entry = SessionEntry(session_id="s", session_key="key", created_at=datetime(2026, 1, 1), updated_at=datetime(2026, 1, 1))
    seen = []

    async def started(**kwargs):
        seen.append(kwargs["persist_user_display_metadata"])
        raise _TurnStarted

    async def reraise(exc, *args):
        raise exc

    for name, value in {
            "_hmwa_resolve_session": AsyncMock(return_value=(event.source, entry, "key")),
            "_hmwa_open_session": AsyncMock(return_value=(False, True)), "_hmwa_acquire_turn_lease": AsyncMock(),
            "_mark_durable_active_turn": AsyncMock(), "_hmwa_run_session_hygiene": AsyncMock(return_value=[]),
            "_hmwa_first_contact_notes": AsyncMock(), "_async_session_store": SimpleNamespace(
                _store=runner.session_store, load_transcript=AsyncMock(return_value=[])),
            "_pinned_session_context_prompt": lambda *a, **kw: "", "_hmwa_agent_error_reply": reraise,
            "_run_agent": started}.items():
        monkeypatch.setattr(runner, name, value, raising=False)
    runner._session_run_generation["key"] = 1
    with pytest.raises(_TurnStarted):
        await runner._handle_message_with_agent(event, event.source, "key", 1)
    return seen[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [True, False])
async def test_a_turns_row_follows_the_owning_profile(routed, monkeypatch, owner):
    from gateway.run_turn_persistence import GatewayTurnPersistenceMixin
    runner = routed(owner=owner, bot=not owner)
    _, ev = _event(text=SAID)
    prepared = SimpleNamespace(persist_user_message="x", message_text="x", persist_user_timestamp=1.0,
                               persist_user_display_kind=None, persistence_owner="o")
    row = GatewayTurnPersistenceMixin._hmwa_user_transcript_entry(ev, prepared, 1.0, runner)
    for meta in (await _opened_turn_metadata(runner, monkeypatch, ev), row["display_metadata"]):
        assert (VISA not in json.dumps(meta)) is owner
        assert _gate_reads({"display_metadata": meta}) == ("approval-edited" if owner else SAID)


async def _spool(runner, *args, **kw):
    """What ``_preserve_followup_across_restart`` leaves on disk, and the turn the next boot makes of it."""
    assert await runner._preserve_followup_across_restart("key", *args, **kw)
    [record], _stale = restart_followups.take_followups()
    return record, MessageEvent(text=record["text"], source=SessionSource.from_dict(record["source"]),
                                **restart_followups.event_kwargs(record["event"]))


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["queued event", "bare leftover"])
@pytest.mark.parametrize("owner", [True, False])
async def test_a_restart_spools_the_record_as_the_owning_profile_says(routed, monkeypatch, tmp_path, owner, how):
    runner = routed(owner=owner, bot=not owner)
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    _, ev = _event(text=SAID)
    if how == "queued event":
        record, turn = await _spool(runner, ev, None)
    else:
        record, turn = await _spool(runner, None, MASKED, ev.source,
                                    writers={"metadata": dict(ev.metadata), "message_id": ev.message_id})
    assert (VISA not in json.dumps(record)) is owner
    assert record["text"] == (MASKED if owner or how == "bare leftover" else SAID)
    assert ev.metadata[inbound_record.KEY]["text"] == SAID   # the live event is not changed
    rec = turn.metadata[inbound_record.KEY]
    assert rec["edited"] is owner and rec.get("redacted", False) is owner


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("no such profile"), ConfigBackendUnavailable("plane down")],
                         ids=["no profile", "backend refused"])
async def test_a_profile_scope_that_cannot_be_entered_masks_and_still_spools(monkeypatch, tmp_path, error):
    @contextmanager
    def refused(source):
        raise error
        yield

    runner = _runner()
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    with patch.object(runner, "_profile_scope_for_source", refused):
        record, _turn = await _spool(runner, _event(text=SAID)[1], None)
    assert VISA not in json.dumps(record)


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [
    {"side_effect": OSError("EMFILE")},
    {"side_effect": SystemExit("config backend unavailable")},
    {"return_value": FailedConfigRead({"security": {KNOB: False}}, error=OSError("EIO"), fallback="defaults")}],
    ids=["read error", "backend refused", "fallback served"])
async def test_a_config_that_cannot_be_read_masks_what_is_spooled_and_stored(monkeypatch, tmp_path, read):
    runner = _runner()
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    _, ev = _event(text=SAID)
    with patch("hermes_cli.config.load_config_readonly", **read):
        record, _turn = await _spool(runner, ev, None)
        meta = inbound_record.display_metadata(ev, runner)
    assert VISA not in json.dumps([record, meta])


@pytest.mark.asyncio
async def test_a_cancel_while_the_record_is_masked_does_not_lose_the_follow_up(monkeypatch, tmp_path):
    runner, masking, go = _runner(), threading.Event(), threading.Event()
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    _, ev = _event(text=SAID)
    real = inbound_record._stored

    def slow(*args):
        masking.set()
        assert go.wait(10)
        return real(*args)

    monkeypatch.setattr(inbound_record, "_stored", slow)
    task = asyncio.create_task(runner._preserve_followup_across_restart(
        "key", None, MASKED, ev.source, writers={"metadata": dict(ev.metadata)}))
    assert await asyncio.to_thread(masking.wait, 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    go.set()
    await asyncio.get_running_loop().shutdown_default_executor()   # the worker finishes what it began
    assert [r["text"] for r in restart_followups.take_followups()[0]] == [MASKED]


@pytest.mark.asyncio
async def test_a_message_kept_in_silence_is_masked_too(monkeypatch, tmp_path):
    """Restart notices off: ``drain_notice`` stores it, in a batch."""
    runner = _runner()
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    with _cfg(**{KNOB: True}):
        assert await drain_notice._store(runner, "key", _event(text=SAID)[1], admitted=True)
    [record], _stale = restart_followups.take_followups()
    assert record["event"]["metadata"][inbound_record.KEY]["text"] == MASKED
    assert VISA not in json.dumps(record)


@pytest.mark.asyncio
async def test_every_copy_of_the_words_in_a_spooled_event_is_masked_alike(monkeypatch, tmp_path):
    """The next boot still knows who wrote which part, and what he said."""
    runner = _runner()
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    _, ev = _event(text="stop, CVC: 817")
    _, more = _event(text=SAID)
    inbound_record.mark_merged(ev, more)
    ev.text = f"{ev.text}\n\n{more.text}"
    ev.reply_to_text, ev.channel_context, ev._goal_prompt = f"is it {MC}?", f"[Kim] {MC}", "stop, CVC: 817"
    ev._parts = ((("1", "Ace"),), "stop, CVC: 817"), ((("1", "Ace"),), SAID)
    with _cfg(**{KNOB: True}):
        record, turn = await _spool(runner, ev, None)
    event = record["event"]
    his = [record["text"], event["metadata"][inbound_record.KEY],
           *(event[name] for name in ("reply_to_text", "channel_context", "_goal_prompt", "_parts", "_said"))]
    his[1] = {name: his[1].get(name) for name in ("text", "transcript")}   # a time or an id may hold these three digits
    his.append([part[2] for part in event["_written"]])
    assert not [secret for secret in (VISA, MC) if secret in json.dumps(record)]
    assert "CVC: XXX" in json.dumps(his) and "817" not in json.dumps(his)
    assert turn.text == f"stop, CVC: XXX\n\n{MASKED}"
    assert written.fitted(turn) == ("human", None)
    assert inbound_record.sender_words(turn) == ("stop, CVC: XXX", MASKED)
    assert turn.text.startswith(turn._goal_prompt)
    assert ev.text.endswith(SAID) and VISA in json.dumps([ev._said, ev._written])   # the live event is not changed


@pytest.mark.asyncio
async def test_what_he_said_is_masked_also_when_the_queued_text_is_already(monkeypatch, tmp_path):
    runner = _runner()
    adapter = _busy(monkeypatch, runner)
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    with _cfg(**{KNOB: True}):
        _, ev = _event(text=f"/queue {SAID}")
        await runner._busy_queue_command(ev, "key", ev.source)
        record, _turn = await _spool(runner, adapter._pending_messages["key"], None)
    assert VISA not in json.dumps(record) and record["text"] == MASKED


@pytest.mark.asyncio
async def test_a_said_number_that_cannot_be_masked_counts_as_a_message_nobody_can_read(monkeypatch, tmp_path):
    """A mention splits its number in his own words, not in the turn text. Dropped words could be a refusal."""
    runner = _runner()
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    _, ev = _event(text=f"{HALVES[0]} @b2 {HALVES[1]}")
    ev.text = " ".join(HALVES)
    ev._written = ()
    with _cfg(**{KNOB: True}):
        record, turn = await _spool(runner, ev, None)
    assert not [half for half in HALVES if half in json.dumps(record)]
    assert inbound_record.sender_words(turn) == (inbound_record.WITHDRAWN,)


@pytest.mark.asyncio
async def test_a_number_split_by_the_stripped_mention_is_in_no_copy(monkeypatch, tmp_path):
    """Telegram records ``_written`` before it strips the bot's mention (Prism 577f0e3496dd)."""
    runner = _runner()
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    _, ev = _event(text=f"pay {VISA[:4]} @helper_bot {VISA[4:8]} {VISA[8:12]} {VISA[12:]}")
    assert ev._written
    ev.text = f"pay {VISA[:4]} {VISA[4:8]} {VISA[8:12]} {VISA[12:]}"
    with _cfg(**{KNOB: True}):
        record, turn = await _spool(runner, ev, None)
    assert not {s for s in (VISA, f"{VISA[4:8]} {VISA[8:12]}") if s in json.dumps(record)}
    assert turn.text == f"pay XXXX XXXX XXXX {VISA[12:]}" and written.fitted(turn)[0] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("typed, seen, said", [
    ("CVC: 817 (card) for SKU817A", f"CVC: 817 (card (https://e.example/{VISA})) for SKU817A",
     "CVC: XXX (card) for SKU817A"),
    (f"{VISA}x", f"{VISA} (https://e.example/) x", f"{HIDDEN}x"),
    (f"{VISA[:4]} @b2 {VISA[4:8]} {VISA[8:12]} {VISA[12:]}", f"{VISA[:4]} {VISA[4:8]} {VISA[8:12]} {VISA[12:]}",
     inbound_record.WITHDRAWN)], ids=["cvc", "glued", "mention"])
@pytest.mark.parametrize("verb", ["queue", "edit"])
async def test_what_he_said_is_masked_when_only_the_masked_text_knew_the_number(
        monkeypatch, tmp_path, verb, typed, seen, said):
    """The queued text was masked before the spool saw it, and the number was never in his words as the mask reads them
    (Prism 48ae34fe7971)."""
    runner = _runner()
    adapter = _busy(monkeypatch, runner)
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    with _cfg(**{KNOB: True}):
        for command in ("/queue", "/queue edit 1")[:1 + (verb == "edit")]:
            _, ev = _event(text=f"{command} {typed if command.endswith('1') or verb == 'queue' else 'hello'}")
            if typed in ev.text:
                ev.text = f"{command} {seen}"
            await runner._busy_queue_command(ev, "key", ev.source)
        queued = adapter._pending_messages["key"]
        record, turn = await _spool(runner, queued, None)
    assert not {s for s in (VISA, f"{VISA[4:8]} {VISA[8:12]}") if s in json.dumps(record)} and "CVC: 817" not in json.dumps(record)
    assert inbound_record.sender_words(turn)[-1].endswith(said)


@pytest.mark.asyncio
async def test_the_digits_of_a_cvc_stay_in_other_words_of_the_replayed_text(monkeypatch, tmp_path):
    """The replayed turn reads what the live one would have (Prism 56ee4d485571)."""
    runner = _runner()
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    _, ev = _event(text=f"SKU817A, ORDER-817, 29 pieces. Card: {VISA}; CVC: 817, exp 09/29")
    with _cfg(**{KNOB: True}):
        record, turn = await _spool(runner, ev, None)
    want = f"SKU817A, ORDER-817, 29 pieces. Card: XXXXXXXXXXXX{VISA[-4:]}; CVC: XXX, exp XX/XX"
    assert turn.text == want == mask_card_numbers(ev.text, json_quoting=False)
    assert inbound_record.sender_words(turn) == (want,) and written.fitted(turn) == ("human", None)


HALVES = f"{VISA[:4]} {VISA[4:8]}", f"{VISA[8:12]} {VISA[12:]}"
_CARD_TEXT = f"Card: XXXXXXXXXXXX{VISA[-4:]}; CVC: XXX"


@pytest.mark.parametrize("text, fields, secrets", [
    (f"pay {HALVES[0]} {HALVES[1]}",
     {"_written": (("human", None, f"pay {HALVES[0]}"), ("wake", None, f" {HALVES[1]}", 0))}, HALVES),
    (_CARD_TEXT, {"_said": (("CVC: 817", (), ()),), "_goal_prompt": "CVC: 817", "reply_to_text": "CVC: 817",
                  "_parts": (((), "CVC: 817"),)}, ("817",)),
    (_CARD_TEXT, {"_goal_prompt": f"{VISA}x", "_parts": (((), f"{VISA}x"),)}, (VISA,)),
    ("continue", {"_goal_prompt": f"Card: {VISA}"}, (VISA,)),
    ("continue", {"_parts": (((), f"Card: {VISA}"),)}, (VISA,)),
    ("continue", {"_written": (("human", None, f"Card: {VISA}"),)}, (VISA,)),
    (f"{VISA}x", {"reply_to_text": f"Card: {VISA}", "_goal_prompt": f"{VISA}x", "_parts": (((), f"{VISA}x"),),
                  "channel_context": f"{VISA}x", "_said": ((f"{VISA}x", (), ()),)}, (VISA,)),
    (f"a {HALVES[0]} {HALVES[1]}", {"_parts": (((), f"a {HALVES[0]}"), ((), HALVES[1]))}, HALVES),
], ids=["split between writers", "cvc copies", "glued copies", "goal only", "steers only", "writer only", "glued text",
        "split between steers"])
def test_no_spooled_copy_shows_what_another_one_hides(text, fields, secrets):
    """Prism 746d320398a4, d41230b04cec, 74f466531174, 48ae34fe7971."""
    with _cfg(**{KNOB: True}):
        stored = json.dumps(inbound_record.spooled(None, fields, None, text))
    assert not [secret for secret in secrets if secret in stored]
    with _cfg():
        assert inbound_record.spooled(None, fields, None, text) == (text, fields)


def test_writers_that_share_a_number_keep_their_parts():
    fields = {"_written": (("human", None, f"pay {HALVES[0]}"), ("wake", None, f" {HALVES[1]}", 0))}
    with _cfg(**{KNOB: True}):
        text, event = inbound_record.spooled(None, fields, None, f"pay {HALVES[0]} {HALVES[1]}")
    assert text == f"pay XXXX XXXX XXXX {VISA[12:]}"
    assert written.fitted(SimpleNamespace(text=text, **event))[1] == [
        written.Part("human", None, text[:13]), written.Part("wake", None, text[13:], 0)]


@pytest.mark.asyncio
async def test_a_json_prompt_is_still_json_after_the_restart(monkeypatch, tmp_path):
    """The replayed text and a failed turn's row read as the live mask leaves them (Prism 56ee4d485571)."""
    runner = _runner()
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    _, ev = _event(text=f'{{"card":{VISA},"cvc":817}}')
    want = {"card": f"XXXXXXXXXXXX{VISA[-4:]}", "cvc": "XXX"}
    with _cfg(**{KNOB: True}):
        record, turn = await _spool(runner, ev, None)
        assert json.loads(inbound_record.row_content(ev.text)) == want
    assert json.loads(turn.text) == want and turn.text == mask_card_numbers(ev.text)
    assert VISA not in json.dumps(record) and written.fitted(turn) == ("human", None)


# -- the user row the gateway writes for a turn that failed ------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("masking", [True, False, "unreadable"])
async def test_the_row_of_a_failed_turn_holds_no_number(monkeypatch, tmp_path, masking):
    """The turn raises, and the row is read back from state.db."""
    runner = _runner()
    runner.session_store = store = SessionStore(tmp_path / "sessions", GatewayConfig())
    monkeypatch.setattr(runner, "_hmwa_stop_typing_for_turn", AsyncMock())
    _, ev = _event(text=SAID)
    ev._written = (written.Part("wake", None, "[note]"), *ev._written)   # two writers: the row records the layout
    ev.text = f"[note]\n\n{SAID}"
    entry = store.get_or_create_session(ev.source)
    prepared = runner._PreparedTurn([], "", ev.text, None, None, None, entry.session_id, "owner")
    read = ({"side_effect": OSError("EMFILE")} if masking == "unreadable" else
            {"return_value": {"security": {KNOB: masking}}})
    with patch("hermes_cli.config.load_config_readonly", **read):
        await runner._hmwa_agent_error_reply(RuntimeError("boom"), ev, ev.source, entry, entry.session_key, prepared)
    [row] = [r for r in store.load_transcript_rows(entry.session_id) if r["role"] == "user"]
    assert (VISA not in json.dumps(row, default=str)) is bool(masking)
    assert row["content"] == f"[note]\n\n{MASKED if masking else SAID}"
    assert [(p.origin, p.text) for p in parts_of(row)] == [("wake", "[note]"), ("human", MASKED if masking else SAID)]


# -- a number the raw text hides (glued to a letter) that the turn text shows ------------------------------------

@pytest.mark.parametrize("said, turn", [
    (f"{VISA[:4]} @b2 {VISA[4:8]} {VISA[8:12]} {VISA[12:]} and {MC}",
     f"{VISA[:4]} {VISA[4:8]} {VISA[8:12]} {VISA[12:]} and {MC}"),
    (f"pay {VISA[:4]}\\u2010@b2 {VISA[4:8]}\\u2010{VISA[8:12]}\\u2010{VISA[12:]}",
     f"pay {VISA[:4]}\\u2010 {VISA[4:8]}\\u2010{VISA[8:12]}\\u2010{VISA[12:]}"),
    (f"{VISA} and {VISA[:8]}X{VISA[8:]}", f"{VISA} and {VISA[:8]}X{VISA[8:]}")],
    ids=["stripped mention", "escaped dashes and a mention", "X between the digits"])
def test_masking_one_number_does_not_leave_another_in_the_record(said, turn):
    _, ev = _event(text=said)
    ev.text = turn
    with _cfg(**{KNOB: True}):
        rec = inbound_record.display_metadata(ev)[inbound_record.KEY]
    assert "text" not in rec and rec["redacted"] is True and rec["edited"] is True
    assert rec["from_id"] == ev.metadata[inbound_record.KEY]["from_id"]


@pytest.mark.parametrize("said, turn, around, kept", [
    (f"stop, {VISA}x and {MC}", f"stop, {VISA} (https://e.example/) x and {MC}", {}, f"stop, {HIDDEN}x and XXXXXXXXXXXX{MC[-4:]}"),
    ("stop, CVC: 817 (card)", f"stop, CVC: 817 (card (https://e.example/{VISA}))", {}, "stop, CVC: XXX (card)"),
    ("stop, CVC: @b2 817", f"stop, CVC: 817 (https://e.example/{VISA})", {}, "stop, CVC: @b2 XXX"),
    ("stop, exp 09/29", "stop, exp 09/29", {"reply_to_text": f"use {VISA}"}, "stop, exp XX/XX"),
    ("stop, CVC: 817", "stop, CVC: 817", {"channel_context": f"[Kim] use {VISA}"}, "stop, CVC: XXX"),
    ("| of | CVC |\n|---|---|\n| card | 817 |", f"| of | CVC |\n|---|---|\n| card (https://e.example/{VISA}) | 817 |", {},
     "| of | CVC |\n|---|---|\n| card | XXX |")],
    ids=["against a letter", "hidden link", "stripped mention", "quoted message", "channel context", "table"])
def test_a_cvc_the_turn_text_masks_is_masked_in_the_record(said, turn, around, kept):
    """The number that marks it is not in the record itself."""
    _, ev = _event(text=said)
    ev.text = turn
    for name, value in around.items():
        setattr(ev, name, value)
    with _cfg(**{KNOB: True}):
        rec = inbound_record.display_metadata(ev)[inbound_record.KEY]
    assert rec["text"] == kept and rec["redacted"] is True and rec["edited"] is True
    with _cfg():
        assert inbound_record.display_metadata(ev)[inbound_record.KEY]["text"] == said


def test_a_number_the_record_never_held_does_not_drop_his_words():
    """The turn text writes out a hidden link's URL; the record holds only what he sees."""
    _, ev = _event(text="place it")
    ev.text = f"place it (https://e.example/{VISA})"
    with _cfg(**{KNOB: True}):
        meta = inbound_record.display_metadata(ev)
    assert meta[inbound_record.KEY]["text"] == "place it"
    assert _gate_reads({"display_metadata": meta}) == "place it"


def test_two_numbers_that_share_a_group_keep_the_words_once_both_are_masked():
    shared = "4532 0151 1121 4000 0000 0000 0366"   # the first one's last group opens the second
    _, ev = _event(text=f"stop {shared} now")
    assert len(card_numbers(shared)) == 2
    with _cfg(**{KNOB: True}):
        rec = inbound_record.display_metadata(ev)[inbound_record.KEY]
    assert rec["text"].startswith("stop XXXX") and rec["text"].endswith(" now")
    assert not card_numbers(rec["text"]) and rec["edited"] is True


def test_a_masked_record_keeps_its_words_when_it_is_stored_again():
    _, ev = _event(text=SAID)
    with _cfg(**{KNOB: True}):
        ev.metadata = inbound_record.display_metadata(ev)
        assert inbound_record.display_metadata(ev)[inbound_record.KEY]["text"] == MASKED


# -- a carried-over steer keeps its record: one case per caller of ``_carry_over_event`` that has one -------------

@pytest.mark.asyncio
@pytest.mark.parametrize("masking", [True, False])
@pytest.mark.parametrize("caller", ["exhaustion reset", "evicted agent", "behind an interrupt message"])
async def test_a_carried_over_steer_keeps_its_record_and_message_id(monkeypatch, caller, masking):
    runner, agent = _runner(), _agent()
    adapter = _busy(monkeypatch, runner)
    _, ev = _event(text=SAID if masking else "place it")
    with _cfg(**{KNOB: masking}):
        await _steer(runner, agent, ev)
        if caller == "evicted agent":
            runner._agent_cache["key"] = (agent, None)
            runner._queue_steer_after_eviction("key", ev.source, runner._take_steer_before_eviction("key", ev.source))
        else:
            leftover = agent._drain_pending_steer()
            result = {"pending_steer": leftover, "compression_exhausted": True,
                      inbound_record.LEFTOVER_STEER_META: leftover_steer_display_metadata(agent, leftover)}
            if caller == "exhaustion reset":
                assert runner._defer_past_failed_settlement(result, adapter, ev.source, "key", None)
            else:
                runner._merge_leftover_steer(result, adapter, ev.source, "key", None, "an interrupt message")
        turn = adapter._pending_messages["key"]
        meta = inbound_record.display_metadata(turn)
    assert turn.message_id == "4242"
    assert VISA not in json.dumps(turn.metadata)
    assert _gate_reads({"display_metadata": meta}) == ("approval-edited" if masking else "place it")
