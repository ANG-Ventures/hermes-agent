"""Operator ruling (t_81d42ebf): a browser web chat follows the chat rule for the kanban dispatch pause.

The web chat has no login and is reachable from the house network, so ``/kanban dispatch-pause`` and
``/kanban dispatch-resume`` sent over a WebSocket (browser) are refused before the slash worker runs them. The local
TUI (stdio) and the desktop app (``HERMES_DESKTOP=1``) are the machine's user and still reach the worker.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from tui_gateway import server
from tui_gateway.transport import bind_transport, reset_transport
from tui_gateway.ws import WSTransport


class _Worker:
    ran: list = []

    def __init__(self, *a, **kw):
        pass

    def run(self, command, *, web=False):
        _Worker.ran.append(command)
        return "worker ran it"

    def close(self):
        pass


@pytest.fixture
def session(monkeypatch):
    _Worker.ran = []
    monkeypatch.setattr(server, "_SlashWorker", _Worker)
    monkeypatch.delenv("HERMES_DESKTOP", raising=False)
    monkeypatch.delenv("HERMES_TUI_DASHBOARD", raising=False)
    sid = "kanban-web-sid"
    server._sessions[sid] = {"session_key": "kanban-web-key", "running": False, "history": [],
                             "history_lock": threading.Lock(), "agent": None, "cwd": ""}
    yield sid
    server._sessions.pop(sid, None)


def _exec(sid, command, transport):
    token = bind_transport(transport)
    try:
        return server._methods["slash.exec"](1, {"session_id": sid, "command": command})
    finally:
        reset_transport(token)


def _ws():
    return WSTransport.__new__(WSTransport)


@pytest.mark.parametrize("command", ["/kanban dispatch-resume", "/kanban --board default dispatch-resume",
                                     "/kanban dispatch-pause --reason web --by web"])
def test_browser_pause_and_resume_are_refused(session, command):
    resp = _exec(session, command, _ws())
    out = resp["result"]["output"]
    assert "refused" in out and "web chat" in out, out
    assert _Worker.ran == [], "the verb reached the slash worker"


def test_browser_other_kanban_verbs_still_reach_the_worker(session):
    resp = _exec(session, "/kanban list", _ws())
    assert resp["result"]["output"] == "worker ran it"
    assert _Worker.ran == ["/kanban list"]


def test_desktop_and_local_tui_still_reach_the_worker(session, monkeypatch):
    resp = _exec(session, "/kanban dispatch-resume", None)   # stdio: the local TUI
    assert resp["result"]["output"] == "worker ran it"
    monkeypatch.setenv("HERMES_DESKTOP", "1")
    resp = _exec(session, "/kanban dispatch-resume", _ws())
    assert resp["result"]["output"] == "worker ran it"
    assert len(_Worker.ran) == 2


@pytest.mark.parametrize("command", ["/kanb dispatch-resume", "/kan dispatch-pause --reason x --by y"])
def test_browser_prefix_spelling_is_refused(session, command):
    """The worker expands a unique prefix to /kanban: the gate must see the same verb (Prism ba905153691f)."""
    resp = _exec(session, command, _ws())
    assert "refused" in resp["result"]["output"]
    assert _Worker.ran == [], "a prefix spelling reached the slash worker"


def test_dashboard_pty_chat_over_stdio_is_refused(session, monkeypatch):
    """A named-profile dashboard chat runs its own gateway over stdio with HERMES_TUI_DASHBOARD=1 (Prism
    898e3acc5ac5): it is the browser surface, so it is refused like the WebSocket path."""
    monkeypatch.setenv("HERMES_TUI_DASHBOARD", "1")
    resp = _exec(session, "/kanban dispatch-resume", None)
    assert "refused" in resp["result"]["output"]
    assert _Worker.ran == []
    monkeypatch.setenv("HERMES_DESKTOP", "1")   # the desktop app's dashboard is the machine's user
    resp = _exec(session, "/kanban dispatch-resume", None)
    assert resp["result"]["output"] == "worker ran it"


class _WebFlagWorker(_Worker):
    flags: list = []

    def run(self, command, *, web=False):
        _WebFlagWorker.flags.append(web)
        return super().run(command)


def test_browser_request_carries_its_surface_into_the_worker(session, monkeypatch):
    """A quick_commands alias (/resume-dispatch) is expanded inside the worker, past the name gate (Prism
    ba905153691f): the browser request must tell the worker its surface, the local TUI's must not."""
    _WebFlagWorker.flags = []
    monkeypatch.setattr(server, "_SlashWorker", _WebFlagWorker)
    assert _exec(session, "/resume-dispatch", _ws())["result"]["output"] == "worker ran it"
    server._sessions[session].pop("slash_worker", None)
    assert _exec(session, "/resume-dispatch", None)["result"]["output"] == "worker ran it"
    assert _WebFlagWorker.flags == [True, False]


@pytest.fixture
def paused_home(tmp_path, monkeypatch):
    from hermes_cli import kanban_dispatch_pause as kdp

    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(root))
    for var in ("HERMES_KANBAN_TASK", "HERMES_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    # cli.exec starts its child with ``-P`` (upstream): the checkout comes from PYTHONPATH, as the
    # launcher sets it, never from the working directory.
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[2]))
    kdp.engage("containment", "apollo", now=100.0)
    return kdp


class _AliasCLI:
    """The worker's CLI, reduced to the real quick_commands alias re-dispatch and the real /kanban handler."""

    config = {"quick_commands": {"resume-dispatch": {"type": "alias", "target": "/kanban dispatch-resume"}}}

    def _console_print(self, text):
        print(text)

    def process_command(self, cmd, redispatch=False):
        from cli import HermesCLI

        base = cmd.split()[0].lstrip("/")
        if base in self.config["quick_commands"]:
            return HermesCLI._run_quick_command(self, f"/{base}", self.config["quick_commands"][base], "")
        HermesCLI._handle_kanban_command(self, cmd)
        return True


def test_worker_refuses_an_aliased_resume_from_the_browser(paused_home, monkeypatch):
    from tui_gateway import slash_worker

    monkeypatch.setattr(slash_worker, "_refuse_skill_slash", lambda cmd: None)
    out = slash_worker._run_for_surface(_AliasCLI(), "/resume-dispatch", web=True)
    assert "refused" in out and "web chat" in out, out
    assert paused_home.is_paused() is True and paused_home.get_state()["by"] == "apollo"
    out = slash_worker._run_for_surface(_AliasCLI(), "/resume-dispatch", web=False)   # the local TUI
    assert "refused" not in out, out
    assert paused_home.is_paused() is False


def _cli_exec(argv, transport):
    token = bind_transport(transport)
    try:
        return server._methods["cli.exec"](1, {"argv": argv, "timeout": 120})
    finally:
        reset_transport(token)


@pytest.mark.parametrize("argv", [["kanban", "dispatch-resume"], ["kanban", "--board", "default", "dispatch-resume"],
                                  ["kanban", "dispatch-pause", "--reason", "web", "--by", "web"]])
def test_browser_cli_exec_cannot_pause_or_resume(paused_home, monkeypatch, argv):
    """cli.exec on the same browser WebSocket runs the real CLI (Prism 0f283be681df): the child is marked as a web
    chat request and the CLI handler refuses the parsed verb, so the marker and its record stay as they were."""
    monkeypatch.delenv("HERMES_DESKTOP", raising=False)
    monkeypatch.delenv("HERMES_TUI_DASHBOARD", raising=False)
    res = _cli_exec(argv, _ws())["result"]
    assert res["code"] != 0 and "refused" in res["output"] and "web chat" in res["output"], res
    assert paused_home.is_paused() is True and paused_home.get_state()["by"] == "apollo"


def test_local_cli_exec_still_resumes(paused_home, monkeypatch):
    monkeypatch.delenv("HERMES_DESKTOP", raising=False)
    monkeypatch.delenv("HERMES_TUI_DASHBOARD", raising=False)
    res = _cli_exec(["kanban", "dispatch-resume"], None)["result"]   # stdio: the local TUI
    assert res["code"] == 0 and "resumed" in res["output"], res
    assert paused_home.is_paused() is False


def test_browser_shell_exec_child_is_marked(monkeypatch):
    """shell.exec children carry the same web chat mark, so `hermes kanban dispatch-resume` there is refused too."""
    from hermes_cli.kanban import WEB_CHAT_ENV

    monkeypatch.delenv("HERMES_DESKTOP", raising=False)
    monkeypatch.delenv("HERMES_TUI_DASHBOARD", raising=False)
    seen = []
    monkeypatch.setattr(server, "_captured_exec", lambda rid, cmd, timeout, **kw: seen.append(kw["env"]) or {})
    for transport in (_ws(), None):
        token = bind_transport(transport)
        try:
            server._methods["shell.exec"](1, {"command": "true"})
        finally:
            reset_transport(token)
    assert [e.get(WEB_CHAT_ENV) for e in seen] == ["1", None]


def test_slash_worker_wire_carries_the_web_flag():
    """Desk K13 mutation survivor: dropping `web` from the JSON line _SlashWorker.run writes to the worker's stdin
    left every test green, and the worker then runs a browser alias of dispatch-resume as a local shell."""
    import io
    import queue

    def _worker():
        w = object.__new__(server._SlashWorker)
        w.proc = type("P", (), {"poll": lambda self: None, "stdin": io.StringIO()})()
        w.stdout_queue, w._lock, w._seq = queue.Queue(), threading.Lock(), 0
        w.stdout_queue.put({"id": 1, "ok": True, "output": "ok"})
        return w

    web, local = _worker(), _worker()
    assert web.run("/kanban dispatch-resume", web=True) == "ok"
    assert local.run("/kanban dispatch-resume") == "ok"
    assert json.loads(web.proc.stdin.getvalue()).get("web") is True
    assert "web" not in json.loads(local.proc.stdin.getvalue())
