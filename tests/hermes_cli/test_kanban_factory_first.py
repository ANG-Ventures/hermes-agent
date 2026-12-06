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


@pytest.mark.parametrize("body", [
    "Repo: ANG-Ventures/fleet-ops-scripts (~/Projects/fleet-ops-scripts)\n",
    "Repo: ANG-Ventures/fleet-ops-scripts at /home/ace/src/fleet-ops-scripts\n",
    "Repo: https://github.com/ANG-Ventures/fleet-ops-scripts/tree/main\n",
])
def test_checkout_path_on_repo_line_is_not_a_second_repo(kanban_home, body):
    """Prism 5e91bc1f002f: a local path after the repo is not counted as another repo."""
    assert kb.body_repos(body) == {"ang-ventures/fleet-ops-scripts"}
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError):
            kb.create_task(conn, title="x", body=body, created_by="apollo")


@pytest.mark.parametrize("body", [
    # 1. a bare second repo name on the Repo line
    "Repo: ANG-Ventures/fleet-ops-scripts and hermes-home\n",
    # 2. a second repo given as a home path
    "Repo: ANG-Ventures/fleet-ops-scripts, ~/.hermes (hermes-home)\n",
    # 3. the real heading is ``Repository:``; the quoted ``> Repo:`` line is not the card's Repo line
    "Repository: ANG-Ventures/hermes-home\n\n> Repo: ANG-Ventures/fleet-ops-scripts\n",
], ids=["bare-second-name", "second-repo-home-path", "repository-heading-quoted-repo"])
def test_repo_line_not_provably_factory_only_is_admitted(kanban_home, body):
    """t_bc3a9caf: when in doubt, admit. Anything on the Repo line that does not resolve to the factory repo."""
    assert not kb.body_repos(body) <= {"ang-ventures/fleet-ops-scripts"}
    with kb.connect() as conn:
        assert kb.create_task(conn, title="x", body=body, created_by="apollo")


@pytest.mark.parametrize("body", [
    "Repo: ssh://git@github.com/ANG-Ventures/fleet-ops-scripts.git\n",
    "Repo: git@github.com:ANG-Ventures/fleet-ops-scripts.git\n",
], ids=["ssh-url", "scp-url"])
def test_ssh_github_url_resolves_to_owner_name(kanban_home, body):
    """t_bc3a9caf / Prism P2 5e91bc1f002f: an ssh:// GitHub URL is the repo, not ``github.com/<owner>``."""
    assert kb.body_repos(body) == {"ang-ventures/fleet-ops-scripts"}
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError):
            kb.create_task(conn, title="x", body=body, created_by="apollo")


@pytest.mark.parametrize("cfg", [
    "kanban:\n  factory_first:\n    enabled: true\n",
    "kanban:\n  factory_first: true\n",
])
def test_switch_back_on_without_repos_uses_default_repos(kanban_home, cfg):
    """Prism 9e3827c2bb3b: re-enabling with no repos key keeps the default list, not an empty one."""
    (kanban_home / "config.yaml").write_text(cfg)
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError):
            kb.create_task(conn, title="x", body=FOS, created_by="apollo")


def test_crlf_does_not_pad_short_fallback(kanban_home):
    """Prism 3e929f4b20fa: a trailing CR is not counted toward the 10-char minimum."""
    body = (FOS + "\nfactory-fallback: urgent   \r\n").replace("\n", "\r\n")
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError):
            kb.create_task(conn, title="x", body=body, created_by="apollo")
