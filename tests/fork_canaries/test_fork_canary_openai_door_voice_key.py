"""Fork canary: agent voice sends the OpenAI door a key of its own (t_9d9a28c2).

Every profile sets ``tts/stt.openai.api_key: ${OPENAI_ELR_KEY}``, the agents' chat key, so the door could not tell voice
from chat. A merge that drops OPENAI_DOOR_KEY_VOICE turns no other test red and puts voice back on the chat key.

Real config.yaml, real OpenAI SDK; a loopback server plays the door and records the key each request carried.
"""

import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hermes_constants import get_hermes_home

CHAT, VOICE = "fake-chat-caller", "fake-voice-caller"


@pytest.fixture
def door():
    """``door.seen`` holds (path, authorization) of every request."""
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.server.seen.append((self.path, self.headers.get("Authorization")))
            body = b"hello" if self.path.endswith("/transcriptions") else b"\x01\x00" * 8
            self.send_response(200)
            self.send_header("Content-Type", "text/plain" if self.path.endswith("/transcriptions") else "audio/pcm")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.seen = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def _configure(monkeypatch, base_url, voice_key):
    section = f"  provider: openai\n  openai:\n    base_url: {base_url}\n    api_key: ${{OPENAI_ELR_KEY}}\n"
    (get_hermes_home() / "config.yaml").write_text(
        f"tts:\n{section}    model: tts-1\nstt:\n{section}    model: whisper-1\n", encoding="utf-8")
    monkeypatch.setenv("OPENAI_ELR_KEY", CHAT)
    if voice_key is None:
        monkeypatch.delenv("OPENAI_DOOR_KEY_VOICE", raising=False)
    else:
        monkeypatch.setenv("OPENAI_DOOR_KEY_VOICE", voice_key)


def _speak(tmp_path):
    from speech.synthesis.openai_compatible import _generate_openai_tts
    from tools.tts_tool import _load_tts_config
    _generate_openai_tts("hi", str(tmp_path / "out.mp3"), _load_tts_config())


def _speak_streaming(_tmp_path):
    from speech.synthesis.streaming import resolve_streaming_provider
    from tools.tts_tool import _load_tts_config
    streamer = resolve_streaming_provider(_load_tts_config())
    assert streamer is not None and b"".join(streamer.stream("hi"))


def _transcribe(tmp_path):
    from speech.transcription.cloud import _transcribe_openai
    clip = tmp_path / "clip.wav"
    clip.write_bytes(b"RIFF")
    assert _transcribe_openai(str(clip), "whisper-1")["transcript"] == "hello"


@pytest.mark.parametrize("use, path", [
    (_speak, "/audio/speech"), (_speak_streaming, "/audio/speech"), (_transcribe, "/audio/transcriptions")],
    ids=["tts", "tts-streaming", "stt"])
@pytest.mark.parametrize("voice_key, sent", [(VOICE, VOICE), (None, CHAT), ("", CHAT)], ids=["set", "unset", "empty"])
def test_voice_sends_the_door_its_own_key(door, monkeypatch, tmp_path, caplog, use, path, voice_key, sent):
    prefix = "/c/voice/v1"
    _configure(monkeypatch, f"http://127.0.0.1:{door.server_port}{prefix}", voice_key)
    with caplog.at_level(logging.DEBUG):
        use(tmp_path)
    assert door.seen == [(prefix + path, f"Bearer {sent}")]
    assert CHAT not in caplog.text and VOICE not in caplog.text


@pytest.mark.parametrize("use", [_speak, _speak_streaming, _transcribe], ids=["tts", "tts-streaming", "stt"])
def test_another_local_speech_server_never_gets_the_voice_key(door, monkeypatch, tmp_path, use):
    _configure(monkeypatch, f"http://127.0.0.1:{door.server_port}/v1", VOICE)
    use(tmp_path)
    assert [auth for _, auth in door.seen] == [f"Bearer {CHAT}"]


@pytest.mark.parametrize("url", [
    "https://api.openai.com/v1", "https://relay.example/c/voice/v1", "http://192.168.1.20:18829/c/voice/v1",
    "http://127.0.0.1:18829/c/voicemail/v1", "http://127.0.0.1:18829/c/dedup/v1", "http://[bad/c/voice/v1", "", None])
def test_only_the_door_on_this_machine_is_the_door(monkeypatch, url):
    from tools.tool_backend_helpers import openai_door_voice_key
    monkeypatch.setenv("OPENAI_DOOR_KEY_VOICE", VOICE)
    assert openai_door_voice_key(url) == ""
