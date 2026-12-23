"""Inbound voice STT: a TRANSIENT failure is retried (bounded); a terminal one is visible.

Case: a gateway restart replays a textless voice note from the restart follow-up spool. The replay
reaches STT while the transcription service is still coming up (connection refused / HTTP 503 /
model still loading). Before this change one failed attempt turned the note into the
could-not-be-transcribed marker, and the model answered the empty-content placeholder or the
marker instead of the user's words.

Contract:
  * transient errors (connection refused/reset, timeouts, HTTP 429/5xx, model not loaded yet) are
    retried up to ``len(_STT_RETRY_DELAYS_S) + 1`` attempts; a later success yields the transcript
    exactly once (one STT result recorded, one echo);
  * invalid data (unsupported format, oversize, missing attachment), an empty transcript, and a
    disabled STT are never retried;
  * when every attempt fails, the note says so and tells the model not to guess, instead of a
    neutral marker it can act on; a missing attachment never claims the audio is available;
  * order and per-message dedupe of clips are preserved; concurrent events do not share results;
  * a cancel during the retry wait propagates (no further attempts).

All audio paths and transcripts are synthetic.
"""

import asyncio
import time
from unittest.mock import patch

import pytest

import gateway.run_inbound as run_inbound
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource, SessionStore
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle  # noqa: F401

_STT = "speech.transcription.transcriber.transcribe_audio"
_LOCAL = "speech.transcription.transcriber.transcribe_audio_local_fallback"
_NO_LOCAL = {"success": False, "transcript": "", "error": "No installed local STT backend is available."}
_PLACEHOLDER = "(The user sent a message with no text content)"
_NOT_READY = {"success": False, "transcript": "", "error": "Connection error: Connection refused"}


def _heard(words, clip):
    """The model's text for a transcribed clip: the words, then the clip's path (upstream 82d8fa1fee2)."""
    return f'"{words}"\n[User sent audio: /cache/audio/{clip}.ogg]'


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr("gateway.run_inbound_transcription._STT_RETRY_DELAYS_S", (0.0, 0.0))


def _source(chat="1"):
    return SessionSource(platform=Platform.DISCORD, chat_id=chat, chat_type="dm", user_id="42", user_name="u")


def _bare_runner(stt_enabled=True):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(stt_enabled=stt_enabled)
    runner._has_setup_skill = lambda: False
    return runner


def _voice(paths=("/cache/audio/a.ogg",), chat="1", mid="m-1"):
    return MessageEvent(
        text=_PLACEHOLDER, message_type=MessageType.VOICE, source=_source(chat),
        media_urls=list(paths), media_types=["audio/ogg"] * len(paths), message_id=mid,
    )


class _Script:
    """Per-path scripted STT results; the last one repeats. Records every call."""

    def __init__(self, script):
        self.script = {p: list(r) for p, r in script.items()}
        self.calls = []

    def __call__(self, path, *a, **k):
        self.calls.append(path)
        seq = self.script[path]
        item = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(item, BaseException):
            raise item
        return item


def _ok(text):
    return {"success": True, "transcript": text, "provider": "synthetic"}


@pytest.mark.asyncio
async def test_not_ready_service_is_retried_and_transcript_reaches_model_once():
    runner = _bare_runner()
    stt = _Script({"/cache/audio/a.ogg": [_NOT_READY, _ok("turn on the porch light")]})
    with patch(_STT, side_effect=stt), patch(_LOCAL, return_value=_NO_LOCAL):
        text, transcripts = await runner._enrich_message_with_transcription(_PLACEHOLDER, ["/cache/audio/a.ogg"])
    assert stt.calls == ["/cache/audio/a.ogg"] * 2
    assert transcripts == ["turn on the porch light"]
    assert text == _heard("turn on the porch light", "a")
    assert "could not be transcribed" not in text


@pytest.mark.asyncio
async def test_successful_retry_records_and_echoes_exactly_once():
    runner = _bare_runner()
    runner._should_echo_stt_transcripts = lambda: True
    sent = []

    class _Adapter:
        async def send(self, chat_id, content, metadata=None):
            sent.append(content)

    event = _voice()
    stt = _Script({"/cache/audio/a.ogg": [_NOT_READY, _NOT_READY, _ok("hello")]})
    with patch(_STT, side_effect=stt), patch(_LOCAL, return_value=_NO_LOCAL):
        for _ in range(2):  # interrupt monitor + pending drain both ask for the same event
            text, tx = await runner._transcribe_and_echo_pending_voice(
                event, _Adapter(), event.source, event.text, log_context="t", metadata=None,
            )
    assert stt.calls == ["/cache/audio/a.ogg"] * 3
    assert tx == ["hello"] and text == _heard("hello", "a")
    assert len(sent) == 1 and "hello" in sent[0]


@pytest.mark.asyncio
async def test_exhausted_transient_failure_is_visible_not_a_neutral_marker():
    runner = _bare_runner()
    err = {"success": False, "transcript": "", "error": "Mistral STT API error (HTTP 503): overloaded"}
    stt = _Script({"/cache/audio/a.ogg": [err]})
    with patch(_STT, side_effect=stt), patch(_LOCAL, return_value=_NO_LOCAL):
        text, transcripts = await runner._enrich_message_with_transcription(_PLACEHOLDER, ["/cache/audio/a.ogg"])
    assert len(stt.calls) == 3
    assert transcripts == []
    assert "could not be transcribed" in text
    assert "3 attempts" in text and "Do not guess" in text
    assert _PLACEHOLDER not in text


@pytest.mark.parametrize("error", [
    "Unsupported format: .xyz. Supported: .mp3, .ogg",
    "File too large: 30.0MB (max 25MB)",
    "STT is disabled in config.yaml (stt.enabled: false).",
    "503",  # bare status with no transient wording: not classified, not retried
])
@pytest.mark.asyncio
async def test_invalid_data_is_not_retried(error):
    runner = _bare_runner()
    stt = _Script({"/cache/audio/a.ogg": [{"success": False, "transcript": "", "error": error}]})
    with patch(_STT, side_effect=stt), patch(_LOCAL, return_value=_NO_LOCAL):
        text, transcripts = await runner._enrich_message_with_transcription(_PLACEHOLDER, ["/cache/audio/a.ogg"])
    assert stt.calls == ["/cache/audio/a.ogg"]
    assert transcripts == [] and "could not be transcribed" in text


@pytest.mark.asyncio
async def test_missing_attachment_is_not_retried_and_never_claims_audio_is_available():
    runner = _bare_runner()
    err = {"success": False, "transcript": "", "error": "Audio file not found: /cache/audio/gone.ogg"}
    stt = _Script({"/cache/audio/gone.ogg": [err]})
    with patch(_STT, side_effect=stt), patch(_LOCAL, return_value=err):
        text, transcripts = await runner._enrich_message_with_transcription(_PLACEHOLDER, ["/cache/audio/gone.ogg"])
    assert stt.calls == ["/cache/audio/gone.ogg"]
    assert transcripts == []
    assert "could not be transcribed" in text and "missing" in text and "Do not guess" in text
    assert "available at" not in text


@pytest.mark.asyncio
async def test_failed_download_remote_url_is_never_handed_to_stt_or_called_a_local_file(caplog):
    """An adapter whose attachment download failed leaves the platform URL in media_urls."""
    runner = _bare_runner()
    url = "https://cdn.invalid/attachments/0/0/voice-message.ogg"
    event = _voice((url,), mid="m-dl")
    stt = _Script({url: [_ok("must not be used")]})
    with caplog.at_level("INFO", logger="gateway.run"), patch(_STT, side_effect=stt), \
            patch(_LOCAL, side_effect=stt):
        text, transcripts = await runner._transcribe_pending_audio_event_once(event)
    assert stt.calls == [] and transcripts == []
    assert "could not be downloaded" in text and "could not be transcribed" in text
    assert "available at" not in text and "https:" not in text
    lines = _diag_lines(caplog)
    assert "outcome=failed" in lines[-1] and "retry_class=download_failed" in lines[-1]
    _assert_metadata_only(caplog, "cdn.invalid", "https:")


@pytest.mark.asyncio
async def test_failed_download_with_stt_disabled_is_not_described_as_a_local_file():
    runner = _bare_runner(stt_enabled=False)
    url = "https://cdn.invalid/attachments/0/0/voice-message.ogg"
    text, transcripts = await runner._enrich_message_with_transcription(_PLACEHOLDER, [url])
    assert transcripts == [] and "could not be downloaded" in text and "https:" not in text


@pytest.mark.asyncio
async def test_empty_transcript_is_not_retried():
    runner = _bare_runner()
    stt = _Script({"/cache/audio/a.ogg": [_ok("   ")]})
    with patch(_STT, side_effect=stt), patch(_LOCAL, return_value=_NO_LOCAL):
        text, transcripts = await runner._enrich_message_with_transcription(_PLACEHOLDER, ["/cache/audio/a.ogg"])
    assert stt.calls == ["/cache/audio/a.ogg"]
    assert transcripts == [] and "empty or inaudible" in text


@pytest.mark.asyncio
async def test_disabled_stt_never_calls_the_provider():
    runner = _bare_runner(stt_enabled=False)
    stt = _Script({"/cache/audio/a.ogg": [_NOT_READY]})
    with patch(_STT, side_effect=stt), patch(_LOCAL, return_value=_NO_LOCAL):
        text, transcripts = await runner._enrich_message_with_transcription(_PLACEHOLDER, ["/cache/audio/a.ogg"])
    assert stt.calls == [] and transcripts == []
    assert "The user sent a voice message" in text


@pytest.mark.asyncio
async def test_interrupted_processing_connection_reset_is_retried():
    runner = _bare_runner()
    stt = _Script({"/cache/audio/a.ogg": [ConnectionResetError("peer reset"), _ok("still here")]})
    with patch(_STT, side_effect=stt), patch(_LOCAL, return_value=_NO_LOCAL):
        text, transcripts = await runner._enrich_message_with_transcription(_PLACEHOLDER, ["/cache/audio/a.ogg"])
    assert stt.calls == ["/cache/audio/a.ogg"] * 2
    assert transcripts == ["still here"]


@pytest.mark.asyncio
async def test_other_exception_is_not_retried():
    runner = _bare_runner()
    stt = _Script({"/cache/audio/a.ogg": [ValueError("corrupt header")]})
    with patch(_STT, side_effect=stt), patch(_LOCAL, return_value=_NO_LOCAL):
        text, transcripts = await runner._enrich_message_with_transcription(_PLACEHOLDER, ["/cache/audio/a.ogg"])
    assert stt.calls == ["/cache/audio/a.ogg"]
    assert transcripts == [] and "could not be transcribed" in text


@pytest.mark.asyncio
async def test_cancel_during_retry_wait_propagates_without_more_attempts(monkeypatch):
    monkeypatch.setattr("gateway.run_inbound_transcription._STT_RETRY_DELAYS_S", (30.0, 30.0))
    runner = _bare_runner()
    stt = _Script({"/cache/audio/a.ogg": [_NOT_READY]})
    with patch(_STT, side_effect=stt), patch(_LOCAL, return_value=_NO_LOCAL):
        task = asyncio.ensure_future(
            runner._enrich_message_with_transcription(_PLACEHOLDER, ["/cache/audio/a.ogg"]))
        deadline = time.monotonic() + 5
        while not stt.calls and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert stt.calls == ["/cache/audio/a.ogg"]


@pytest.mark.asyncio
async def test_order_and_dedupe_preserved_across_a_retry():
    runner = _bare_runner()
    stt = _Script({
        "/cache/audio/a.ogg": [_NOT_READY, _ok("first")],
        "/cache/audio/b.ogg": [_ok("second")],
    })
    paths = ["/cache/audio/a.ogg", "/cache/audio/b.ogg", "/cache/audio/a.ogg"]
    with patch(_STT, side_effect=stt), patch(_LOCAL, return_value=_NO_LOCAL):
        text, transcripts = await runner._enrich_message_with_transcription(_PLACEHOLDER, paths)
    assert stt.calls == ["/cache/audio/a.ogg", "/cache/audio/a.ogg", "/cache/audio/b.ogg"]
    assert transcripts == ["first", "second"]
    assert text == _heard("first", "a") + "\n\n" + _heard("second", "b")


@pytest.mark.asyncio
async def test_concurrent_events_retry_independently():
    runner = _bare_runner()
    stt = _Script({
        "/cache/audio/x.ogg": [_NOT_READY, _ok("from x")],
        "/cache/audio/y.ogg": [_NOT_READY, _NOT_READY, _ok("from y")],
    })
    ex, ey = _voice(("/cache/audio/x.ogg",), chat="1", mid="m-x"), _voice(("/cache/audio/y.ogg",), chat="2", mid="m-y")
    with patch(_STT, side_effect=stt), patch(_LOCAL, return_value=_NO_LOCAL):
        (tx, txs), (ty, tys) = await asyncio.gather(
            runner._transcribe_pending_audio_event_once(ex), runner._transcribe_pending_audio_event_once(ey))
    assert (tx, txs) == (_heard("from x", "x"), ["from x"])
    assert (ty, tys) == (_heard("from y", "y"), ["from y"])
    assert stt.calls.count("/cache/audio/x.ogg") == 2 and stt.calls.count("/cache/audio/y.ogg") == 3


def _replay_through_spool(tmp_path, path, mid):
    """Spool a textless voice event (previous life, after download, before STT) and rebuild it the way
    ``GatewayRunner._load_restart_followups`` does."""
    from gateway.fork_ext.restart_followups import event_fields, event_kwargs, spool_followup, take_followups

    parked = _voice((path,), mid=mid)
    fields, bad = event_fields(parked)
    assert bad is None
    home = tmp_path / "home"
    assert spool_followup("agent:main:discord:dm:1", parked.text, parked.source.to_dict(), home=home, event=fields)
    records, stale = take_followups(home)
    assert stale == 0 and len(records) == 1
    record = records[0]
    kwargs = event_kwargs(record["event"])
    kwargs.setdefault("message_type", MessageType.TEXT)
    source = SessionSource.from_dict(record["source"])
    source._restart_followup_session = record.get("session_key")
    replayed = MessageEvent(text=record["text"], source=source, **kwargs)
    assert replayed.message_type == MessageType.VOICE and replayed.media_urls == [path]
    return replayed


def _diag_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("voice_diag:")]


def _assert_metadata_only(caplog, *secrets):
    for r in caplog.records:
        msg = r.getMessage()
        for s in secrets:
            assert s not in msg, f"log line leaks {s!r}: {msg}"


@pytest.mark.asyncio
async def test_diagnostics_correlate_intake_transcription_and_model_input_without_content(caplog):
    runner = _bare_runner()
    runner._should_echo_stt_transcripts = lambda: False
    event = _voice(("/cache/audio/secret-name.ogg",), mid="m-diag")
    stt = _Script({"/cache/audio/secret-name.ogg": [_NOT_READY, _ok("my pin is 4242")]})
    with caplog.at_level("INFO", logger="gateway.run"), patch(_STT, side_effect=stt), \
            patch(_LOCAL, return_value=_NO_LOCAL):
        text = await runner._enrich_inbound_voice(event, event.source, event.text, event.media_urls)
    assert '"my pin is 4242"' in text
    lines = _diag_lines(caplog)
    assert [line.split()[1] for line in lines] == ["stage=intake", "stage=transcribed"]
    corr = {line.split()[2] for line in lines}
    assert len(corr) == 1 and corr.pop().startswith("corr=v-")
    assert "clips=1" in lines[1] and "outcome=transcribed" in lines[1]
    assert "retry_class=transient_recovered" in lines[1] and "attempts=2" in lines[1]
    _assert_metadata_only(caplog, "4242", "secret-name", "/cache/audio", "m-diag")


@pytest.mark.asyncio
async def test_restart_between_download_and_transcription_missing_cache_is_visible(tmp_path, caplog):
    """The process restarted after the clip was downloaded but before STT, and the cached file did not
    survive: the replay must be terminal and visible (no retry, no "audio is available" claim), and the
    diagnostics must say restart_replay=yes, retry_class=missing, with no path in any log line."""
    path = str(tmp_path / "cache" / "gone-clip.ogg")
    replayed = _replay_through_spool(tmp_path, path, "m-gone")
    runner = _bare_runner()
    err = {"success": False, "transcript": "", "error": f"Audio file not found: {path}"}
    stt = _Script({path: [err]})
    with caplog.at_level("INFO", logger="gateway.run"), patch(_STT, side_effect=stt), patch(_LOCAL, return_value=err):
        text, tx = await runner._transcribe_pending_audio_event_once(replayed)
    assert stt.calls == [path] and tx == []
    assert "audio file is missing" in text and "available at" not in text
    lines = _diag_lines(caplog)
    assert all("restart_replay=yes" in line for line in lines) and len(lines) == 2
    assert "outcome=failed" in lines[1] and "retry_class=missing" in lines[1]
    _assert_metadata_only(caplog, "gone-clip", str(tmp_path))


@pytest.mark.asyncio
async def test_restart_replayed_textless_voice_reaches_model_input_after_retry(tmp_path, caplog):
    """Trace: spool (previous life) -> take_followups -> rebuilt MessageEvent (``_load_restart_followups``
    shape) -> ``_prepare_inbound_message_text`` -> the text the model receives."""
    replayed = _replay_through_spool(tmp_path, "/cache/audio/r.ogg", "m-restart")

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.DISCORD: PlatformConfig(enabled=True, token="fake")},
                                  stt_enabled=True)
    runner.adapters = {}
    store = SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())
    store._db = storage_handle(tmp_path)
    runner.session_store = store
    runner._has_setup_skill = lambda: False
    runner._should_echo_stt_transcripts = lambda: False
    entry = store.get_or_create_session(replayed.source)

    stt = _Script({"/cache/audio/r.ogg": [_NOT_READY, _ok("what did I miss")]})
    with caplog.at_level("INFO", logger="gateway.run"), patch(_STT, side_effect=stt), \
            patch(_LOCAL, return_value=_NO_LOCAL):
        model_input = await runner._prepare_inbound_message_text(
            event=replayed, source=replayed.source, history=[],
            session_key=entry.session_key, session_id=entry.session_id,
        )
    assert stt.calls == ["/cache/audio/r.ogg"] * 2
    assert '"what did I miss"' in model_input
    assert _PLACEHOLDER not in model_input and "could not be transcribed" not in model_input
    lines = _diag_lines(caplog)
    assert [line.split()[1] for line in lines] == ["stage=intake", "stage=transcribed", "stage=model_input"]
    assert len({line.split()[2] for line in lines}) == 1
    assert all("restart_replay=yes" in line for line in lines)
    assert "outcome=transcribed" in lines[2]
    _assert_metadata_only(caplog, "what did I miss", "/cache/audio", "m-restart")


# --- Prism round 1 (ab1a225fb96a, b49f8b9ffe33, f7171a16af96): classification and attempt counting ---


@pytest.mark.parametrize("error", [
    "HTTP Error 502: Bad Gateway",          # urllib's wording for a 5xx
    "Model is still loading, retry later",  # server up, model not loaded yet
])
@pytest.mark.asyncio
async def test_urllib_5xx_and_model_still_loading_are_retried(error):
    runner = _bare_runner()
    err = {"success": False, "transcript": "", "error": error}
    stt = _Script({"/cache/audio/a.ogg": [err, _ok("open the garage")]})
    with patch(_STT, side_effect=stt), patch(_LOCAL, return_value=_NO_LOCAL):
        text, transcripts = await runner._enrich_message_with_transcription(_PLACEHOLDER, ["/cache/audio/a.ogg"])
    assert stt.calls == ["/cache/audio/a.ogg"] * 2
    assert transcripts == ["open the garage"] and text == _heard("open the garage", "a")


@pytest.mark.asyncio
async def test_missing_file_whose_name_contains_timeout_is_not_retried_nor_called_available():
    """The path is not error wording: 'Audio file not found: .../timeout.ogg' is a missing file."""
    runner = _bare_runner()
    path = "/cache/audio/timeout.ogg"
    err = {"success": False, "transcript": "", "error": f"Audio file not found: {path}"}
    stt = _Script({path: [err]})
    clips = []
    token = run_inbound._STT_CLIPS.set(clips)
    try:
        with patch(_STT, side_effect=stt), patch(_LOCAL, return_value=err):
            text, transcripts = await runner._enrich_message_with_transcription(_PLACEHOLDER, [path])
    finally:
        run_inbound._STT_CLIPS.reset(token)
    assert stt.calls == [path]
    assert transcripts == [] and "missing" in text and "Do not guess" in text
    assert "available at" not in text and "unavailable" not in text
    assert [c["retry_class"] for c in clips] == ["missing"] and clips[0]["attempts"] == 1


@pytest.mark.asyncio
async def test_503_then_raised_value_error_counts_two_attempts():
    runner = _bare_runner()
    err = {"success": False, "transcript": "", "error": "Mistral STT API error (HTTP 503): overloaded"}
    stt = _Script({"/cache/audio/a.ogg": [err, ValueError("decoder rejected the stream")]})
    clips = []
    token = run_inbound._STT_CLIPS.set(clips)
    try:
        with patch(_STT, side_effect=stt), patch(_LOCAL, return_value=_NO_LOCAL):
            text, transcripts = await runner._enrich_message_with_transcription(_PLACEHOLDER, ["/cache/audio/a.ogg"])
    finally:
        run_inbound._STT_CLIPS.reset(token)
    assert stt.calls == ["/cache/audio/a.ogg"] * 2
    assert transcripts == [] and "could not be transcribed" in text
    assert len(clips) == 1 and clips[0]["attempts"] == 2 and clips[0]["retry_class"] == "error"
