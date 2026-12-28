"""An unreadable board pointer stops the dispatcher with a page, not in silence (FAST-4c, t_15b94012).

``_kanban_dispatch_allowed`` is what the gateway's dispatcher asks before every tick and every spawn. The page goes
through the real resolver and a real child process: ``<home>/scripts/notify.py`` here is a script that records its
arguments.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from gateway import kanban_pointer_fault as fault
from gateway.kanban_watchers_common import _kanban_dispatch_allowed
from hermes_cli import kanban_coordinator as kco
from hermes_cli import kanban_db as kb

from tests.waiting import wait_until

RECORDER = """import json, os, sys
out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sent.jsonl")
with open(out, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "producer": os.environ.get("NOTIFY_PRODUCER")}) + "\\n")
sys.exit(int(open(os.path.join(os.path.dirname(out), "rc")).read()))
"""


@pytest.fixture
def board(tmp_path, monkeypatch):
    """A kanban home with a notify.py that records each page and exits with the code in ``scripts/rc``."""
    home = tmp_path / "home"
    (home / "scripts").mkdir(parents=True)
    (home / "scripts" / "notify.py").write_text(RECORDER, encoding="utf-8")
    (home / "scripts" / "rc").write_text("0")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(fault, "_paged", None)
    monkeypatch.setattr(fault, "_logged", None)
    monkeypatch.setattr(fault, "_retry_at", float("inf"))
    assert kb.kanban_home() == home
    return home


def _pages(home: Path) -> list:
    sent = home / "scripts" / "sent.jsonl"
    return [json.loads(line) for line in sent.read_text(encoding="utf-8").splitlines()] if sent.exists() else []


def _break(home: Path, text: str) -> Path:
    path = kco.pointer_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_an_unreadable_pointer_stops_the_dispatcher_with_one_page_per_fault(board, caplog):
    assert _kanban_dispatch_allowed() is True and _pages(board) == []          # no pointer file: the board is here
    path = _break(board, "{ not json")
    with caplog.at_level(logging.ERROR, logger="gateway.run"):
        assert [_kanban_dispatch_allowed() for _ in range(3)] == [False, False, False]
    assert len([r for r in caplog.records if "board pointer cannot be read" in r.getMessage()]) == 1
    wait_until(lambda: len(_pages(board)) == 1)
    page = _pages(board)[0]
    message = page["argv"][page["argv"].index("--send") + 1]
    assert str(path) in message and "JSONDecodeError" in message and "starts no card" in message
    assert page["argv"][-2:] == ["--sev", "error"] and page["producer"] == "kanban-dispatcher"

    _break(board, json.dumps({"state": "elsewhere"}))                          # another fault: its own page
    assert _kanban_dispatch_allowed() is False
    wait_until(lambda: len(_pages(board)) == 2)
    assert "is not here, moving or away" in _pages(board)[1]["argv"][1]

    kco.write_pointer(board, kco.Pointer(kco.AWAY, "b-host", "b", "hermes", 1))
    assert _kanban_dispatch_allowed() is False                                 # readable and away: no fault, no page
    path.unlink()
    assert _kanban_dispatch_allowed() is True
    _break(board, json.dumps({"state": "elsewhere"}))                          # the same fault after a readable spell
    assert _kanban_dispatch_allowed() is False
    wait_until(lambda: len(_pages(board)) == 3)
    assert [_kanban_dispatch_allowed() for _ in range(3)] == [False, False, False] and len(_pages(board)) == 3


def test_a_page_that_was_not_delivered_is_sent_again_after_the_retry_time(board, monkeypatch):
    (board / "scripts" / "rc").write_text("3")
    _break(board, "[]")
    assert _kanban_dispatch_allowed() is False
    wait_until(lambda: len(_pages(board)) == 1 and fault._retry_at != float("inf"))
    assert _kanban_dispatch_allowed() is False and len(_pages(board)) == 1     # not on the next tick
    (board / "scripts" / "rc").write_text("0")
    monkeypatch.setattr(fault, "_retry_at", 0.0)                               # the retry time has come
    assert _kanban_dispatch_allowed() is False
    wait_until(lambda: len(_pages(board)) == 2)
    assert fault._retry_at == float("inf")
