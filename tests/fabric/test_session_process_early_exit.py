"""A session process that ends before its hello: the chat is told at once and why, and the lease of its turn goes back.

Measured on 2026-12-31 and 2027-01-02: a pool computer without the gateway's build left the chat waiting 90 s for
"did not start". The real connection code and the real remote command, in a local shell instead of over ssh."""
import asyncio
import subprocess
import sys
import time

import pytest

from fabric.session import stub
from tests.fabric.test_session_host import SID, Connection, Rig
from tests.waiting import async_wait_until

COMMIT = "bd89e1c91147" + "0" * 28
HELLO = "import json; print(json.dumps({'op': 'hello', 'boot': 'boot-1'}), flush=True); "


@pytest.fixture
def rig_of(tmp_path, monkeypatch):
    """``rig_of(argv)``: a gateway whose connection to any computer is the local command *argv*."""
    monkeypatch.setenv("HERMES_USAGE_REGISTRY", str(tmp_path / "no-registry.json"))
    monkeypatch.setattr("hermes_cli.kanban_loop_stub.runtime_commit", lambda: COMMIT)
    started = []

    def make(argv):
        rig = Rig(tmp_path, monkeypatch)
        del rig.hosts._process      # the real one
        rig.hosts._ssh_argv = lambda _host, commit: argv(commit)

        def spawn(*args, **kwargs):
            started.append(subprocess.Popen(*args, **kwargs))
            return started[-1]
        rig.hosts._spawn = spawn
        return rig
    yield make
    for proc in started:
        proc.kill()
        proc.wait()


def no_build(tmp_path):
    from hermes_cli.kanban_loop_stub import boot_remote
    return lambda commit: ["env", f"HOME={tmp_path}", "bash", "-c", boot_remote(commit, stub.ENTRY)]


async def refused(rig, host="host-a", **more):
    """(the line, the seconds it took) of a message whose session process did not start."""
    at = time.monotonic()
    with pytest.raises(stub.HostUnavailable) as failed:
        await asyncio.wait_for(rig.message(host, **more), 30)
    return str(failed.value), time.monotonic() - at


def test_a_computer_without_the_gateways_build_is_said_at_once_and_the_lease_goes_back(tmp_path, rig_of):
    async def run():
        rig = rig_of(no_build(tmp_path))
        line, took = await refused(rig)
        assert took < 5
        assert "host-a has no build of commit bd89e1c91147" in line and "Nothing ran." in line
        assert "`/host clear` runs the chat here" in line and "deploy" in line
        assert rig.coord.row["host"] == "host-a" and rig.coord.row["released"]
        assert await rig.message("") is None        # what the line promises: it runs here
    asyncio.run(run())


@pytest.mark.parametrize("code", [1, 255])
def test_any_other_early_exit_names_its_code_as_fast_and_the_lease_goes_back(rig_of, code):
    async def run():
        rig = rig_of(lambda _commit: [sys.executable, "-c", f"raise SystemExit({code})"])
        line, took = await refused(rig)
        assert took < 5 and f"exit code {code}" in line and "host-a" in line and "no build" not in line
        assert rig.coord.row["released"]
    asyncio.run(run())


def test_a_process_that_ends_before_it_read_a_long_start_message_still_says_why(tmp_path, rig_of, monkeypatch):
    """The profile home is sent first. Larger than a pipe holds, its write fails when the far side is gone."""
    monkeypatch.setattr("hermes_cli.kanban_loop_stub.home_tar", lambda _home: b"x" * 2_000_000)

    async def run():
        line, took = await refused(rig_of(no_build(tmp_path)))
        assert took < 5 and "no build of commit bd89e1c91147" in line
    asyncio.run(run())


def test_a_slow_start_that_lives_is_waited_for_and_gets_the_turn(tmp_path, rig_of):
    go = tmp_path / "go"
    far = ("import pathlib, sys, time\n"
           f"while not pathlib.Path({str(go)!r}).exists(): time.sleep(0.05)\n"
           + HELLO + "sys.stdin.read()")

    async def run():
        rig = rig_of(lambda _commit: [sys.executable, "-c", far])
        waiting = asyncio.ensure_future(rig.message("host-a"))
        await async_wait_until(lambda: rig.hosts._processes)
        done, _ = await asyncio.wait({waiting}, timeout=stub.EXIT_WAIT_S + 1)
        assert not done and not rig.coord.row.get("released")
        go.touch()
        await async_wait_until(lambda: rig.hosts._turns or waiting.done(), timeout=20)
        assert rig.hosts._turns and not rig.coord.row.get("released")
        waiting.cancel()
        await asyncio.wait({waiting})
        rig.hosts.close()
    asyncio.run(run())


def test_a_start_that_lives_and_never_says_hello_ends_at_the_wait_and_the_lease_goes_back(rig_of, monkeypatch):
    monkeypatch.setattr(stub, "HELLO_WAIT_S", 2.0)

    async def run():
        rig = rig_of(lambda _commit: [sys.executable, "-c", "import sys; sys.stdin.read()"])
        line, took = await refused(rig)
        assert took >= 2 and "did not start. Nothing ran." in line and rig.coord.row["released"]
    asyncio.run(run())


def test_a_lease_an_earlier_process_there_may_still_work_under_is_not_given_back(tmp_path, rig_of):
    """The chat ran on host-a and this gateway has no word that it left: what it runs there is not known, and the
    line names the way that works for such a chat."""
    async def run():
        rig = rig_of(no_build(tmp_path))
        stub.note_placed(tmp_path, SID, "host-a")
        line, _took = await refused(rig, has_history=True)
        assert not rig.coord.row.get("released") and stub.was_placed(tmp_path) == {SID: "host-a"}
        assert "`/host clear --force` runs the chat here once host-a has been quiet" in line
    asyncio.run(run())


def test_a_lease_is_not_given_back_within_45_s_of_a_turn_sent_to_that_computer(tmp_path, rig_of):
    """The connection dropped before host-a held the session, so the place was put back; a process that did not
    notice yet may have that turn."""
    async def run():
        rig = rig_of(no_build(tmp_path))
        rig.coord.row = {"host": "host-a", "epoch": 1, "at": rig.now[0] - 44}
        rig.hosts._sent_at[SID, "host-a"] = rig.now[0] - 44
        await refused(rig)
        assert not rig.coord.row.get("released")
        rig.now[0] += 1
        await refused(rig)
        assert rig.coord.row["released"]
    asyncio.run(run())


def test_after_a_failed_start_another_computer_takes_the_chat_without_a_wait(tmp_path, rig_of):
    async def run():
        rig = rig_of(no_build(tmp_path))
        await refused(rig)
        there = Connection("boot-b")
        there.host = "host-b"

        async def process(*_a):
            return there
        rig.hosts._process = process
        waiting = asyncio.ensure_future(rig.message("host-b"))
        await async_wait_until(lambda: there.sent or waiting.done())
        assert there.sent and rig.coord.row["host"] == "host-b" and rig.coord.row["epoch"] == 2
        waiting.cancel()
        await asyncio.wait({waiting})
    asyncio.run(run())
