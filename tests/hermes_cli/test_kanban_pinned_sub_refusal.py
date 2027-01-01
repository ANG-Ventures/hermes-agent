"""Kanban refuses single-sub pin routes at set time (t_141135aa, Ace 2026-09-25).

Kanban routes are worker lanes and ride the pools (claude-bpr / claude-apr).
A card or lane pinned to ``claude-apx-N`` / ``claude-bpx-N`` — or to a
pre-rename alias of one (``claude-api-proxy`` is claude-apx-0, Ace's personal
Mac sub) — is refused by every writer, with the pool alternative named.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli.model_policy import pinned_sub_provider_error

pytestmark = pytest.mark.usefixtures("lane_names")


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


PINS = [
    "claude-api-proxy", "claude-proxy", "claude-subscription-proxy", "claude-bridge",
    "claude-api-proxy-f3", "claude-proxy-f12", "claude-bridge-f7",
    "claude-api-proxy-failover2", "claude-bridge-fallback4",
    "claude-apx-0", "claude-apx-15", "claude-bpx-3",
]
POOLS = ["claude-bpr", "claude-apr", "openai-codex", None, "claude-bridge-x"]
BARE = [("claude-apx", "claude-apr"), ("claude-bpx", "claude-bpr")]  # a pin name without its seat: no lane


@pytest.mark.parametrize("provider", PINS)
def test_predicate_refuses_every_pin_spelling_and_names_the_pool(provider):
    err = pinned_sub_provider_error("claude-opus-5-5", provider)
    assert err and provider in err
    assert ("claude-bpr" in err) or ("claude-apr" in err)
    # the same pin carried as a provider/ prefix on the model string
    assert pinned_sub_provider_error(f"{provider}/claude-opus-5-5", None)
    # case-insensitive
    assert pinned_sub_provider_error("claude-opus-5-5", provider.upper())


@pytest.mark.parametrize("provider", POOLS)
def test_predicate_allows_pools_and_other_vendors(provider):
    assert pinned_sub_provider_error("claude-opus-5-5", provider) is None


def test_bridge_lane_names_bpr_and_proxy_lane_names_apr():
    assert "claude-bpr" in pinned_sub_provider_error("m", "claude-bpx-2")
    assert "claude-apr" in pinned_sub_provider_error("m", "claude-api-proxy")


def test_create_task_refuses_pin(kanban_home):
    with kb.connect() as conn:
        with pytest.raises(ValueError, match="claude-apx-0"):
            kb.create_task(conn, title="x", assignee="daedalus-opus",
                           model_override="claude-opus-5-5", provider_override="claude-apx-0")
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def test_set_model_override_refuses_pin_and_keeps_existing_route(kanban_home):
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="x", assignee="argus",
                             model_override="claude-opus-5-5", provider_override="claude-bpr")
        with pytest.raises(ValueError, match="pre-rename alias"):
            kb.set_model_override(conn, tid, "claude-opus-5-5", "claude-api-proxy")
        with pytest.raises(ValueError, match="claude-apx-15"):
            kb.set_model_override(conn, tid, "claude-apx-15/claude-opus-5-5")
        task = kb.get_task(conn, tid)
        assert (task.model_override, task.provider_override) == ("claude-opus-5-5", "claude-bpr")
        events = conn.execute(
            "SELECT count(*) FROM task_events WHERE task_id=? AND kind='model_override_set'",
            (tid,)).fetchone()[0]
        assert events == 0


def test_set_task_model_refuses_prefixed_pin(kanban_home):
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="x", assignee="argus")
        with pytest.raises(ValueError, match="claude-bpx-3"):
            kb.set_task_model(conn, tid, "claude-bpx-3/claude-opus-5-5")


def test_lane_model_db_layer_refuses_pin(kanban_home):
    with kb.connect() as conn:
        with pytest.raises(ValueError, match="claude-apr"):
            kb.set_lane_model_override(conn, provider="claude-apx-0", model="claude-opus-5-5",
                                       expires_at=10**10, reason="r", assignee="daedalus-opus")
        assert kb.list_lane_model_overrides(conn, include_expired=True) == []


def test_lane_model_cli_refuses_pin_with_pool_hint(kanban_home, capsys):
    (kanban_home / "config.yaml").write_text(
        "providers:\n  claude-apx-0:\n    base_url: http://127.0.0.1:9999/v1\n    api_key: t\n",
        encoding="utf-8")
    out = kc.run_slash("--board default lane-model set claude-apx-0/claude-opus-5-5 --ttl 1h --reason cap")
    captured = capsys.readouterr()
    text = (out or "") + captured.out + captured.err
    assert "claude-apr" in text, text
    with kb.connect() as conn:
        assert kb.list_lane_model_overrides(conn, include_expired=True) == []


@pytest.mark.parametrize("bare, pool", BARE)
def test_every_writer_refuses_a_pin_name_without_its_seat(kanban_home, bare, pool):
    """No provider serves ``claude-apx``, so a worker on it could never start."""
    refused = pytest.raises(ValueError, match=f"'{bare}' names no lane.*pool provider {pool} ")
    with kb.connect() as conn:
        for route in ({"model_override": "claude-opus-5-5", "provider_override": bare},
                      {"model_override": f"{bare}/claude-opus-5-5"}):
            with refused:
                kb.create_task(conn, title="x", assignee="argus", **route)
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
        tid = kb.create_task(conn, title="x", assignee="argus",
                             model_override="claude-opus-5-5", provider_override=pool)
        with refused:
            kb.set_model_override(conn, tid, "claude-opus-5-5", bare)
        with refused:
            kb.set_task_model(conn, tid, f"{bare}/claude-opus-5-5")
        with refused:
            kb.set_lane_model_override(conn, provider=bare, model="claude-opus-5-5",
                                       expires_at=10**10, reason="r", assignee="argus")
        assert kb.get_task(conn, tid).provider_override == pool


@pytest.mark.parametrize("bare, pool", BARE)
def test_a_reason_does_not_admit_a_pin_name_without_its_seat(kanban_home, bare, pool):
    assert "names no lane" in pinned_sub_provider_error("claude-opus-5-5", bare, pin_sub_reason="why")
    with kb.connect() as conn, pytest.raises(ValueError, match="single-sub route"):
        kb.create_task(conn, title="x", assignee="argus", model_override="claude-opus-5-5",
                       provider_override=bare, pin_sub_reason="why")


@pytest.mark.parametrize("bare, pool", BARE)
def test_cli_names_the_pool_and_a_card_stored_on_a_bare_name_still_shows(kanban_home, capsys, bare, pool):
    def cli(line):
        out = kc.run_slash(f"--board default {line}")
        captured = capsys.readouterr()
        return (out or "") + captured.out + captured.err

    assert pool in cli(f"create x --assignee argus --model claude-opus-5-5 --provider {bare}")
    with kb.connect() as conn:
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
        tid = kb.create_task(conn, title="old card", assignee="argus")
        conn.execute("UPDATE tasks SET status='done', model_override='claude-opus-5-5', provider_override=? "
                     "WHERE id=?", (bare, tid))
        conn.commit()
        assert kb.get_task(conn, tid).provider_override == bare
    assert pool in cli(f"set-model {tid} --model claude-opus-5-5 --provider {bare}")
    assert pool in cli(f"lane-model set {bare}/claude-opus-5-5 --ttl 1h --reason cap")
    for status in ("done", "archived"):
        with kb.connect() as conn:
            conn.execute("UPDATE tasks SET status=? WHERE id=?", (status, tid))
            conn.commit()
        shown = cli(f"show {tid}")
        assert "old card" in shown and bare in shown, shown
        assert tid in cli(f"list --status {status}" + (" --archived" if status == "archived" else ""))


@pytest.mark.parametrize("bare, pool", BARE)
def test_a_refused_model_edit_changes_nothing_else_on_the_card(kanban_home, capsys, bare, pool):
    """``edit --worker-ok --model <refused>`` must not release an operator-only card on its old route."""
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="x", assignee="argus",
                             model_override="claude-opus-5-5", provider_override=pool)
        assert kb.set_no_worker(conn, tid, True, operator="apollo")
        before = kb.get_task(conn, tid)
        events = conn.execute("SELECT count(*) FROM task_events").fetchone()[0]
    out = kc.run_slash(f"--board default edit {tid} --worker-ok --priority 7 --title y --model {bare}/claude-opus-5-5")
    captured = capsys.readouterr()
    assert f"pool provider {pool} " in (out or "") + captured.out + captured.err
    with kb.connect() as conn:
        assert kb.get_task(conn, tid) == before
        assert conn.execute("SELECT count(*) FROM task_events").fetchone()[0] == events


def test_a_home_that_defines_the_bare_name_keeps_it(kanban_home):
    (kanban_home / "config.yaml").write_text(
        "providers:\n  claude-apx: {base_url: 'http://127.0.0.1:9/v1', api_key: t}\n", encoding="utf-8")
    assert pinned_sub_provider_error("claude-opus-5-5", "claude-apx") is None


def test_pool_route_still_writes(kanban_home):
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="x", assignee="argus")
        assert kb.set_model_override(conn, tid, "claude-opus-5-5", "claude-bpr")
        kb.set_lane_model_override(conn, provider="claude-bpr", model="claude-opus-5-5",
                                   expires_at=10**10, reason="r", assignee="argus")
        assert kb.get_lane_model_override(conn, assignee="argus").provider == "claude-bpr"
