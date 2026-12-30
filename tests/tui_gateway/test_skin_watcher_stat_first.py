"""The skin watcher reads a home's config only after a config file changed on disk, and still repaints at once."""
from __future__ import annotations

import os
from collections import Counter

import pytest

PASSES = 1200  # ten minutes of 0.5 s ticks
NAMES = ("argus", "work")


class _Peer:
    host_scoped = True

    def __init__(self):
        self.skins: list[tuple[str, str]] = []

    def write(self, obj):
        if obj["params"]["type"] == "skin.changed":
            payload = obj["params"]["payload"]
            self.skins.append((payload["profile"], payload["name"]))
        return True

    def close(self):
        pass


def _write(home, skin, extra=""):
    tmp = home / "config.yaml.tmp"
    tmp.write_text(f"display:\n  skin: {skin}\n{extra}", encoding="utf-8")
    os.replace(tmp, home / "config.yaml")


@pytest.fixture
def watched(tmp_path, monkeypatch):
    """(server, root, reads, snapshots): two served profiles whose configs hold a ``${VAR}``, one host tab."""
    from agent import secret_scope
    from tui_gateway import server
    from hermes_cli import secret_snapshot

    root = tmp_path / "root"
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr("utils.files.RACY_MTIME_WINDOW_NS", 0)  # files this test wrote count as settled
    for name in NAMES:
        home = root / "profiles" / name
        home.mkdir(parents=True)
        (home / ".env").write_text("OWN_KEY=1\n")
        _write(home, "ares", "x:\n  key: ${OWN_KEY}\n")
    _write(root, "default")
    monkeypatch.setattr(server, "_hermes_home", root)
    monkeypatch.setattr(server, "_served_profile_homes", {root / "profiles" / name for name in NAMES})
    monkeypatch.setattr(server, "_last_skin_sig", None)
    monkeypatch.setattr(server, "_skin_sig_by_home", {})
    monkeypatch.setattr(server, "_skin_name_by_config", {}, raising=False)
    was_multiplex = secret_scope.is_multiplex_active()
    secret_scope.set_multiplex_active(True)

    reads, snapshots = Counter(), Counter()
    real_load, real_count = server._load_cfg, secret_snapshot._count
    monkeypatch.setattr(server, "_load_cfg",
                        lambda: reads.update([server._active_config_path().parent.name]) or real_load())
    monkeypatch.setattr(secret_snapshot, "_count",
                        lambda home, *a: snapshots.update([home.name]) or real_count(home, *a))
    peer = _Peer()
    server.register_live_transport(peer)
    server._broadcast_skin_if_changed()  # first sight
    peer.skins.clear(), reads.clear(), snapshots.clear()
    yield server, root, peer, reads, snapshots
    server.unregister_live_transport(peer)
    secret_scope.set_multiplex_active(was_multiplex)


def test_ten_idle_minutes_read_no_config_and_ask_for_no_secrets(watched):
    server, _root, peer, reads, snapshots = watched
    for _ in range(PASSES):
        server._broadcast_skin_if_changed()
    print(f"600 s idle, stat first: config reads {dict(reads)}, secret snapshots {dict(snapshots)}")
    assert (reads, snapshots, peer.skins) == ({}, {}, [])


def test_the_off_switch_reads_every_config_on_every_pass_and_needs_no_restart(watched):
    server, root, _peer, reads, snapshots = watched
    _write(root, "default", "gateway:\n  skin_watch_stat_first: false\n")
    for _ in range(PASSES):
        server._broadcast_skin_if_changed()
    print(f"600 s idle, switch off: config reads {dict(reads)}, secret snapshots {dict(snapshots)}")
    assert reads == {"root": PASSES, "argus": PASSES, "work": PASSES}
    assert snapshots == {"argus": PASSES, "work": PASSES}

    _write(root, "default")
    server._broadcast_skin_if_changed()
    reads.clear()
    server._broadcast_skin_if_changed()
    assert reads == {}


def test_a_skin_written_by_another_process_goes_out_within_one_second(watched, monkeypatch):
    """The watcher's own loop, on a clock that only its sleeps move."""
    from types import SimpleNamespace

    server, root, peer, reads, _snapshots = watched
    clock, seen_at, loops = [0.0], {}, []

    def sleep(seconds):
        for repaint in peer.skins:
            seen_at.setdefault(repaint, clock[0])
        if clock[0] >= 5:
            raise SystemExit
        if clock[0] == 2:
            _write(root / "profiles" / "work", "mono")
        if clock[0] == 3:
            _write(root, "slate")
        clock[0] += seconds

    monkeypatch.setattr(server, "_skin_watcher_started", False)
    monkeypatch.setattr(server, "_broadcast_watched_changes", lambda: None)
    monkeypatch.setattr(server, "_wake_room_drivers", lambda: None)
    monkeypatch.setattr(server.time, "sleep", sleep)
    monkeypatch.setattr(server.threading, "Thread",
                        lambda target, **_k: SimpleNamespace(start=lambda: loops.append(target)))
    server._ensure_skin_watcher()
    with pytest.raises(SystemExit):
        loops[0]()

    assert peer.skins == [("work", "mono"), ("default", "slate")]
    assert seen_at[("work", "mono")] - 2 <= 1 and seen_at[("default", "slate")] - 3 <= 1
    assert reads["argus"] == 0  # another home's change reads only that home


def test_a_managed_skin_change_repaints(watched, tmp_path, monkeypatch):
    server, _root, peer, _reads, _snapshots = watched
    managed = tmp_path / "managed"
    managed.mkdir()
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    server._broadcast_skin_if_changed()
    _write(managed, "mono")
    server._broadcast_skin_if_changed()
    assert sorted(peer.skins) == [("argus", "mono"), ("default", "mono"), ("work", "mono")]


def test_a_skin_written_as_a_variable_follows_the_variable(watched):
    """Its value moves with the ``.env``, not with the config file."""
    server, root, peer, _reads, _snapshots = watched
    work = root / "profiles" / "work"
    (work / ".env").write_text("OWN_KEY=1\nMY_SKIN=ares\n")
    _write(work, "${MY_SKIN}")
    server._broadcast_skin_if_changed()
    peer.skins.clear()
    (work / ".env").write_text("OWN_KEY=1\nMY_SKIN=mono\n")
    server._broadcast_skin_if_changed()
    assert peer.skins == [("work", "mono")]


def test_a_failed_read_is_not_kept(watched, monkeypatch):
    """A config that could not be read for a moment (no file changes when it can be again) is read on the next pass."""
    from hermes_cli import config_effective

    server, root, peer, _reads, _snapshots = watched
    real = config_effective.read_config_doc

    def fails(path):
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(config_effective, "read_config_doc", fails)
    _write(root / "profiles" / "work", "mono")
    server._broadcast_skin_if_changed()
    assert peer.skins == []  # the last good copy still says ares
    monkeypatch.setattr(config_effective, "read_config_doc", real)
    server._broadcast_skin_if_changed()
    assert peer.skins == [("work", "mono")]
