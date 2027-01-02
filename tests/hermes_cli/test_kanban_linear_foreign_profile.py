"""G1 (t_01ab9a51): whether a board file is a Linear board is decided by the FILE in every process.

A process whose own config.yaml names no linear board (every non-root profile: profile configs are separate files)
must still obey an enrolled board file. Measured on main 2eaa6819 (sandbox team KAN): comment and edit stayed
pending, but ``claim`` succeeded on the pending card. Here the same sequence ends with the claim refused as
``linear_needs_repair``; the owner's ``linear-sync`` then confirms and the claim succeeds.
"""
from __future__ import annotations

import json
import sys

import pytest
import yaml

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_backend_switch import _created, _home, cli, fake  # noqa: F401
from tests.hermes_cli.test_kanban_linear_transport import FakeLinear as GqlFake, _cli_board
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli as gcli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")


def _drop_linear_config(home) -> str:
    """This process's config now names no linear board; returns the owner's config to put back."""
    cfg = (home / "config.yaml").read_text(encoding="utf-8")
    (home / "config.yaml").write_text(yaml.safe_dump({"model": {"default": "x"}}), encoding="utf-8")
    assert not kb.linear_backend_configured()
    return cfg


def _states(*tids: str) -> list:
    with kb.connect_closing() as conn:
        return [lo.card_state(conn, t) for t in tids]


def test_config_less_process_cannot_claim_a_pending_card(tmp_path, monkeypatch, all_assignees_spawnable):
    """Apollo's measured sequence (foreign_profile.py, 2026-12-17) against W1's recorded GraphQL fake."""
    fake = GqlFake()
    _inject(monkeypatch, fake)
    _cli_board(tmp_path, monkeypatch).close()
    assert gcli("linear-sync")["exit"] == 0                            # enrols the board file
    a = json.loads(gcli("create", "alpha bravo card", "--assignee", "lane-a", "--json")["stdout"])["id"]
    b = json.loads(gcli("create", "charlie delta card", "--assignee", "lane-a", "--parent", a, "--json")["stdout"])["id"]
    assert _states(a, b) == [lo.CONFIRMED, lo.CONFIRMED]
    owner_cfg = _drop_linear_config(kb.kanban_home())
    monkeypatch.setattr(lt, "_MEMO", {})                               # a new process
    n = len(fake.http)

    comment = gcli("comment", b, "synthetic comment one", "--author", "lane-a")
    edit = gcli("edit", a, "--title", "alpha bravo card two")
    assert comment["exit"] == 0 and edit["exit"] == 0, (comment, edit)
    assert _states(a, b) == [lo.PENDING, lo.PENDING]                  # written locally, left for the owner's sync
    claim = gcli("claim", a)
    assert claim["exit"] == 1 and lo.REFUSE_REPAIR in claim["stderr"], claim
    # Hard delete: the permanent refusal, not linear_needs_repair. With the config repaired the delete is refused just the
    # same, so "needs repair" would send the caller after a fix that changes nothing; archive is what works from here.
    rm = gcli("archive", "--rm", a)
    assert rm["exit"] != 0 and f"refused: {a} is on a board enrolled in Linear, where cards are never hard-deleted; " \
        "archive it instead" in rm["stderr"] and lo.REFUSE_REPAIR not in rm["stdout"] + rm["stderr"], rm
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, a).status == "ready"
    assert fake.http[n:] == []                                         # the config-less process made no request

    (kb.kanban_home() / "config.yaml").write_text(owner_cfg, encoding="utf-8")   # the owner's linear-sync confirms
    monkeypatch.setattr(lt, "_MEMO", {})
    sync = gcli("linear-sync")
    assert sync["exit"] == 0, sync
    assert _states(a, b) == [lo.CONFIRMED, lo.CONFIRMED]
    remote = json.dumps([fake.issues, fake.comments], default=str)
    assert "alpha bravo card two" in remote and "synthetic comment one" in remote
    assert gcli("claim", a)["exit"] == 0


def test_config_less_dispatcher_does_not_claim_on_an_enrolled_file(tmp_path, monkeypatch, fake,
                                                                    all_assignees_spawnable):
    home = _home(tmp_path, monkeypatch, "foreign-dispatch", linear=True)
    _drop_linear_config(home)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="pending", assignee="lane-a")
        assert lo.card_state(conn, tid) == lo.PENDING
        spawned = []
        kb.dispatch_once(conn, spawn_fn=lambda task, ws, board=None: spawned.append(task.id) or None,
                         board="default")
        assert spawned == [] and kb.get_task(conn, tid).status == "ready"
    assert fake.sends == []


def test_config_less_spawn_now_is_held_by_the_same_door(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    from tools import async_delegation_kanban as akb

    home = _home(tmp_path, monkeypatch, "foreign-spawnnow", linear=True, board="delegations")
    _drop_linear_config(home)
    monkeypatch.setattr(akb._store, "set_kanban_block", lambda *a, **k: True)
    spawned = []
    out = akb.launch_unit(delegation_id="d-synthetic", attempt_id="a-synthetic", profile_home=tmp_path / "ph",
                          profile="lane-a", goal="synthetic goal", cwd=str(tmp_path), session_id=None,
                          spawn_fn=lambda *a, **k: spawned.append(a) or None)
    assert out["ok"] is False and out["paused"] == lo.REFUSE_REPAIR and spawned == [], out
    assert out["error"].startswith("SpawnNowLinearHeld"), out


def test_never_enrolled_board_config_less_claims_as_main(tmp_path, monkeypatch, all_assignees_spawnable):
    """Cost bound: one sqlite_master lookup more than the bare claim, no request, no import of kanban_linear_out."""
    _home(tmp_path, monkeypatch, "plain", linear=False)
    assert not kb.linear_backend_configured()
    monkeypatch.delitem(sys.modules, "hermes_cli.kanban_linear_out")
    monkeypatch.delitem(sys.modules, "hermes_cli.kanban_linear_transport", raising=False)

    def traced(fn):
        with kb.connect_closing() as conn:
            tid = kb.create_task(conn, title="plain", assignee="lane-a")
            seen: list[str] = []
            conn.set_trace_callback(seen.append)
            task = fn(conn, tid)
            conn.set_trace_callback(None)
            return task, seen

    bare, bare_sql = traced(lambda conn, tid: kb.claim_task(conn, tid))
    gated, gated_sql = traced(lambda conn, tid: kb.gated_claim(conn, tid, kb.claim_task))
    assert bare is not None and gated is not None and gated.status == bare.status == "running"
    extra = [s for s in gated_sql if "sqlite_master" in s]
    assert len(extra) == sum("sqlite_master" in s for s in bare_sql) + 1 and len(gated_sql) == len(bare_sql) + 1, (len(bare_sql), len(gated_sql), extra)
    assert "hermes_cli.kanban_linear_out" not in sys.modules
    assert "hermes_cli.kanban_linear_transport" not in sys.modules
    assert cli("claim", _created(cli("create", "via cli", "--assignee", "lane-a")))["exit"] == 0
    assert "hermes_cli.kanban_linear_out" not in sys.modules
