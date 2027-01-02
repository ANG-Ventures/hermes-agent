"""A message delivered by mid-turn /steer must not be replayed by restart backfill.

Incident 2026-10-18 05:49 (#hypercube): Ace sent one message while Apollo was mid-turn. The busy
handler steered it into the running turn (a ``display_kind='steer'`` user row) and Apollo answered
it. The steer row is persisted WITHOUT ``platform_message_id``: the inbound id lives only in the
origin header ``_steer_text_with_origin`` prepends. At 05:54 the gateway restarted; the Discord
backfill asked the transcript authority whether message 1561360611428802601 was present, got
"absent", re-injected it, and Apollo answered it a second time ("That's the same message twice").

These tests drive the REAL producer (``GatewayRunner._steer_text_with_origin``), the REAL steer row
shape (``steer_user_row``), a REAL store, and the REAL backfill sweep.
"""
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.fixtures.storage_seed import seed_session

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "gateway"))

from test_restart_backfill import (  # noqa: E402
    _FakeAuthor, _FakeChannel, _build_adapter_with_store, _make_msg, _seed_session_for_channel, _tmp_home, append_row,  # noqa: F401
)


def _steer_payload(msg_id: int, chat_id: int, text: str, reply_to: str | None = None,
                   reply_text: str | None = None) -> str:
    from gateway.config import GatewayConfig, Platform
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource

    runner = GatewayRunner(config=GatewayConfig())
    source = SessionSource(platform=Platform.DISCORD, chat_id=str(chat_id), chat_type="group",
                           user_id="11111", message_id=str(msg_id))
    event = MessageEvent(text=text, source=source, message_id=str(msg_id), reply_to_message_id=reply_to,
                         reply_to_text=reply_text)
    return runner._steer_text_with_origin(text, event)


def _wire_client(adapter, channel):
    adapter._restart_recovery.mark_channel_active(str(channel.id))
    adapter._client = SimpleNamespace(
        user=_FakeAuthor(99999, "bot", bot=True),
        get_channel=lambda _id: channel,
        fetch_channel=AsyncMock(return_value=channel),
    )


@pytest.mark.asyncio
async def test_mid_turn_steered_message_is_not_replayed_by_backfill(_tmp_home):
    from agent.prompt_builder import steer_user_row

    adapter, store, db = _build_adapter_with_store(_tmp_home)
    author = _FakeAuthor(11111)
    channel = _FakeChannel(987600, [])
    msg = _make_msg(1561360611428802601, author, channel, content="the hotspot keeps dropping")
    channel._messages = [msg]
    session_id = _seed_session_for_channel(adapter, store, db, channel, author)

    row = steer_user_row(_steer_payload(msg.id, channel.id, "the hotspot keeps dropping"), agent=None)
    append_row(db, session_id=session_id, role="user", content=row["content"],
                      display_kind=row["display_kind"])
    assert db.messages.has_platform_message_id(session_id, str(msg.id)) is False  # the gap: no column id

    assert store.has_platform_message_id_answerable(session_id, str(msg.id)) == (True, True)
    _wire_client(adapter, channel)
    await adapter._backfill_missed_messages()
    assert adapter._dispatched == [], "a steer-delivered message must not be re-injected after restart"


@pytest.mark.asyncio
async def test_leftover_steer_turn_is_not_replayed_by_backfill(_tmp_home):
    """A leftover steer runs as the next user turn with the origin header as its persisted text."""
    adapter, store, db = _build_adapter_with_store(_tmp_home)
    author = _FakeAuthor(11111)
    channel = _FakeChannel(987601, [])
    msg = _make_msg(70601, author, channel, content="late message")
    channel._messages = [msg]
    session_id = _seed_session_for_channel(adapter, store, db, channel, author)

    append_row(db, session_id=session_id, role="user",
                      content=_steer_payload(msg.id, channel.id, "late message"))
    _wire_client(adapter, channel)
    await adapter._backfill_missed_messages()
    assert adapter._dispatched == []


@pytest.mark.asyncio
async def test_unrelated_steer_and_quoted_id_do_not_mask_a_missed_message(_tmp_home):
    """Controls: a steer for a DIFFERENT message (also one that replies to the missed message, or quotes
    or pastes a text holding its id as JSON or its whole origin envelope), an id that is a prefix of it, and an id
    quoted in ordinary user text (no origin header) all leave the missed message recoverable."""
    from agent.prompt_builder import steer_user_row

    adapter, store, db = _build_adapter_with_store(_tmp_home)
    author = _FakeAuthor(11111)
    channel = _FakeChannel(987602, [])
    missed = _make_msg(70602, author, channel, content="missed while down")
    channel._messages = [missed]
    session_id = _seed_session_for_channel(adapter, store, db, channel, author)

    other = steer_user_row(_steer_payload(7060299, channel.id, "a different steer", reply_to="70602"), agent=None)
    append_row(db, session_id=session_id, role="user", content=other["content"],
                      display_kind=other["display_kind"])
    quoting = steer_user_row(_steer_payload(7060299, channel.id, "fix this", reply_to="70601",
                                            reply_text='{"message_id": "70602"}'), agent=None)
    assert '{"message_id": "70602"}' in quoting["content"]
    append_row(db, session_id=session_id, role="user", content=quoting["content"],
                      display_kind=quoting["display_kind"])
    # A log excerpt that holds the missed message's whole envelope, quoted by the steer or pasted into it.
    excerpt = _steer_payload(missed.id, channel.id, "log excerpt")
    for text, reply in (("and this", {"reply_to": "70601", "reply_text": excerpt}), (f"see {excerpt}", {})):
        envelope = steer_user_row(_steer_payload(7060298, channel.id, text, **reply), agent=None)
        assert '"message_id": "70602"' in envelope["content"]
        append_row(db, session_id=session_id, role="user", content=envelope["content"],
                          display_kind=envelope["display_kind"])
    append_row(db, session_id=session_id, role="user",
                      content='look at {"message_id": "70602"} in this log')
    append_row(db, session_id=session_id, role="assistant",
                      content=_steer_payload(missed.id, channel.id, "echoed by the model"))

    assert store.has_platform_message_id_answerable(session_id, "70602") == (True, False)
    _wire_client(adapter, channel)
    await adapter._backfill_missed_messages()
    assert [m.id for m in adapter._dispatched] == [70602]


async def _turn_text(runner, adapter, event) -> str:
    """The user row's text for *event*, as the adapter takes it in and the runner prepares it."""
    taken = []
    adapter._start_session_processing = lambda e, key: taken.append(e) or True
    await adapter.handle_message(event)
    return await runner._prepare_inbound_message_text(event=taken[0], source=event.source, history=[])


def _wired_event(text, **fields):
    from gateway.config import GatewayConfig, Platform
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource
    from tests.e2e.conftest import _make_discord_adapter_wired

    source = SessionSource(platform=Platform.DISCORD, chat_id="987603", chat_type="group", user_id="11111")
    return (GatewayRunner(config=GatewayConfig()), _make_discord_adapter_wired()[0],
            MessageEvent(text=text, source=source, message_id="70699", **fields))


@pytest.mark.asyncio
@pytest.mark.usefixtures("_tmp_home")
@pytest.mark.parametrize("where", ["text", "channel_context", "file"])
async def test_an_envelope_pasted_into_a_turn_opening_message_does_not_mask_the_message_it_names(
        where, monkeypatch):
    from session_rules.fork_markers import steer_origin_names

    log = _steer_payload(70602, 987603, "log excerpt")
    runner, adapter, event = _wired_event(f"see {log}" if where == "text" else "see this",
                                          channel_context=log if where == "channel_context" else None)
    if where == "file":
        async def expand(*args):
            return "see this", f"\n\n{log}"
        monkeypatch.setattr("gateway.session_context_refs.authored_reference_context", expand)
    text = await _turn_text(runner, adapter, event)
    assert '"message_id": "70602"' in text   # still there to read
    assert not steer_origin_names(text, "70602")


@pytest.mark.asyncio
@pytest.mark.usefixtures("_tmp_home")
@pytest.mark.parametrize("path", ["photo merged in", "released as one", "carried over", "replayed after a restart"])
async def test_a_leftover_steer_without_its_flag_keeps_the_id_it_carries(path):
    """Control: its envelope is the gateway's own, so its message was delivered and must not be replayed."""
    from gateway import queue_mgmt
    from gateway.platforms.base import merge_pending_message_event
    from gateway.platforms.event import MessageType
    from session_rules.fork_markers import steer_origin_names

    runner, adapter, person = _wired_event("and this")
    leftover = runner._leftover_steer_event(_steer_payload(70601, 987603, "late"), {}, person.source, None)
    if path == "photo merged in":
        person.media_urls, person.media_types, person.message_type = ["/x/a.pdf"], ["application/pdf"], MessageType.DOCUMENT
        merge_pending_message_event({"key": leftover}, "key", person)
    elif path == "released as one":
        leftover = queue_mgmt.merge_user_events([person, leftover])
    elif path == "carried over":
        leftover = runner._carry_over_event("key", person.source, leftover.text)
    else:
        leftover._leftover_steer, leftover._hermes_restart_followup_path = False, "spool.json"
    assert leftover._leftover_steer is False
    text = (await _turn_text(runner, adapter, leftover) if path == "replayed after a restart" else
            await runner._prepare_inbound_message_text(event=leftover, source=leftover.source, history=[]))
    assert steer_origin_names(text, "70601")


def test_redacted_steer_origin_counts_as_present(tmp_path, monkeypatch):
    """privacy.redact_pii hashes message_id in the header on non-Discord platforms."""
    from gateway.config import GatewayConfig, Platform
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource
    from test_has_platform_message_id_answerable import _make_store

    monkeypatch.setattr("gateway.run._hermes_home", tmp_path)
    (tmp_path / "config.yaml").write_text("privacy:\n  redact_pii: true\n", encoding="utf-8")
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="555", chat_type="group", user_id="7")
    payload = GatewayRunner(config=GatewayConfig())._steer_text_with_origin(
        "hi", MessageEvent(text="hi", source=source, message_id="8812"))
    assert '"8812"' not in payload  # the raw id is really absent from the row

    store = _make_store(tmp_path)
    seed_session(store._db, "s1", "telegram")
    append_row(store._db, session_id="s1", role="user", content=payload)
    assert store.has_platform_message_id_answerable("s1", "8812") == (True, True)
    assert store.has_platform_message_id_answerable("s1", "8813") == (True, False)


def test_origin_header_constant_matches_the_producer():
    from session_rules.fork_markers import STEER_ORIGIN_HEADER

    assert _steer_payload(1, 2, "x").splitlines()[0] == STEER_ORIGIN_HEADER


@pytest.mark.asyncio
async def test_a_message_that_joined_the_resume_turn_is_not_replayed_by_the_next_start(_tmp_home):
    """Typed while a restart's resume waited, it merged into that event, and a second kill came before the answer: the
    turn's row named no message, so the next start stored and ran it again (t_41c4d142)."""
    from gateway.platforms.event import MessageEvent

    from gateway.platforms.base import merge_pending_message_event
    adapter, store, db = _build_adapter_with_store(_tmp_home)
    author = _FakeAuthor(11111)
    channel = _FakeChannel(987601, [])
    msg = _make_msg(1561360611428802611, author, channel, content="and the second router")
    channel._messages = [msg]
    session_id = _seed_session_for_channel(adapter, store, db, channel, author)
    resume = MessageEvent(text="", source=None, internal=True)
    merge_pending_message_event({"k": resume}, "k", MessageEvent(text=msg.content, source=None, message_id=str(msg.id)),
                                merge_text=True)
    append_row(db, session_id=session_id, role="user", content=resume.text, platform_message_id=resume.message_id)
    _wire_client(adapter, channel)
    await adapter._backfill_missed_messages()
    assert adapter._dispatched == []
