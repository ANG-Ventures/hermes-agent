"""Runtime recovery through the actual kanban parser and the recorded GraphQL transport."""
from __future__ import annotations

import json

from hermes_cli import kanban_db as kb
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
    kb.link_tasks(source, parent, card, kind="derived-from")
    a = kb.add_comment(source, card, "synthetic", "alpha comment")
    b = kb.add_comment(source, card, "synthetic", "alpha comment")
    source.close()
    sent = cli("linear-sync")
    assert sent["exit"] == 0, sent

    config = (kb.kanban_home() / "config.yaml").read_bytes()
    fresh = tmp_path / "recovery-home"
    fresh.mkdir()
    (fresh / "config.yaml").write_bytes(config)
    monkeypatch.setenv("HERMES_HOME", str(fresh))
    step = cli("linear-sync", "--rebuild")
    assert step["exit"] == 0, step
    show = cli("show", card, "--json")
    assert show["exit"] == 0, (step, show)
    got = json.loads(show["stdout"])
    assert got["task"] == {"id": card, "title": title, "body": body, "status": "blocked", "assignee": None}
    assert got["parent_links"] == [{"id": parent, "kind": "derived-from"}]
    assert [(c["id"], c["body"]) for c in got["comments"]] == [(a, "alpha comment"), (b, "alpha comment")]
    assert json.loads(kanban_tools._handle_show({"board": "default", "task_id": card})) == got
    assert "completeness=unknown" in step["stdout"]
    assert not kb.kanban_db_path().exists()
