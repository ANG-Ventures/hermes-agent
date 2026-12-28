"""Mixed versions across a deploy of the loop that outlives its connection (t_49ce70da).

The dispatcher inside a gateway keeps its code in memory until that gateway restarts, which can be a day after the
files were deployed. It starts the new stub with what the old code told a stub, and it starts a card's next run as
soon as the stub is gone: it knows no wait for the host's proof that the last run is dead. In the rig a loop then
worked on for 15 minutes beside the card's next run. So only a dispatcher that says it waits gets a loop that
outlives its connection; any other gets a ``tied`` run, which ends with its connection as it did before.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_loop_stub as stub_mod

from tests.hermes_cli import test_kanban_loop_host as rig
from tests.hermes_cli.test_kanban_loop_host import COMMIT, _REAL_SPAWN, _capture, _events, _table, attach_argv
from tests.hermes_cli.test_kanban_loop_reattach import (
    _alive, _attached, _bare_loop, _host_env, _request, _send, _stop, _stop_left_over)
from tests.hermes_cli.test_kanban_pause_hold import _no_real_spawn, home  # noqa: F401
from tests.waiting import wait_until

card = rig.card          # fixture
pytestmark = [pytest.mark.platforms("linux"), pytest.mark.usefixtures("execution_from_env")]      # the host's proof reads /proc; the macOS scan is `ps`

_LIVES = """
        import time
        link.watch()                                    # the product's: a stop ends this process group
        with open({pid!r}, "w") as f:
            f.write(str(os.getpid()))
        link.request("hello", home="/h", transcript="/h/state.db")
        while True:
            time.sleep(0.1)
"""


@pytest.mark.parametrize("tied, ends, lives", [(True, "closed", False), (True, "SIGTERM", False), (False, "closed", True)])
def test_a_tied_run_ends_with_its_connection_and_no_other_does(tmp_path, tied, ends, lives):
    """The host's half: a run whose header says ``tied`` ends with its connection, however that ends."""
    pid = tmp_path / "pid"
    script = _bare_loop(tmp_path, _LIVES.format(pid=str(pid)))
    proc, reader = _attached(tmp_path, script, start={"env": {}}, **({"tied": True} if tied else {}))
    try:
        assert _request(reader)["op"] == "hello"
        _send(proc, {"seq": 1, "answer": None})
        loop = int(pid.read_text(encoding="utf-8"))
        if ends == "closed":
            proc.stdin.close()
        else:
            proc.send_signal(signal.SIGTERM)
        proc.wait(60)
        if lives:
            assert _alive(loop)                                 # it outlives its connection: the point of this file
        else:
            assert not _alive(loop)                             # ended before the connection's process was
    finally:
        proc.kill()
        assert _stop(tmp_path)[0]["dead"] is True
    assert not _alive(loop)


def test_the_stub_of_a_tied_run_connects_once_and_a_lost_connection_is_a_lost_run(card, tmp_path, capfd):
    """The stub's half of the same: it does not connect again, and the run is lost, as on the code before."""
    pid = tmp_path / "pid"
    script = _bare_loop(tmp_path, _LIVES.format(pid=str(pid)))
    made, env = [], _host_env()

    def connect():
        made.append(subprocess.Popen(attach_argv(script, tmp_path / "host-home"), stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, env=env))
        return made[-1]

    def drop():
        wait_until(lambda: _events(card, stub_mod.STARTED), timeout=60)
        made[0].send_signal(signal.SIGTERM)

    dropper = threading.Thread(target=drop, daemon=True)
    dropper.start()
    stub = stub_mod.Stub(COMMIT)
    try:
        code = stub_mod.serve(connect, {"env": {"HERMES_KANBAN_TASK": card}}, stub, tied=True)
    finally:
        dropper.join(60)
        _stop_left_over(tmp_path, stub.fence)
    assert code == stub_mod.INFRA_EXIT, "".join(capfd.readouterr())[-3000:]
    assert len(made) == 1 and len(_events(card, stub_mod.LOST)) == 1 and _events(card, stub_mod.REATTACHED) == []
    assert not _alive(int(pid.read_text(encoding="utf-8")))


@pytest.mark.parametrize("says, tied", [(None, True), ("1", False)])
def test_a_loop_outlives_its_connection_only_for_a_dispatcher_that_says_it_waits(card, monkeypatch, says, tied):
    """The stub's first look: a dispatcher that did not say it waits gets a tied run."""
    got = []
    if says:
        monkeypatch.setenv(stub_mod.WAITS_ENV, says)
    monkeypatch.setattr(stub_mod, "ssh_argv", lambda *a: ["true"])
    monkeypatch.setattr(stub_mod, "serve", lambda connect, start, stub, tied: got.append(tied) or 0)
    assert stub_mod.main() == 0
    assert got == [tied] and stub_mod.WAITS_ENV not in os.environ


def test_todays_dispatcher_says_it_waits(card, monkeypatch, tmp_path):
    _table(kb.kanban_home(), "pool-1")
    told = _capture(_REAL_SPAWN, monkeypatch, tmp_path, "do it\nloop: host\n")["kw"]["env"]
    assert told[stub_mod.WAITS_ENV] == "1" and told[stub_mod.COMMIT_ENV] == COMMIT
