"""The tool files ask ``agent.execution`` whether they run under a card, not the inherited ``HERMES_KANBAN_TASK``
(design note D3, slice D3-16)."""
from __future__ import annotations

import json
import os
from contextlib import contextmanager, nullcontext
from pathlib import Path

import pytest

from agent import delegation_context as dc
from agent import execution as ex

_CARD = "t_1"
_EXPORT = f"HERMES_KANBAN_TASK={_CARD}"


def _send_message(_monkeypatch) -> bool:
    from gateway.outbound.send import _check_send_message

    return _check_send_message()


def _slash_review(_monkeypatch) -> bool:
    from approval.write_approval import _slash_review_surface

    return _slash_review_surface()


def _ssh_export(monkeypatch) -> bool:
    from terminal_backends.ssh import _placed_kanban_exports

    monkeypatch.setenv("KANBAN_WORKER_PLACEMENT", json.dumps({"env": {"TERMINAL_CWD": "/w"}}))
    return _EXPORT in _placed_kanban_exports()


def _sign_grant(monkeypatch) -> str:
    from tools.delegate_tool_sign_grant import SignGrantError, _caller_may_grant

    monkeypatch.setattr("hermes_cli.kanban_identity.worker_ancestor_profile", lambda: None)
    with pytest.raises(SignGrantError) as refused:
        _caller_may_grant("nobody")
    return next(who for who in ("delegate child", "kanban worker", "not an operator") if who in str(refused.value))


def _session_model(monkeypatch) -> str | None:
    from tools import session_model_tool

    monkeypatch.setattr(session_model_tool, "_runner", object)
    refusal = session_model_tool._refusal()
    return refusal and next(who for who in ("delegate children", "kanban workers") if who in refusal)


def _kanban_tools(_monkeypatch) -> bool:
    from tools.toolsets import _select_tool_names

    return "kanban_complete" in _select_tool_names(["file"], None, quiet_mode=True)


def _search_card(_monkeypatch) -> str:
    from tools.web_search_budget import caller

    return caller().card


def _schema_key() -> tuple:
    from tools.schemas import _tool_defs_cache_key

    key = _tool_defs_cache_key(["file"], None, False)
    assert key is not None
    return key


_READERS = (_send_message, _slash_review, _ssh_export, _sign_grant, _session_model, _kanban_tools, _search_card)
# What each reader answered at the parent commit, in the order of _READERS.
_ANSWERS = {
    "worker": [True, False, True, "kanban worker", "kanban workers", True, _CARD],
    "nested": [False, False, True, "kanban worker", "kanban workers", False, _CARD],
    "delegate_child": [False, False, False, "delegate child", "delegate children", False, _CARD],
    "cron_job": [False, False, True, "kanban worker", "kanban workers", False, _CARD],
    "chat": [False, True, False, "not an operator", None, False, ""],
}


@contextmanager
def _turn():
    token = ex.push_turn("s")
    try:
        yield
    finally:
        ex.pop(token)


# What is entered on top of the process: a child and a cron job are started by the worker.
_ON_TOP = {"delegate_child": dc.delegated_child_context, "cron_job": dc.non_dispatcher_owned_context, "chat": _turn}


@pytest.fixture
def boot(monkeypatch, tmp_path):
    """Start this process again as *who*, the way ``hermes_cli.main`` does it."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(ex, "_PROCESS", ex._UNKNOWN)
    monkeypatch.setattr(dc, "_MODES", {})
    monkeypatch.setattr(dc, "_OFF_HOMES", set())
    for key in (*dc.KANBAN_ENV_KEYS, dc.DELEGATED_CHILD_ENV_MARKER, "HERMES_CRON_SESSION", "HERMES_SESSION_PLATFORM",
                "HERMES_PLATFORM"):
        monkeypatch.delenv(key, raising=False)

    def start(who: str, mode: str):
        (Path(tmp_path) / "config.yaml").write_text(f"records: {{executions: '{mode}'}}\n", encoding="utf-8")
        if who != "chat":
            monkeypatch.setenv("HERMES_KANBAN_TASK", _CARD)
            monkeypatch.setenv(dc.KANBAN_OWNER_PID_ENV, str(os.getpid() + (who == "nested")))
        ex.enter_process_from_env()
        return _ON_TOP.get(who, nullcontext)()

    return start


@pytest.mark.parametrize("mode", ["off", "on"])
@pytest.mark.parametrize("who", _ANSWERS)
def test_each_reader_answers_as_it_did_when_it_read_the_variable(boot, monkeypatch, who, mode):
    with boot(who, mode):
        assert [read(monkeypatch) for read in _READERS] == _ANSWERS[who]


def test_the_schema_cache_key_tells_a_worker_a_delegate_child_and_a_chat_apart(boot):
    with boot("chat", "off"):
        chat = _schema_key()
    with boot("worker", "off"):
        worker = _schema_key()
        with dc.delegated_child_context():
            child = _schema_key()
        with dc.non_dispatcher_owned_context():
            job = _schema_key()
    assert len({chat, worker, child, job}) == 4


@pytest.mark.parametrize("read", [*_READERS, pytest.param(lambda _: _schema_key(), id="_schema_key")])
@pytest.mark.parametrize("who", ["worker", "chat"])
def test_no_reader_takes_the_card_from_the_process_environment(boot, monkeypatch, read, who):
    """The variable is turned round after the start: the answer stays that of the execution. ``on``, so that the
    ownership predicates two of the readers also ask do not read it either."""
    with boot(who, "on"):
        before = read(monkeypatch)
        if who == "chat":
            monkeypatch.setenv("HERMES_KANBAN_TASK", _CARD)
        else:
            monkeypatch.delenv("HERMES_KANBAN_TASK")
        assert read(monkeypatch) == before
