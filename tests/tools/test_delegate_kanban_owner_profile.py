"""A background unit on the kanban runtime runs as the profile whose home owns it (t_57f23232).

A gateway launched as a named profile stamps no profile on its own chats, so HERMES_SESSION_PROFILE is
empty there. The unit's card was then assigned to ``default`` and its worker ran on default's logins.
Real delegate_task, registry and kanban DB; only the child build and the worker process are doubles.
"""
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.subagents import background as ad
from agent.subagents import spawn as dt
from gateway.session_context import get_session_env, restore_session_vars, set_session_vars
from tests.tools.test_delegate_apiserver_background import _fake_parent, _patch_delegate
from tools import async_delegation_kanban as akb
from tools import async_delegation_store as store


@pytest.fixture
def launch(tmp_path, monkeypatch):
    """``launch(profile_dir, session_profile)``: one background delegate_task; returns (record, card)."""
    from agent.subagents import config as cfgmod
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd

    root = tmp_path / ".hermes"
    procs = []
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(var, raising=False)

    def worker(task, workspace, *, on_popen=None, **kw):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
        procs.append(proc)
        if on_popen is not None:
            on_popen(proc)
        return proc.pid

    def run(profile_dir, session_profile=""):
        home = root / profile_dir
        home.mkdir(parents=True)
        (home / "config.yaml").write_text("model:\n  default: m\n")
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(home))
        kb._INITIALIZED_PATHS.clear()
        ad._reset_for_tests()
        _patch_delegate(monkeypatch)
        monkeypatch.setattr(cfgmod, "_get_background_runtime", lambda: "kanban")
        monkeypatch.setattr(akb, "_terminal_backend", lambda: "local")
        monkeypatch.setattr(akb, "dispatcher_serves_here", lambda: True)
        monkeypatch.setattr(dt, "_resolve_workspace_hint", lambda _p: str(tmp_path))
        monkeypatch.setattr(kbd, "_default_spawn", worker)
        monkeypatch.setattr("gateway.status.get_current_boot_id", lambda: "100:1.0")
        parent = _fake_parent()  # the route recorded for the runner must be plain data
        parent.model, parent.provider, parent.requested_provider = "m", "openrouter", "openrouter"
        parent.base_url, parent.api_mode = "https://parent.invalid/v1", "chat_completions"
        tokens = set_session_vars(platform="discord", chat_id="1", session_key="agent:main:discord:dm:1",
                                  session_id="sess", profile=session_profile, async_delivery=True)
        try:
            out = json.loads(dt.delegate_task(goal="write the report", background=True, parent_agent=parent))
        finally:
            restore_session_vars(tokens)
        assert out["status"] == "dispatched", out
        did = out["delegation_id"]
        assert ad.kanban_launch_runtime(did, timeout=30) == ad.KANBAN_SPAWNED_RUNTIME
        with store.locked_registry(home, write=False) as reg:
            record = json.loads(json.dumps(reg["records"][did]))
        with kb.connect_closing(board="delegations") as conn:
            card = kb.get_task(conn, record["kanban"]["task_id"])
        assert akb.parse_card_body(card.body)["profile_home"] == str(home)
        return record, card

    yield run
    for proc in procs:
        proc.kill()
        proc.wait(timeout=10)
    ad._reset_for_tests()


def test_named_profile_gateway_unit_is_assigned_to_that_profile(launch):
    record, card = launch("profiles/clanker")
    assert (card.assignee, card.created_by) == ("clanker", "clanker")
    # Delivery compares this against the chat's own (empty = "default") profile: it must not move.
    assert record["profile"] == record["route"]["profile"] == "default"


def test_root_gateway_unit_stays_on_default(launch):
    _record, card = launch("")
    assert card.assignee == "default"


def test_multiplexed_profile_unit_is_assigned_to_the_served_profile(launch):
    record, card = launch("profiles/coder", "coder")
    assert card.assignee == record["profile"] == "coder"


def test_a_home_no_profile_owns_makes_no_card(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb

    monkeypatch.setattr(kb, "create_task", lambda *a, **k: pytest.fail("a card was created"))
    monkeypatch.setattr(akb, "_execution_route", lambda *a: (None, None))
    out = akb.launch_unit(delegation_id="d", attempt_id="a", profile_home=tmp_path / "elsewhere", profile=None,
                          goal="g", cwd=str(tmp_path), session_id=None)
    assert out["ok"] is False and out["fenced"] is True and "no profile owns" in out["error"]


@pytest.mark.parametrize("recorded, bound", [("default", ""), ("coder", "coder")])
def test_rebuilt_unit_binds_the_session_profile_its_chat_had(monkeypatch, recorded, bound):
    """An unnamed session is recorded as "default"; bound as a name it would label a clanker unit's
    kanban writes and container with the default profile."""
    seen = []
    monkeypatch.setattr(dt, "delegate_task", lambda **k: seen.append(
        get_session_env("HERMES_SESSION_PROFILE", "unset")) or "{}")
    dt.build_recovered_delegation_runner(
        {"profile": recorded, "route": {"platform": "discord", "profile": recorded},
         "source": {"tasks": [{"goal": "g"}]}, "execution": {}}, None, SimpleNamespace())()
    assert seen == [bound]
