"""D1 records (slice A0): pinned tables, the read API and its failures, the switch, and the kernel hooks."""
from __future__ import annotations

import sqlite3

import pytest

from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import kanban_db as kb

REPO, HEAD, OTHER = "ang-ventures/hermes-agent", "a" * 40, "b" * 40


@pytest.fixture
def home(tmp_path, monkeypatch):
    return rec.isolate(tmp_path, monkeypatch)


def _insert(conn, table, **row):
    conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))


def _card_pr(conn, tid, number, role="implements"):
    _insert(conn, "card_prs", task_id=tid, repo=REPO, number=number, role=role, source="verb", created_at=1)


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


def test_a_missing_table_raises_and_never_reads_as_empty(home):
    db = kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="card")
    from hermes_cli import kanban_records as kr

    reads = [lambda: kr.prs_for_card(tid), lambda: kr.cards_for_pr(REPO, 1), lambda: kr.implementer_card(REPO, 1),
             lambda: kr.open_cycle(tid), lambda: kr.last_cycle(tid), lambda: kr.verdicts(REPO, 1, task_ids=[tid]),
             lambda: kr.active_holds(REPO, 1, HEAD, approval_kind="operator"),
             lambda: kr.decision(tid, "ruling", "card"), lambda: kr.decisions(task_id=tid),
             lambda: kr.change_of(REPO, 1, HEAD), lambda: kr.close_condition(tid), lambda: kr.links(REPO, 1)]
    assert [r() for r in reads] == [[], [], None, None, None, [], [], None, [], None, None, []]
    rec.make_legacy(db)
    for r in reads:
        with pytest.raises(kr.RecordsAbsent):
            r()
    db.unlink()
    for r in reads:
        with pytest.raises(kr.RecordsUnreadable):
            r()


def test_rows_come_back_typed_and_from_every_board(home):
    from hermes_cli import kanban_records as kr

    kb.create_board("side")
    with kb.connect_closing(board="default") as conn:
        a = kb.create_task(conn, title="A")
        _card_pr(conn, a, 7)
        _card_pr(conn, a, 8)
        for i, value in enumerate(("fixed", "reopened")):
            _insert(conn, "decisions", task_id=a, kind="finding", subject=f"k{i}", value=value, by_actor="x",
                    proof="operator", created_at=i)
        _insert(conn, "pr_verdicts", task_id=a, verdict="changes_requested", kind="operator", by_actor="x",
                proof="operator", record="{}", created_at=5)
    with kb.connect_closing(board="side") as conn:
        b = kb.create_task(conn, title="B", board="side")
        _card_pr(conn, b, 7)
    assert [(p.task_id, p.board, p.number) for p in kr.cards_for_pr(REPO.upper(), 7)] == [(a, "default", 7),
                                                                                         (b, "side", 7)]
    with pytest.raises(kr.AmbiguousOwner) as e:
        kr.implementer_card(REPO, 7)
    assert [c.task_id for c in e.value.cards] == [a, b]
    assert kr.implementer_card(REPO, 8).task_id == a
    assert kr.decision(a, "finding", "k0").value == "fixed" and kr.decision(a, "finding", "k1") is None
    assert [d.value for d in kr.decisions(task_id=a)] == ["fixed", "reopened"]
    assert kr.verdicts(REPO, 7) == [] and [v.task_id for v in kr.verdicts(REPO, 7, task_ids=[a])] == [a]


def test_a_lift_counts_for_its_head_and_a_derived_hold_passes_the_operator(home):
    from hermes_cli import kanban_records as kr

    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="held")
        _card_pr(conn, tid, 7)
        common = dict(cause="operator", reason="r", set_by="apollo", set_proof="operator", set_at=1)
        _insert(conn, "pr_holds", repo=REPO, number=7, blocks="all", lifted_at=2, lifted_head=HEAD, **common)
        _insert(conn, "pr_holds", task_id=tid, blocks="derived", **common)
    held = lambda head, kind: [h.blocks for h in kr.active_holds(REPO, 7, head, approval_kind=kind)]  # noqa: E731
    assert held(HEAD, "operator") == [] and held(HEAD, "derived") == ["derived"]
    assert held(OTHER, "operator") == ["all"] and held(OTHER, "derived") == ["all", "derived"]


def test_an_abandoned_board_without_cards_does_not_make_every_read_fail(home):
    from hermes_cli import kanban_records as kr

    kb.init_db()
    rec.make_legacy(kb.create_board("smoke") and kb.kanban_db_path("smoke"))
    assert kr.cards_for_pr(REPO, 1) == []


# --- switch -------------------------------------------------------------------------------------

def test_every_switch_ships_off_and_bad_values_read_off(home):
    from hermes_cli import record_switch
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    assert DEFAULT_CONFIG["records"] == dict.fromkeys((*record_switch.NAMES, *record_switch.PROFILE_NAMES), "off")
    assert set(record_switch.modes().values()) == {"off"}
    rec.switch(home, prs="on", waits="off", reviews="shadow", decisions="read")   # bare on / off are YAML booleans
    assert [record_switch.mode(n) for n in ("prs", "waits", "reviews", "decisions")] == ["on", "off", "shadow", "off"]
    (home / "config.yaml").write_text("records: [", encoding="utf-8")
    assert record_switch.mode("prs") == "off"


def test_a_board_record_follows_the_board_owner_and_an_agent_record_the_active_profile(home, monkeypatch):
    from hermes_cli import record_switch

    profile = home / "profiles" / "worker"
    profile.mkdir(parents=True)
    rec.switch(home, prs="shadow", lane_facts="shadow")
    rec.switch(profile, prs="on", lane_facts="on")
    read = lambda: (record_switch.mode("prs"), record_switch.mode("lane_facts"))  # noqa: E731
    assert read() == ("shadow", "shadow")            # the owner is the active profile
    monkeypatch.setenv("HERMES_HOME", str(profile))
    assert kb.kanban_home() == home
    assert read() == ("shadow", "on")
    (profile / "config.yaml").unlink()
    assert read() == ("shadow", "off")               # never inherited from the owner
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert read() == ("shadow", "shadow")


# --- hooks --------------------------------------------------------------------------------------

def _dump(conn):
    tables = [t for t in (*rec.D1_TABLES, *rec.D2_TABLES, *rec.D3_TABLES) if t != "board_identity"]
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}


def test_with_every_switch_off_no_writer_is_called(home, monkeypatch):
    from hermes_cli import kanban_records as kr

    monkeypatch.setattr(kr, "import_module", lambda name: pytest.fail(f"{name} called while off"))
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", body="Repo: x/y", initial_status="blocked", attrs=[("repo", "x/y")])
        kb.add_comment(conn, tid, "ace", "hello")
        kb.edit_task(conn, tid, body="new")
        assert kb.unblock_task(conn, tid)
        assert kb.block_task(conn, tid, kind="needs_input", reason="r", waits=["pr_merged:X/y#1"])
        assert set(_dump(conn).values()) == {0}
        assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name LIKE 'tasks_wait_%'").fetchone()[0] == 0
        # what a caller declared is on the event whatever the switch says, so the writer can backfill it
        payload = [e.payload for e in kb.list_events(conn, tid) if e.kind in ("created", "blocked")]
        assert payload[0]["attrs"] == [["repo", "x/y"]] and payload[-1]["waits"] == [["pr_merged", "x/y#1"]]


def test_a_malformed_wait_or_attribute_refuses_before_anything_is_written(home):
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
        for bad in ("nonsense:x", "pr_merged:12", "start_hold:x", "time:2027-01-01"):
            with pytest.raises(ValueError):
                kb.block_task(conn, tid, kind="needs_input", reason="r", waits=[bad])
        with pytest.raises(ValueError):
            kb.create_task(conn, title="u", attrs=[("colour", "red")])
        assert kb.get_task(conn, tid).status == "ready"
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_a_failing_writer_is_undone_in_shadow_and_fails_the_write_in_on(home, monkeypatch, mode):
    from hermes_cli import kanban_records_prs

    def boom(conn, task_id, kind, payload, *, event_id, run_id):
        _card_pr(conn, task_id, 1)
        raise RuntimeError("writer fault")
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
        monkeypatch.setattr(kanban_records_prs, "on_event", boom)
        rec.switch(home, prs=mode)
        if mode == "on":
            with pytest.raises(RuntimeError, match="writer fault"):
                kb.add_comment(conn, tid, "ace", "hello")
        else:
            kb.add_comment(conn, tid, "ace", "hello")
        assert len(kb.list_comments(conn, tid)) == (0 if mode == "on" else 1)
        assert conn.execute("SELECT COUNT(*) FROM card_prs").fetchone()[0] == 0


def test_deleting_a_card_deletes_its_records(home):
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
        _card_pr(conn, tid, 1)
        assert kb.archive_task(conn, tid) and kb.delete_archived_task(conn, tid)
        assert conn.execute("SELECT COUNT(*) FROM card_prs").fetchone()[0] == 0


def test_an_imported_board_is_a_new_board_and_its_rows_claim_no_proof(home, tmp_path):
    from hermes_cli.kanban_transfer import export_board, import_board

    kb.create_board("src")
    with kb.connect_closing(board="src") as conn:
        tid = kb.create_task(conn, title="t", board="src")
        _insert(conn, "decisions", task_id=tid, kind="ruling", subject="card", value="answered", by_actor="ace",
                proof="operator", created_at=1)
        _insert(conn, "workspaces", id="ws_1", owner_task_id=tid, host="h", path="/p", kind="scratch", state="live",
                created_at=1, updated_at=1)
        source = conn.execute("SELECT board_id FROM board_identity").fetchone()[0]
    got = import_board(export_board("src", str(tmp_path / "x.tar.gz"))["archive"])
    with kb.connect_closing(board=got["board"]) as conn:
        assert conn.execute("SELECT proof FROM decisions").fetchone()[0] == "imported"
        assert conn.execute("SELECT COUNT(*) FROM workspaces").fetchone()[0] == 0
        new = conn.execute("SELECT board_id, slug, source_board_id FROM board_identity").fetchone()
        assert new[0] != source and tuple(new)[1:] == (got["board"], source)


def test_cli_lists_switches_and_boards_without_the_tables(home, capsys):
    from hermes_cli.kanban import run_slash

    db = kb.init_db()
    with kb.connect_closing() as conn:
        kb.create_task(conn, title="card")
    assert '"prs": "off"' in run_slash("--board default records modes")
    kb.create_board("old")
    with kb.connect_closing(board="old") as conn:
        kb.create_task(conn, title="card", board="old")
    assert run_slash("--board default records check").strip() == "{}"
    rec.make_legacy(kb.kanban_db_path("old"))
    assert '"old"' in run_slash("--board default records check")
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1


def test_cli_check_reports_the_selected_board_and_does_not_migrate_it(home):
    import json

    from tests.hermes_cli.test_kanban_linear_w5 import cli
    from hermes_cli.kanban_records_schema import CARD_TABLES

    db = kb.init_db()
    with kb.connect_closing() as conn:
        kb.create_task(conn, title="card")
    rec.make_legacy(db)
    kb._INITIALIZED_PATHS.discard(str(db.resolve()))

    def schema():
        conn = sqlite3.connect(db)
        try:
            return conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()
        finally:
            conn.close()
    before = schema()
    got = cli("records", "check")
    assert got["exit"] == 1 and json.loads(got["stdout"]) == {"default": sorted(CARD_TABLES)}
    assert schema() == before
