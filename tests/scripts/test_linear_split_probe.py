"""``scripts/linear_split_probe.py`` against the offline fake: what it sends, what it refuses, and that it cleans up."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.linear_fake import ORG, TEAM, MeteredLinear

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "linear_split_probe.py"
CONFIG = f"""kanban:
  backend:
    boards:
      live-one: linear
  linear:
    boards:
      live-one: {{namespace: live-one, team_id: {TEAM}, workspace_id: {ORG}}}
      not-routed: {{namespace: probe-parked, team_id: {TEAM}, workspace_id: {ORG}}}
"""


class Fake(MeteredLinear):
    archived: tuple = ()

    def _IssueArchive(self, v):
        self.archived += (v["id"],)
        return {"issueArchive": {"success": True}}, None


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    (tmp_path / "secrets" / "op-cache").mkdir(parents=True)   # the send filter refuses every text without its stores
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "secret-classes.json").write_text("{}", encoding="utf-8")
    (tmp_path / "config.yaml").write_text(CONFIG, encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    monkeypatch.setattr(lt, "READ_DELAYS", (0.0,))
    spec = importlib.util.spec_from_file_location("linear_split_probe", SCRIPT)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)

    def go(fake, namespace="probe-t4777", team_of="live-one"):
        rc = script.main(["--team-of", team_of, "--namespace", namespace], post=fake.post, token_source=lambda: "synthetic")
        return rc, capsys.readouterr()
    return go


def test_one_issue_two_large_parts_read_back_and_archived(run):
    fake = Fake()
    rc, said = run(fake)
    assert rc == 0 and "PASS" in said.out, said
    assert "exact: 6500 entries in the record and 2 more" in said.out and "exact: 10000 entries in the record and 3" in said.out
    (issue,) = fake.issues.values()
    assert fake.archived == (issue["id"],) and not fake.comments and fake.over_cap == 0
    assert all(url.startswith(f"{lt.URL_ROOT}probe-t4777/") for url in issue["attachments"])
    assert sum(size > 200_000 for size in fake.sizes) >= 3


@pytest.mark.parametrize("namespace,team_of,why", [
    ("live-one", "live-one", "must be probe-"), ("probe-parked", "live-one", "configured board(s) not-routed"),
    ("probe-", "live-one", "must be probe-"), ("probe-x", "nobody", "names no team")])
def test_refuses_before_any_request(run, namespace, team_of, why):
    fake = Fake()
    rc, said = run(fake, namespace, team_of)
    assert rc == 2 and why in said.err and not fake.http


def test_refuses_when_it_cannot_tell_which_namespaces_are_used(run, tmp_path):
    for config in ("kanban: {}\n", "kanban: {linear: {boards: {live-one: {team_id: x}}}}\n", "kanban: [\n"):
        (tmp_path / "config.yaml").write_text(config, encoding="utf-8")
        fake = Fake()
        rc, said = run(fake)
        assert rc == 2 and "refused" in said.err and not fake.http, config


def test_a_part_linear_does_not_keep_fails_and_is_still_archived(run):
    class Loses(Fake):
        def _AttachmentCreate(self, v):
            if "/ci3-1" in v["input"]["url"]:
                return {"attachmentCreate": {"success": True}}, None
            return super()._AttachmentCreate(v)
    fake = Loses()
    rc, said = run(fake)
    assert rc == 1 and "did not read back exactly" in said.out and len(fake.archived) == 1, said

    class Refuses(Fake):
        request_cap = 100_000
    fake = Refuses()
    rc, said = run(fake)
    assert rc == 1 and "HTTP 413" in said.out and len(fake.archived) == 1, said
    assert "synthetic" not in json.dumps(said.err)
