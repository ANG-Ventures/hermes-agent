"""Operator ruling (t_81d42ebf): a browser web chat follows the chat rule for the kanban dispatch pause.

The web chat has no login and is reachable from the house network, so ``/kanban dispatch-pause`` and
``/kanban dispatch-resume`` sent over a WebSocket (browser) are refused before the slash worker runs them. The local
TUI (stdio) and the desktop app (``HERMES_DESKTOP=1``) are the machine's user and still reach the worker.
"""

from __future__ import annotations

import threading

import pytest

from tui_gateway import server
from tui_gateway.transport import bind_transport, reset_transport
from tui_gateway.ws import WSTransport


class _Worker:
    ran: list = []

    def __init__(self, *a, **kw):
        pass

    def run(self, command):
        _Worker.ran.append(command)
        return "worker ran it"

    def close(self):
        pass


@pytest.fixture
def session(monkeypatch):
    _Worker.ran = []
    monkeypatch.setattr(server, "_SlashWorker", _Worker)
    monkeypatch.delenv("HERMES_DESKTOP", raising=False)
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
