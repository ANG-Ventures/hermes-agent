"""``records.<name>``: off | shadow | on, read from the board owner's config.yaml (ontology D1, slice A1)."""
from __future__ import annotations

import os
import threading

import pytest

from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import kanban_db as kb
from hermes_cli import record_switch


@pytest.fixture(autouse=True)
def _record_switches_look_every_time():
    """This file tests the shipped ``RECHECK_S`` (tests/_fixtures/record_switch.py sets 0 for the others)."""


@pytest.fixture
def home(tmp_path, monkeypatch):
    return rec.isolate(tmp_path, monkeypatch)


def _here():
    """The log writer's thread may still be redacting an earlier test's warnings: it reads the environment and stats the
    config too."""
    return threading.current_thread() is threading.main_thread()


def test_every_switch_ships_off_and_only_the_three_words_are_modes(home):
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    ships = {name: "on" if name in (*record_switch.RETIRED, "mandatory_writes") else "off"   # mandatory_writes: a break-glass
             for name in DEFAULT_CONFIG["records"]}
    assert DEFAULT_CONFIG["records"] == ships
    assert record_switch.modes() == {name: ships[name] for name in record_switch.NAMES}
    for written, mode in (("'on'", "on"), ('"shadow"', "shadow"), ("shadow", "shadow"), ("off", "off"), ("yes", "off"),
                          ("true", "off"), ("on", "off"), ("read", "off"), ("1", "off"), ("[on]", "off")):
        (home / "config.yaml").write_text(f"# {written}\nrecords: {{holds: {written}}}\n", encoding="utf-8")
        assert record_switch.mode("holds", fresh=True) == mode, written
    (home / "config.yaml").write_text("records: [", encoding="utf-8")
    assert record_switch.mode("holds", fresh=True) == "off"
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


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(record_switch.time, "monotonic", lambda: now[0])
    return now


def _uncached(name, home):
    """The switch as it was read before the process cache: resolve, stat and parse on every call."""
    path = home / "config.yaml"
    try:
        os.stat(path)
        return record_switch._parse(kb._board_home_config_raw(path).get("records"))[name]
    except Exception:
        return "on" if name in record_switch.RETIRED else "off"


CONFIGS = {
    "missing": None, "empty": "", "no section": "model: x\n", "not a mapping": "records: [on]\n", "broken": "records: [",
    "not text": b"\xff\xfe\x00records", **{f"all {m}": m for m in record_switch.MODES},
}


@pytest.mark.parametrize("state", [*CONFIGS, "a directory", "no permission"])
def test_every_switch_reads_as_it_did_without_the_cache(home, state):
    path, text = home / "config.yaml", CONFIGS.get(state)
    if state == "a directory":
        path.mkdir()
    elif state == "no permission":
        rec.switch(home, **dict.fromkeys(record_switch.NAMES, "on"))
        path.chmod(0)
    elif text in record_switch.MODES:
        rec.switch(home, **dict.fromkeys(record_switch.NAMES, text))
    elif text is not None:
        path.write_bytes(text if isinstance(text, bytes) else text.encode())
    want = {name: _uncached(name, home) for name in record_switch.NAMES}
    if text in record_switch.MODES:
        assert want == {name: "on" if name in record_switch.RETIRED else text for name in record_switch.NAMES}
    for _ in range(2):   # cold, then warm
        assert {name: record_switch.mode(name) for name in record_switch.NAMES} == want
        assert {name: record_switch.mode(name, home=home) for name in record_switch.NAMES} == want
        assert record_switch.modes() == want


@pytest.mark.parametrize("written", [True, False])
def test_ten_thousand_reads_cost_one_stat_and_one_home_resolution(home, monkeypatch, clock, written):
    if written:
        rec.switch(home, prs="off")
    path, stats, homes = str(home / "config.yaml"), [], []
    stat, kanban_home = os.stat, kb.kanban_home
    monkeypatch.setattr(os, "stat", lambda p, *a, **kw: (str(p) == path and _here() and stats.append(p), stat(p, *a, **kw))[1])
    monkeypatch.setattr(kb, "kanban_home", lambda: (homes.append(1), kanban_home())[1])
    assert {record_switch.mode("prs") for _ in range(10_000)} == {"off"}
    # The first read of a file that is there stats it three times: here, and around the parse.
    assert len(homes) == 1 and len(stats) <= 3
    clock[0] += record_switch.RECHECK_S
    before = len(stats)
    assert {record_switch.mode("prs") for _ in range(100)} == {"off"}
    assert len(homes) == 1 and len(stats) == before + 1


def test_a_changed_config_is_seen_within_the_bound_and_at_once_when_asked_fresh(home, clock):
    assert record_switch.RECHECK_S < 1
    assert record_switch.mode("prs") == "off"   # no file yet
    rec.switch(home, prs="shadow")
    assert record_switch.mode("prs") == "off"
    clock[0] += record_switch.RECHECK_S
    assert record_switch.mode("prs") == "shadow"
    rec.switch(home, prs="on")
    assert record_switch.mode("prs") == "shadow"
    assert record_switch.mode("prs", fresh=True) == "on" == record_switch.mode("prs")
    (home / "config.yaml").unlink()
    clock[0] += record_switch.RECHECK_S
    assert record_switch.mode("prs") == "off"


def test_two_homes_in_one_process_do_not_share_an_answer(home, tmp_path, monkeypatch, clock):
    other = tmp_path / "other"
    other.mkdir()
    rec.switch(home, prs="shadow", turn_facts="on")
    rec.switch(other, prs="on", turn_facts="shadow")
    for _ in range(2):
        assert [record_switch.mode("prs", home=h) for h in (home, other)] == ["shadow", "on"]
        assert [record_switch.profile_mode("turn_facts", h) for h in (home, other)] == ["on", "shadow"]
        for h, mode in ((home, "shadow"), (other, "on")):
            monkeypatch.setenv("HERMES_HOME", str(h))
            assert record_switch.mode("prs") == mode
        monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)   # kanban-sandbox: off — it ignores the next one; both homes are in tmp_path
        monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
        assert record_switch.mode("prs") == "shadow"
        monkeypatch.delenv("HERMES_KANBAN_HOME")


def test_a_home_spelled_with_another_variable_follows_that_variable(home, tmp_path, monkeypatch, clock):
    other = tmp_path / "other"
    other.mkdir()
    rec.switch(home, prs="shadow")
    rec.switch(other, prs="on")
    monkeypatch.setenv("HERMES_HOME", "$SOME_ROOT")
    for h, mode in ((home, "shadow"), (other, "on")):
        monkeypatch.setenv("SOME_ROOT", str(h))
        assert record_switch.mode("prs") == mode


@pytest.mark.parametrize("env", [{}, {"HERMES_KANBAN_HOME": "x"}, {"HERMES_KANBAN_SANDBOX": "1"}])
def test_the_remembered_home_depends_on_every_variable_kanban_home_reads(home, tmp_path, monkeypatch, env):
    """A variable ``kanban_home()`` starts to read must join ``_HOME_ENV``, or a change of it is not followed."""
    record_switch.mode("prs")
    known = record_switch._BOARD_CONFIG[0]
    for name in ("PYTEST_CURRENT_TEST", "HERMES_TEST_ISOLATION", "HERMES_KANBAN_DRILL"):
        monkeypatch.delenv(name, raising=False)   # so that each one is asked for
    for name in env:
        monkeypatch.setenv(name, str(tmp_path) if env[name] == "x" else env[name])
    kb.kanban_home()   # what its first call imports reads the environment too
    encode, read = os.environ.encodekey, set()
    monkeypatch.setattr(os.environ, "encodekey", lambda name: (_here() and read.add(encode(name)), encode(name))[1])
    kb.kanban_home()
    asked = frozenset(read) - {encode("PATH")}   # tests/home_io_guard.py reads it, not kanban_home()
    assert encode("HERMES_KANBAN_SANDBOX") in asked and asked <= set(known)
