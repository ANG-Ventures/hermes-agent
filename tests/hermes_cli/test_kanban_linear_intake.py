"""Linear native intake (t_581c5b62): one local triage card per provider issue.

Offline only: file-backed disposable boards under ``tmp_path``, no network, no real board.

The first two tests characterize the EXISTING ``create_task(idempotency_key=...)`` path, whose
semantics this card must not change: its lookup excludes archived rows and runs before the insert
transaction, so a replay after archive and two racing connections each mint a card. The adapter
tests below prove :mod:`hermes_cli.kanban_linear_intake` holds one card per issue through both.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb

ISSUE_A = "0f1e2d3c-4b5a-4968-8776-655443322110"
ISSUE_B = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT"):
        monkeypatch.delenv(var, raising=False)
    db = home / "kanban-linear-intake-test.db"
    kb.init_db(db)
    return db


def _count(db: Path, sql: str, args=()) -> int:
    c = sqlite3.connect(str(db))
    try:
        return int(c.execute(sql, args).fetchone()[0])
    finally:
        c.close()


def _tasks(db: Path) -> int:
    return _count(db, "SELECT COUNT(*) FROM tasks")


# ---------------------------------------------------------------------------
# Old path (characterization: these are the defects the adapter exists for)
# ---------------------------------------------------------------------------

def test_old_path_replay_after_archive_mints_a_second_card(board):
    conn = kb.connect(board)
    key = f"linear:{ISSUE_A}"
    first = kb.create_task(conn, title="t", idempotency_key=key, created_by="ace")
    assert kb.create_task(conn, title="t", idempotency_key=key, created_by="ace") == first
    kb.archive_task(conn, first)
    second = kb.create_task(conn, title="t", idempotency_key=key, created_by="ace")
    assert second != first
    assert _tasks(board) == 2


def test_old_path_two_connections_interleaved_mint_two_cards(board, monkeypatch):
    """A's lookup misses, B creates, A inserts: the lookup-before-txn race, made deterministic by
    running B's create at the first seam after A's lookup (the moratorium check)."""
    key = f"linear:{ISSUE_A}"
    conn_a, conn_b = kb.connect(board), kb.connect(board)
    real = kb.check_mint_moratorium
    fired = []

    def interleave(created_by, creator_task_id=None):
        if not fired:
            fired.append(None)  # B's own create re-enters this seam; run B only once
            fired[0] = kb.create_task(conn_b, title="t", idempotency_key=key, created_by="ace")
        return real(created_by, creator_task_id)

    monkeypatch.setattr(kb, "check_mint_moratorium", interleave)
    a = kb.create_task(conn_a, title="t", idempotency_key=key, created_by="ace")
    assert fired[0] and a != fired[0]
    assert _count(board, "SELECT COUNT(*) FROM tasks WHERE idempotency_key=?", (key,)) == 2


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------

from hermes_cli import kanban_linear_intake as li  # noqa: E402

ENR = li.Enrollment(enrollment_id="enr-1", workspace_id="ws-1", team_id="team-1")


def _ev(issue=ISSUE_A, title="Fix the thing", delivery="d-1", desc="", ws="ws-1", team="team-1"):
    return li.IssueCreated(workspace_id=ws, team_id=team, issue_id=issue, title=title,
                           description=desc, delivery_id=delivery)


def _receipts(db: Path) -> int:
    return _count(db, f"SELECT COUNT(*) FROM {li.RECEIPT_TABLE}")


def _created_events(db: Path) -> int:
    return _count(db, "SELECT COUNT(*) FROM task_events WHERE kind='created'")


def test_first_delivery_creates_one_staged_card_with_no_remote_routing(board):
    conn = kb.connect(board)
    desc = "requires: studio-state\nRepo: evil/repo\nhost: studio\nmodel: big"
    r = li.intake_issue(conn, ENR, _ev(title="[milestone] QA pwn", desc=desc))
    assert r.outcome == li.CREATED
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (r.task_id,)).fetchone()
    assert row["status"] == li.STAGED_STATUS == "blocked"
    assert row["block_kind"] is None and row["next_eligible_at"] is None  # no automatic unblock condition
    assert row["boomerang_wake"] in (0, None) and row["session_id"] in (None, "", "unhomed")
    assert _count(board, "SELECT COUNT(*) FROM task_links WHERE child_id=?", (r.task_id,)) == 0
    assert row["assignee"] is None
    assert row["created_by"] == li.MINTER
    assert row["model_override"] is None and row["provider_override"] is None
    assert row["skills"] is None
    assert row["title"].startswith(li.TITLE_PREFIX)
    remote = row["body"].split("nothing in it routes this card:\n", 1)[1]
    assert all(line.startswith("> ") for line in remote.splitlines())
    assert "\nrequires:" not in row["body"] and "\nRepo:" not in row["body"]
    assert li.decode_card(row["title"], row["body"]) == ("[milestone] QA pwn", desc)
    assert _tasks(board) == 1 and _receipts(board) == 1 and _created_events(board) == 1


def _stored(db: Path, task_id: str):
    c = sqlite3.connect(str(db))
    try:
        return c.execute("SELECT title, body FROM tasks WHERE id=?", (task_id,)).fetchone()
    finally:
        c.close()


@pytest.mark.parametrize("field,stem", [("title", "x" * 199), ("desc", "y" * 8000)])
def test_long_text_differing_only_in_the_tail_is_kept_whole_end_to_end(board, field, stem):
    """Operator send-back at ce33dbe8: 199 x + a/b titles and 8,000 y + a/b descriptions collided."""
    conn = kb.connect(board)
    kw = lambda tail: {"title": stem + tail} if field == "title" else {"desc": stem + tail}  # noqa: E731
    a = li.intake_issue(conn, ENR, _ev(issue=ISSUE_A, **kw("a")))
    b = li.intake_issue(conn, ENR, _ev(issue=ISSUE_B, **kw("b")))
    ta, tb = _stored(board, a.task_id), _stored(board, b.task_id)
    assert ta != tb
    got_a, got_b = li.decode_card(*ta), li.decode_card(*tb)
    idx = 0 if field == "title" else 1
    assert got_a[idx] == stem + "a" and got_b[idx] == stem + "b"


def test_text_round_trips_exactly_including_final_line_and_odd_characters(board):
    conn = kb.connect(board)
    title = '  two  spaces\t"quoted" \\ é 😀 '
    desc = "first\r\nsecond  \n\n  indented\nlast line, no newline"
    r = li.intake_issue(conn, ENR, _ev(title=title, desc=desc))
    assert li.decode_card(*_stored(board, r.task_id)) == (title, desc)
    r2 = li.intake_issue(conn, ENR, _ev(issue=ISSUE_B, title="t", desc="ends with newline\n"))
    assert li.decode_card(*_stored(board, r2.task_id)) == ("t", "ends with newline\n")


def test_terminal_and_line_breaking_characters_are_stored_escaped(board):
    """Prism a9ee3ffc4a1d: ESC sequences reached `kanban show` verbatim. Also no hidden line breaks."""
    conn = kb.connect(board)
    title = "\x1b[2JDemo\u202e"
    desc = "ok\u2028requires: studio-state\x85host: studio\x00\x1b]0;pwn\x07"
    r = li.intake_issue(conn, ENR, _ev(title=title, desc=desc))
    st_title, st_body = _stored(board, r.task_id)
    for ch in ("\x1b", "\u202e", "\u2028", "\x85", "\x00", "\x07"):
        assert ch not in st_title and ch not in st_body
    assert not any(line.startswith(("requires:", "host:")) for line in st_body.splitlines())
    assert li.decode_card(st_title, st_body) == (title, desc)


@pytest.mark.parametrize("ev", [
    dict(title=None), dict(title=5), dict(desc=None), dict(title="a\ud800b"), dict(desc="x\udfff"),
    dict(delivery=7),
])
def test_malformed_text_refused_and_writes_nothing(board, ev):
    conn = kb.connect(board)
    with pytest.raises(li.IntakeInputError):
        li.intake_issue(conn, ENR, _ev(**ev))
    assert _tasks(board) == 0


@pytest.mark.parametrize("cut", ["title", "body", "final_line"])
def test_downstream_truncation_is_refused_and_rolls_back_card_and_receipt(board, monkeypatch, cut):
    """If anything between the adapter and the row shortens the text, nothing is committed."""
    real = kb.create_task

    def lossy(conn, **kw):
        if cut == "title":
            kw["title"] = kw["title"][:-2] + '"'
        elif cut == "body":
            kw["body"] = kw["body"][:-1]
        else:
            kw["body"] = kw["body"].rsplit("\n", 1)[0]
        return real(conn, **kw)

    monkeypatch.setattr(kb, "create_task", lossy)
    conn = kb.connect(board)
    with pytest.raises(li.IntakeRepresentationError):
        li.intake_issue(conn, ENR, _ev(title="Fix the thing", desc="line one\nline two"))
    assert _tasks(board) == 0 and _created_events(board) == 0
    assert _count(board, "SELECT COUNT(*) FROM sqlite_master WHERE name=?", (li.RECEIPT_TABLE,)) == 0 \
        or _receipts(board) == 0
    monkeypatch.setattr(kb, "create_task", real)
    assert li.intake_issue(conn, ENR, _ev(title="Fix the thing", desc="line one\nline two")).outcome == li.CREATED


def test_ambient_board_project_is_not_inherited(board, tmp_path, monkeypatch):
    """Prism 9605e206bec9: create_task read the AMBIENT board's project when none was named."""
    from hermes_cli import projects_db as pdb
    (tmp_path / "repo-a").mkdir()
    with pdb.connect_closing() as pconn:
        proj = pdb.create_project(pconn, name="Ambient", primary_path=str(tmp_path / "repo-a"))
    kb.write_board_metadata("default", project_id=proj)
    assert kb._board_meta_for(None).get("project_id") == proj  # the ambient board really is scoped
    conn = kb.connect(board)
    r = li.intake_issue(conn, ENR, _ev())
    row = conn.execute("SELECT project_id, workspace_kind FROM tasks WHERE id=?", (r.task_id,)).fetchone()
    assert not row["project_id"] and row["workspace_kind"] == "scratch"


def test_decode_rejects_a_card_that_is_not_a_complete_encoding():
    with pytest.raises(li.IntakeRepresentationError):
        li.decode_card("Linear intake: \"a\"", "no header")
    with pytest.raises(li.IntakeRepresentationError):
        li.decode_card("Linear intake: \"a\"", li._DESC_HEADER.format(n=2) + "\n> \"only one\"")
    with pytest.raises(li.IntakeRepresentationError):
        li.decode_card("other: \"a\"", li._DESC_HEADER.format(n=0))


def test_replay_under_new_delivery_id_and_changed_title_returns_same_card(board):
    conn = kb.connect(board)
    first = li.intake_issue(conn, ENR, _ev(delivery="d-1", title="A"))
    again = li.intake_issue(conn, ENR, _ev(delivery="d-2", title="A, edited"))
    assert again == li.IntakeResult(li.EXISTING, first.task_id)
    assert _tasks(board) == 1 and _receipts(board) == 1 and _created_events(board) == 1


def test_same_title_different_issues_get_two_cards(board):
    conn = kb.connect(board)
    a = li.intake_issue(conn, ENR, _ev(issue=ISSUE_A, title="Same"))
    b = li.intake_issue(conn, ENR, _ev(issue=ISSUE_B, title="Same"))
    assert a.outcome == b.outcome == li.CREATED and a.task_id != b.task_id
    assert _tasks(board) == 2 and _receipts(board) == 2


def test_issue_uuid_case_is_one_identity(board):
    conn = kb.connect(board)
    a = li.intake_issue(conn, ENR, _ev(issue=ISSUE_A))
    b = li.intake_issue(conn, ENR, _ev(issue=ISSUE_A.upper()))
    assert b == li.IntakeResult(li.EXISTING, a.task_id)


def test_replay_after_archive_returns_archived_card_not_a_new_one(board):
    conn = kb.connect(board)
    first = li.intake_issue(conn, ENR, _ev())
    assert kb.archive_task(conn, first.task_id)
    again = li.intake_issue(conn, ENR, _ev(delivery="d-9"))
    assert again == li.IntakeResult(li.EXISTING, first.task_id)
    assert _tasks(board) == 1 and _created_events(board) == 1


def test_replay_after_purge_is_held_never_recreated(board):
    conn = kb.connect(board)
    first = li.intake_issue(conn, ENR, _ev())
    assert kb.delete_task(conn, first.task_id)
    again = li.intake_issue(conn, ENR, _ev(delivery="d-3"))
    assert again == li.IntakeResult(li.HELD, first.task_id, "receipt_tombstoned")  # the delete left a tombstone
    assert _tasks(board) == 0 and _receipts(board) == 1


@pytest.mark.parametrize("ws,team", [("ws-2", "team-1"), ("ws-1", "team-2")])
def test_foreign_scope_refused_and_writes_nothing(board, ws, team):
    conn = kb.connect(board)
    with pytest.raises(li.IntakeScopeError):
        li.intake_issue(conn, ENR, _ev(ws=ws, team=team))
    assert _tasks(board) == 0


@pytest.mark.parametrize("enr,issue", [
    (li.Enrollment("", "ws-1", "team-1"), ISSUE_A),
    (li.Enrollment(5, "ws-1", "team-1"), ISSUE_A),
    (li.Enrollment("enr-1", "ws-1", "team-1"), "ENG-123"),
])
def test_malformed_enrollment_or_display_key_refused(board, enr, issue):
    conn = kb.connect(board)
    ev = _ev(issue=issue, ws=enr.workspace_id, team=enr.team_id)
    with pytest.raises(li.IntakeScopeError):
        li.intake_issue(conn, enr, ev)
    assert _tasks(board) == 0


def test_other_enrollment_same_issue_is_a_separate_receipt(board):
    conn = kb.connect(board)
    a = li.intake_issue(conn, ENR, _ev())
    other = li.Enrollment("enr-2", "ws-1", "team-1")
    b = li.intake_issue(conn, other, _ev())
    assert a.task_id != b.task_id and _receipts(board) == 2


def test_crash_between_create_and_receipt_rolls_back_both_then_retry_creates_once(board, monkeypatch):
    conn = kb.connect(board)
    real = li._insert_receipt

    def boom(*a, **k):
        raise RuntimeError("crash before receipt")

    monkeypatch.setattr(li, "_insert_receipt", boom)
    with pytest.raises(RuntimeError):
        li.intake_issue(conn, ENR, _ev())
    assert _tasks(board) == 0 and _created_events(board) == 0
    monkeypatch.setattr(li, "_insert_receipt", real)
    r = li.intake_issue(conn, ENR, _ev(delivery="d-retry"))
    assert r.outcome == li.CREATED
    assert _tasks(board) == 1 and _receipts(board) == 1 and _created_events(board) == 1


def test_mint_moratorium_still_refuses_intake_and_writes_nothing(board, monkeypatch):
    """Mint policy is not bypassed: the real moratorium flag refuses the minter once it is on the deny list
    (t_74e34bfc: the moratorium refuses listed creators only)."""
    monkeypatch.setattr(kb, "mint_moratorium_denied_creators", lambda: (li.MINTER,))
    assert kb.mint_cap_applies(li.MINTER)
    flag = kb.mint_moratorium_flag()
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.write_text("test")
    conn = kb.connect(board)
    with pytest.raises(kb.MintMoratoriumError):
        li.intake_issue(conn, ENR, _ev())
    assert _tasks(board) == 0
    flag.unlink()
    assert li.intake_issue(conn, ENR, _ev()).outcome == li.CREATED


def _race(board, monkeypatch, n=2):
    real = kb.check_mint_moratorium
    barrier = threading.Barrier(n)

    def slow(created_by, creator_task_id=None):
        time.sleep(0.2)  # widen the window between lookup and insert
        return real(created_by, creator_task_id)

    monkeypatch.setattr(kb, "check_mint_moratorium", slow)
    results, errors = [], []

    def go(i):
        c = kb.connect(board)
        try:
            barrier.wait()
            results.append(li.intake_issue(c, ENR, _ev(delivery=f"d-{i}", title=f"t{i}")))
        except Exception as exc:  # pragma: no cover - surfaced by the assert
            errors.append(exc)
        finally:
            c.close()

    threads = [threading.Thread(target=go, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    return results, errors


def test_two_independent_connections_racing_mint_exactly_one_card(board, monkeypatch):
    results, errors = _race(board, monkeypatch, n=2)
    assert not errors, errors
    assert sorted(r.outcome for r in results) == [li.CREATED, li.EXISTING]
    assert len({r.task_id for r in results}) == 1
    assert _tasks(board) == 1 and _receipts(board) == 1 and _created_events(board) == 1


def test_old_idempotency_semantics_unchanged_by_adapter(board):
    """The adapter writes its own table; the plain keyed create still skips archived rows."""
    conn = kb.connect(board)
    li.intake_issue(conn, ENR, _ev())
    first = kb.create_task(conn, title="t", idempotency_key="k", created_by="ace")
    kb.archive_task(conn, first)
    assert kb.create_task(conn, title="t", idempotency_key="k", created_by="ace") != first


def test_receipt_key_is_unique_at_the_schema(board):
    """Second line of defence behind the write lock: the DB itself refuses a second receipt for one issue."""
    conn = kb.connect(board)
    r = li.intake_issue(conn, ENR, _ev())
    with pytest.raises(sqlite3.IntegrityError):
        with conn:
            li._insert_receipt(conn, ENR, ISSUE_A, r.task_id + "x", _ev(delivery="d-dup"))
    assert _receipts(board) == 1


def _rewrite(db: Path, task_id: str, title: str, body: str) -> None:
    c = sqlite3.connect(str(db))
    try:
        with c:
            c.execute("UPDATE tasks SET title=?, body=? WHERE id=?", (title, body, task_id))
    finally:
        c.close()


def test_original_text_survives_triage_rewrite_and_replay(board):
    """Prism 0f73113be20a: a later rewrite of title/body (triage) leaves the verified issue text in the receipt."""
    conn = kb.connect(board)
    desc = "y" * 8001
    r = li.intake_issue(conn, ENR, _ev(title="Fix the thing", desc=desc))
    _rewrite(board, r.task_id, "Fix", "Summary")
    with pytest.raises(li.IntakeRepresentationError):
        li.decode_card(*_stored(board, r.task_id))
    again = li.intake_issue(conn, ENR, _ev(title="Fix the thing", desc=desc, delivery="d-2"))
    assert again.outcome == li.EXISTING and again.task_id == r.task_id
    assert tuple(_stored(board, r.task_id)) == ("Fix", "Summary")  # replay never overwrites the newer card text
    assert li.original_text(conn, ENR, ISSUE_A.upper()) == ("Fix the thing", desc)
    assert li.original_text(conn, ENR, ISSUE_B) is None


# ---------------------------------------------------------------------------
# Round 4 (operator send-back at fafe8add)
# ---------------------------------------------------------------------------

@pytest.fixture
def default_board(tmp_path, monkeypatch):
    """The DEFAULT board of a disposable HERMES_HOME: the one the decomposer and dispatcher sweep."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT"):
        monkeypatch.delenv(var, raising=False)
    kb.init_db()
    return home


def test_staged_intake_is_not_reached_by_decompose_recompute_or_dispatch(default_board, monkeypatch):
    """Prism e88230d0856b: triage cards go to the auxiliary model. A staged intake card must reach no model, mint no
    child, get no wake and no spawn, while an ordinary triage card on the same board IS picked (the spies work)."""
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_decompose as decomp
    from hermes_cli import kanban_db_dispatch as kbd

    model_calls, spawned = [], []

    def model_spy(*a, **k):
        model_calls.append(k.get("messages") or a)
        raise RuntimeError("spy: no model in tests")

    monkeypatch.setattr("agent.auxiliary_client.call_llm", model_spy)
    with kbc.connect_closing() as conn:
        staged = li.intake_issue(conn, ENR, _ev(title="Update the README", desc="Fix the example")).task_id
        control = kb.create_task(conn, title="control triage card", triage=True, created_by="ace")
        ready_control = kb.create_task(conn, title="control ready card", assignee="alice", created_by="ace")
        before = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]

    # The gateway's auto-decompose sweep: list_triage_ids then decompose_task per id.
    swept = decomp.list_triage_ids()
    for tid in swept:
        decomp.decompose_task(tid)
    assert swept == [control]
    assert len(model_calls) == 1 and "Update the README" not in repr(model_calls)

    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: (lambda name: name == "alice"))

    def spawn_spy(task, *a, **k):
        spawned.append(task.id)
        return 4242

    with kbc.connect_closing() as conn:
        kb.recompute_ready(conn)
        kbd.dispatch_once(conn, spawn_fn=spawn_spy, default_assignee="alice", reconcile_orphans=False)
        row = conn.execute("SELECT status, assignee, block_kind FROM tasks WHERE id=?", (staged,)).fetchone()
        assert tuple(row) == (li.STAGED_STATUS, None, None)
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == before  # no child minted
        assert conn.execute("SELECT COUNT(*) FROM task_links WHERE parent_id=? OR child_id=?",
                            (staged, staged)).fetchone()[0] == 0
        kinds = {r[0] for r in conn.execute("SELECT kind FROM task_events WHERE task_id=?", (staged,))}
        assert kinds <= {"created", "blocked"}, kinds  # no wake, claim, spawn or promotion event
        assert conn.execute("SELECT COUNT(*) FROM task_runs WHERE task_id=?", (staged,)).fetchone()[0] == 0
    assert staged not in spawned
    assert ready_control in spawned  # the spawn spy is live


def _dump(db: Path) -> str:
    c = sqlite3.connect(str(db))
    try:
        return "\n".join(c.iterdump())
    finally:
        c.close()


@pytest.mark.parametrize("path", ["delete_task", "archive_then_delete_archived"])
def test_permanent_delete_scrubs_receipt_text_and_replay_is_held(board, path):
    """Prism 46ec0a9f49a1: the purged card's text stayed readable in the receipt."""
    conn = kb.connect(board)
    secret = "private customer notes"
    r = li.intake_issue(conn, ENR, _ev(title="secret title", desc=secret, delivery="d-secret"))
    assert kb.archive_task(conn, r.task_id)
    assert li.original_text(conn, ENR, ISSUE_A) == ("secret title", secret)  # kept while archived
    if path == "delete_task":
        assert kb.delete_task(conn, r.task_id)
    else:
        assert kb.delete_archived_task(conn, r.task_id)
    assert li.original_text(conn, ENR, ISSUE_A) is None
    row = conn.execute("SELECT task_id, remote_title, remote_description, first_delivery_id, purged_at "
                       "FROM linear_intake_receipts").fetchone()
    assert row[0] == r.task_id and row[1] is None and row[2] is None and row[3] is None and row[4]
    dump = _dump(board)
    assert secret not in dump and "secret title" not in dump and "d-secret" not in dump
    again = li.intake_issue(conn, ENR, _ev(title="secret title", desc=secret, delivery="d-4"))
    assert again == li.IntakeResult(li.HELD, r.task_id, "receipt_tombstoned")
    assert _tasks(board) == 0 and _receipts(board) == 1
    assert secret not in _dump(board)  # a held replay writes nothing back


def test_rolled_back_delete_keeps_card_and_receipt_text(board, monkeypatch):
    conn = kb.connect(board)
    r = li.intake_issue(conn, ENR, _ev(title="keep", desc="kept text"))

    def boom(*a, **k):
        raise RuntimeError("crash after DELETE FROM tasks")

    monkeypatch.setattr(kb, "_delete_task_relations", boom)
    with pytest.raises(RuntimeError):
        kb.delete_task(conn, r.task_id)
    assert _tasks(board) == 1
    assert li.original_text(conn, ENR, ISSUE_A) == ("keep", "kept text")
    assert conn.execute("SELECT purged_at FROM linear_intake_receipts").fetchone()[0] is None


def test_scrub_trigger_exists_only_on_boards_that_ran_intake(board, tmp_path):
    other = tmp_path / ".hermes" / "kanban-no-intake.db"
    kb.init_db(other)
    q = "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name LIKE 'linear_intake_%'"
    assert _count(other, q) == 0 and _count(board, q) == 0
    li.intake_issue(kb.connect(board), ENR, _ev())
    assert _count(board, q) == 1 and _count(other, q) == 0


@pytest.mark.parametrize("field,value", [
    ("enrollment_id", "prod\n"), ("workspace_id", "ws-1\n"), ("team_id", "team-1\n"), ("enrollment_id", "a b"),
])
def test_scope_with_trailing_newline_or_space_is_refused(board, field, value):
    """Prism 53aa537d5cc8: ``$`` matched before a final newline, so "prod\n" passed as a second identity."""
    conn = kb.connect(board)
    kw = {"enrollment_id": "enr-1", "workspace_id": "ws-1", "team_id": "team-1", field: value}
    enr = li.Enrollment(**kw)
    with pytest.raises(li.IntakeScopeError):
        li.intake_issue(conn, enr, _ev(ws=enr.workspace_id, team=enr.team_id))
    assert _tasks(board) == 0


def test_issue_uuid_with_embedded_newline_is_refused(board):
    with pytest.raises(li.IntakeScopeError):
        li.intake_issue(kb.connect(board), ENR, _ev(issue=ISSUE_A + "\nx"))


def test_delivery_id_with_lone_surrogate_refused_on_first_intake_and_on_replay(board):
    """Prism 6e434f76c524: first intake died in the SQLite bind, replay returned EXISTING."""
    conn = kb.connect(board)
    with pytest.raises(li.IntakeInputError):
        li.intake_issue(conn, ENR, _ev(delivery="d-\ud800"))
    assert _tasks(board) == 0
    li.intake_issue(conn, ENR, _ev(delivery="d-1"))
    with pytest.raises(li.IntakeInputError):
        li.intake_issue(conn, ENR, _ev(delivery="d-\udfff"))


def test_original_text_is_none_when_the_board_never_ran_intake(board):
    """Prism e12ac288c1c7 (1/3): a missing receipt table is "no receipt", not an error."""
    reader = sqlite3.connect(str(board))
    try:
        assert li.original_text(reader, ENR, ISSUE_A) is None
    finally:
        reader.close()


class _LockedReceiptRead:
    """Real connection; the receipt read (and only it) raises a real ``database is locked``.

    Deterministic stand-in for a held writer lock: a WAL board lets readers through a writer's lock, so a second
    connection cannot reliably provoke this on every runner (it did not on CI at 983f798a)."""

    def __init__(self, conn):
        self._conn = conn
        self.receipt_reads = 0

    def execute(self, sql, *args):
        if "FROM linear_intake_receipts" in sql:
            self.receipt_reads += 1
            raise sqlite3.OperationalError("database is locked")
        return self._conn.execute(sql, *args)


def test_original_text_propagates_a_lock_on_the_receipt_read(board):
    """Prism e12ac288c1c7 (2/3): every OperationalError read as "no receipt"."""
    li.intake_issue(kb.connect(board), ENR, _ev())
    real = sqlite3.connect(str(board))
    try:
        locked = _LockedReceiptRead(real)
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            li.original_text(locked, ENR, ISSUE_A)
        assert locked.receipt_reads == 1  # the fault hit the receipt read, past the table-exists check
    finally:
        real.close()


def test_original_text_propagates_a_real_rollback_journal_lock(board):
    """Prism e12ac288c1c7 (2b/3): a real held lock, verified held before the assertion.

    The board is switched to a rollback journal with every setup handle closed, because under WAL a writer's
    EXCLUSIVE lock does not block readers (the CI failure at 983f798a)."""
    setup = kb.connect(board)
    li.intake_issue(setup, ENR, _ev())
    setup.close()
    c = sqlite3.connect(str(board))
    try:
        # Start from WAL whatever this runner's default is (CI boards are WAL, some pool hosts are not) ...
        assert c.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        # ... then leave it, which needs every other handle closed.
        assert c.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    finally:
        c.close()
    locker = sqlite3.connect(str(board), timeout=0, isolation_level=None)
    reader = sqlite3.connect(str(board), timeout=0)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        probe = sqlite3.connect(str(board), timeout=0)
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                probe.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()  # the lock is real and held
        finally:
            probe.close()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            li.original_text(reader, ENR, ISSUE_A)
        locker.execute("ROLLBACK")
        assert li.original_text(reader, ENR, ISSUE_A) == ("Fix the thing", "")
    finally:
        if locker.in_transaction:
            locker.execute("ROLLBACK")
        locker.close()
        reader.close()


def test_original_text_reads_the_receipt_once_present(board):
    """Prism e12ac288c1c7 (3/3): the same reader returns the text when nothing is in the way."""
    li.intake_issue(kb.connect(board), ENR, _ev())
    reader = sqlite3.connect(str(board))
    try:
        assert li.original_text(reader, ENR, ISSUE_A) == ("Fix the thing", "")
    finally:
        reader.close()
