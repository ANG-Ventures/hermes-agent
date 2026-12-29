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
