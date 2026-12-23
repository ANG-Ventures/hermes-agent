"""Inbound voice STT retry, proven through the REAL provider SDK envelopes (no network).

Case: the configured STT provider is Mistral. Its failure envelope is redacted to the exception
type ("Mistral Voxtral transcription failed: ConnectError" / "...: SDKError"), so the gateway's wording
matcher could not see a refused connection or an HTTP 503 and gave up after one attempt.

Contract:
  * the provider envelope carries a safe retry class, ``transient`` (bool), computed from the
    actual exception: httpx transport failures and HTTP 408/425/429/5xx are transient; 4xx auth or
    bad-request errors are not; the error text stays redacted (type name + HTTP status int only);
  * the gateway retries on ``transient`` True and does not retry on ``transient`` False, whatever
    the error wording says.

The mistralai SDK runs for real against an ``httpx.MockTransport``: the ConnectError, the 503 and
the 401 are the SDK's own exceptions. Audio bytes, keys and transcripts are synthetic.
"""

import logging
from unittest.mock import patch

import pytest

httpx = pytest.importorskip("httpx")
mistral_client = pytest.importorskip("mistralai.client")

import gateway.run_inbound as run_inbound  # noqa: E402
from gateway.config import GatewayConfig  # noqa: E402
from gateway.run import GatewayRunner  # noqa: E402

_BODY_SECRET = "body-canary-7f3a"  # appears only in the provider's raw HTTP body
_NO_LOCAL = {"success": False, "transcript": "", "error": "No installed local STT backend is available."}
_PLACEHOLDER = "(The user sent a message with no text content)"
_CONNECT = "connect"


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr("gateway.run_inbound_transcription._STT_RETRY_DELAYS_S", (0.0, 0.0))


@pytest.fixture
def clip(tmp_path):
    path = tmp_path / "voice.ogg"
    path.write_bytes(b"synthetic audio bytes")
    return str(path)


@pytest.fixture
def mistral(monkeypatch):
    """Configure STT provider=mistral and route the real SDK through a scripted MockTransport.
    ``script`` items: ``_CONNECT`` (raise httpx.ConnectError), an int status, or a transcript str."""
    import speech.transcription.cloud as cloud
    import speech.transcription.transcriber as tt

    state = {"script": [], "requests": 0}

    def handler(request):
        state["requests"] += 1
        seq = state["script"]
        item = seq.pop(0) if len(seq) > 1 else seq[0]
        if item == _CONNECT:
            raise httpx.ConnectError("All connection attempts failed", request=request)
        if isinstance(item, int):
            return httpx.Response(item, json={"detail": _BODY_SECRET}, request=request)
        return httpx.Response(200, request=request, json={
            "model": "voxtral-mini-latest", "text": item, "language": None, "usage": {}})

    real = mistral_client.Mistral

    class _MockedMistral(real):
        def __init__(self, *a, **k):
            k["client"] = httpx.Client(transport=httpx.MockTransport(handler))
            super().__init__(*a, **k)

    monkeypatch.setattr(mistral_client, "Mistral", _MockedMistral)
    monkeypatch.setattr(tt, "_load_stt_config", lambda: {"provider": "mistral"})
    monkeypatch.setattr(tt, "_resolve_provider_key", lambda env, pid: "synthetic-key")
    monkeypatch.setattr(tt, "_trim_silence_for_cloud_stt", lambda *a, **k: None)
    monkeypatch.setattr(cloud, "_lazy_ensure_quietly", lambda *a, **k: None)
    return state


def _runner():
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(stt_enabled=True)
    runner._has_setup_skill = lambda: False
    return runner


async def _enrich(clip):
    clips = []
    token = run_inbound._STT_CLIPS.set(clips)
    try:
        with patch("speech.transcription.transcriber.transcribe_audio_local_fallback", return_value=_NO_LOCAL):
            text, transcripts = await _runner()._enrich_message_with_transcription(_PLACEHOLDER, [clip])
    finally:
        run_inbound._STT_CLIPS.reset(token)
    return text, transcripts, clips


# ---- provider envelope ------------------------------------------------------------------------

@pytest.mark.parametrize("item, transient, error", [
    (_CONNECT, True, "Mistral Voxtral transcription failed: ConnectError"),
    (503, True, "Mistral Voxtral transcription failed: SDKError (HTTP 503)"),
    (429, True, "Mistral Voxtral transcription failed: SDKError (HTTP 429)"),
    (401, False, "Mistral Voxtral transcription failed: SDKError (HTTP 401)"),
    (400, False, "Mistral Voxtral transcription failed: SDKError (HTTP 400)"),
])
def test_mistral_envelope_carries_safe_retry_class_and_stays_redacted(mistral, clip, item, transient, error, caplog):
    from speech.transcription.transcriber import transcribe_audio
    mistral["script"] = [item]
    result = transcribe_audio(clip, None, "gateway")
    assert mistral["requests"] == 1
    assert result == {"success": False, "transcript": "", "error": error, "transient": transient}
    assert error in caplog.text
    assert _BODY_SECRET not in caplog.text and "connection attempts" not in caplog.text
    assert clip not in caplog.text
    assert not any(record.exc_info for record in caplog.records)


def test_mistral_success_envelope_has_no_retry_class(mistral, clip):
    from speech.transcription.transcriber import transcribe_audio
    mistral["script"] = ["open the garage"]
    result = transcribe_audio(clip, None, "gateway")
    assert result == {"success": True, "transcript": "open the garage", "provider": "mistral"}


# ---- provider -> gateway ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_gateway_retries_real_connect_error_and_503_then_delivers_one_transcript(mistral, clip, caplog):
    mistral["script"] = [_CONNECT, 503, "turn on the porch light"]
    caplog.set_level(logging.INFO)
    text, transcripts, clips = await _enrich(clip)
    assert mistral["requests"] == 3
    assert transcripts == ["turn on the porch light"]
    assert text == f'"turn on the porch light"\n[User sent audio: {clip}]'
    assert [(c["retry_class"], c["attempts"]) for c in clips] == [("transient_recovered", 3)]
    gateway_log = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("gateway"))
    assert _BODY_SECRET not in gateway_log and clip not in gateway_log


@pytest.mark.asyncio
async def test_gateway_exhausts_real_connect_errors_into_visible_unavailable_note(mistral, clip):
    mistral["script"] = [_CONNECT]
    text, transcripts, clips = await _enrich(clip)
    assert mistral["requests"] == 3
    assert transcripts == []
    assert "speech-to-text service was unavailable after 3 attempts" in text and "Do not guess" in text
    assert [(c["retry_class"], c["attempts"]) for c in clips] == [("transient_exhausted", 3)]


@pytest.mark.asyncio
async def test_gateway_does_not_retry_real_permanent_401(mistral, clip):
    mistral["script"] = [401, "never reached"]
    text, transcripts, clips = await _enrich(clip)
    assert mistral["requests"] == 1
    assert transcripts == []
    assert "could not be transcribed automatically" in text and _BODY_SECRET not in text
    assert [(c["retry_class"], c["attempts"]) for c in clips] == [("invalid", 1)]


@pytest.mark.asyncio
async def test_explicit_non_transient_flag_wins_over_transient_wording(clip):
    """A provider that says ``transient: False`` is not retried even if its text reads 'timeout'."""
    err = {"success": False, "transcript": "", "error": "bad request: timeout parameter invalid", "transient": False}
    calls = []

    def stt(path, *a, **k):
        calls.append(path)
        return err

    with patch("speech.transcription.transcriber.transcribe_audio", side_effect=stt):
        text, transcripts, clips = await _enrich(clip)
    assert len(calls) == 1
    assert [(c["retry_class"], c["attempts"]) for c in clips] == [("invalid", 1)]
