"""No store, spool, row or server gets what a person wrote but through the card mask (t_b2d9e239).

Three fixes in a row each ended with three more places that kept the number. Two halves, so no place is found by hand:

* ``person_words`` finds every writer in the source and follows what it writes back to a person's words: a new writer that
  goes round the mask is red here. A census test (``scripts/check_census_tests.py``).
* the masks themselves get a card number in every field they are given: a new field they leave is red here.
"""

from __future__ import annotations

import dataclasses
import json
import os

import pytest

from gateway import inbound_record, written
from gateway.config import Platform
from gateway.fork_ext import restart_followups
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource
from tests.agent.test_redact_cards import VISA
from tests.gateway.person_words import NO_WORDS, Source, words
from tests.gateway.test_card_mask_stores import _setting
from tests.gateway.test_inbound_record_card_mask import _spool
from tests.gateway.test_steer_inbound_record import _runner

#: What the reading takes for a person's words and is not, or is masked where the source does not show it: the function that
#: reads it, the one that writes it, or ``reader -> writer``. No row for a store of his words: mask those.
NOT_HIS_WORDS = {
    # The gateway's and the scheduler's own notices.
    "gateway/hosted_rooms.py::append_event": "a scheduled job's output; what he posts goes through append_user_event",
    "gateway/kanban_lifecycle_file_sink.py::send": "card notices",
    "gateway/kanban_wake_freshness.py::_log_release": "a card's wake",
    "gateway/wake.py::_self_post_chat_completion": "a card's wake, to this gateway's own API, whose admission masks it",
    "gateway/owner_reach.py::_append": "the question an agent asks him",
    "gateway/owner_reach.py::_call_wake_text -> gateway/owner_reach.py::_wake_agent": "the options of that question",
    "gateway/session_note.py::accept": "a local script's line",
    "gateway/session_note.py::_write": "the same line, as it was saved",
    # What the agent wrote: ``mask_card_numbers_replies`` is its setting.
    "gateway/rich_sent_store.py::_update": "messages the bot sent",
    "plugins/platforms/matrix/adapter_html.py::get_html": "the bot's reply as HTML",
    "plugins/platforms/whatsapp_cloud/adapter.py::_send_exec_approval_prompt": "the command an agent wants to run",
    # Rows and envelopes that were masked when they were first written, and text a model makes of them.
    "gateway/session_transcript.py::rewrite_transcript": "rows of the store, or the model's summary of them",
    "gateway/slash_commands_session.py::_handle_save_command._render_and_write": "rows of the store; he names the format",
    "gateway/slash_commands.py::_write_merge_record": "a model's summary, and titles the store has",
    "gateway/platforms/event.py::get_command_args -> gateway/host_pin.py::append_outside_a_turn": "/merge: as above",
    "gateway/platforms/event.py::_command_text -> gateway/host_pin.py::append_outside_a_turn": "/merge: as above",
    "gateway/session_ingress_media.py::_committed_arrival_context": "the committed copy of a redelivered message",
    "gateway/session_envelope.py::_native_notes": "the places of a message's files among the input's, and masked words",
    "gateway/written.py::envelope_spans": "only where each writer's part of the text begins and ends",
    # Masked by the call that ``_followup_to_spool`` hands to the writer: the second half of this file writes it.
    "gateway/fork_ext/restart_followups.py::_write": "inbound_record.spooled",
    # A pipe to the child process that runs the turn; it opens the turn with the mask.
    "tui_gateway/host_supervisor.py::_send_frame": "no store",
}

_NEW = "gateway/new_{}.py"
_UNMASKED = {
    "row": """
        def keep(store, event):
            store.messages.append("s", NewMessage(role="user", content=event.text))
        """,
    "admission": """
        def keep(self, event):
            payload = {"text": "", "quote": event.reply_to_text}
            def admit():
                self.persistence.admissions.admit(epoch=1, principal_id="p", session_id="s", request_id="r", payload=payload)
            return admit
        """,
    "spool": """
        def _dump(path, record):
            with open(path, "w") as fh:
                json.dump(record, fh)
        def keep(event):
            record = {}
            record["context"] = event.channel_context
            _dump("f", record)
        """,
    "names": """
        def keep(event):
            atomic_json_write("f", {"files": [os.path.basename(one) for one in event.media_urls]})
        """,
    "server": """
        async def _send(session, body):
            await session.post("http://remote", json=body)
        async def keep(session, title_preview):
            await _send(session, {"title": title_preview})
        """,
    "database": """
        def keep(conn, event):
            conn.execute("INSERT INTO t VALUES (?)", (event.text,))
        """,
    "helper": """
        def _words(event):
            return f"{event.channel_context} {event.text}"
        def keep(path, event):
            path.write_text(_words(event))
        """,
    "one of two ways": """
        from gateway.inbound_record import row_content
        def keep(path, event, quick):
            text = event.text if quick else row_content(event.text)
            path.write_text(text)
        """,
    "a mask some calls skip": """
        from gateway.inbound_record import row_content
        def keep(path, user_text, redact):
            if redact:
                user_text = row_content(user_text)
            path.write_text(user_text)
        """,
    "words given after the mask": """
        from gateway.inbound_record import row_content
        def keep(path, user_text, event):
            user_text = row_content(user_text)
            user_text = event.text
            path.write_text(user_text)
        """,
    "words given later in the loop": """
        from gateway.inbound_record import row_content
        def keep(path, user_text, events):
            user_text = row_content(user_text)
            for event in events:
                path.write_text(user_text)
                user_text = event.text
        """,
    "history": """
        def keep(path, conversation_history):
            path.write_text(conversation_history)
        """,
    "named argument": """
        def keep(path, event):
            path.write_text(data=event.text)
        """,
    "instructions": """
        def keep(path, ephemeral_system_prompt):
            path.write_text(ephemeral_system_prompt)
        """,
}
_MASKED = {
    "masked row": """
        from gateway.inbound_record import row_content
        def keep(store, event):
            store.messages.append("s", NewMessage(role="user", content=row_content(event.text)))
        """,
    "masked on a thread": """
        from gateway import inbound_record
        async def keep(path, runner, event):
            text = await inbound_record.off_loop_if_long(event.text, runner, None, inbound_record.row_content, event.text)
            path.write_text(text)
        """,
    "masked, then trimmed": """
        from gateway.inbound_record import masking_on, row_content
        def keep(path, user_text):
            if masking_on():
                user_text = row_content(user_text)
            with open(path) as fh:
                user_text = user_text.strip()
                path.write_text(user_text)
        """,
    "no words": """
        def keep(path, event):
            path.write_text(json.dumps({"id": event.message_id, "size": len(event.text)}))
        """,
}


@pytest.fixture(scope="module")
def unmasked():
    """``{(reader, "word -> writer: how")}`` of the gateway with the modules above in it."""
    import textwrap
    new = {_NEW.format(name.replace(" ", "_")): textwrap.dedent(text) for name, text in {**_UNMASKED, **_MASKED}.items()}
    return {(reader, line) for reader, lines in Source(new).unmasked().items() for line in lines}


def _rows_for(reader, line):
    writer = line.split(" -> ", 1)[1].rsplit(": ", 1)[0]
    return {reader, writer, f"{reader} -> {writer}"} & set(NOT_HIS_WORDS)


def test_every_writer_of_a_persons_words_goes_through_the_card_mask(unmasked):
    found = {(reader, line) for reader, line in unmasked if not reader.startswith("gateway/new_")}
    past = sorted(f"{reader}: {line}" for reader, line in found if not _rows_for(reader, line))
    assert not past, ("these write what a person said past the card mask, give them inbound_record.row_content(words, "
                      "runner, source):\n" + "\n".join(past))
    used = set().union(*(_rows_for(*one) for one in found))
    assert not sorted(set(NOT_HIS_WORDS) - used), "nothing here is such a writer any more: drop the row"


@pytest.mark.parametrize("name", _UNMASKED)
def test_a_new_writer_that_goes_round_the_mask_is_found(unmasked, name):
    assert [line for reader, line in unmasked if reader.startswith(_NEW.format(name.replace(" ", "_")))]


@pytest.mark.parametrize("name", _MASKED)
def test_a_new_writer_that_masks_is_not(unmasked, name):
    assert not [line for reader, line in unmasked if reader.startswith(_NEW.format(name.replace(" ", "_")))]


# -- the masks: a number in every field ----------------------------------------------------------------------------

_CARD = f"Card: {VISA}"


def _filled(tmp_path):
    """A message with a card number in each field that can hold a person's words, and the fields' names."""
    cached = tmp_path / f"{VISA}.pdf"
    cached.write_bytes(b"%PDF")
    known = {
        "text": _CARD, "media_urls": [str(cached)], "media_filenames": [cached.name], "_parts": (((), _CARD),),
        "_written": (written.Part("human", None, _CARD),), "_said": (inbound_record.Said(_CARD, (cached.name,), (_CARD,)),),
        "_made_of": (inbound_record.Sent("m1", words=_CARD, files=(str(cached),)),),
        "metadata": {inbound_record.KEY: {"text": _CARD}, "whatsapp_native": {"poll": {"question": _CARD}}},
    }
    fields = [f for f in dataclasses.fields(MessageEvent) if f.init and (f.name in words() or f.name in known)
              and (f.name == "text" or f.name not in restart_followups.NOT_CARRIED_FIELDS)]
    return {f.name: known.get(f.name, _CARD) for f in fields}


@pytest.mark.asyncio
async def test_the_restart_spool_masks_every_field_it_stores(monkeypatch, tmp_path):
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    given = _filled(tmp_path)
    assert {"text", "reply_to_text", "channel_context", "media_urls", "_goal_prompt"} <= set(given)
    event = MessageEvent(source=SessionSource(platform=Platform.TELEGRAM, chat_id="1", user_id="1"), **given)
    with _setting(True):
        record, turn = await _spool(_runner(), event, None)
    kept = {"text": record["text"], **record["event"]}
    assert not [name for name, value in kept.items() if VISA in json.dumps(value)]
    [file] = turn.media_urls   # the replay opens its copy, under the name the clip has in his words
    assert open(file, "rb").read() == b"%PDF" and os.path.exists(event.media_urls[0])
    assert list(turn._said[0][1]) == [os.path.basename(file)]
    with _setting(False):
        record, turn = await _spool(_runner(), event, None)
    assert record["text"] == _CARD and turn.media_urls == event.media_urls


@pytest.mark.asyncio
@pytest.mark.parametrize("masking", [True, False])
async def test_the_restart_spool_masks_a_number_only_a_clips_name_shows(monkeypatch, tmp_path, masking):
    """Prism 22b6b94fca24: a transcribed clip has left ``media_urls``, its name stays with his words."""
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    event = MessageEvent(text="pay it", source=SessionSource(platform=Platform.TELEGRAM, chat_id="1", user_id="1"),
                         _said=(inbound_record.Said("", (f"{VISA}.ogg",), ("pay it",)),))
    with _setting(masking):
        record, turn = await _spool(_runner(), event, None)
    assert (VISA in json.dumps(record)) is not masking
    assert turn._said[0][2] in (("pay it",), ["pay it"])


@pytest.mark.asyncio
@pytest.mark.parametrize("written", [0, 2], ids=["none of it", "half of it"])
async def test_a_spooled_file_that_cannot_be_copied_is_still_opened(monkeypatch, tmp_path, written):
    """Prism 095d82997f74: a folder that cannot be written, a disk that is full."""
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    cached = tmp_path / "cache" / f"{VISA}.pdf"
    cached.parent.mkdir()
    cached.write_bytes(b"%PDF")

    def copy(source, target):
        if written:
            with open(target, "wb") as fh:
                fh.write(b"%PDF"[:written])
        raise OSError("no space")
    monkeypatch.setattr(inbound_record.shutil, "copy2", copy)
    event = MessageEvent(text="see", media_urls=[str(cached)], source=SessionSource(platform=Platform.TELEGRAM, chat_id="1", user_id="1"))
    with _setting(True):
        record, turn = await _spool(_runner(), event, None)
    assert VISA not in json.dumps(record)
    assert turn.media_urls == [str(cached)] and os.listdir(cached.parent) == [cached.name]


def test_a_field_that_holds_no_words_is_a_field():
    assert not NO_WORDS - {f.name for f in dataclasses.fields(MessageEvent)}, "drop it from NO_WORDS"
