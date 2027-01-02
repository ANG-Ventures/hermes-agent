"""A Duet amount known only after its turn ended goes on that turn's row, once (t_249ff479)."""
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agent import duet_receipt as dr

SEAT, ROOM = "sub-vps-17", "chan_01isA4Ko"


def _step(n, spent="", room=ROOM):
    msg = "%032x" % n
    return dr.parse({dr.SPENT: spent, dr.SEAT: SEAT, dr.CHANNEL: room, dr.MESSAGE: msg,
                     dr.BASIS: "session" if spent else "turn"}, "chatcmpl-" + msg)


def _late(n, usd, room=ROOM):
    return {"seat": SEAT, "channel": room, "message": "%032x" % n, "spentUsd": usd}


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """(end a turn, read its row, sweep, the shim's owed rows by turn). The shim answers as claude-pool late_spend does."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    import plugins.blackbox as bb
    from plugins.blackbox import duet_late, store

    owed: dict = {}

    class Shim(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            turn = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["turn"]
            told = owed.get(turn, [])
            out = json.dumps(told if isinstance(told, dict) else {"pending": False, "rows": told}).encode()
            self.send_response(owed.get("status", {}).get(turn, 200) if self.path == "/v1/duet/late-spend" else 404)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Shim)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/v1" % srv.server_address[1]
    monkeypatch.setattr(dr, "_shim_url", url)
    monkeypatch.setattr(bb, "_config", lambda: {"enabled": True, "alerts_enabled": False})
    monkeypatch.setattr(duet_late, "EVERY_S", 0.05)

    def end(turn_id, *receipts, **kw):
        calls = [{"provider": "claude-duet", "model": "fable-t", "duet_receipt": r} for r in receipts]
        bb._on_session_end(session_id="s", model="fable-t", provider="claude-duet", platform="discord", turn_id=turn_id,
                           turn_usage={"calls": calls, "api_calls": len(calls)}, **kw)

    def row(turn_id):
        r = store.get_turn(turn_id)
        return r["cost_status"], r["cost_usd"]
    try:
        yield end, row, lambda: duet_late.sweep(url), owed
    finally:
        with duet_late._lock:   # no watcher outlives its test
            duet_late._watching.update(dict.fromkeys(duet_late._watching, 0.0))
        _until(lambda: duet_late._watching, {})
        srv.shutdown()
        srv.server_close()


def _until(check, want):
    end = time.monotonic() + 10
    while check() != want and time.monotonic() < end:
        time.sleep(0.02)
    assert check() == want


def test_a_late_amount_is_booked_once_on_the_turn_that_opened_the_call(ledger):
    end, row, sweep, owed = ledger
    end("t1", _step(1), _step(2), _step(3))
    assert row("t1") == ("unknown", None)
    owed["t1"] = [_late(3, 4.2372)]
    _until(lambda: row("t1"), ("estimated", pytest.approx(4.2372)))   # by the watcher the turn's end started
    sweep()
    from plugins.blackbox import duet_late
    assert duet_late.book("t1", owed["t1"]) == 0.0   # the shim's answer again, as after a lost one
    assert row("t1") == ("estimated", pytest.approx(4.2372))


def test_a_turn_that_ends_right_after_a_sweep_is_still_asked_about(ledger, monkeypatch):   # Prism 5c4cfd78b712
    """t2 ends as the watcher first lets go of the lock after a sweep that found t1 settled and nothing pending."""
    from plugins.blackbox import duet_late
    end, row, sweep, owed = ledger
    owed["t2"] = [_late(2, 4.2372)]
    swept, ending, ended = threading.Event(), threading.Event(), threading.Event()
    real, lock = duet_late.sweep, threading.Lock()

    def once(url):
        try:
            return real(url)
        finally:
            swept.set()

    class Lock:
        def __enter__(self):
            lock.acquire()

        def __exit__(self, *exc):
            lock.release()
            if swept.is_set() and not ending.is_set() and threading.current_thread().name == "blackbox-duet-late":
                ending.set()   # t2's own end takes this lock too
                end("t2", _step(2))
                ended.set()   # only now does t2 have a row
    monkeypatch.setattr(duet_late, "sweep", once)
    monkeypatch.setattr(duet_late, "_lock", Lock())
    end("t1", _step(1, "1.0"))
    _until(ended.is_set, True)
    _until(lambda: row("t2"), ("estimated", pytest.approx(4.2372)))


def test_the_next_turns_final_in_the_same_room_is_not_counted_twice(ledger):
    end, row, sweep, owed = ledger
    end("t1", _step(1))
    owed["t1"] = [_late(1, 4.2372)]
    end("t2", _step(2), _step(3, "0.6475"))
    sweep()
    assert row("t1") == ("estimated", pytest.approx(4.2372)) and row("t2") == ("estimated", pytest.approx(0.6475))


def test_a_still_running_step_inside_its_turn_is_unchanged(ledger):
    end, row, sweep, owed = ledger
    end("t1", _step(1), _step(2), _step(3, "1.3376"))   # its final carries the still_running amount
    sweep()
    assert row("t1") == ("estimated", pytest.approx(1.3376))


def test_a_turn_interrupted_before_its_first_answer_gets_its_amount(ledger):
    end, row, sweep, owed = ledger
    end("t1", interrupted=True)
    assert row("t1") == ("included", 0.0)
    owed["t1"] = [_late(1, 5.8379)]
    sweep()
    assert row("t1") == ("estimated", pytest.approx(5.8379))


def test_what_is_still_unknown_keeps_the_turn_partial(ledger):
    end, row, sweep, owed = ledger
    end("t1", _step(1), _step(2, room="chan_other"))
    owed["t1"] = [_late(1, 2.0), {"seat": SEAT, "channel": "bad", "message": "x", "spentUsd": 9}]
    sweep()
    assert row("t1") == ("partial", pytest.approx(2.0))


@pytest.fixture
def no_watcher(ledger, monkeypatch):
    """The ledger with sweeps made by the test alone."""
    from plugins.blackbox import duet_late
    monkeypatch.setattr(duet_late, "watch", lambda record: None)
    return ledger


def test_nothing_is_booked_while_the_shim_says_more_may_come(no_watcher):   # Prism af5e74ec1f04
    end, row, sweep, owed = no_watcher
    end("t1", _step(1), _step(2, room="chan_other"))
    owed["t1"] = {"pending": True, "rows": [_late(1, 2.0)]}
    sweep()
    assert row("t1") == ("unknown", None)
    owed["t1"] = {"pending": False, "rows": [_late(1, 2.0), _late(2, 0.5, "chan_other")]}
    sweep()
    sweep()
    assert row("t1") == ("estimated", pytest.approx(2.5))


def test_one_turn_that_fails_does_not_stop_the_others(no_watcher, caplog):   # Prism 7fe1eec2f4ee
    from plugins.blackbox import store
    end, row, sweep, owed = no_watcher
    for i, t in enumerate(("bad-row", "bad-answer", "refused", "good"), 1):
        end(t, _step(i))
        owed[t] = [_late(i, 1.5)]
    with store._connect() as conn:
        conn.execute("UPDATE turns SET cost_receipts_json = '{torn' WHERE turn_id = 'bad-row'")
    owed["bad-answer"] = [dict(_late(2, 1.5), seat=["x"], message=None), {"spentUsd": {}}]
    owed["status"] = {"refused": 400}
    with caplog.at_level(logging.WARNING, logger="plugins.blackbox.duet_late"):
        sweep()
    assert row("good") == ("estimated", pytest.approx(1.5)) and row("refused") == ("unknown", None)
    assert "bad-row" in caplog.text


@pytest.mark.parametrize("gone", ["verb", "shim"])
def test_a_missing_verb_or_shim_ends_the_sweep(no_watcher, gone):
    from plugins.blackbox import duet_late
    end, row, sweep, owed = no_watcher
    end("t1", _step(1))
    end("t2", _step(2))
    asked = []
    real = duet_late._ask
    url = dr.shim_url().replace("/v1", "/old") if gone == "verb" else "http://127.0.0.1:1/v1"
    with pytest.MonkeyPatch.context() as m:
        m.setattr(duet_late, "_ask", lambda u, t: asked.append(t) or real(u, t))
        with pytest.raises(OSError):
            duet_late.sweep(url)
    assert len(asked) == 1


@pytest.mark.parametrize("exc, level", [(ConnectionRefusedError("down"), logging.DEBUG),
                                        (ValueError("torn"), logging.WARNING)])
def test_only_a_shim_that_is_away_is_a_quiet_failure(ledger, monkeypatch, caplog, exc, level):   # Prism 6f71c953e376
    from plugins.blackbox import duet_late

    def sweep(url):
        raise exc
    monkeypatch.setattr(duet_late, "sweep", sweep)
    with caplog.at_level(logging.DEBUG, logger="plugins.blackbox.duet_late"):
        ledger[0]("t1", _step(1))
        _until(lambda: bool(caplog.records), True)
    rec = next(r for r in caplog.records if r.name == "plugins.blackbox.duet_late")
    assert rec.levelno == level and bool(rec.exc_info) == (level == logging.WARNING)


def test_a_settled_turn_that_left_a_later_call_open_gets_that_amount_too(no_watcher):   # Prism 66089f919391
    from plugins.blackbox import duet_late, store
    end, row, sweep, owed = no_watcher
    for t in ("t1", "old"):
        end(t, _step(1), _step(2, "1.0"))
        assert row(t) == ("estimated", pytest.approx(1.0))
        owed[t] = [_late(3, 0.5)]
    with store._connect() as conn:
        conn.execute("UPDATE turns SET ts_end = ts_end - ? WHERE turn_id = 'old'", (duet_late.WATCH_S + 60,))
        conn.execute("INSERT INTO turn_api_calls (turn_id, seq, provider) VALUES ('t1', 99, 'openrouter')")
    sweep()
    sweep()
    assert row("t1") == ("estimated", pytest.approx(1.5))   # another provider's calls were priced already
    assert row("old") == ("estimated", pytest.approx(1.0))


def _reasons(turn_id):
    from plugins.blackbox import store
    return [r["reason"] for r in json.loads(store.get_turn(turn_id)["cost_receipts_json"])]


def _ended_long_ago(*turns):
    """Each turn ended past WATCH_S; the first one given is the oldest."""
    from plugins.blackbox import duet_late, store
    with store._connect() as conn:
        for n, t in enumerate(turns):
            at = time.time() - duet_late.WATCH_S - 600 + n
            conn.execute("UPDATE turns SET ts_start = ?, ts_end = ? WHERE turn_id = ?", (at, at, t))


def _repeat(n, usd):
    msg = "%032x" % n
    return dr.parse({dr.SPENT: usd, dr.SEAT: SEAT, dr.CHANNEL: ROOM, dr.MESSAGE: msg, dr.REPEAT: "1"}, "chatcmpl-" + msg)


def test_an_amount_another_hosts_shim_holds_is_found(no_watcher, monkeypatch):   # t_a2386618
    """The door answers with one host's shim; the turn ran on another one, which refuses any Host but the door's."""
    import plugins.blackbox as bb
    end, row, sweep, owed = no_watcher
    door, hosts = dr.shim_url().split("/")[2], []

    class Other(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            hosts.append(self.headers["Host"])
            out = json.dumps({"pending": False, "rows": [_late(2, 2.5)]}).encode()
            self.send_response(200 if self.headers["Host"] == door else 403)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Other)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(bb, "_config", lambda: {"enabled": True, "alerts_enabled": False, "duet_late_urls": [
        "http://127.0.0.1:%d/v1" % srv.server_address[1], "http://shim.example/v1"]})
    try:
        end("t1", _step(1), _step(2))
        sweep()
        assert row("t1") == ("estimated", pytest.approx(2.5)) and hosts == [door]   # the one off this machine is not asked
    finally:
        srv.shutdown()
        srv.server_close()


def test_a_shim_that_is_away_leaves_the_turn_open(no_watcher, monkeypatch):
    import plugins.blackbox as bb
    end, row, sweep, owed = no_watcher
    end("t1", _step(1))
    _ended_long_ago("t1")
    urls = ["http://127.0.0.1:1/v1"]
    monkeypatch.setattr(bb, "_config", lambda: {"enabled": True, "duet_late_urls": urls})
    sweep()
    assert _reasons("t1") == [dr.CARRIED]
    urls.clear()
    sweep()
    assert _reasons("t1") == ["never_reported"]


def test_an_amount_only_a_repeated_answer_brought_is_booked_once(no_watcher):
    end, row, sweep, owed = no_watcher
    end("lost", _step(1), _repeat(2, "2.0895"))
    end("had", _step(3, "1.0"))
    end("copy", _repeat(3, "1.0"))   # turn "had" has this one
    sweep()
    assert row("lost") == ("unknown", None)   # its shim may still say more
    _ended_long_ago("had", "lost", "copy")
    sweep()
    sweep()
    assert row("lost") == ("estimated", pytest.approx(2.0895))
    assert row("copy") == ("unknown", None) and _reasons("copy") == ["repeat"]


def test_a_step_with_no_amount_says_why(no_watcher):
    end, row, sweep, owed = no_watcher
    end("cut", _step(1), _step(2, room="chan_lost"))
    end("next", _step(3, "1.5"))   # the same room: this amount has step 1's cost too
    _ended_long_ago("cut", "next")
    sweep()
    assert row("cut") == ("unknown", None) and _reasons("cut") == ["in_later_turn", "never_reported"]
    owed["cut"] = [_late(4, 0.5, "chan_lost")]   # known after all
    sweep()
    assert row("cut") == ("partial", pytest.approx(0.5)) and _reasons("cut") == ["in_later_turn", dr.CARRIED, None]


def _home(root, name):
    """A live profile's home."""
    home = root / "profiles" / name
    home.mkdir(parents=True)
    (home / "config.yaml").write_text("{}")
    return home


def _rows(home):
    from plugins.blackbox import store
    with store._connect(home / "blackbox" / "turns.db") as conn:
        return [tuple(r) for r in conn.execute("SELECT turn_id, cost_status, round(cost_usd, 4) FROM turns ORDER BY 1")]


def _in(home, monkeypatch, end, **turns):
    """Turns in ``home``'s ledger that ended past WATCH_S."""
    with monkeypatch.context() as there:
        there.setenv("HERMES_HOME", str(home))
        for turn_id, receipt in turns.items():
            end(turn_id, receipt)
        _ended_long_ago(*turns)


@pytest.fixture
def tick(monkeypatch):
    """The dispatcher's tick, with the hook as the plugin registers it."""
    import plugins.blackbox as bb
    from plugins.blackbox import duet_late
    from hermes_cli import kanban_db as kb
    from hermes_cli.plugins import get_plugin_manager
    monkeypatch.setattr(duet_late, "_profiles_due", 0.0)
    hooks = {}

    class Ctx:
        def register_hook(self, name, fn):
            hooks[name] = [fn]

        def __getattr__(self, name):
            return lambda *a, **kw: None
    bb.register(Ctx())
    monkeypatch.setattr(get_plugin_manager(), "_hooks", hooks)
    return lambda **kw: kb._fire_dispatch_tick_hook(kb.DispatchResult(), board="default", **kw)


def test_a_worker_turn_that_came_home_gets_its_late_amount_with_no_duet_turn_here(
        no_watcher, tick, tmp_path, monkeypatch):   # Prism 9969398e9dd4
    """The worker's process is gone, and its turn came home long after it ended. This process dialed no shim. One ledger
    that cannot be read does not keep the others back. (t_738fa86f: $60.39 on 2026-12-31)"""
    from types import SimpleNamespace

    from plugins.blackbox import duet_late, move, store
    end, row, sweep, owed = no_watcher
    profile, run = _home(tmp_path, "daedalus"), tmp_path / "run" / "profiles" / "daedalus"
    _in(run, monkeypatch, end, unsettled=_step(1), settled=_step(2, "1.0"))
    with monkeypatch.context() as there:
        there.setenv("HERMES_HOME", str(profile))
        assert move.take(move.pack(run), "pool-1") == 2
    torn = _home(tmp_path, "a-torn-one") / "blackbox" / "turns.db"
    torn.parent.mkdir()
    torn.write_bytes(b"no database" * 99)
    owed.update(unsettled=[_late(1, 4.2372)], settled=[_late(3, 0.5)])
    url = dr.shim_url()
    monkeypatch.setattr(dr, "_shim_url", None)
    monkeypatch.setattr(duet_late, "get_provider_profile", lambda name: SimpleNamespace(base_url=url))
    before = _rows(profile)
    tick(dry_run=True)
    assert duet_late._profiles_due == 0.0 and _rows(profile) == before
    tick()
    want = [("settled", "estimated", 1.5), ("unsettled", "estimated", 4.2372)]
    _until(lambda: _rows(profile), want)
    duet_late.sweep_profiles(url)     # once: the shim gives the same amounts again
    assert _rows(profile) == want
    assert store.get_turn("unsettled") is None


def test_the_dispatchers_ticks_start_one_pass_each_ten_minutes(no_watcher, tick, monkeypatch):
    from plugins.blackbox import duet_late
    passes = []
    monkeypatch.setattr(duet_late, "sweep_profiles", passes.append)
    tick()
    tick()
    _until(lambda: len(passes), 1)
    monkeypatch.setattr(duet_late, "_profiles_due", time.monotonic())
    tick()
    _until(lambda: len(passes), 2)


def test_a_settled_worker_turn_of_this_homes_own_ledger_is_asked_about(no_watcher):   # Prism 5729ce04624c
    from plugins.blackbox import duet_late, store
    end, row, sweep, owed = no_watcher
    for t in ("worker", "chat"):
        end(t, _step(1, "1.0"))
        owed[t] = [_late(3, 0.5)]
    _ended_long_ago("worker", "chat")
    with store._connect() as conn:
        conn.execute("UPDATE turns SET placement_host = 'pool-1' WHERE turn_id = 'worker'")
    for _ in range(2):
        duet_late.sweep_profiles(dr.shim_url())
        assert row("worker") == ("estimated", pytest.approx(1.5))
        assert row("chat") == ("estimated", pytest.approx(1.0))   # its own process watched it


def test_one_pass_waits_once_for_a_shim_that_is_away(no_watcher, tmp_path, monkeypatch):   # Prism a78c588be302
    from plugins.blackbox import duet_late
    import plugins.blackbox as bb
    end, row, sweep, owed = no_watcher
    homes = [_home(tmp_path, name) for name in ("one", "two", "three")]
    for n, home in enumerate(homes):
        _in(home, monkeypatch, end, **{"t%d" % n: _step(n)})
    gone = "http://127.0.0.1:1/v1"
    monkeypatch.setattr(bb, "_config", lambda: {"enabled": True, "duet_late_urls": [gone]})
    real, asked = duet_late._ask, []
    monkeypatch.setattr(duet_late, "_ask", lambda url, *a: asked.append(url) or real(url, *a))
    duet_late.sweep_profiles(dr.shim_url())
    assert asked.count(gone) == 1 and len(asked) == 4
    for home in homes:   # that shim may still have the amount: no turn is closed
        with monkeypatch.context() as there:
            there.setenv("HERMES_HOME", str(home))
            assert _reasons("t%d" % homes.index(home)) == [dr.CARRIED]


def test_one_pass_has_a_time_limit(no_watcher, tmp_path, monkeypatch):   # Prism e08770d33694
    from plugins.blackbox import duet_late
    end, row, sweep, owed = no_watcher
    for n, name in enumerate(("one", "two")):
        _in(_home(tmp_path, name), monkeypatch, end, **{"%s%d" % (name, i): _step(10 * n + i) for i in range(3)})
    clock, asked = [1000.0], []

    def slow(url, turn_id, *a):
        asked.append(turn_id)
        clock[0] += duet_late.PASS_S / 2
        return True, []
    monkeypatch.setattr(duet_late, "_ask", slow)
    with monkeypatch.context() as m:
        m.setattr(duet_late.time, "monotonic", lambda: clock[0])
        duet_late.sweep_profiles(dr.shim_url())
    assert len(asked) == 2


def test_a_removed_profiles_ledger_is_left_alone(no_watcher, tmp_path, monkeypatch):   # Prism 4c38cbc26ffc
    from plugins.blackbox import duet_late
    from hermes_constants import mark_named_profile_deleted
    end, row, sweep, owed = no_watcher
    home = _home(tmp_path, "gone")
    _in(home, monkeypatch, end, t1=_step(1))
    owed["t1"] = [_late(1, 4.2372)]
    mark_named_profile_deleted(home, incomplete=True)   # a delete that was cut off: the files are still there
    duet_late.sweep_profiles(dr.shim_url())
    assert _rows(home) == [("t1", "unknown", None)]
