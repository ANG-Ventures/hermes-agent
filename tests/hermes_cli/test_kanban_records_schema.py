"""D1 records (slice A0): pinned tables, the switch, the kernel hooks and what follows a card or a board copy."""
from __future__ import annotations

import logging
import sys
import types

import pytest

from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_records as kr
from hermes_cli import record_switch


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(kr, "_absent", set())
    return rec.isolate(tmp_path, monkeypatch)


@pytest.fixture
def writer(monkeypatch):
    """``writer(name, **hooks)``: the module a later slice will add."""
    def add(name, **hooks):
        module = types.ModuleType(f"hermes_cli.{name}")
        for hook, fn in hooks.items():
            setattr(module, hook, fn)
        monkeypatch.setitem(sys.modules, module.__name__, module)
    return add


def _insert(conn, table, **row):
    conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))


def _card_pr(conn, tid):
    _insert(conn, "card_prs", task_id=tid, repo="x/y", number=1, role="implements", source="verb", created_at=1)


def _holds(conn, tid):
    common = dict(blocks="all", cause="operator", reason="r", set_by="apollo", set_proof="operator", set_at=1)
    _insert(conn, "pr_holds", task_id=tid, **common)
    _insert(conn, "pr_holds", repo="x/y", number=1, **common)


def _count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_new_and_upgraded_board_have_the_pinned_tables(home):
    db = kb.init_db()
    with kb.connect_closing() as conn:
        assert rec.missing(conn, rec.D1_TABLES, {}) == {}
        tid = kb.create_task(conn, title="older than the records")
    rec.make_legacy(db)
    kb._INITIALIZED_PATHS.discard(str(db.resolve()))
    with kb.connect_closing() as conn:
        assert rec.missing(conn, rec.D1_TABLES, {}) == {}
        assert kb.get_task(conn, tid).title == "older than the records"


# --- switch -------------------------------------------------------------------------------------

def test_every_switch_ships_off_and_only_the_three_words_are_modes(home):
    from hermes_cli.config import _coerce_config_set_value
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    assert DEFAULT_CONFIG["records"] == {"waits": "off"}
    assert _coerce_config_set_value("records.waits", "on") == "on"   # `hermes config set` stores the word
    assert set(record_switch.modes().values()) == {"off"}
    for written, mode in (("'on'", "on"), ('"shadow"', "shadow"), ("shadow", "shadow"), ("off", "off"), ("yes", "off"),
                          ("true", "off"), ("on", "off"), ("read", "off"), ("1", "off"), ("[on]", "off")):
        (home / "config.yaml").write_text(f"# {written}\nrecords: {{waits: {written}}}\n", encoding="utf-8")
        assert record_switch.mode("waits") == mode, written
    (home / "config.yaml").write_text("records: [", encoding="utf-8")
    assert record_switch.mode("waits") == "off"


def test_a_switch_follows_the_board_owner_not_the_active_profile(home, monkeypatch):
    profile = home / "profiles" / "worker"
    profile.mkdir(parents=True)
    rec.switch(home, prs="shadow")
    rec.switch(profile, prs="on")
    monkeypatch.setenv("HERMES_HOME", str(profile))
    assert kb.kanban_home() == home and record_switch.mode("prs") == "shadow"


# --- hooks --------------------------------------------------------------------------------------

def test_with_every_switch_off_no_writer_is_looked_up_and_nothing_is_written(home, monkeypatch):
    monkeypatch.setattr(kr, "import_module", lambda name: pytest.fail(f"{name} looked up while off"))
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", body="Repo: x/y", initial_status="blocked")
        kb.add_comment(conn, tid, "ace", "hello")
        kb.edit_task(conn, tid, body="new")
        assert kb.unblock_task(conn, tid)
        assert kb.block_task(conn, tid, kind="needs_input", reason="r")
        tables = {*rec.D1_TABLES, *rec.D2_TABLES, *rec.D3_TABLES} - {"board_identity"}
        assert {t: _count(conn, t) for t in tables} == dict.fromkeys(tables, 0)
        assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name LIKE 'tasks_wait_%'").fetchone()[0] == 0


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_a_failing_writer_is_undone_in_shadow_and_fails_the_write_in_on(home, writer, mode):
    def boom(conn, task_id, kind, payload, *, event_id, run_id):
        _card_pr(conn, task_id)
        raise RuntimeError("writer fault")
    writer("kanban_records_prs", on_event=boom, on_comment=lambda *a: None)
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
        rec.switch(home, prs=mode)
        if mode == "on":
            with pytest.raises(RuntimeError, match="writer fault"):
                kb.add_comment(conn, tid, "ace", "hello")
        else:
            kb.add_comment(conn, tid, "ace", "hello")
        assert len(kb.list_comments(conn, tid)) == (0 if mode == "on" else 1)
        assert _count(conn, "card_prs") == 0


def test_a_writer_not_in_this_build_is_refused_when_on_and_reported_once_in_shadow(home, caplog):
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
        rec.switch(home, prs="shadow")
        with caplog.at_level(logging.ERROR, logger=kr.__name__):
            kb.add_comment(conn, tid, "ace", "one")
            kb.add_comment(conn, tid, "ace", "two")
        assert [r.getMessage() for r in caplog.records if "kanban_records_prs" in r.getMessage()] == [
            "kanban records: a switch is shadow but this build has no hermes_cli.kanban_records_prs; nothing is written"]
        rec.switch(home, prs="on")
        with pytest.raises(kr.WriterAbsent, match="kanban_records_prs"):
            kb.add_comment(conn, tid, "ace", "three")
        assert [c.body for c in kb.list_comments(conn, tid)] == ["one", "two"]


@pytest.fixture
def seen(home, writer):
    """Calls each hook got, against what the board stores."""
    calls: dict = {"event": [], "comment": [], "body": {}}
    writer("kanban_records_reviews", on_event=lambda c, t, kind, p, *, event_id, run_id: calls["event"].append(event_id),
           on_comment=lambda c, t, cid: calls["comment"].append(cid))
    writer("kanban_db_attrs", on_event=lambda *a, **k: None, sync_body=lambda c, t, body: calls["body"].update({t: body}))
    rec.switch(home, reviews="on", attrs="on")

    def check(conn):
        for hook, table in (("event", "task_events"), ("comment", "task_comments")):
            assert calls[hook] == [r[0] for r in conn.execute(f"SELECT id FROM {table} ORDER BY id")], hook
        assert calls["body"] == dict(tuple(r) for r in conn.execute("SELECT id, body FROM tasks"))
    return check


def test_every_stored_event_comment_and_body_reaches_its_hook(seen):
    from tests.hermes_cli.test_kanban_request_changes_coverage_journal import GOOD

    kb.init_db()
    with kb.connect_closing() as conn:
        tid, other = (kb.create_task(conn, title=t, body="old", triage=t == "a") for t in "ab")
        kb.add_comment(conn, other, "ace", "hello")
        kb.edit_task(conn, other, body="edited")
        kb._record_dispatch_collision_warning(conn, tid, [(other, ["hermes_cli/x.py"])])
        assert kb.specify_triage_task(conn, tid, title="a", body="specified", author="ace")
        third = kb.create_task(conn, title="c", triage=True)
        assert kb.triage_resolve_task(conn, third, to="todo", reason="go", actor="ace")[0]
        fourth = kb.create_task(conn, title="d", assignee="builder")
        run = kb.claim_task(conn, fourth).current_run_id
        assert kb.request_review(conn, fourth, summary="ready", reviewer="human", expected_run_id=run)
        assert kb.request_changes(conn, fourth, reason="rework", claimer="apollo", coverage=GOOD)[0]
        assert _count(conn, "task_comments") >= 6
        seen(conn)


def test_a_linear_release_in_favour_of_the_person_s_text_reaches_the_body_hook(home, seen, monkeypatch):
    from tests.hermes_cli import test_kanban_linear_transport as wire
    from hermes_cli import kanban_linear_out as lo

    monkeypatch.setattr(wire.lt, "READ_DELAYS", (0.0,))
    fake = wire.FakeLinear()
    conn = kb.connect(home / "a.db")
    transport = wire._transport(conn, fake)
    tid = kb.create_task(conn, title="alpha card", body="synthetic fixture note")
    assert lo.flush(conn, tid, transport).status == lo.CONFIRMED
    fake.person_edit(wire._rid(conn, "card", tid), description="synthetic person text")
    kb.edit_task(conn, tid, body="synthetic record green")
    assert lo.flush(conn, tid, transport).status == lo.CONFLICT
    lo.clear_conflict(conn, tid, transport, stands="person")
    assert "synthetic person text" in kb.get_task(conn, tid).body
    seen(conn)


# --- what goes with a card, and with a copy of a board --------------------------------------------

def test_deleting_a_card_deletes_its_records_and_leaves_the_pr_s(home):
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
        _card_pr(conn, tid)
        _holds(conn, tid)
        assert kb.archive_task(conn, tid) and kb.delete_archived_task(conn, tid)
        assert _count(conn, "card_prs") == 0
        assert [tuple(r) for r in conn.execute("SELECT task_id, repo FROM pr_holds")] == [(None, "x/y")]


def test_an_imported_board_is_a_new_board_that_keeps_its_cards_holds_and_claims_no_proof(home, tmp_path):
    from hermes_cli.kanban_transfer import export_board, import_board

    kb.create_board("src")
    with kb.connect_closing(board="src") as conn:
        tid = kb.create_task(conn, title="t", board="src")
        _insert(conn, "decisions", task_id=tid, kind="ruling", subject="card", value="answered", by_actor="ace",
                proof="operator", created_at=1)
        _insert(conn, "workspaces", id="ws_1", owner_task_id=tid, host="h", path="/p", kind="scratch", state="live",
                created_at=1, updated_at=1)
        _holds(conn, tid)
        source = conn.execute("SELECT board_id FROM board_identity").fetchone()[0]
    got = import_board(export_board("src", str(tmp_path / "x.tar.gz"))["archive"])
    with kb.connect_closing(board=got["board"]) as conn:
        assert conn.execute("SELECT proof FROM decisions").fetchone()[0] == "imported"
        assert _count(conn, "workspaces") == 0
        assert [tuple(r) for r in conn.execute("SELECT task_id, set_proof FROM pr_holds")] == [(tid, "imported")]
        new = conn.execute("SELECT board_id, slug, source_board_id FROM board_identity").fetchone()
        assert new[0] != source and tuple(new)[1:] == (got["board"], source)
