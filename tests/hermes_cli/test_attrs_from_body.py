"""D2 P1: the body projection and every board writer, with no placement cutover."""
import hashlib
import json
import sqlite3

import pytest

from hermes_cli import kanban_db as kb, record_switch
from hermes_cli import kanban_db_attrs as attrs
from hermes_cli import kanban_host_capabilities as khc
from hermes_cli import kanban_records as records
from tests.hermes_cli import test_kanban_linear_in as inbound
from tests.hermes_cli import test_kanban_linear_out as outbound, test_kanban_placement_block as placement

board, held, lo = outbound.board, outbound.held, outbound.lo


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(record_switch, "mode", lambda name: "on" if name == "attrs" else "off")


@pytest.fixture
def fleet(board):
    """The board owner's fleet files: the backfill refuses a home that has none."""
    path = kb.kanban_home() / "fleet"
    path.mkdir(parents=True, exist_ok=True)
    (path / "fleet-roles.json").write_text(json.dumps(
        {"schema": 1, "hosts": {"ci-a": {"roles": {"kanban-worker": {}}, "state": "active"}}}))
    return path


def pairs(conn, tid):
    return [(r.name, r.value) for r in attrs.read_attrs(conn, tid) if r.source == "body"]


@pytest.mark.parametrize("seconds", [(1, 2, 3), (1, 1, 1)], ids=["19a7dcbbac5d", "684d614a0548"])
def test_latest_host(board, seconds, monkeypatch):
    _, conn = board
    for second, host in zip(seconds, ("ci-a", "ci-b", "ci-a")):
        monkeypatch.setattr(attrs.time, "time", lambda: second)
        attrs.set_attr(conn, "t", "host", host, source="reroute")
    assert attrs.requirements(conn, "t").host == "ci-a"


def test_remove_canonical_00a7855473be(board):
    _, conn = board
    attrs.set_attr(conn, "t", "repo", " Org/Repo ", source="flag")
    assert attrs.read_attrs(conn, "t")[0].value == "org/repo"
    assert attrs.remove_attr(conn, "t", "repo", " Org/Repo ") == 1
    assert not attrs.read_attrs(conn, "t")

def test_parser():
    text = ("Repo: Org/Repo\nkind: host, fix-round\nrequires: none\nreach: a, b -- c\n"
            "factory-fallback: long enough\npublish-ok: requested\nkeep-alive: demo\n"
            "capability-gap: audio\nThis is no PR work in src/foo.py")
    assert {(r.name, r.value) for r in attrs.attrs_from_body(text, aliases=["a", "c"])} == {
        ("repo", "org/repo"), ("work_kind", "host"), ("work_kind", "fix_round"),
        ("requires", "none"), ("reach", "a"), ("factory_fallback", "long enough"),
        ("publish_ok", "requested"), ("keep_alive", "demo"), ("capability_gap", "audio")}
    assert {(r.name, r.value) for r in attrs.attrs_from_body("no-pr: local\nscope: any")} == {
        ("no_pr", "local"), ("scope_path", "any")}


def test_create_edit_specify_dashboard(board):
    from plugins.kanban.dashboard import plugin_api as api

    _, conn = board
    tid = kb.create_task(conn, title="test", body="requires: none", triage=True, assignee="alpha")
    assert pairs(conn, tid) == [("requires", "none")]
    attrs.set_attr(conn, tid, "host", "ci-a", source="reroute")
    assert kb.specify_triage_task(conn, tid, body="host: ci-a")
    assert pairs(conn, tid) == []
    assert kb.edit_task(conn, tid, body="host: ci-b")
    assert pairs(conn, tid) == [("host", "ci-b")]
    assert attrs.requirements(conn, tid).host == "ci-b"   # the edit took out the pin the re-route had set
    api._patch_title_body(conn, tid, api.UpdateTaskBody(body="scope: any"), None)
    assert pairs(conn, tid) == [("scope_path", "any")]
    assert attrs.requirements(conn, tid).host is None


def test_conflict(held):
    conn, transport, coord, _, tid, rid = held
    transport.store[rid]["state"]["body"] = "host: ci-a"
    kb.edit_task(conn, tid, priority=9)
    assert lo.flush(conn, tid, transport, comments=coord).reason == "person_edit"
    lo.clear_conflict(conn, tid, transport, stands="person")
    assert pairs(conn, tid) == [("host", "ci-a")]


def test_conflict_with_undeclared_root(held, monkeypatch):
    """Linear's text goes through the ssh check of an edit; a refusal keeps the card and the hold."""
    conn, transport, coord, _, tid, rid = held
    cmap = khc.CapabilityMap(capabilities=("nas-admin",), ssh_root={"nas-truenas": "nas-admin"})
    monkeypatch.setattr(khc, "load_map", lambda _: cmap)
    text = "Run: ssh nas-truenas 'sudo -n id'"
    transport.store[rid]["state"]["body"] = text
    kb.edit_task(conn, tid, priority=9)
    assert lo.flush(conn, tid, transport, comments=coord).reason == "person_edit"
    before = kb.get_task(conn, tid).body
    with pytest.raises(lo.LinearOutRefused, match="--requires nas-admin"):
        lo.clear_conflict(conn, tid, transport, stands="person")
    assert kb.get_task(conn, tid).body == before and lo.card_state(conn, tid) == lo.CONFLICT
    attrs.set_attr(conn, tid, "requires", "nas-admin", source="flag")
    lo.clear_conflict(conn, tid, transport, stands="person")
    assert kb.get_task(conn, tid).body.endswith(text)


def test_rebuild(board, tmp_path):
    _, source = board
    text = "host: ci-a\nrequires: none\nRepo: Org/Name"
    old = kb.create_task(source, title="original", body=text, assignee="alpha")
    conn, enrollment = inbound._new_board(tmp_path, "rebuild.db")
    issue = inbound._issue(task_id=old, title="original", description=text)
    inbound.lin.rebuild(conn, enrollment, inbound.FakeTransport({None: inbound.lin.Page((issue,), "c1")}))
    new, status, body = conn.execute("SELECT id,status,body FROM tasks").fetchone()
    assert new != old and status == "blocked" and '> "host: ci-a"' in body
    assert sorted(pairs(source, old)) == [("host", "ci-a"), ("repo", "org/name"), ("requires", "none")]
    assert pairs(conn, new) == []
    conn.close()


def test_repair(board):
    from hermes_cli import kanban_lifecycle_repair as repair

    _, conn = board
    conn.execute("DROP TRIGGER tasks_scheduled_wake_insert")  # pre-guard row
    tid = "t_d394f63b"
    conn.execute("INSERT INTO tasks(id,title,body,status,created_at) VALUES(?,?,?,'scheduled',1)",
                 (tid, "legacy", "host: ci-a"))
    conn.commit()
    repair.repair(conn, apply=True)
    assert pairs(conn, tid) == [("host", "ci-a")]


@pytest.mark.parametrize("success", [True, False])
def test_pin_and_revert(board, monkeypatch, success):
    _, conn = board
    monkeypatch.setattr(placement.kpb, "strict_enabled", lambda: False)
    tid = placement._placed_block(conn, "requires: none", placement.CI_BOX_REASON)
    if not success:
        monkeypatch.setattr(kb, "unblock_task", lambda *a, **kw: False)
    placement.kpb.reroute_placement_blocks(conn, placement.POOL)
    assert attrs.requirements(conn, tid).host == ("studio" if success else None)
    assert attrs.requirements(conn, tid).none_declared


def test_failfast(board, monkeypatch):
    from hermes_cli import kanban_placement_failfast as ff, kanban_worker_hosts as hosts

    _, conn = board
    tid = kb.create_task(conn, title="test", assignee="alpha")
    assert kb.claim_task(conn, tid)
    monkeypatch.setattr(hosts, "remote_workspace_has_content", lambda raw: False)
    monkeypatch.setattr(hosts, "is_pool_host", lambda host: True)
    assert ff.reroute_or_park(conn, tid, kb.latest_run(conn, tid).id,
                              "BROWSER_RAIL_ABSENT cap=browser-session host=ace-ai", placed_host="ace-ai") == "rerouted"
    assert [(r.value, r.source) for r in attrs.read_attrs(conn, tid, "requires")] == [
        ("browser-session", "reroute")]
    assert any(line.startswith("requires: browser-session ") for line in kb.get_task(conn, tid).body.splitlines())


def test_failure_modes(board, monkeypatch, caplog):
    _, conn = board
    tid = kb.create_task(conn, title="test", body="scope: any", assignee="alpha")
    before = kb.get_task(conn, tid).body
    conn.execute("CREATE TRIGGER fail BEFORE INSERT ON task_attrs BEGIN SELECT RAISE(ABORT,'test'); END")
    with pytest.raises(sqlite3.IntegrityError):
        kb.edit_task(conn, tid, body="host: ci-a")
    assert kb.get_task(conn, tid).body == before
    monkeypatch.setattr(record_switch, "mode", lambda name: "shadow" if name == "attrs" else "off")
    assert kb.edit_task(conn, tid, body="host: ci-b")
    assert kb.get_task(conn, tid).body == "host: ci-b" and "attrs failed" in caplog.text
    assert pairs(conn, tid) == [("scope_path", "any")]
    conn.execute("DROP TABLE task_attrs")
    with pytest.raises(records.RecordsAbsent):
        attrs.read_attrs(conn, tid)
    conn.execute("CREATE TABLE task_attrs (bad TEXT)")
    with pytest.raises(records.RecordsUnreadable):
        attrs.read_attrs(conn, tid)


def test_backfill_only_open_body_facts(board, fleet, monkeypatch):
    from hermes_cli import kanban_attr_backfill as backfill

    path, conn = board
    monkeypatch.setattr(record_switch, "mode", lambda name: "off")
    tid = kb.create_task(conn, title="open", assignee="alpha", body="requires: none")
    assert not attrs.read_attrs(conn, tid)
    conn.execute("INSERT INTO tasks(id,title,status,body,created_at) VALUES('closed','old','archived','scope: any',1)")
    conn.execute("INSERT INTO task_attrs(task_id,name,value,source,set_at) VALUES(?, 'started_by','upkeep','body',1)",
                 (tid,))
    attrs.set_attr(conn, tid, "host", "ci-a", source="reroute")
    conn.commit()
    args = ["--db", str(path)]
    assert backfill.main(args) == 0 and not pairs(conn, tid)
    assert backfill.main(args + ["--check"]) == 1
    monkeypatch.setattr(record_switch, "mode", lambda name: "shadow" if name == "attrs" else "off")
    assert backfill.main(args + ["--apply"]) == 0
    assert backfill.main(args + ["--check"]) == 0
    assert pairs(conn, tid) == [("requires", "none")] and not pairs(conn, "closed")
    monkeypatch.setattr(record_switch, "mode", lambda name: "off")
    assert backfill.main(args + ["--undo"]) == 0
    assert not pairs(conn, tid) and attrs.requirements(conn, tid).host == "ci-a"
    assert conn.execute("SELECT value FROM task_attrs WHERE task_id=? AND name='started_by' AND removed_at IS NULL",
                        (tid,)).fetchone()[0] == "upkeep"


def test_body_set_cannot_take_ownership(board):
    _, conn = board
    attrs.set_attr(conn, "t", "requires", "gpu", source="flag")
    attrs.set_attr(conn, "t", "requires", "GPU", source="body")
    attrs.sync_body(conn, "t", "")
    assert [(r.source, r.value) for r in attrs.read_attrs(conn, "t")] == [("flag", "gpu")]


def test_mixed_kinds(board):
    _, conn = board
    body = "kind: code, host, fix-round, research, multi-repo, operator, unknown"
    tid = kb.create_task(conn, title="mixed", assignee="alpha", body=body)
    assert [r.value for r in attrs.read_attrs(conn, tid, "work_kind")] == [
        "code", "host", "fix_round", "research", "multi_repo", "operator"]
    assert not kb._FACTORY_NONCODE_KIND_RE.search(body)


def test_header_before_pin(board, monkeypatch):
    from hermes_cli import kanban_worker_pool as pool

    _, conn = board
    monkeypatch.setattr(pool, "read_pool", lambda *a, **kw: pool.PoolConfig(hosts=("ace-ai",)))
    tid = kb.create_task(conn, title="headers", assignee="alpha", body="Host: example.com\nhost:ace-ai")
    assert pairs(conn, tid) == [("host", "ace-ai")]


def test_header_before_pin_without_pool(board, monkeypatch, tmp_path):
    _, conn = board
    monkeypatch.setattr(kb, "kanban_home", lambda: tmp_path)
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / "fleet-roles.json").write_text('{"hosts":{"ace-ai":{"roles":{"kanban-worker":{}}}}}')
    tid = kb.create_task(conn, title="no pool", assignee="alpha", body="Host: example.com\nhost:ace-ai")
    assert pairs(conn, tid) == [("host", "ace-ai")]


@pytest.mark.parametrize("storage", ["BLOB", "TEXT"])
def test_backfill_legacy_cell(board, fleet, storage):
    from hermes_cli import kanban_attr_backfill as backfill

    path, conn = board
    tid = kb.create_task(conn, title="legacy", assignee="alpha", body="scope: any")
    conn.execute(f"UPDATE tasks SET body=CAST(? AS {storage}) WHERE id=?", (b"\xff\xfe\nrequires: none", tid))
    conn.commit()
    args = ["--db", str(path)]
    assert backfill.main(args + ["--check"]) == 1
    assert backfill.main(args + ["--apply"]) == 0
    assert pairs(conn, tid) == [("requires", "none")]
    assert backfill.main(args + ["--check"]) == 0


def test_invalid_inputs(board):
    _, conn = board
    for name, value in (("started_by", "upkeep"), ("host", "two words"), ("requires", ""),
                        ("scope_path", "../escape"), ("repo", "bare"), ("work_kind", "unknown")):
        with pytest.raises(attrs.AttrRefused):
            attrs.set_attr(conn, "t", name, value, source="flag")
    assert not attrs.read_attrs(conn, "t")


def _shadow(monkeypatch):
    monkeypatch.setattr(record_switch, "mode", lambda name: "shadow" if name == "attrs" else "off")


def test_check_finds_what_code_without_the_projection_wrote(board, fleet, monkeypatch):
    """The precondition of every reader slice: rows alone answer wrong for these cards, and only --check says so."""
    from hermes_cli import kanban_attr_backfill as backfill

    path, conn = board
    _shadow(monkeypatch)
    edited = kb.create_task(conn, title="edited", assignee="alpha", body="host: ci-a")
    monkeypatch.setattr(record_switch, "mode", lambda name: "off")   # what such code does: the text, no row
    created = kb.create_task(conn, title="created", assignee="alpha", body="host: ci-a\nrequires: docker")
    kb.edit_task(conn, edited, body="requires: docker")
    _shadow(monkeypatch)
    assert attrs.requirements(conn, created).host is None and not attrs.requirements(conn, created).hard
    assert attrs.requirements(conn, edited).host == "ci-a"
    args = ["--db", str(path)]
    assert set(backfill.reconcile(conn)[1]) == {created, edited}
    assert backfill.main([*args, "--check"]) == 1
    assert backfill.main([*args, "--apply"]) == 0
    assert backfill.main([*args, "--check"]) == 0
    assert attrs.requirements(conn, created).host == "ci-a"
    assert attrs.requirements(conn, edited).host is None and attrs.requirements(conn, edited).hard == ("docker",)


@pytest.mark.parametrize("flag, mode", [("--apply", "shadow"), ("--undo", "off"), ("--check", "shadow")])
@pytest.mark.parametrize("wrong", ["no fleet file", "another owner", "an owner inside this home"])
def test_backfill_refuses_a_home_that_is_not_the_owners(board, fleet, monkeypatch, tmp_path, capsys, flag, mode, wrong):
    from hermes_cli import kanban_attr_backfill as backfill

    path, conn = board
    tid = kb.create_task(conn, title="x", assignee="alpha", body="requires: docker")
    attrs.remove_attr(conn, tid, "requires")
    attrs.set_attr(conn, tid, "host", "ci-a", source="body")
    before = pairs(conn, tid)
    monkeypatch.setattr(record_switch, "mode", lambda name: mode)
    if wrong == "no fleet file":
        (fleet / "fleet-roles.json").unlink()
    else:
        owner = tmp_path / "owner"
        if wrong == "an owner inside this home":   # Prism 01da822e86ff
            owner = kb.kanban_home() / "profiles" / "studio"
            (kb.kanban_home() / "config.yaml").write_text("{}")
        owner.mkdir(parents=True)
        (owner / "config.yaml").write_text("{}")
        copy = sqlite3.connect(owner / "kanban.db")
        conn.backup(copy)
        copy.close()
        path = owner / "kanban.db"
    with pytest.raises(SystemExit) as refused:
        backfill.main(["--db", str(path), flag])
    assert refused.value.code == 2
    assert "run this in the board owner's home" in capsys.readouterr().err.splitlines()[-1]
    assert pairs(conn, tid) == before
    assert backfill.main(["--db", str(path)]) == 0   # a dry run writes nothing and may look


def test_dry_run_on_a_board_from_before_the_records(board, fleet, capsys):
    """Prism 109e1f48809e."""
    from hermes_cli import kanban_attr_backfill as backfill

    path, conn = board
    tid = kb.create_task(conn, title="x", assignee="alpha", body="requires: docker")
    conn.execute("DROP TABLE task_attrs")
    conn.commit()
    args = ["--db", str(path)]
    assert backfill.main(args) == 0
    said = capsys.readouterr().out.splitlines()
    assert tid in said and "this board has no task_attrs table yet; --apply adds it" in said
    assert backfill.main([*args, "--check"]) == 1


def test_dry_run_counts_repo_words(board, capsys):
    from hermes_cli import kanban_attr_backfill as backfill

    path, conn = board
    kb.create_task(conn, title="x", assignee="alpha", body="Repo: none the")
    kb.create_task(conn, title="y", assignee="alpha", body="Repo: Org/Name")
    words = [r.value for r in attrs.attrs_from_body("Repo: none the") if r.name == "repo"]
    assert words and not any(map(attrs.is_repo, words)) and attrs.is_repo("org/name")
    assert backfill.main(["--db", str(path)]) == 0
    assert f"repo words that are not owner/name: {len(words)} on 1 cards" in capsys.readouterr().out


def test_reach_survives_a_pool_file_that_does_not_validate(board, fleet):
    """Prism 264b313acb5a: a body edit while the file is broken retired the card's reach rows."""
    from hermes_cli import kanban_worker_pool as pool

    _, conn = board
    (fleet / pool.REACH_FILE).write_text(json.dumps({"schema": 1, "aliases": ["gate-box"], "hosts": {}}))
    (fleet / pool.SIDECAR_FILE).write_text(json.dumps({"schema": "broken"}))
    assert pool.read_pool(fleet).refused == "sidecar"
    tid = kb.create_task(conn, title="x", assignee="alpha", body="reach: gate-box, ci-a, prose")
    assert attrs.requirements(conn, tid).reach == ("gate-box", "ci-a")


@pytest.mark.parametrize("readable", [True, False])
def test_backfill_reads_the_archived_text_of_a_reopened_card(board, fleet, monkeypatch, capsys, readable):
    """Prism 5e895ec6fb22: judged by its retention stub, the card lost the rows its reopening had restored."""
    from hermes_cli import kanban_attr_backfill as backfill, kanban_archive_read as archive

    path, conn = board
    _shadow(monkeypatch)
    tid = kb.create_task(conn, title="x", assignee="alpha", body="intro\nrequires: docker")
    stub = f"intro\n[retention-stub: 9 chars moved to {archive.ARCHIVE_NAME} (abc); more]"
    if readable:
        with sqlite3.connect(path.with_name(archive.ARCHIVE_NAME)) as arch:
            arch.execute("CREATE TABLE task_text (task_id TEXT, col TEXT, stub_sha256 TEXT, text TEXT)")
            arch.execute("INSERT INTO task_text VALUES (?, 'body', ?, ?)",
                         (tid, hashlib.sha256(stub.encode()).hexdigest(), kb.get_task(conn, tid).body))
        arch.close()
    conn.execute("UPDATE tasks SET body=? WHERE id=?", (stub, tid))
    conn.commit()
    args = ["--db", str(path)]
    assert backfill.main([*args, "--apply"]) == 0
    assert attrs.requirements(conn, tid).hard == ("docker",)
    assert backfill.main([*args, "--check"]) == int(not readable)
    assert (f"{tid} archived text not readable" in capsys.readouterr().out) is not readable
