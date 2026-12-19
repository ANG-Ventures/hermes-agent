"""A renamed chat refreshes the reused session's display name (t_4bfa433a)."""
from dataclasses import replace
import json
import logging

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionSource, SessionStore


def _store(tmp_path):
    store = SessionStore(sessions_dir=tmp_path, config=GatewayConfig())
    store._db = None
    source = SessionSource(platform=Platform.DISCORD, chat_id="123", chat_type="group",
                           user_id="456", chat_name="Daemonarchy / #gtmetrix")
    return store, source, store.get_or_create_session(source)


def _mirror_name(tmp_path, key):
    return json.loads((tmp_path / "sessions.json").read_text())[key]["display_name"]


def test_renamed_chat_updates_on_next_message(tmp_path, caplog):
    store, source, entry = _store(tmp_path)
    renamed = replace(source, chat_name="Daemonarchy / #bookkeeping")
    with caplog.at_level(logging.INFO, logger="gateway.session"):
        routed = store.get_or_create_session(renamed)
    assert routed.session_id == entry.session_id
    assert routed.display_name == "Daemonarchy / #bookkeeping"
    assert routed.origin.chat_name == "Daemonarchy / #bookkeeping"
    assert _mirror_name(tmp_path, routed.session_key) == "Daemonarchy / #bookkeeping"
    assert any("session display name refreshed: Daemonarchy / #gtmetrix -> "
               "Daemonarchy / #bookkeeping" in r.getMessage() for r in caplog.records)


def test_empty_chat_name_never_clears(tmp_path):
    store, source, entry = _store(tmp_path)
    for name in (None, ""):
        routed = store.get_or_create_session(replace(source, chat_name=name))
        assert routed.display_name == "Daemonarchy / #gtmetrix"
        assert routed.origin.chat_name == "Daemonarchy / #gtmetrix"
    assert _mirror_name(tmp_path, entry.session_key) == "Daemonarchy / #gtmetrix"


def test_unchanged_name_writes_nothing_extra(tmp_path, monkeypatch, caplog):
    store, source, entry = _store(tmp_path)
    decisions = []
    real = store._apply_route_checks
    monkeypatch.setattr(store, "_apply_route_checks",
                        lambda *a, **k: decisions.append(real(*a, **k)) or decisions[-1])
    with caplog.at_level(logging.INFO, logger="gateway.session"):
        store.get_or_create_session(source)
    # healthy path stays on the single-row fast save; no rename rewrite
    assert [(d.needs_save, d.metadata_only_save) for d in decisions] == [(True, True)]
    assert not any("display name refreshed" in r.getMessage() for r in caplog.records)


def test_rename_takes_full_rewrite(tmp_path, monkeypatch):
    store, source, entry = _store(tmp_path)
    decisions = []
    real = store._apply_route_checks
    monkeypatch.setattr(store, "_apply_route_checks",
                        lambda *a, **k: decisions.append(real(*a, **k)) or decisions[-1])
    store.get_or_create_session(replace(source, chat_name="Daemonarchy / #bookkeeping"))
    assert [(d.needs_save, d.metadata_only_save) for d in decisions] == [(True, False)]


def test_internal_event_does_not_roll_back_a_rename(tmp_path):
    store, source, entry = _store(tmp_path)
    store.get_or_create_session(replace(source, chat_name="Daemonarchy / #bookkeeping"))
    routed = store.get_or_create_session(source, touch_activity=False)  # stale replayed name
    assert routed.display_name == "Daemonarchy / #bookkeeping"
