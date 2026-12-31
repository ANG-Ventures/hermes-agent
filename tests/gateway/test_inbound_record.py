"""The Telegram adapter records who sent each inbound message (t_118d31b1).

hermes-home's Amazon chat-buy gate approves a Telegram "place it" only from the gateway's OWN record of the
inbound update in Ace's DM: the sender id from the update, and no forward origin (a forward reports the
ORIGINAL author, Prism 3bc50b229c84). These tests pin that the record is built from the message object,
travels on the event, is marked when batching merges two messages, and reaches the persisted user row.
"""

import ast
import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway import inbound_record
from gateway.config import PlatformConfig
from tests.gateway.conftest import _ensure_telegram_mock  # noqa: E402

_ensure_telegram_mock()
sys.modules.pop("plugins.platforms.telegram.adapter", None)
from plugins.platforms.telegram.adapter import TelegramAdapter  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
WHEN = datetime(2026, 11, 18, 23, 0, 5, tzinfo=timezone.utc)


def _msg(text="place it", *, message_id=4242, user_id=571820863, **extra):
    chat = SimpleNamespace(id=571820863, type="private", title=None, full_name="Ace")
    says = {"quote": None, "via_bot": None, "forward_origin": None, "entities": (), "caption_entities": (), **extra}
    return SimpleNamespace(chat=chat, from_user=SimpleNamespace(id=user_id, full_name="Ace"), text=text,
                           message_thread_id=None, is_topic_message=False, message_id=message_id,
                           reply_to_message=None, date=WHEN, forum_topic_created=None, **says)


def _event(**kw):
    from gateway.platforms.event import MessageType
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="***", extra={}))
    return adapter, adapter._build_message_event(_msg(**kw), MessageType.TEXT)


def test_a_typed_dm_message_carries_its_own_sender_and_no_forward():
    _, ev = _event()
    assert ev.metadata[inbound_record.KEY] == {
        "platform": "telegram", "from_id": "571820863", "chat_id": "571820863", "message_id": "4242",
        "date": WHEN.timestamp(), "kind": "text", "text": "place it", "forwarded": False, "edited": False,
        "quoted": False}
    assert inbound_record.display_metadata(ev) == {inbound_record.KEY: ev.metadata[inbound_record.KEY]}


@pytest.mark.parametrize("field,value", [("forward_origin", SimpleNamespace(type="user")),
                                         ("is_automatic_forward", True)])
def test_a_forwarded_message_is_recorded_as_forwarded(field, value):
    _, ev = _event(**{field: value})
    assert ev.metadata[inbound_record.KEY]["forwarded"] is True


def test_an_edited_message_is_recorded_as_edited():
    _, ev = _event(edit_date=WHEN)
    assert ev.metadata[inbound_record.KEY]["edited"] is True


@pytest.mark.parametrize("unreadable", ["quote", "via_bot", "forward_origin", "entities"])
def test_a_message_that_cannot_say_is_not_recorded_as_free_of_quotes(unreadable):
    """t_8c269c7b. Telegram's own shapes: ``tests/plugins/test_telegram_record_quoted_ptb.py``."""
    message = _msg()
    delattr(message, unreadable)
    assert inbound_record.telegram_record(message)["quoted"] is None


def test_internal_events_never_carry_a_record():
    _, ev = _event()
    ev.internal = True
    assert inbound_record.display_metadata(ev) == {}


@pytest.mark.asyncio
async def test_text_batching_marks_a_merged_record():
    adapter, first = _event(text="place")
    second = adapter._build_message_event(_msg("it", message_id=4243), first.message_type)
    adapter._enqueue_text_event(first)
    adapter._enqueue_text_event(second)
    try:
        (pending,) = adapter._pending_text_batches.values()
        assert pending.metadata[inbound_record.KEY]["merged"] is True
        assert pending.metadata[inbound_record.KEY]["message_id"] == "4242"
    finally:
        for task in adapter._pending_text_batch_tasks.values():
            task.cancel()
        await asyncio.sleep(0)


def test_media_batching_marks_a_merged_record():
    adapter, first = _event(text="yes")
    second = adapter._build_message_event(_msg("photo 2", message_id=4243), first.message_type)
    pending = {}
    adapter._merge_into_pending(pending, "k", first)
    assert "merged" not in pending["k"].metadata[inbound_record.KEY]
    adapter._merge_into_pending(pending, "k", second)
    assert pending["k"].metadata[inbound_record.KEY]["merged"] is True


def _rec(ev):
    return ev.metadata[inbound_record.KEY]


@pytest.mark.parametrize("kind", ["text", "photo"])
def test_busy_pending_merge_marks_a_merged_record(kind):
    """Prism 7fb14e749eb2: the busy fast-path ``merge_pending_message_event`` absorbs text and photos."""
    from gateway.platforms.base import merge_pending_message_event
    from gateway.platforms.event import MessageType
    adapter, first = _event(text="place it")
    second = adapter._build_message_event(_msg("fwd", message_id=4243), MessageType.TEXT)
    if kind == "photo":
        for ev in (first, second):
            ev.message_type, ev.media_urls, ev.media_types = MessageType.PHOTO, ["/tmp/x.jpg"], ["image/jpeg"]
    pending = {}
    merge_pending_message_event(pending, "k", first, merge_text=True)
    assert "merged" not in _rec(pending["k"])
    merge_pending_message_event(pending, "k", second, merge_text=True)
    assert pending["k"] is first and _rec(first)["merged"] is True


@pytest.mark.asyncio
async def test_busy_text_debounce_marks_a_merged_record():
    """Prism 7fb14e749eb2 repro: "place it" (4242) then a forward (4243) inside the debounce window."""
    adapter, first = _event(text="place it")
    second = adapter._build_message_event(_msg("fwd", message_id=4243, forward_origin=SimpleNamespace(type="user")),
                                          first.message_type)
    try:
        await adapter._queue_text_debounce("k", first)
        await adapter._queue_text_debounce("k", second)
        state = adapter._text_debounce_store()["k"]
        assert state.event.message_id == "4243"
        assert inbound_record.display_metadata(state.event)[inbound_record.KEY]["merged"] is True
    finally:
        adapter._discard_text_debounce("k")
        await asyncio.sleep(0)


def test_a_record_naming_another_message_id_reads_as_merged():
    """Backstop at the single reader: an event whose message_id moved off the recorded one is not that message."""
    _, ev = _event()
    ev.message_id = "4243"
    assert inbound_record.display_metadata(ev)[inbound_record.KEY]["merged"] is True
    assert "merged" not in _rec(ev)


def test_queue_merge_of_user_items_marks_the_head_and_leaves_the_items():
    from gateway.queue_mgmt import merge_user_events
    adapter, first = _event(text="place it")
    second = adapter._build_message_event(_msg("fwd", message_id=4243), first.message_type)
    head = merge_user_events([first, second])
    assert _rec(head)["merged"] is True
    assert "merged" not in _rec(first) and "merged" not in _rec(second)
    assert "merged" not in _rec(merge_user_events([first]))


def test_every_persisted_user_row_spreads_the_record():
    """Both ``_run_agent`` calls in run_turn.py and the transient-failure transcript entry put
    ``inbound_record.display_metadata(...)`` (or ``turn_display``, which adds to it) into the user row's display_metadata."""
    trees = [ast.parse((REPO / "gateway" / name).read_text(encoding="utf-8"))
             for name in ("run_turn.py", "run_turn_persistence.py")]

    def spreads_record(d):
        spread = [getattr(v, "value", v) if isinstance(v, ast.Await) else v
                  for k, v in zip(d.keys, d.values) if k is None] if isinstance(d, ast.Dict) else []
        return any(isinstance(v, ast.Call) and isinstance(v.func, ast.Attribute)
                   and v.func.attr in ("display_metadata", "turn_display")
                   and getattr(v.func.value, "id", "") == "inbound_record" for v in spread)

    sites = []
    for node in (n for tree in trees for n in ast.walk(tree)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "_run_agent":
            meta = next((k.value for k in node.keywords if k.arg == "persist_user_display_metadata"), None)
            if meta is not None:
                sites.append(spreads_record(meta.values[0] if isinstance(meta, ast.BoolOp) else meta))
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Subscript) and getattr(t.slice, "value", None) == "display_metadata"
                for t in node.targets):
            sites.append(spreads_record(node.value))
    assert len(sites) >= 3 and all(sites), sites


# -- t_239103a9: a voice note's record carries the gateway's own transcript --------------------------------------

def _voice_event(caption=None, n_clips=1):
    from gateway.platforms.event import MessageType
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="***", extra={}))
    msg = _msg(None, voice=SimpleNamespace(file_id="v1", duration=2), caption=caption)
    ev = adapter._build_message_event(msg, MessageType.VOICE)
    ev.media_urls = [f"/cache/audio/v{i}.ogg" for i in range(n_clips)]
    ev.media_types = ["audio/ogg"] * n_clips
    return ev


def _stt(result):
    def stt(path, *a, **k):
        return dict(result) if isinstance(result, dict) else result(path)
    return stt


def test_a_voice_note_is_recorded_as_kind_voice_with_no_text():
    rec = _rec(_voice_event())
    assert rec["kind"] == "voice" and rec["text"] is None and "transcript" not in rec


@pytest.mark.parametrize("attr,kind", [("audio", "audio"), ("photo", "photo"), ("document", "document")])
def test_media_messages_name_their_kind(attr, kind):
    from gateway.platforms.event import MessageType
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="***", extra={}))
    ev = adapter._build_message_event(_msg(None, caption="cap", **{attr: [SimpleNamespace(file_id="f")]}),
                                      MessageType.TEXT)
    assert _rec(ev)["kind"] == kind and _rec(ev)["text"] == "cap"


def _runner(tmp_path):
    from tests.gateway.test_voice_stt_cancelled_by_stop import _runner as runner
    return runner(tmp_path)


@pytest.mark.asyncio
async def test_inbound_voice_stt_writes_transcript_and_source_into_the_record(tmp_path):
    from unittest.mock import patch
    runner, ev = _runner(tmp_path), _voice_event()
    with patch("speech.transcription.transcriber.transcribe_audio",
               _stt({"success": True, "transcript": "Place it.", "provider": "parakeet"})):
        text = await runner._enrich_inbound_voice(ev, ev.source, "COMPOSED place it", ev.media_urls)
    assert "Place it." in text
    rec = inbound_record.display_metadata(ev)[inbound_record.KEY]
    assert rec["transcript"] == "Place it." and rec["transcript_source"] == "parakeet"
    assert rec["text"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [{"success": False, "error": "503"}, {"success": True, "transcript": "  "}])
async def test_failed_or_empty_stt_leaves_no_transcript(tmp_path, result):
    from unittest.mock import patch
    runner, ev = _runner(tmp_path), _voice_event()
    with patch("speech.transcription.transcriber.transcribe_audio", _stt(result)), \
            patch("speech.transcription.transcriber.transcribe_audio_local_fallback", _stt({"success": False})):
        await runner._enrich_inbound_voice(ev, ev.source, "place it", ev.media_urls)
    assert inbound_record.display_metadata(ev)[inbound_record.KEY]["transcript"] is None


@pytest.mark.asyncio
async def test_two_clips_carry_no_transcript(tmp_path):
    from unittest.mock import patch
    runner, ev = _runner(tmp_path), _voice_event(n_clips=2)
    with patch("speech.transcription.transcriber.transcribe_audio",
               _stt({"success": True, "transcript": "place it", "provider": "local"})):
        await runner._enrich_inbound_voice(ev, ev.source, "", ev.media_urls)
    assert inbound_record.display_metadata(ev)[inbound_record.KEY]["transcript"] is None


@pytest.mark.asyncio
async def test_pending_voice_path_also_records_the_transcript(tmp_path):
    from unittest.mock import patch
    runner, ev = _runner(tmp_path), _voice_event()
    runner._pending_event_audio_paths = lambda e: list(e.media_urls)
    with patch("speech.transcription.transcriber.transcribe_audio",
               _stt({"success": True, "transcript": "Place it.", "provider": "local"})):
        await runner._transcribe_pending_audio_event_once(ev, "")
    rec = inbound_record.display_metadata(ev)[inbound_record.KEY]
    assert rec["transcript"] == "Place it." and rec["transcript_source"] == "local"


def test_attach_transcript_ignores_a_typed_record_and_keeps_a_shallow_copy_intact():
    import copy
    _, ev = _event()
    inbound_record.attach_transcript(ev, ["/a.ogg"], [{"path": "/a.ogg", "transcript": "place it"}])
    assert "transcript" not in _rec(ev)
    voice = _voice_event()
    twin = copy.copy(voice)
    inbound_record.attach_transcript(voice, voice.media_urls,
                                     [{"path": voice.media_urls[0], "transcript": "yes", "provider": "x"}])
    assert _rec(voice)["transcript"] == "yes" and "transcript" not in _rec(twin)
