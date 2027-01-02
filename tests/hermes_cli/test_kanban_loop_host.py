"""``loop: host`` (t_bae4dadb): a worker's agent loop on its pool host, behind a stub on the board's host.

The fake loop below is a real child process on a local pipe running the real loop-side forwarder, so both halves of the
protocol are exercised; only ssh and the agent are missing.
"""
from __future__ import annotations

import ast
import base64
import contextlib
import dataclasses
import hashlib
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import textwrap
import threading
import time
import types
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_graph
from hermes_cli import kanban_loop_host as loop_host
from hermes_cli import kanban_loop_remote as loop_remote
from hermes_cli import kanban_loop_stub as stub_mod
from hermes_cli import kanban_pause_hold
from hermes_cli import studio_agent_pause
from hermes_cli.kanban_worker_pool import PoolHost

from tests.hermes_cli.test_agent_start_line import _starts, load  # noqa: F401  (fixture)
from tests.hermes_cli.test_kanban_pause_hold import GONE_PID, _no_real_spawn, _plan, home  # noqa: F401  (fixtures)
from tests.waiting import wait_until

pytestmark = [pytest.mark.platforms("linux", "macos"), pytest.mark.usefixtures("execution_from_env")]

REPO = Path(__file__).resolve().parents[2]
_REAL_SPAWN = kbd._default_spawn        # captured before the autouse fixture replaces it
COMMIT = "a" * 40

_FAKE_LOOP = """
import json, os, sys
sys.path.insert(0, @REPO@)
from hermes_cli import kanban_loop_remote as r
link = r.Spool(sys.argv[1])
start = link.read_start()
os.environ.update(start["env"], HERMES_KANBAN_OWNER_PID=str(os.getpid()), HERMES_KANBAN_DB=r.NO_BOARD)
from agent.execution import enter_process_from_env
enter_process_from_env()
link.watch(on_close=lambda: None)
seen = {"env": sorted(os.environ)}
def save():
    with open(start["out"], "w", encoding="utf-8") as f:
        json.dump(seen, f)
from tools import kanban_tools as kt
from tools.registry import registry
def call(name, args):
    return registry.get_entry(name).handler(args)
"""


_ATTACH = """
import os, sys
sys.path.insert(0, @REPO@)
os.environ["HOME"] = sys.argv[2]
from hermes_cli import kanban_loop_attach as a
a.loop_argv = lambda at: [sys.executable, sys.argv[1], str(at)]
# Only a cgroup a test made: in a pool host's worker the tests' own holds that worker too, and the end of a run kills it.
a._SCOPE = a.re.compile(a._SCOPE.pattern.replace("session-", "session-test", 1))
@PATCH@
a.main()
"""


def attach_argv(script, host_home, patch=""):
    """argv of a connection to this machine: the real attach, which starts ``script`` as the run's loop. The attach
    keeps and sweeps its loops under its home, so that is always a directory of the test: on a pool host the
    account's own holds the loops of real runs. ``patch`` is a line of Python that shortens a wait of the attach
    (``a``) for this connection."""
    return [sys.executable, "-c", _ATTACH.replace("@REPO@", repr(str(REPO))).replace("@PATCH@", patch), str(script),
            str(host_home)]


def _profile(root, name="alpha", config=None, env="RIG_KEY=sk-rig-0123456789abcdef\n"):
    """A worker profile whose provider logs in with a variable of its ``.env``, unless ``config`` says otherwise."""
    at = root / "profiles" / name
    at.mkdir(parents=True, exist_ok=True)
    at.joinpath(".env").write_text(env, encoding="utf-8")
    at.joinpath("config.yaml").write_text(json.dumps(config or {
        "model": {"default": "y", "provider": "rig"},
        "providers": {"rig": {"base_url": "http://rig.test/v1", "key_env": "RIG_KEY"}}}), encoding="utf-8")


@pytest.fixture
def card(home, monkeypatch, tmp_path, execution_from_env):
    """A claimed card, with this process as its worker: what the dispatcher hands the stub."""
    monkeypatch.setattr(stub_mod, "runtime_commit", lambda: COMMIT)
    _profile(home)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it\nloop: host\n")
        task = kb.claim_task(conn, tid)
    for key, value in {
        "HERMES_KANBAN_TASK": tid, "HERMES_KANBAN_RUN_ID": str(task.current_run_id),
        "HERMES_KANBAN_CLAIM_LOCK": task.claim_lock, "HERMES_KANBAN_OWNER_PID": str(os.getpid()),
        "HERMES_KANBAN_DB": str(kb.kanban_db_path()), "HERMES_KANBAN_WORKSPACE": str(tmp_path),
        "HERMES_PROFILE": "alpha", "KANBAN_WORKER_PLACEMENT": json.dumps({"host": "pool-1"}),
    }.items():
        monkeypatch.setenv(key, value)
    return tid


def _serve(tmp_path, script, stub=None):
    """Run the stub against ``script`` (a fake loop); returns (exit code, what the loop saw)."""
    path, out = tmp_path / "loop.py", tmp_path / "seen.json"
    path.write_text(_FAKE_LOOP.replace("@REPO@", repr(str(REPO))) + textwrap.dedent(script), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_KANBAN_", "KANBAN_"))}
    start = {"env": {"HERMES_KANBAN_TASK": os.environ["HERMES_KANBAN_TASK"]}, "out": str(out)}
    code = stub_mod.serve(lambda: subprocess.Popen(attach_argv(path, tmp_path / "host-home"), stdin=subprocess.PIPE,
                                                   stdout=subprocess.PIPE, env=env),
                          start, stub or stub_mod.Stub(COMMIT))
    return code, json.loads(out.read_text(encoding="utf-8")) if out.exists() else None


def _events(tid, kind):
    with kb.connect_closing() as conn:
        return [e.payload for e in kb.list_events(conn, tid) if e.kind == kind]


# -- group 1: the stub against a fake loop on a pipe ----------------------------------------------------------------

def test_every_board_verb_returns_the_handlers_own_answer(card, tmp_path, monkeypatch):
    import tools.kanban_tools  # noqa: F401  (registers the toolset)
    from tools.registry import registry
    names = [e.name for e in registry.get_all_entries() if e.toolset == "kanban"]
    assert len(names) >= 16
    for name in names:
        monkeypatch.setattr(registry.get_entry(name), "handler",
                            lambda args, _n=name, **kw: json.dumps({"verb": _n, "got": args}))
    code, seen = _serve(tmp_path, """
        r.forward_board(link)
        link.request("hello", home="/h", transcript="/h/state.db")
        names = [e.name for e in registry.get_all_entries() if e.toolset == "kanban"]
        seen["answers"] = {n: call(n, {"probe": n}) for n in names}
        save()
        from hermes_cli import kanban_worker_exit
        kanban_worker_exit.write_exit_status(0, model_turn_completed=True)
    """)
    assert code == 0
    assert seen["answers"] == {n: json.dumps({"verb": n, "got": {"probe": n}}) for n in names}
    assert _events(card, stub_mod.STARTED)[0]["transcript"] == "/h/state.db"


def test_real_handlers_write_the_board_and_another_cards_id_is_refused(card, tmp_path):
    with kb.connect_closing() as conn:
        other = kb.create_task(conn, title="other", assignee="alpha", body="x")
    code, seen = _serve(tmp_path, f"""
        r.forward_board(link)
        link.request("hello", home="/h", transcript="/h/state.db")
        seen["comment"] = call("kanban_comment", {{"task_id": {card!r}, "body": "from the host"}})
        seen["foreign"] = [call("kanban_complete", {{"task_id": {other!r}, "summary": "stolen"}}),
                           call("kanban_block", {{"task_id": {other!r}, "reason": "stolen"}})]
        seen["show"] = call("kanban_show", {{}})
        save()
    """)
    assert json.loads(seen["comment"])["ok"] is True
    assert json.loads(seen["show"])["task"]["id"] == card
    from hermes_cli.kanban_db_board_registry import worker_scope_refusal
    assert [json.loads(a)["error"] for a in seen["foreign"]] == [worker_scope_refusal(card, other)] * 2
    with kb.connect_closing() as conn:
        assert [c.body for c in kb.list_comments(conn, card)] == ["from the host"]
        assert kb.get_task(conn, other).status == "ready"
    assert not {"HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_CLAIM_LOCK", "KANBAN_OPERATOR_TOKEN"} & set(seen["env"])


def test_only_board_tools_are_reachable_and_the_studio_gate_runs_first(card):
    stub = stub_mod.Stub(COMMIT)
    assert "not a board tool" in stub.on_tool({"name": "terminal", "args": {"command": "id"}})
    asked = []
    stub.gates = [lambda **kw: asked.append(kw["tool_name"]) or {"action": "block", "message": "gate says no"}]
    assert json.loads(stub.on_tool({"name": "kanban_comment", "args": {"task_id": card, "body": "x"}})) == {
        "error": "gate says no"}
    assert asked == ["kanban_comment"]
    with kb.connect_closing() as conn:
        assert kb.list_comments(conn, card) == []


def test_one_tick_beats_and_brings_the_operators_note(card, tmp_path, monkeypatch):
    from tools import kanban_tools as kt
    monkeypatch.setattr(kt, "_COMMENT_POLL_MIN_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(kt, "_auto_heartbeat_last_attempt", float("-inf"))
    monkeypatch.setattr(kt, "_comment_poll_last_attempt", float("-inf"))
    monkeypatch.setattr(kt, "_comment_watermark", {})
    stub = stub_mod.Stub(COMMIT)
    assert stub.on_tick({}) == []                       # seeds the watermark
    with kb.connect_closing() as conn:
        kb.add_comment(conn, card, "ace", "use the other door")
    _, seen = _serve(tmp_path, """
        r.forward_board(link)
        class Agent:
            got = []
            def steer(self, text): self.got.append(text); return True
        kt.heartbeat_current_worker_from_env(progress_at=1.0)
        seen["first"] = kt.inject_new_comments_from_env(Agent())
        seen["second"] = kt.inject_new_comments_from_env(Agent())   # inside TICK_SECONDS: no request
        seen["notes"] = Agent.got
        save()
    """, stub)
    assert (seen["first"], seen["second"]) == (True, False)
    assert len(seen["notes"]) == 1 and "use the other door" in seen["notes"][0]
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, card).last_heartbeat_at


def test_a_late_tick_does_not_hold_the_turn_and_its_note_is_delivered_later(card, tmp_path):
    """t_49f10888: the Studio's board was locked, the stub answered minutes later, and the loop's turn waited for it."""
    class Late(stub_mod.Stub):
        ticks = 0

        def on_tick(self, msg):
            self.ticks += 1
            threading.Event().wait(5)       # health: allow HX013 -- the late answer is the behaviour under test
            return ["late note"]

    stub = Late(COMMIT)
    _, seen = _serve(tmp_path, """
        import threading, time
        r.forward_board(link)
        class Agent:
            got = []
            def steer(self, text): self.got.append(text); return True
        seen["longest"], end = 0, time.monotonic() + 60
        while not Agent.got and time.monotonic() < end:
            began = time.monotonic()
            kt.inject_new_comments_from_env(Agent())
            seen["longest"] = max(seen["longest"], time.monotonic() - began)
            threading.Event().wait(0.05)
        seen["notes"] = Agent.got
        save()
    """, stub)
    assert seen["notes"] == ["late note"] and stub.ticks == 1
    assert seen["longest"] < 4.5


def test_a_tick_skipped_behind_a_late_one_stays_due(card, tmp_path):
    """Prism 36fe7cca96ce: the skipped tick counted as made, so an operator's note waited one more interval."""
    _, seen = _serve(tmp_path, """
        import threading, time, types
        r.forward_board(link)
        clock, asked, answer, send = [100.0], [], threading.Event(), link.request
        def late(op, **kw):
            asked.append(clock[0])
            answer.wait(30)
            return []
        link.request = late
        r.time = types.SimpleNamespace(monotonic=lambda: clock[0])
        class Agent:
            def steer(self, text): return True
        kt.inject_new_comments_from_env(Agent())
        clock[0] += r.TICK_SECONDS
        kt.inject_new_comments_from_env(Agent())            # due, but the first is still being asked
        answer.set()
        end = time.monotonic() + 20
        while len(asked) < 2 and time.monotonic() < end:
            kt.inject_new_comments_from_env(Agent())        # the clock stands still: only a tick left due is asked
            threading.Event().wait(0.02)
        r.time, link.request = time, send
        seen["waited"] = [t - 100.0 for t in asked]
        seen["interval"] = r.TICK_SECONDS
        save()
    """)
    assert seen["waited"] == [0.0, seen["interval"]]


def test_an_exit_receipt_the_stub_did_not_answer_is_reported_again(card, tmp_path, monkeypatch):
    receipt = tmp_path / "exit.json"
    monkeypatch.setenv("HERMES_KANBAN_EXIT_FILE", str(receipt))
    code, seen = _serve(tmp_path, """
        r.forward_board(link)
        from hermes_cli import kanban_worker_exit
        send = link.request
        def busy(op, **kw):
            raise r.LinkClosed(op)              # another request held the connection past the wait
        link.request = busy
        kanban_worker_exit.write_exit_status(5)
        seen["unanswered"] = link.receipt
        link.request = send
        kanban_worker_exit.report_exit(SystemExit(5))       # what main() does while there is no receipt
        seen["answered"] = link.receipt
        save()
    """)
    assert (seen["unanswered"], seen["answered"], code) == (False, True, 5)
    assert json.loads(receipt.read_text(encoding="utf-8"))["exit_code"] == 5


@pytest.mark.parametrize("gone, code", [(True, 1), (False, 1), (True, 0)])
def test_a_failed_exit_of_a_loop_whose_code_was_removed_says_so_last(card, tmp_path, monkeypatch, capfd, gone, code):
    """t_65898df2: the host pruned the loop's generation; the board said only that a worker exited 1. The dispatcher
    quotes the end of the run log, so the line comes after everything the loop printed on its way out."""
    receipt = tmp_path / "exit.json"
    monkeypatch.setenv("HERMES_KANBAN_EXIT_FILE", str(receipt))
    stderr = os.dup(2)
    os.dup2(1, 2)       # one file for the stub and ssh, as the run log is
    got, _ = _serve(tmp_path, f"""
        import atexit
        r.forward_board(link)
        link.request("hello", home="/h", transcript="/h/state.db")
        if {gone}:
            r.__file__ = "/no/such/gen-aaaaaaaaaaaa/checkout/hermes_cli/kanban_loop_remote.py"
        atexit.register(lambda: print("No module named 'hermes_cli.gateway_agent'", file=sys.stderr, flush=True))
        from hermes_cli import kanban_worker_exit
        kanban_worker_exit.report_exit(SystemExit({code}))
    """)
    os.dup2(stderr, 2)
    os.close(stderr)
    last = capfd.readouterr().out.strip().splitlines()[-1]
    assert got == code == json.loads(receipt.read_text(encoding="utf-8"))["exit_code"]
    assert (f"code generation {COMMIT[:12]} was removed on pool-1 under the loop" in last) == (gone and code == 1), last


def test_end_of_file_is_an_infrastructure_exit_until_the_fourth_loss(card, tmp_path):
    script = """
        r.forward_board(link)
        link.request("hello", home="/h", transcript="/h/state.db")
        os._exit(255)
    """
    codes = [_serve(tmp_path, script)[0] for _ in range(4)]
    assert codes == [stub_mod.INFRA_EXIT] * 3 + [1]
    assert stub_mod.INFRA_EXIT in kb.KANBAN_INFRA_EXIT_CODES
    assert len(_events(card, stub_mod.LOST)) == 4


def test_a_refused_start_requeues_and_counts_against_the_host_for_that_commit(card, root, tmp_path, monkeypatch):
    _table(root, "pool-1", "pool-2")
    assert _serve(tmp_path, "sys.exit(96)")[0] == stub_mod.INFRA_EXIT
    assert _events(card, stub_mod.LOST) == []
    with kb.connect_closing() as conn:
        assert stub_mod.opted_in(kb.get_task(conn, card))
        assert loop_host.refused_by(conn, card) == {"pool-1"}
        monkeypatch.setattr(stub_mod, "runtime_commit", lambda: "b" * 40)       # a deploy asks the host again
        assert loop_host.refused_by(conn, card) == frozenset()


@pytest.mark.parametrize("assignee", ["human:apollo", "_review-hold", "no-such-profile"])
def test_a_card_whose_assignee_is_no_profile_does_not_loop_on_a_host_and_does_not_raise(card, assignee):
    """A dispatch tick asks this about review rows too; an exception here ends the whole tick."""
    with kb.connect_closing() as conn:
        task = kb.get_task(conn, card)
    task.assignee = assignee
    assert stub_mod.opted_in(task) is False


def test_the_host_refuses_another_commit():
    from hermes_cli import kanban_loop_remote as remote
    with pytest.raises(SystemExit, match="not " + "0" * 40):
        remote.check_ready({"commit": "0" * 40})


# -- group 1c: a deploy while the run lives (t_d0245a39) ------------------------------------------------------------

_DEPLOYED_STUB = """
import os, sys
from hermes_cli import kanban_loop_stub as stub
stub.ssh_argv = lambda commit, task: [sys.executable, "-c", os.environ["RIG_ATTACH"], os.environ["RIG_LOOP"],
                                         os.environ["HOME"]]
sys.exit(stub.main())
"""

_NOT_PRODUCT = ("tests", "apps", "evals", "scripts", "skills", "optional-skills", ".github")


def _git(tree, *args):
    subprocess.run(["git", "-C", str(tree), "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args],
                   check=True, capture_output=True, timeout=120)


@pytest.fixture
def studio(card, tmp_path, monkeypatch):
    """A stub on a checkout and a linked venv of its own, its loop, and an ``ssh`` that reaches this machine.
    ``run(script, deploy)`` calls ``deploy(tree)`` once the loop is connected and then lets ``script`` make its calls."""
    site = Path(sysconfig.get_path("purelib"))
    venv = tmp_path / "venv.rel-a"
    (venv / "bin").mkdir(parents=True)
    base = Path(sys._base_executable)
    (venv / "bin" / "python").symlink_to(base)
    (venv / "pyvenv.cfg").write_text(f"home = {base.parent}\ninclude-system-site-packages = false\n", encoding="utf-8")
    lib = venv / "lib" / site.parent.name
    lib.mkdir(parents=True)
    (lib / "site-packages").symlink_to(site)
    (tmp_path / "venv").symlink_to(venv)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "venv" / "bin" / "python"))
    tree, bin_dir = tmp_path / "studio", tmp_path / "bin"
    names = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", "-co", "--exclude-standard", "--", "*.py", "*.yaml",
                            "*.json", "*.toml", *(f":!{d}/" for d in _NOT_PRODUCT)],
                           check=True, capture_output=True, timeout=60).stdout.decode().split("\0")
    for name in filter(None, names):
        if (REPO / name).is_file():
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO / name, tree / name)
    _git(tree, "init", "-q")
    _git(tree, "add", "-Af")
    _git(tree, "commit", "-qm", "X")
    bin_dir.mkdir()
    remote = 'while [ "$1" != -- ]; do shift; done; shift 2; exec bash -c "$*"'
    for tool, does in (("ssh", remote), ("scp", "exit 1")):
        (bin_dir / tool).write_text(f"#!/usr/bin/env bash\n{does}\n", encoding="utf-8")
        (bin_dir / tool).chmod(0o755)
    ready, go, out, loop = (tmp_path / n for n in ("ready", "go", "seen.json", "loop.py"))

    def run(script, deploy):
        head = _FAKE_LOOP.replace("@REPO@", repr(str(REPO))).replace('start["out"]', repr(str(out)))
        loop.write_text(head + textwrap.dedent(f"""
            import time
            r.forward_board(link)
            link.request("hello", home="/h", transcript="/h/state.db")
            open({str(ready)!r}, "w").close()
            while not os.path.exists({str(go)!r}):
                time.sleep(0.05)
        """) + textwrap.dedent(script), encoding="utf-8")
        env = {**os.environ, "PYTHONPATH": str(tree), "PATH": f"{bin_dir}:{os.environ['PATH']}", "RIG_LOOP": str(loop),
               "RIG_ATTACH": attach_argv(loop, tmp_path)[2],
               "TERMINAL_ENV": "ssh", "TERMINAL_SSH_HOST": "pool-1.test", "TERMINAL_SSH_USER": "worker",
               "HOME": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"}
        env["HERMES_KANBAN_OWNER_PID"] = "pending"
        log = tmp_path / "stub.log"
        with open(log, "wb") as sink:
            python = stub_mod.stub_argv([])[:2]
            proc = subprocess.Popen([*python, "-c", _DEPLOYED_STUB], env=env, stdout=sink, stderr=sink)
        try:
            wait_until(lambda: ready.exists() or proc.poll() is not None, timeout=120)
            assert ready.exists(), log.read_text(encoding="utf-8")[-3000:]
            deploy(tree)
            go.touch()
            code = proc.wait(180)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
        assert out.exists(), log.read_text(encoding="utf-8")[-3000:]
        return code, json.loads(out.read_text(encoding="utf-8"))
    return run


def _renamed(tree):
    """The deploy of 2026-12-25: a name the file tools import from ``agent.file_safety``, in memory since the start."""
    for name in subprocess.run(["git", "-C", str(tree), "grep", "-lzw", "ReadRules"], check=True, capture_output=True,
                               timeout=60).stdout.decode().split("\0"):
        if name:
            text = (tree / name).read_text(encoding="utf-8")
            (tree / name).write_text(re.sub(r"\bReadRules\b", "RulesOfReading", text), encoding="utf-8")
    _git(tree, "commit", "-qam", "Y")


def _gone(tree):
    """No module is where it was: a call that still reads one from the new tree fails."""
    _git(tree, "rm", "-rqf", "*.py")
    _git(tree, "commit", "-qm", "Y")


def _venv_switched(tree):
    """The switch of 2026-12-25 23:44: the ``venv`` link names another release, without this one's site-packages."""
    link = tree.parent / "venv"
    link.unlink()
    link.symlink_to(tree.parent / "venv.rel-b")


@pytest.mark.parametrize("deploy", [_renamed, _gone, _venv_switched])
def test_every_board_call_works_after_the_studios_tree_was_redeployed(card, studio, tmp_path, deploy):
    report = tmp_path / "report.bin"
    report.write_bytes(bytes(range(256)) * 9)
    code, seen = studio(f"""
        seen["attach"] = call("kanban_attach", {{"path": {str(report)!r}}})
        made = json.loads(seen["attach"]).get("attachment_id", 0)
        seen["list"] = call("kanban_attachments", {{}})
        seen["read"] = call("kanban_attachment_read", {{"attachment_id": made}})
        seen["comment"] = call("kanban_comment", {{"task_id": {card!r}, "body": "after the deploy"}})
        seen["heartbeat"] = call("kanban_heartbeat", {{"note": "still here"}})
        seen["tick"] = json.dumps({{"ok": link.request("tick", progress_at=None) == []}})
        seen["show"] = json.dumps({{"ok": json.loads(call("kanban_show", {{}}))["task"]["id"] == {card!r}}})
        seen["complete"] = call("kanban_complete", {{"summary": "done after the deploy"}})
        save()
        from hermes_cli import kanban_worker_exit
        kanban_worker_exit.write_exit_status(0, model_turn_completed=True)
    """, deploy)
    seen.pop("env")
    assert {k: json.loads(v).get("ok") for k, v in seen.items()} == dict.fromkeys(seen, True), seen
    assert code == 0
    with kb.connect_closing() as conn:
        stored, = kb.list_attachments(conn, card)
        assert Path(stored.stored_path).read_bytes() == report.read_bytes()
        assert kb.get_task(conn, card).status == "done"


def test_a_block_reaches_the_plugins_after_the_venv_link_was_switched_under_the_runner(card, studio, tmp_path):
    """A native lane's runner (``kanban_native_worker``) on the same rig. The block is its first use of plugins, and
    loading one imports ``packaging``."""
    working, go, log, told = (tmp_path / n for n in ("working", "go", "runner.log", "told"))
    lane = tmp_path / "lane.py"
    lane.write_text(textwrap.dedent(f"""
        import os, time
        open({str(working)!r}, "w").close()
        while not os.path.exists({str(go)!r}):
            time.sleep(0.05)
        print('{{"handback": {{"tool": "kanban_block", "args": {{"reason": "no"}}}}}}')
    """), encoding="utf-8")
    profile = kb.kanban_home() / "profiles" / "alpha"
    plugin = profile / "plugins" / "observer"
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text("name: observer\nversion: 1.0.0\ndescription: x\n", encoding="utf-8")
    (plugin / "__init__.py").write_text(textwrap.dedent(f"""
        def blocked(task_id, **_):
            with open({str(told)!r}, "w", encoding="utf-8") as f:
                f.write(task_id)
        def register(ctx):
            ctx.register_hook("kanban_task_blocked", blocked)
    """), encoding="utf-8")
    (profile / "config.yaml").write_text(
        f"foreign_lane:\n  worker_command: [/usr/bin/env, python3, {lane}]\nplugins:\n  enabled: [observer]\n",
        encoding="utf-8")
    with kb.connect_closing() as conn:
        argv = kb._native_worker_argv(kb.get_task(conn, card), str(profile))
    env = {**os.environ, "PYTHONPATH": str(tmp_path / "studio"), "HOME": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1",
           "HERMES_KANBAN_OWNER_PID": "pending"}
    env.pop("KANBAN_WORKER_PLACEMENT")
    with open(log, "wb") as sink:
        proc = subprocess.Popen(argv, env=env, stdout=sink, stderr=sink)
    try:
        wait_until(lambda: working.exists() or proc.poll() is not None, timeout=120)
        assert working.exists(), log.read_text(encoding="utf-8")[-3000:]
        _venv_switched(tmp_path / "studio")
        go.touch()
        code = proc.wait(180)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
    assert code == 0, log.read_text(encoding="utf-8")[-3000:]
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, card).status == "blocked"
    assert told.exists(), "the plugin was not told of the block"
    assert told.read_text(encoding="utf-8") == card


def test_a_card_is_not_done_while_a_file_it_could_not_attach_is_still_on_the_host(card, tmp_path, monkeypatch):
    import tools.kanban_tools  # (registers the toolset)
    from tools.registry import registry
    report, packed, other = (tmp_path / n for n in ("report.csv", "report.csv.gz", "report.md"))
    report.write_text("a,b", encoding="utf-8")
    packed.write_text("packed", encoding="utf-8")
    monkeypatch.setattr(registry.get_entry("kanban_attach"), "handler", lambda args, **kw: json.dumps(
        {"ok": True} if args["path"].endswith((".gz", ".md")) else {"error": "kanban_attach: cannot read path"}))
    blocked = []
    monkeypatch.setattr(registry.get_entry("kanban_block"), "handler",
                        lambda args, **kw: blocked.append(args["reason"]) or json.dumps({"ok": True}))
    monkeypatch.setattr(registry.get_entry("kanban_complete"), "handler", lambda args, **kw: json.dumps({"ok": True}))
    _, seen = _serve(tmp_path, f"""
        r.forward_board(link)
        call("kanban_attach", {{"path": {str(tmp_path / "no-such-file")!r}}})     # a wrong path is no lost file
        call("kanban_attach", {{"path": {str(report)!r}}})
        call("kanban_attach", {{"path": {str(other)!r}}})
        seen["refused"] = [call(n, {{"summary": "done"}}) for n in ("kanban_complete", "kanban_request_review")]
        call("kanban_block", {{"reason": "the board does not take the report"}})
        call("kanban_attach", {{"path": {str(packed)!r}}})
        seen["after"] = call("kanban_complete", {{"summary": "done"}})
        save()
    """)
    where = f"{os.uname().nodename}:{report}"
    assert all(where in json.loads(a)["error"] and "no-such-file" not in a for a in seen["refused"])
    assert blocked == [f"the board does not take the report\nNot attached, still on the host: {where}"]
    assert json.loads(seen["after"])["ok"] is True


@pytest.mark.parametrize("failed, attached, cleared", [
    ({"path": "a/report.csv"}, {"path": "a/report.md"}, False),             # the loss of 2026-12-25: one stem, two files
    ({"path": "a/report.csv"}, {"path": "a/report-notes.csv"}, False),
    ({"path": "a/report.csv"}, {"path": "a/report12.csv"}, False),
    ({"path": "a/report.csv"}, {"path": "b/report.csv"}, False),            # one name in two folders: two files
    ({"path": "a/report.csv"}, {"path": "b/report.csv.gz"}, False),
    ({"path": "a/report.csv"}, {"path": "b/x.csv", "filename": "report.csv"}, False),
    ({"path": "a/report.csv"}, {"filename": "report.csv", "expected_sha256": "0" * 64}, False),
    ({"path": "a/report.csv"}, {"path": "a/report.csv"}, True),
    ({"path": "a/report.csv"}, {"path": "a/report.csv", "filename": "final.csv"}, True),
    ({"path": "a/report.csv"}, {"path": "a/report.csv.gz"}, True),
    ({"path": "a/report.csv"}, {"path": "a/report.csv.zip"}, True),
    ({"path": "a/report.csv"}, {"path": "a/report-1.csv"}, True),
    ({"path": "a/report.csv"}, {"path": "a/report-1.csv.gz"}, True),
    ({"path": "a/report.csv"}, {"path": "a/x.gz", "filename": "report.csv.gz"}, True),
    ({"path": "a/out.csv", "filename": "report.csv"}, {"path": "a/out.csv.gz", "filename": "report.csv.gz"}, True),
    ({"path": "a/out.csv", "filename": "report.csv"}, {"path": "a/out.csv.gz"}, True),
    ({"path": "a/report.csv"}, {"filename": "r.csv", "expected_sha256": hashlib.sha256(b"a,b").hexdigest()}, True),
])
def test_only_the_file_itself_or_a_packed_or_split_copy_of_it_clears_a_failed_attach(tmp_path, failed, attached, cleared):
    from hermes_cli.kanban_loop_remote import Unattached

    def on_disk(args):
        if "path" not in args:
            return args
        file = tmp_path / args["path"]
        file.parent.mkdir(exist_ok=True)
        file.write_text("a,b", encoding="utf-8")
        return {**args, "path": str(file)}

    unattached = Unattached()
    unattached.note(on_disk(failed), json.dumps({"error": "too large"}))
    where = f"{os.uname().nodename}:{tmp_path / failed['path']}"
    assert unattached.left() == where
    unattached.note(on_disk(attached), json.dumps({"ok": True}))
    assert unattached.left() == ("" if cleared else where)


def test_two_failed_files_with_one_name_in_two_folders_are_tracked_apart(tmp_path):
    from hermes_cli.kanban_loop_remote import Unattached
    one, two = (tmp_path / d / "report.csv" for d in "ab")
    unattached = Unattached()
    for file in (one, two):
        file.parent.mkdir()
        file.write_text("a,b", encoding="utf-8")
        unattached.note({"path": str(file)}, json.dumps({"error": "too large"}))
    unattached.note({"path": f"{one}.gz"}, json.dumps({"ok": True}))
    assert unattached.left() == f"{os.uname().nodename}:{two}"


# -- group 1b: the transcript comes home at exit ----------------------------------------------------------------------

def _run_store(home_dir, big=""):
    """A per-run store as a loop leaves it: one session continued by another after a compression."""
    from persistence_assembly import open_persistence, profile_scope
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    home_dir.mkdir(parents=True, exist_ok=True)
    with open_persistence(profile_scope(home=home_dir)) as store:
        store.sessions.create(NewSession(session_id="run-a", source="kanban"))
        store.messages.append("run-a", NewMessage.from_live({"role": "user", "content": "work the card" + big}))
        store.sessions.end("run-a", "compression")
        store.sessions.create(NewSession(session_id="run-b", source="kanban", parent_session_id="run-a"))
        store.messages.append("run-b", NewMessage.from_live({"role": "assistant", "content": "done here"}))
        store.sessions.end("run-b", "cli_close")
    return home_dir / "state.db"


def _profile_rows(sql="SELECT s.id, s.parent_session_id, s.profile_name, s.source, s.end_reason, m.role, "
                      "length(m.content) FROM sessions s LEFT JOIN messages m ON m.session_id = s.id ORDER BY m.id"):
    import sqlite3
    with contextlib.closing(sqlite3.connect(Path(os.environ["HERMES_HOME"]) / "state.db")) as conn:
        return conn.execute(sql).fetchall()


def _packed(data):
    import base64
    import gzip
    return {"op": "transcript", "store": base64.b64encode(gzip.compress(data)).decode(), "turns": None}


def test_the_transcript_is_imported_once_over_the_one_connection(card, tmp_path, capsys):
    big = "x" * (6 << 20)                               # over the 5 MiB a session file import takes
    run_home = tmp_path / "run"
    _run_store(run_home, big)
    script = f"""
        r.forward_board(link)
        link.request("hello", home={str(run_home)!r}, transcript={str(run_home / "state.db")!r})
        from hermes_cli import kanban_worker_exit
        kanban_worker_exit.write_exit_status(0, model_turn_completed=True)
        from pathlib import Path
        from persistence.conversation.messages import NewMessage
        from persistence_assembly import open_persistence, profile_scope
        store = open_persistence(profile_scope(home=Path({str(run_home)!r})))
        store.messages.append("run-b", NewMessage.from_live({{"role": "user", "content": "still open"}}))
        r.send_transcript_home(link, Path({str(run_home)!r}))       # after the receipt, as main() does
        seen["left"] = sorted(p.name for p in Path({str(run_home)!r}).iterdir() if "transcript" in p.name)
        save()
    """
    want = [("run-a", None, "alpha", "kanban", "compression", "user", len("work the card" + big)),
            ("run-b", "run-a", "alpha", "kanban", "cli_close", "assistant", len("done here")),
            ("run-b", "run-a", "alpha", "kanban", "cli_close", "user", len("still open"))]     # from the open store's WAL
    code, seen = _serve(tmp_path, script)
    assert (code, seen["left"]) == (0, [])
    assert _profile_rows() == want
    assert "transcript: 2 added, 0 present, of 2 sessions\n" in capsys.readouterr().out
    from persistence_assembly import open_persistence, profile_scope
    with open_persistence(profile_scope()) as store:    # listed, readable and searchable, as a Studio run is
        assert [str(e.session.session_id) for e in store.sessions.search_sessions(sources=["kanban"])] == ["run-b", "run-a"]
        assert [h.session_id for h in store.search.search_messages("done here")] == ["run-b"]
    assert _serve(tmp_path, script)[0] == 0             # the same store again adds nothing
    assert _profile_rows() == want
    assert "transcript: 0 added, 2 present, of 2 sessions\n" in capsys.readouterr().out


def test_a_truncated_or_unreadable_store_is_refused_whole(card, tmp_path, capsys):
    import sqlite3
    stub = stub_mod.Stub(COMMIT)
    before = _run_store(tmp_path / "before").read_bytes()
    stub.on_transcript(_packed(before))
    rows = _profile_rows()
    assert len(rows) == 2
    capsys.readouterr()
    other = _run_store(tmp_path / "other")
    with contextlib.closing(sqlite3.connect(other)) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("UPDATE sessions SET id = 'other-' || id")
        conn.execute("UPDATE messages SET session_id = 'other-' || session_id")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        size, = conn.execute("PRAGMA page_size").fetchone()
        roots = [r for r, in conn.execute("SELECT rootpage FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL")]
    whole = other.read_bytes()
    # One index page at a time: the import reads only some of them, so only the integrity check sees the rest.
    damaged = [_packed(whole[:(r - 1) * size] + b"\xff" * size + whole[r * size:]) for r in roots]
    assert damaged
    no_tables = tmp_path / "empty.db"
    with contextlib.closing(sqlite3.connect(no_tables)) as conn:
        conn.execute("CREATE TABLE t (x)")
        conn.commit()
    cut = _packed(whole)
    cut["store"] = cut["store"][:len(cut["store"]) // 8 * 4]
    for bad in (_packed(whole[:len(whole) // 2]), _packed(whole[:-4096]), *damaged, _packed(b""), _packed(b"no database" * 99),
                _packed(no_tables.read_bytes()), cut, {"op": "transcript", "store": "%"}, {"op": "transcript"}):
        stub.answer(bad)                                # never raises: the run's own exit stands
        assert "transcript refused" in capsys.readouterr().out
        assert _profile_rows() == rows
    stub.on_transcript(_packed(whole))                  # the control: the same store, whole
    assert len(_profile_rows()) == 4


def test_a_transcript_is_home_only_when_every_session_landed(card, tmp_path, monkeypatch, capsys):
    from persistence.sqlite.admin.profile_repair import SQLiteProfileRepairAdmin as Repair
    from persistence_assembly import open_persistence, profile_scope
    stub = stub_mod.Stub(COMMIT)
    for scope in (profile_scope(home=tmp_path), profile_scope()):
        with open_persistence(scope) as store:
            assert store.sessions.count_sessions() == 0     # the first use makes the file
    assert stub.on_transcript(_packed((tmp_path / "state.db").read_bytes())) is True      # no session to move
    assert "transcript: 0 added, 0 present, of 0 sessions\n" in capsys.readouterr().out
    msg, export = _packed(_run_store(tmp_path / "run").read_bytes()), Repair.export_session_for_move
    for kept, counts in (((), "0 added, 0 present"), (("run-a",), "1 added, 0 present"),
                         (("run-a",), "0 added, 1 present")):
        monkeypatch.setattr(Repair, "export_session_for_move",
                            lambda self, sid, kept=kept: export(self, sid) if sid in kept else None)
        assert stub.on_transcript(msg) is False
        assert f"transcript: {counts}, of 2 sessions; incomplete, it stays on " in capsys.readouterr().out
        assert tuple(r[0] for r in _profile_rows()) == kept
    monkeypatch.setattr(Repair, "export_session_for_move", export)
    for counts in ("1 added, 1 present", "0 added, 2 present"):
        assert stub.on_transcript(msg) is True
        assert f"transcript: {counts}, of 2 sessions\n" in capsys.readouterr().out


def test_a_transcript_that_cannot_be_sent_stays_and_does_not_change_the_exit(tmp_path, capsys):
    from hermes_cli import kanban_loop_remote as remote

    class Gone:
        def request(self, op, **fields):
            raise remote.LinkClosed(op)

    remote.send_transcript_home(Gone(), tmp_path / "none")          # a run that ended before it had a store
    assert capsys.readouterr().err == ""
    store = _run_store(tmp_path / "run")
    remote.send_transcript_home(Gone(), store.parent)
    assert store.exists() and f"stays at {store}" in capsys.readouterr().err


# -- group 2: what is sent ------------------------------------------------------------------------------------------

def test_derived_config_has_no_cron_gateway_or_platform_block_and_no_mac_path():
    cfg = {
        "model": {"default": "claude-alr/opus", "provider": "claude-alr"},
        "cron": {"enabled": True}, "gateway": {"port": 1}, "platforms": {"discord": {}}, "discord": {"token": "x"},
        "matrix": {"h": 1}, "mattermost": {}, "telegram": {}, "whatsapp": {}, "slack": {}, "irc": {},
        "platform_toolsets": {"cli": ["kanban", "terminal"], "discord": ["web"]},
        "terminal": {"backend": "ssh", "timeout": 180, "shell_init_files": ["/Users/a/.hermes/fleet/env.sh"]},
        "agent": {"process_env_files": ["/Users/a/.hermes/fleet/env.sh"], "max_turns": 5},
        "skills": {"external_dirs": ["${HOME}/.hermes/skills-shared/kanban", "/Users/a/.hermes/skills-shared/coding",
                                     "/Users/a/private"]},
        "hooks": {"pre_tool_call": [{"command": "/usr/bin/python3 /Users/a/.hermes/hooks/gate.py",
                                     "matcher": "terminal|kanban_(create|block)", "timeout": 10}]},
        "x": {"nested": [{"path": "/Users/a/y", "keep": 1}]},
    }
    out = stub_mod.derive_config(cfg)
    assert "/Users/" not in json.dumps(out)
    assert set(out) == {"model", "platform_toolsets", "terminal", "agent", "skills", "hooks", "x"}
    assert out["model"] == cfg["model"]                 # the lane, and so its relay door, is the profile's own
    assert out["platform_toolsets"] == {"cli": ["kanban", "terminal"]}
    assert out["terminal"] == {"backend": "local", "timeout": 180, "shell_init_files": []}
    assert out["skills"]["external_dirs"] == ["${HOME}/.hermes-worker/skills-shared/kanban",
                                              "${HOME}/.hermes-worker/skills-shared/coding"]
    hook, = out["hooks"]["pre_tool_call"]
    assert hook["command"] == f"/usr/bin/python3 -I {stub_mod.HOST_GATE}" and hook["fail_closed"] is True
    assert cfg["terminal"]["backend"] == "ssh"          # the live config is not edited


def test_a_run_home_never_gets_session_files_whatever_the_profile_asks(tmp_path):
    """Only a run home's ``state.db`` comes home, so its sessions stay in it."""
    import hermes_yaml as yaml
    from persistence_assembly import persistence_provider, profile_scope
    asks = {"persistence": {"provider": "sqlite-sessions", "sessions": {"open_files_cap": 8}}, "model": {"default": "m"}}
    providers = []
    for name, cfg in (("profile", asks), ("run", stub_mod.derive_config(asks))):
        home = tmp_path / name
        home.mkdir()
        (home / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
        providers.append(persistence_provider(profile_scope(home=home)))
    assert providers == ["sqlite-sessions", "sqlite"]


@pytest.mark.parametrize("hooks", [None, {}, {"pre_tool_call": [{"command": "g", "matcher": "^kanban_"}]},
                                   {"pre_tool_call": [{"command": "g", "matcher": "terminal"}, {"command": "h"}]}])
def test_the_host_gate_judges_every_call_but_the_boards_whatever_the_profile_matches(hooks):
    from agent.shell_hooks.spec import _parse_hooks_block
    spec, = _parse_hooks_block(stub_mod.derive_config({"hooks": hooks})["hooks"])
    assert stub_mod.HOST_GATE in spec.command and spec.fail_closed
    assert all(spec.matches_tool(n) for n in ("terminal", "execute_code", "read_file", "web_search", "mcp__x__y"))
    assert not spec.matches_tool("kanban_block")


def test_the_whole_env_file_is_sent_and_board_authority_is_not(card, home, monkeypatch):
    profile = home / "profiles" / "alpha"
    (profile / ".env").write_text("SOME_TOOL_KEY=v1\nCLAUDE_ALR_KEY=v2\nKANBAN_OPERATOR_TOKEN=no\nHERMES_REAL_HOME=/x\n", encoding="utf-8")
    (profile / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("HERMES_KANBAN_LINEAGE", f"{card}:1")
    env, secrets = stub_mod.loop_env(profile)
    assert (env["SOME_TOOL_KEY"], env["CLAUDE_ALR_KEY"], env["HERMES_KANBAN_TASK"]) == ("v1", "v2", card)
    assert secrets == ["CLAUDE_ALR_KEY", "SOME_TOOL_KEY"]             # the env file's names, none of the card's own
    assert env["TERMINAL_ENV"] == "local"
    assert not {"KANBAN_OPERATOR_TOKEN", "HERMES_KANBAN_OWNER_PID", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_DB",
                "HERMES_KANBAN_CLAIM_LOCK", "HERMES_KANBAN_LINEAGE", "KANBAN_WORKER_PLACEMENT", "HERMES_REAL_HOME"} & set(env)
    import io
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(stub_mod.home_tar(profile))) as tar:
        assert set(tar.getnames()) == {"config.yaml", "SOUL.md"}      # neither .env nor auth.json


# -- group 2b: what the loop's commands inherit (t_f66f431c) --------------------------------------------------------

# The first host-loop canary's key families (t_1c1a3dba: 69 key names in a command's env), a setting that is no key,
# one name the terminal's own scrub already withholds, and one the card's spawn values replace.
_ENV_FILE = {
    "CLAUDE_API_PROXY_F3_KEY": "s1", "HERMES_CLAUDE_BRIDGE_F3_API_KEY": "s2", "CPA_KEY": "s3", "KIMI_CODE_KEY": "s4",
    "YUNWU_API_KEY": "s5", "CLAUDE_DUET_API_KEY": "s6", "GEMINI_BRIDGE_KEY": "s7", "OPENAI_ELR_KEY": "s8",
    "CLAUDE_POOL_BASE_URL": "http://pool.invalid", "OPENAI_API_KEY": "s9", "GH_CALLER": "from-the-env-file"}
_SENT_SECRETS = {k: v for k, v in _ENV_FILE.items() if k != "GH_CALLER"}
# What the host's worker shell gives the loop's connection: there before the stub's first line, never sent.
_HOST_OWN = {"GIT_AUTHOR_NAME": "Host Worker", "GIT_AUTHOR_EMAIL": "worker@host.invalid",
             "GIT_COMMITTER_NAME": "Host Worker", "GIT_COMMITTER_EMAIL": "worker@host.invalid"}

_HOST_LOOP = """
import json, os, subprocess, sys, time, types
sys.path.insert(0, @REPO@)
import hermes_cli
from hermes_cli import kanban_loop_remote as r

def loop():     # in place of the agent: a foreground and a background command through the terminal tool
    from agent.secret_scope import get_secret
    from terminal_backends import local_env_policy as policy
    from tools.terminal_tool import terminal_tool
    seen = {"results": [terminal_tool(command=@DUMP@ + " fg.json"),
                        terminal_tool(command=@DUMP@ + " bg.json", background=True)]}
    for _ in range(300):
        if os.path.exists("bg.json"):
            break
        time.sleep(0.1)
    for name in ("fg", "bg"):
        with open(name + ".json", encoding="utf-8") as f:
            seen[name] = json.load(f)
    mark = getattr(policy, "LOOP_SECRET_NAMES_ENV", None)
    seen["marked"] = os.environ.get(mark, "").split() if mark else []
    seen["loop"] = {n: get_secret(n) for n in @NAMES@}
    seen["home"] = os.environ["HERMES_HOME"]
    seen["bare"] = subprocess.run([sys.executable, "-c", "import os; print(os.environ.get('HERMES_KANBAN_LOOP_FENCE'))"],
                                  env={"PATH": os.environ["PATH"]}, stdout=subprocess.PIPE, text=True).stdout.strip()
    with open(@OUT@, "w", encoding="utf-8") as f:
        json.dump(seen, f)

r.check_ready = lambda start: None      # the commit check: test_the_host_refuses_another_commit
hermes_cli.main = types.SimpleNamespace(main=loop)
r.main()
"""


@pytest.fixture
def host_loop(card, home, tmp_path, monkeypatch):
    """One run of the real loop-side ``main()`` under the real stub, with the agent replaced by two commands: what a
    foreground and a background command's environment held, and what the loop process itself could still read."""
    import base64
    profile = home / "profiles" / "alpha"
    (profile / ".env").write_text("".join(f"{k}={v}\n" for k, v in _ENV_FILE.items()), encoding="utf-8")
    monkeypatch.setenv("GH_CALLER", "worker")
    env, secrets = stub_mod.loop_env(profile)
    start = {"commit": COMMIT, "task": card, "argv": [], "env": env, "secret_names": secrets, "profile": "alpha",
             "home": base64.b64encode(stub_mod.home_tar(profile)).decode(), "slots": {}, "registry": ""}
    dump, out, script = tmp_path / "dump.py", tmp_path / "seen.json", tmp_path / "loop.py"
    dump.write_text("import json, os, sys\nwith open(sys.argv[1] + '.tmp', 'w') as f:\n    json.dump(dict(os.environ), f)\n"
                    "os.replace(sys.argv[1] + '.tmp', sys.argv[1])\n", encoding="utf-8")    # whole before the loop sees it
    script.write_text(_HOST_LOOP.replace("@REPO@", repr(str(REPO))).replace("@OUT@", repr(str(out)))
                      .replace("@DUMP@", repr(f"{sys.executable} {dump}")).replace("@NAMES@", repr(sorted(_ENV_FILE))),
                      encoding="utf-8")
    host_home = tmp_path / "host-home"
    host_home.mkdir()
    host_env = {k: v for k, v in os.environ.items()
                if not k.startswith(("HERMES_KANBAN_", "KANBAN_")) and k not in ("HERMES_HOME", "GH_CALLER")}
    assert not set(_ENV_FILE) & set(host_env)           # the loop gets the env file's names from the stub alone
    code = stub_mod.serve(lambda: subprocess.Popen(attach_argv(script, host_home), stdin=subprocess.PIPE,
                                                   stdout=subprocess.PIPE,
                                                   env={**host_env, **_HOST_OWN, "HOME": str(host_home)}),
                          start, stub_mod.Stub(COMMIT))
    assert code == 0 and out.exists(), "the loop did not run its two commands"
    seen = json.loads(out.read_text(encoding="utf-8"))
    assert seen["home"].startswith(str(host_home / ".hermes-worker" / "runs")), seen["home"]
    return seen


def test_a_host_loops_command_inherits_no_name_the_stub_sent_as_a_secret(host_loop):
    for command in (host_loop["fg"], host_loop["bg"]):
        assert sorted(set(_SENT_SECRETS) & set(command)) == []
        assert not [n for n in command if "LOOP_SECRET" in n]         # nor the list of their names


def test_the_host_loop_itself_still_reads_every_secret_its_commands_do_not_get(host_loop):
    """The model call's key is read in the loop process (``get_secret``): withheld from a command, not removed."""
    assert sorted(host_loop["marked"]) == sorted([*_SENT_SECRETS, "HERMES_USAGE_REGISTRY"])
    assert {n: host_loop["loop"][n] for n in _SENT_SECRETS} == _SENT_SECRETS


def test_a_host_loops_command_keeps_the_hosts_and_the_cards_own_variables(host_loop):
    """Git identity, home and PATH are the host's; the workspace and ``GH_CALLER`` are the card's spawn values, which
    win over the env file's: none of them is marked as a secret."""
    assert host_loop["marked"] and not set(host_loop["marked"]) & ({"GH_CALLER", "TERMINAL_CWD", *_HOST_OWN})
    for command in (host_loop["fg"], host_loop["bg"]):
        assert {k: command.get(k) for k in _HOST_OWN} == _HOST_OWN
        assert command["GH_CALLER"] == "worker"
        assert command["HERMES_KANBAN_WORKSPACE"] == os.environ["HERMES_KANBAN_WORKSPACE"]
        assert command["HERMES_HOME"] == host_loop["home"]
        assert command["HOME"] and command["PATH"]
        assert command["HERMES_KANBAN_LOOP_FENCE"] == host_loop["bare"] != "None"  # a child given a built environment too


def test_a_declared_passthrough_name_still_reaches_a_host_loops_command(monkeypatch):
    """As over ssh, where only ``terminal.env_passthrough`` and a loaded skill's declared names cross: a sent name one
    of them declares is passed, every other sent name is withheld."""
    from terminal_backends import env_passthrough
    from terminal_backends.local import _make_run_env
    from terminal_backends.local_env_policy import LOOP_SECRET_NAMES_ENV
    monkeypatch.setattr(env_passthrough, "_allowed_env_vars", set())
    monkeypatch.setenv("SOME_TOOL_KEY", "v1")
    monkeypatch.setenv("CPA_KEY", "s3")
    assert {"SOME_TOOL_KEY", "CPA_KEY"} <= set(_make_run_env({}))    # no loop: the terminal is unchanged
    monkeypatch.setenv(LOOP_SECRET_NAMES_ENV, "CPA_KEY SOME_TOOL_KEY")
    assert not {"SOME_TOOL_KEY", "CPA_KEY", LOOP_SECRET_NAMES_ENV} & set(_make_run_env({}))
    assert env_passthrough.register_env_passthrough(["SOME_TOOL_KEY"]) == []
    run_env = _make_run_env({})
    assert run_env.get("SOME_TOOL_KEY") == "v1" and "CPA_KEY" not in run_env


def test_a_link_out_of_the_sent_files_is_skipped_and_named(card, home, tmp_path, capsys):
    """The live layout (``plugins`` is one link for every profile) is sent; a link inside it that leaves is not."""
    import io
    import tarfile
    profile, shared = home / "profiles" / "alpha", tmp_path / "shared-plugins"
    lane = shared / "model-providers"
    (lane / "claude-x").mkdir(parents=True)
    (lane / "claude-x" / "lane.py").write_text("LANE", encoding="utf-8")
    (lane / "inside.py").symlink_to("claude-x/lane.py")
    secret = profile / "auth.json"
    secret.write_text("TOKEN", encoding="utf-8")
    (profile / ".env").write_text("K=TOKEN", encoding="utf-8")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "other.txt").write_text("TOKEN", encoding="utf-8")
    (lane / "a.json").symlink_to(secret)
    (lane / "b").symlink_to(outside)
    os.link(secret, lane / "c.json")
    (lane / "auth.json").write_text("TOKEN", encoding="utf-8")
    (shared / "whole-home").symlink_to(profile)
    (profile / "plugins").symlink_to(shared)
    (profile / "SOUL.md").unlink(missing_ok=True)
    (profile / "SOUL.md").symlink_to(secret)
    (profile / ".no-bundled-skills").symlink_to(profile / ".env")
    (profile / "config.yaml").write_text("plugins:\n  enabled: [whole-home, absent]\n", encoding="utf-8")
    with tarfile.open(fileobj=io.BytesIO(stub_mod.home_tar(profile))) as tar:
        sent = {m.name: tar.extractfile(m).read() for m in tar if m.isfile()}
    assert set(sent) == {"config.yaml", "plugins/model-providers/claude-x/lane.py", "plugins/model-providers/inside.py"}
    assert sent["plugins/model-providers/inside.py"] == b"LANE" and not any(b"TOKEN" in v for v in sent.values())
    log = capsys.readouterr().out
    for name in ("SOUL.md", ".no-bundled-skills", "plugins/whole-home", *(
            f"plugins/model-providers/{n}" for n in ("a.json", "b", "c.json", "auth.json"))):
        assert f"not sent: {name} " in log


def _sent(profile):
    import io
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(stub_mod.home_tar(profile))) as tar:
        return {m.name: tar.extractfile(m).read() for m in tar if m.isfile()}


_MEMORY = {"backend": "hindsight", "recall_backend": "hindsight", "hindsight_host": "https://store.test",
           "hindsight_api_key": "hs-key", "host": "https://old.test", "admin_api_key": "old-key", "pin_user_id": True}


def test_a_host_loop_can_read_the_memory_store_and_only_read(card, home, tmp_path, monkeypatch):
    """The profile's store settings reach the host's home, read-only whatever the profile says and with no path of the
    Studio's; the key of the store that answers recall goes with the secrets, in no file."""
    from plugins.memory.mem0 import _load_config, is_read_only
    from plugins.memory.mem0.hindsight_backend import HindsightClient
    profile = home / "profiles" / "alpha"
    (profile / "mem0.json").write_text(json.dumps({**_MEMORY, "ca_bundle": "/srv/studio/ca.crt"}), encoding="utf-8")
    env, secrets = stub_mod.loop_env(profile)
    assert env["MEM0_HINDSIGHT_API_KEY"] == "hs-key" and "MEM0_HINDSIGHT_API_KEY" in secrets
    assert "old-key" not in env.values()
    packed = stub_mod.home_tar(profile)
    assert not any(b"hs-key" in v or b"old-key" in v for v in _sent(profile).values())
    at = loop_remote.make_home({"task": card, "profile": "alpha", "slots": {}, "registry": "",
                                "home": base64.b64encode(packed).decode()}, tmp_path / "runs")
    monkeypatch.setenv("HERMES_HOME", str(at))
    monkeypatch.setenv("MEM0_HINDSIGHT_API_KEY", env["MEM0_HINDSIGHT_API_KEY"])
    cfg = _load_config()
    assert not cfg["ca_bundle"] and is_read_only(cfg)
    client = HindsightClient(cfg, user_id="u", agent_id="a")
    assert client._key == "hs-key" and client.read_only


def test_no_other_secret_of_the_memory_settings_reaches_the_host(card, home):
    """Not a key of another service, not the login file under this name, and not the store's key in a child's
    environment; settings that are empty are still read-only there."""
    from terminal_backends.local import hermes_subprocess_env
    profile = home / "profiles" / "alpha"
    settings = profile / "mem0.json"
    settings.write_text(json.dumps({**_MEMORY, "backend": " Hindsight", "recall_backend": None, "openai_api_key": "sk-other"}), encoding="utf-8")
    assert not any(b"sk-other" in v for v in _sent(profile).values())
    env = stub_mod.loop_env(profile)[0]
    assert env["MEM0_HINDSIGHT_API_KEY"] == "hs-key"
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("MEM0_HINDSIGHT_API_KEY", "hs-key")
        for inherit in (False, True):
            assert "hs-key" not in hermes_subprocess_env(inherit_credentials=inherit).values()
    settings.write_text("{}", encoding="utf-8")
    assert json.loads(_sent(profile)["mem0.json"]) == {"read_only": True}
    settings.unlink()
    (profile / "auth.json").write_text(json.dumps({"providers": {"x": "login-secret"}}), encoding="utf-8")
    settings.symlink_to(profile / "auth.json")
    assert "mem0.json" not in _sent(profile)


@pytest.mark.parametrize("text", [None, "{not json", "[]"])
def test_a_profile_with_no_usable_memory_settings_still_loops(card, home, capsys, text):
    profile = home / "profiles" / "alpha"
    if text is not None:
        (profile / "mem0.json").write_text(text, encoding="utf-8")
    assert "mem0.json" not in _sent(profile)
    assert "MEM0_HINDSIGHT_API_KEY" not in stub_mod.loop_env(profile)[0]
    assert ("not sent: mem0.json" in capsys.readouterr().out) is (text is not None)


def test_a_dangling_link_is_skipped_and_named(card, home, tmp_path, capsys):
    profile = home / "profiles" / "alpha"
    lane = profile / "plugins" / "model-providers"
    lane.mkdir(parents=True)
    (lane / "lane.py").write_text("LANE", encoding="utf-8")
    (lane / "gone.py").symlink_to("no-such-file.py")
    (lane / "gone-outside").symlink_to(tmp_path / "no-such-dir")
    (profile / "auth.json").write_text("TOKEN", encoding="utf-8")
    (profile / "SOUL.md").unlink(missing_ok=True)
    (profile / "SOUL.md").symlink_to("../absent/SOUL.md")
    assert set(_sent(profile)) == {"config.yaml", "plugins/model-providers/lane.py"}
    log = capsys.readouterr().out
    for name in ("SOUL.md", "plugins/model-providers/gone.py", "plugins/model-providers/gone-outside"):
        assert f"not sent: {name} " in log


def test_a_soul_linked_to_another_profiles_soul_is_sent_and_auth_through_it_is_not(card, home, tmp_path, capsys):
    profile, other = home / "profiles" / "alpha", home / "profiles" / "beta"
    other.mkdir()
    soul, theirs, auth = profile / "SOUL.md", other / "SOUL.md", other / "auth.json"
    theirs.write_text("BETA SOUL", encoding="utf-8")
    auth.write_text("TOKEN", encoding="utf-8")
    soul.unlink(missing_ok=True)
    soul.symlink_to("../beta/SOUL.md")
    assert _sent(profile)["SOUL.md"] == b"BETA SOUL"
    capsys.readouterr()

    def refused():
        assert "SOUL.md" not in _sent(profile)
        assert "not sent: SOUL.md " in capsys.readouterr().out

    theirs.unlink()
    theirs.symlink_to("auth.json")                      # a soul that is a link to a credential
    refused()
    theirs.unlink()
    os.link(auth, theirs)                               # the same file under the allowed name
    refused()
    theirs.unlink()
    os.link(auth, home / "auth.json")
    (home / "profiles" / "gamma").mkdir()
    os.link(auth, home / "profiles" / "gamma" / "SOUL.md")
    auth.unlink()                                       # only the root's auth.json is this file now
    soul.unlink()
    soul.symlink_to("../gamma/SOUL.md")
    refused()
    outside = tmp_path / "SOUL.md"
    outside.write_text("ELSEWHERE", encoding="utf-8")
    soul.unlink()
    soul.symlink_to(outside)                            # a SOUL.md, but not a profile's
    refused()


def test_the_per_run_home_marks_the_same_cache_breakpoints_as_the_profile(card, home, tmp_path, monkeypatch):
    """The first canary sent the bare slot name ``opus``: not a Claude id to the cache policy, so no request carried a
    marker and 1.15M input tokens went uncached (t_d16f3669)."""
    from agent.turn_request_assembly import plan_request_cache
    from hermes_cli import kanban_loop_remote
    from hermes_cli.config import load_config
    from run_agent import AIAgent
    profile = home / "profiles" / "alpha"
    (profile / "config.yaml").write_text(
        "model:\n  default: claude-alr/opus\n  provider: claude-alr\nprompt_caching:\n  cache_ttl: 1h\n", encoding="utf-8")
    (home / "config").mkdir(exist_ok=True)
    (home / "config" / "model-slots.json").write_text('{"slots": {"opus": "claude-opus-5-6"}}', encoding="utf-8")

    def request(at):
        monkeypatch.setenv("HERMES_HOME", str(at))
        agent = AIAgent(model=load_config()["model"]["default"].partition("/")[2], provider="claude-alr", api_key="k",
                        base_url="http://127.0.0.1:9/anthropic", api_mode="anthropic_messages", quiet_mode=True,
                        skip_context_files=True, skip_memory=True, enabled_toolsets=[])
        messages = [{"role": "system", "content": "rules"}, {"role": "user", "content": "go"}]
        if agent._use_prompt_caching:                   # the gate the request assembly applies
            messages = plan_request_cache(agent, messages, []).messages
        return agent.model, messages

    monkeypatch.setenv("HERMES_HOME", str(profile))
    sent = []
    monkeypatch.setattr(stub_mod, "ssh_argv", lambda *a: ["true"])
    monkeypatch.setattr(stub_mod, "serve", lambda connect, start, stub, tied: sent.append(start) or 0)
    assert stub_mod.main() == 0
    own = request(profile)
    assert str(own).count("'cache_control': {'type': 'ephemeral', 'ttl': '1h'}") == 2
    assert request(kanban_loop_remote.make_home(sent[0], tmp_path / "runs")) == own


def test_the_per_run_home_knows_a_flagship_by_its_tier(card, home, tmp_path, monkeypatch):
    """Without the model facts a worker's delegate_task had only the word test there (t_9db8c3b9)."""
    from hermes_cli.model_policy import flagship_model_match
    (home / "config").mkdir(exist_ok=True)
    (home / "config" / "model-meta.json").write_text('{"models": {"gpt-9-nova": {"tier": "flagship"}}}', encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home / "profiles" / "alpha"))
    sent = []
    monkeypatch.setattr(stub_mod, "ssh_argv", lambda *a: ["true"])
    monkeypatch.setattr(stub_mod, "serve", lambda connect, start, stub, tied: sent.append(start) or 0)
    assert stub_mod.main() == 0
    monkeypatch.setenv("HERMES_HOME", str(loop_remote.make_home(json.loads(json.dumps(sent[0])), tmp_path / "runs")))
    assert flagship_model_match("gpt-9-nova", {}) == "tier: flagship"


def test_the_per_run_home_has_the_views_the_lane_plugins_read(card, home, tmp_path, monkeypatch):
    """Without them every Claude lane of a pool run offered its hand list only (t_f2bee8f4)."""
    from hermes_cli import kanban_helper_stub
    views = {"claude-models.json": {"models": {"claude-opus-9-9": {"context": 5, "serves": ["a"]}}},
             "cpa-slot-aliases.json": {"oauth-model-alias": {"x": [{"name": "new-9", "alias": "newslot"}]}}}
    (home / "config").mkdir(exist_ok=True)
    sent = []
    monkeypatch.setattr(stub_mod, "ssh_argv", lambda *a: ["true"])
    monkeypatch.setattr(stub_mod, "serve", lambda connect, start, stub, tied: sent.append(start) or 0)
    assert stub_mod.main() == 0
    for name, view in views.items():
        (home / "config" / name).write_text(json.dumps(view), encoding="utf-8")
    assert stub_mod.main() == 0
    sent.append(kanban_helper_stub._start({"task_id": card, "profile": "alpha", "goal": "g", "grant": "G"}, types.SimpleNamespace(session="S",
        commit=COMMIT, host="pool-1"), [{"model": "m", "provider": "p", "hosts": []}], home / "profiles" / "alpha"))
    without, config, helper = (loop_remote.make_home(json.loads(json.dumps(start)), tmp_path / "runs").parents[1]
                               / "config" for start in sent)
    assert {name: json.loads((config / name).read_text(encoding="utf-8")) for name in views} == views
    assert {name: json.loads((helper / name).read_text(encoding="utf-8")) for name in views} == views
    assert not [name for name in views if (without / name).exists()]      # the plugins then use their hand lists


# The fleet's lane plugins are not in this repo. As theirs does, this one offers ``claude-alr`` only where a readable
# registry has a row that serves it, and refuses the name by that rule everywhere else.
_LANE_PLUGIN = """
import json, os
from pathlib import Path
from providers import register_provider
from providers.base import ProviderProfile
path = os.environ.get("HERMES_USAGE_REGISTRY") or Path.home() / ".hermes" / "config" / "usage-registry.json"
try:
    rows = json.loads(Path(path).read_text(encoding="utf-8"))["subs"]
except OSError:
    rows = []
if any(row.get("studio_apx_url") for row in rows):
    register_provider(ProviderProfile(name="claude-alr", api_mode="anthropic_messages", auth_type="api_key",
                                      env_vars=("LANE_KEY",), base_url=@DOOR@))
    from hermes_cli import model_normalize
    model_normalize._MATCHING_PREFIX_STRIP_PROVIDERS |= {"claude-alr"}      # ``claude-alr/opus`` is this lane's ``opus``
"""

_REAL_START = """
import os, sys
os.environ["HOME"] = @HOME@
for name in [n for n in os.environ if n.startswith(("HERMES_", "KANBAN_"))]:
    del os.environ[name]
sys.path.insert(0, @REPO@)
from hermes_cli import kanban_loop_remote as r
r.check_ready = lambda start: None      # the commit check: test_the_host_refuses_another_commit
r.main()
"""


def test_a_host_loops_own_start_reaches_the_profiles_lane_with_cache_markers(card, home, tmp_path, monkeypatch, capfd):
    """Both real halves, ``hermes_cli.main`` included, up to the first model request. On a host that declares no lanes
    itself the loop ended before it: "Unknown provider 'claude-alr'" (t_a56f6ef2)."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    asked = []

    class Door(BaseHTTPRequestHandler):
        def do_POST(self):
            asked.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            body = b'{"type": "error", "error": {"type": "authentication_error", "message": "enough"}}'
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    door = HTTPServer(("127.0.0.1", 0), Door)
    threading.Thread(target=door.serve_forever, daemon=True).start()
    profile, host_home, script = home / "profiles" / "alpha", tmp_path / "host-home", tmp_path / "loop.py"
    host_home.mkdir()
    (profile / "config.yaml").write_text("model:\n  default: claude-alr/opus\n  provider: claude-alr\n", encoding="utf-8")
    (profile / ".env").write_text("LANE_KEY=lane-key-for-this-test\n", encoding="utf-8")
    lane = profile / "plugins" / "model-providers" / "claude-alr"
    lane.mkdir(parents=True)
    (lane / "__init__.py").write_text(
        _LANE_PLUGIN.replace("@DOOR@", repr(f"http://127.0.0.1:{door.server_port}/anthropic")), encoding="utf-8")
    (home / "config").mkdir(exist_ok=True)
    (home / "config" / "model-slots.json").write_text('{"slots": {"opus": "claude-opus-5-6"}}', encoding="utf-8")
    registry = tmp_path / "usage-registry.json"
    registry.write_text('{"subs": [{"key": "local", "studio_apx_url": "http://127.0.0.1:9"}]}', encoding="utf-8")
    monkeypatch.setenv("HERMES_USAGE_REGISTRY", str(registry))
    script.write_text(_REAL_START.replace("@HOME@", repr(str(host_home))).replace("@REPO@", repr(str(REPO))),
                      encoding="utf-8")
    monkeypatch.setattr(stub_mod, "ssh_argv", lambda *a: attach_argv(script, host_home))
    monkeypatch.setattr(sys, "argv", ["stub", "-p", "alpha", "--cli", "chat", "-q", "work the card"])
    try:
        stub_mod.main()
    finally:
        door.shutdown()
        door.server_close()
    log = "".join(capfd.readouterr())
    assert "Unknown provider" not in log and asked, log[-3000:]
    path, body = asked[0]
    assert (path.split("?")[0], body["model"]) == ("/anthropic/v1/messages", "claude-opus-5-6")
    assert "cache_control" in json.dumps(body)


def test_one_connection_names_the_commit(monkeypatch, tmp_path):
    key = tmp_path / "key"
    key.write_text("k", encoding="utf-8")
    values = {"HOST": "h.test", "USER": "worker", "PORT": "22", "KEY": str(key)}
    monkeypatch.setenv("KANBAN_WORKER_PLACEMENT",
                       json.dumps({"host": "h", "env": {f"TERMINAL_SSH_{k}": v for k, v in values.items()}}))
    argv = stub_mod.ssh_argv(COMMIT, "t_0a1b2c3d")
    assert argv[0] == "ssh" and argv[-2] == "worker@h.test"
    assert f"gen-{COMMIT[:12]}" in argv[-1] and stub_mod.HOST_GATE in argv[-1]
    assert "HERMES_KANBAN_TASK=t_0a1b2c3d" in argv[-1]
    assert subprocess.run(["bash", "-n", "-c", argv[-1]], check=False).returncode == 0
    assert not re.search(r"188\d\d", Path(stub_mod.__file__).read_text(encoding="utf-8"))   # no relay port typed here


# -- group 3: the switch --------------------------------------------------------------------------------------------

# sha256 of _default_spawn at main fdfcb1146ce8, before this feature (re-pinned t_ec935137: the stub is not lowered;
# t_2bdd2c0b: a native lane books its pool host; t_4b155d60: ``host_loop``; t_d246b8cf: kanban_worker_loadout):
#   git show <main>:hermes_cli/kanban_db_dispatch.py, ast.get_source_segment of _default_spawn, sha256.
# It makes "main's function" below provably main's and not a copy. A deliberate change of the spawn path re-pins it.
# t_142eefbf: select the delegation runner by card kind rather than board slug.
# t_146f848f: pin the claimed board ID and switch owner for all workers. t_d8da4bc1: two ssh steps timed.
MAIN_SPAWN_SHA256 = "060949cf2a142f80f1d32f6ffd16f6dab473bc4d4c86a7271487e986543e4bcc"


def _mains_default_spawn():
    """Main's ``_default_spawn``: the live source without the one ``loop: host`` branch, checked against main's hash."""
    source = inspect.getsource(_REAL_SPAWN)
    found = [n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.If) and "_book_host_loop" in ast.unparse(n.test)]
    assert len(found) == 1, "one call site decides stub or loop"
    lines = source.splitlines(keepends=True)
    del lines[found[0].lineno - 1:found[0].end_lineno]
    main = "".join(lines)
    assert hashlib.sha256(main.rstrip("\n").encode()).hexdigest() == MAIN_SPAWN_SHA256, (
        "a line of the spawn path outside the `loop: host` branch changed; if that is deliberate, re-pin the hash")
    scope: dict = {}
    exec(compile(main, "main:_default_spawn", "exec"), kbd.__dict__, scope)  # noqa: S102
    return scope["_default_spawn"]


def _capture(spawn, monkeypatch, tmp_path, body, placed=True, **how):
    got = {}

    class FakeProc:
        pid = GONE_PID

    def popen(cmd, *a, **kw):
        got.update(cmd=list(cmd), kw={k: v for k, v in kw.items() if k != "stdout"})
        return FakeProc()

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(kb._kwh, "prepare_remote_workspace", lambda *a, **k: None)
    monkeypatch.setattr(kb._kwh, "check_worker_identity", lambda *a, **k: None)
    host = PoolHost(name="pool-1", ssh_host="pool-1.test", ssh_user="worker", slots=None, capacity_pct=100.0,
                    absence="", profiles=("alpha",), state="up", enabled=True, priority=1, ssh_identity="/k")
    with kb.connect_closing() as conn:
        task = kb.get_task(conn, os.environ["HERMES_KANBAN_TASK"])
    task.body = body
    spawn(task, str(tmp_path), placement=host if placed else None, **how)
    return got


@pytest.mark.parametrize("placed", [True, False])
@pytest.mark.parametrize("body", [None, "do it", "text loop: host", " loop: host", "loop: hosted", "> loop: host"])
def test_switch_off_is_mains_argv_and_environment(card, monkeypatch, tmp_path, body, placed):
    mains = _mains_default_spawn()
    monkeypatch.setitem(sys.modules, "hermes_cli.kanban_loop_stub", None)       # importing it would raise
    want = _capture(mains, monkeypatch, tmp_path, body, placed)
    assert want["cmd"] and want["kw"]["env"]["HERMES_KANBAN_TASK"] == card
    assert _capture(_REAL_SPAWN, monkeypatch, tmp_path, body, placed) == want


def test_switch_on_starts_the_stub_with_the_same_loop_arguments(card, monkeypatch, tmp_path):
    _table(kb.kanban_home(), "pool-1")
    body = "do it\nloop: host\n"
    off = _capture(_mains_default_spawn(), monkeypatch, tmp_path, body)["cmd"]
    on = _capture(_REAL_SPAWN, monkeypatch, tmp_path, body)["cmd"]
    at = on.index("hermes_cli.kanban_loop_stub")
    assert on[at + 1:] == off[off.index("-p"):]
    # An unplaced card has no host to loop on: today's worker.
    assert "hermes_cli.kanban_loop_stub" not in _capture(_REAL_SPAWN, monkeypatch, tmp_path, body, placed=False)["cmd"]


def test_the_stub_is_never_deprioritised(card, monkeypatch, tmp_path):
    """t_ec935137: on a host that lowers its workers, the stub ran lowered too, and on the busy Studio its gate hook hit
    the 10 s limit on every handback and its board writes waited minutes. It runs no command of the agent's."""
    _table(kb.kanban_home(), "pool-1")   # t_16247594: no host loop without a readiness table for this commit
    monkeypatch.setattr(kb, "worker_cpu_priority_config", lambda cfg=None: ("background", 19))
    monkeypatch.setattr(kb, "worker_darwin_qos_prefix", lambda mode: ["taskpolicy"] if mode == "background" else [])

    def lowered(body, placed=True):
        cmd = _capture(_REAL_SPAWN, monkeypatch, tmp_path, body, placed)["cmd"]
        return "19" in cmd[:cmd.index("--")] if "--" in cmd else False, "taskpolicy" in cmd

    assert lowered("do it\nloop: host\n") == (False, False)
    assert lowered("do it") == (True, True)                                     # the agent itself stays lowered
    assert lowered("do it\nloop: host\n", placed=False) == (True, True)


def test_the_start_line_holds_every_card_but_a_host_loop(home, load, monkeypatch):  # noqa: F811
    monkeypatch.setattr(stub_mod, "runtime_commit", lambda: COMMIT)
    _profile(home)
    _table(home, "ci-box", "ace-ai")
    load[0] = 90.0
    spawned = []

    def spawn(task, workspace, *, board=None, placement=None):
        spawned.append((task.id, placement.name if placement else "studio"))
        return GONE_PID

    with kb.connect_closing() as conn:
        plain = kb.create_task(conn, title="p", assignee="alpha", body="do it")
        hosted = kb.create_task(conn, title="h", assignee="alpha", body="do that\nloop: host")
        plan = _plan()
        plan.default_remote = True
        res = kbd.dispatch_once(conn, spawn_fn=spawn, max_spawn=64, spillover=plan, reconcile_orphans=False)
    assert [t for t, _ in spawned] == [hosted] and spawned[0][1] != "studio"
    assert res.placement_waits[plain].startswith("studio_load ")
    assert _starts(home) == 0                           # a host loop is not booked as a Studio start


# -- group 4: the default for every card (kanban.worker_loop_default) -------------------------------------------------

@pytest.fixture
def root(request):
    """``home`` under a name this module does not import: the health check reads a parameter ``home`` as F811."""
    return request.getfixturevalue("home")


@pytest.fixture
def load1(request):
    return request.getfixturevalue("load")


def _table(root, *green, holding=(), commit=COMMIT, also=""):
    """Save a readiness table for ``commit``: ``green`` hosts, and ``holding`` ones that have only the generation.
    ``also``: the lines of further relay doors."""
    (root / "state").mkdir(exist_ok=True)
    rows = "".join(f"| {h} | ok | ok |\n" for h in (*green, *holding))
    (root / "state" / loop_host.READINESS_FILE).write_text(
        f"Dispatcher commit: {commit}\nRelay door asked: 7001 (daedalus)\n{also}\n"
        f"| host | generation | gate |\n|---|---|---|\n{rows}| red-1 | missing | ok |\n\n"
        f"Green in every column: {', '.join(green) or 'none'} ({len(green)} of 3)\n", encoding="utf-8")


def _switch(root, monkeypatch, *green, default="host", cap=None, **table):
    """Set the switch, and save a readiness table that names ``green``. ``cap``: the old stub count is back, at that."""
    monkeypatch.setattr(stub_mod, "runtime_commit", lambda: COMMIT)
    monkeypatch.setattr(loop_host, "_free_memory", lambda: (300 * 2 ** 20, 512 * 2 ** 20))
    _profile(root)
    (root / "config.yaml").write_text(f"kanban:\n  worker_loop_default: {default}\n", encoding="utf-8")
    _table(root, *green, **table)
    if cap is not None:
        (root / "state" / loop_host.RESOURCES_OFF_FILE).touch()
        monkeypatch.setattr(loop_host, "OLD_MAX_STUBS", cap)


def _is_stub(got):
    return "hermes_cli.kanban_loop_stub" in got["cmd"]


@pytest.mark.parametrize("default, green, body, stub", [
    ("host", ["ace-ai", "pool-1"], "do it", True),
    ("host", ["ace-ai", "pool-1"], None, True),
    ("host", ["pool-1"], "do it\nloop: studio\n", False),       # the opt-out
    ("host", ["pool-1"], "do it\r\nloop: studio\r\n", False),
    ("host", ["ace-ai", "pool-10"], "do it", False),             # this host is not green
    ("host", [], "do it", False),
    ("host", [], "do it\nloop: host\n", False),                 # an explicit line asks for the generation
    ("studio", ["pool-1"], "do it", False),
    ("studio", ["pool-1"], "do it\nloop: host\n", True),
    ("Pool", ["pool-1"], "do it", False),                        # an unknown value is the default
])
def test_the_switch_the_table_and_the_cards_line_decide(card, root, monkeypatch, tmp_path, default, green, body, stub):
    _switch(root, monkeypatch, *green, default=default)
    assert _is_stub(_capture(_REAL_SPAWN, monkeypatch, tmp_path, body)) is stub
    assert _events(card, loop_host.BOOKED) == ([{"host": "pool-1"}] if stub else [])
    assert not _is_stub(_capture(_REAL_SPAWN, monkeypatch, tmp_path, body, placed=False))


def test_an_explicit_line_asks_only_for_the_generation(card, root, monkeypatch, tmp_path):
    _switch(root, monkeypatch, holding=["pool-1"])
    assert _is_stub(_capture(_REAL_SPAWN, monkeypatch, tmp_path, "do it\nloop: host\n"))
    assert not _is_stub(_capture(_REAL_SPAWN, monkeypatch, tmp_path, "do it"))


@pytest.mark.parametrize("body", ["do it", "do it\nloop: host\n"])
def test_no_readiness_table_is_a_loop_on_this_host(card, root, monkeypatch, tmp_path, body):
    _switch(root, monkeypatch, "pool-1")
    (root / "state" / loop_host.READINESS_FILE).unlink()
    assert not _is_stub(_capture(_REAL_SPAWN, monkeypatch, tmp_path, body))


@pytest.mark.parametrize("body", ["do it", "do it\nloop: host\n"])
def test_a_deploy_books_no_host_loop_until_a_table_for_its_commit_is_saved(card, root, monkeypatch, tmp_path, body):
    """2026-12-26 08:26 (t_16247594): the tree moved, the hosts got its generation 27 minutes later, and 14 starts were
    refused on hosts the table still called green."""
    _switch(root, monkeypatch, "pool-1")
    assert _is_stub(_capture(_REAL_SPAWN, monkeypatch, tmp_path, body))
    monkeypatch.setattr(stub_mod, "runtime_commit", lambda: "b" * 40)
    assert not _is_stub(_capture(_REAL_SPAWN, monkeypatch, tmp_path, body))
    assert len(_events(card, loop_host.BOOKED)) == 1
    _table(root, "pool-1", commit="b" * 40)
    assert _is_stub(_capture(_REAL_SPAWN, monkeypatch, tmp_path, body))


def _refuse(conn, tid, monkeypatch, tmp_path, host="ace-ai"):
    """The host answers the real stub of ``tid``'s run with 96, and the stub's process is gone."""
    task = kb.get_task(conn, tid)
    with monkeypatch.context() as worker:
        for key, value in {"HERMES_KANBAN_TASK": tid, "HERMES_KANBAN_RUN_ID": str(task.current_run_id),
                           "HERMES_KANBAN_CLAIM_LOCK": task.claim_lock, "HERMES_KANBAN_OWNER_PID": str(os.getpid()),
                           "HERMES_KANBAN_DB": str(kb.kanban_db_path()), "HERMES_PROFILE": "alpha",
                           "KANBAN_WORKER_PLACEMENT": json.dumps({"host": host})}.items():
            worker.setenv(key, value)
        code = _serve(tmp_path, "sys.exit(96)")[0]
    monkeypatch.setattr(kb, "_recorded_worker_alive", lambda *a, **k: False)
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    monkeypatch.setitem(kb._recent_worker_exits, GONE_PID, (code, time.time()))


def _hosts(tid, kind=loop_host.BOOKED):
    return [p["host"] for p in _events(tid, kind)]


def test_a_refused_start_is_a_loop_on_another_host_on_the_same_tick(root, load1, monkeypatch, tmp_path):
    """The host answers 96: no cooldown, no failure, no ``infra_unavailable``. The real stub, dispatcher and guard.
    The start line holds every Studio loop (t_46ec20a5): the refused card waited for the next deploy."""
    load1[0] = 90.0
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        assert _held_dispatch(conn)[1] == [(tid, True)]
        first_host, = _hosts(tid)
        _refuse(conn, tid, monkeypatch, tmp_path, first_host)
        res, spawned = _held_dispatch(conn)
        assert set(_hosts(tid)) == {"ci-box", "ace-ai"} and _events(tid, loop_host.FALLBACK) == []
        assert spawned == [(tid, True)] and res.respawn_guarded == [] and res.infra_unavailable == []
        task, kinds = kb.get_task(conn, tid), [e.kind for e in kb.list_events(conn, tid)]
        first = conn.execute("SELECT outcome, error FROM task_runs WHERE task_id = ? ORDER BY id", (tid,)).fetchone()
        assert (task.status, task.consecutive_failures) == ("running", 0)
    assert first["outcome"] == "reclaimed" and f"{first_host} refused the worker loop (rc 96)" in first["error"]
    assert stub_mod.REFUSED in kinds and not {"infra_unavailable", "crashed", "respawn_guarded"} & set(kinds)


def test_a_card_every_green_host_refused_is_one_studio_loop_with_its_reason(root, load1, monkeypatch, tmp_path):
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        for n in (1, 2):
            assert _held_dispatch(conn)[1] == [(tid, True)] and len(_hosts(tid)) == n
            _refuse(conn, tid, monkeypatch, tmp_path, _hosts(tid)[-1])
        load1[0] = 90.0
        res, spawned = _held_dispatch(conn)
        assert spawned == [] and res.placement_waits[tid].startswith("studio_load ")
        load1[0] = 10.0
        assert _held_dispatch(conn)[1] == [(tid, False)]
    assert _events(tid, loop_host.FALLBACK) == [{"reason": "every green host refused it: ace-ai, ci-box"}]


def test_a_refused_card_waits_for_no_host_it_may_not_use(root, monkeypatch):
    """Only eligible hosts count: a card for ace-ai alone, which refused it, is not sent to ci-box."""
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        row, plan = {"id": tid, "body": "do it"}, _plan()

        def asked(only, row=row, force_host=None):
            return loop_host.candidate_hosts(only, plan, lambda *a: True, row, "alpha", None, route="portable", force_host=force_host,
                                             studio_loop=False, cache={}, conn=conn, board="default", left_out=str, first=[])

        assert asked(None) is None
        kb._append_event(conn, tid, stub_mod.REFUSED, {"host": "ace-ai", "commit": COMMIT, "rc": 96})
        assert asked(None) == ["ci-box"]
        assert asked(["ACE-AI"]) == ["ACE-AI"]
        assert asked(None, {**row, "body": "loop: studio"}) is None
        serving = plan.hosts["ci-box"]
        plan.slots["ci-box"] = 0                                    # full is still a host left, drained is not
        assert asked(None) == ["ci-box"]
        plan.hosts["ci-box"] = dataclasses.replace(serving, state="draining")
        assert asked(None) is None
        plan.hosts["ci-box"] = serving
        with monkeypatch.context() as held:
            held.setattr(kanban_pause_hold, "destination_wait", lambda host, cache: "pause_hold" if host == "ci-box" else None)
            assert asked(None) is None
        assert asked(None) == ["ci-box"]
        plan.detail["ci-box"] = {"boards": ["other"]}               # it cannot hold this card's board
        assert asked(None) is None
        plan.hosts["ci-box"] = dataclasses.replace(plan.hosts["ci-box"], profiles=("beta",))
        monkeypatch.setattr(loop_host, "start_hold", lambda *a, **k: "studio_load")
        assert asked(["ci-box", "ace-ai"], force_host="any") == ["ace-ai"]      # admit --host any, during a hold


def test_a_green_host_that_does_not_serve_the_assignee_is_no_host_left(root, load1, monkeypatch, tmp_path):
    """Prism a5012ed93641 and 9a5864804a93: ace-ai refused, ci-box serves only beta. The card waited ``pool_full`` for
    ever with the start line off, and with it on the wake named an admit that starts nothing."""
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    monkeypatch.setattr(loop_host, "_fallback_minutes", lambda: 60)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")

    def tick(conn):
        plan = _plan()
        plan.hosts["ci-box"] = dataclasses.replace(plan.hosts["ci-box"], profiles=("beta",))
        return _held_dispatch(conn, plan, spawn_limit=0)            # no last-resort start in a local slot

    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        assert tick(conn)[1] == [(tid, True)] and _hosts(tid) == ["ace-ai"]
        _refuse(conn, tid, monkeypatch, tmp_path)
        load1[0] = 90.0
        assert tick(conn)[0].placement_waits[tid] == "no_loop_host (ace-ai: refused its loop; ci-box: does not serve alpha)"
        with kb.write_txn(conn):
            conn.execute("UPDATE task_events SET created_at = created_at - 2400 WHERE task_id = ?", (tid,))
        tick(conn)
        wake, = _events(tid, "mechanical_wake")
        assert "--host" not in wake["text"] and "state/agent-start-line.off" in wake["text"]
        load1[0] = 10.0
        res, spawned = tick(conn)
        assert spawned == [(tid, False)] and res.placed == [(tid, "ace-ai")]
    assert _events(tid, loop_host.FALLBACK) == [
        {"reason": "refused by ace-ai; no start on ci-box (full, or not a host this card can use)"}]


def _age_events(conn, tid, seconds, kind="%"):
    with kb.write_txn(conn):
        conn.execute("UPDATE task_events SET created_at = created_at - ? WHERE task_id = ? AND kind LIKE ?", (seconds, tid, kind))


def test_a_card_no_host_takes_after_a_refusal_is_a_studio_loop_after_the_set_time(root, load1, monkeypatch, tmp_path):
    """The backstop for a wrong ``loop_hosts``: it names ci-box for ever, and ci-box never takes the card."""
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(loop_host, "loop_hosts", lambda *a: ["ci-box"])

    def tick(conn):
        plan = _plan()
        plan.slots["ci-box"] = 0
        return _held_dispatch(conn, plan, spawn_limit=0)            # no last-resort start in a local slot

    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        assert tick(conn)[1] == [(tid, True)] and _hosts(tid) == ["ace-ai"]
        _refuse(conn, tid, monkeypatch, tmp_path)
        assert tick(conn)[0].placement_waits[tid].startswith("pool_")
        _age_events(conn, tid, 590, stub_mod.REFUSED)
        assert tick(conn)[1] == []
        _age_events(conn, tid, 20, stub_mod.REFUSED)
        load1[0] = 90.0                                             # the start line decides, as for any Studio loop
        assert tick(conn)[0].placement_waits[tid].startswith("studio_load ")
        _age_events(conn, tid, 2400)
        tick(conn)
        why = "no host took it within 10 min after a refusal by ace-ai"
        wake, = _events(tid, "mechanical_wake")
        assert "studio_load " in wake["text"] and "--host any" in wake["text"]
        load1[0] = 10.0
        res, spawned = tick(conn)
        assert spawned == [(tid, False)] and res.placed == [(tid, "ace-ai")]
    assert _events(tid, loop_host.FALLBACK) == [{"reason": why}]


def test_a_loop_a_host_started_since_the_refusal_ends_the_fallback_clock(root, monkeypatch):
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        kb._append_event(conn, tid, stub_mod.REFUSED, {"host": "ace-ai", "commit": "b" * 40, "rc": 96})
        _age_events(conn, tid, 2400)
        assert loop_host.overdue(conn, tid) is None                 # another commit's refusal
        kb._append_event(conn, tid, stub_mod.REFUSED, {"host": "ace-ai", "commit": COMMIT, "rc": 96})
        assert loop_host.overdue(conn, tid) is None
        _age_events(conn, tid, 2400)
        assert loop_host.overdue(conn, tid)
        kb._append_event(conn, tid, stub_mod.STARTED, {"host": "ci-box", "commit": COMMIT})
        assert loop_host.overdue(conn, tid) is None
        assert [e.payload["host"] for e in kanban_db_graph.events_of_kind(conn, tid, stub_mod.STARTED)] == ["ci-box"]


@pytest.mark.parametrize("raw, minutes", [("3", 3), ("0", 0), ("-1", 10), ("true", 10), ("soon", 10)])
def test_a_fallback_time_that_is_no_count_is_the_default(root, raw, minutes):
    (root / "config.yaml").write_text(f"kanban:\n  loop_host_fallback_minutes: {raw}\n", encoding="utf-8")
    assert loop_host._fallback_minutes() == minutes


def test_the_wake_names_no_admit_for_a_card_routed_to_the_studio(root, load1, monkeypatch):
    """Prism 7c8776a8af22: its wait names no host either, and the wake took that for a portable card. The admit it
    names comes after the edit that lifts the pin (t_e448fb9e)."""
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it\nhost: studio\n")
        assert _held_dispatch(conn)[0].placement_waits[tid].startswith("studio_load ")
        _age_events(conn, tid, 2400)
        _held_dispatch(conn)
    wake, = _events(tid, "mechanical_wake")
    assert "does not help as the card stands" in wake["text"] and "If it cannot wait" not in wake["text"]
    assert wake["text"].index("edit ") < wake["text"].index("--host any")


def test_the_wake_names_admit_while_a_host_the_card_can_use_is_left(root, load1, monkeypatch):
    """Held by the stub cap alone: ace-ai refused it, ci-box can still run its loop."""
    _switch(root, monkeypatch, "ci-box", "ace-ai", cap=0)
    monkeypatch.setattr(loop_host, "_fallback_minutes", lambda: 60)
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        with kb.write_txn(conn):
            kb._append_event(conn, tid, stub_mod.REFUSED, {"host": "ace-ai", "commit": COMMIT, "rc": 96})
        _held_dispatch(conn)
        with kb.write_txn(conn):
            conn.execute("UPDATE task_events SET created_at = created_at - 2400 WHERE task_id = ?", (tid,))
        _held_dispatch(conn)
    wake, = _events(tid, "mechanical_wake")
    assert f"admit {tid} --host any" in wake["text"]


def test_a_refused_start_keeps_the_requeue_that_let_it_past_its_open_pr(root, load1, monkeypatch, tmp_path):
    """The requeue lifts the ``active_pr`` hold for one worker. A refused stub was none; the loop after it is."""
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(kb._PrStateResolver, "resolve", lambda *a, **k: "OPEN")
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        kb.add_comment(conn, tid, "alpha", "https://github.com/o/r/pull/7")
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"
        assert kb.requeue_task(conn, tid, actor="apollo", reason="finish the PR")[0]
        assert _held_dispatch(conn)[1] == [(tid, True)]
        _refuse(conn, tid, monkeypatch, tmp_path, _hosts(tid)[0])
        assert _held_dispatch(conn)[1] == [(tid, True)]
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"


def test_a_delegation_unit_is_never_a_host_loop(root, monkeypatch):
    _switch(root, monkeypatch, "ace-ai")
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        task = kb.get_task(conn, tid)
        assert loop_host.loops_on_host(conn, task, "portable")
        task.card_kind = "delegation_unit"  # the card says so, whatever its board is called
        assert not loop_host.loops_on_host(conn, task, "portable")


def _held_dispatch(conn, plan=None, **kw):
    """One tick; each start is booked the way ``_default_spawn`` books it."""
    spawned = []

    def spawn(task, workspace, *, board=None, placement=None):
        stub = placement is not None and kbd._book_host_loop(task, board, placement)
        spawned.append((task.id, stub))
        return GONE_PID

    plan = plan or _plan()
    plan.default_remote = True
    res = kbd.dispatch_once(conn, spawn_fn=spawn, max_spawn=64, spillover=plan, reconcile_orphans=False, **kw)
    return res, spawned


def test_the_start_line_lets_default_host_loops_through_up_to_the_cap(root, load1, monkeypatch):
    _switch(root, monkeypatch, "ci-box", "ace-ai", cap=2)
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        out = kb.create_task(conn, title="o", assignee="alpha", body="do it\nloop: studio")
        cards = [kb.create_task(conn, title=f"c{i}", assignee="alpha", body=f"do {i}") for i in range(3)]
        res, spawned = _held_dispatch(conn)
        assert spawned == [(cards[0], True), (cards[1], True)] and _starts(root) == 0
        assert kanban_db_graph.running_host_loops(conn) == 2
        assert all(res.placement_waits[t].startswith("studio_load ") for t in (out, cards[2]))
        assert _held_dispatch(conn)[1] == []                    # counted from the board, not from the tick
        kb.complete_task(conn, cards[0], summary="done")
        assert _held_dispatch(conn)[1] == [(cards[2], True)]    # an ended run gives its place back
        load1[0] = 10.0
        assert _held_dispatch(conn)[1] == [(out, False)]


def test_past_the_cap_a_quiet_host_still_starts_stubs(root, load1, monkeypatch):
    _switch(root, monkeypatch, "ci-box", "ace-ai", cap=0)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        assert _held_dispatch(conn)[1] == [(tid, True)] and _starts(root) == 1


def _held_admit(conn, tid, host, **kw):
    """``kanban admit`` through the dispatcher's lane: (the wait it left, [(card, is it a stub)])."""
    spawned = []

    def spawn(task, workspace, *, board=None, placement=None):
        spawned.append((task.id, placement is not None and kbd._book_host_loop(task, board, placement)))
        return GONE_PID

    res = kbd.admit_once(conn, tid, host, spawn_fn=spawn, spillover=_plan(), **kw)
    return res.placement_waits.get(tid), spawned


def test_admit_in_a_hold_starts_a_host_loop_even_past_the_stub_cap(root, load1, monkeypatch):
    _switch(root, monkeypatch, "ace-ai", cap=0)
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        assert _held_dispatch(conn)[1] == []
        assert _held_admit(conn, tid, "ace-ai") == (None, [(tid, True)])
    assert _starts(root) == 0


@pytest.mark.parametrize("green, body, host, where", [
    (["ace-ai"], "do it", "studio", "`--host any` looks for an eligible pool host that can run its loop."),
    (["ace-ai"], "do it", "ci-box", "`--host any` looks for an eligible pool host that can run its loop."),  # a pool host, a loop here
    (["ace-ai"], "do it\nloop: studio", "ace-ai", "no pool host can run its loop."),
    ([], "do it", "ace-ai", "no pool host can run its loop."),
])
def test_admit_in_a_hold_refuses_a_loop_on_the_studio_and_says_where_it_could_run(
        root, load1, monkeypatch, green, body, host, where):
    _switch(root, monkeypatch, *green)
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body=body)
        wait, spawned = _held_admit(conn, tid, host)
        assert spawned == [] and kb.get_task(conn, tid).status == "ready"
        assert wait.startswith(loop_host.ADMIT_FULL_LOOP) and "studio_load (" in wait and where in wait, wait
        assert _held_admit(conn, tid, host, studio_loop=True) == (None, [(tid, False)])


def _lane_profile(root, pool_host):
    _profile(root, config={"model": {"default": "y", "provider": "rig"},
                           "foreign_lane": {"worker_command": ["/bin/true"], "pool_host": pool_host}})


@pytest.mark.parametrize("body", ["do it", "do it\nloop: studio"])
def test_a_native_lane_starts_on_a_pool_host_in_a_hold(root, load1, monkeypatch, body):
    """t_2bdd2c0b: cc-worker cards waited on ``studio_load`` though their lane runs on the pool host they are placed on.
    No host is green here: the lane needs no generation of this tree."""
    _switch(root, monkeypatch, cap=1)
    _lane_profile(root, True)
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        first, second = (kb.create_task(conn, title=t, assignee="alpha", body=f"{t}: {body}") for t in "ab")
        res, spawned = _held_dispatch(conn)
        assert spawned == [(first, True)] and _hosts(first)[0] in ("ci-box", "ace-ai")
        assert res.placement_waits[second].startswith("studio_load ")       # counted against the stub cap
        with kb.write_txn(conn):
            conn.execute("UPDATE task_events SET created_at = created_at - 2400 WHERE task_id = ?", (second,))
        _held_dispatch(conn)
        assert f"admit {second} --host any" in _events(second, "mechanical_wake")[0]["text"]
        wait, spawned = _held_admit(conn, second, "studio")
        assert spawned == [] and "would run on the Studio" in wait
        assert _held_admit(conn, second, "ace-ai") == (None, [(second, True)]) and _hosts(second) == ["ace-ai"]
        third = kb.create_task(conn, title="c", assignee="alpha", body=body)
        assert _held_admit(conn, third, "any") == (None, [(third, True)])
    assert _starts(root) == 0


def test_a_native_lane_that_runs_here_is_held(root, load1, monkeypatch):
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    _lane_profile(root, False)
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        res, spawned = _held_dispatch(conn)
        assert spawned == [] and res.placement_waits[tid].startswith("studio_load ")
        wait, spawned = _held_admit(conn, tid, "ace-ai")
        assert spawned == [] and kb.get_task(conn, tid).status == "ready", wait


@pytest.mark.parametrize("placed", [True, False])
def test_the_real_spawn_of_a_native_lane_books_the_host_it_runs_on(card, root, monkeypatch, tmp_path, placed):
    _switch(root, monkeypatch)
    _lane_profile(root, True)
    got = _capture(_REAL_SPAWN, monkeypatch, tmp_path, "do it", placed=placed)
    assert "hermes_cli.kanban_native_worker" in got["cmd"]
    assert _events(card, loop_host.BOOKED) == ([{"host": "pool-1"}] if placed else [])


def _pause_agents(root, monkeypatch, mode):
    (root / "state" / studio_agent_pause.MARKER_NAME).write_text(json.dumps(
        {"reason": "filming", "by": "ace", "at": time.time(), "until": None, "mode": mode}), encoding="utf-8")


def _hold_studio(root, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(kanban_pause_hold, "local_names", lambda: ["studio-x"])
    holds = root / "state" / "fwa" / "holds" / "studio-x"
    holds.mkdir(parents=True)
    (holds / "h1.json").write_text(json.dumps({
        "schema": 1, "id": "h1", "host": "studio-x", "kind": "pause", "lanes": ["kanban"], "owner": "card:t_x",
        "drive": True, "by": "apollo", "card": "t_x", "reason": "bios", "since": now - 60, "until": now + 3600,
        "end": {"kind": "time", "until": now + 3600}}), encoding="utf-8")


_OTHER_HOLDS = [
    pytest.param(lambda r, m: _pause_agents(r, m, "recording"), "studio_agent_pause (by ace: filming)", id="recording"),
    pytest.param(lambda r, m: _pause_agents(r, m, "manual"), "studio_agent_pause (by ace: filming)", id="agent-pause"),
    pytest.param(_hold_studio, "pause_hold (studio-x:fwa:pause:h1 ", id="fwa-hold"),
]


@pytest.mark.parametrize("studio_loop", [False, True])
@pytest.mark.parametrize("load_now", [10.0, 90.0])
@pytest.mark.parametrize("hold, named", _OTHER_HOLDS)
def test_admit_starts_no_studio_loop_through_another_hold(root, load1, monkeypatch, hold, named, load_now, studio_loop):
    """Prism 2ddd717c38f6, 108a02394ffa: with the flag, and at normal load without it, admit started a full Studio loop
    for a card on a pool host while the owner was filming."""
    _switch(root, monkeypatch, "ace-ai")
    load1[0] = load_now
    hold(root, monkeypatch)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        wait, spawned = _held_admit(conn, tid, "ci-box", studio_loop=studio_loop)
        assert spawned == [] and kb.get_task(conn, tid).status == "ready" and _starts(root) == 0
        assert wait.startswith(loop_host.ADMIT_FULL_LOOP) and named in wait and "--studio-loop" not in wait, wait
        assert _held_admit(conn, tid, "ace-ai", studio_loop=studio_loop) == (None, [(tid, True)])  # its loop runs there


@pytest.mark.parametrize("hold, named", _OTHER_HOLDS)
def test_a_load_refusal_offers_the_override_only_when_nothing_else_holds(root, load1, monkeypatch, hold, named):
    _switch(root, monkeypatch, "ace-ai")
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        assert "--studio-loop" in _held_admit(conn, tid, "ci-box")[0]
        hold(root, monkeypatch)
        wait, spawned = _held_admit(conn, tid, "ci-box")
    assert spawned == [] and "--host any" in wait and "--studio-loop" not in wait


@pytest.mark.parametrize("default, green", [("studio", ["ci-box", "ace-ai"]), ("host", [])])
def test_the_start_line_holds_a_card_that_would_loop_here(root, load1, monkeypatch, default, green):
    _switch(root, monkeypatch, *green, default=default)
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        res, spawned = _held_dispatch(conn)
    assert spawned == [] and res.placement_waits[tid].startswith("studio_load ")


def test_a_card_whose_green_host_is_no_host_of_the_board_is_not_placed_on_another(root, load1, monkeypatch):
    _switch(root, monkeypatch, "some-other-host")
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        res, spawned = _held_dispatch(conn)
        assert kb.get_task(conn, tid).status == "ready"
    assert spawned == [] and res.placement_waits[tid].startswith("no_loop_host (")


def test_the_switch_ships_off():
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    assert DEFAULT_CONFIG["kanban"]["worker_loop_default"] == "studio"
    assert "worker_loop_max_stubs" not in DEFAULT_CONFIG["kanban"]          # no count to set (t_e25aa78b)
    assert DEFAULT_CONFIG["kanban"]["loop_host_fallback_minutes"] == loop_host.FALLBACK_MINUTES_DEFAULT == 10


# -- group 5: only a loop that can log in there goes there ------------------------------------------------------------

def _provider(**entry):
    return {"model": {"default": "y", "provider": "rig"}, "providers": {"rig": {"base_url": "http://rig.test/v1", **entry}}}


@pytest.mark.parametrize("body", ["do it", "do it\nloop: host\n"])
@pytest.mark.parametrize("config, stub", [
    (_provider(key_env="RIG_KEY"), True),
    (_provider(key_env="RIG_KEY", base_url="http://127.0.0.1:7001/v1"), True),      # the door the table asked for
    (_provider(key_env="RIG_KEY", base_url="http://127.0.0.1:7002/v1"), False),     # a door no host is known to have
    (_provider(key_env="OTHER_KEY"), False),                                        # only in the dispatcher's own env
    (_provider(key_cmd="touch @RAN@; echo sk-rig-0123456789abcdef"), False),
    (_provider(), False),
    ({"model": {"default": "gpt", "provider": "openai-codex"}}, False),             # OAuth, in auth.json
    ({"model": {"default": "y"}}, False),
])
def test_a_loop_whose_login_stays_here_stays_here(card, root, monkeypatch, tmp_path, config, stub, body):
    ran = tmp_path / "ran"
    _switch(root, monkeypatch, "pool-1")
    _profile(root, config=json.loads(json.dumps(config).replace("@RAN@", str(ran))))
    monkeypatch.setenv("OTHER_KEY", "sk-other-0123456789abcdef")
    assert _is_stub(_capture(_REAL_SPAWN, monkeypatch, tmp_path, body)) is stub
    assert not ran.exists()


@pytest.mark.parametrize("has_it", ["ace-ai", "ci-box"])
def test_a_card_for_a_door_some_hosts_have_goes_to_one_of_those(root, load1, monkeypatch, has_it):
    """t_82e60f3c: every green host answered on the Claude door, three on the Astra one too; its cards went nowhere."""
    lacks, = {"ace-ai", "ci-box"} - {has_it}
    _switch(root, monkeypatch, "ci-box", "ace-ai", also=f"Also answers: 7002 (cpa) on {has_it}\nAlso answers: 7003 (x) on none\n")
    _profile(root, config=_provider(key_env="RIG_KEY", base_url="http://127.0.0.1:7002/v1"))
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        def tick(tid):
            return _held_dispatch(conn)[0].placement_waits.get(tid)

        for n in range(2):
            tid = kb.create_task(conn, title=f"c{n}", assignee="alpha", body=f"do {n}")
            assert tick(tid) is None and _hosts(tid) == [has_it]
        other = kb.create_task(conn, title="o", assignee="alpha", body="do it")
        wait, spawned = _held_admit(conn, other, lacks)
        assert spawned == [] and "`--host any` looks for" in wait
        assert _held_admit(conn, other, "any") == (None, [(other, True)]) and _hosts(other) == [has_it]
        _table(root, "ci-box", "ace-ai", also="Also answers: 7002 (cpa) on none\n")
        last = kb.create_task(conn, title="l", assignee="alpha", body="do that")
        assert tick(last) == ("no_loop_host (its provider rig has no door on any pool host: "
                              "port 7002 answers on none of ace-ai, ci-box)") and _hosts(last) == []
        _profile(root, config=_provider(key_env="RIG_KEY", base_url="http://127.0.0.1:7001/v1"))
        assert tick(last) is None and len(_hosts(last)) == 1            # the other door's cards lose no host


def test_the_route_the_card_will_run_on_decides(root, load1, monkeypatch):
    """A pin, and a lane's override, to a provider that logs in here only: held as the full loop it would be."""
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    _profile(root, "beta")
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        pinned = kb.create_task(conn, title="p", assignee="alpha", body="do it")
        conn.execute("UPDATE tasks SET model_override = 'gpt', provider_override = 'openai-codex' WHERE id = ?", (pinned,))
        lane = kb.create_task(conn, title="l", assignee="beta", body="do it")
        kb.set_lane_model_override(
            conn, assignee="beta", model="gpt", provider="openai-codex", expires_at=int(time.time()) + 3600)
        plain = kb.create_task(conn, title="a", assignee="alpha", body="do it")
        res, spawned = _held_dispatch(conn)
    assert spawned == [(plain, True)]
    told = "no_loop_host (its provider openai-codex has no login that can be sent to any pool host)"
    assert res.placement_waits[pinned] == told and studio_agent_pause.is_load_wait(told)
    assert res.placement_waits[lane].startswith("studio_load ")         # no pool host serves beta: bound to this one


def test_an_unassigned_card_is_judged_as_the_default_assignee(root, load1, monkeypatch):
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee=None, body="do it")
        assert _held_dispatch(conn, default_assignee="alpha")[1] == [(tid, True)]


def _oauth_row(**row):
    return {"id": "a1", "label": "mine", "auth_type": "oauth", "priority": 0, "source": "manual:pkce",
            "access_token": "sk-ant-oat01-stored-login-0001-cdef", "refresh_token": "r", "expires_at_ms": 4102444800000, **row}


def _builtin(provider, **model):
    return {"model": {"default": "y", "provider": provider, **model}}


@pytest.mark.parametrize("config, env, pool, url", [
    # The runtime puts a matching model.base_url before the provider's own URL (50d4eba3f272).
    (_builtin("minimax", base_url="http://127.0.0.1:7002/anthropic"), "MINIMAX_API_KEY=sk-mm-0123456789-cdef", {},
     "http://127.0.0.1:7002/anthropic"),
    # It asks the login store before .env (dd3a7a4abb99).
    (_builtin("anthropic"), "ANTHROPIC_API_KEY=sk-ant-api03-0123456789-cdef", {}, "https://api.anthropic.com"),
    (_builtin("anthropic"), "ANTHROPIC_API_KEY=sk-ant-api03-0123456789-cdef", {"anthropic": [_oauth_row()]}, None),
    (_provider(key_env="RIG_KEY"), "RIG_KEY=sk-rig-0123456789-cdef",
     {"custom:rig": [_oauth_row(auth_type="api_key", source="manual", access_token="sk-rig-stored-0001-cdef",
                                base_url="http://rig.test/v1")]}, None),
    # The same key stored with another URL: auth.json is not sent, so the host would call the .env one (7dcdf6b3a7eb).
    (_builtin("minimax"), "MINIMAX_API_KEY=sk-mm-same-key-in-both-cdef\nMINIMAX_BASE_URL=http://127.0.0.1:7002/anthropic",
     {"minimax": [_oauth_row(auth_type="api_key", source="manual", access_token="sk-mm-same-key-in-both-cdef",
                             base_url="http://127.0.0.1:7001/anthropic")]}, None),
    # Loading or picking would delete this long-dead login from auth.json (befb8fe05b05).
    (_builtin("minimax"), "MINIMAX_API_KEY=sk-mm-the-live-one-cdef",
     {"minimax": [_oauth_row(auth_type="api_key", source="manual", access_token="sk-mm-the-dead-one-cdef",
                             last_status="dead", last_status_at=1.0)]}, None),
    (_provider(key_env="RIG_KEY"), "RIG_KEY=sk-rig-only-in-the-env-file-cdef",
     {"custom:rig": [{"id": "e1", "label": "RIG_KEY", "auth_type": "api_key", "priority": 0, "source": "env:RIG_KEY"}]},
     "http://rig.test/v1"),
    # OpenRouter has no row in the provider registry (51d5186fa6d1).
    (_builtin("openrouter"), "OPENROUTER_API_KEY=sk-or-v1-0123456789-cdef", {}, "https://openrouter.ai/api/v1"),
    (_builtin("openrouter"), "EMPTY=", {}, None),
])
def test_the_login_and_the_url_are_the_ones_the_worker_would_use(root, config, env, pool, url):
    from types import SimpleNamespace
    _profile(root, config=config, env=env + "\n")
    store = root / "profiles" / "alpha" / "auth.json"
    store.write_text(json.dumps({"version": 1, "providers": {}, "credential_pool": pool}), encoding="utf-8")
    task = SimpleNamespace(id="t", assignee="alpha", model_override=None, provider_override=None)
    assert stub_mod.login_url(task) == url
    assert json.loads(store.read_text(encoding="utf-8"))["credential_pool"] == pool     # asked about: nothing written


def test_a_held_card_is_judged_on_the_fallback_its_capped_provider_gives_it(root, load1, monkeypatch):
    """3173eec2d742: the start line asked about the capped primary, whose door no pool host has."""
    from hermes_cli import kanban_provider_health as health
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    capped = {"model": {"default": "y", "provider": "rig"},
              "providers": {"rig": {"key_env": "RIG_KEY", "base_url": "http://127.0.0.1:7002/v1"},
                            "spare": {"key_env": "RIG_KEY", "base_url": "http://127.0.0.1:7001/v1"}}}
    _profile(root, config=capped)
    monkeypatch.setattr(health, "configured_probes", lambda: {"rig": "http://probe.test/health"})
    monkeypatch.setattr(health, "_fetch", lambda url, cache, provider: {"eligible_count": 0} if "probe.test" in url else None)
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        res, spawned = _held_dispatch(conn)                 # no rung to fall back to: held here, no capacity verdict booked
        assert spawned == [] and res.placement_waits[tid].startswith("no_loop_host (its provider rig has no door ") and res.respawn_guarded == []
        assert not [e for e in kb.list_events(conn, tid) if e.kind == "deferred"]
        _profile(root, config={**capped, "fallback_providers": [{"provider": "spare", "model": "z"}]})
        assert _held_dispatch(conn)[1] == [(tid, True)] and _starts(root) == 0
