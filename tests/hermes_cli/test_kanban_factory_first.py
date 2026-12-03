"""Factory first (t_c341e866): a card whose only repo is a factory repo is refused at mint.

Ace 2026-12-03 (Discord 1577588095984083007): a new code task whose whole write scope is
ANG-Ventures/fleet-ops-scripts is a Linear FAC issue (skill factory-spec), not a kanban card.
Pinned here: refusal before insert (ledgered), the ``factory-fallback:`` escape, other repos and
two-repo bodies untouched, the config switch, and the worker follow-up / main-red exemptions.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb

FOS = "Repo: ANG-Ventures/fleet-ops-scripts\n\nAsk: fix the flaky relay gate test."


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _count(conn):
    return conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


def _rows(conn):
    p = kb.mint_cap_ledger_path(conn)
    if p is None or not p.exists():
        return []
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]


@pytest.mark.parametrize("by", ["apollo", "user", "noise-census"])
def test_refuses_factory_only_body_before_insert(kanban_home, by):
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError) as ei:
            kb.create_task(conn, title="relay gate flake", body=FOS, created_by=by)
        assert _count(conn) == 0
        assert [r["outcome"] for r in _rows(conn)] == ["factory_first_refused"]
    msg = str(ei.value)
    assert "Linear" in msg and "FAC" in msg and "factory-spec" in msg and "factory-fallback:" in msg
    assert "\n" not in msg


def test_fallback_line_accepted(kanban_home):
    body = FOS + "\nfactory-fallback: factory poller is down until the NAS is back"
    with kb.connect() as conn:
        assert kb.create_task(conn, title="relay gate flake", body=body, created_by="apollo")


def test_short_fallback_reason_still_refused(kanban_home):
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError):
            kb.create_task(conn, title="x", body=FOS + "\nfactory-fallback: urgent", created_by="apollo")


def test_other_repo_untouched(kanban_home):
    with kb.connect() as conn:
        assert kb.create_task(conn, title="x", body="Repo: ANG-Ventures/hermes-agent\n", created_by="apollo")
        assert kb.create_task(conn, title="no repo line", body="mentions fleet-ops-scripts in prose",
                              created_by="apollo")


@pytest.mark.parametrize("body", [
    "Repo: ANG-Ventures/fleet-ops-scripts, ANG-Ventures/hermes-home\n",
    "Repo: ANG-Ventures/fleet-ops-scripts\nRepo: ANG-Ventures/hermes-agent\n",
])
def test_two_repo_body_untouched(kanban_home, body):
    with kb.connect() as conn:
        assert kb.create_task(conn, title="x", body=body, created_by="apollo")


def test_switch_off(kanban_home):
    (kanban_home / "config.yaml").write_text("kanban:\n  factory_first:\n    enabled: false\n")
    with kb.connect() as conn:
        assert kb.create_task(conn, title="x", body=FOS, created_by="apollo")


def test_repo_list_is_config(kanban_home):
    (kanban_home / "config.yaml").write_text(
        "kanban:\n  factory_first:\n    enabled: true\n    repos: [ANG-Ventures/other-factory]\n")
    with kb.connect() as conn:
        assert kb.create_task(conn, title="x", body=FOS, created_by="apollo")
        with pytest.raises(kb.FactoryFirstError):
            kb.create_task(conn, title="y", body="Repo: ang-ventures/other-factory\n", created_by="apollo")


def test_worker_follow_up_and_main_red_exempt(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="p", body="Repo: ANG-Ventures/hermes-agent\n", created_by="apollo")
        assert kb.create_task(conn, title="follow-up", body=FOS, created_by="daedalus",
                              creator_task_id=parent)
        assert kb.create_task(conn, title="main-red: fleet-ops-scripts pytest", body=FOS, created_by="apollo")
        assert kb.create_task(conn, title="main-tip red: fos-ci", body=FOS, created_by="apollo")
