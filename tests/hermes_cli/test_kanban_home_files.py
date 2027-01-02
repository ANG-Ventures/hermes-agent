"""A home the board moved to places cards by the first home's files, and only while they are fresh (t_91a5a276).

Two kanban homes under ``tmp_path`` stand for the first home and the one the board moved to; what one sends
(``bundle``) the other takes (``take``), as ``coordinator move`` and the first home's gateway carry it over ssh.
"""
from __future__ import annotations

import json
import logging
import socket
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_coordinator as kco
from hermes_cli import kanban_headroom as kh
from hermes_cli import kanban_home_files as khf
from hermes_cli import kanban_move_fit as fitness
from hermes_cli import kanban_worker_pool as kwp
from hermes_cli.fleet_placement import placement

pytestmark = pytest.mark.platforms("posix")

READINESS = "state/loop-host-readiness.txt"
ROLES = {"schema": 1, "hosts": {"ace-ai": {"roles": {"kanban-worker": {}}, "state": "active"}}}
SIDECAR = {"schema": 1, "ssh_user": "ace", "ssh_identity": "/k/worker", "capacity_pct": 0.8, "priority": ["ace-ai"],
           "profiles": ["alpha"], "studio_bound_skills": [], "hosts": {"ace-ai": {"enabled": True, "absence": "required"}}}


@pytest.fixture
def homes(tmp_path, monkeypatch):
    """``(first, moved, use)``: two kanban homes with one pool sidecar each; ``use(root)`` makes one this process's."""
    def use(root: Path) -> Path:
        monkeypatch.setenv("HERMES_HOME", str(root))
        monkeypatch.setenv("HERMES_KANBAN_HOME", str(root))
        return root

    for name in ("first", "moved"):
        fleet = tmp_path / name / "fleet"
        fleet.mkdir(parents=True)
        (fleet / kwp.SIDECAR_FILE).write_text(json.dumps(SIDECAR), encoding="utf-8")
        (tmp_path / name / "config.yaml").write_text("", encoding="utf-8")
    first, moved = tmp_path / "first", tmp_path / "moved"
    (first / "fleet" / kwp.ROLES_FILE).write_text(json.dumps(ROLES), encoding="utf-8")
    (first / "state").mkdir()
    (first / READINESS).write_text("commit abc\n", encoding="utf-8")
    profile = first / "profiles" / "alpha"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("model:\n  default: m\ntelegram:\n  home_channel: '1'\n", encoding="utf-8")
    (profile / ".env").write_text("RIG_KEY=sk-rig\nTELEGRAM_BOT_TOKEN=123:abc\n", encoding="utf-8")
    (profile / "SOUL.md").write_text("alpha's soul\n", encoding="utf-8")
    (profile / "auth.json").write_text('{"providers": {}}', encoding="utf-8")
    kco.write_pointer(moved, kco.Pointer(kco.HERE, socket.gethostname(), epoch=1, origin="the-studio"))
    (moved / "config.yaml").write_text("kanban:\n  placement:\n    allocd: 'on'\n", encoding="utf-8")
    monkeypatch.setattr(kh, "load_table", lambda root: object())       # the fleet home's host table is there
    return first, moved, use


def _pool(root: Path) -> kwp.PoolConfig:
    return kwp.read_pool(root / "fleet")


def test_a_moved_home_places_nothing_until_the_first_home_sent_its_files_and_again_when_they_go_stale(
        homes, monkeypatch):
    first, moved, use = homes
    sent = khf.bundle(use(first))
    use(moved)
    (moved / "fleet" / kwp.ROLES_FILE).write_text(json.dumps(ROLES), encoding="utf-8")     # a copy made by hand
    refused = _pool(moved)
    assert refused.refused == "unreadable" and not refused.pool_hosts
    assert "was never sent the files its dispatcher reads" in refused.warnings[0]
    assert "never sent" in kco.status(moved)["home_files"]["fault"]

    assert khf.take(moved, sent)["want"] == {}
    assert [h.name for h in _pool(moved).pool_hosts] == ["ace-ai"] and khf.fault(moved) == ""
    assert (moved / READINESS).read_text(encoding="utf-8") == "commit abc\n"
    assert "fault" not in kco.status(moved)["home_files"]

    now = khf.time.time()
    monkeypatch.setattr(khf.time, "time", lambda: now + khf.STALE_S + 1)
    stale = _pool(moved)
    assert stale.refused == "unreadable" and "last confirmed the files its dispatcher reads" in stale.warnings[0]
    # the first home's next tick confirms them without sending a byte again
    again = khf.bundle(first, khf.read_stamp(moved)["units"])
    assert again["content"] == {} and khf.take(moved, again)["want"] == {} and khf.fault(moved) == ""


def _mirror_off(root: Path, word: str) -> None:
    """The drain state as hermes-home writes it with the mirror off: in the state file only."""
    (root / "fleet" / kwp.ROLES_FILE).write_text(json.dumps(
        {"schema": 1, "hosts": {"ace-ai": {"roles": {"kanban-worker": {}}}}}), encoding="utf-8")
    (root / "state" / "fleet-roles-runtime.json").write_text(json.dumps(
        {"schema": 1, "mirror": False, "hosts": {"ace-ai": {"state": word}}}), encoding="utf-8")


def test_a_drain_on_the_first_home_reaches_the_moved_one(homes):
    first, moved, use = homes
    _mirror_off(first, "draining")
    khf.take(moved, khf.bundle(use(first)))
    use(moved)
    assert [(h.name, h.state) for h in _pool(moved).pool_hosts] == [("ace-ai", "draining")]
    _mirror_off(first, "active")        # a resume changes the state file alone
    again = khf.bundle(use(first), khf.read_stamp(moved)["units"])
    assert list(again["content"]) == ["state/fleet-roles-runtime.json"]
    khf.take(moved, again)
    use(moved)
    assert [(h.name, h.state) for h in _pool(moved).pool_hosts] == [("ace-ai", "active")]
    (moved / "state" / "fleet-roles-runtime.json").unlink()     # the roles came and the state did not
    lost = _pool(moved)
    assert not lost.pool_hosts and "fleet-roles-runtime.json" in lost.warnings[0]


def test_a_drain_only_the_destination_knows_is_not_dropped(homes):
    """Prism 1065f0204e3a: its state file, mirror off, is the only copy of that record."""
    first, moved, use = homes           # the first home: tracked `active`, no state file
    own = moved / khf.ROLES_STATE
    own.parent.mkdir()
    record = json.dumps({"schema": 1, "mirror": False, "hosts": {"ace-ai": {"state": "draining"}}})
    own.write_text(record, encoding="utf-8")
    sent = khf.bundle(use(first))
    use(moved)
    assert "ace-ai" in khf.stage(moved, "tok", sent)["want"][khf.ROLES_STATE]       # the move is refused
    assert "ace-ai" in khf.take(moved, sent)["want"][khf.ROLES_STATE]               # and so is a feed
    assert own.read_text(encoding="utf-8") == record and "ace-ai" in khf.fault(moved)
    with_state = kwp.roles_runtime.load(moved / "fleet" / kwp.ROLES_FILE)
    assert with_state["hosts"]["ace-ai"]["state"] == "draining"

    def first_says(word, at):
        (first / khf.ROLES_STATE).write_text(json.dumps({"schema": 1, "mirror": False, "hosts": {
            "ace-ai": {"state": word, "last_change": {"at": at}}}}), encoding="utf-8")
        return khf.bundle(use(first))

    drained = {"state": "draining", "last_change": {"at": "2026-12-31T10:00:00Z"}}
    own.write_text(json.dumps({"schema": 1, "mirror": False, "hosts": {"ace-ai": drained}}), encoding="utf-8")
    assert khf.ROLES_STATE in khf.check(moved, first_says("active", "2026-12-31T09:00:00Z"))    # resumed before it
    assert khf.check(moved, first_says("active", "2026-12-31T11:00:00Z")) == {}                 # resumed since
    assert khf.check(moved, first_says("draining", "2026-12-31T09:00:00Z")) == {}               # still drained
    own.write_text("{damaged", encoding="utf-8")
    assert khf.ROLES_STATE in khf.check(moved, first_says("active", "2026-12-31T11:00:00Z"))


@pytest.mark.parametrize("fields", [{"state": []}, {"state": None}, {}])
def test_an_own_record_whose_state_is_no_word_is_a_drain_and_named(homes, fields):
    """Prism d09021a2c212, and the same record when a move or a feed would replace it."""
    first, moved, use = homes
    record = {"schema": 1, "mirror": False, "hosts": {"ace-ai": {**fields, "last_change": {"at": "2026-12-31T00:00:00Z"}}}}
    khf._write(moved / khf.ROLES_STATE, json.dumps(record).encode())
    sent = khf.bundle(use(first))
    use(moved)
    for why in (khf.check(moved, sent), khf.take(moved, sent)["want"]):
        assert f"ace-ai (its state is {fields.get('state')!r})" in why[khf.ROLES_STATE]
    assert json.loads((moved / khf.ROLES_STATE).read_text(encoding="utf-8")) == record
    use(first)                          # a home that is asked nothing of a stamp: what its pool reads
    khf._write(first / khf.ROLES_STATE, json.dumps(record).encode())
    pool = _pool(first)
    assert [h.state for h in pool.pool_hosts] == ["draining"] and "ace-ai" in pool.warnings[0]


@pytest.mark.parametrize("first_has_state", [True, False])      # the destination's file is replaced, or removed
def test_a_drain_made_while_the_files_are_taken_is_not_lost(homes, monkeypatch, first_has_state):
    """The writer holds the file's lock, as hermes-home's ``roles_runtime.store`` does, and comes after the judgement."""
    import fcntl
    first, moved, use = homes
    own, drained = moved / khf.ROLES_STATE, '{"schema": 1, "mirror": false, "hosts": {"ace-ai": {"state": "draining"}}}'
    active = json.dumps({"schema": 1, "mirror": False, "hosts": {"ace-ai": {"state": "active"}}})
    khf._write(own, active.encode())
    if first_has_state:
        khf._write(first / khf.ROLES_STATE, active.replace("false", "true").encode())
    sent = khf.bundle(use(first))
    use(moved)

    def drain():
        with open(own.with_suffix(".lock"), "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            own.write_text(drained, encoding="utf-8")
    writer, judge = threading.Thread(target=drain), khf._drops_a_drain

    def judged(root, sent):
        why = judge(root, sent)
        writer.start()
        writer.join(0.3)                # without the lock it is done here, and what it wrote is then replaced
        return why
    monkeypatch.setattr(khf, "_drops_a_drain", judged)
    assert khf.take(moved, sent)["want"] == {}
    writer.join(10)
    assert own.read_text(encoding="utf-8") == drained
    assert [(h.name, h.state) for h in _pool(moved).pool_hosts] == [("ace-ai", "draining")]


def test_a_host_disabled_on_the_first_home_is_disabled_on_the_moved_one(homes):
    first, moved, use = homes
    off = {**SIDECAR, "hosts": {"ace-ai": {"enabled": False, "absence": "required"}}}
    (first / khf.POOL_STATE).write_text(json.dumps({"schema": 1, "base": SIDECAR, "now": off}), encoding="utf-8")
    sent = khf.bundle(use(first))
    use(moved)
    khf.stage(moved, "tok", sent)
    with fitness._fleet_as_sent(moved, "tok") as fleet:             # and so the move's fitness check reads it
        assert json.loads((fleet.parent / khf.POOL_STATE).read_text(encoding="utf-8"))["now"] == off
    assert khf.take(moved, sent)["want"] == {}
    assert _pool(moved).disabled == ("ace-ai",) and not _pool(moved).pool_hosts
    (moved / khf.POOL_STATE).unlink()
    assert khf.POOL_STATE in khf.fault(moved)
    khf.take(moved, sent)
    # Prism 34f44412972a: the mirror is on again there, so the change is in that home's tracked file, which is not sent
    (first / khf.POOL_STATE).unlink()
    (first / "fleet/kanban-pool.json").write_text(json.dumps(off), encoding="utf-8")
    back = khf.bundle(use(first))
    use(moved)
    assert "mirror is on" in khf.take(moved, back)["want"][khf.POOL_STATE] and (moved / khf.POOL_STATE).exists()
    assert khf.POOL_STATE in khf.fault(moved) and not _pool(moved).pool_hosts
    (moved / "fleet/kanban-pool.json").write_text(json.dumps(off), encoding="utf-8")       # the commit is here too
    assert khf.take(moved, back)["want"] == {} and not (moved / khf.POOL_STATE).exists()
    assert _pool(moved).disabled == ("ace-ai",)


def test_a_pool_change_made_on_the_moved_home_is_not_written_over(homes):
    first, moved, use = homes
    own = json.dumps({"schema": 1, "base": SIDECAR, "now": {**SIDECAR, "hosts": {"ace-ai": {"enabled": False, "absence": "required"}}}})
    khf._write(moved / khf.POOL_STATE, own.encode())
    sent = khf.bundle(use(first))
    use(moved)
    assert khf.POOL_STATE in khf.check(moved, sent) and khf.POOL_STATE in khf.take(moved, sent)["want"]
    assert (moved / khf.POOL_STATE).read_text(encoding="utf-8") == own


def test_a_drain_state_gone_from_the_moved_home_is_not_confirmed_and_is_sent_again(homes):
    """Prism 70903b123a87: the sender's digest still matched the stamp, and the tracked row read as active."""
    first, moved, use = homes
    (first / khf.ROLES_STATE).write_text('{"schema": 1, "mirror": false, "hosts": {"ace-ai": {"state": "draining"}}}',
                                         encoding="utf-8")
    has = khf.take(moved, khf.bundle(use(first)))["units"]
    (moved / khf.ROLES_STATE).unlink()
    use(moved)
    assert khf.ROLES_STATE in khf.fault(moved) and not _pool(moved).pool_hosts          # before any send
    got = khf.take(moved, khf.bundle(use(first), has))
    use(moved)
    assert "gone" in got["want"][khf.ROLES_STATE] and not _pool(moved).pool_hosts
    assert khf.take(moved, khf.bundle(use(first), got["units"]))["want"] == {}
    use(moved)
    assert [(h.name, h.state) for h in _pool(moved).pool_hosts] == [("ace-ai", "draining")]


@pytest.mark.parametrize("incoming,tracked,kept", [
    # Prism e7453b6e5d33: the first home's older drain is not its answer, the tracked resume after it is
    ({"ace-ai": {"state": "draining", "last_change": {"at": "2026-12-29T00:00:00Z"}}}, "2026-12-30T00:00:00Z", True),
    ({"ace-ai": {"state": "draining", "last_change": {"at": "2026-12-29T00:00:00Z"}}}, "2027-01-01T00:00:00Z", False),
    # Prism b08078e63ed6: a file the pool refuses proves no drain
    ({"ace-ai": {"state": "draining"}, "other": {}}, None, True),
])
@pytest.mark.parametrize("roles_sent", [True, False])       # False: unchanged, so only its digest comes
def test_a_sent_drain_counts_only_as_the_pool_would_read_it(homes, incoming, tracked, kept, roles_sent):
    first, moved, use = homes
    row = {"roles": {"kanban-worker": {}}, **({"state": "active", "last_change": {"at": tracked}} if tracked else {})}
    (first / "fleet" / kwp.ROLES_FILE).write_text(json.dumps({"schema": 1, "hosts": {"ace-ai": row}}), encoding="utf-8")
    sent = khf.bundle(use(first))
    data = json.dumps({"schema": 1, "mirror": False, "hosts": incoming}).encode()     # a feed reads no pool: as sent
    sent["digests"][khf.ROLES_STATE] = khf._sha(data)
    sent["content"][khf.ROLES_STATE] = {"b64": khf.base64.b64encode(data).decode()}
    if not roles_sent:
        khf._write(moved / khf.FILES[0], khf.base64.b64decode(sent["content"].pop(khf.FILES[0])["b64"]))
    own = json.dumps({"schema": 1, "mirror": False, "hosts": {
        "ace-ai": {"state": "draining", "last_change": {"at": "2026-12-31T00:00:00Z"}}}})
    khf._write(moved / khf.ROLES_STATE, own.encode())
    use(moved)
    assert (khf.ROLES_STATE in khf.take(moved, sent)["want"]) is kept
    assert ((moved / khf.ROLES_STATE).read_text(encoding="utf-8") == own) is kept


def _own_drain(moved: Path, *, mirror: bool) -> str:
    own = json.dumps({"schema": 1, "mirror": mirror, "hosts": {
        "ace-ai": {"state": "draining", "last_change": {"at": "2026-12-31T00:00:00Z"}}}})
    khf._write(moved / khf.ROLES_STATE, own.encode())
    return own


def test_a_drain_mirrored_on_the_destination_is_not_taken_for_the_first_homes(homes):
    """Prism ad5af2cee57f: the roles come as a digest only, and this home's copy of them is not that file any more."""
    first, moved, use = homes
    khf.take(moved, khf.bundle(use(first)))
    drained = json.loads(json.dumps(ROLES))
    drained["hosts"]["ace-ai"]["state"] = "draining"
    (moved / "fleet" / kwp.ROLES_FILE).write_text(json.dumps(drained), encoding="utf-8")
    own = _own_drain(moved, mirror=True)
    (first / khf.ROLES_STATE).write_text(json.dumps(
        {"schema": 1, "mirror": False, "hosts": {"ace-media": {"state": "active"}}}), encoding="utf-8")
    sent = khf.bundle(use(first), khf.read_stamp(moved)["units"])
    assert list(sent["content"]) == [khf.ROLES_STATE]
    use(moved)
    assert "ace-ai" in khf.take(moved, sent)["want"][khf.ROLES_STATE]
    assert (moved / khf.ROLES_STATE).read_text(encoding="utf-8") == own


@pytest.mark.parametrize("state", ["draining", "drianing"])
def test_a_sent_record_without_its_tracked_row_proves_no_drain(homes, state):
    """Prism 11ab94094c33 and b08078e63ed6: a typo, or a drain that the tracked row, which did not come, has ended."""
    first, moved, use = homes
    (first / "fleet" / kwp.ROLES_FILE).write_text('{"schema": 1, "hosts": {}}', encoding="utf-8")
    sent = khf.bundle(use(first))
    data = json.dumps({"schema": 1, "mirror": False, "hosts": {"ace-ai": {"state": state}}}).encode()
    sent["digests"][khf.ROLES_STATE] = khf._sha(data)
    sent["content"][khf.ROLES_STATE] = {"b64": khf.base64.b64encode(data).decode()}
    own = _own_drain(moved, mirror=False)
    use(moved)
    assert khf.ROLES_STATE in khf.take(moved, sent)["want"]
    assert (moved / khf.ROLES_STATE).read_text(encoding="utf-8") == own


@pytest.mark.parametrize("schema,state", [(2, "draining"), (1, "drianing"), (1, None), (1, [])])
def test_tracked_roles_the_pool_refuses_prove_no_drain(homes, schema, state):
    """Prism b08078e63ed6: the whole file, or the host's row in it. Prism b6a1243c6791: a state that is no word."""
    first, moved, use = homes
    sent = khf.bundle(use(first))
    doc = {"schema": schema, "hosts": {"ace-ai": {"roles": {"kanban-worker": {}}, "state": state}}}
    data = json.dumps(doc).encode()
    sent["digests"][khf.FILES[0]] = khf._sha(data)
    sent["content"][khf.FILES[0]] = {"b64": khf.base64.b64encode(data).decode()}
    own = _own_drain(moved, mirror=False)
    use(moved)
    assert khf.ROLES_STATE in khf.take(moved, sent)["want"]
    assert (moved / khf.ROLES_STATE).read_text(encoding="utf-8") == own


def test_a_move_judges_the_new_home_by_the_state_it_was_sent(homes):
    first, moved, use = homes
    _mirror_off(first, "draining")
    khf.stage(moved, "tok", khf.bundle(use(first)))
    (moved / "state").mkdir()
    (moved / "state" / "fleet-roles-runtime.json").write_text("{its own, damaged", encoding="utf-8")
    use(moved)
    with fitness._fleet_as_sent(moved, "tok") as fleet:
        assert [(h.name, h.state) for h in kwp.read_pool(fleet).pool_hosts] == [("ace-ai", "draining")]


def test_the_first_home_and_a_computer_without_the_board_are_never_held(homes):
    first, moved, use = homes
    use(first)
    assert khf.fault(first) == "" and [h.name for h in _pool(first).pool_hosts] == ["ace-ai"]
    kco.write_pointer(moved, kco.Pointer(kco.AWAY, "elsewhere", epoch=2, origin="the-studio"))
    assert khf.fault(moved) == ""       # its dispatcher starts nothing anyway; the pool files are read by `fit`


def test_a_file_the_first_home_lost_is_not_answered_from_an_old_copy(homes):
    first, moved, use = homes
    khf.take(moved, khf.bundle(use(first)))
    (first / READINESS).unlink()
    khf.take(moved, khf.bundle(first, khf.read_stamp(moved)["units"]))
    assert not (moved / READINESS).exists() and READINESS not in khf.read_stamp(moved)["units"]


def test_a_profile_arrives_without_its_channels_and_its_login_and_never_over_the_homes_own(homes):
    first, moved, use = homes
    sent = khf.bundle(use(first))
    use(moved)
    assert khf.take(moved, sent)["want"] == {}
    there = moved / "profiles" / "alpha"
    assert (there / "SOUL.md").read_text(encoding="utf-8") == "alpha's soul\n"
    assert (there / ".env").read_text(encoding="utf-8") == "RIG_KEY=sk-rig\n"
    assert "telegram" not in (there / "config.yaml").read_text(encoding="utf-8")
    assert not (there / "auth.json").exists()
    assert (there / khf.MARK).read_text(encoding="utf-8").strip() == socket.gethostname()

    (there / khf.MARK).unlink()         # a profile the operator made on this computer
    (there / ".env").write_text("OWN=1\n", encoding="utf-8")
    (first / "profiles" / "alpha" / ".env").write_text("RIG_KEY=sk-new\n", encoding="utf-8")
    got = khf.take(moved, khf.bundle(use(first)))
    assert "not written over" in got["want"]["profile:alpha"]
    assert (there / ".env").read_text(encoding="utf-8") == "OWN=1\n"
    use(moved)
    assert "profile:alpha" in khf.fault(moved)


@pytest.mark.parametrize("placement, why", [
    ("allocd: 'off'", "kanban.placement.allocd is off"), ("allocd: 'shadow'", "kanban.placement.allocd is shadow"),
    ("allocd: 'on'\n    read_signal: false", "kanban.placement.read_signal is false")])
def test_a_moved_home_whose_takes_would_not_be_the_allocators_rows_places_nothing(homes, placement, why):
    first, moved, use = homes
    sent = khf.bundle(use(first))
    use(moved)
    assert khf.take(moved, sent)["want"] == {}
    (moved / "config.yaml").write_text(f"kanban:\n  placement:\n    {placement}\n", encoding="utf-8")
    assert why in khf.fault(moved) and _pool(moved).refused == "unreadable"


def test_a_move_is_refused_before_it_starts_when_the_new_home_would_book_outside_the_allocator(homes):
    """Prism 93d2e20bd5a2, d49b5d5f274f: asked before the move the computer is not yet the board's home, so the
    rule that will stop its dispatcher is reported apart from its pool and read for a home the board moves to."""
    _first, moved, use = homes
    use(moved)
    kco.write_pointer(moved, kco.Pointer(kco.HERE, socket.gethostname(), epoch=0))     # before a move: no origin
    (moved / "config.yaml").write_text("", encoding="utf-8")                           # allocd is off by default
    asked = fitness.fit(moved)
    assert asked["pool_off"] == "" and "kanban.placement.allocd is off" in asked["guest_off"]
    old = {"host": "the-studio", "commit": "1" * 40, "pool_hosts": 1, "problems": []}
    new = {"host": "gpu", "commit": "1" * 40, "pool_hosts": 1, "pool_off": "", "problems": []}
    with pytest.raises(kco.MoveRefused, match="would place no card once the board is there: kanban.placement.allocd"):
        fitness.refuse_unfit(old, {**new, "guest_off": asked["guest_off"]})
    fitness.refuse_unfit(old, {**new, "guest_off": ""})
    fitness.refuse_unfit({**old, "host": "gpu"}, {**new, "host": "the-studio", "guest_off": asked["guest_off"]},
                      "the-studio")                                                     # home again: its own ledger


def test_a_file_the_first_home_dropped_from_a_profile_leaves_the_moved_home_too(homes):
    """Prism 6082a14bf582: the moved home builds a loop's files from this directory."""
    first, moved, use = homes
    plugin = first / "profiles" / "alpha" / "plugins" / "model-providers" / "lane"
    plugin.mkdir(parents=True)
    (plugin / "legacy.py").write_text("old = 1\n", encoding="utf-8")
    (plugin / "kept.py").write_text("kept = 1\n", encoding="utf-8")
    assert khf.take(moved, khf.bundle(use(first)))["want"] == {}
    there = moved / "profiles" / "alpha" / "plugins" / "model-providers" / "lane"
    (there / "made-here.log").write_text("a file of this home's own\n", encoding="utf-8")
    assert (there / "legacy.py").is_file()
    (plugin / "legacy.py").unlink()
    assert khf.take(moved, khf.bundle(first))["want"] == {}
    assert sorted(p.name for p in there.iterdir()) == ["kept.py", "made-here.log"]


def test_a_carried_file_name_with_a_newline_in_it_deletes_no_file_of_the_homes_own(homes):
    """Prism 6082a14bf582, round 2: the list of carried files is not split at a newline."""
    first, moved, use = homes
    lane = first / "profiles" / "alpha" / "plugins" / "model-providers" / "lane"
    lane.mkdir(parents=True)
    (lane / "local.py\nsuffix.py").write_text("one file\n", encoding="utf-8")
    assert khf.take(moved, khf.bundle(use(first)))["want"] == {}
    there = moved / "profiles" / "alpha" / "plugins" / "model-providers" / "lane"
    assert (there / "local.py\nsuffix.py").is_file()
    (there / "local.py").write_text("made on the moved home\n", encoding="utf-8")
    (first / "profiles" / "alpha" / "SOUL.md").write_text("changed\n", encoding="utf-8")
    assert khf.take(moved, khf.bundle(first))["want"] == {}
    assert (there / "local.py").is_file() and (there / "local.py\nsuffix.py").is_file()


def test_a_profile_the_first_home_no_longer_has_is_no_pool_profile_of_the_moved_home(homes):
    """Prism bcba47ffbbb1, round 2: under ``studio_only`` the pool's profiles are the directories with a
    ``config.yaml``, so a carried one must go when the first home stops sending it."""
    first, moved, use = homes
    for root in (first, moved):
        sidecar = {k: v for k, v in SIDECAR.items() if k != "profiles"}
        (root / "fleet" / kwp.SIDECAR_FILE).write_text(json.dumps({**sidecar, "studio_only": []}), encoding="utf-8")
    assert khf.take(moved, khf.bundle(use(first)))["want"] == {}
    there = moved / "profiles" / "alpha"
    (there / "made-here.log").write_text("a file of this home's own\n", encoding="utf-8")
    assert kwp.derived_profiles(moved / "profiles", []) == ("alpha",)
    # a pool the first home cannot read is no proof that the profile is gone: the send fails, nothing is retired
    (first / "fleet" / kwp.SIDECAR_FILE).write_text("{", encoding="utf-8")
    with pytest.raises(OSError):
        khf.bundle(first)
    (first / "fleet" / kwp.SIDECAR_FILE).write_text(json.dumps({**sidecar, "studio_only": ["alpha"]}), encoding="utf-8")
    got = khf.take(moved, khf.bundle(first))
    assert got["want"] == {} and "profile:alpha" not in got["units"]
    assert kwp.derived_profiles(moved / "profiles", []) == ()
    assert sorted(p.name for p in there.iterdir()) == sorted([khf.SENT_FILES, khf.MARK, khf.RETIRED, "made-here.log"])


def test_a_profile_dropped_and_added_again_is_taken_again_beside_what_the_home_made_there(homes):
    """Reader H5 / Prism bcba47ffbbb1: the directory stays one this module wrote, so the second send is not refused
    as "this computer's own", and one refused profile no longer stops every card."""
    first, moved, use = homes
    assert khf.take(moved, khf.bundle(use(first)))["want"] == {}
    there = moved / "profiles" / "alpha"
    (there / "made-here.log").write_text("a file of this home's own\n", encoding="utf-8")
    (there / "SOUL.md").write_text("changed on this home\n", encoding="utf-8")
    profile = first / "profiles" / "alpha"
    profile.rename(first / "profiles" / ".alpha-away")
    assert khf.take(moved, khf.bundle(first))["want"] == {}
    assert not (there / "config.yaml").exists() and not (there / ".env").exists()
    assert (there / "SOUL.md").read_text(encoding="utf-8") == "changed on this home\n"      # no longer what was sent
    (first / "profiles" / ".alpha-away").rename(profile)
    got = khf.take(moved, khf.bundle(first))
    assert got["want"] == {} and "profile:alpha" in got["units"]
    assert (there / ".env").read_text(encoding="utf-8") == "RIG_KEY=sk-rig\n"
    assert (there / "made-here.log").is_file()
    use(moved)
    assert khf.fault(moved) == ""


def test_a_carried_directory_that_becomes_a_file_and_back_is_followed(homes):
    """Reader H5: ``lane/a/b.py`` on the first home becomes the file ``lane/a``; every later send failed."""
    first, moved, use = homes
    lane = first / "profiles" / "alpha" / "plugins" / "model-providers" / "lane"
    (lane / "a").mkdir(parents=True)
    (lane / "a" / "b.py").write_text("1\n", encoding="utf-8")
    assert khf.take(moved, khf.bundle(use(first)))["want"] == {}
    there = moved / "profiles" / "alpha" / "plugins" / "model-providers" / "lane"
    (lane / "a" / "b.py").unlink()
    (lane / "a").rmdir()
    (lane / "a").write_text("now a file\n", encoding="utf-8")
    assert khf.take(moved, khf.bundle(first))["want"] == {}
    assert (there / "a").read_text(encoding="utf-8") == "now a file\n"
    (lane / "a").unlink()
    (lane / "a").mkdir()
    (lane / "a" / "b.py").write_text("2\n", encoding="utf-8")
    assert khf.take(moved, khf.bundle(first))["want"] == {}
    assert (there / "a" / "b.py").read_text(encoding="utf-8") == "2\n"
    # a directory there with a file of the home's own is in the way: said, and nothing of it removed
    (there / "a" / "own.py").write_text("made here\n", encoding="utf-8")
    (lane / "a" / "b.py").unlink()
    (lane / "a").rmdir()
    (lane / "a").write_text("a file again\n", encoding="utf-8")
    assert "files of this computer" in khf.take(moved, khf.bundle(first))["want"]["profile:alpha"]
    assert (there / "a" / "own.py").is_file()


def test_only_what_the_first_home_sent_is_taken_back_and_never_through_a_link(homes):
    """Operator ruling (c), Prism f5bca65234c4: a carried name that is now a link, or lies behind one, or was
    changed on the moved home, is not the first home's file any more."""
    first, moved, use = homes
    lane = first / "profiles" / "alpha" / "plugins" / "model-providers" / "lane"
    lane.mkdir(parents=True)
    for name in ("linked.py", "changed.py", "dropped.py"):
        (lane / name).write_text("sent\n", encoding="utf-8")
    assert khf.take(moved, khf.bundle(use(first)))["want"] == {}
    home = moved / "profiles" / "alpha"
    there = home / "plugins" / "model-providers" / "lane"
    (home / "notes.md").write_text("made on the moved home\n", encoding="utf-8")
    (there / "linked.py").unlink()
    (there / "linked.py").symlink_to("../../../notes.md")
    (there / "changed.py").write_text("edited on the moved home\n", encoding="utf-8")
    for name in ("linked.py", "changed.py", "dropped.py"):
        (lane / name).unlink()
    (lane / "kept.py").write_text("kept\n", encoding="utf-8")
    assert khf.take(moved, khf.bundle(first))["want"] == {}
    assert (home / "notes.md").read_text(encoding="utf-8") == "made on the moved home\n"
    assert (there / "linked.py").is_symlink() and (there / "changed.py").is_file()
    assert not (there / "dropped.py").exists() and (there / "kept.py").is_file()
    # the whole directory replaced by a link to one made here: nothing is written or removed behind it
    own = moved / "own-lane"
    own.mkdir()
    (own / "kept.py").write_text("made here\n", encoding="utf-8")
    (there / "kept.py").unlink()
    for name in ("linked.py", "changed.py"):
        (there / name).unlink()
    there.rmdir()
    there.symlink_to(own)
    (lane / "kept.py").write_text("kept, v2\n", encoding="utf-8")
    assert "is a link on this computer" in khf.take(moved, khf.bundle(first))["want"]["profile:alpha"]
    assert (own / "kept.py").read_text(encoding="utf-8") == "made here\n"
    (first / "profiles" / "alpha").rename(first / "profiles" / ".alpha-away")
    khf.take(moved, khf.bundle(first))
    assert (own / "kept.py").read_text(encoding="utf-8") == "made here\n"


def test_a_text_the_first_home_never_sent_is_the_homes_own(homes):
    """Prism 6082a14bf582, as left open on #2371: a ``.env`` made on the moved home for a profile whose first home
    has none is not removed by the next send."""
    first, moved, use = homes
    (first / "profiles" / "alpha" / ".env").unlink()
    assert khf.take(moved, khf.bundle(use(first)))["want"] == {}
    there = moved / "profiles" / "alpha"
    (there / ".env").write_text("OWN=1\n", encoding="utf-8")
    (first / "profiles" / "alpha" / "SOUL.md").write_text("changed\n", encoding="utf-8")
    assert khf.take(moved, khf.bundle(first))["want"] == {}
    assert (there / ".env").read_text(encoding="utf-8") == "OWN=1\n"
    assert (there / "SOUL.md").read_text(encoding="utf-8") == "changed\n"


def test_what_a_move_brings_waits_in_its_staging_directory_until_the_board_is_taken(homes):
    """Operator ruling (a), reader H1, Prism 16cd1b5c36e6: before the take nothing of the computer is written over
    or removed, and no profile ``.env`` lies outside the move's own directory, which a refusal removes."""
    first, moved, use = homes
    kco.pointer_path(moved).unlink()            # a computer no board has come to yet
    (moved / "fleet" / kwp.ROLES_FILE).write_text('{"hand": 1}', encoding="utf-8")
    (moved / "state").mkdir()
    (moved / READINESS).write_text("hand\n", encoding="utf-8")
    (first / READINESS).unlink()                # the first home has none: a take removes the copy
    before = {str(f.relative_to(moved)): f.read_bytes() for f in moved.rglob("*") if f.is_file()}
    sent = khf.bundle(use(first))
    use(moved)
    assert khf.stage(moved, "tok1", sent) == {"units": {}, "want": {}}
    staged = khf.staged_path(moved, "tok1")
    after = {str(f.relative_to(moved)): f.read_bytes() for f in moved.rglob("*") if f.is_file() and f != staged}
    assert after == before and staged.stat().st_mode & 0o077 == 0
    assert kco.settle(moved, "tok1") == {"taken": False}        # the move is refused: the staged files go
    assert not staged.exists() and not (moved / "profiles").exists()
    with pytest.raises(kco.MoveRefused, match="already answered"):
        kco.unpack(moved, "tok1")
    # a profile directory of the computer's own is named before the board closes
    own = moved / "profiles" / "alpha"
    own.mkdir(parents=True)
    (own / "config.yaml").write_text("model: {}\n", encoding="utf-8")
    assert "not written over" in khf.stage(moved, "tok2", sent)["want"]["profile:alpha"]


def test_a_stamp_from_a_clock_since_set_back_is_not_fresh(homes, monkeypatch):
    """Reader: a send stamped by a clock 10 minutes fast kept the home "fresh" for 900 s."""
    first, moved, use = homes
    khf.take(moved, khf.bundle(use(first)))
    use(moved)
    assert khf.fault(moved) == ""
    real = khf.time.time
    monkeypatch.setattr(khf.time, "time", lambda: real() - 600)
    assert "last confirmed" in khf.fault(moved)


def test_a_moved_home_whose_placement_reads_another_inventory_places_nothing(homes, monkeypatch):
    """Prism 13e863b70633: the first home's host inventory is written under the kanban home; a placement root that
    reads it elsewhere would place by old cores and threads under a fresh stamp."""
    first, moved, use = homes
    khf.take(moved, khf.bundle(use(first)))
    use(moved)
    assert khf.fault(moved) == ""
    monkeypatch.setenv("PLACEMENT_INVENTORY", str(moved / "elsewhere" / "host-inventory.json"))
    assert "placement reads the host inventory at" in khf.fault(moved)


def test_status_on_the_first_home_says_when_it_sends_nothing(homes, monkeypatch):
    """Reader (name_changed), Prism fda90c28f256: a first home whose gateway is stopped, or whose host name is no
    longer the one the registry knows, said nothing about it."""
    first, moved, use = homes
    use(first)
    away = kco.Pointer(kco.AWAY, "gpu", "gpu", "hermes", epoch=1, origin=socket.gethostname())
    assert "its last send is none" in khf.report(first, away, True)["sends_nothing"]
    khf._write(first / "kanban" / khf.SENT, json.dumps({"to": "gpu", "at": khf.time.time()}).encode())
    assert "sends_nothing" not in khf.report(first, away, True)
    monkeypatch.setattr(socket, "gethostname", lambda: "Mac.lan")
    assert "Mac.lan is not the board's first home" in khf.report(first, away, True)["sends_nothing"]
    assert "sends_nothing" not in khf.report(first, away, False)        # a computer that only follows the board


def test_a_moved_home_without_a_host_table_places_nothing(homes, monkeypatch):
    """Prism 2f8669e487ba, round 2: without the table a take falls back to slots and is booked nowhere."""
    first, moved, use = homes
    sent = khf.bundle(use(first))
    use(moved)
    assert khf.take(moved, sent)["want"] == {} and khf.fault(moved) == ""
    monkeypatch.setattr(kh, "load_table", lambda root: None)
    assert "so a take has no host table" in khf.fault(moved) and _pool(moved).refused == "unreadable"


def test_a_unit_this_module_does_not_carry_is_neither_written_nor_deleted(homes):
    """Prism bcba47ffbbb1."""
    _first, moved, _use = homes
    (moved / "kanban").mkdir(exist_ok=True)
    (moved / "kanban" / "unrelated.json").write_text("{}", encoding="utf-8")
    khf.take(moved, {"from": "the-studio", "digests": {"kanban/unrelated.json": None, "config.yaml": None}, "content": {}})
    assert (moved / "kanban" / "unrelated.json").is_file() and (moved / "config.yaml").is_file()


def test_a_file_the_first_home_cannot_read_fails_the_send_and_the_homes_copy_stays(homes):
    """Prism 2157581c6e2b: only a file that is not there is sent as gone."""
    first, moved, use = homes
    khf.take(moved, khf.bundle(use(first)))
    (first / READINESS).unlink()
    (first / READINESS).mkdir()                 # reads fail with an OSError that is not FileNotFoundError
    with pytest.raises(OSError):
        khf.bundle(first, khf.read_stamp(moved)["units"])
    assert (moved / READINESS).read_text(encoding="utf-8") == "commit abc\n"


def test_only_a_home_the_board_moved_to_from_the_sender_takes_what_is_sent(homes):
    """Prism 16cd1b5c36e6: a route that ends on another computer writes none of the profiles there."""
    first, moved, use = homes
    sent = khf.bundle(use(first))
    use(moved)
    with pytest.raises(RuntimeError, match="does not hold a board that moved here from"):
        khf.taken(sent)                         # the board came from the-studio, not from this sender
    kco.write_pointer(moved, kco.Pointer(kco.HERE, "moved", epoch=1))          # a home with a board of its own
    with pytest.raises(RuntimeError, match="nothing was written"):
        khf.taken({**sent, "from": "the-studio"})
    assert not (moved / "profiles").exists() and not (moved / READINESS).exists()
    kco.write_pointer(moved, kco.Pointer(kco.HERE, socket.gethostname(), epoch=1, origin="the-studio"))
    assert khf.taken({**sent, "from": "the-studio"})["want"] == {}


class _Ends:
    """``kco.End.call`` answered from a table of statuses by ssh destination; "" is this computer."""

    def __init__(self, monkeypatch, statuses: dict):
        self.asked: list = []
        ends = self

        def call(end, *argv, sent=None):
            ends.asked.append((end.ssh, *argv))
            if argv[0] == "status":
                host, origin, state = statuses[end.ssh]
                return {"host": host, "root": "/r", "own_boards": [],
                        "pointer": {"state": state, "origin": origin, "epoch": 1, "move": ""}}
            raise kco.MoveRefused(f"asked: {argv[0]}")
        monkeypatch.setattr(kco.End, "call", call)


def test_a_route_that_is_not_the_one_the_board_is_copied_over_is_asked_before_anything_is_sent(homes, monkeypatch):
    """Prism 16cd1b5c36e6: the old home sends worker profiles over ``--reach``."""
    first, _moved, use = homes
    use(first)
    ends = _Ends(monkeypatch, {"": ("the-studio", "", kco.HERE), "b": ("gpu", "", kco.HERE)})
    with pytest.raises(kco.MoveRefused, match="asked: reaches"):
        kco.move(kco.MovePlan(to="b", reach="c"))
    assert ends.asked[-1] == ("", "reaches", "--ssh", "c", "--remote-cmd", "hermes", "--home", "gpu")
    assert not any(argv[1] == "files-out" for argv in ends.asked)


def test_a_move_between_two_homes_that_are_not_the_first_needs_the_first_one_repointed(homes, monkeypatch):
    """Prism 5f6940bb2a58: the first home sends; left pointing at the old home it would starve the new one."""
    first, _moved, use = homes
    use(first)
    statuses = {"": ("gpu", "the-studio", kco.HERE), "c": ("ci", "", kco.HERE), "s": ("the-studio", "the-studio", kco.AWAY)}
    ends = _Ends(monkeypatch, statuses)
    with pytest.raises(kco.MoveRefused, match="first on the-studio.*Pass --also"):
        kco.move(kco.MovePlan(to="c"))
    assert all(argv[1] == "status" for argv in ends.asked)
    with pytest.raises(kco.MoveRefused, match="asked: reaches"):        # repointed: the first home, which will send,
        kco.move(kco.MovePlan(to="c", also=("s",)))                     # is asked whether it reaches the new one
    assert ends.asked[-1] == ("s", "reaches", "--ssh", "c", "--remote-cmd", "hermes", "--home", "ci")


def test_only_the_boards_first_home_sends(homes, monkeypatch):
    first, _moved, _use = homes
    away = kco.Pointer(kco.AWAY, "gpu", ssh="gpu-box", remote_cmd="hermes", epoch=1, origin=socket.gethostname())
    assert khf.feeds(away, first)
    assert not khf.feeds(kco.Pointer(kco.AWAY, "gpu", ssh="gpu-box", epoch=1, origin="the-studio"), first)
    assert not khf.feeds(kco.Pointer(kco.AWAY, "gpu", epoch=1, origin=socket.gethostname()), first)     # no route
    assert not khf.feeds(kco.Pointer(kco.MOVING, "gpu", ssh="gpu-box", origin=socket.gethostname()), first)

    def silent(reader, pointer, **kw):
        raise kco.KanbanBoardAway("no answer")
    monkeypatch.setattr(kco, "at_home", silent)
    khf.feed(away, first)               # never raises: the home goes stale and says so itself
    assert "no answer" in kco.status(first)["home_files"]["sent"]["error"]


def test_a_pin_is_booked_by_the_allocator_only_on_a_home_the_board_moved_to(homes, tmp_path, monkeypatch):
    from hermes_cli.fleet_placement import alloc_client
    first, moved, use = homes
    use(moved)
    here = []                           # whether this computer is the allocator's, as the host table would say
    monkeypatch.setattr(alloc_client, "ledger_is_local", lambda table=None, **kw: bool(here))
    asked, released = [], []
    grant = SimpleNamespace(host="ace-ai", reservation_id="r-1", reason=None, source="allocd", detail={"unified": True},
                            job_id="k")
    booked = []
    monkeypatch.setattr(kh, "allocd_admit", lambda plan, names, job, job_id, book=None:
                        booked.append(book) or asked.append(names) or grant)
    monkeypatch.setattr(kh, "release_alloc", lambda rid, *a, **kw: released.append(rid) or True)
    monkeypatch.setattr(kh, "unified_active", lambda plan: False)
    table = SimpleNamespace(resolve=lambda name: name, footprint=lambda *a, **kw: placement.Footprint(ram_gb=1.0, threads=1.0))
    ledger = tmp_path / "var" / "placement" / "headroom-reservations.json"
    plan = SimpleNamespace(dry_run=False, _alloc={}, last_pick=None, signal=SimpleNamespace(
        placement_table=table, placement_reservations=str(ledger), allocd=kh.ALLOCD_ON, clock=khf.time.time))

    assert kh.book_pin(plan, "ace-ai", "t_1", check=True) == "r-1" and booked == [None]
    assert asked == [["ace-ai"]] and plan._alloc == {"r-1": True} and not ledger.exists()

    grant.host = "ci-box"               # the allocator answered with a host that is not the pin: nothing is kept
    with pytest.raises(kh.ClassRefusal, match="not the pin"):
        kh.book_pin(plan, "ace-ai", "t_2")
    assert released == ["r-1"]

    monkeypatch.setattr(placement, "reserve", lambda *a, **kw: "local-row")
    here.append(1)                      # a moved home that is the allocator's own computer: its file
    assert kh.book_pin(plan, "ace-ai", "t_3") == "local-row" and len(asked) == 2
    here.clear()
    use(first)                          # a home that never moved, on a computer not known as the allocator's:
    assert kh.book_pin(plan, "ace-ai", "t_4") == "local-row" and len(asked) == 2    # its own file, as before
    plan.signal.allocd = kh.ALLOCD_OFF  # Prism cb940110b94f: the gateway's own profile switches the allocator off
    assert kh.book_pin(plan, "ace-ai", "t_5") == "local-row"
    use(moved)
    with pytest.raises(placement.PlacementError, match="a ledger file nobody else reads"):
        kh.book_pin(plan, "ace-ai", "t_6")
    assert len(asked) == 2


def test_a_forced_admit_on_a_moved_home_is_booked_and_not_judged(homes, monkeypatch):
    """Prism 2a978c0bd86d: ``kanban admit <card> --host X`` overrides the capacity verdict; on a moved home the
    override was dropped and the allocator scored the pin. Asked through the real client, its transport replaced."""
    from hermes_cli.fleet_placement import alloc_client
    _first, moved, use = homes
    use(moved)
    monkeypatch.setattr(alloc_client, "ledger_is_local", lambda table=None, **kw: False)
    monkeypatch.setattr(alloc_client, "_token", lambda *a, **kw: "tok")
    monkeypatch.setattr(kh, "unified_active", lambda plan: True)
    sent = []

    def call(path, body, **kw):
        sent.append(body)
        return 200, {"host": "ace-ai", "reservation_id": "r-9", "rule": "book", "book": {"host": body["book"]["host"]}}
    monkeypatch.setattr(alloc_client, "_call", call)
    table = SimpleNamespace(resolve=lambda name: name)
    plan = SimpleNamespace(dry_run=False, _alloc={}, last_pick=None, signal=SimpleNamespace(
        placement_table=table, allocd=kh.ALLOCD_ON, clock=khf.time.time))
    assert kh.book_pin(plan, "ace-ai", "t_1", check=False) == "r-9" and plan._alloc == {"r-9": True}
    assert sent[0]["book"] == {"host": "ace-ai", "check": False, "declared": True} and "unified" not in sent[0]


def test_an_unpinned_take_on_a_moved_home_is_not_booked_in_its_own_file_either(homes, monkeypatch):
    """Prism cb940110b94f: the gateway's named profile has allocd off while the board home's config has it on."""
    from hermes_cli.fleet_placement import alloc_client
    first, moved, use = homes
    monkeypatch.setattr(alloc_client, "ledger_is_local", lambda table=None, **kw: False)
    booked = []

    def inputs(*a, **kw):
        booked.append(a)
        raise placement.PlacementError("on its way to this computer's own file")
    monkeypatch.setattr(kh, "_inputs", inputs)
    plan = kwp.SpilloverPlan.__new__(kwp.SpilloverPlan)
    plan.dry_run, plan.refusal = False, None
    plan.signal = SimpleNamespace(placement_table=object(), allocd=kh.ALLOCD_OFF)
    use(moved)
    assert plan._take_scored(["ace-ai"], None, "t_1") is None
    assert booked == [] and "nobody else reads" in plan.refusal
    use(first)                          # a home that never moved: as before
    assert plan._take_scored(["ace-ai"], None, "t_1") is None and len(booked) == 1


def test_the_old_home_is_asked_whether_it_reaches_the_new_one_before_anything_moves(monkeypatch):
    answers = iter([SimpleNamespace(returncode=127, stdout="", stderr="sh: hermes: not found"),
                    SimpleNamespace(returncode=0, stdout='{"host": "another"}\n', stderr=""),
                    SimpleNamespace(returncode=0, stdout='log line\n{"host": "gpu"}\n', stderr="")])
    monkeypatch.setattr(kco, "_run", lambda argv, **kw: next(answers))
    with pytest.raises(kco.MoveRefused, match="hermes: not found"):
        kco.reaches("gpu-box", "hermes", "gpu")
    with pytest.raises(kco.MoveRefused, match="does not reach the board's new home gpu"):
        kco.reaches("gpu-box", "hermes", "gpu")
    assert kco.reaches("gpu-box", "/opt/v/hermes", "gpu") == {"host": "gpu"}


def test_start_first_waits_for_the_new_homes_dispatcher_and_refuses_when_none_runs(homes, monkeypatch):
    from gateway import kanban_pointer_fault
    first, moved, use = homes
    use(moved)
    kco.write_pointer(moved, kco.Pointer(kco.AWAY, "the-studio", epoch=0, origin="the-studio"))
    assert kco.status(moved)["dispatcher_waits_s"] is None          # no dispatcher has run here
    monkeypatch.setattr(kanban_pointer_fault, "_here", False)       # its last tick found the board away
    monkeypatch.setattr(kanban_pointer_fault, "_said_waiting", 0.0)
    assert kanban_pointer_fault.arrived() is False
    assert kco.status(moved)["dispatcher_waits_s"] < 10
    kco._dispatcher_waits(kco.End("", "hermes"), "gpu", "start-gw")     # returns: a dispatcher waits
    (moved / "kanban" / kco.WAITS).unlink()
    monkeypatch.setattr(kco, "START_WAIT_S", 0)
    with pytest.raises(kco.MoveRefused, match="no dispatcher there said"):
        kco._dispatcher_waits(kco.End("", "hermes"), "gpu", "start-gw")
    kco.write_pointer(moved, kco.Pointer(kco.HERE, socket.gethostname(), epoch=1, origin="the-studio"))
    assert kanban_pointer_fault.arrived() is True                   # the board came: the tick's sleep ends
    assert kanban_pointer_fault.arrived() is False                  # once: no tick ran since (`hermes pause`)


def test_a_board_that_arrives_during_a_pause_ends_one_sleep_not_every_sleep(homes):
    from agent import estop
    from gateway import kanban_pointer_fault
    from gateway.kanban_watchers_common import _kanban_dispatch_allowed
    first, moved, use = homes
    use(moved)
    kco.write_pointer(moved, kco.Pointer(kco.AWAY, "the-studio", epoch=0, origin="the-studio"))
    assert _kanban_dispatch_allowed() is False and kanban_pointer_fault.arrived() is False
    assert estop.sentinel_path().parent == moved
    estop.engage("pytest")
    try:
        kco.write_pointer(moved, kco.Pointer(kco.HERE, socket.gethostname(), epoch=1, origin="the-studio"))
        woke = []
        for _ in range(5):              # the dispatcher loop: a sleep that ends at once, then a tick the pause stops
            woke.append(kanban_pointer_fault.arrived())
            assert _kanban_dispatch_allowed() is False
        assert woke == [True, False, False, False, False]
    finally:
        estop.disengage()


def test_the_tick_line_names_why_a_home_places_nothing(monkeypatch):
    from gateway import kanban_pointer_fault
    from gateway.kanban_watchers import _dispatch_starvation_reasons
    res = SimpleNamespace(routes=[{"task_id": "t_1", "outcome": "waiting", "code": "local_full"}], claim_refusals={})
    monkeypatch.setattr(kanban_pointer_fault, "_unfed", "the first home last confirmed its files 400 s ago")
    assert _dispatch_starvation_reasons(res).endswith("board_gate=no card is placed: the first home last confirmed its files 400 s ago")
    monkeypatch.setattr(kanban_pointer_fault, "_unfed", "")
    assert "board_gate" not in _dispatch_starvation_reasons(res)


def test_a_step_that_found_the_home_silent_says_so_quietly_and_any_other_failure_aloud(caplog):
    from gateway.kanban_watchers_common import _tick_step_failed
    log = logging.getLogger("test.home-silent")
    with caplog.at_level(logging.DEBUG, logger=log.name):
        _tick_step_failed(log, "tick failed: %s", kco.KanbanBoardAway("it did not answer gateway-wakes"))
        _tick_step_failed(log, "tick failed: %s", ValueError("a bad row"))
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("DEBUG", "tick failed: it did not answer gateway-wakes"), ("WARNING", "tick failed: a bad row")]


def test_a_link_where_a_sent_file_goes_is_not_replaced_and_a_private_file_stays_private(homes):
    """Prism 0f67c1070f76, af84e1812cf9: a link made on the moved home where the first home has a file is named,
    not written over; a plugin file only its owner reads on the first home is not readable by others here."""
    first, moved, use = homes
    lane = first / "profiles" / "alpha" / "plugins" / "model-providers" / "lane"
    lane.mkdir(parents=True)
    (lane / "key.py").write_text("private\n", encoding="utf-8")
    (lane / "key.py").chmod(0o600)
    (lane / "run.py").write_text("run\n", encoding="utf-8")
    (lane / "run.py").chmod(0o755)
    assert khf.take(moved, khf.bundle(use(first)))["want"] == {}
    there = moved / "profiles" / "alpha"
    modes = {n: (there / "plugins" / "model-providers" / "lane" / n).stat().st_mode & 0o777 for n in ("key.py", "run.py")}
    assert modes == {"key.py": 0o600, "run.py": 0o755}
    (moved / "own-soul.md").write_text("made here\n", encoding="utf-8")
    (there / "SOUL.md").unlink()
    (there / "SOUL.md").symlink_to(moved / "own-soul.md")
    (first / "profiles" / "alpha" / "SOUL.md").write_text("changed\n", encoding="utf-8")
    assert "is a link on this computer" in khf.take(moved, khf.bundle(first))["want"]["profile:alpha"]
    assert (there / "SOUL.md").is_symlink() and (moved / "own-soul.md").read_text(encoding="utf-8") == "made here\n"


def test_what_waited_through_a_long_copy_is_stamped_with_the_time_it_was_staged(homes):
    """Prism 5436fe97f4ec: files staged before a copy that took an hour read as just confirmed when the board was
    taken, and the home placed by them for 300 s more."""
    first, moved, use = homes
    sent = khf.bundle(use(first))
    use(moved)
    khf.take(moved, sent, at=khf.time.time() - 3600)
    assert "over 300 s ago" in khf.fault(moved)
    khf.take(moved, sent)
    assert khf.fault(moved) == ""


def test_a_profile_directory_is_never_there_without_its_mark(homes, monkeypatch):
    """Reader F4: the home died between making the directory and writing its mark. Every later send refused the
    directory as this computer's own, and the home placed nothing for ever."""
    first, moved, use = homes
    sent = khf.bundle(use(first))
    use(moved)
    rename = khf.os.rename

    def dies_before_the_directory_is_in_place(src, dst):
        if Path(dst).name == "alpha":
            raise KeyboardInterrupt
        return rename(src, dst)
    with monkeypatch.context() as patched:
        patched.setattr(khf.os, "rename", dies_before_the_directory_is_in_place)
        with pytest.raises(KeyboardInterrupt):
            khf.take(moved, sent)
    assert not (moved / "profiles" / "alpha").exists()
    assert khf.take(moved, sent)["want"] == {}
    assert (moved / "profiles" / "alpha" / khf.MARK).is_file() and (moved / "profiles" / "alpha" / "SOUL.md").is_file()


def test_a_send_that_died_half_way_is_finished_by_the_next(homes, monkeypatch):
    first, moved, use = homes
    sent = khf.bundle(use(first))
    use(moved)
    write = khf._write

    def dies_at_the_env(path, data, mode=0o644):
        if path.name == ".env":
            raise KeyboardInterrupt
        return write(path, data, mode)
    with monkeypatch.context() as patched:
        patched.setattr(khf, "_write", dies_at_the_env)
        with pytest.raises(KeyboardInterrupt):
            khf.take(moved, sent)
    assert khf.take(moved, sent)["want"] == {}
    assert (moved / "profiles" / "alpha" / "SOUL.md").read_text(encoding="utf-8") == "alpha's soul\n"


def test_a_file_the_moved_home_made_is_not_written_over_by_one_of_the_same_name(homes):
    """Reader R2: the first home later got a file of the name of one the moved home had made itself."""
    first, moved, use = homes
    assert khf.take(moved, khf.bundle(use(first)))["want"] == {}
    own = moved / "profiles" / "alpha" / "plugins" / "model-providers" / "notes.py"
    own.parent.mkdir(parents=True)
    own.write_text("made on the moved home\n", encoding="utf-8")
    theirs = first / "profiles" / "alpha" / "plugins" / "model-providers" / "notes.py"
    theirs.parent.mkdir(parents=True)
    theirs.write_text("from the first home\n", encoding="utf-8")
    want = khf.take(moved, khf.bundle(use(first)))["want"]
    assert "a file this computer made itself" in want["profile:alpha"]
    assert own.read_text(encoding="utf-8") == "made on the moved home\n"
    theirs.unlink()
    assert khf.take(moved, khf.bundle(use(first)))["want"] == {}
    assert own.read_text(encoding="utf-8") == "made on the moved home\n"
