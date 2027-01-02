"""The adapter's inbound record crosses the connector and is stored with the turn (t_5fb6e79c).

A relay delivery runs from its admission row, so the record has two ways to go: the wire, then that row.
"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from fabric.connector.core import encode_frame, event_to_wire
from fabric.connector.telegram.inbound import _wire_id
from gateway import session_queue_batch
from gateway.inbound_record import KEY, display_metadata, mark_merged
from gateway.relay.ws_transport import _event_from_wire
from gateway.session_envelope import _snapshot_native, restore_native
from gateway.session_ingress_media import ingress_fingerprint
from persistence.authority.vocabulary import retry_input
from tests.agent.test_redact_cards import VISA, _cfg
from tests.gateway.test_inbound_record import _event
from tests.gateway.test_queue_verbs_durable import chat
from hermes_state import SessionDB


def _sent(**message):
    """A Telegram message as its adapter hands it over, and as the connector writes it."""
    event = _event(**message)[1]
    return event, json.loads(encode_frame(event_to_wire(event, str)))


def _admitted(wire, monkeypatch):
    """The admission row's payload of *wire* on the session host."""
    monkeypatch.setattr("gateway.session_envelope.reply_is_private", lambda *_a: False)
    runner = SimpleNamespace(session_store=SimpleNamespace(_generate_session_key=lambda _s: "k"), _adapter_for_source=lambda _s: None)
    event = _event_from_wire(wire)
    event.timestamp = datetime.fromtimestamp(0, UTC)   # as ``RelayAdapter._on_inbound``
    return json.loads(json.dumps(_snapshot_native(
        runner, event, None, encoded_source={**event.source.to_dict(), "is_bot": False})))


def _stored(payload, tmp_path):
    """``display_metadata`` of the transcript row of the turn *payload* opens."""
    event = restore_native(payload)
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db.create_session("s1", "telegram")
        db.append_message("s1", "user", event.text, display_metadata=display_metadata(event) or None)
        return db.get_messages("s1")[-1].get("display_metadata") or {}
    finally:
        db.close()


@pytest.mark.parametrize("message", [{}, {"forward_origin": SimpleNamespace(type="user")}], ids=["typed", "forwarded"])
def test_the_record_is_stored_as_the_adapter_made_it(tmp_path, monkeypatch, message):
    event, wire = _sent(text="place it", **message)
    assert event.metadata[KEY]["from_id"] and event.metadata[KEY]["forwarded"] is bool(message)
    assert _stored(_admitted(wire, monkeypatch), tmp_path) == {KEY: event.metadata[KEY]}


@pytest.mark.parametrize("record", [None, "ace", ["ace"], {}])
def test_a_connector_that_sends_no_record_gives_a_row_without_one(tmp_path, monkeypatch, record):
    _, wire = _sent(text="place it")
    with_record = _admitted(wire, monkeypatch)
    del wire[KEY]   # a connector of an earlier build
    if record is not None:
        wire[KEY] = record
    payload = _admitted(wire, monkeypatch)
    assert payload["text"] == "place it" and _stored(payload, tmp_path) == {}
    # The same message given again by an upgraded connector is the admission it already is.
    assert retry_input(payload) == retry_input(with_record) and ingress_fingerprint(payload) == ingress_fingerprint(with_record)


def test_no_other_metadata_is_read_off_the_wire():
    event, _ = _sent(text="place it")
    event.metadata["gateway_session_id"] = "s"
    wire = event_to_wire(event, str)
    assert "gateway_session_id" not in json.dumps(wire)
    assert _event_from_wire({**wire, "metadata": {"gateway_session_id": "s"}}).metadata == {KEY: event.metadata[KEY]}


def test_an_edit_is_one_message_under_the_id_the_connector_gives_it(tmp_path, monkeypatch):
    event, wire = _sent(text="place it", edit_date=datetime(2026, 11, 18, 23, 1, tzinfo=UTC))
    wire["message_id"] = _wire_id(event)
    assert wire["message_id"] != event.message_id and event.metadata[KEY]["edited"] is True
    assert _stored(_admitted(wire, monkeypatch), tmp_path) == {KEY: event.metadata[KEY]}
    wire["message_id"] = "77"   # a batch that moved its id to a later message
    assert _stored(_admitted(wire, monkeypatch), tmp_path)[KEY]["merged"] is True


def test_rows_that_run_as_one_turn_have_a_merged_record(tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.platforms.base._reply_anchor_for_event", lambda _event: "topic")
    rows = [{"admission_id": str(n), "request_id": str(n), "seq": n, "principal_id": "U1",
             "payload": _admitted(_sent(text=text)[1], monkeypatch)} for n, text in enumerate(("place it", "no, stop"))]
    live = SimpleNamespace(source=_event()[1].source)
    assert session_queue_batch._native_key(live, rows[0]) == session_queue_batch._native_key(live, rows[1]) is not None
    claim = session_queue_batch.compile_claim(rows[0], rows)
    assert _stored(claim["payload"], tmp_path)[KEY]["merged"] is True
    assert "merged" not in rows[0]["payload"]["native_text_v1"][KEY]   # the committed row stays as it was


@pytest.mark.asyncio
async def test_an_edited_row_keeps_the_words_he_sent_as_edited(tmp_path, monkeypatch):
    payload = _admitted(_sent(text="place it")[1], monkeypatch)
    async with chat(monkeypatch, False) as (_, _, authority, owner, _, _send):
        admissions = authority.persistence.admissions
        row, _ = admissions.admit(epoch=authority.epoch, principal_id="p", session_id=owner, request_id="r", payload=payload)
        admissions.replace_queued_text(epoch=authority.epoch, session_id=owner, admission_id=row.admission_id, text="cancel it")
        after = admissions.get(admission_id=row.admission_id).payload
    record = _stored(after, tmp_path)[KEY]
    assert (after["text"], record["text"], record["edited"]) == ("cancel it", "place it", True)


def test_a_batch_the_connector_joined_arrives_merged(tmp_path, monkeypatch):
    first, second = _event(text="place it")[1], _event(text="no, stop")[1]
    mark_merged(first, second)
    wire = json.loads(encode_frame(event_to_wire(first, str)))
    assert _stored(_admitted(wire, monkeypatch), tmp_path)[KEY]["merged"] is True


def test_a_card_number_is_masked_by_the_session_hosts_own_setting(tmp_path, monkeypatch):
    _, wire = _sent(text=f"place it on {VISA}")
    assert VISA in wire[KEY]["text"]
    payload = _admitted(wire, monkeypatch)
    with _cfg(mask_card_numbers_user_messages=True):
        stored = _stored(payload, tmp_path)[KEY]
    assert VISA not in json.dumps(stored) and stored["redacted"] is True
