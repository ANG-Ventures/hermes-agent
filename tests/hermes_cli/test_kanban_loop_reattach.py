"""A host loop outlives the stub's ssh connection (t_49ce70da): the real stub and the real attach, over a real sshd.

On 2026-12-27 the Mac Studio lost 97 such connections in 25 minutes, each loop was healthy on a healthy host, and
each run was lost with its connection. The connection here goes through a TCP relay that the test freezes: the
packets stop and neither end is told, which is what a host too busy to move them looks like.
"""

from __future__ import annotations

import contextlib
import getpass
import json
import os
import re
import select
import shlex
import signal
import subprocess
import sys
import textwrap
import threading
import time

from unittest import mock

import psutil
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_loop_attach as loop_attach
from hermes_cli import kanban_loop_stub as stub_mod
from hermes_cli.kanban_worker_pool import PoolHost

from tests.tools.test_ssh_keepalive_deadhost import pytestmark as _needs_sshd, relayed_sshd  # noqa: F401
from tests.hermes_cli.test_kanban_loop_host import COMMIT, REPO, _FAKE_LOOP, _events, attach_argv, card  # noqa: F401
from tests.hermes_cli.test_kanban_pause_hold import _no_real_spawn, home  # noqa: F401
from tests.waiting import wait_until

pytestmark = [pytest.mark.platforms("linux"), _needs_sshd, pytest.mark.usefixtures("execution_from_env")]      # the tests read /proc; the macOS scan is `ps`

CUT_SECONDS = 60        # longer than ssh's own patience with a silent peer (ServerAlive 15 s x 3)


def _connect(tmp_path, port, script):
    """``connect`` for :func:`stub_mod.serve`: the product's ssh argv to the sshd behind the relay, where the attach
    starts ``script`` as the loop. Only what makes ssh hermetic is added; the host's home is a directory of the test."""
    host = PoolHost(name="pool-1", ssh_host="127.0.0.1", ssh_user=getpass.getuser(), ssh_port=port, ssh_identity=None,
                    slots=None, capacity_pct=100.0, absence="", profiles=(), state="up", enabled=True, priority=0)
    remote = "exec " + shlex.join(attach_argv(script, tmp_path / "host-home"))
    ssh, *rest = stub_mod.host_ssh_argv(host, remote)
    argv = [ssh, "-F", "/dev/null", "-i", str(tmp_path / "client"), "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=no", "-o", f"UserKnownHostsFile={tmp_path / 'known_hosts'}", *rest]
    assert "ServerAliveInterval=15" in argv and "ServerAliveCountMax=3" in argv
    return lambda: subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE)


def _loop(tmp_path, body):
    script = tmp_path / "loop.py"
    script.write_text(_FAKE_LOOP.replace("@REPO@", repr(str(REPO))) + textwrap.dedent(body), encoding="utf-8")
    return script


def _bare_loop(tmp_path, body):
    """A loop that sets up its own watch: what ends it is the test."""
    script = tmp_path / "loop.py"
    script.write_text(_FAKE_LOOP.replace("@REPO@", repr(str(REPO))).replace("link.watch(on_close=lambda: None)", "")
                      + textwrap.dedent(body), encoding="utf-8")
    return script


def _host_env():
    return {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_KANBAN_", "KANBAN_"))}


BOARD, OTHER_BOARD = os.urandom(6).hex(), os.urandom(6).hex()    # this test process's own: a host finds a run's
#                                                                   processes by its fence, whoever started them


def _run(number, board=BOARD):
    """The fence of a run of the tests' card."""
    return f"{board}-t_0a1b2c3d-{number}"


FENCE = _run(7)


class _Conn(loop_attach.Reader):
    """The stub's end of a connection, by hand. While ``beats`` is on it sends each of the host's stamps back, as the
    stub does: without that proof the host hands this end no request."""

    def __init__(self, proc, beats=True):
        super().__init__(proc.stdout.fileno())
        self.proc, self.beats = proc, beats

    def line(self, wait=None):
        while (line := super().line(wait)) is not None and self.beats and line.startswith(b'{"stamp"'):
            with contextlib.suppress(OSError):
                _send(self.proc, {"beat": json.loads(line)["stamp"]})
        return line


def _send(proc, word):
    proc.stdin.write(json.dumps(word).encode() + b"\n")
    proc.stdin.flush()


def _attached(tmp_path, script, fence=FENCE, patch="", beats=True, **more):
    """A connection as the stub makes it, and this end of it."""
    proc = subprocess.Popen(attach_argv(script, tmp_path / "host-home", patch), stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, env=_host_env())
    _send(proc, {"fence": fence, "req_at": 0, "log_at": 0, "resend": None, **more})
    return proc, _Conn(proc, beats)


def _request(reader):
    """The loop's next request on a connection, past the attach's greeting and the loop's output."""
    while True:
        frame = json.loads(reader.line(60))
        if "log" in frame:
            reader.take(frame["log"])
        elif "at" in frame:
            return json.loads(reader.line(60))


def _to_the_end(proc, reader=None):
    """Read a connection up to the host's word that the loop is gone, answer that all of it is read (only then does
    the host end what is left of the run, prove it dead and remove its files), and return the requests that came
    before and that proof."""
    reader = reader or _Conn(proc)
    asked = []
    while "gone" not in (frame := json.loads(reader.line(60))):
        if "log" in frame:
            reader.take(frame["log"])
        elif "at" in frame:
            asked.append(json.loads(reader.line(60)))
    _send(proc, {"done": True})
    while "dead" not in (frame := json.loads(reader.line(60))):
        pass
    return asked, frame


def _alive(pid):
    """Whether ``pid`` is a process that still runs (one that ended and waits for its parent does not)."""
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def test_a_second_start_for_a_running_loop_attaches_to_it_and_it_finishes_its_work_once(tmp_path):
    """No duplicate loop and no killed loop. The fence is the run's directory: a start that finds it attaches. It
    must not tell that loop to stop on the way in, as the sweep for older loops of the card once did."""
    pids, go, work, stopped = (tmp_path / n for n in ("pids", "go", "work", "stopped"))
    script = _bare_loop(tmp_path, f"""
        import signal, time
        def term(*_):
            open({str(stopped)!r}, "w").close()
            os._exit(7)
        signal.signal(signal.SIGTERM, term)
        link.watch()                                    # the product's: a stop ends this process group
        with open({str(pids)!r}, "a") as f:
            f.write(str(os.getpid()) + "\\n")
        link.request("hello", home="/h", transcript="/h/state.db")
        while not os.path.exists({str(go)!r}):
            time.sleep(0.05)
        with open({str(work)!r}, "a") as f:
            f.write("done\\n")
    """)
    def connection():
        return _attached(tmp_path, script, start={"env": {}, "out": str(tmp_path / "seen.json")})

    first, one = connection()
    try:
        assert _request(one)["op"] == "hello"
        second, two = connection()                              # the same start again
        try:
            assert _request(two) == {"op": "hello", "seq": 1, "fence": FENCE, "home": "/h", "transcript": "/h/state.db"}
            assert first.wait(30) == 0                          # the older connection gave way
            _send(second, {"seq": 1, "answer": None})
            go.touch()
            assert _to_the_end(second, two) == ([], {"dead": True, "proof": "reaper", "log_size": 0})
            assert second.wait(60) == loop_attach.GONE
        finally:
            second.kill()
    finally:
        first.kill()
    assert not stopped.exists()                                 # the second start did not stop the loop it joined
    assert work.read_text(encoding="utf-8") == "done\n"         # which did its work, once
    assert len(pids.read_text(encoding="utf-8").split()) == 1   # one loop, from first start to end


@pytest.mark.slow_test(240, reason="the cut is a real minute: ssh's own patience with a silent peer is 45 s")
def test_a_connection_cut_for_a_minute_costs_a_delay_and_the_run_finishes_once(card, relayed_sshd, capfd):  # health: allow F811 -- pytest fixtures
    tmp_path, port, relay = relayed_sshd
    ready, cut, out, report = (tmp_path / n for n in ("ready", "cut", "seen.json", "report.txt"))
    report.write_text("what the run made\n", encoding="utf-8")
    script = _loop(tmp_path, f"""
        import time
        r.forward_board(link)
        link.request("hello", home="/h", transcript="/h/state.db")
        seen["pid"] = os.getpid()
        seen["attach"] = call("kanban_attach", {{"path": {str(report)!r}}})
        seen["before"] = call("kanban_comment", {{"task_id": {card!r}, "body": "before the cut"}})
        open({str(ready)!r}, "w").close()
        while not os.path.exists({str(cut)!r}):
            time.sleep(0.05)
        asked = time.time()
        seen["during"] = call("kanban_comment", {{"task_id": {card!r}, "body": "asked while the connection was cut"}})
        seen["waited"] = time.time() - asked
        seen["tick"] = json.dumps({{"ok": link.request("tick", progress_at=None) == []}})
        seen["done"] = call("kanban_complete", {{"summary": "done after the cut"}})
        save()
        from hermes_cli import kanban_worker_exit
        kanban_worker_exit.write_exit_status(0, model_turn_completed=True)
    """)

    over = threading.Event()                                    # the run ended: a cut still on is lifted at once

    def cut_it():
        wait_until(ready.exists, timeout=60)
        relay.send_signal(signal.SIGSTOP)
        cut.touch()
        over.wait(CUT_SECONDS)
        relay.send_signal(signal.SIGCONT)

    cutter = threading.Thread(target=cut_it, daemon=True)
    cutter.start()
    start = {"env": {"HERMES_KANBAN_TASK": card}, "out": str(out)}
    began = time.time()
    try:
        code = stub_mod.serve(_connect(tmp_path, port, script), start, stub_mod.Stub(COMMIT))
    finally:
        over.set()
        cutter.join(5)
    log = "".join(capfd.readouterr())
    seen = json.loads(out.read_text(encoding="utf-8"))
    assert code == 0, log[-3000:]
    assert seen["waited"] >= CUT_SECONDS - 1                    # the request sat out the cut; it was not refused
    answers = {k: json.loads(seen[k]) for k in ("attach", "before", "during", "tick", "done")}
    assert all(a.get("ok") is True for a in answers.values()), answers
    with kb.connect_closing() as conn:                          # each write was made once
        assert [c.body for c in kb.list_comments(conn, card)][:2] == [
            "before the cut", "asked while the connection was cut"]
        task = kb.get_task(conn, card)
        assert task.status == "done"
        # the tick after the cut: read from the run, the card's copy is cleared when its run ends (t_27b3ae0c)
        assert kb.list_runs(conn, card)[-1].last_heartbeat_at >= began + CUT_SECONDS - 1
        assert sum(e.kind == "completed" for e in kb.list_events(conn, card)) == 1
    assert _events(card, stub_mod.LOST) == [] and len(_events(card, stub_mod.STARTED)) == 1
    assert len(_events(card, stub_mod.REATTACHED)) == 1
    assert "the loop runs on there" in log


def test_a_loop_that_hears_nothing_from_its_stub_ends_itself_and_what_it_asked_is_never_applied(tmp_path):
    """The loop's own end after 15 minutes without its stub. The request it was waiting on was answered there with
    "not retried": a stub that comes back later is not handed it (the reader saw such a comment written to the board
    after the loop had ended). The host says why the loop ended, and proves the run dead."""
    left = tmp_path / "left"
    script = _bare_loop(tmp_path, f"""
        import subprocess, time
        from hermes_cli import kanban_loop_attach as a
        a.ORPHAN_SECONDS = 5                            # 15 minutes in the product
        link.watch()                                    # the product's end
        with open({str(left)!r}, "w") as f:             # a command the loop left in a session of its own
            f.write(f"{{os.getpid()}} {{subprocess.Popen(['sleep', '600'], start_new_session=True).pid}}")
        try:
            link.request("tool", name="kanban_comment", args={{"body": "asked of a stub that was gone"}})
        except r.LinkClosed:
            time.sleep(60)                              # ended under it
    """)
    first, _one = _attached(tmp_path, script, start={"env": {}, "out": str(tmp_path / "seen.json")})
    first.stdin.close()                                 # the connection ends at once, and for good
    wait_until(lambda: left.exists() and len(left.read_text(encoding="utf-8").split()) == 2, timeout=60)
    assert first.wait(60) == 0                          # the loop is left running, and ends itself:
    loop, command = map(int, left.read_text(encoding="utf-8").split())
    wait_until(lambda: not _alive(loop) and not _alive(command), timeout=60)    # with what it started
    again, reader = _attached(tmp_path, script)
    try:
        asked = []
        while "gone" not in (frame := json.loads(reader.line(60))):
            if "log" in frame:
                reader.take(frame["log"])
            elif "at" in frame:
                asked.append(json.loads(reader.line(60)))
        assert asked == [] and "so it ended itself" in frame["why"]
        _send(again, {"done": True})
        assert json.loads(reader.line(60)) == {"dead": True, "proof": "reaper", "log_size": mock.ANY}
        assert again.wait(60) == loop_attach.GONE
    finally:
        again.kill()
    assert not (tmp_path / "host-home" / ".hermes-worker" / "loops" / FENCE).exists()


def test_a_stub_that_is_told_to_end_tells_its_loop_to_stop_first(card, tmp_path, monkeypatch):  # health: allow F811 -- pytest fixtures
    """The dispatcher's reclaim and timeout end the stub by SIGTERM. The loop no longer ends with the connection, so
    the stub says stop before it goes; :func:`stub_mod._die` is the kill that follows."""
    stopped, died = tmp_path / "stopped", []
    monkeypatch.setattr(stub_mod, "_die", died.append)
    script = _bare_loop(tmp_path, f"""
        import signal
        def term(*_):
            open({str(stopped)!r}, "w").close()
            os._exit(7)
        signal.signal(signal.SIGTERM, term)
        link.watch()                                    # the product's: a stop ends this process group
        link.request("hello", home="/h", transcript="/h/state.db")
        try:
            link.request("tick", progress_at=None)
        except r.LinkClosed:
            signal.pause()                              # ended under it
    """)

    class Told(stub_mod.Stub):
        def on_tick(self, msg):
            raise stub_mod._Stopped(signal.SIGTERM)     # what the signal handler raises, wherever the stub is

    env = _host_env()
    start = {"env": {"HERMES_KANBAN_TASK": card}, "out": str(tmp_path / "seen.json")}
    with pytest.raises(stub_mod._Stopped):
        stub_mod.serve(lambda: subprocess.Popen(attach_argv(script, tmp_path / "host-home"), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                env=env), start, Told(COMMIT))
    wait_until(stopped.exists, timeout=60)
    assert died == [signal.SIGTERM]
    assert _events(card, stub_mod.ENDED) == [{"host": "pool-1", "commit": COMMIT, "how": "dead", "proof": "reaper"}]


def test_a_start_for_a_card_stops_an_older_loop_of_that_card_on_the_host(tmp_path):
    """A run whose stub was killed outright never said stop. The card's next run on the same host does."""
    stopped = tmp_path / "stopped"
    script = _bare_loop(tmp_path, f"""
        import signal
        def term(*_):
            with open({str(stopped)!r}, "a") as f:
                f.write(start["run"] + "\\n")
            os._exit(7)
        signal.signal(signal.SIGTERM, term)
        link.watch()
        try:
            link.request("hello", home="/h", transcript="/h/state.db")
        except r.LinkClosed:
            signal.pause()                              # ended under it
    """)
    def run(fence):
        return _attached(tmp_path, script, fence=fence, start={"env": {}, "out": str(tmp_path / "seen.json"), "run": fence})

    first, reader = run(_run(7))
    try:
        assert _request(reader)["op"] == "hello"        # the first loop is up and has asked
        second, _two = run(_run(8))
        try:
            wait_until(stopped.exists, timeout=60)
            assert stopped.read_text(encoding="utf-8").split() == [_run(7)]     # the older one, and only it
            second.stdin.write(b'{"stop": true}\n')     # the test's own end of the second loop
            second.stdin.flush()
            wait_until(lambda: len(stopped.read_text(encoding="utf-8").split()) == 2, timeout=60)
        finally:
            second.kill()
    finally:
        first.kill()


def test_a_stop_ends_the_loops_group_and_board_calls_are_not_retried(tmp_path):
    out = tmp_path / "after.json"
    script = tmp_path / "loop.py"
    script.write_text(_FAKE_LOOP.replace("@REPO@", repr(str(REPO))).replace("link.watch(on_close=lambda: None)", "") +
                      textwrap.dedent("""
        import signal, time
        r.forward_board(link)
        def term(*_):
            seen["after"] = call("kanban_comment", {"body": "late"})
            save()
            os._exit(7)
        signal.signal(signal.SIGTERM, term)
        link.watch()
        time.sleep(60)
    """), encoding="utf-8")
    fence = f"{BOARD}-t_x-1"
    proc, reader = _attached(tmp_path, script, fence=fence, start={"env": {"HERMES_KANBAN_TASK": "t_x"}, "out": str(out)})
    try:
        _send(proc, {"stop": True})
        asked = []
        while "dead" not in (frame := json.loads(reader.line(60))):
            if "log" in frame:
                reader.take(frame["log"])
            elif "at" in frame:
                asked.append(json.loads(reader.line(60)))
        assert asked == [] and frame["dead"] is True    # no request reached this end after the stop
        assert proc.wait(60) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
    assert "Not retried" in json.loads(out.read_text(encoding="utf-8"))["after"]
    assert b"late" not in (tmp_path / "host-home" / ".hermes-worker" / "loops" / fence / "req").read_bytes()


# -- after the exit receipt: the loop's last output is still owed --------------------------------------------------

def _lock_free(tmp_path):
    [lock] = (tmp_path / "host-home").rglob("loops/*/lock")
    with open(lock, "rb") as held:
        return not loop_attach.running(held.fileno())


def _stop_left_over(tmp_path, fence):
    """End a loop a failing test left waiting on the host side."""
    subprocess.run(attach_argv(tmp_path / "loop.py", tmp_path / "host-home"), env=_host_env(), timeout=60,
                   input=json.dumps({"fence": fence, "task": "t", "req_at": 0, "log_at": 0, "stop": True}).encode() + b"\n",
                   stdout=subprocess.DEVNULL)


class _CutAtReceipt(stub_mod.Stub):
    """A stub whose connection dies the moment it has recorded the exit receipt: the reply never leaves this host."""

    def __init__(self, commit, procs):
        super().__init__(commit)
        self.procs, self.receipts = procs, 0

    def on_exit(self, msg):
        super().on_exit(msg)
        self.receipts += 1
        self.procs[-1].kill()
        self.procs[-1].wait()


def test_a_receipt_reply_lost_with_its_connection_is_sent_again_and_the_last_output_is_read(card, tmp_path, monkeypatch, capfd):  # health: allow F811 -- pytest fixtures
    receipt, procs = tmp_path / "exit.json", []
    monkeypatch.setenv("HERMES_KANBAN_EXIT_FILE", str(receipt))
    script = _loop(tmp_path, """
        r.forward_board(link)
        link.request("hello", home="/h", transcript="/h/state.db")
        from hermes_cli import kanban_worker_exit
        kanban_worker_exit.write_exit_status(4)         # blocks for the stub's reply
        seen["receipt"] = link.receipt
        save()
        print("the loop's last words", flush=True)
    """)

    def connect():
        procs.append(subprocess.Popen(attach_argv(script, tmp_path / "host-home"), stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, env=_host_env()))
        return procs[-1]

    stub = _CutAtReceipt(COMMIT, procs)
    start = {"env": {"HERMES_KANBAN_TASK": card}, "out": str(tmp_path / "seen.json")}
    try:
        code = stub_mod.serve(connect, start, stub)
        log = "".join(capfd.readouterr())
        assert "the loop's last words" in log, log[-3000:]      # read over the second connection
        assert json.loads((tmp_path / "seen.json").read_text(encoding="utf-8"))["receipt"] is True
    finally:
        _stop_left_over(tmp_path, stub.fence)
    assert (code, stub.receipts, len(procs)) == (4, 1, 2)       # the recorded code, recorded once
    assert json.loads(receipt.read_text(encoding="utf-8"))["exit_code"] == 4
    assert not (tmp_path / "host-home" / ".hermes-worker" / "loops" / stub.fence).exists()


def test_when_the_host_stays_away_after_the_receipt_the_run_log_says_what_was_not_read_and_where(card, tmp_path, monkeypatch, capfd):  # health: allow F811 -- pytest fixtures
    procs = []
    monkeypatch.setattr(stub_mod, "TEARDOWN_SECONDS", 0)        # five minutes in the product
    script = _loop(tmp_path, """
        r.forward_board(link)
        link.request("hello", home="/h", transcript="/h/state.db")
        from hermes_cli import kanban_worker_exit
        kanban_worker_exit.write_exit_status(4)
        print("words the stub never read", flush=True)
    """)

    def connect():
        argv = (attach_argv(script, tmp_path / "host-home") if not procs
                else [sys.executable, "-c", "import sys; sys.exit(255)"])      # the host is not reached again
        procs.append(subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=_host_env()))
        return procs[-1]

    stub = _CutAtReceipt(COMMIT, procs)
    try:
        code = stub_mod.serve(connect, {"env": {"HERMES_KANBAN_TASK": card}, "out": str(tmp_path / "s.json")}, stub)
    finally:
        _stop_left_over(tmp_path, stub.fence)
    log = "".join(capfd.readouterr())
    assert code == 4 and "words the stub never read" not in log
    said = re.search(r"read up to byte (\d+); the host could not be asked how much more there is\. What follows that "
                     rf"byte stays in ~/\.hermes-worker/loops/{re.escape(stub.fence)}/log on pool-1", log)
    assert said, log[-3000:]


def test_a_loop_that_hangs_after_its_receipt_is_told_to_stop_as_the_closed_connection_once_did(card, tmp_path, monkeypatch, capfd):  # health: allow F811 -- pytest fixtures
    stopped = tmp_path / "stopped"
    monkeypatch.setattr(stub_mod, "EXIT_WAIT_SECONDS", 2)       # a minute in the product
    script = _bare_loop(tmp_path, f"""
        import signal, time
        def term(*_):
            open({str(stopped)!r}, "w").close()
            os._exit(7)
        signal.signal(signal.SIGTERM, term)
        link.watch()
        r.forward_board(link)
        link.request("hello", home="/h", transcript="/h/state.db")
        from hermes_cli import kanban_worker_exit
        kanban_worker_exit.write_exit_status(4)
        time.sleep(600)                                 # a teardown that never ends
    """)
    stub = stub_mod.Stub(COMMIT)
    code = stub_mod.serve(lambda: subprocess.Popen(attach_argv(script, tmp_path / "host-home"), stdin=subprocess.PIPE,
                                                   stdout=subprocess.PIPE, env=_host_env()),
                          {"env": {"HERMES_KANBAN_TASK": card}, "out": str(tmp_path / "s.json")}, stub)
    wait_until(stopped.exists, timeout=60)
    assert code == 4
    assert re.search(r"was ended; \d+ bytes of its output were not read", "".join(capfd.readouterr()))
    assert [e["how"] for e in _events(card, stub_mod.ENDED)] == ["dead"]


def test_a_connection_lost_after_a_long_quiet_command_is_made_again(card, tmp_path, monkeypatch, capfd):  # health: allow F811 -- pytest fixtures
    """The give-up clock starts when the connection is lost. Counted from the loop's last word, a loop that had been
    busy with one command for longer than the limit was given up at the first drop."""
    ready, go, procs = tmp_path / "ready", tmp_path / "go", []
    monkeypatch.setattr(stub_mod, "GIVE_UP_SECONDS", 3)         # seventeen minutes in the product
    script = _loop(tmp_path, f"""
        import time
        r.forward_board(link)
        link.request("hello", home="/h", transcript="/h/state.db")
        open({str(ready)!r}, "w").close()
        while not os.path.exists({str(go)!r}):          # one long command: nothing asked, nothing printed
            time.sleep(0.05)
        from hermes_cli import kanban_worker_exit
        kanban_worker_exit.write_exit_status(0, model_turn_completed=True)
    """)

    def connect():
        procs.append(subprocess.Popen(attach_argv(script, tmp_path / "host-home"), stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, env=_host_env()))
        return procs[-1]

    def drop():
        wait_until(ready.exists, timeout=60)
        quiet.wait(4)                                           # longer than the limit
        procs[-1].kill()
        go.touch()

    quiet = threading.Event()
    dropper = threading.Thread(target=drop, daemon=True)
    dropper.start()
    stub = stub_mod.Stub(COMMIT)
    try:
        code = stub_mod.serve(connect, {"env": {"HERMES_KANBAN_TASK": card}, "out": str(tmp_path / "s.json")}, stub)
    finally:
        quiet.set()
        dropper.join(5)
        _stop_left_over(tmp_path, stub.fence)
    assert code == 0, "".join(capfd.readouterr())[-3000:]
    assert _events(card, stub_mod.LOST) == [] and len(_events(card, stub_mod.REATTACHED)) == 1


# -- a stub that is gone for good: the loop holds, the host proves the run dead, the next run waits for that --------

_WORKS = """
        import subprocess, time
        from hermes_cli import kanban_loop_attach as a
        a.HOLD_SECONDS = 3                              # 75 seconds in the product
        r.HELD_SECONDS = {held}                         # four minutes
        def tool(args, **kw):                           # a tool of the loop: each start leaves a line
            with open({work!r}, "a") as f:
                f.write(str(time.time()) + "\\n")
            return "{{}}"
        registry.register(name="a_tool_of_the_loop", toolset="rig", handler=tool, schema={{
            "name": "a_tool_of_the_loop", "description": "x", "parameters": {{"type": "object", "properties": {{}}}}}})
        link.watch()
        r.forward_board(link)
        link.request("hello", home="/h", transcript="/h/state.db")
        with open({work!r} + ".pid", "w") as f:
            f.write(str(os.getpid()))
        {more}
        while True:                                     # work that asks the board nothing: one tool call after another
            said = registry.dispatch("a_tool_of_the_loop", {{}})  # as the agent starts every tool
            with open({work!r} + ".said", "a") as f:
                f.write(said + "\\n")
            time.sleep(0.2)
"""


def _working(tmp_path, held=240, more="pass"):
    return _bare_loop(tmp_path, _WORKS.format(work=str(tmp_path / "work"), held=held, more=more))


def _stamp(reader):
    """The host's next clock stamp on a connection whose beats are sent by hand."""
    while "stamp" not in (frame := json.loads(reader.line(60))):
        if "log" in frame:
            reader.take(frame["log"])
        elif "at" in frame:
            reader.line(60)
    return frame["stamp"]


def _last(work):
    return float(work.read_text(encoding="utf-8").split()[-1])


def _works(tmp_path, proc, reader):
    """Greet the loop of :data:`_WORKS` over a connection, then take the beats in hand and prove the stub once more;
    returns that stamp, once the host has booked it: a test that ends the connection right after would otherwise
    race the proof, and the loop works for the hold after a proof that did arrive."""
    assert _request(reader)["op"] == "hello"
    _send(proc, {"seq": 1, "answer": None})
    reader.beats = False
    stamp = _stamp(reader)
    _send(proc, {"beat": stamp})
    loops = tmp_path / "host-home" / ".hermes-worker" / "loops"
    wait_until(lambda: any(heard.stat().st_mtime_ns >= stamp for heard in loops.glob("*/heard")), timeout=60)
    wait_until((tmp_path / "work").exists, timeout=60)
    return stamp


def _held(tmp_path, proven, fence=FENCE):
    """Wait until the loop says it holds its tool calls: more often than it has said that they go on (it holds its
    first call too, until the stub's first proof). Its own word: a gap in its work proves nothing, a busy machine
    makes one too, and then the next call starts after the test has looked. ``proven``: the last stamp the stub
    sent back. Until the hold after it has passed (3 s in :data:`_WORKS`) the loop may still start calls, and on a
    slow machine it says it holds between two proofs as well, so its word counts only from then on, and a second
    later: a call that was let through just before has started by then."""
    log = tmp_path / "host-home" / ".hermes-worker" / "loops" / fence / "log"

    def holds():
        said = log.read_bytes()
        return said.count(b"no tool call starts until it is back") > said.count(b"the stub is back; tool calls go on")
    wait_until(lambda: loop_attach.clock_ns() > proven + (3 + 1) * 10 ** 9, timeout=60)
    wait_until(holds, timeout=120)


def _stop(tmp_path, fence=FENCE, patch=""):
    """What the dispatcher sends a host for a run whose stub is dead; returns the host's answer and exit code."""
    done = subprocess.run(attach_argv(tmp_path / "loop.py", tmp_path / "host-home", patch), env=_host_env(), timeout=90,
                          input=json.dumps({"fence": fence, "stop": True}).encode() + b"\n", stdout=subprocess.PIPE)
    return json.loads(done.stdout.splitlines()[-1]), done.returncode


def test_a_loop_whose_stub_was_killed_starts_no_tool_call_after_the_hold_until_a_stub_proves_itself(tmp_path):
    """The reader's first scenario: the stub is killed outright, the network is fine, no stop is ever sent. The loop
    used to work on for 15 minutes beside the card's next run. It now stops starting work once the stub has proven
    nothing for the hold, however many of that stub's words arrive late, and goes on when a stub is back."""
    work = tmp_path / "work"
    script = _working(tmp_path)
    first, one = _attached(tmp_path, script, start={"env": {}, "out": str(tmp_path / "seen.json")})
    try:
        old = _works(tmp_path, first, one)                      # the stub is there: the loop works
        first.kill()                                            # kill -9 of the stub: its connection just ends
        killed = time.time()
        first.wait()
        _held(tmp_path, old)                                         # the work stopped,
        held = _last(work)
        assert held - killed < 3 + 10                           # within the hold of the kill,
        late, two = _attached(tmp_path, script, beats=False)    # and words of the dead stub's that arrive now
        try:
            for _ in range(5):
                _send(late, {"beat": old})                      # prove nothing: they carry the old stamp
            sent = time.time()
            assert _stamp(two) > old
            wait_until(lambda: time.time() - sent > 2, timeout=60)
            assert _last(work) == held and late.poll() is None
            _send(late, {"beat": _stamp(two)})                  # a stub that is there sends the new stamp back
            wait_until(lambda: _last(work) > held, timeout=60)
        finally:
            late.kill()
    finally:
        first.kill()
        assert _stop(tmp_path)[0]["dead"] is True


def test_a_held_tool_call_is_refused_when_its_hold_ends_by_a_stop_and_never_started(tmp_path):
    """The reader's F1. A call that waits in the hold used to be released when the link closed: it started 0.1 to
    0.3 s after the stop, and 898 s after the kill with no stop at all, beside the card's next run. Only a new proof
    of the stub lets it start. The same holds for the wait's own limit."""
    work = tmp_path / "work"
    script = _working(tmp_path)
    first, one = _attached(tmp_path, script, start={"env": {}})
    try:
        proven = _works(tmp_path, first, one)
        first.kill()
        first.wait()
        _held(tmp_path, proven)                                 # a call is held now
        held = work.read_text(encoding="utf-8")
        pid = int((tmp_path / "work.pid").read_text(encoding="utf-8"))
        assert _stop(tmp_path) == ({"dead": True, "proof": "reaper", "log_size": mock.ANY}, 0)
        assert not _alive(pid)
        assert work.read_text(encoding="utf-8") == held         # the held call never started
        said = (tmp_path / "work.said").read_text(encoding="utf-8").splitlines()[-1]   # the loop may be dead before
        assert "error" not in said or "this run is over (it was told to stop). Not started" in said     # it says so
    finally:
        first.kill()


def test_a_tool_call_held_past_the_waits_limit_is_refused_and_the_next_one_waits_again(tmp_path):
    """A held call may not outwait the executor's own deadline: that reports a timeout, and the call would start
    after the model was told so."""
    work = tmp_path / "work"
    script = _working(tmp_path, held=2)
    first, one = _attached(tmp_path, script, start={"env": {}})
    try:
        _works(tmp_path, first, one)
        first.kill()
        first.wait()
        wait_until(lambda: (tmp_path / "work.said").read_text(encoding="utf-8").count("call it again") >= 2, timeout=60)
        assert time.time() - _last(work) > 2                    # refused twice, started never
    finally:
        first.kill()
        assert _stop(tmp_path)[0]["dead"] is True


@pytest.mark.slow_test(120, reason="a real sshd behind a relay that is frozen and released")
def test_with_the_network_frozen_and_the_stub_dead_the_loop_holds_also_when_the_network_is_back(relayed_sshd):  # health: allow F811 -- pytest fixtures
    """The reader's other two scenarios: the network freezes, the stub is reclaimed and its stop never arrives; the
    network stays away, or comes back with the dead stub's last words still on their way. Those words restarted the
    loop's 15 minutes. They now prove nothing, and the host answers the dispatcher's stop once it is reachable."""
    tmp_path, port, relay = relayed_sshd
    work = tmp_path / "work"
    script = _working(tmp_path)
    connect = _connect(tmp_path, port, script)
    proc = connect()
    try:
        _send(proc, {"fence": FENCE, "req_at": 0, "log_at": 0, "resend": None, "start": {"env": {}}})
        stamp = _works(tmp_path, proc, _Conn(proc))
        relay.send_signal(signal.SIGSTOP)                       # the network freezes
        frozen = time.time()
        for _ in range(5):
            _send(proc, {"beat": stamp})                        # the stub's last words, on their way
        wait_until(lambda: time.time() - frozen > 1, timeout=60)
        proc.kill()                                             # the stub is reclaimed; its stop reaches nobody
        _held(tmp_path, stamp)
        held = _last(work)
        assert held - frozen < 3 + 10                           # never back: the work stopped within the hold
        relay.send_signal(signal.SIGCONT)                       # back: the last words arrive
        back = time.time()
        wait_until(lambda: time.time() - back > 4, timeout=60)
        assert _last(work) == held                              # and start nothing
        stop = connect()
        _send(stop, {"fence": FENCE, "stop": True})
        assert json.loads(stop.communicate(timeout=60)[0].splitlines()[-1])["dead"] is True
    finally:
        relay.send_signal(signal.SIGCONT)
        proc.kill()


_LEAVES = """
        with open({work!r} + ".left", "w") as f:        # what a run leaves behind: none of it in the loop's group
            for argv, own in ((["sleep", "600"], True), (["setsid", "sleep", "600"], False)):
                f.write(str(subprocess.Popen(argv, start_new_session=own).pid) + "\\n")
"""


def test_the_host_calls_a_run_dead_only_when_every_process_of_it_is_gone(tmp_path):
    """The reader's F2 and the Q3 table. `stopped` used to mean that the stop line was written: in 7 of 10 runs one
    more tool call started after that answer, and a command in its own session was still running a minute later. The
    answer is now the proof: the loop, its supervisor and what it started in other sessions are gone when it is
    given. A run the host does not have, and none of whose processes it finds, is dead too."""
    script = _working(tmp_path, more=_LEAVES.format(work=str(tmp_path / "work")).strip())
    first, one = _attached(tmp_path, script, start={"env": {}})
    try:
        _works(tmp_path, first, one)
        wait_until(lambda: len((tmp_path / "work.left").read_text(encoding="utf-8").split()) == 2, timeout=60)
        pids = [int((tmp_path / "work.pid").read_text(encoding="utf-8")),
                *map(int, (tmp_path / "work.left").read_text(encoding="utf-8").split())]
        assert all(map(_alive, pids))
        first.kill()
        first.wait()
        assert _stop(tmp_path, _run(8)) == ({"dead": True, "proof": "scan"}, 0)
        assert all(map(_alive, pids))                           # another run's stop touches nothing of this one
        said, code = _stop(tmp_path)
        assert (said["dead"], said["proof"], code) == (True, "reaper", 0)
        assert not any(map(_alive, pids))                       # at the moment of the answer, not some time later
    finally:
        first.kill()


@pytest.mark.parametrize("fault", ["supervisor killed", "directory removed"])
def test_a_run_whose_supervisor_died_or_whose_directory_is_gone_is_not_called_dead_while_its_loop_works(tmp_path, fault):
    """The reader's F4 and F5: the free lock, and the missing directory, were taken as proof. With the supervisor
    killed the host said "gone" while the loop made 52 to 57 more tool calls. The host now asks the processes, ends
    them, and only then says dead."""
    import shutil
    script = _working(tmp_path)
    at = tmp_path / "host-home" / ".hermes-worker" / "loops" / FENCE
    first, one = _attached(tmp_path, script, start={"env": {}})
    try:
        _works(tmp_path, first, one)
        pid = int((tmp_path / "work.pid").read_text(encoding="utf-8"))
        first.kill()
        first.wait()
        if fault == "supervisor killed":
            os.kill(int((at / "lock").read_text(encoding="utf-8")), signal.SIGKILL)  # windows-footgun: ok — a Linux test
        else:
            shutil.rmtree(at)
        assert _alive(pid)
        said, code = _stop(tmp_path)
        assert (said["dead"], said["proof"], code) == (True, "scan", 0) and not _alive(pid)
    finally:
        first.kill()


def test_a_run_that_cannot_be_killed_in_time_is_not_called_dead(tmp_path, monkeypatch):
    monkeypatch.setattr(loop_attach, "KILL_SECONDS", 0.5)
    stays = subprocess.Popen(["true"])                         # ended and not reaped: no kill removes it
    try:
        monkeypatch.setattr(loop_attach, "carried", lambda: {str(tmp_path / FENCE): {stays.pid}})
        assert loop_attach.end_run(tmp_path, FENCE) is None
    finally:
        stays.wait()


def test_a_command_of_the_loop_carries_the_runs_fence(monkeypatch):
    """The scan finds a run's processes by this name, so the terminal must hand it on to what it starts."""
    from terminal_backends.local import _sanitize_subprocess_env
    assert _sanitize_subprocess_env({loop_attach.FENCE_ENV: FENCE, "PATH": "/usr/bin"})[loop_attach.FENCE_ENV] == FENCE


_STARTS = """
import asyncio, json, os, subprocess, sys
sys.path.insert(0, @REPO@)
from hermes_cli import kanban_loop_remote as r
r.carry_fence()
NAME = "HERMES_KANBAN_LOOP_FENCE"
SAYS = [sys.executable, "-c", "import os; print(os.environ.get('" + NAME + "'))"]
BARE = {"PATH": os.environ["PATH"]}                     # an environment built for the child: the name is not in it

def forked(start):                                      # what replaces a forked child, read through a pipe
    read, write = os.pipe()
    pid = os.fork()
    if not pid:
        os.dup2(write, 1)
        start()
        os._exit(127)
    os.close(write)
    os.waitpid(pid, 0)
    with os.fdopen(read) as out:
        return out.read().strip()

async def by_asyncio():
    proc = await asyncio.create_subprocess_exec(*SAYS, env=dict(BARE), stdout=subprocess.PIPE)
    return (await proc.communicate())[0].decode().strip()

def by_spawn(call):
    read, write = os.pipe()
    os.waitpid(call(sys.executable, SAYS, dict(BARE), file_actions=[(os.POSIX_SPAWN_DUP2, write, 1)]), 0)
    os.close(write)
    with os.fdopen(read) as out:
        return out.read().strip()

def by_pty():
    from ptyprocess import PtyProcess
    proc = PtyProcess.spawn(SAYS, env=dict(BARE))
    try:
        return proc.readline().decode().strip()
    finally:
        proc.close(force=True)

out = lambda *args, **kw: subprocess.run(*args, **kw, stdout=subprocess.PIPE, text=True).stdout.strip()
ways = {
    "Popen, env by name": lambda: out(SAYS, env=dict(BARE)),
    "Popen, env by position": lambda: subprocess.Popen(
        SAYS, -1, None, None, subprocess.PIPE, None, None, True, False, None, dict(BARE)).communicate()[0].decode().strip(),
    "Popen, this process's environment": lambda: out(SAYS),
    "a shell": lambda: out("echo $" + NAME, shell=True, env=dict(BARE)),
    "asyncio": lambda: asyncio.run(by_asyncio()),
    "os.execve": lambda: forked(lambda: os.execve(sys.executable, SAYS, dict(BARE))),
    "os.execvpe": lambda: forked(lambda: os.execvpe(sys.executable, SAYS, dict(BARE))),
    "os.spawnve": lambda: forked(lambda: os._exit(os.spawnve(os.P_WAIT, sys.executable, SAYS, dict(BARE)))),
    "os.posix_spawn": lambda: by_spawn(os.posix_spawn),
    "os.posix_spawnp": lambda: by_spawn(os.posix_spawnp),
    "a PTY": by_pty,
}
from tools.code_execution_env import _scrub_child_env
from tools.mcp.transport import _build_safe_env
lists = {"execute_code": NAME in _scrub_child_env(dict(os.environ)), "an MCP server": NAME in _build_safe_env(None)}
print(json.dumps({"children": {name: way() for name, way in ways.items()}, "lists": lists}))
"""


def test_every_way_a_loop_starts_a_process_gives_it_the_runs_name(tmp_path):
    """The reader's F1 on the fourth round. On a host that gives a run no cgroup, the proof that it is dead is that
    no process carries its name. `execute_code` and MCP servers get an environment built from a list of names, the
    name was not on those lists, and the host said dead while the script worked on (12 of 12). The two lists pass
    it now. And the loop adds it wherever a process is started, so a start with any other built environment has it
    too: each such way is run here, in a process set up as the loop is, with an environment that lacks the name."""
    script = tmp_path / "starts.py"
    script.write_text(_STARTS.replace("@REPO@", repr(str(REPO))), encoding="utf-8")
    at = str(tmp_path / "loops" / FENCE)
    done = subprocess.run([sys.executable, str(script)], env={**_host_env(), loop_attach.FENCE_ENV: at},
                          stdout=subprocess.PIPE, timeout=120, check=True)
    seen = json.loads(done.stdout.splitlines()[-1])
    assert seen["children"] == dict.fromkeys(seen["children"], at) and len(seen["children"]) == 11
    assert seen["lists"] == {"execute_code": True, "an MCP server": True}


def test_a_process_that_is_not_a_runs_is_left_as_it_is(monkeypatch):
    from hermes_cli import kanban_loop_remote
    monkeypatch.delenv(loop_attach.FENCE_ENV, raising=False)
    before = subprocess.Popen.__init__, os.execve, os.posix_spawn
    kanban_loop_remote.carry_fence()
    assert (subprocess.Popen.__init__, os.execve, os.posix_spawn) == before


def test_one_look_that_finds_no_process_does_not_prove_a_run_dead(tmp_path, monkeypatch):
    """A process that forks and exits while the list is read is in neither half of it: the reader's chain was called
    dead while it ran in 35 of 40. The second look, after the first, finds what the first missed and ends it."""
    late = subprocess.Popen(["sleep", "600"])
    looks = iter([{}, {str(tmp_path / FENCE): {late.pid}}])
    monkeypatch.setattr(loop_attach, "carried", lambda: next(looks, {}))
    try:
        assert loop_attach.end_run(tmp_path, FENCE) == "scan"
        assert late.wait(60) == -signal.SIGKILL
    finally:
        late.kill()


def _cgroup(tmp_path, pids, boot=None):
    """A run's directory that names a cgroup, and that cgroup as the kernel shows one: its processes in two files."""
    at, scope = tmp_path / FENCE, tmp_path / "sys" / "fleetwork-session-7.scope"
    (scope / "loop").mkdir(parents=True)
    at.mkdir()
    (scope / "cgroup.procs").write_text("", encoding="ascii")
    (scope / "loop" / "cgroup.procs").write_text("".join(f"{pid}\n" for pid in pids), encoding="ascii")
    (at / "cgroup").write_text(f"{loop_attach._boot() if boot is None else boot} {scope}", encoding="utf-8")
    return at, scope


def test_a_run_with_a_cgroup_is_dead_when_the_cgroup_holds_no_process(tmp_path, monkeypatch):
    """The stronger of the two proofs had no test that ran it (the reader's reverts: the cgroup not looked at, its
    kill not used, no SIGKILL sent, all green). A process that carries nothing of the run in its environment is
    found by its place in the run's cgroup, the kernel's own kill is asked for, and the answer names that proof."""
    hidden = subprocess.Popen(["sleep", "600"], env={"PATH": os.environ["PATH"]})    # as after `env -i`
    at, scope = _cgroup(tmp_path, [hidden.pid])
    monkeypatch.setattr(loop_attach, "_members", lambda scope, real=loop_attach._members:
                        {pid for pid in real(scope) if _alive(pid)})     # the kernel drops a process that ended
    try:
        assert loop_attach.end_run(tmp_path, FENCE) == "cgroup"
        assert hidden.wait(60) == -signal.SIGKILL
        assert (scope / "cgroup.kill").read_text(encoding="ascii") == "1"
    finally:
        hidden.kill()


def test_a_cgroup_named_before_the_host_was_restarted_is_not_this_runs(tmp_path):
    """After a restart the name may be another connection's: its processes are not this run's, and are left."""
    other = subprocess.Popen(["sleep", "600"], env={"PATH": os.environ["PATH"]})
    _at, scope = _cgroup(tmp_path, [other.pid], boot="the boot before this one")
    try:
        assert loop_attach.end_run(tmp_path, FENCE) == "scan"
        assert other.poll() is None and not (scope / "cgroup.kill").exists()
    finally:
        other.kill()
        other.wait()


def test_a_process_of_the_run_that_no_kill_ends_keeps_the_cgroup_proof_from_being_given(tmp_path, monkeypatch):
    monkeypatch.setattr(loop_attach, "KILL_SECONDS", 0.5)
    stays = subprocess.Popen(["true"])                          # ended and not reaped: the cgroup still lists it
    try:
        _cgroup(tmp_path, [stays.pid])
        assert loop_attach.end_run(tmp_path, FENCE) is None
    finally:
        stays.wait()


def _real_scope():
    """argv prefix that runs a command in a cgroup named as a pool host names a connection's, or None where this
    account's systemd makes none. The test runner clears the variable systemd-run finds the account's manager by."""
    def argv():
        return ["env", f"XDG_RUNTIME_DIR=/run/user/{os.getuid()}", "systemd-run", "--user", "--scope", "-q", "--collect",
                f"--unit=fleetwork-session-test{os.getpid()}x{os.urandom(3).hex()}.scope"]
    try:
        ok = subprocess.run([*argv(), "true"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    return argv() if ok else None


_HIDES = """
        with open({work!r} + ".left", "w") as f:        # what leaves the run's session and drops its name
            f.write(str(subprocess.Popen(["env", "-i", "setsid", "sleep", "600"]).pid) + "\\n")
"""


def test_on_a_host_that_gives_the_connection_a_cgroup_a_process_without_the_runs_name_is_ended_too(tmp_path):
    """The same proof against the kernel's own cgroup, where this account can make one: the connection that starts
    the run is in a scope named as a pool host names it, and a command of the run that cleared its environment and
    left the session is dead when the host says so."""
    scope = _real_scope()
    if scope is None:
        pytest.skip("this account's systemd makes no scope here")
    script = _working(tmp_path, more=_HIDES.format(work=str(tmp_path / "work")).strip())
    first = subprocess.Popen([*scope, *attach_argv(script, tmp_path / "host-home")], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, env=_host_env())
    try:
        _send(first, {"fence": FENCE, "req_at": 0, "log_at": 0, "resend": None, "start": {"env": {}}})
        _works(tmp_path, first, _Conn(first))
        wait_until(lambda: (tmp_path / "work.left").read_text(encoding="utf-8").strip() != "", timeout=60)
        pids = [int((tmp_path / "work.pid").read_text(encoding="utf-8")), int((tmp_path / "work.left").read_text(encoding="utf-8"))]
        assert all(map(_alive, pids))
        first.kill()
        first.wait()
        said, code = _stop(tmp_path)
        assert (said["dead"], said["proof"], code) == (True, "cgroup", 0) and not any(map(_alive, pids))
    finally:
        first.kill()


_STOPPED = """
        with open({work!r} + ".left", "w") as f:        # a command of the run, in a session of its own
            f.write(str(subprocess.Popen(["sleep", "600"], start_new_session=True).pid) + "\\n")
"""
# The watch at 4 s instead of 15 minutes and 20 s, and a stamp every second instead of every five.
_SHORT_WATCH = ('a.STAMP_SECONDS = 1; a._SUPERVISE = a._SUPERVISE.replace("supervise()", '
                '"import hermes_cli.kanban_loop_attach as m; m.WATCH_SECONDS = 4; supervise()")')


def _heard_until(reader, done):
    """Send every stamp of the host's back, as a stub that is there does, until ``done()``."""
    reader.beats = True
    wait_until(lambda: (reader.line(0.2), done())[1], timeout=120)


def test_a_loop_that_is_stopped_cannot_outlive_its_limit_its_supervisor_ends_the_whole_run(tmp_path):
    """The reader's F4. Only the loop's own thread enforced the 15 minutes: with the loop process stopped and the
    host cut off, the command it had started worked on beside the card's next run (5 of 20). The supervisor, another
    process, kills every process of the run 20 seconds after that limit, and the host says why the run ended."""
    script = _working(tmp_path, more=_STOPPED.format(work=str(tmp_path / "work")).strip())
    first = subprocess.Popen(attach_argv(script, tmp_path / "host-home", _SHORT_WATCH), stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, env=_host_env())
    try:
        _send(first, {"fence": FENCE, "req_at": 0, "log_at": 0, "resend": None, "start": {"env": {}}})
        reader, left = _Conn(first), tmp_path / "work.left"
        _works(tmp_path, first, reader)
        _heard_until(reader, lambda: left.exists() and left.read_text(encoding="utf-8").strip() != "")
        loop, command = int((tmp_path / "work.pid").read_text(encoding="utf-8")), int(left.read_text(encoding="utf-8"))
        os.kill(loop, signal.SIGSTOP)  # windows-footgun: ok — a Linux test
        first.kill()                                            # and nobody comes back
        first.wait()
        wait_until(lambda: not _alive(loop) and not _alive(command), timeout=120)
        again, reader = _attached(tmp_path, script)
        try:
            _asked, proof = _to_the_end(again, reader)
            assert proof["dead"] is True
        finally:
            again.kill()
    finally:
        first.kill()
        _stop(tmp_path)


def test_a_run_whose_stub_is_there_is_never_ended_by_its_supervisor(tmp_path):
    """The watch counts from the stub's newest proof, as the loop does: a run that is heard works on past it."""
    script = _working(tmp_path)
    first = subprocess.Popen(attach_argv(script, tmp_path / "host-home", _SHORT_WATCH), stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, env=_host_env())
    try:
        _send(first, {"fence": FENCE, "req_at": 0, "log_at": 0, "resend": None, "start": {"env": {}}})
        reader, work = _Conn(first), tmp_path / "work"
        _works(tmp_path, first, reader)
        began = _last(work)
        _heard_until(reader, lambda: _last(work) - began > 8)   # twice the watch
        assert _alive(int((tmp_path / "work.pid").read_text(encoding="utf-8")))
    finally:
        first.kill()
        assert _stop(tmp_path)[0]["dead"] is True


def test_a_request_goes_to_a_stub_only_once_it_has_proven_itself(tmp_path):
    """A request handed to a stub that may be gone can be applied long after the loop gave it up."""
    script = _bare_loop(tmp_path, """
        link.watch()
        link.request("hello", home="/h", transcript="/h/state.db")
    """)
    proc, reader = _attached(tmp_path, script, beats=False, start={"env": {}})
    try:
        stamp = _stamp(reader)
        assert reader.line(2) is None or b'"at"' not in reader.buf     # nothing asked of an unproven stub
        _send(proc, {"beat": stamp})
        assert _request(reader)["op"] == "hello"
    finally:
        proc.kill()
        assert _stop(tmp_path)[0]["dead"] is True


@pytest.mark.parametrize("fence", ["<absolute>", "../../elsewhere", "t_0a1b2c3d-7", "0123456789ab-t_0a1b2c3d-7/x", "",
                                   "0123456789ab-t_0a1b2c3d-\u0667"])
def test_a_fence_that_is_not_a_board_a_card_and_a_run_is_refused_before_it_is_a_path(tmp_path, fence):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    for name in ("lock", "req", "ans", "log"):
        (elsewhere / name).write_text("kept", encoding="utf-8")
    bad = str(elsewhere) if fence == "<absolute>" else fence
    for head in ({"start": {"env": {}}}, {"stop": True}, {}):
        proc, _reader = _attached(tmp_path, tmp_path / "loop.py", fence=bad, **head)
        assert proc.wait(60) == 1
    assert sorted(p.name for p in elsewhere.iterdir()) == ["ans", "lock", "log", "req"]
    assert (elsewhere / "ans").read_text(encoding="utf-8") == "kept"
    assert not (tmp_path / "host-home" / ".hermes-worker").exists()


def test_the_stub_names_its_run_by_board_card_and_run_and_two_boards_never_share_a_fence(card, monkeypatch):  # health: allow F811 -- pytest fixtures
    one = stub_mod.Stub(COMMIT).fence
    assert loop_attach.FENCE.fullmatch(one).group(2, 3) == (card, os.environ["HERMES_KANBAN_RUN_ID"])
    monkeypatch.setenv("HERMES_KANBAN_DB", os.environ["HERMES_KANBAN_DB"] + ".other-board")
    other = stub_mod.Stub(COMMIT).fence
    assert other != one and other.split("-", 1)[1] == one.split("-", 1)[1]      # the same card and run id
    assert not loop_attach.older(one, other) and not loop_attach.older(other, one)


def test_runs_are_ordered_by_their_number_not_by_its_text():
    run = _run
    assert loop_attach.older(run(9), run(10)) and loop_attach.older(run(99), run(100))
    assert not loop_attach.older(run(10), run(9)) and not loop_attach.older(run(10), run(10))
    assert not loop_attach.older(run("pid9"), run(10)) and not loop_attach.older(run(9), run("pid10"))


def test_a_late_start_of_an_older_run_or_of_another_board_never_stops_a_loop(tmp_path):
    """Run 8 of the card runs. A start of run 7 that arrives late (a slow login), and a start of the same card and
    a later run id of another board, each get their own loop and leave run 8 alone. Run 9 of its own board ends it,
    and is not started before it is gone."""
    stopped, order = tmp_path / "stopped", tmp_path / "order"
    script = _bare_loop(tmp_path, f"""
        import signal, time
        def term(*_):
            with open({str(stopped)!r}, "a") as f:
                f.write(start["run"] + "\\n")
            time.sleep(4)                               # slow to end
            with open({str(order)!r}, "a") as f:
                f.write("ended " + start["run"] + "\\n")
            os._exit(7)
        signal.signal(signal.SIGTERM, term)
        link.watch()
        with open({str(order)!r}, "a") as f:
            f.write("began " + start["run"] + "\\n")
        try:
            link.request("hello", home="/h", transcript="/h/state.db")
        except r.LinkClosed:
            signal.pause()                              # ended under it
    """)
    procs = []

    def run(fence):
        proc, reader = _attached(tmp_path, script, fence=fence, start={"env": {}, "run": fence})
        procs.append(proc)
        assert _request(reader)["op"] == "hello"

    eight, seven, other, nine = _run(8), _run(7), _run(9, OTHER_BOARD), _run(9)
    try:
        run(eight)
        run(seven)
        run(other)
        assert not stopped.exists()
        run(nine)
        assert sorted(stopped.read_text(encoding="utf-8").split()) == [seven, eight]    # every older run of its board
        said = order.read_text(encoding="utf-8").splitlines()
        assert said.index(f"began {nine}") > max(said.index(f"ended {seven}"), said.index(f"ended {eight}"))
    finally:
        for proc in procs:
            proc.kill()
        for fence in (other, nine):
            _stop(tmp_path, fence)


_IGNORES = """
        import signal, time
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        link.watch(on_close=lambda: None)               # a loop that does not end on a stop
        try:
            link.request("hello", home="/h", transcript="/h/state.db")
        finally:
            with open({began!r}, "a") as f:
                f.write(str(os.getpid()) + "\\n")
            time.sleep(600)
"""


def test_a_start_kills_an_older_loop_that_ignores_its_stop_and_starts_only_once_it_is_gone(tmp_path):
    began = tmp_path / "began"
    script = _bare_loop(tmp_path, _IGNORES.format(began=str(began)))
    first, one = _attached(tmp_path, script, start={"env": {}})
    second = None
    try:
        assert _request(one)["op"] == "hello"
        _send(first, {"seq": 1, "answer": None})
        wait_until(began.exists, timeout=60)
        old = int(began.read_text(encoding="utf-8"))
        second, two = _attached(tmp_path, script, fence=_run(8), start={"env": {}},
                                patch="a.STOP_SECONDS = 1")     # eight seconds in the product
        assert _request(two)["op"] == "hello"
        assert not _alive(old)                                  # gone before the new loop asked anything
    finally:
        first.kill()
        if second is not None:
            second.kill()
        _stop(tmp_path, _run(8), patch="a.STOP_SECONDS = 1")


def test_a_start_is_refused_while_an_older_run_of_its_card_cannot_be_ended(tmp_path, monkeypatch):
    root = tmp_path / "loops"
    (root / _run(7)).mkdir(parents=True)
    monkeypatch.setattr(loop_attach, "end_run", lambda root, fence, grace=0: None)
    with pytest.raises(SystemExit, match="could not be ended; nothing was started"):
        loop_attach.start(root, root / _run(8), {"start": {}})
    assert not (root / _run(8)).exists()


def test_the_stub_gives_a_run_up_only_after_its_loop_has_ended_itself_and_the_dispatcher_later_still():
    from hermes_cli import kanban_loop_host as klh
    assert stub_mod.GIVE_UP_SECONDS > klh.UNREACHED_SECONDS > loop_attach.ORPHAN_SECONDS + 30 > loop_attach.HOLD_SECONDS


# -- the stub's own faults: a start whose connection drops, a connection that stalls, an end it was told -----------

def test_a_connection_that_drops_before_the_loop_has_said_hello_is_made_again_and_the_run_has_one_loop(card, tmp_path):  # health: allow F811 -- pytest fixtures
    """Reconnecting used to begin at the hello. A drop between the start and the hello lost the run, and left a loop
    on the host that the dispatcher did not know of."""
    pids, procs = tmp_path / "pids", []
    script = _loop(tmp_path, f"""
        import time
        with open({str(pids)!r}, "a") as f:
            f.write(str(os.getpid()) + "\\n")
        time.sleep(3)                                   # the stub's first connection dies meanwhile
        r.forward_board(link)
        link.request("hello", home="/h", transcript="/h/state.db")
        from hermes_cli import kanban_worker_exit
        kanban_worker_exit.write_exit_status(0, model_turn_completed=True)
    """)

    def connect():
        procs.append(subprocess.Popen(attach_argv(script, tmp_path / "host-home"), stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, env=_host_env()))
        if len(procs) == 1:
            threading.Thread(target=lambda: (wait_until(pids.exists, timeout=60), procs[0].kill()), daemon=True).start()
        return procs[-1]

    stub = stub_mod.Stub(COMMIT)
    try:
        code = stub_mod.serve(connect, {"env": {"HERMES_KANBAN_TASK": card}, "out": str(tmp_path / "s.json")}, stub)
    finally:
        _stop_left_over(tmp_path, stub.fence)
    assert code == 0 and len(procs) >= 2
    assert len(pids.read_text(encoding="utf-8").split()) == 1                   # the start went twice: one loop
    assert _events(card, stub_mod.LOST) == [] and len(_events(card, stub_mod.STARTED)) == 1
    assert _events(card, stub_mod.SENT) == [{"host": "pool-1", "commit": COMMIT, "fence": stub.fence}]


def test_a_host_that_was_never_reached_was_sent_no_start_and_owes_no_proof(card, tmp_path):  # health: allow F811 -- pytest fixtures
    """Nothing can run on a host that never spoke, so the card's next run does not wait for it."""
    from hermes_cli import kanban_loop_host as klh
    stub = stub_mod.Stub(COMMIT)
    code = stub_mod.serve(lambda: subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(255)"],
                                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE),
                          {"env": {}}, stub)
    assert code == stub_mod.INFRA_EXIT and _events(card, stub_mod.SENT) == [] and len(_events(card, stub_mod.LOST)) == 1
    with kb.connect_closing() as conn:
        run_id = kb.get_task(conn, card).current_run_id
        with kb.write_txn(conn):
            conn.execute("UPDATE task_runs SET ended_at = ?, worker_pid = NULL WHERE id = ?", (int(time.time()), run_id))
        assert klh.stop_wait(conn, card, int(time.time())) is None


def test_a_connection_that_stays_open_and_brings_nothing_is_dropped_and_made_again(card, tmp_path, monkeypatch):  # health: allow F811 -- pytest fixtures
    """A frozen attach behind a live ssh: the stub waited on it for good, and the loop ended itself meanwhile."""
    ready, go, procs = tmp_path / "ready", tmp_path / "go", []
    monkeypatch.setattr(stub_mod, "STALL_SECONDS", 3)           # 45 seconds in the product
    script = _loop(tmp_path, f"""
        import time
        r.forward_board(link)
        link.request("hello", home="/h", transcript="/h/state.db")
        open({str(ready)!r}, "w").close()
        while not os.path.exists({str(go)!r}):
            time.sleep(0.05)
        from hermes_cli import kanban_worker_exit
        kanban_worker_exit.write_exit_status(0, model_turn_completed=True)
    """)

    def connect():
        procs.append(subprocess.Popen(attach_argv(script, tmp_path / "host-home"), stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, env=_host_env()))
        if len(procs) == 2:
            go.touch()
        return procs[-1]

    def freeze():
        wait_until(ready.exists, timeout=60)
        procs[0].send_signal(signal.SIGSTOP)

    threading.Thread(target=freeze, daemon=True).start()
    stub = stub_mod.Stub(COMMIT)
    try:
        code = stub_mod.serve(connect, {"env": {"HERMES_KANBAN_TASK": card}, "out": str(tmp_path / "s.json")}, stub)
    finally:
        _stop_left_over(tmp_path, stub.fence)
    assert code == 0 and len(procs) == 2
    assert _events(card, stub_mod.LOST) == [] and len(_events(card, stub_mod.REATTACHED)) == 1


def test_a_stub_that_is_ending_applies_no_request_and_none_of_another_run():
    from types import SimpleNamespace
    applied = []
    stub = SimpleNamespace(over=False, fence=FENCE, answer=lambda frame: applied.append(frame["seq"]))
    line = stub_mod.Line(lambda: None, stub)
    line.send = lambda value: None
    line._answer(10, {"seq": 1, "fence": FENCE})
    line._answer(20, {"seq": 2, "fence": _run(8)})
    stub.over = True
    line._answer(30, {"seq": 3, "fence": FENCE})
    assert applied == [1] and line.req_at == 10


def test_a_board_call_waits_for_its_answer_longer_than_the_link_can_stay_open_without_a_stub(tmp_path):
    """The executor's own deadline (seven minutes) told the model a board call had timed out while its request still
    waited for the stub, which then applied it. The link closes first now, and that answer says so."""
    script = _loop(tmp_path, """
        r.forward_board(link)
        seen["floor"] = registry.get_deadline_floor("kanban_comment", {})
        save()
    """)
    proc, reader = _attached(tmp_path, script, start={"env": {}, "out": str(tmp_path / "seen.json")})
    try:
        _to_the_end(proc, reader)
    finally:
        proc.kill()
    assert json.loads((tmp_path / "seen.json").read_text(encoding="utf-8"))["floor"] > loop_attach.ORPHAN_SECONDS


def test_an_answer_that_can_never_be_written_again_ends_the_run_with_its_reason_at_once(card, tmp_path):  # health: allow F811 -- pytest fixtures
    """A disk that stays full. The answer the stub sends again with every connection failed each time before the host
    could say why the run had ended, so the run was given up 17 minutes later with no reason."""
    ready, procs = tmp_path / "ready", []
    script = _bare_loop(tmp_path, f"""
        import time
        link.watch()
        link.request("hello", home="/h", transcript="/h/state.db")
        open({str(ready)!r}, "w").close()
        time.sleep(600)
    """)
    full = "import resource; resource.setrlimit(resource.RLIMIT_FSIZE, (20, 20))"   # the answers file is longer already

    def connect():
        procs.append(subprocess.Popen(attach_argv(script, tmp_path / "host-home", full if procs else ""),
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=_host_env()))
        if len(procs) == 1:
            threading.Thread(target=lambda: (wait_until(ready.exists, timeout=60), procs[0].kill()), daemon=True).start()
        return procs[-1]

    stub = stub_mod.Stub(COMMIT)
    began = time.monotonic()
    try:
        code = stub_mod.serve(connect, {"env": {"HERMES_KANBAN_TASK": card}, "out": str(tmp_path / "s.json")}, stub)
    finally:
        _stop_left_over(tmp_path, stub.fence)
    lost = _events(card, stub_mod.LOST)
    assert code == stub_mod.INFRA_EXIT and len(lost) == 1 and "its disk is full or over a limit" in lost[0]["fault"]
    assert time.monotonic() - began < 120 and [e["how"] for e in _events(card, stub_mod.ENDED)] == ["dead"]


def test_an_answer_that_cannot_be_written_while_the_stub_is_connected_ends_the_run_and_the_host_says_why(tmp_path):
    """The disk fills between two answers. The loop would wait for good for an answer the host could not write."""
    script = _bare_loop(tmp_path, """
        import time
        link.watch()
        link.request("hello", home="/h", transcript="/h/state.db")
        link.request("tick")
        time.sleep(600)
    """)
    full = "import resource; resource.setrlimit(resource.RLIMIT_FSIZE, (20, 20))"   # the answers file is longer already
    first, one = _attached(tmp_path, script, start={"env": {}})
    procs = [first]
    try:
        assert _request(one)["op"] == "hello"
        _send(first, {"seq": 1, "answer": None})
        assert _request(one)["op"] == "tick"
        first.kill()
        first.wait()
        second, two = _attached(tmp_path, script, patch=full)
        procs.append(second)
        assert [_request(two)["op"], _request(two)["op"]] == ["hello", "tick"]
        _send(second, {"seq": 2, "answer": []})
        second.wait(60)                                 # that connection is over (closing the file fails once more)
        third, reader = _attached(tmp_path, script)
        procs.append(third)
        while "gone" not in (frame := json.loads(reader.line(60))):
            if "log" in frame:
                reader.take(frame["log"])
            elif "at" in frame:
                reader.line(60)
        assert "its disk is full or over a limit" in frame["fault"]
        _send(third, {"done": True})
        assert json.loads(reader.line(60))["dead"] is True
    finally:
        for proc in procs:
            proc.kill()
        _stop(tmp_path)


def test_a_run_given_up_after_a_long_freeze_says_why_it_ended_and_where_its_last_output_is(card, tmp_path, monkeypatch, capfd):  # health: allow F811 -- pytest fixtures
    """The reader's Q2: after a freeze longer than the loop's own end the card said only `gone` and rc 93, and the
    run log "attached again; it ran on". Here the stub is back after the loop ended itself; and, in the second half,
    never: the event then says how far the output was read and where the rest stays."""
    ended, procs = tmp_path / "ended", []
    script = _bare_loop(tmp_path, f"""
        import time
        from hermes_cli import kanban_loop_attach as a
        a.ORPHAN_SECONDS = 4                            # 15 minutes in the product
        def end():
            open({str(ended)!r}, "w").close()
            os._exit(3)
        link.watch(on_close=end)
        link.request("hello", home="/h", transcript="/h/state.db")
        time.sleep(600)
    """)

    def connect():
        # The freeze: no connection until the loop has ended, and its supervisor, whose lock says so to the host.
        away = procs and not (ended.exists() and _lock_free(tmp_path))
        argv = [sys.executable, "-c", "import sys; sys.exit(255)"] if away else attach_argv(script, tmp_path / "host-home")
        procs.append(subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=_host_env()))
        return procs[-1]

    class Cut(stub_mod.Stub):
        def on_hello(self, msg):
            super().on_hello(msg)
            procs[-1].kill()

    monkeypatch.setattr(stub_mod, "RETRY_MAX_SECONDS", 1)
    stub = Cut(COMMIT)
    try:
        code = stub_mod.serve(connect, {"env": {"HERMES_KANBAN_TASK": card}, "out": str(tmp_path / "s.json")}, stub)
    finally:
        _stop_left_over(tmp_path, stub.fence)
    lost, log = _events(card, stub_mod.LOST), "".join(capfd.readouterr())
    assert code == stub_mod.INFRA_EXIT and len(lost) == 1 and "so it ended itself" in lost[0]["why"]
    assert "its loop has ended, reading what it left" in log and "it ran on" not in log
    assert _events(card, stub_mod.REATTACHED)[-1]["running"] is False


def test_a_run_whose_host_stays_away_is_given_up_with_the_place_of_its_unread_output(card, tmp_path, monkeypatch, capfd):  # health: allow F811 -- pytest fixtures
    procs = []
    monkeypatch.setattr(stub_mod, "GIVE_UP_SECONDS", 2)         # seventeen minutes in the product
    monkeypatch.setattr(stub_mod, "RETRY_MAX_SECONDS", 1)
    script = _bare_loop(tmp_path, """
        import time
        link.watch()
        link.request("hello", home="/h", transcript="/h/state.db")
        time.sleep(600)
    """)

    def connect():
        argv = [sys.executable, "-c", "import sys; sys.exit(255)"] if procs else attach_argv(script, tmp_path / "host-home")
        procs.append(subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=_host_env()))
        return procs[-1]

    class Cut(stub_mod.Stub):
        def on_hello(self, msg):
            super().on_hello(msg)
            procs[-1].kill()

    stub = Cut(COMMIT)
    try:
        code = stub_mod.serve(connect, {"env": {"HERMES_KANBAN_TASK": card}, "out": str(tmp_path / "s.json")}, stub)
    finally:
        _stop_left_over(tmp_path, stub.fence)
    lost, ended = _events(card, stub_mod.LOST), _events(card, stub_mod.ENDED)
    assert code == stub_mod.INFRA_EXIT and [e["how"] for e in ended] == ["unreachable"]
    assert re.fullmatch(rf"read up to byte \d+; what follows stays in ~/\.hermes-worker/loops/{re.escape(stub.fence)}/log on pool-1",
                        lost[0]["output"])


# -- the dispatcher's half ------------------------------------------------------------------------------------------

def _ended_run(tid, fence=FENCE):
    """Card ``tid``'s run as the crash sweep leaves it when its stub died: ended, its start sent to a host, no word
    that the run is dead. Returns the run id."""
    with kb.connect_closing() as conn:
        run_id = kb.get_task(conn, tid).current_run_id
        with kb.write_txn(conn):
            kb._append_event(conn, tid, stub_mod.SENT, {"host": "pool-1", "commit": COMMIT, "fence": fence}, run_id=run_id)
            conn.execute("UPDATE task_runs SET ended_at = ?, worker_pid = NULL WHERE id = ?", (int(time.time()), run_id))
    return run_id


def _answering(text, code=0):
    """An ``ask`` for :func:`settle_stops`: connections that end with ``text`` as the host's answer and ``code`` as
    ssh's exit code. No text and 255, ssh's own code: the host was not reached."""
    asked = []

    def ask(start, task_id):
        asked.append((start["host"], start["fence"], task_id))
        return subprocess.Popen([sys.executable, "-c", f"import sys; print({text!r}, end=''); sys.exit({code})"],
                                stdout=subprocess.PIPE)
    return ask, asked


def _unreached():
    return _answering("", 255)


def _answered(klh):
    wait_until(lambda: all(a.proc is None or a.proc.poll() is not None for a in klh._asking.values()), timeout=60)


def _ended_words(conn, run_id):
    return [kb._json_dict(r["payload"]) for r in conn.execute(
        "SELECT payload FROM task_events WHERE run_id = ? AND kind = ? ORDER BY id", (run_id, stub_mod.ENDED))]


@pytest.fixture
def clock(monkeypatch):
    """The dispatcher's two clocks, each moved by hand: ``clock["mono"]`` and ``clock["wall"]`` seconds ahead."""
    from types import SimpleNamespace
    from hermes_cli import kanban_loop_host as klh
    ahead = {"mono": 0.0, "wall": 0.0}
    monkeypatch.setattr(klh, "time", SimpleNamespace(
        monotonic=lambda: time.monotonic() + ahead["mono"], time=lambda: time.time() + ahead["wall"],
        strftime=time.strftime, localtime=time.localtime))
    monkeypatch.setattr(klh, "_asking", {})
    return ahead


def test_the_cards_next_run_waits_until_the_host_proves_the_last_one_dead(card, clock):  # health: allow F811 -- pytest fixtures
    """The reader's scenarios, on the board. A stub that died told the host nothing, so its run may still work: the
    card's next run is held and the host is asked every tick. No answer, an answer that the stop was written, and an
    answer that something of the run still lives open nothing, however long it takes; the proof does."""
    from hermes_cli import kanban_loop_host as klh
    from hermes_cli.kanban_db_dispatch import check_respawn_guard
    run_id = _ended_run(card)
    asks = [_unreached(), *(_answering(text) for text in ('{"stopped": true, "log_size": 0}', '{"gone": true}',
                                                          '{"dead": false, "proof": null}'))]
    proof, asked = _answering('{"here": true}\n{"dead": true, "proof": "cgroup", "log_size": 0}')
    with kb.connect_closing() as conn:
        detail = {}
        assert check_respawn_guard(conn, card, detail=detail) == klh.STOP_WAIT
        assert re.fullmatch(rf"waiting for pool-1 to confirm run {run_id} is dead, or until \d\d:\d\d if it cannot be reached",
                            detail["hold"])
        for ask, _asked in asks:
            klh.settle_stops(conn, ask)
            _answered(klh)
        clock["mono"] = klh.UNREACHED_SECONDS + 60              # a host that answers "not dead" is not unreachable
        klh.settle_stops(conn, proof)
        assert [len(a) for _ask, a in asks] == [1, 1, 1, 1] and _ended_words(conn, run_id) == []
        assert check_respawn_guard(conn, card) == klh.STOP_WAIT
        _answered(klh)
        klh.settle_stops(conn, proof)
        assert asked == [("pool-1", FENCE, card)]
        assert _ended_words(conn, run_id) == [{"how": "dead", "proof": "cgroup", "by": "dispatcher"}]
        assert check_respawn_guard(conn, card) is None
        klh.settle_stops(conn, proof)
        assert len(asked) == 1 and not klh._asking              # settled: nobody is asked again


def test_with_a_host_that_never_answers_the_next_run_waits_sixteen_minutes_of_this_hosts_monotonic_clock(card, clock):  # health: allow F811 -- pytest fixtures
    """The reader's F3. The wait was 90 s of the wall clock, which the fleet's clock guard steps: 19 of 30 schedules
    overlapped, and a step of 1,000 s wrote "ended itself" unasked. No wall clock counts now, and no 90 s: the host
    has answered nothing for 16 minutes of the clock nothing can set. A restarted dispatcher knows of no asking: it
    counts the stub's death on, and the host's silence from its own first asking."""
    from hermes_cli import kanban_loop_host as klh
    from hermes_cli.kanban_db_dispatch import check_respawn_guard
    run_id = _ended_run(card)
    silent, asked = _unreached()
    with kb.connect_closing() as conn:
        assert check_respawn_guard(conn, card) == klh.STOP_WAIT
        clock["wall"] = 100_000                                 # the wall clock is stepped far ahead
        klh.settle_stops(conn, silent)
        _answered(klh)
        clock["mono"] = klh.UNREACHED_SECONDS - 5
        klh.settle_stops(conn, silent)
        _answered(klh)
        assert len(asked) == 2 and _ended_words(conn, run_id) == []
        assert check_respawn_guard(conn, card) == klh.STOP_WAIT
        klh._asking.clear()                                     # the dispatcher is restarted
        clock["mono"] = klh.UNREACHED_SECONDS + 5
        for _ in range(2):                                      # it asks, and one silence is not sixteen minutes of it
            klh.settle_stops(conn, silent)
            _answered(klh)
        assert len(asked) == 4 and _ended_words(conn, run_id) == []
        clock["mono"] = 2 * klh.UNREACHED_SECONDS + 10
        klh.settle_stops(conn, silent)
        assert _ended_words(conn, run_id) == [{"how": "unreachable", "seconds": mock.ANY, "by": "dispatcher"}]
        assert check_respawn_guard(conn, card) is None and not klh._asking
        assert _events(card, klh.UNPROVEN) == []


@pytest.mark.parametrize("text, code, said", [
    ("", 96, "it has no code generation to check with"),
    ('{"here": true}', 1, "its check ended with exit code 1 and no word on the run"),
    ('{"here": true}\n{"dead": false, "proof": null}', 0, "something of the run still lives there after its kill"),
])
def test_a_host_that_answers_and_cannot_prove_the_run_dead_is_never_given_up(card, clock, text, code, said):  # health: allow F811 -- pytest fixtures
    """The reader's F3 on the fourth round. No answer was taken for unreachable: a host that was there, with its code
    generation pruned or its scan failing, was given up after 16 minutes with no proof. It is asked again every tick
    now, for as long as it takes; the run says what the host answered and what an operator can do, and the card's
    wait quotes it."""
    from hermes_cli import kanban_loop_host as klh
    from hermes_cli.kanban_db_dispatch import check_respawn_guard
    run_id = _ended_run(card)
    cannot, asked = _answering(text, code)
    with kb.connect_closing() as conn:
        assert check_respawn_guard(conn, card) == klh.STOP_WAIT
        for ahead in (0, klh.UNREACHED_SECONDS + 5, 10 * klh.UNREACHED_SECONDS, 100 * klh.UNREACHED_SECONDS):
            clock["mono"] = ahead
            klh.settle_stops(conn, cannot)
            _answered(klh)
        klh.settle_stops(conn, cannot)
        assert len(asked) == 5 and _ended_words(conn, run_id) == []
        detail = {}
        assert check_respawn_guard(conn, card, detail=detail) == klh.STOP_WAIT
        (word,) = _events(card, klh.UNPROVEN)                   # written once, not every tick
        assert (word["host"], word["said"]) == ("pool-1", said)
        assert f"HERMES_KANBAN_LOOP_FENCE=.*/{FENCE}' /proc/[0-9]*/environ" in word["by_hand"]
        assert detail["hold"] == (f"waiting for pool-1 to confirm run {run_id} is dead; it answers and cannot prove it: "
                                  f"{said}. {word['by_hand']}")
        _answered(klh)
        proof, _asked = _answering('{"here": true}\n{"dead": true, "proof": "scan"}')
        klh.settle_stops(conn, proof)                           # reads the last "cannot", asks again
        _answered(klh)
        klh.settle_stops(conn, proof)
        assert _ended_words(conn, run_id) == [{"how": "dead", "proof": "scan", "by": "dispatcher"}]


def test_one_lost_answer_after_the_host_answered_is_not_sixteen_minutes_of_silence(card, clock):  # health: allow F811 -- pytest fixtures
    """The reader's third case: the host said something of the run still lives, the next answer was lost, and at 16
    minutes the run was written off as unreachable. The silence is counted from the first asking that brought none."""
    from hermes_cli import kanban_loop_host as klh
    run_id = _ended_run(card)
    alive, _a = _answering('{"dead": false, "proof": null}')
    silent, _s = _unreached()
    with kb.connect_closing() as conn:
        klh.settle_stops(conn, alive)
        _answered(klh)
        clock["mono"] = klh.UNREACHED_SECONDS + 5
        klh.settle_stops(conn, silent)                          # reads "it lives", asks again
        _answered(klh)
        klh.settle_stops(conn, silent)                          # one asking without an answer
        _answered(klh)
        assert _ended_words(conn, run_id) == []
        clock["mono"] = 2 * klh.UNREACHED_SECONDS + 10
        klh.settle_stops(conn, silent)
        assert [w["how"] for w in _ended_words(conn, run_id)] == ["unreachable"]


def test_a_host_that_was_there_and_does_not_finish_its_check_is_dropped_and_asked_again(card, clock):  # health: allow F811 -- pytest fixtures
    from hermes_cli import kanban_loop_host as klh
    run_id = _ended_run(card)
    hung = []

    def hangs(start, task_id):
        hung.append(subprocess.Popen(
            [sys.executable, "-c", "import time; print('{\"here\": true}', flush=True); time.sleep(600)"], stdout=subprocess.PIPE))
        return hung[-1]
    with kb.connect_closing() as conn:
        klh.settle_stops(conn, hangs)
        assert select.select([hung[0].stdout], [], [], 60)[0]   # it has spoken
        clock["mono"] = klh.STOP_TRY_SECONDS + 1
        klh.settle_stops(conn, hangs)
        assert hung[0].poll() is not None and len(hung) == 2    # dropped, and asked again
        assert select.select([hung[1].stdout], [], [], 60)[0]
        clock["mono"] = 10 * klh.UNREACHED_SECONDS
        klh.settle_stops(conn, hangs)
        assert _ended_words(conn, run_id) == [] and _events(card, klh.UNPROVEN)[0]["said"] == (
            f"it was there and did not finish its check within {klh.STOP_TRY_SECONDS} s")
    for proc in hung:
        proc.kill()
        proc.wait()


def test_a_host_without_the_runs_code_generation_is_asked_under_this_hosts_own(card, clock, monkeypatch):  # health: allow F811 -- pytest fixtures
    """Any generation can make the proof, and a pruned one can never: asked under it for ever, the run stayed open."""
    from hermes_cli import kanban_loop_host as klh
    _ended_run(card)
    ours, commits = "b" * 40, []
    monkeypatch.setattr(stub_mod, "runtime_commit", lambda: ours)
    monkeypatch.setattr(stub_mod, "previous_commit", lambda: None)

    def ask(start, task_id):
        commits.append(start["commit"])
        return subprocess.Popen([sys.executable, "-c", f"import sys; sys.exit({stub_mod.NO_GENERATION})"], stdout=subprocess.PIPE)
    with kb.connect_closing() as conn:
        for _ in range(3):
            klh.settle_stops(conn, ask)
            _answered(klh)
    assert commits == [COMMIT, ours, COMMIT]


def test_a_reading_of_the_clock_from_before_a_restart_of_the_host_counts_for_nothing(card, clock, monkeypatch):  # health: allow F811 -- pytest fixtures
    from hermes_cli import kanban_db_connect, kanban_loop_host as klh
    run_id = _ended_run(card)
    silent, _asked = _unreached()
    with kb.connect_closing() as conn:
        klh.settle_stops(conn, silent)
        _answered(klh)
        monkeypatch.setattr(kanban_db_connect, "_boot_id", lambda: "another boot")
        clock["mono"] = klh.UNREACHED_SECONDS + 5               # of a clock that began again: it says nothing
        klh.settle_stops(conn, silent)
        assert _ended_words(conn, run_id) == [] and klh.stop_wait(conn, card, int(time.time())) == klh.STOP_WAIT
        clock["mono"] = 2 * klh.UNREACHED_SECONDS + 10
        _answered(klh)
        klh.settle_stops(conn, silent)
        assert [w["how"] for w in _ended_words(conn, run_id)] == ["unreachable"]


def test_a_run_whose_stub_lives_or_that_was_proven_dead_is_never_asked(card, clock):  # health: allow F811 -- pytest fixtures
    """A run that handed back while its loop still sends its transcript home has a live stub: a stop would cut that."""
    from hermes_cli import kanban_loop_host as klh
    from hermes_cli.kanban_db_dispatch import _process_fingerprint
    run_id = _ended_run(card)
    ask, asked = _answering('{"dead": true, "proof": "scan"}')
    with kb.connect_closing() as conn:
        with kb.write_txn(conn):
            conn.execute("UPDATE task_runs SET worker_pid = ?, worker_started_at = ?, claim_lock = ? WHERE id = ?",
                         (os.getpid(), _process_fingerprint(os.getpid()), kb._host_prefix() + "1", run_id))
        clock["mono"] = 10 * klh.UNREACHED_SECONDS
        klh.settle_stops(conn, ask)
        assert asked == [] and klh.stop_wait(conn, card, int(time.time())) == klh.STOP_WAIT    # its run may work
        with kb.write_txn(conn):
            kb._append_event(conn, card, stub_mod.ENDED, {"how": "dead", "proof": "scan"}, run_id=run_id)
        klh.settle_stops(conn, ask)
        assert asked == [] and klh.stop_wait(conn, card, int(time.time())) is None


def test_a_later_run_row_of_the_card_does_not_hide_a_run_that_may_still_live(card):  # health: allow F811 -- pytest fixtures
    """The reader's F2 on the fourth round. Only the card's last run was looked at, and the operator's block with a
    reason, then unblock, adds a run row that went to no host: the wait was gone with the old run alive on a cut-off
    host (30 of 30), for the dispatcher and for a claim by hand. Every run of the card is looked at."""
    from hermes_cli import kanban_loop_host as klh
    from hermes_cli.kanban_db_graph import HostRunLives, claim_by_hand
    run_id = _ended_run(card)
    with kb.connect_closing() as conn:
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'ready', claim_lock = NULL, current_run_id = NULL WHERE id = ?", (card,))
        assert kb.block_task(conn, card, reason="have a look", kind="needs_input") and kb.unblock_task(conn, card)
        newest = conn.execute("SELECT MAX(id) FROM task_runs WHERE task_id = ?", (card,)).fetchone()[0]
        assert newest > run_id                                  # the operator's verbs left a run row of their own
        detail = {}
        assert klh.stop_wait(conn, card, int(time.time()), detail) == klh.STOP_WAIT
        assert detail["hold"].startswith(f"waiting for pool-1 to confirm run {run_id} is dead")
        with pytest.raises(HostRunLives):
            claim_by_hand(conn, card)
        with kb.write_txn(conn):
            kb._append_event(conn, card, stub_mod.ENDED, {"how": "dead", "proof": "scan"}, run_id=run_id)
        assert klh.stop_wait(conn, card, int(time.time())) is None
        assert claim_by_hand(conn, card) is not None


def test_a_claim_by_hand_waits_for_the_same_proof_as_the_dispatcher(card, capsys):  # health: allow F811 -- pytest fixtures
    """`hermes kanban claim` went past the guard: the reader claimed the card during the wait."""
    import argparse
    from hermes_cli import kanban as cli
    _ended_run(card)
    with kb.connect_closing() as conn:
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'ready', claim_lock = NULL, current_run_id = NULL WHERE id = ?", (card,))
    assert cli._cmd_claim_unheld(argparse.Namespace(task_id=card, review=False, ttl=None)) != 0
    assert "loop_host_stop_unconfirmed, waiting for pool-1 to confirm run" in capsys.readouterr().err
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, card).status == "ready"


def _fake_ssh(tmp_path, monkeypatch, answer):
    """An ``ssh`` on the PATH that records its stdin and prints ``answer``, and a pool that knows ``pool-1``."""
    from hermes_cli import kanban_worker_pool as kwp
    fake = tmp_path / "bin" / "ssh"
    fake.parent.mkdir()
    fake.write_text(f"#!/bin/sh\ncat >> {shlex.quote(str(tmp_path / 'asked'))}\nprintf '%s\\n' {shlex.quote(answer)}\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    host = PoolHost(name="pool-1", ssh_host="127.0.0.1", ssh_user="nobody", ssh_port=22, ssh_identity=None, slots=None,
                    capacity_pct=100.0, absence="", profiles=(), state="up", enabled=True, priority=0)
    monkeypatch.setattr(kwp, "load_pool", lambda *a, **k: ([host], []))


def test_the_dispatchers_tick_asks_the_host_over_ssh_and_takes_its_proof(card, tmp_path, monkeypatch, clock):  # health: allow F811 -- pytest fixtures
    """The tick itself, with the product's own asking: neither was run by a test, so the whole half could be unwired
    unseen."""
    from hermes_cli import kanban_db_dispatch as kbd, kanban_loop_host as klh
    run_id = _ended_run(card)
    _fake_ssh(tmp_path, monkeypatch, '{"here": true}\n{"dead": true, "proof": "scan", "log_size": 3}')
    with kb.connect_closing() as conn:
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'ready', claim_lock = NULL, current_run_id = NULL WHERE id = ?", (card,))
        kbd.detect_crashed_workers(conn)
        _answered(klh)
        assert json.loads((tmp_path / "asked").read_text(encoding="utf-8")) == {"fence": FENCE, "stop": True}
        kbd.detect_crashed_workers(conn)
        assert _ended_words(conn, run_id) == [{"how": "dead", "proof": "scan", "by": "dispatcher"}]
        assert klh._ask_stop({"host": "pool-9", "fence": FENCE, "commit": COMMIT}, card) is None     # no such host
        assert klh._ask_stop({"host": "pool-1", "fence": "../x", "commit": COMMIT}, card) is None
        assert klh._ask_stop({"host": "pool-1", "fence": FENCE, "commit": "main"}, card) is None


def test_a_reclaimed_stub_of_a_host_loop_has_the_time_its_host_needs_to_end_the_run_before_it_is_killed(card, tmp_path):  # health: allow F811 -- pytest fixtures
    """Where the dispatcher kills: a stub that takes 12 s over its end (the host's eight for the loop, then the
    kill) is not cut off at five, and any other worker still is."""
    from hermes_cli import kanban_db_dispatch as kbd, kanban_loop_host as klh
    slow = ("import signal, sys, time\nsignal.signal(signal.SIGTERM, lambda *_: (time.sleep(12), sys.exit(0)))\n"
            "print('up', flush=True)\ntime.sleep(600)")

    def reclaimed(conn, run_id):
        proc = subprocess.Popen([sys.executable, "-c", slow], stdout=subprocess.PIPE)
        try:
            assert proc.stdout.readline() == b"up\n"
            born = psutil.Process(proc.pid).create_time()
            return kbd._terminate_reclaimed_worker(
                proc.pid, f"{kb._host_prefix()}1", started_at=kbd._process_fingerprint(proc.pid),
                owner_window=(born - 1, born + 1, None), conn=conn, task_id=card, run_id=run_id)
        finally:
            proc.kill()
            proc.wait()

    with kb.connect_closing() as conn:
        run_id = kb.get_task(conn, card).current_run_id
        assert klh.term_polls(conn, run_id) == 10               # any other worker: five seconds, as before
        with kb.write_txn(conn):
            kb._append_event(conn, card, stub_mod.SENT, {"host": "pool-1", "commit": COMMIT, "fence": FENCE}, run_id=run_id)
        assert klh.term_polls(conn, run_id) / 2 > stub_mod.STOP_WAIT_SECONDS > loop_attach.STOP_SECONDS + loop_attach.KILL_SECONDS
        assert not reclaimed(conn, run_id).get("sigkill")


# -- a write that fails, an answer that is not the one asked for ---------------------------------------------------

def _spool(tmp_path, monkeypatch):
    from hermes_cli import kanban_loop_remote as loop_remote
    for name in ("req", "ans", "heard", "sound", "live"):
        (tmp_path / name).touch()
    for name in ("asked", "answered"):
        os.mkfifo(tmp_path / name)
    ended = threading.Event()
    link = loop_remote.Spool(str(tmp_path))
    link.watch(on_close=ended.set)                              # the product ends the process group here
    return link, ended, loop_remote.LinkClosed


def test_a_refused_tool_call_is_an_exception_that_no_caller_can_drop(tmp_path, monkeypatch):
    """The refusal was a return value once. A caller that did not look at it (the reader's probe around ``hold``)
    started the call."""
    from hermes_cli import kanban_loop_remote as loop_remote
    link, ended, _closed = _spool(tmp_path, monkeypatch)
    link.hold()                                                 # the stub has just proven itself: the call may start
    with open(tmp_path / "ans", "ab") as ans:
        ans.write(b'{"stop": true}\n')
    assert ended.wait(30)
    with pytest.raises(loop_remote.Held, match=r"this run is over \(it was told to stop\)\. Not started"):
        link.hold()


def test_only_the_answer_to_the_request_in_flight_is_taken(tmp_path, monkeypatch):
    link, _ended, _closed = _spool(tmp_path, monkeypatch)
    with open(tmp_path / "ans", "ab") as ans:
        ans.write(b'{"seq": 2, "answer": "to a request not made yet"}\n{"seq": 1, "answer": "one"}\n')
    assert link.request("tick") == "one"
    with open(tmp_path / "ans", "ab") as ans:
        ans.write(b'{"seq": 1, "answer": "one again"}\n{"seq": 2, "answer": "two"}\n')
    assert link.request("tick") == "two"


def test_a_request_that_could_not_be_written_ends_the_run_and_is_never_sent_later(tmp_path, monkeypatch):
    """A full disk for a moment. The request the model is told was not retried must stay unsent when space is back,
    or every later answer is the one before's."""
    link, ended, closed = _spool(tmp_path, monkeypatch)
    os.close(link._req)
    link._req = os.open(tmp_path / "req", os.O_RDONLY)          # every write fails, as on a full disk
    with pytest.raises(closed):
        link.request("tool", name="kanban_comment", args={"body": "lost"})
    assert ended.wait(30) and link.closed and not (tmp_path / "sound").exists() and not (tmp_path / "live").exists()
    link._req = os.open(tmp_path / "req", os.O_WRONLY | os.O_APPEND)       # space is back
    with pytest.raises(closed):
        link.request("tick")
    assert (tmp_path / "req").read_bytes() == b""


def test_a_run_ended_by_a_failed_write_says_so_on_the_card(card, tmp_path, capfd):  # health: allow F811 -- pytest fixtures
    script = _bare_loop(tmp_path, """
        link.watch()
        link.request("hello", home="/h", transcript="/h/state.db")
        os.close(link._req)
        link._req = os.open(os.devnull, os.O_RDONLY)            # every write fails, as on a full disk
        try:
            link.request("tick", progress_at=None)
        except r.LinkClosed:
            import time
            time.sleep(60)                                      # the group is ended under it
    """)
    code = stub_mod.serve(lambda: subprocess.Popen(attach_argv(script, tmp_path / "host-home"), stdin=subprocess.PIPE,
                                                   stdout=subprocess.PIPE, env=_host_env()),
                          {"env": {"HERMES_KANBAN_TASK": card}, "out": str(tmp_path / "s.json")}, stub_mod.Stub(COMMIT))
    lost = _events(card, stub_mod.LOST)
    assert code == stub_mod.INFRA_EXIT and len(lost) == 1
    assert "its disk is full or over a limit" in lost[0]["fault"] and "disk is full" in "".join(capfd.readouterr())
    assert [e["how"] for e in _events(card, stub_mod.ENDED)] == ["dead"]


def test_an_answer_line_a_dead_connection_cut_off_is_closed_before_the_next_word(tmp_path):
    (tmp_path / "ans").write_bytes(b'{"seq": 1, "answer": "whole"}\n{"seq": 2, "ans')
    loop_attach.say(tmp_path, {"stop": True})
    assert (tmp_path / "ans").read_bytes() == b'{"seq": 1, "answer": "whole"}\n{"seq": 2, "ans\n{"stop": true}\n'


def test_a_card_id_that_cannot_name_a_run_on_a_host_is_refused_by_the_stub(card, monkeypatch):  # health: allow F811 -- pytest fixtures
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_x/../../elsewhere")
    with pytest.raises(SystemExit, match="cannot name a run on a host"):
        stub_mod.Stub(COMMIT)


def test_the_runs_files_stay_until_the_stub_says_it_has_read_them(tmp_path):
    """A connection that ends at the host's word that the loop is gone has not said so: the next one reads the rest."""
    script = _bare_loop(tmp_path, """
        print("the loop's last words", flush=True)
    """)
    at = tmp_path / "host-home" / ".hermes-worker" / "loops" / FENCE
    first, reader = _attached(tmp_path, script, start={"env": {}})
    try:
        while "gone" not in (frame := json.loads(reader.line(60))):
            if "log" in frame:
                reader.take(frame["log"])
        first.stdin.close()                                     # no word that it was read
        assert first.wait(60) == 0 and b"last words" in (at / "log").read_bytes()
        again, two = _attached(tmp_path, script)
        try:
            _to_the_end(again, two)
            assert again.wait(60) == loop_attach.GONE and not at.exists()
        finally:
            again.kill()
    finally:
        first.kill()


# -- a large answer meets heavy output; output after the loop's own end; output without end -------------------------

@pytest.mark.slow_test(180, reason="when the two ends block each other, the wait for that is two minutes")
def test_a_large_answer_and_heavy_output_do_not_block_each_other(card, tmp_path, monkeypatch, capfd):  # health: allow F811 -- pytest fixtures
    """Each end used to write before it read. With 3 MB one way and 3 MB the other over a real ssh connection both
    writes stalled for good: the board call was made, and its answer never arrived."""
    big = 8 << 20
    script = _loop(tmp_path, f"""
        r.forward_board(link)
        link.request("hello", home="/h", transcript="/h/state.db")
        sys.stdout.write("o" * {big})
        sys.stdout.flush()
        seen["answer"] = len(link.request("tick", progress_at=None)[0])
        save()
        from hermes_cli import kanban_worker_exit
        kanban_worker_exit.write_exit_status(0, model_turn_completed=True)
    """)

    class Wordy(stub_mod.Stub):
        def on_tick(self, msg):
            return ["a" * big]

    procs = []

    def connect():
        procs.append(subprocess.Popen(attach_argv(script, tmp_path / "host-home"), stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, env=_host_env()))
        return procs[-1]

    monkeypatch.setattr(stub_mod, "_die", lambda signum: None)
    stub = Wordy(COMMIT)
    stuck = threading.Timer(120, os.kill, (os.getpid(), signal.SIGTERM))    # what ends the stub when both ends wait
    stuck.start()
    try:
        code = stub_mod.serve(connect, {"env": {"HERMES_KANBAN_TASK": card}, "out": str(tmp_path / "seen.json")}, stub)
    except stub_mod._Stopped:
        pytest.fail("the stub and the attach blocked each other")
    finally:
        stuck.cancel()
        for proc in procs:
            proc.kill()
        _stop_left_over(tmp_path, stub.fence)
    assert code == 0 and json.loads((tmp_path / "seen.json").read_text(encoding="utf-8"))["answer"] == big
    assert "".join(capfd.readouterr()).count("o") >= big


def test_what_a_child_prints_after_the_loop_itself_ended_is_read_before_the_host_says_gone(card, tmp_path, capfd):  # health: allow F811 -- pytest fixtures
    """The loop's exit used to be the end of its output. A child that still held the output open wrote into a file
    the host had removed."""
    script = _loop(tmp_path, """
        import subprocess
        r.forward_board(link)
        link.request("hello", home="/h", transcript="/h/state.db")
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2); print('the child, after its parent', flush=True)"])
        from hermes_cli import kanban_worker_exit
        kanban_worker_exit.write_exit_status(0, model_turn_completed=True)
    """)
    stub = stub_mod.Stub(COMMIT)
    code = stub_mod.serve(lambda: subprocess.Popen(attach_argv(script, tmp_path / "host-home"), stdin=subprocess.PIPE,
                                                   stdout=subprocess.PIPE, env=_host_env()),
                          {"env": {"HERMES_KANBAN_TASK": card}, "out": str(tmp_path / "s.json")}, stub)
    assert code == 0 and "the child, after its parent" in "".join(capfd.readouterr())
    assert not (tmp_path / "host-home" / ".hermes-worker" / "loops" / stub.fence).exists()


def test_output_without_end_is_kept_as_its_first_and_last_bytes_and_the_log_says_what_was_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(loop_attach, "LOG_HEAD", 10)            # 32 MiB in the product
    monkeypatch.setattr(loop_attach, "LOG_TAIL", 6)             # 8 MiB
    (tmp_path / "sound").touch()
    log = os.open(tmp_path / "log", os.O_CREAT | os.O_WRONLY | os.O_APPEND)
    kept = loop_attach.Kept(log, tmp_path)
    for piece in (b"0123456", b"789abcdefgh", b"ijklmnop", b"qrstuvwxyz"):
        kept.take(piece)
    assert (tmp_path / "log").read_bytes() == b"0123456789"     # the first bytes are there as they come
    kept.end()
    os.close(log)
    assert (tmp_path / "log").read_bytes() == (
        b"0123456789\n[loop output: 20 bytes were dropped here; this log keeps the first 10 bytes and the last 6]\nuvwxyz")
    assert (tmp_path / "sound").exists()
    full = loop_attach.Kept(os.open(tmp_path / "log", os.O_RDONLY), tmp_path)      # a write that fails
    full.take(b"more")
    assert full.failed and not (tmp_path / "sound").exists()
