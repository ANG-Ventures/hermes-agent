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

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_notify as kbn

ROOT = Path(__file__).resolve().parents[2]
OLD_SID = "20261201_100000_old"
LIVE_SID = "20261208_100000_live"
KEY = "agent:main:discord:group:chat-op:u1"
_IDENTITY = ("HERMES_SESSION_", "HERMES_KANBAN_", "HERMES_PROFILE", "HERMES_CRON_")


def _actor(aid, label, kind="operator_agent", aliases=()):
    return {"id": aid, "kind": kind, "operator": kind == "operator_agent", "spawnable": False,
            "aliases": list(aliases), "assignee_label": label}


@pytest.fixture
def board(tmp_path, monkeypatch):
    """A board whose operator chat rotated from OLD_SID (ended) to LIVE_SID."""
    from hermes_state import SessionDB

    home = Path(os.environ["HERMES_HOME"])
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for name in [k for k in os.environ if k.startswith(_IDENTITY)]:
        monkeypatch.delenv(name)
    kb.init_db()
    origin = json.dumps({"platform": "discord", "chat_id": "chat-op", "chat_type": "group",
                         "user_id": "u1", "scope_id": "g1"})
    db = SessionDB()
    try:
        db.create_session(session_id=OLD_SID, source="discord", session_key=KEY, origin_json=origin)
        db.end_session(OLD_SID, "session_switch")
        db.create_session(session_id=LIVE_SID, source="discord", session_key=KEY, origin_json=origin,
                          parent_session_id=OLD_SID)
    finally:
        db.close()
    (home / "config").mkdir(exist_ok=True)
    (home / "config" / "actors.json").write_text(json.dumps({
        "schema": 1, "external_prefixes": [], "actors": [
            _actor("apollo", "human:apollo", aliases=("human:apollo", "default", "user")),
            _actor("agora", None),
            _actor("some-cron", None, kind="automation")]}))
    (home / "config" / "pipeline-owner.json").write_text(json.dumps({"session": OLD_SID}))
    return home


def _create(*args):
    env = {k: v for k, v in os.environ.items() if not k.startswith(_IDENTITY)}
    proc = subprocess.run(
        [sys.executable, "-m", "hermes_cli.main", "kanban", "create", "card", "--board", "default",
         "--assignee", "peer", "--json", *args],
        cwd=ROOT, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


def test_remote_operator_agent_card_is_homed_and_wakes_the_live_session(board):
    card = _create("--created-by", "agora", "--home", "operator")
    assert card["home"] == LIVE_SID
    with kb.connect_closing() as conn:
        assert [(s["chat_id"], s["delivery_mode"]) for s in kbn.list_notify_subs(conn, card["id"])] == [
            ("chat-op", "notify+wake")]


@pytest.mark.parametrize("creator", [["--created-by", "some-cron"], ["--created-by", "apollo"], []])
def test_other_creators_keep_the_operator_pseudo_home(board, creator):
    assert _create(*creator, "--home", "operator")["home"] == kb.OPERATOR_HOME_SESSION


def test_no_live_operator_session_still_mints_on_the_pseudo_home(board):
    (board / "config" / "pipeline-owner.json").write_text(json.dumps({"session": "20260101_000000_gone"}))
    assert _create("--created-by", "agora", "--home", "operator")["home"] == kb.OPERATOR_HOME_SESSION
