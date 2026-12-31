"""The skin watcher reads a home's config only after a config file changed on disk, and still repaints at once."""
from __future__ import annotations

import os
from collections import Counter
from pathlib import Path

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


def _run_watcher_until(server, monkeypatch, ticks, watched_changes=lambda: None):
    """The watcher thread's own loop for *ticks* passes; True when it was still running at the last one."""
    from types import SimpleNamespace

    loops, slept = [], []

    class Done(BaseException):
        pass

    def sleep(_seconds):
        slept.append(1)
        if len(slept) > ticks:
            raise Done

    monkeypatch.setattr(server, "_skin_watcher_started", False)
    monkeypatch.setattr(server, "_broadcast_watched_changes", watched_changes)
    monkeypatch.setattr(server, "_wake_room_drivers", lambda: None)
    monkeypatch.setattr(server.time, "sleep", sleep)
    monkeypatch.setattr(server.threading, "Thread",
                        lambda target, **_k: SimpleNamespace(start=lambda: loops.append(target)))
    server._ensure_skin_watcher()
    try:
        loops[0]()
    except Done:
        return True
    except SystemExit:
        return False


def test_an_unavailable_root_config_does_not_end_the_watcher_thread(watched, monkeypatch):
    """The outage is a SystemExit: it passed both guards and every push of the process stopped for good."""
    from hermes_cli import config_effective
    from hermes_cli.config_backend import ConfigBackendUnavailable

    server, root, peer, _reads, _snapshots = watched
    real = config_effective.load_user_config_raw_last_good

    def outage(path, **kw):
        if path.parent == root:
            raise ConfigBackendUnavailable("the plane refuses the root profile's config")
        return real(path, **kw)

    monkeypatch.setattr(config_effective, "load_user_config_raw_last_good", outage)
    _write(root / "profiles" / "work", "mono")
    assert _run_watcher_until(server, monkeypatch, 3)
    assert peer.skins == [("work", "mono")]  # and the pass went on to the other homes


def test_one_homes_unavailable_config_costs_only_that_home(watched, monkeypatch):
    from hermes_cli.config_backend import ConfigBackendUnavailable

    server, root, peer, _reads, _snapshots = watched
    real = server._load_cfg

    def load():
        if server._active_config_path().parent.name == "argus":
            raise ConfigBackendUnavailable("no config for argus")
        return real()

    monkeypatch.setattr(server, "_load_cfg", load)
    for name in NAMES:
        _write(root / "profiles" / name, "mono")
    assert _run_watcher_until(server, monkeypatch, 3)
    assert peer.skins == [("work", "mono")]


@pytest.mark.parametrize("fails_in", ["signature", "payload", "approval poll"])
def test_an_outage_in_another_watch_does_not_end_the_watcher_thread(watched, monkeypatch, fails_in):
    """The pet probe and the approval-mode poll read config on the same thread; the watches after them still run."""
    from hermes_cli.config_backend import ConfigBackendUnavailable

    server, _root, _peer, _reads, _snapshots = watched
    ran = []

    def outage(*_a):
        raise ConfigBackendUnavailable("no config for the launch home")

    signature = outage if fails_in == "signature" else lambda: object()
    monkeypatch.setattr(server, "_CHANGE_WATCHES", {
        "pet.changed": (0.0, signature, outage if fails_in == "payload" else dict),
        "cron.changed": (0.0, lambda: ran.append(1), dict)})
    for name in ("_change_sigs", "_change_checked_at", "_change_broadcast_at", "_change_backoff"):
        monkeypatch.setattr(server, name, {})
    monkeypatch.setattr(server, "_push_approval_mode_changes", outage if fails_in == "approval poll" else lambda: None)
    assert _run_watcher_until(server, monkeypatch, 3, server._broadcast_watched_changes)
    assert len(ran) == 3


def test_one_profiles_outage_does_not_hide_the_others_approval_mode(monkeypatch):
    from types import SimpleNamespace

    from gateway import session_approval_mode, session_authorities
    from hermes_cli import config_backend

    def version(path):
        if path.parent.name == "argus":
            raise config_backend.ConfigBackendUnavailable("no config for argus")
        return 1

    monkeypatch.setattr(session_approval_mode, "_seen", {})
    monkeypatch.setattr(session_authorities, "serving_authorities",
                        lambda _runner: [SimpleNamespace(profile_id=f"/homes/{name}") for name in NAMES])
    monkeypatch.setattr(config_backend, "config_cache_version_or_none", version)
    monkeypatch.setattr(session_approval_mode, "profile_approval_mode", lambda _authority: "smart")
    session_approval_mode.poll_approval_modes(None)
    assert session_approval_mode._seen == {"/homes/work": (1, "smart")}


def test_an_outage_at_the_first_look_still_starts_the_watcher(watched, monkeypatch):
    from hermes_cli.config_backend import ConfigBackendUnavailable

    server, root, peer, _reads, _snapshots = watched
    real, calls = server._skin_sig, []

    def first_fails():
        calls.append(1)
        if len(calls) == 1:
            raise ConfigBackendUnavailable("not yet")
        return real()

    monkeypatch.setattr(server, "_skin_sig", first_fails)
    _write(root / "profiles" / "work", "mono")
    assert _run_watcher_until(server, monkeypatch, 2)
    assert ("work", "mono") in peer.skins


@pytest.mark.parametrize("name, tag", [("work", "work"), ("", "default")])
def test_a_repaint_whose_config_read_met_an_outage_goes_out_on_the_next_pass(watched, monkeypatch, name, tag):
    from hermes_cli.config_backend import ConfigBackendUnavailable

    server, root, peer, _reads, _snapshots = watched
    real = server.resolve_skin

    def outage():
        raise ConfigBackendUnavailable("the second read of the pass")

    _write(root / "profiles" / name if name else root, "mono")
    monkeypatch.setattr(server, "resolve_skin", outage)
    server._broadcast_skin_if_changed()
    assert peer.skins == []
    monkeypatch.setattr(server, "resolve_skin", real)
    server._broadcast_skin_if_changed()
    assert peer.skins == [(tag, "mono")]


def test_a_read_that_failed_after_another_reader_got_the_file_is_not_kept(watched, monkeypatch):
    from hermes_cli import config_effective

    server, root, peer, _reads, _snapshots = watched
    work = root / "profiles" / "work"
    _write(work, "mono", "x:\n  key: ${OWN_KEY}\n")
    server._under_home(str(work), server._load_cfg)  # another reader, of this version of the file
    real = config_effective.load_user_config_effective

    def fails(*_a, **_k):
        raise RuntimeError("env refs could not be checked")

    monkeypatch.setattr(config_effective, "load_user_config_effective", fails)
    server._broadcast_skin_if_changed()
    monkeypatch.setattr(config_effective, "load_user_config_effective", real)
    peer.skins.clear()
    server._broadcast_skin_if_changed()
    assert ("work", "mono") in peer.skins


def test_ignored_user_configs_are_not_opened(watched, monkeypatch):
    """``--ignore-user-config``: the skin comes from the managed layer alone, as every effective read takes it."""
    from hermes_cli import config, config_effective

    server, root, _peer, _reads, _snapshots = watched
    monkeypatch.setenv("HERMES_IGNORE_USER_CONFIG", "1")
    touched = []
    monkeypatch.setattr(config, "_load_config_cache_sig", lambda path, **_k: touched.append(path) or (None, None))
    monkeypatch.setattr(config_effective, "load_user_config_raw_last_good", lambda path, **_k: touched.append(path) or {})
    server._broadcast_skin_if_changed()
    assert touched == []
    assert server._under_home(str(root / "profiles" / "work"), server._skin_sig)[0] == "default"


def test_a_home_no_longer_served_is_dropped(watched):
    server, root, _peer, reads, _snapshots = watched
    assert {Path(path).parent.name for path in server._skin_name_by_config} == {"root", *NAMES}
    server._served_profile_homes.discard(root / "profiles" / "argus")
    server._broadcast_skin_if_changed()
    assert {Path(path).parent.name for path in server._skin_name_by_config} == {"root", "work"}
    assert reads == {}  # the homes still served keep theirs
