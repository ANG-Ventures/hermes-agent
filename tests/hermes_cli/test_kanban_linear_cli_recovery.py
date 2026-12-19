"""Runtime recovery through the actual kanban parser and the recorded GraphQL transport."""
from __future__ import annotations

import argparse
import contextlib
import json

import pytest

from hermes_cli import kanban as kc, kanban_db as kb
from hermes_cli import kanban_linear_recovery as recovery
from tests.hermes_cli.test_kanban_linear_transport import FakeLinear, _cli_board
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli
from tools import kanban_tools


class RecoveryLinear(FakeLinear):
    def _RecoveryIssues(self, variables):
        result, err = self._Issues({**variables, "since": ""})
        for node in result["issues"]["nodes"]:
            node["attachments"]["pageInfo"] = {"hasNextPage": False, "endCursor": None}
        return result, err


def test_config_only_rebuild_shows_confirmed_migrated_records(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    source = _cli_board(tmp_path, monkeypatch)
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + '        real_text: {approved_ref: "12345678901234567"}\n')
    title, body = "alpha card", "synthetic fixture note  \r\nalpha card"
    parent = kb.create_task(source, title="parent card")
    card = kb.create_task(source, title=title, body=body)
    removed = kb.create_task(source, title="removed parent")
    kb.link_tasks(source, parent, card, kind="derived-from")
    kb.link_tasks(source, removed, card, kind="blocks")
    a = kb.add_comment(source, card, "synthetic", "alpha comment")
    b = kb.add_comment(source, card, "synthetic", "alpha comment")
    source.close()
    sent = cli("linear-sync")
    assert sent["exit"] == 0, sent
    with contextlib.closing(kb.connect()) as source:
        assert kb.unlink_tasks(source, removed, card)
    sent = cli("linear-sync")
    assert sent["exit"] == 0, sent

    with contextlib.closing(kb.connect()) as source:
        claimed = kb.claim_task(source, card, claimer="original")
        assert claimed is not None
    assert cli("linear-sync")["exit"] == 0
    original_db = kb.kanban_db_path()
    original_bytes = original_db.read_bytes()
    original_rebuild = cli("linear-sync", "--rebuild")
    assert original_rebuild["exit"] == 0, original_rebuild
    assert original_db.read_bytes() == original_bytes
    with contextlib.closing(kb.connect()) as source:
        assert kb.heartbeat_claim(source, card, claimer="original")
        assert kb.claim_task(source, card, claimer="duplicate") is None
        assert kb.latest_run(source, card).id == claimed.current_run_id
    source_after_heartbeat = original_db.read_bytes()

    config = (kb.kanban_home() / "config.yaml").read_bytes()
    fresh = tmp_path / "recovery-home"
    fresh.mkdir()
    (fresh / "config.yaml").write_bytes(config)
    monkeypatch.setenv("HERMES_HOME", str(fresh))
    fake.comment_page = 1
    n = len(fake.http)
    step = cli("linear-sync", "--rebuild")
    assert step["exit"] == 0, step
    assert set(fake.http[n:]) == {"RecoveryIssues", "Comments"}
    show = cli("show", card, "--json")
    assert show["exit"] == 0, (step, show)
    got = json.loads(show["stdout"])
    assert got["task"] == {"id": card, "title": title, "body": body, "status": "blocked", "assignee": None}
    assert got["parent_links"] == [{"id": parent, "kind": "derived-from"}]
    assert [(c["id"], c["body"]) for c in got["comments"]] == [(a, "alpha comment"), (b, "alpha comment")]
    assert json.loads(kanban_tools._handle_show({"board": "default", "task_id": card})) == got
    assert "completeness=unknown" in step["stdout"]
    assert not kb.kanban_db_path().exists()
    assert got["recovery"]["removed_parents"] == [removed]
    assert got["recovery"]["removed_link_kind"] == "unavailable"
    assert {c["remote_id"] for c in got["comments"]} == set(fake.comments)
    again = cli("linear-sync", "--rebuild")
    assert again == step
    assert json.loads(cli("show", card, "--json")["stdout"]) == got
    assert cli("claim", card)["exit"] == 1
    assert json.loads(cli("list", "--json")["stdout"]) == []  # execution queue, not staged records
    assert json.loads(cli("show", card, "--json")["stdout"]) == got  # still readable once an empty DB exists
    assert original_db.read_bytes() == source_after_heartbeat
    cfg = fresh / "config.yaml"
    cfg.write_text(cfg.read_text().replace("default:", "named:"))
    parser = kc.build_parser(argparse.ArgumentParser().add_subparsers(dest="_top"))
    assert kc.kanban_command(parser.parse_args(["linear-sync", "--board", "named", "--rebuild"])) == 0
    assert not kb.board_exists("named")  # still just a stage, not an operational board
    assert kc.kanban_command(parser.parse_args(["show", card, "--json"])) == 0
    assert json.loads(kanban_tools._handle_show({"task_id": card})) == got
    assert json.loads(kanban_tools._handle_show({"board": "named", "task_id": card})) == got


@pytest.mark.parametrize("fault", ["empty", "missing_comment", "missing_attachment", "duplicate", "cursor", "foreign"])
def test_bad_inventory_refuses_without_replacing_the_stage(tmp_path, monkeypatch, fault):
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as source:
        tid = kb.create_task(source, title="alpha card")
        kb.add_comment(source, tid, "synthetic", "alpha comment")
    assert cli("linear-sync")["exit"] == 0
    step = cli("linear-sync", "--rebuild")
    assert step["exit"] == 0, step
    stage_path, _, _ = recovery.location("default")
    before = stage_path.read_bytes()
    if fault == "empty":
        fake.issues.clear()
    elif fault == "missing_comment":
        fake.comments.clear()
    elif fault == "missing_attachment":
        next(iter(fake.issues.values()))["attachments"].clear()
    else:
        prior = fake._RecoveryIssues

        def broken(variables):
            result, err = prior(variables)
            page = result["issues"]
            if fault == "duplicate":
                page["nodes"] *= 2
            elif fault == "cursor":
                page["pageInfo"] = {"hasNextPage": True, "endCursor": None}
            else:
                page["nodes"][0]["team"] = {"id": "foreign"}
            return result, err

        fake._RecoveryIssues = broken
    step = cli("linear-sync", "--rebuild")
    assert step["exit"] == 3 and "completeness=unknown" in step["stderr"], step
    assert stage_path.read_bytes() == before