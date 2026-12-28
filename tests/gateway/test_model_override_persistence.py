"""P3b — model override persistence across restart (secret-safe, config-backed-only).

The chat pin store keeps ONLY {model, provider, api_mode} — never the api_key/base_url
(each turn resolves them from provider config). All clear-sites route through the single
_set_session_model_override door.
"""

import re
import pathlib
import pytest
from unittest.mock import patch

import gateway.run as gateway_run
from gateway.session import SessionEntry, SessionStore
from datetime import datetime, timezone


def _entry(session_key="agent:main:discord:c1:c1", session_id="s1"):
    now = datetime.now(timezone.utc)
    return SessionEntry(session_key=session_key, session_id=session_id, created_at=now, updated_at=now)


def _make_store(tmp_path):
    store = object.__new__(SessionStore)
    store._entries = {}
    store.sessions_dir = tmp_path
    store._lock = __import__("threading").RLock()
    return store


def _runner(store):
    runner = object.__new__(gateway_run.GatewayRunner)
    runner._session_model_overrides = {}
    runner._session_reasoning_overrides = {}
    runner.session_store = store
    return runner


REPO = pathlib.Path(__file__).resolve().parents[2]


KEY = "agent:main:discord:c1:c1"


def _pin(tmp_path):
    from gateway.chat_model_pins import ChatModelPins
    return ChatModelPins(tmp_path).get("main", "discord", "c1")


class TestPersistedModelOverrideHasNoSecret:
    def test_no_api_key_or_base_url_on_disk(self, tmp_path):
        store = _make_store(tmp_path)
        store._entries[KEY] = _entry(KEY)
        _runner(store)._set_session_model_override(KEY, {
            "model": "claude-fable-5", "provider": "claude-app",
            "api_key": "sk-SECRET-must-not-persist",
            "base_url": "https://user:tok@endpoint",
            "api_mode": "anthropic_messages",
        })
        assert _pin(tmp_path) == (True, {
            "model": "claude-fable-5", "provider": "claude-app", "api_mode": "anthropic_messages"})
        for path in filter(pathlib.Path.is_file, tmp_path.rglob("*")):
            assert b"must-not-persist" not in path.read_bytes(), path.name
            assert b"user:tok@endpoint" not in path.read_bytes(), path.name


class TestClear:
    def test_clear_leaves_a_tombstone_an_old_copy_cannot_undo(self, tmp_path):
        store = _make_store(tmp_path)
        store._entries[KEY] = entry = _entry(KEY)
        store._loaded = True
        store.set_model_override(KEY, {"model": "gpt-5.5", "provider": "openai-codex"})
        store.set_model_override(KEY, None)
        entry.model_override_identity = {"model": "gpt-5.5", "provider": "openai-codex"}
        store._seed_chat_model_pins(store._entries)
        assert _pin(tmp_path) == (True, None)
        assert store.lookup_persisted_route_identity(KEY).state == "absent"

    def test_a_failed_clear_raises_and_keeps_the_pin_and_memory(self, tmp_path):
        store = _make_store(tmp_path)
        store._entries[KEY] = _entry(KEY)
        store._loaded = True
        identity = {"model": "gpt-5.5", "provider": "openai-codex"}
        store.set_model_override(KEY, identity)
        runner = _runner(store)
        runner._session_model_overrides[KEY] = dict(identity)
        with patch("gateway.chat_model_pins.ChatModelPins.set", side_effect=OSError("write failed")), \
                pytest.raises(OSError, match="write failed"):
            runner._set_session_model_override(KEY, None, require_persistence=True)
        assert _pin(tmp_path) == (True, identity)
        assert runner._session_model_overrides[KEY] == identity


class TestSingleDoorGrep:
    def test_all_model_clear_sites_route_through_single_door(self):
        # Grep gate (RC-2): no bare _session_model_overrides.pop( outside the single
        # door (_set_session_model_override) and the deliberately-excluded MoA
        # transient restore (annotated NOTE(P3b/RC-2)).
        offenders = []
        for rel in ("gateway/run.py", "gateway/slash_commands.py"):
            text = (REPO / rel).read_text().splitlines()
            for i, line in enumerate(text):
                if "_session_model_overrides.pop(" in line:
                    # allow: the pop INSIDE _set_session_model_override (the door
                    # itself), and the MoA transient restore (annotated NOTE).
                    # Find the nearest enclosing def above this line.
                    enclosing_def = ""
                    for j in range(i, max(0, i - 60), -1):
                        m = re.match(r"    (?:async )?def (\w+)", text[j])
                        if m:
                            enclosing_def = m.group(1)
                            break
                    ctx = "\n".join(text[max(0, i - 8):i + 1])
                    if enclosing_def == "_set_session_model_override" or "NOTE(P3b/RC-2)" in ctx:
                        continue
                    offenders.append(f"{rel}:{i+1}: {line.strip()}")
        assert not offenders, "bare model-override pop outside the single door:\n" + "\n".join(offenders)

    def test_model_command_has_no_inline_credential_flag(self):
        # C7/INV-PROV: parse_model_flags accepts no --api-key/--base-url. If a future
        # edit adds one, this fails loudly (persistence provenance must be revisited).
        # Check the executable body only (strip the docstring, which mentions the flag
        # names in prose explaining WHY they're forbidden).
        src = (REPO / "hermes_cli" / "model_switch.py").read_text()
        m = re.search(r"def parse_model_flags\(.*?\n(?:.*?\n)*?    return ", src)
        body = m.group(0) if m else ""
        # Drop the triple-quoted docstring.
        body_no_doc = re.sub(r'"""(?:.|\n)*?"""', "", body)
        low = body_no_doc.lower()
        assert "api-key" not in low and "api_key" not in low, body_no_doc
        assert "base-url" not in low and "base_url" not in low, body_no_doc
