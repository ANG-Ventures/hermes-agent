"""``records.<name>``: off | shadow | on, read from the board owner's config.yaml (ontology D1, slice A1)."""
from __future__ import annotations

import pytest

from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import kanban_db as kb
from hermes_cli import record_switch


@pytest.fixture
def home(tmp_path, monkeypatch):
    return rec.isolate(tmp_path, monkeypatch)


def test_every_switch_ships_off_and_only_the_three_words_are_modes(home):
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    assert set(DEFAULT_CONFIG["records"].values()) == {"off"}
    assert set(record_switch.modes().values()) == {"off"}
    for written, mode in (("'on'", "on"), ('"shadow"', "shadow"), ("shadow", "shadow"), ("off", "off"), ("yes", "off"),
                          ("true", "off"), ("on", "off"), ("read", "off"), ("1", "off"), ("[on]", "off")):
        (home / "config.yaml").write_text(f"# {written}\nrecords: {{waits: {written}}}\n", encoding="utf-8")
        assert record_switch.mode("waits") == mode, written
    (home / "config.yaml").write_text("records: [", encoding="utf-8")
    assert record_switch.mode("waits") == "off"
    with pytest.raises(KeyError):
        record_switch.mode("no-such-record")


def test_a_switch_follows_the_board_owner_not_the_active_profile(home, monkeypatch):
    profile = home / "profiles" / "worker"
    profile.mkdir(parents=True)
    rec.switch(home, prs="shadow")
    rec.switch(profile, prs="on")
    monkeypatch.setenv("HERMES_HOME", str(profile))
    assert kb.kanban_home() == home and record_switch.mode("prs") == "shadow"


def test_a_failed_read_is_off_once_and_not_remembered(home, monkeypatch, caplog):
    """The file did not change, so a cached failure would keep the writer off until it does."""
    rec.switch(home, prs="shadow")
    real = kb._board_home_config_raw

    def fail(path):
        raise OSError("transient")
    monkeypatch.setattr(kb, "_board_home_config_raw", fail)
    assert [record_switch.mode("prs") for _ in range(3)] == ["off"] * 3
    assert len([r for r in caplog.records if "unreadable" in r.message]) == 1
    monkeypatch.setattr(kb, "_board_home_config_raw", real)
    assert record_switch.mode("prs") == "shadow"


def test_the_turn_switch_is_each_profiles_own(home):
    profile = home / "profiles" / "worker"
    profile.mkdir(parents=True)
    rec.switch(profile, turn_facts="shadow")
    assert record_switch.mode("turn_facts", profile) == "shadow"
    assert record_switch.mode("turn_facts", home) == "off"
    for wrong in (("turn_facts",), ("prs", profile)):
        with pytest.raises(KeyError):
            record_switch.mode(*wrong)
