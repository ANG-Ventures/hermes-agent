"""``delegation.boomerang.wake_child`` in DEFAULT_CONFIG (t_091dcfb1): the seeded values are the ones the readers use for
an absent key, so listing the block changes nothing but what ``hermes config`` knows. Every value is read through its
production reader and the real config loader."""
from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from gateway import kanban_wake_child_route as wcr
from gateway import (
    kanban_boomerang_wake, kanban_wake_facts, kanban_wake_pool, kanban_wake_queue, kanban_wake_wide,
)
from terminal_backends import delegated_child_qos
from hermes_cli import config as config_module
from hermes_cli.config import DEFAULT_CONFIG, set_config_value

HOME_SID = "20270101_000000_abcdef01"
#: One value per key that differs from its default.
SET = {
    "model": "set-model", "provider": "set-lane", "fallback": ["set-lane/set-model"], "sessions": {HOME_SID: "set-model"},
    "effort": "low", "effort_sessions": {HOME_SID: "low"}, "max_concurrent": 3, "brief_facts": True,
    "brief_diff_lines": 7, "lean": True, "normal_priority": True, "placement": {"main_train": "pool"}, "pool_profile": "helper",
    "wide_actions": {HOME_SID: True},
}


@pytest.fixture
def effective(tmp_path, monkeypatch):
    """``effective(section, seeded=)``: what each reader makes of config.yaml holding ``section`` as the
    ``delegation.boomerang`` value, with the seeded defaults or as if DEFAULT_CONFIG did not have them."""
    monkeypatch.setattr("hermes_cli.model_registry.slot_view", dict)
    monkeypatch.setattr("hermes_cli.model_registry.resolve", lambda lane, model, **_k: SimpleNamespace(
        ok=True, verified=True, provider=lane, model=model, reason="ok"))
    monkeypatch.setattr(wcr, "read_provider_routing", lambda: None)
    monkeypatch.setattr(delegated_child_qos, "_in_card_event_helper", lambda: True)
    unseeded = copy.deepcopy(DEFAULT_CONFIG)
    unseeded["delegation"].pop("boomerang", None)
    homes = iter(range(100))

    def read(section, *, seeded):
        home = tmp_path / f"home-{next(homes)}"   # a home of its own: the loader caches per path
        home.mkdir()
        (home / "config.yaml").write_text(json.dumps({"delegation": {"boomerang": section}}), encoding="utf-8")
        with monkeypatch.context() as patch:
            patch.setenv("HERMES_HOME", str(home))
            if not seeded:
                patch.setattr(config_module, "DEFAULT_CONFIG", unseeded)
            return {
                "model, sessions": wcr.requested(None, HOME_SID),
                "effort, effort_sessions": wcr.requested_effort(None, HOME_SID),
                "provider": wcr.resolve_route("some-model", "chat-lane")["provider"],
                "fallback": wcr.fallback_chain("chat-lane"),
                "max_concurrent": kanban_wake_queue.read_cap(),
                "brief_facts, brief_diff_lines": kanban_wake_facts._settings(),
                "lean": kanban_boomerang_wake._lean_on(),
                "normal_priority": delegated_child_qos._helper_at_normal_priority(),
                "placement, pool_profile": kanban_wake_pool._settings(),
                "wide_actions": kanban_wake_wide.on({"home_chat_sid": HOME_SID}),
            }
    return read


@pytest.mark.parametrize("section", [
    None, {}, {"wake_child": None}, {"ask_session": False}, {"wake_child": {"brief_facts": True}},
    *({"wake_child": {key: None}} for key in SET), *({"wake_child": {key: value}} for key, value in SET.items())], ids=str)
def test_the_seeded_block_changes_no_effective_value(effective, section):
    assert effective(section, seeded=True) == effective(section, seeded=False)


@pytest.mark.parametrize("key", SET)
def test_a_set_value_reaches_its_reader_over_the_default(effective, key):
    base = {"brief_facts": True} if key == "brief_diff_lines" else {}   # read only with brief_facts on
    default, own = (effective({"wake_child": section}, seeded=True) for section in (base, {**base, key: SET[key]}))
    assert [name for name in own if own[name] != default[name]] == [name for name in own if key in name.split(", ")]


@pytest.mark.parametrize("key", [*SET, f"sessions.{HOME_SID}", f"effort_sessions.{HOME_SID}", "placement.main_train"])
def test_config_set_knows_every_key_without_force(tmp_path, monkeypatch, capsys, key):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    value = SET.get(key, "inherit")
    set_config_value(f"delegation.boomerang.wake_child.{key}", value if isinstance(value, str) else json.dumps(value))
    out = capsys.readouterr()
    assert "✓ Set" in out.out and "not a recognized" not in out.out + out.err


def test_config_set_model_inherit_is_the_chats_own_model(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    set_config_value("delegation.boomerang.wake_child.model", "inherit")
    assert "not a recognized" not in capsys.readouterr().out
    value, source = wcr.requested(None, HOME_SID)
    assert (value, source) == ("inherit", "global") and wcr.resolve_route(value, "chat-lane", source=source) is None
