"""What a board write looks up or loads before it takes the write lock, not under it (t_de07374d)."""
import os
import sqlite3
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_notify as kbn
from hermes_cli import kanban_identity, kanban_journal, kanban_ruling_citation, kanban_swarm, model_policy


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with kbc.connect_closing() as conn:
        yield conn


def _lock_is_free():
    other = sqlite3.connect(kb.kanban_db_path(), isolation_level=None, timeout=0)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.execute("ROLLBACK")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        other.close()


@pytest.fixture
def cron_script(conn, tmp_path, monkeypatch):
    """This process is a scheduled script. ``ledger``: was the lock free at each read of the cron ledger, whose module
    is imported just before? ``checker``: at each load of the citation checker?"""
    import cron.executions

    seen = SimpleNamespace(ledger=[], checker=[])
    monkeypatch.setenv(kanban_identity.CRON_JOB_ID_ENV, "job")
    monkeypatch.setenv(kanban_identity.CRON_SCRIPT_RUN_TOKEN_ENV, "token")
    monkeypatch.setattr(cron.executions, "find_script_receipt", lambda *_a, **_kw: seen.ledger.append(_lock_is_free()))
    lint = tmp_path / "scripts/lints/ruling-citation-lint.py"
    lint.parent.mkdir(parents=True)
    lint.write_text("from hermes_cli import kanban_ruling_citation as rc\nrc.loads.append(rc.lock_is_free())\n"
                    "def check_fields(fields, _cites):\n"
                    "    return next((\"BLOCKED\" for _, text in fields if \"uncited\" in text), None)\n")
    monkeypatch.setattr(kanban_ruling_citation, "_fleet_root", lambda: tmp_path)
    monkeypatch.setattr(kanban_ruling_citation, "loads", seen.checker, raising=False)
    monkeypatch.setattr(kanban_ruling_citation, "lock_is_free", _lock_is_free, raising=False)
    return seen


def _in_review(conn):
    card = kb.create_task(conn, title="card", assignee="alpha", session_id="20260922_000000_home")
    run = kb.claim_task(conn, card, claimer="alpha:1")
    assert kb.request_review(conn, card, summary="ready", reviewer="human", expected_run_id=run.current_run_id)
    return card


def _taken_over(reason="home is gone"):
    return kb.mutation_actor(session_ids=("20260922_111111_other",), profile="apollo", foreign_ok=reason)


def test_a_send_back_from_another_session_loads_for_its_comment_before_the_lock(conn, cron_script):
    card = _in_review(conn)
    cron_script.ledger.clear(), cron_script.checker.clear()
    with _taken_over():
        assert kb.request_changes(conn, card, reason="rework", claimer="beta", operator="Apollo: rebase first")[0]
    assert cron_script.ledger[0] is True
    assert cron_script.checker and all(cron_script.checker)
    assert any(c.body.startswith("takeover:") for c in kb.list_comments(conn, card))


def test_an_unblock_with_a_comment_loads_for_it_before_the_lock(conn, cron_script):
    card = kb.create_task(conn, title="card", assignee="alpha")
    assert kb.block_task(conn, card, reason="waiting", kind="needs_input")
    cron_script.ledger.clear(), cron_script.checker.clear()
    with pytest.raises(ValueError, match="BLOCKED"):
        kb.unblock_task(conn, card, comment=("alpha", "uncited", None, None))
    assert kb.get_task(conn, card).status == "blocked"
    assert kb.unblock_task(conn, card, comment=("alpha", "go on", None, None))
    assert cron_script.ledger[0] is True
    assert cron_script.checker and all(cron_script.checker)
    assert [c.body for c in kb.list_comments(conn, card)][-1] == "go on"


def test_the_checker_is_read_again_for_the_next_write(conn, cron_script, tmp_path):
    with kanban_ruling_citation.checker_loaded():
        kanban_ruling_citation.validate_fields(conn, [("comment", "text")])
    (tmp_path / "scripts/lints/ruling-citation-lint.py").write_text("raise RuntimeError\n")
    with kanban_ruling_citation.checker_loaded(), pytest.raises(ValueError, match="checker unavailable"):
        kanban_ruling_citation.validate_fields(conn, [("comment", "text")])


@pytest.fixture
def lookups(conn, monkeypatch):
    """Was the lock free at each lookup of the board that the journal lines go to?"""
    seen, look = [], kb.board_for_conn
    monkeypatch.setattr(kb, "board_for_conn", lambda c: seen.append(_lock_is_free()) or look(c))
    return seen


def _lines(conn):
    return [(e["task_id"], e["kind"]) for e in kanban_journal.read_entries(kb._journal_board_slug(conn))]


def test_the_journals_board_is_looked_up_before_the_lock(conn, lookups):
    """The verbs whose holds the Studio's log shows after this lookup."""
    first, second = (kb.create_task(conn, title=t, assignee="alpha") for t in ("one", "two"))
    kb._record_dispatch_collision_warning(conn, first, [(second, ["a.py"])])
    run = kb.claim_task(conn, first).current_run_id
    assert kbd._set_worker_pid(conn, first, os.getpid(), run_id=run)
    assert kbd.heartbeat_worker(conn, first)
    assert kbd.heartbeat_worker(conn, first, note="half way")
    kb.add_comment(conn, first, "alpha", "text")
    assert kb.archive_task(conn, second)
    assert lookups and all(lookups)
    kinds = [kind for card, kind in _lines(conn) if card == first]
    assert [k for k in kinds if k in ("dispatch_collision_warning", "claimed", "spawned", "heartbeat", "comment_body")] == [
        "dispatch_collision_warning", "claimed", "spawned", "heartbeat", "heartbeat", "comment_body"]


def test_any_other_write_looks_once_for_all_its_lines(conn, lookups):
    card = kb.create_task(conn, title="card", assignee="alpha")
    lookups.clear()
    with kbc.write_txn(conn):
        kb._append_event(conn, card, "one")
        with kbc.write_txn(conn, allow_nested=True):
            kb._append_event(conn, card, "two")
    assert lookups == [False]
    with kbc.write_txn(conn):
        kb._append_event(conn, card, "three")
    assert lookups == [False, False]     # an answer ends with its transaction
    assert [kind for _, kind in _lines(conn)][-3:] == ["one", "two", "three"]


def test_a_lookup_that_names_no_board_is_made_again(conn, monkeypatch):
    card, look, answers = kb.create_task(conn, title="card", assignee="alpha"), kb.board_for_conn, [None, None]
    monkeypatch.setattr(kb, "board_for_conn", lambda c: answers.pop() if answers else look(c))
    with kbc.write_txn(conn, journals=True):
        kb._append_event(conn, card, "lost")
        kb._append_event(conn, card, "kept")
    assert [kind for _, kind in _lines(conn)][-1] == "kept"


def _while_it_waits(monkeypatch, happens):
    """``happens`` once, when the next write asks for the lock and does not have it yet."""
    run, todo = kbc._execute_boundary_with_retry, [happens]

    def boundary(conn, sql, *args, **kw):
        if sql == "BEGIN IMMEDIATE" and todo:
            todo.pop()()
        return run(conn, sql, *args, **kw)
    monkeypatch.setattr(kbc, "_execute_boundary_with_retry", boundary)


def test_a_board_re_pointed_while_the_write_waits_gets_none_of_its_lines(conn, monkeypatch):
    kb.create_board("other")
    file = kb.board_dir("other") / "kanban.db"
    with kbc.connect_closing(board="other") as other:
        card = kb.create_task(other, title="card", assignee="alpha")
        before = list(kanban_journal.read_entries("other"))
        assert before
        file.with_name("new.db").write_bytes(b"another board")
        _while_it_waits(monkeypatch, lambda: os.replace(file.with_name("new.db"), file))
        kb.add_comment(other, card, "alpha", "for the old file")
        assert [c.body for c in kb.list_comments(other, card)] == ["for the old file"]
    assert list(kanban_journal.read_entries("other")) == before


def test_a_write_that_waits_while_the_pin_moves_leaves_no_line_for_the_new_file(conn, tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — the sandbox ignores the pin
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "a.db"))
    with kbc.connect_closing() as pinned:
        card = kb.create_task(pinned, title="card", assignee="alpha")
        before = list(kanban_journal.read_entries(kb.PINNED_SLUG))
        assert before
        (tmp_path / "b.db").write_bytes(b"another board")
        _while_it_waits(monkeypatch, lambda: monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "b.db")))
        kb.add_comment(pinned, card, "alpha", "only on a")
        assert [c.body for c in kb.list_comments(pinned, card)] == ["only on a"]
    assert list(kanban_journal.read_entries(kb.PINNED_SLUG)) == before


@pytest.fixture
def gateway(conn, monkeypatch):
    """This process is the operator's gateway. ``looks``: was the lock free at each look through every board?"""
    pids, looks, look = {os.getpid()}, [], kanban_identity._worker_rows
    monkeypatch.setattr(kanban_identity, "_operator_gateway_pids", lambda _name: frozenset(pids))
    monkeypatch.setattr(kanban_identity, "_worker_rows", lambda chain: looks.append(_lock_is_free()) or look(chain))
    monkeypatch.setattr(model_policy, "validate_assignee_route",
                        lambda *_a, allow_flagship_reason=None, **_kw: allow_flagship_reason)
    monkeypatch.setattr("hermes_cli.profiles.current_profile_name", lambda *_a: "default")
    return SimpleNamespace(pids=pids, looks=looks)


def _assign(conn, card):
    return kb.assign_task(conn, card, "beta", flagship_override_reason="why", operator="default")


def _set_model(conn, card):
    return kb.set_model_override(conn, card, "claude-opus-5-6", "claude-alr", flagship_override_reason="why",
                                 flagship_override_author="default", force_model_reason="test")


def _set_models(conn, card):
    return kb.apply_batch_route_writes(conn, [kb.BatchRouteWrite(
        task_id=card, touch_model=True, model="claude-opus-5-6", provider="claude-alr", force_model_reason="test",
        audit_comment_author="default", audit_comment_body="flagship override: why")])


@pytest.mark.parametrize("write", [_assign, _set_model, _set_models])
def test_who_gives_a_flagship_reason_is_looked_up_before_the_lock(conn, gateway, write):
    card = kb.create_task(conn, title="card", assignee="alpha")
    gateway.looks.clear()
    assert write(conn, card)
    assert gateway.looks and all(gateway.looks)
    assert ("default", "flagship override: why") in [(c.author, c.body) for c in kb.list_comments(conn, card)]
    gateway.pids.clear()    # an answer lasts for one write
    with pytest.raises(model_policy.FlagshipAssigneeRefused):
        write(conn, card)


def _swarm(conn, **kw):
    return kanban_swarm.create_swarm(conn, goal="goal", workers=[kanban_swarm.SwarmWorkerSpec("alpha", "one", "")],
                                     verifier_assignee="beta", synthesizer_assignee="gamma", created_by="default",
                                     flagship_override_reason="why", **kw)


def test_a_swarm_looks_up_who_asks_before_the_lock(conn, gateway):
    made = _swarm(conn, idempotency_key="k")
    assert gateway.looks and all(gateway.looks)
    for card in (*made.worker_ids, made.verifier_id, made.synthesizer_id):
        assert "flagship override: why" in [c.body for c in kb.list_comments(conn, card)]
    gateway.pids.clear()
    assert _swarm(conn, idempotency_key="k") == made      # it makes no card, so nobody is refused
    with pytest.raises(model_policy.FlagshipAssigneeRefused):
        _swarm(conn)
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 4


def _create(conn, _card):
    return kb.create_task(conn, title="new", assignee="alpha", flagship_override_reason="why",
                          flagship_override_author="default")


@pytest.mark.parametrize("write", [_create, _assign, _set_model, _set_models, lambda conn, _card: _swarm(conn)])
def test_an_operator_token_replaced_while_the_write_waits_proves_nothing(conn, gateway, monkeypatch, write):
    gateway.pids.clear()
    kb.operator_token_path().parent.mkdir(parents=True, exist_ok=True)
    kb.operator_token_path().write_text("old")
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, "old")
    card = kb.create_task(conn, title="card", assignee="alpha")
    assert write(conn, card)        # with the token it is allowed
    card = kb.create_task(conn, title="second", assignee="alpha")

    def written():
        return [[tuple(row) for row in conn.execute(f"SELECT * FROM {table}")]
                for table in ("tasks", "task_events", "task_comments")], _lines(conn)
    before = written()
    _while_it_waits(monkeypatch, lambda: kb.operator_token_path().write_text("new"))
    with pytest.raises(model_policy.FlagshipAssigneeRefused):
        write(conn, card)
    assert written() == before


@pytest.fixture
def statements(conn):
    """The statements that ran on ``conn``: ``locked()`` gives those between BEGIN IMMEDIATE and COMMIT."""
    seen = []
    conn.set_trace_callback(seen.append)

    def locked():
        inside, held = [], False
        for sql in seen:
            held = sql == "BEGIN IMMEDIATE" or (held and sql != "COMMIT")
            inside += [sql] if held else []
        return inside
    yield SimpleNamespace(locked=locked, clear=seen.clear)
    conn.set_trace_callback(None)


def _waiting_child(conn):
    parent, child = (kb.create_task(conn, title=t, assignee="alpha") for t in ("parent", "child"))
    kb.link_tasks(conn, parent, child)
    return parent, child


def test_cards_that_stay_are_read_without_the_lock(conn, statements):
    """In a busy gateway each statement waits for the GIL; 1,400 of them held the lock for 9 s (t_11adcb4c)."""
    parent, child = _waiting_child(conn)
    held = kb.create_task(conn, title="held", assignee="alpha", initial_status="blocked")
    statements.clear()
    assert kb.recompute_ready(conn) == 0
    assert statements.locked() == []
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (parent,))
    statements.clear()
    assert kb.recompute_ready(conn) == 1
    assert kb.get_task(conn, child).status == "ready"
    assert not any(held in sql for sql in statements.locked())      # only the card that moves is read again


def test_a_card_whose_parent_reopens_while_its_promotion_waits_for_the_lock_stays(conn, monkeypatch):
    parent, child = _waiting_child(conn)
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (parent,))

    def reopen():
        with kbc.connect_closing() as other:
            other.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (parent,))
    _while_it_waits(monkeypatch, reopen)
    assert kb.recompute_ready(conn) == 0
    assert kb.get_task(conn, child).status == "todo"


def test_a_subscription_with_nothing_new_is_asked_without_the_lock(conn, statements):
    card = kb.create_task(conn, title="card", assignee="alpha")
    sub = dict(task_id=card, platform="discord", chat_id="1")
    kbn.add_notify_sub(conn, **sub)
    statements.clear()
    cursor, same, events = kbn.claim_unseen_events_for_sub(conn, **sub, kinds=["news"])
    assert (cursor, events, statements.locked()) == (same, [], [])
    kb._append_event(conn, card, "news")
    old, new, events = kbn.claim_unseen_events_for_sub(conn, **sub, kinds=(kind for kind in ["news"]))
    assert old == cursor < new and [e.kind for e in events] == ["news"]
    assert statements.locked()
    assert kbn.claim_unseen_events_for_sub(conn, **sub, kinds=["news"]) == (new, new, [])


def test_two_claimants_that_both_saw_the_news_get_it_once(conn, monkeypatch):
    card = kb.create_task(conn, title="card", assignee="alpha")
    sub = dict(task_id=card, platform="discord", chat_id="1")
    kbn.add_notify_sub(conn, **sub)
    kb._append_event(conn, card, "news")
    first = []

    def other_gateway():
        with kbc.connect_closing() as other:
            first.extend(kbn.claim_unseen_events_for_sub(other, **sub, kinds=["news"])[2])
    _while_it_waits(monkeypatch, other_gateway)
    assert kbn.claim_unseen_events_for_sub(conn, **sub, kinds=["news"])[2] == []
    assert [e.kind for e in first] == ["news"]
