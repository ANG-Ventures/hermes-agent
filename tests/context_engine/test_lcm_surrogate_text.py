"""Text with a lone surrogate is stored instead of failing the turn's whole save (t_18e89bb6)."""

import pytest

from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.message_content import scrub_surrogates

_LONE = "\ud83d"  # half an emoji: tool output decoded with surrogateescape, a provider's split delta
_BATCH = [
    {"role": "user", "content": f"before {_LONE} after"},
    {"role": "user", "content": [{"type": "text", "text": f"part {_LONE}"}]},
    {"role": "assistant", "content": f"calling {_LONE}", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "t", "arguments": f'{{"a": "{_LONE}"}}'}}]},
    {"role": "tool", "tool_call_id": f"c1{_LONE}", "tool_name": f"t{_LONE}", "content": f"{_LONE} " * 9000},
]


def _engine(tmp_path, **config):
    engine = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db"), **config), hermes_home=str(tmp_path))
    engine.on_session_start("s", platform="cli", context_length=100_000)
    return engine


@pytest.mark.parametrize("externalize", [False, True])
def test_a_batch_with_lone_surrogates_is_saved_once(tmp_path, monkeypatch, externalize):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    engine = _engine(tmp_path, large_output_externalization_enabled=externalize)
    engine._ingest_messages(_BATCH)
    rows = engine._store.get_range("s")
    assert [r["role"] for r in rows] == ["user", "user", "assistant", "tool"]
    assert rows[0]["content"] == "before \ufffd after"
    assert engine._store.search("before", session_id="s")
    engine.shutdown()

    # The same transcript replayed after a restart matches the stored rows.
    again = _engine(tmp_path, large_output_externalization_enabled=externalize)
    again._ingest_messages([*_BATCH, {"role": "user", "content": "next"}])
    assert [r["content"] for r in again._store.get_range("s")][4:] == ["next"]
    again.shutdown()


def test_a_surrogate_in_a_key_is_scrubbed_whatever_its_value(tmp_path, monkeypatch):
    """Prism 089b2a3c790b: a None value under such a key looked unchanged, so the batch failed as before."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert scrub_surrogates({_LONE: None}) == {"\ufffd": None}
    engine = _engine(tmp_path)
    engine._ingest_messages([{"role": "user", "content": [{"type": "text", "text": "kept", _LONE: None}]}])
    assert "kept" in engine._store.get_range("s")[0]["content"]
    engine.shutdown()


def test_keys_that_scrub_to_the_same_name_keep_every_value(tmp_path, monkeypatch):
    """Prism 089b2a3c790b: two such keys became one, and one value was lost without a word."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    part = {"type": "text", "text": "kept", _LONE: "first", "\ufffd": "own name", "\ude00": "second"}
    clean = scrub_surrogates(part)
    assert clean == {"type": "text", "text": "kept", "\ufffd#2": "first", "\ufffd": "own name", "\ufffd#3": "second"}
    assert scrub_surrogates(clean) is clean

    batch = [{"role": "user", "content": [part]}, {"role": "assistant", "content": "yes"}]
    engine = _engine(tmp_path)
    engine._ingest_messages(batch)
    stored = engine._store.get_range("s")[0]["content"]
    assert all(value in stored for value in ("first", "own name", "second"))
    engine.shutdown()

    again = _engine(tmp_path)
    again._ingest_messages([*batch, {"role": "user", "content": "next"}])
    assert [r["content"] for r in again._store.get_range("s")][2:] == ["next"]
    again.shutdown()
