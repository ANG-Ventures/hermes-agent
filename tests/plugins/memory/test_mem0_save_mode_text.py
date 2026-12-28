"""The prompt block and memory_conclude's description name the capture mode that is live (t_60e00b8b)."""

import json
import os

import pytest

from plugins.memory.mem0 import Mem0MemoryProvider, capture_pipeline
from plugins.memory.mem0.capture_drain import CaptureDrainWorker

ON, OFF = "Auto-capture is ON", "Auto-capture is OFF"


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("MEM0_CAPTURE", raising=False)
    monkeypatch.setattr(capture_pipeline, "_DEFAULT_QUEUE_PATH", str(tmp_path / "queue.db"))
    monkeypatch.setattr(CaptureDrainWorker, "start", lambda self: None)
    return tmp_path


def _write(home, mtime, **extra):
    path = home / "mem0.json"
    path.write_text(json.dumps({"host": "http://127.0.0.1:9", "admin_api_key": "k", "user_id": "ace", **extra}))
    os.utime(path, (mtime, mtime))  # the live flag is re-read when the file's mtime moves


def _provider(home, **extra):
    _write(home, 1_000, **extra)
    p = Mem0MemoryProvider()
    p.initialize("s")
    return p


def _texts(p):
    """What the model is told: the prompt block, and memory_conclude's description if it is offered."""
    offered = {s["name"]: s["description"] for s in p.get_tool_schemas()}
    return [p.system_prompt_block()] + [offered[n] for n in ("memory_conclude",) if n in offered]


@pytest.mark.parametrize("extra,said,not_said", [
    ({"capture": "auto"}, ON, OFF),
    ({}, ON, OFF),  # no key: capture runs
    ({"capture": "off"}, OFF, ON),
    ({"capture": "manual"}, OFF, ON),
    # enabled without its required keys: this profile queues no turns, whatever `capture` says
    ({"capture": "auto", "mem0_capture_router": {"enabled": True}}, OFF, ON),
])
def test_each_mode_gives_its_text(home, extra, said, not_said):
    texts = _texts(_provider(home, **extra))
    assert len(texts) == 2
    assert all(said in t and not_said not in t for t in texts)


def test_read_only_gives_its_text_and_no_save_tool(home):
    texts = _texts(_provider(home, capture="auto", read_only=True))
    assert len(texts) == 1 and "read-only" in texts[0]
    assert ON not in texts[0] and "memory_conclude" not in texts[0]


def test_a_flip_of_the_live_flag_changes_the_next_block(home, monkeypatch):
    p = _provider(home, capture="auto")
    assert all(ON in t for t in _texts(p))
    _write(home, 2_000, capture="off")
    assert all(OFF in t for t in _texts(p))
    monkeypatch.setenv("MEM0_CAPTURE", "auto")  # the env var wins over the file, as for a capture
    assert all(ON in t for t in _texts(p))


def test_tool_descriptions_name_the_fleet_store_and_no_product():
    from plugins.memory.mem0 import PROFILE_SCHEMA, SEARCH_SCHEMA, save_text
    from tools.mem0_remember_tool import REMEMBER_SCHEMA
    schemas = [PROFILE_SCHEMA, SEARCH_SCHEMA, REMEMBER_SCHEMA, save_text.conclude_schema(True), save_text.conclude_schema(False),
               save_text._FORGET_SCHEMA, save_text._DELETE_SCHEMA]
    for s in schemas:
        text = json.dumps(s).lower()
        assert "fleet memory store" in text, s["name"]
        assert "mem0" not in text and "hindsight" not in text, s["name"]
    for s in (REMEMBER_SCHEMA, save_text.conclude_schema(True)):
        assert "word for word" in s["description"] and "can be lost" not in s["description"]
