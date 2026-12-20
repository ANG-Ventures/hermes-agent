"""Runtime recovery through the actual kanban parser and the recorded GraphQL transport."""
from __future__ import annotations

import argparse
import contextlib
import os
import json
import uuid
from copy import deepcopy

import pytest

from hermes_cli import kanban as kc, kanban_db as kb
from hermes_cli import kanban_linear_recovery as recovery, kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_transport import FakeLinear, ME, NS, PERSON, _cli_board
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli
from tools import kanban_tools


class RecoveryLinear(FakeLinear):
    attachment_page = 50

    def post(self, url, body, headers, timeout):
        request = json.loads(body)
        if request["operationName"] in {"RecoveryIssues", "RecoveryAttachments"}:
            assert "nodes { id url metadata creator { id } }" in request["query"]
        if request["operationName"] == "RecoveryIssues":
            assert "includeArchived: true" in request["query"]
        return super().post(url, body, headers, timeout)

    def _node(self, issue):
        node = super()._node(issue)
        if issue["creator"] is None:
            node["creator"] = None
        return node

    def _AttachmentCreate(self, variables):
        result = super()._AttachmentCreate(variables)
        inp = variables["input"]
        self.issues[inp["issueId"]]["attachments"][inp["url"]]["creator"] = {"id": ME}
        return result

    def _RecoveryIssues(self, variables):
        result, err = self._Issues({**variables, "since": ""})
        for node in result["issues"]["nodes"]:
            node["attachments"] = self._attachment_page(node["attachments"]["nodes"], 0)
        return result, err

    def _RecoveryAttachments(self, variables):
        issue = self.issues[variables["id"]]
        return {"issue": {"id": issue["id"], "team": {"id": issue["team"]}, "attachments": self._attachment_page(
            list(issue["attachments"].values()), int(variables["after"]))}}, None

    def _attachment_page(self, nodes, start):
        end = start + self.attachment_page
        return {"nodes": nodes[start:end], "pageInfo": {"hasNextPage": end < len(nodes), "endCursor": str(end)}}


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
    assert got["recovery"]["removed_links"] == [{"id": removed, "kind": "blocks"}]
    assert got["recovery"]["removed_link_kind"] == "exact"
    assert {c["remote_id"] for c in got["comments"]} == set(fake.comments)
    again = cli("linear-sync", "--rebuild")
    assert again == step
    assert json.loads(cli("show", card, "--json")["stdout"]) == got
    assert cli("claim", card)["exit"] == 1
    assert json.loads(cli("list", "--json")["stdout"]) == []  # execution queue, not staged records
    assert json.loads(cli("show", card, "--json")["stdout"]) == got  # still readable once an empty DB exists
    assert original_db.read_bytes() == source_after_heartbeat
    cfg = fresh / "config.yaml"
    cfg.write_text(cfg.read_text().replace("default:", "named:").replace("kanban:\n", "kanban:\n  bare_verb: default\n"))
    parser = kc.build_parser(argparse.ArgumentParser().add_subparsers(dest="_top"))
    assert kc.kanban_command(parser.parse_args(["linear-sync", "--board", "named", "--rebuild"])) == 0
    assert not kb.board_exists("named")  # still just a stage, not an operational board
    assert kc.kanban_command(parser.parse_args(["show", card, "--json"])) == 0
    assert json.loads(kanban_tools._handle_show({"task_id": card})) == got
    assert json.loads(kanban_tools._handle_show({"board": "named", "task_id": card})) == got


@pytest.mark.parametrize("history", ["exact", "mixed", "legacy", "unbound"])
def test_config_only_recovery_comment_byte_coverage(tmp_path, monkeypatch, history):
    from tools.registry import registry

    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as source:
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text() + '        real_text: {approved_ref: "12345678901234567"}\n')
        tid = kb.create_task(source, title="alpha card")
        text = "# Heading\r\n+ café ✓  \r\nnext line"
        keys = [kb.add_comment(source, tid, "synthetic", text) for _ in range(2)]
    assert cli("linear-sync")["exit"] == 0
    issue, = fake.issues.values()
    record = next(iter(issue["attachments"].values()))["metadata"]["comments"]
    remote_ids = [record[str(key)]["id"] for key in keys]
    assert len(set(remote_ids)) == 2
    legacy = {"exact": 0, "mixed": 1, "legacy": 2, "unbound": 0}[history]
    for key, cid in zip(keys[:legacy], remote_ids):
        record[str(key)] = {"id": cid, "h": lt.comment_hash(text)}
        fake.comments[cid]["body"] = text.replace("\r\n", "\n")
    if history == "unbound":
        record.clear()
        fake.comments.clear()
    if history != "exact":
        fake.person_comment(issue["id"], str(uuid.uuid4()), text)

    fresh = tmp_path / "config-only"
    fresh.mkdir()
    (fresh / "config.yaml").write_bytes(cfg.read_bytes())
    monkeypatch.setenv("HERMES_HOME", str(fresh))
    step = cli("linear-sync", "--rebuild")
    assert step["exit"] == 0, step
    view = json.loads(cli("show", tid, "--json")["stdout"])
    assert json.loads(registry.dispatch("kanban_show", {"board": "default", "task_id": tid})) == view
    display = cli("show", tid)
    assert display["exit"] == 0 and f"Comments [{history}]" in display["stdout"]
    assert "author/time unavailable" in display["stdout"]
    assert view["recovery"]["comment_coverage"] == history
    assert view["recovery"]["unbound_comments"] == (history != "exact")
    assert [c["body_verification"] for c in view["comments"]] == (
        [] if history == "unbound" else ["stored_form"] * legacy + ["exact"] * (2 - legacy))
    assert not kb.kanban_db_path().exists()
    if history != "exact":
        return
    assert [c["body"].encode("utf-8") for c in view["comments"]] == [text.encode("utf-8")] * 2
    path, _, _ = recovery.location("default")
    before = path.read_bytes()
    fake.comments[remote_ids[0]]["body"] = text.replace("\r\n", "\n")
    assert lt.comment_hash(fake.comments[remote_ids[0]]["body"]) == lt.comment_hash(text)
    step = cli("linear-sync", "--rebuild")
    assert step["exit"] == 3 and "exact comment body" in step["stderr"], step
    assert path.read_bytes() == before
    assert json.loads(cli("show", tid, "--json")["stdout"]) == view


@pytest.mark.parametrize("lost", ["CommentCreate", "AttachmentCreate"])
def test_rewritten_create_cannot_poison_other_exact_comments(tmp_path, monkeypatch, lost):
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn:
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text() + '        real_text: {approved_ref: "12345678901234567"}\n')
        card = kb.create_task(conn, title="alpha card")
    assert cli("linear-sync")["exit"] == 0
    good_body = "# Heading\r\n+ café ✓  \r\nexact"
    bad_body = "# Heading\r\n+ café ✓  \r\nrewrite"
    with contextlib.closing(kb.connect()) as conn:
        good = [kb.add_comment(conn, card, "synthetic", good_body)]
        bad = kb.add_comment(conn, card, "synthetic", bad_body)
        good.append(kb.add_comment(conn, card, "synthetic", good_body))
    create = fake._CommentCreate

    def rewrite_one(variables):
        inp = variables["input"]
        if inp["body"] == bad_body:
            variables = {"input": {**inp, "body": bad_body.replace("\r\n", "\n")}}
        return create(variables)

    monkeypatch.setattr(fake, "_CommentCreate", rewrite_one)
    fake.lose.add(lost)
    first = cli("linear-sync")
    assert first["exit"] == 3, first  # lost reply may be reported as uncertain
    retry = cli("linear-sync")
    assert retry["exit"] == 3 and "comment_body_mismatch" in retry["stdout"], retry
    assert fake.ops().count("CommentCreate") == len(fake.comments) == 3
    issue, = fake.issues.values()
    index = next(iter(issue["attachments"].values()))["metadata"]["comments"]
    assert set(index) == set(map(str, good)) and str(bad) not in index
    fresh = tmp_path / "mixed-config-only"
    fresh.mkdir()
    (fresh / "config.yaml").write_bytes(cfg.read_bytes())
    monkeypatch.setenv("HERMES_HOME", str(fresh))
    assert cli("linear-sync", "--rebuild")["exit"] == 0
    view = json.loads(cli("show", card, "--json")["stdout"])
    assert [(c["id"], c["body"], c["body_verification"]) for c in view["comments"]] == [
        (key, good_body, "exact") for key in good]
    assert view["recovery"]["unbound_comments"]


@pytest.mark.parametrize("large", [False, True], ids=["standard", "large"])
@pytest.mark.parametrize("fault", [None, "body", "hash", "actor", "id", "parent", "current"])
def test_reenrol_confirms_retained_legacy_comment_without_upgrading_evidence(
        tmp_path, monkeypatch, all_assignees_spawnable, large, fault):
    from hermes_cli import kanban_linear_out as lo

    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn:
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text() + '        send: deferred\n'
                       '        real_text: {approved_ref: "12345678901234567"}\n'
                       + ('        enrollment_profile: large\n' if large else ''))
        card = kb.create_task(conn, title="alpha card", assignee="lane-a")
        kb.create_task(conn, title="other card")
        text = "# Heading\r\n+ café ✓  \r\nlegacy comment"
        key = kb.add_comment(conn, card, "synthetic", text)
    assert cli("linear-sync")["exit"] == 0
    url = f"{lt.URL_ROOT}{NS}/{card}"
    iid = next(i for i, issue in fake.issues.items() if url in issue["attachments"])

    def index():
        return fake.issues[iid]["attachments"][url]["metadata"]["comments"]

    cid = index()[str(key)]["id"]
    # Pre-upgrade wire shape with the same confirmed mapping and persisted local body.
    index()[str(key)] = {"id": cid, "h": lt.comment_hash(text)}
    if fault == "current":
        with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
            conn.execute("UPDATE task_comments SET body = body || ' temporary' WHERE id = ?", (key,))
            conn.execute("UPDATE task_comments SET body = ? WHERE id = ?", (text, key))
            assert lo.unconfirmed(conn, card)
    else:
        assert cli("linear-unenrol")["exit"] == 0
    if fault == "body":
        fake.comments[cid]["body"] = text.replace("\r\n", "\n")
    elif fault == "hash":
        index()[str(key)]["h"] = lt.comment_hash("different comment")
    elif fault == "actor":
        fake.comments[cid]["user"] = PERSON
    elif fault == "id":
        index()[str(key)]["id"] = str(uuid.uuid4())
    elif fault == "parent":
        fake.comments[cid]["issue"] = next(i for i in fake.issues if i != iid)
    legacy = deepcopy(index()[str(key)])
    sync = cli("linear-sync")
    assert fake.ops().count("CommentCreate") == len(fake.comments) == 1
    assert index()[str(key)] == legacy
    assert sync["exit"] == (3 if fault else 0), sync
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == (lo.PENDING if fault else lo.CONFIRMED)
    assert cli("claim", card)["exit"] == (1 if fault else 0)
    if fault:
        return
    fresh = tmp_path / "legacy-config-only"
    fresh.mkdir()
    (fresh / "config.yaml").write_bytes(cfg.read_bytes())
    monkeypatch.setenv("HERMES_HOME", str(fresh))
    rebuilt = cli("linear-sync", "--rebuild")
    assert rebuilt["exit"] == 0, rebuilt
    view = json.loads(cli("show", card, "--json")["stdout"])
    assert view["recovery"]["comment_coverage"] == "legacy"
    assert [(c["id"], c["body"], c["body_verification"]) for c in view["comments"]] == [
        (key, text, "stored_form")]


@pytest.mark.parametrize("large", [False, True], ids=["standard", "large"])
@pytest.mark.parametrize("stale_field", ["card", "links", "comments"])
def test_comment_index_does_not_replace_stale_first_phase_record(tmp_path, monkeypatch, large, stale_field):
    from hermes_cli import kanban_linear_out as lo

    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn:
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text() + '        send: deferred\n'
                       '        real_text: {approved_ref: "12345678901234567"}\n'
                       + ('        enrollment_profile: large\n' if large else ''))
        card = kb.create_task(conn, title="alpha card")
        parent = kb.create_task(conn, title="parent card")
        prior = kb.add_comment(conn, card, "synthetic", "first comment")
    assert cli("linear-sync")["exit"] == 0
    url = f"{lt.URL_ROOT}{NS}/{card}"
    iid = next(i for i, issue in fake.issues.items() if url in issue["attachments"])

    def metadata():
        return fake.issues[iid]["attachments"][url]["metadata"]

    old = deepcopy(metadata())
    assert cli("edit", card, "--title", "bravo card")["exit"] == 0
    assert cli("link", parent, card)["exit"] == 0
    text = "# Heading\r\n+ café ✓  \r\nsecond comment"
    with contextlib.closing(kb.connect()) as conn:
        added = kb.add_comment(conn, card, "synthetic", text)
    read = fake._ReadBatch
    injected = False

    def stale_attachment(variables):
        nonlocal injected
        data, error = read(variables)
        if not injected and any(row["body"] == text for row in data["comments"]["nodes"]):
            data = deepcopy(data)
            node = next(n for n in data["issues"]["nodes"] if n["id"] == iid)
            record = next(n["metadata"] for n in node["attachments"]["nodes"] if n["url"] == url)
            assert node["title"] == record["card"]["title"] == "bravo card"
            assert f"{parent}>{card}" in record["links"]
            assert set(record["comments"]) == {str(prior)}
            record[stale_field] = {} if stale_field == "comments" else old[stale_field]
            injected = True
        return data, error

    monkeypatch.setattr(fake, "_ReadBatch", stale_attachment)
    first = cli("linear-sync")
    assert injected, first
    assert metadata()["card"]["title"] == "bravo card"
    assert f"{parent}>{card}" in metadata()["links"]
    assert set(metadata()["comments"]) == {str(prior)}
    assert first["exit"] == 3 and "comment_attachment_changed" in first["stdout"], first
    with contextlib.closing(kb.connect()) as conn:
        assert [(kind, key) for kind, key, _ in lo.unconfirmed(conn, card)] == [("comment", str(added))]

    retry = cli("linear-sync")
    assert retry["exit"] == 0, retry
    assert fake.ops().count("CommentCreate") == len(fake.comments) == 2
    fresh = tmp_path / "stale-attachment-config-only"
    fresh.mkdir()
    (fresh / "config.yaml").write_bytes(cfg.read_bytes())
    monkeypatch.setenv("HERMES_HOME", str(fresh))
    rebuilt = cli("linear-sync", "--rebuild")
    assert rebuilt["exit"] == 0, rebuilt
    view = json.loads(cli("show", card, "--json")["stdout"])
    assert view["task"]["title"] == "bravo card"
    assert view["parent_links"] == [{"id": parent, "kind": "blocks"}]
    assert [(c["id"], c["body"], c["body_verification"]) for c in view["comments"]] == [
        (prior, "first comment", "exact"), (added, text, "exact")]


@pytest.mark.parametrize("kind", ["blocks", "after-merge", "derived-from"])
def test_deferred_cli_unlink_after_two_comments(tmp_path, monkeypatch, kind):
    from tools.registry import registry

    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    _cli_board(tmp_path, monkeypatch).close()
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + '        send: deferred\n'
                   '        real_text: {approved_ref: "12345678901234567"}\n')
    config = cfg.read_bytes()

    def create(*args):
        step = cli("create", *args)
        assert step["exit"] == 0, step
        return step["stdout"].split()[1]

    p = create("alpha card")
    c = create("bravo card", "--parent", p, "--parent-kind", kind)
    assert cli("linear-sync")["exit"] == 0
    for _ in range(2):
        assert cli("comment", c, "synthetic identical note")["exit"] == 0
    assert cli("linear-sync")["exit"] == 0
    assert cli("unlink", p, c)["exit"] == 0
    for _ in range(2):
        step = cli("linear-sync")
        assert step["exit"] == 0, step

    fresh = tmp_path / "cold"
    fresh.mkdir()
    (fresh / "config.yaml").write_bytes(config)
    monkeypatch.setenv("HERMES_HOME", str(fresh))
    assert cli("linear-sync", "--rebuild")["exit"] == 0
    got = json.loads(cli("show", c, "--json")["stdout"])
    assert got == json.loads(registry.dispatch("kanban_show", {"board": "default", "task_id": c}))
    assert [comment["body"] for comment in got["comments"]] == ["synthetic identical note"] * 2
    assert got["recovery"]["removed_links"] == [{"id": p, "kind": kind}]
    assert not got["parents"] and not got["parent_links"] and not kb.kanban_db_path().exists()


def test_cli_upgrades_enrolled_link_capture_without_retyping_legacy_removal(tmp_path, monkeypatch):
    from hermes_cli import kanban_db_capture as cap

    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn:
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text() + "        send: deferred\n")
        p = kb.create_task(conn, title="alpha card")
        legacy = kb.create_task(conn, title="bravo card")
        upgraded = kb.create_task(conn, title="charlie card")
        kb.link_tasks(conn, p, legacy, kind="derived-from")
        kb.link_tasks(conn, p, upgraded, kind="after-merge")
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        for name, sql in cap._LEGACY_TRIGGERS.items():
            conn.execute(f'DROP TRIGGER "{name}"')
            conn.execute(sql)
        conn.execute("ALTER TABLE kanban_capture_dirty DROP COLUMN removed_kind")
    with contextlib.closing(kb.connect()) as conn:
        assert kb.unlink_tasks(conn, p, legacy)
        before = cap.enrollment(conn)
    # The first upgraded CLI verb installs capture before performing its local write, without sync.
    n = len(fake.requests)
    assert cli("unlink", p, upgraded)["exit"] == 0
    assert len(fake.requests) == n
    with contextlib.closing(kb.connect()) as conn:
        assert cap.enrollment(conn).enrollment_id == before.enrollment_id
        assert cap.pending_removed_kind(conn, f"{p}>{upgraded}") == "after-merge"
        assert cap.pending_removed_kind(conn, f"{p}>{legacy}") is None
    assert cli("linear-sync")["exit"] == 0
    assert cli("linear-unenrol")["exit"] == 0
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        assert cap.enrollment(conn).enrollment_id != before.enrollment_id
        assert cap.pending_removed_kind(conn, f"{p}>{upgraded}") is None
    fresh = tmp_path / "cold"
    fresh.mkdir()
    (fresh / "config.yaml").write_bytes(cfg.read_bytes())
    monkeypatch.setenv("HERMES_HOME", str(fresh))
    assert cli("linear-sync", "--rebuild")["exit"] == 0
    for card, kind in ((legacy, None), (upgraded, "after-merge")):
        got = json.loads(cli("show", card, "--json")["stdout"])
        assert got["recovery"]["removed_links"] == [{"id": p, "kind": kind}]
        assert not got["parent_links"]


@pytest.mark.parametrize("kind", ["blocks", "after-merge", "derived-from"])
@pytest.mark.parametrize("batched", [False, True])
def test_typed_removal_survives_lost_reply_purge_and_two_cold_starts(tmp_path, monkeypatch, kind, batched):
    from hermes_cli import kanban_linear_out as lo
    from tests.hermes_cli.test_kanban_linear_transport import _transport, _rid
    from tools.registry import registry

    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as source:
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text() + '        real_text: {approved_ref: "12345678901234567"}\n')
        config = cfg.read_bytes()
        p = kb.create_task(source, title="parent card")
        c = kb.create_task(source, title="child card")
        kb.link_tasks(source, p, c, kind="blocks" if kind != "blocks" else "derived-from")
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as source:
        kb.link_tasks(source, p, c, kind=kind)
    assert cli("linear-sync")["exit"] == 0
    key = f"{p}>{c}"
    with contextlib.closing(kb.connect()) as source:
        pid, cid = (_rid(source, "card", t) for t in (p, c))
        assert kb.unlink_tasks(source, p, c)
        fake.lose.add("AttachmentCreate")
        post = fake.post
        failed_read = False

        def lose_readback(*args):
            nonlocal failed_read
            op = json.loads(args[1])["operationName"]
            if not fake.lose and not failed_read and op == ("ReadBatch" if batched else "Issue"):
                failed_read = True
                raise TimeoutError("synthetic first readback unavailable")
            return post(*args)

        with monkeypatch.context() as m:
            m.setattr(fake, "post", lose_readback)
            if batched:
                step = cli("linear-sync")
                assert step["exit"] == 3 and "read_failed" in step["stdout"], step
                assert "WriteBatch" in fake.http
            else:
                tr = _transport(source, fake, real_text=True)
                assert lo.flush(source, c, tr).reason == "read_failed"
        assert failed_read and not fake.lose
    # A fresh single-send transport confirms the link itself without an attachment mutation.
    # Flush the separate status revision afterwards (unlink can re-promote the child).
    n = len(fake.requests)
    if batched:
        assert cli("linear-sync")["exit"] == 0
    else:
        with contextlib.closing(kb.connect()) as source:
            tr = _transport(source, fake, real_text=True)
            assert lo.flush(source, p, tr).status == lo.CONFIRMED
    assert not [v for op, v in fake.requests[n:] if op == "AttachmentCreate"]
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as source:
        kb.edit_task(source, c, title="updated child")
    assert cli("linear-sync")["exit"] == 0
    remote = next(iter(fake.issues[cid]["attachments"].values()))
    assert remote["metadata"]["links"][key] == {"kind": "link", "key": key, "deleted": True, "removed_kind": kind}
    del fake.issues[pid]
    views = []
    for i in range(2):
        fresh = tmp_path / f"cold-{i}"
        fresh.mkdir()
        (fresh / "config.yaml").write_bytes(config)
        monkeypatch.setenv("HERMES_HOME", str(fresh))
        n = len(fake.http)
        assert cli("linear-sync", "--rebuild")["exit"] == 0
        assert set(fake.http[n:]) == {"RecoveryIssues"}
        got = json.loads(cli("show", c, "--json")["stdout"])
        assert got == json.loads(registry.dispatch("kanban_show", {"board": "default", "task_id": c}))
        assert got["recovery"]["removed_links"] == [{"id": p, "kind": kind}]
        assert not got["parents"] and not got["parent_links"] and not kb.kanban_db_path().exists()
        views.append(got)
    assert views[0] == views[1]
    cache = recovery.location("default")[0]
    before = cache.read_bytes()
    saved = deepcopy(remote)
    for bad in ({"removed_kind": "invalid"}, {"state": {"kind": kind}}):
        remote["metadata"]["links"][key].update(bad)
        assert cli("linear-sync", "--rebuild")["exit"] == 3
        assert cache.read_bytes() == before
        remote.update(deepcopy(saved))
    remote["creator"] = {"id": PERSON}
    assert cli("linear-sync", "--rebuild")["exit"] == 3
    assert cache.read_bytes() == before
    remote.update(saved)
    del remote["metadata"]["links"][key]["removed_kind"]
    assert cli("linear-sync", "--rebuild")["exit"] == 0
    assert json.loads(cli("show", c, "--json")["stdout"])["recovery"]["removed_links"] == [{"id": p, "kind": None}]


@pytest.mark.parametrize("coalesced", [True, False])
def test_readded_link_replaces_tombstone_after_exact_removal(tmp_path, monkeypatch, coalesced):
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as source:
        p = kb.create_task(source, title="alpha card")
        c = kb.create_task(source, title="bravo card")
        kb.link_tasks(source, p, c, kind="after-merge")
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as source:
        if coalesced:
            kb.link_tasks(source, p, c, kind="derived-from")
        assert kb.unlink_tasks(source, p, c)
    key = f"{p}>{c}"
    remote = next(a for issue in fake.issues.values() for a in issue["attachments"].values()
                  if a["metadata"]["task_id"] == c)
    if not coalesced:
        # The prior local kind is proved, but the app record says something else: no overwrite.
        remote["metadata"]["links"][key]["state"]["kind"] = "blocks"
        n = len(fake.requests)
        step = cli("linear-sync")
        assert step["exit"] == 3 and "link_removal_kind_conflict" in step["stdout"], step
        assert not [v for op, v in fake.requests[n:] if op == "AttachmentCreate"
                    and v["input"]["metadata"].get("links", {}).get(key, {}).get("deleted")]
        remote = next(a for issue in fake.issues.values() for a in issue["attachments"].values()
                      if a["metadata"]["task_id"] == c)
        remote["metadata"]["links"][key]["state"]["kind"] = "after-merge"
    assert cli("linear-sync")["exit"] == 0

    def record():
        return next(a["metadata"]["links"][key] for issue in fake.issues.values()
                    for a in issue["attachments"].values() if a["metadata"]["task_id"] == c)

    assert record().get("removed_kind") == ("derived-from" if coalesced else "after-merge")
    assert record()["deleted"] is True
    # The confirmed older tombstone is not a conflict with a newer removal of the same pair.
    with contextlib.closing(kb.connect()) as source:
        kb.link_tasks(source, p, c, kind="blocks")
        assert kb.unlink_tasks(source, p, c)
    assert cli("linear-sync")["exit"] == 0
    assert record() == {"kind": "link", "key": key, "deleted": True, "removed_kind": "blocks"}
    with contextlib.closing(kb.connect()) as source:
        kb.link_tasks(source, p, c, kind="blocks")
    assert cli("linear-sync")["exit"] == 0
    assert record() == {"kind": "link", "key": key, "state": {"parent_id": p, "child_id": c, "kind": "blocks"}}


def test_config_only_named_show_never_falls_back_to_default(tmp_path, monkeypatch):
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as source:
        tid = kb.create_task(source, title="default-only card")
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text().replace("default:", "named:"))
    assert not kb.board_exists("named")
    parser = kc.build_parser(argparse.ArgumentParser().add_subparsers(dest="_top"))
    assert kc.kanban_command(parser.parse_args(["--board", "named", "show", tid, "--json"])) == 1
    assert kc.kanban_command(parser.parse_args(["show", tid, "--board", "named", "--json"])) == 1
    result = json.loads(kanban_tools._handle_show({"board": "named", "task_id": tid}))
    assert "does not exist" in result["error"]


def test_rebuild_refuses_symlink_into_protected_board_before_io(tmp_path, monkeypatch, capsys):
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    _cli_board(tmp_path, monkeypatch).close()
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text().replace("default:", "named:"))
    protected_root = tmp_path / "protected"
    protected_board = protected_root / "kanban" / "boards" / "named"
    protected_board.mkdir(parents=True)
    monkeypatch.setattr(kb, "_production_kanban_roots", lambda: [protected_root])
    monkeypatch.setenv("HERMES_KANBAN_DRILL", "fixture")
    link = kb.board_dir("named")
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(protected_board, target_is_directory=True)
    parser = kc.build_parser(argparse.ArgumentParser().add_subparsers(dest="_top"))
    rc = kc.kanban_command(parser.parse_args(["linear-sync", "--board", "named", "--rebuild"]))
    assert rc == 3
    assert "live-system guard" in capsys.readouterr().err
    assert fake.http == []
    assert list(protected_board.iterdir()) == []


def test_rebuild_refuses_to_replace_an_operational_database(tmp_path, monkeypatch):
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as source:
        kb.create_task(source, title="alpha card")
    assert cli("linear-sync")["exit"] == 0
    path = recovery.location("default")[0]
    with contextlib.closing(kb.connect(db_path=path)) as other:
        tid = kb.create_task(other, title="untouched record")
    before = path.read_bytes()
    step = cli("linear-sync", "--rebuild")
    assert step["exit"] == 3 and "not a recovery cache" in step["stderr"], step
    assert path.read_bytes() == before
    with contextlib.closing(kb.connect(db_path=path)) as other:
        assert kb.get_task(other, tid).title == "untouched record"


@pytest.mark.parametrize("unbound", ["archived_same_app", "null_creator", "other_namespace"])
def test_config_only_rebuild_scopes_shared_team_by_attachment(tmp_path, monkeypatch, unbound):
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as source:
        tid = kb.create_task(source, title="alpha card")
    assert cli("linear-sync")["exit"] == 0
    target = next(iter(fake.issues.values()))
    unrelated_id = str(uuid.uuid4())
    unrelated = {**target, "id": unrelated_id, "title": "Other board", "attachments": {}, "history": [],
                 "archived": unbound == "archived_same_app"}
    if unbound == "null_creator":
        unrelated["creator"] = None
    elif unbound == "other_namespace":
        url = f"{lt.URL_ROOT}{NS}-other/{tid}"
        unrelated["attachments"][url] = {"id": str(uuid.uuid4()), "url": url}
    fake.issues[unrelated_id] = unrelated

    fresh = tmp_path / "shared-recovery-home"
    fresh.mkdir()
    (fresh / "config.yaml").write_bytes((kb.kanban_home() / "config.yaml").read_bytes())
    monkeypatch.setenv("HERMES_HOME", str(fresh))
    step = cli("linear-sync", "--rebuild")
    assert step["exit"] == 0, step
    assert "staged=1" in step["stdout"] and "unscoped_issues=1" in step["stdout"]
    assert "completeness=unknown" in step["stdout"]
    result = json.loads(cli("show", tid, "--json")["stdout"])
    assert result["stage"]["issue_id"] == target["id"]
    assert result["recovery"]["completeness"] == "unknown"
    assert not kb.kanban_db_path().exists()


@pytest.mark.parametrize("unavailable", ["issue", "attachment"])
def test_config_only_rebuild_refuses_missing_referenced_record(tmp_path, monkeypatch, unavailable):
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as source:
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text() + '        real_text: {approved_ref: "12345678901234567"}\n')
        parent = kb.create_task(source, title="parent card")
        child = kb.create_task(source, title="child card")
        kb.link_tasks(source, parent, child, kind="derived-from")
    sent = cli("linear-sync")
    assert sent["exit"] == 0, sent
    iid = next(iid for iid, issue in fake.issues.items() if issue["title"] == "parent card")
    if unavailable == "issue":
        del fake.issues[iid]
    else:
        fake.issues[iid]["attachments"].clear()
    fresh = tmp_path / "missing-recovery-home"
    fresh.mkdir()
    (fresh / "config.yaml").write_bytes((kb.kanban_home() / "config.yaml").read_bytes())
    monkeypatch.setenv("HERMES_HOME", str(fresh))
    step = cli("linear-sync", "--rebuild")
    assert step["exit"] == 3 and "completeness=unknown" in step["stderr"], step
    assert "missing endpoint" in step["stderr"]
    assert not recovery.location("default")[0].exists()
    assert not kb.kanban_db_path().exists()


@pytest.mark.parametrize("fault", ["empty", "missing_comment", "missing_attachment", "missing_issue", "duplicate",
                                   "cursor", "foreign", "missing_creator", "ambiguous_attachment",
                                   "foreign_attachment_creator", "missing_attachment_creator"])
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
    elif fault == "missing_issue":
        fake.issues.popitem()
    elif fault == "missing_creator":
        next(iter(fake.issues.values()))["creator"] = None
    elif fault == "ambiguous_attachment":
        attachments = next(iter(fake.issues.values()))["attachments"]
        attachments["duplicate"] = next(iter(attachments.values())).copy()
    elif fault in {"foreign_attachment_creator", "missing_attachment_creator"}:
        attachments = next(iter(fake.issues.values()))["attachments"]
        next(iter(attachments.values()))["creator"] = {"id": PERSON} if fault.startswith("foreign") else None
        if fault.startswith("foreign"):
            # Put the scoped attachment on the continuation page, behind an unrelated URL.
            att = attachments.pop(next(iter(attachments)))
            url = "https://example.invalid/unrelated"
            attachments[url] = {"url": url}
            attachments[att["url"]] = att
            fake.attachment_page = 1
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
    if fault.endswith("attachment_creator"):
        assert "missing or mismatched attachment creator" in step["stderr"]
    if fault == "foreign_attachment_creator":
        assert "RecoveryAttachments" in fake.http
    assert stage_path.read_bytes() == before

def test_registered_show_in_config_only_home_creates_no_execution_db(tmp_path, monkeypatch):
    """Prism 5ecadc231b73: the registered tool wrapper (verb_marks) must not create the default board's DB."""
    from tools.registry import registry

    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as source:
        tid = kb.create_task(source, title="alpha card")
    assert cli("linear-sync")["exit"] == 0
    fresh = tmp_path / "registry-recovery-home"
    fresh.mkdir()
    (fresh / "config.yaml").write_bytes((kb.kanban_home() / "config.yaml").read_bytes())
    monkeypatch.setenv("HERMES_HOME", str(fresh))
    assert cli("linear-sync", "--rebuild")["exit"] == 0
    assert not kb.kanban_db_path().exists()
    got = json.loads(registry.dispatch("kanban_show", {"board": "default", "task_id": tid}))
    assert got["task"]["id"] == tid, got
    assert not kb.kanban_db_path().exists()


def test_rebuild_refuses_destination_resolving_to_protected_root_before_io(tmp_path, monkeypatch, capsys):
    """Prism bd6397a71d15: the default board's sidecar sits in the root itself, outside kanban/boards/."""
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    _cli_board(tmp_path, monkeypatch).close()
    config = (kb.kanban_home() / "config.yaml").read_bytes()
    protected_root = tmp_path / "protected"
    protected_root.mkdir()
    (protected_root / "config.yaml").write_bytes(config)
    link = tmp_path / "home-link"
    link.symlink_to(protected_root, target_is_directory=True)
    monkeypatch.setenv("HERMES_HOME", str(link))
    monkeypatch.setattr(kb, "_production_kanban_roots", lambda: [protected_root])
    monkeypatch.setenv("HERMES_KANBAN_DRILL", "fixture")
    before = sorted(p.name for p in protected_root.iterdir())
    parser = kc.build_parser(argparse.ArgumentParser().add_subparsers(dest="_top"))
    rc = kc.kanban_command(parser.parse_args(["linear-sync", "--board", "default", "--rebuild"]))
    assert rc == 3
    assert "live-system guard" in capsys.readouterr().err
    assert fake.http == []
    assert sorted(p.name for p in protected_root.iterdir()) == before


def test_sync_lock_refuses_symlinked_lock_path(tmp_path):
    """Prism 3b904066b43e: a planted (dangling) lock symlink must not create a file outside the directory."""
    from hermes_cli import kanban_linear_rebuild as klr

    guarded, outside = tmp_path / "guarded", tmp_path / "outside"
    guarded.mkdir()
    outside.mkdir()
    board = guarded / "kanban.db"
    lock = str(board) + klr.LOCK_SUFFIX
    import os
    os.symlink(outside / "planted", lock)
    with pytest.raises(klr.SyncLockRefused):
        with klr.board_sync_lock(str(board)):
            pass
    assert list(outside.iterdir()) == []


def _protected_parent_with_external_db(tmp_path, monkeypatch):
    """Prism 3488b2d42646 layout: HERMES_HOME is a symlink into a protected root whose kanban.db points outside it."""
    _cli_board(tmp_path, monkeypatch).close()
    external = kb.kanban_db_path()   # cli-home/kanban.db: outside every protected root
    config = (kb.kanban_home() / "config.yaml").read_bytes()
    protected_root = tmp_path / "protected"
    protected_root.mkdir()
    (protected_root / "config.yaml").write_bytes(config)
    (protected_root / "kanban.db").symlink_to(external)
    link = tmp_path / "home-link"
    link.symlink_to(protected_root, target_is_directory=True)
    monkeypatch.setenv("HERMES_HOME", str(link))
    monkeypatch.setattr(kb, "_production_kanban_roots", lambda: [protected_root])
    monkeypatch.setenv("HERMES_KANBAN_DRILL", "fixture")
    return protected_root


def test_rebuild_refuses_protected_cache_parent_with_external_db_before_io(tmp_path, monkeypatch, capsys):
    """Prism 3488b2d42646: the cache and lock land in the resolved parent, whatever the DB symlink points at."""
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    protected_root = _protected_parent_with_external_db(tmp_path, monkeypatch)
    before = sorted(p.name for p in protected_root.iterdir())
    parser = kc.build_parser(argparse.ArgumentParser().add_subparsers(dest="_top"))
    rc = kc.kanban_command(parser.parse_args(["linear-sync", "--board", "default", "--rebuild"]))
    assert rc == 3
    assert "live-system guard" in capsys.readouterr().err
    assert fake.http == []
    assert sorted(p.name for p in protected_root.iterdir()) == before


def test_direct_rebuild_refuses_protected_cache_parent_before_io(tmp_path, monkeypatch):
    """The same layout at recovery.rebuild itself: refused before the lock, the inventory or any write."""
    protected_root = _protected_parent_with_external_db(tmp_path, monkeypatch)
    path, enrollment, _settings = recovery.location("default")
    before = sorted(p.name for p in protected_root.iterdir())

    class NoTransport:
        calls: list = []

        def __getattr__(self, name):
            self.calls.append(name)
            raise AssertionError(f"transport touched: {name}")

    transport = NoTransport()
    with pytest.raises(kb.LiveBoardWriteRefused):
        recovery.rebuild(path, enrollment, transport)
    assert transport.calls == []
    assert sorted(p.name for p in protected_root.iterdir()) == before


def _plant_lock(target, tmp_path):
    from hermes_cli import kanban_linear_rebuild as klr

    outside = tmp_path / "outside"
    outside.mkdir()
    import os
    os.symlink(outside / "planted", str(target) + klr.LOCK_SUFFIX)
    return outside


def test_sync_with_symlinked_lock_is_a_clear_refusal(tmp_path, monkeypatch):
    """Prism bb3898c0efb0: ordinary linear-sync takes the same lock; a planted symlink is rc 3, no traceback."""
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as source:
        kb.create_task(source, title="alpha card")
    outside = _plant_lock(kb.kanban_db_path(), tmp_path)
    got = cli("linear-sync")
    assert got["exit"] == 3, got
    assert "sync lock" in got["stderr"] and "symlink" in got["stderr"], got
    assert "Traceback" not in got["stderr"] + got["stdout"]
    assert list(outside.iterdir()) == []


def test_rebuild_with_symlinked_lock_is_a_clear_refusal(tmp_path, monkeypatch):
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as source:
        kb.create_task(source, title="alpha card")
    assert cli("linear-sync")["exit"] == 0
    fresh = tmp_path / "lock-recovery-home"
    fresh.mkdir()
    (fresh / "config.yaml").write_bytes((kb.kanban_home() / "config.yaml").read_bytes())
    monkeypatch.setenv("HERMES_HOME", str(fresh))
    path, _enr, _cfg = recovery.location("default")
    outside = _plant_lock(path, tmp_path)
    got = cli("linear-sync", "--rebuild")
    assert got["exit"] == 3, got
    assert "sync lock" in got["stderr"] and "symlink" in got["stderr"], got
    assert "Traceback" not in got["stderr"] + got["stdout"]
    assert list(outside.iterdir()) == []
    assert not os.path.lexists(path)


def test_recovery_custom_name_protected_parent(tmp_path, monkeypatch):
    protected = _protected_parent_with_external_db(tmp_path, monkeypatch)
    with pytest.raises(kb.LiveBoardWriteRefused):
        recovery.guard_destination(protected / 'custom.sqlite.linear-records.db')


def test_recovery_uses_checked_parent(tmp_path):
    dest = tmp_path / 'checked'
    dest.mkdir()
    alias = tmp_path / 'alias'
    alias.symlink_to(dest, target_is_directory=True)
    path = alias / 'kanban.db.linear-records.db'
    assert recovery.guard_destination(path) == dest.resolve() / path.name


def test_recovery_lock_precedes_transport(tmp_path):
    path = tmp_path / 'kanban.db.linear-records.db'
    outside = _plant_lock(path, tmp_path)
    from hermes_cli import kanban_linear_rebuild as klr
    with pytest.raises(klr.SyncLockRefused):
        recovery.rebuild(path, None, bind=lambda: pytest.fail('unexpected transport binding'))
    assert not list(outside.iterdir())
