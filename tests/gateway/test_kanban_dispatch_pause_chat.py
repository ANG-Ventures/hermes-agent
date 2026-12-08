"""Chat may not set or lift the kanban dispatch pause (Apollo ruling, t_af2197c9).

``/kanban dispatch-pause`` and ``/kanban dispatch-resume`` from a chat surface run only for a sender on the scope's
``allow_admin_from`` list. With no list configured (slash gating off) they refuse: fail closed.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from hermes_cli import kanban_dispatch_pause as kdp


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(root))
    for var in ("HERMES_KANBAN_TASK", "HERMES_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    return root


def _runner(platform_extra):
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner._session_key_for_source = lambda source: "agent:main:telegram:dm:c1"
    runner.session_store = SimpleNamespace(entry_for=lambda key: SimpleNamespace(session_id="s-chat"))
    platforms = {} if platform_extra is None else {Platform.TELEGRAM: SimpleNamespace(extra=platform_extra)}
    runner.config = SimpleNamespace(platforms=platforms, multiplex_profiles=False)
    return runner


def _send(runner, text, user_id="42", chat_type="dm"):
    from gateway.run import GatewayRunner

    source = SimpleNamespace(platform=Platform.TELEGRAM, chat_type=chat_type, user_id=user_id)
    event = SimpleNamespace(text=text, source=source, message_id="1", reply_to_message_id=None)
    return asyncio.run(GatewayRunner._handle_kanban_command(runner, event))


@pytest.mark.parametrize("extra", [None, {}, {"allow_admin_from": ["7"]}],
                         ids=["no-platform-config", "allow_admin_from-unset", "sender-not-listed"])
def test_chat_resume_is_refused_and_the_marker_stays(home, extra):
    kdp.engage("containment", "apollo", now=100.0)
    for text in ("/kanban dispatch-resume", "/kanban --board default dispatch-resume"):
        out = _send(_runner(extra), text)
        assert "refused" in out and "allow_admin_from" in out, out
        assert kdp.is_paused() is True
        assert kdp.get_state()["by"] == "apollo"


def test_chat_pause_is_refused_when_allow_admin_from_is_unset(home):
    out = _send(_runner({}), "/kanban --board default dispatch-pause --reason chat --by chat")
    assert "refused" in out, out
    assert kdp.is_paused() is False


def test_listed_admin_can_pause_and_resume_from_chat(home):
    runner = _runner({"allow_admin_from": ["42"]})
    out = _send(runner, "/kanban dispatch-pause --reason drill --by admin")
    assert "refused" not in out and kdp.get_state()["by"] == "admin", out
    out = _send(runner, "/kanban dispatch-resume")
    assert "resumed" in out and kdp.is_paused() is False, out


def test_cli_slash_without_chat_flag_still_runs(home):
    """The interactive CLI's ``/kanban`` passes no chat_admin: a shell, so the verb runs."""
    from hermes_cli.kanban import run_slash

    kdp.engage("containment", "apollo")
    assert "resumed" in run_slash("dispatch-resume")
    assert kdp.is_paused() is False


# ---- t_81d42ebf: Prism 83744ab30d35 and the policy-failure mutation survivor ----

@pytest.mark.parametrize("chat_type,key", [("group", "group_allow_admin_from"), ("dm", "allow_admin_from")])
def test_refusal_names_the_admin_list_for_the_senders_scope(home, chat_type, key):
    kdp.engage("containment", "apollo", now=100.0)
    out = _send(_runner({}), "/kanban dispatch-resume", chat_type=chat_type)
    assert "refused" in out and f"this platform's {key}" in out, out
    assert kdp.is_paused() is True


def test_policy_resolution_failure_refuses_even_a_listed_admin(home, monkeypatch):
    """The `except` around the policy read must leave the sender non-admin (fail closed)."""
    import gateway.slash_access as slash_access

    def _boom(*_a, **_k):
        raise RuntimeError("policy unreadable")

    monkeypatch.setattr(slash_access, "policy_for_runner_source", _boom)
    kdp.engage("containment", "apollo", now=100.0)
    out = _send(_runner({"allow_admin_from": ["42"]}), "/kanban dispatch-resume")
    assert "refused" in out, out
    assert kdp.is_paused() is True and kdp.get_state()["by"] == "apollo"
