"""``--home operator`` typed by an operator agent on another host lands in a live session (t_b86b213c).

Agora creates cards over ssh, with no session on the board's host. ``operator:apollo`` has no chat, so
her finished cards sat in review with nobody woken (t_82faa3db, t_f6417f62).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_notify as kbn

ROOT = Path(__file__).resolve().parents[2]
_IDENTITY = ("HERMES_SESSION_", "HERMES_KANBAN_", "HERMES_PROFILE", "HERMES_CRON_")


def _actor(aid, label, kind="operator_agent", aliases=()):
    return {"id": aid, "kind": kind, "operator": kind == "operator_agent", "spawnable": False,
            "aliases": list(aliases), "assignee_label": label}


@pytest.fixture
def board(tmp_path, monkeypatch, request):
    """A board whose operator chat was moved off its configured session by ``/resume`` (no parent link).

    Parametrized indirectly with a profile name, that profile owns the chat and the default gateway serves it."""
    from gateway.config import GatewayConfig, Platform
    from gateway.session import SessionSource, SessionStore

    home = Path(os.environ["HERMES_HOME"])
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for name in [k for k in os.environ if k.startswith(_IDENTITY)]:
        monkeypatch.delenv(name)
    kb.init_db()
    served = getattr(request, "param", None)
    if served:
        for name in (served, "peer"):  # "peer" is the cards' assignee
            (home / "profiles" / name).mkdir(parents=True)
            (home / "profiles" / name / "config.yaml").write_text("{}\n")
    store = SessionStore(home / "sessions", GatewayConfig(sessions_dir=home / "sessions",
                                                          multiplex_profiles=bool(served)))
    resumed, named = (store.get_or_create_session(SessionSource(
        platform=Platform.DISCORD, chat_id=chat, chat_type="group", user_id="u1", scope_id="g1", profile=served))
        for chat in ("chat-before", "chat-op"))
    store.switch_session(named.session_key, resumed.session_id)
    (home / "config").mkdir(exist_ok=True)
    (home / "config" / "actors.json").write_text(json.dumps({
        "schema": 1, "external_prefixes": [], "actors": [
            _actor("apollo", "human:apollo", aliases=("human:apollo", "default", "user")),
            _actor("agora", None),
            _actor("some-cron", None, kind="automation")]}))
    (home / "config" / "pipeline-owner.json").write_text(json.dumps({"session": named.session_id}))
    return home, resumed.session_id


def _create(home, *args, **extra_env):
    env = {k: v for k, v in os.environ.items() if not k.startswith(_IDENTITY)} | extra_env
    proc = subprocess.run(
        [sys.executable, "-m", "hermes_cli.main", "kanban", "create", "card", "--board", "default",
         "--assignee", "peer", "--json", "--home", home, *args],
        cwd=ROOT, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


@pytest.mark.parametrize("profile", ["", "profiles/peer"])
def test_remote_operator_agent_card_is_homed_and_wakes_the_live_session(board, profile):
    """The caller's profile does not matter: the session and its route are the owning profile's."""
    home, live_sid = board
    caller = home / profile
    caller.mkdir(parents=True, exist_ok=True)
    card = _create("operator", "--created-by", "agora", HERMES_HOME=str(caller))
    assert card["home"] == live_sid
    with kb.connect_closing() as conn:
        assert [(s["chat_id"], s["delivery_mode"], s["notifier_profile"])
                for s in kbn.list_notify_subs(conn, card["id"])] == [("chat-op", "notify+wake", "default")]


@pytest.mark.parametrize("board", ["ops"], indirect=True)
def test_a_chat_of_a_profile_the_default_gateway_serves_is_followed(board):
    """The rows are in the served profile's state.db, the route in the default gateway's."""
    home, live_sid = board
    assert kb.session_owner_profile(live_sid) == "ops"
    card = _create("operator", "--created-by", "agora")
    assert card["home"] == live_sid
    with kb.connect_closing() as conn:
        assert [(s["chat_id"], s["notifier_profile"]) for s in kbn.list_notify_subs(conn, card["id"])] == [
            ("chat-op", "ops")]


def test_a_sandbox_board_under_a_profile_finds_its_own_session(board, monkeypatch):
    """Its home is no profile of the root it is nested in, so no profile owns the session."""
    from hermes_cli import kanban_verb_input, profiles

    home, live_sid = board
    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: home / "outer")
    assert kanban_verb_input._operator_session_for("agora") == live_sid


@pytest.mark.parametrize("creator", [["--created-by", "some-cron"], ["--created-by", "apollo"], []])
def test_other_creators_keep_the_operator_pseudo_home(board, creator):
    assert _create("operator", *creator)["home"] == kb.OPERATOR_HOME_SESSION


def test_an_explicit_pseudo_home_is_kept(board):
    assert _create("operator:apollo", "--created-by", "agora")["home"] == kb.OPERATOR_HOME_SESSION


def test_no_live_operator_session_still_mints_on_the_pseudo_home(board):
    (board[0] / "config" / "pipeline-owner.json").write_text(json.dumps({"session": "20260101_000000_gone"}))
    assert _create("operator", "--created-by", "agora")["home"] == kb.OPERATOR_HOME_SESSION


def test_a_live_session_with_no_chat_is_not_a_home(board):
    """A CLI session has nobody to wake, so the card keeps the home any operator may act on."""
    with open_persistence(profile_scope()) as store:
        store.sessions.create(NewSession(session_id="20260101_000000_cli", source="cli"))
    (board[0] / "config" / "pipeline-owner.json").write_text(json.dumps({"session": "20260101_000000_cli"}))
    assert _create("operator", "--created-by", "agora")["home"] == kb.OPERATOR_HOME_SESSION
