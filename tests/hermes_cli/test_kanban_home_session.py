"""Home-session card ownership: CLI stamping, --home, and the foreign-session
mutation guard (kanban_db.check_home_session / _home_session_guarded)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest
from tests.kanban_review_helpers import covered_request_changes

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_graph as kbg
from hermes_cli import kanban_db_notify as kbn

HOME = "20260922_000000_home"
OTHER = "20260922_111111_other"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    # A dispatched worker's own env would trip the execution-lane exemptions.
    for var in ("HERMES_KANBAN_TASK", "HERMES_SESSION_ID", "HERMES_PROFILE",
                "HERMES_PROFILE_NAME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(kb, "_caller_session_lineage", lambda sid: ())
    monkeypatch.setattr(kb, "_UNSTAMPED_WARNED", [False])
    # The caller stands in for Apollo: prove it the way production does (the
    # operator gateway's own process tree), not by the env name (t_3b9dbdb1).
    from hermes_cli import kanban_identity as _ki
    monkeypatch.setattr(_ki, "_runs_under_operator_gateway", lambda name: True)
    kb.init_db()
    return home


def _card(conn, *, session_id=HOME, assignee="worker-a", blocked=True):
    tid = kb.create_task(conn, title="card", assignee=assignee, session_id=session_id)
    if blocked:
        assert kb.block_task(conn, tid, reason="needs input", kind="needs_input")
    return tid


def _comments(conn, tid):
    return [c.body for c in kb.list_comments(conn, tid)]


# --- guard: db layer ------------------------------------------------------


def test_no_actor_is_execution_lane_and_never_guarded(kanban_home):
    with kb.connect_closing() as conn:
        tid = _card(conn)
        assert kb.unblock_task(conn, tid)  # dispatcher/library path: allowed


def test_foreign_session_mutation_is_refused(kanban_home):
    with kb.connect_closing() as conn:
        tid = _card(conn)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo"):
            with pytest.raises(kb.ForeignSessionMutationError) as exc:
                kb.unblock_task(conn, tid)
        msg = str(exc.value)
        assert HOME in msg
        assert f"comment instead: hermes kanban comment {tid}" in msg
        assert kb.get_task(conn, tid).status == "blocked"
        assert _comments(conn, tid) == []


@pytest.mark.parametrize("mutate", [
    lambda c, t: kb.complete_task(c, t, result="x"),
    lambda c, t: kb.archive_task(c, t),
    lambda c, t: kb.assign_task(c, t, "someone-else"),
    lambda c, t: kb.set_task_model(c, t, "some-model"),
    lambda c, t: kb.set_schedule_wake(c, t, wake_at=2_000_000_000, actor="apollo"),
    lambda c, t: kb.set_task_session(c, t, "hijack"),
    lambda c, t: kb.triage_resolve_task(c, t, to="todo", reason="r"),
])
def test_every_guarded_mutator_refuses_foreign(kanban_home, mutate):
    with kb.connect_closing() as conn:
        tid = _card(conn)
        before = kb.get_task(conn, tid)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo"):
            with pytest.raises(kb.ForeignSessionMutationError):
                mutate(conn, tid)
        after = kb.get_task(conn, tid)
        assert (after.status, after.assignee, after.session_id) == (
            before.status, before.assignee, before.session_id)


def test_home_session_is_allowed(kanban_home):
    with kb.connect_closing() as conn:
        tid = _card(conn)
        with kb.mutation_actor(session_ids=(HOME,), profile="apollo"):
            assert kb.unblock_task(conn, tid)
        assert _comments(conn, tid) == []


def test_assignee_is_exempt_wherever_card_was_born(kanban_home):
    with kb.connect_closing() as conn:
        tid = _card(conn, assignee="worker-a")
        with kb.mutation_actor(session_ids=(OTHER,), profile="worker-a"):
            assert kb.unblock_task(conn, tid)


def test_unstamped_task_does_not_exempt_a_foreign_session(kanban_home, monkeypatch):
    with kb.connect_closing() as conn:
        tid = _card(conn)
        monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
        monkeypatch.delenv("HERMES_KANBAN_OWNER_PID", raising=False)
        with kb.mutation_actor(session_ids=(OTHER,), profile="argus"):
            with pytest.raises(kb.ForeignSessionMutationError):
                kb.unblock_task(conn, tid)


def test_dispatched_worker_owns_its_own_card(kanban_home, monkeypatch, kanban_worker):
    with kb.connect_closing() as conn:
        tid = _card(conn)
        monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
        with kb.mutation_actor(session_ids=(OTHER,), profile="argus"):
            assert kb.unblock_task(conn, tid)


def test_compaction_lineage_keeps_ownership(kanban_home, monkeypatch):
    monkeypatch.setattr(kb, "_caller_session_lineage",
                        lambda sid: (HOME, sid) if sid == OTHER else ())
    with kb.connect_closing() as conn:
        tid = _card(conn)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo"):
            assert kb.unblock_task(conn, tid)


def test_caller_lineage_reads_the_compression_chain_from_the_store(tmp_path, monkeypatch):
    """The real read behind the test above: it went through a ``hermes_state.SessionDB`` method that the
    storage split removed, and its catch-all turned that into "no lineage" for every session."""
    from hermes_state import SessionDB

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    db = SessionDB(db_path=home / "state.db")
    try:
        db.create_session(HOME, "discord")
        db.end_session(HOME, "compression")
        db.create_session(OTHER, "discord", parent_session_id=HOME)
    finally:
        db.close()
    assert set(kb._caller_session_lineage(OTHER)) == {HOME, OTHER}


def test_unstamped_legacy_card_is_allowed(kanban_home):
    # A PRE-EXISTING NULL row (created before birth-stamping); create_task
    # itself can no longer produce one.
    with kb.connect_closing() as conn:
        tid = _card(conn)
        conn.execute("UPDATE tasks SET session_id = NULL WHERE id = ?", (tid,))
        conn.commit()
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo"):
            assert kb.unblock_task(conn, tid)


def test_sessionless_create_is_born_unhomed_never_null(kanban_home):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="cron card", assignee="worker-a")
        raw = conn.execute(
            "SELECT session_id, body FROM tasks WHERE id = ?", (tid,)
        ).fetchone()
        assert raw["session_id"] == kb.UNHOMED_SESSION
        assert raw["body"].startswith("origin: unhomed")
        task = kb.get_task(conn, tid)
        # Sentinel never leaks to notification/wake consumers.
        assert task.session_id is None and task.unhomed is True


def test_child_inherits_parent_home(kanban_home):
    with kb.connect_closing() as conn:
        root = kb.create_task(conn, title="root", assignee="worker-a", session_id=HOME)
        kid = kb.create_task(conn, title="kid", assignee="worker-b", parents=(root,))
        assert kb.get_task(conn, kid).session_id == HOME


def test_explicit_session_stamps_origin_line_once(kanban_home):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", body="do it", session_id=HOME)
        body = kb.get_task(conn, tid).body
        assert body.splitlines()[0].startswith("origin: ")
        assert f"session {HOME}" in body.splitlines()[0]
        assert body.endswith("do it")
        pre = kb.create_task(conn, title="t2", body="origin: x\nbody", session_id=HOME)
        assert kb.get_task(conn, pre).body == "origin: x\nbody"


def test_unhomed_card_refused_for_chat_session_and_takeover_records_event(kanban_home):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="cron card", assignee="worker-a")
        assert kb.block_task(conn, tid, reason="x", kind="needs_input")
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo"):
            with pytest.raises(kb.ForeignSessionMutationError, match="UNHOMED"):
                kb.unblock_task(conn, tid)
        assert kb.get_task(conn, tid).status == "blocked"
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                               foreign_ok="adopting orphan"):
            assert kb.unblock_task(conn, tid)
        kinds = [r["kind"] for r in conn.execute(
            "SELECT kind FROM task_events WHERE task_id = ? ORDER BY id", (tid,))]
        assert "takeover" in kinds
        assert any("takeover:" in c and "adopting orphan" in c
                   for c in _comments(conn, tid))


def test_foreign_ok_allows_and_leaves_audit_comment(kanban_home):
    with kb.connect_closing() as conn:
        tid = _card(conn)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                               foreign_ok="home session is gone"):
            assert kb.unblock_task(conn, tid)
        assert kb.get_task(conn, tid).status != "blocked"
        assert _comments(conn, tid) == [
            f"takeover: foreign-session action by {OTHER} (apollo): "
            f"home session is gone [unblock] -- card re-homed to {OTHER}",
            # t_4b826d5c: a foreign status change announces itself.
            f"FOREIGN CHANGE by {OTHER} (home session is gone) [unblock]",
        ]


def test_foreign_ok_on_failed_mutation_leaves_no_comment(kanban_home):
    with kb.connect_closing() as conn:
        tid = _card(conn, blocked=False)  # not blocked -> unblock returns False
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                               foreign_ok="why"):
            assert not kb.unblock_task(conn, tid)
        assert _comments(conn, tid) == []


def test_batch_set_model_refuses_whole_batch(kanban_home):
    with kb.connect_closing() as conn:
        mine = _card(conn, session_id=OTHER, blocked=False)
        foreign = _card(conn, blocked=False)
        writes = [kb.BatchRouteWrite(task_id=t, touch_model=True, model="m-x")
                  for t in (mine, foreign)]
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo"):
            with pytest.raises(kb.ForeignSessionMutationError):
                kb.apply_batch_route_writes(conn, writes)
        assert kb.get_task(conn, mine).model_override is None


# --- CLI ------------------------------------------------------------------


def test_cli_create_stamps_env_session_by_default(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", HOME)
    created = json.loads(kc.run_slash("--board default create 'x' --assignee a --json"))
    assert created["session_id"] == HOME
    explicit = json.loads(kc.run_slash(f"--board default create 'y' --session {OTHER} --json"))
    assert explicit["session_id"] == OTHER
    unstamped = json.loads(kc.run_slash("--board default create 'z' --session none --json"))
    assert unstamped["session_id"] is None


def test_cli_create_without_env_is_refused_unless_homed(kanban_home, monkeypatch):
    # t_09fea045: an implicit unhomed card is undrivable -> refused.
    monkeypatch.delenv(kb.ALLOW_UNHOMED_CREATE_ENV, raising=False)  # arm the refusal
    # A non-TTY ``hermes kanban create`` (script class) is refused ...
    assert "refused create" in kc._run_slash("--board default create 'x' --json")
    created = json.loads(kc._run_slash("--board default create 'x' --home operator --json"))
    assert created["session_id"] == kb.OPERATOR_HOME_SESSION
    # ... a typed ``/kanban create`` is hand-typed: allowed (t_6281f908 D-O2).
    assert json.loads(kc.run_slash("--board default create 'typed' --json"))["unhomed"] is True


def test_cli_list_home(kanban_home, monkeypatch):
    with kb.connect_closing() as conn:
        mine = _card(conn, session_id=HOME, blocked=False)
        theirs = _card(conn, session_id=OTHER, blocked=False)
    assert "HERMES_SESSION_ID" in kc.run_slash("--board default list --home")
    monkeypatch.setenv("HERMES_SESSION_ID", HOME)
    ids = {t["id"] for t in json.loads(kc.run_slash("--board default list --home --json"))}
    assert mine in ids and theirs not in ids


def test_cli_show_prints_home(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", HOME)
    with kb.connect_closing() as conn:
        mine = _card(conn, session_id=HOME, blocked=False)
        theirs = _card(conn, session_id=OTHER, blocked=False)
        legacy = _card(conn, blocked=False)
        conn.execute("UPDATE tasks SET session_id = NULL WHERE id = ?", (legacy,))
        conn.commit()
    assert "home:      this-session" in kc.run_slash(f"show {mine}")
    out = kc.run_slash(f"show {theirs}")
    assert f"session:   {OTHER}" in out
    assert f"home:      other ({OTHER})" in out
    assert "home:      unstamped" in kc.run_slash(f"show {legacy}")


def test_cli_update_restamps_session(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", HOME)
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME, blocked=False)
    kc.run_slash(f"update {tid} --session {OTHER}")
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).session_id == OTHER


def test_cli_foreign_complete_refused_then_override(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", OTHER)
    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME, blocked=False)
    out = kc.run_slash(f"complete {tid} --result done")
    assert "refused complete" in out and HOME in out
    assert "comment instead" in out
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).status != "done"
    kc.run_slash(f"complete {tid} --result done --foreign-ok 'home session closed'")
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == "done"
        assert any(
            b.startswith(f"takeover: foreign-session action by {OTHER} (apollo): home session closed")
            for b in _comments(conn, tid)
        )


@pytest.mark.parametrize("verb,blocked", [("block", False), ("unblock", True),
                                           ("schedule", False)])
def test_cli_refused_status_verb_leaves_no_status_comment(kanban_home, monkeypatch,
                                                          verb, blocked):
    """C5 #20 (PR #951): the guard refuses BEFORE the status comment is written."""
    monkeypatch.setenv("HERMES_SESSION_ID", OTHER)
    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME, blocked=blocked)
        before = _comments(conn, tid)
    out = kc.run_slash(_status_cmd(verb, tid))
    assert f"refused {verb}" in out, out
    with kb.connect_closing() as conn:
        assert _comments(conn, tid) == before


def _status_cmd(verb, tid):
    # unblock takes its reason as --reason; block/schedule take it positionally.
    if verb == "unblock":
        return f"unblock --reason 'why not' {tid}"
    if verb == "schedule":
        return f"schedule {tid} --at 2000000000 'why not'"
    if verb == "block":
        return f"block {tid} --kind needs_input 'Need: x. Why: y. How to reply: z. why not'"
    return f"{verb} {tid} 'why not'"


@pytest.mark.parametrize("verb,state", [("block", "done"), ("unblock", "ready"),
                                         ("schedule", "done")])
def test_cli_failed_status_verb_leaves_no_status_comment(kanban_home, monkeypatch,
                                                         verb, state):
    """FleetReview e6af55d359f5: an ALLOWED verb whose transition fails (wrong
    state) must not leave a BLOCKED:/UNBLOCK:/SCHEDULED: comment behind."""
    monkeypatch.setenv("HERMES_SESSION_ID", HOME)
    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME, blocked=False)
        if state == "done":
            assert kb.complete_task(conn, tid, result="x")
        before = _comments(conn, tid)
    out = kc.run_slash(_status_cmd(verb, tid))
    assert "refused" not in out, out
    with kb.connect_closing() as conn:
        assert _comments(conn, tid) == before


@pytest.mark.parametrize("verb,blocked,prefix", [("block", False, "BLOCKED:"),
                                                 ("unblock", True, "UNBLOCK:"),
                                                 ("schedule", False, "SCHEDULED:")])
def test_cli_successful_status_verb_writes_status_comment(kanban_home, monkeypatch,
                                                          verb, blocked, prefix):
    monkeypatch.setenv("HERMES_SESSION_ID", HOME)
    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME, blocked=blocked)
    kc.run_slash(_status_cmd(verb, tid))
    with kb.connect_closing() as conn:
        shape = "Need: x. Why: y. How to reply: z. " if verb == "block" else ""
        assert _comments(conn, tid)[-1] == f"{prefix} {shape}why not"


def test_unblock_comment_commits_with_the_transition(kanban_home):
    """FleetReview aa67ba1c7513: the card never becomes dispatchable without
    its UNBLOCK: reason — the comment is in the same transaction."""
    seen = []
    with kb.connect_closing() as conn:
        tid = _card(conn)
        real = kb.add_comment

        def spy(c, t, *a, **k):
            # Inside the unblock txn: the status write is not yet committed.
            seen.append(c.in_transaction)
            return real(c, t, *a, **k)

        kb.add_comment = spy
        try:
            assert kb.unblock_task(conn, tid, comment=("apollo", "UNBLOCK: go", None, None))
        finally:
            kb.add_comment = real
        assert seen == [True]
        assert _comments(conn, tid)[-1] == "UNBLOCK: go"
        assert kb.get_task(conn, tid).status == "ready"
        # A failed unblock (card no longer blocked) writes nothing.
        assert not kb.unblock_task(conn, tid, comment=("apollo", "UNBLOCK: again", None, None))
        assert _comments(conn, tid)[-1] == "UNBLOCK: go"


def test_cli_schedule_wake_reset_on_scheduled_card_writes_comment(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", HOME)
    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME, blocked=False)
        assert kb.schedule_task(conn, tid, wake_at=2_000_000_000)
    kc.run_slash(f"schedule {tid} --at 4102444800 'later'")
    with kb.connect_closing() as conn:
        assert _comments(conn, tid)[-1] == "SCHEDULED: later"
        assert kb.get_task(conn, tid).status == "scheduled"


def test_cli_comment_on_foreign_card_is_unaffected(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", OTHER)
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME, blocked=False)
    kc.run_slash(f"comment {tid} 'fyi from another session'")
    with kb.connect_closing() as conn:
        assert "fyi from another session" in _comments(conn, tid)


def test_cli_legacy_card_warns_once(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", OTHER)
    with kb.connect_closing() as conn:
        a = _card(conn)
        b = _card(conn)
        # Legacy pre-stamp NULL rows (create_task can no longer produce them).
        conn.execute("UPDATE tasks SET session_id = NULL WHERE id IN (?, ?)", (a, b))
        conn.commit()
    out = kc.run_slash(f"unblock {a} {b}")
    assert out.count("has no home session") == 1


# --- tool surface -----------------------------------------------------------


def test_tool_unblock_guard_and_foreign_ok(kanban_home, monkeypatch):
    from tools import kanban_tools as kt
    from tools.registry import registry

    monkeypatch.setattr(kt, "_require_orchestrator_tool", lambda name: None)
    monkeypatch.setattr(kt, "_current_session_id", lambda: OTHER)
    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    handler = registry.get_entry("kanban_unblock").handler
    assert "foreign_ok" in kt.KANBAN_UNBLOCK_SCHEMA["parameters"]["properties"]
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME)

    refused = json.loads(handler({"task_id": tid}))
    assert "error" in refused and HOME in refused["error"]
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == "blocked"

    ok = json.loads(handler({"task_id": tid, "foreign_ok": "home is dead"}))
    assert ok.get("ok") or ok.get("success") or ok.get("task_id") == tid
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).status != "blocked"
        assert any("home is dead [unblock]" in b for b in _comments(conn, tid))


# --- round 2: sessionless callers, slash path, every status writer ---------


def test_sessionless_actor_is_never_refused(kanban_home):
    """No chat-session identity (cron opener, plain shell) is session-vs-
    session undefined: allowed, exactly as without the guard."""
    with kb.connect_closing() as conn:
        tid = _card(conn)
        with kb.mutation_actor(session_ids=(), profile="apollo"):
            assert kb.unblock_task(conn, tid)
        assert _comments(conn, tid) == []


def test_cli_sessionless_opener_shape_matches_base(kanban_home, capsys):
    """The live cron-opener shape (comment, then unblock) on a stamped,
    blocked card whose assignee is not the caller lands in ready."""
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME, assignee="daedalus")
    assert kc.kanban_command(kc.build_parser(_subparsers()).parse_args(
        ["comment", tid, "opener: waking"])) == 0
    rc = kc.kanban_command(kc.build_parser(_subparsers()).parse_args(
        ["unblock", tid]))
    err = capsys.readouterr().err
    assert rc == 0, err
    assert "home-session guard skipped" in err
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == "ready"
        assert "opener: waking" in _comments(conn, tid)


def _subparsers():
    import argparse

    return argparse.ArgumentParser().add_subparsers(dest="_top")


def _ready(conn, **kw):
    return _card(conn, blocked=False, **kw)


def _done(conn, **kw):
    tid = _ready(conn, **kw)
    assert kb.complete_task(conn, tid, result="x")
    return tid


def _review(conn, **kw):
    tid = _ready(conn, **kw)
    assert kb.request_review(conn, tid, summary="s", reviewer="argus", force=True)
    return tid


def _review_run(conn, **kw):
    """A card in an ACTIVE review run: request_changes' only legal state."""
    tid = _ready(conn, **kw)
    worker = kb.claim_task(conn, tid)
    assert worker is not None
    assert kb.request_review(conn, tid, reviewer="argus",
                             expected_run_id=worker.current_run_id)
    assert kb.claim_review_task(conn, tid) is not None
    return tid


def _triage(conn, **kw):
    return kb.create_task(conn, title="t", triage=True, session_id=HOME, **kw)


def _link(conn, tid):
    parent = kb.create_task(conn, title="p", assignee="x", session_id=OTHER)
    kb.link_tasks(conn, parent, tid)


_LINKED_PARENT: dict = {}


def _linked(conn, **kw):
    """A ready card demoted to todo by an open parent (no actor bound)."""
    tid = _ready(conn, **kw)
    parent = kb.create_task(conn, title="p", assignee="x", session_id=OTHER)
    kb.link_tasks(conn, parent, tid)
    _LINKED_PARENT[tid] = parent
    return tid


def _unlink(conn, tid):
    # C5 #21/#22/#24 (PR #951): removing the edge re-promotes the child, so it
    # is a status write on the child exactly like link.
    kb.unlink_tasks(conn, _LINKED_PARENT[tid], tid)


# (setup, mutation) for every newly guarded status writer. Each mutation is
# first proven to CHANGE the card with no actor bound, so a refusal is real.
_ROUND2 = {
    "schedule": (_ready, lambda c, t: kb.schedule_task(c, t, reason="later", wake_at=2_000_000_000)),
    "reopen": (_done, lambda c, t: kb.reopen_task(c, t, actor="apollo", reason="r")),
    "request-review": (_ready, lambda c, t: kb.request_review(
        c, t, summary="s", reviewer="argus", force=True)),
    "request-changes": (_review_run, lambda c, t: covered_request_changes(c, t, reason="fix")),
    "link": (_ready, _link),
    "unlink": (_linked, _unlink),
    "specify": (_triage, lambda c, t: kb.specify_triage_task(c, t, body="spec")),
    "decompose": (_triage, lambda c, t: kbg.decompose_triage_task(
        c, t, root_assignee="worker-a",
        children=[{"title": "c1", "assignee": "worker-b"}])),
}


def _state(conn, tid):
    t = kb.get_task(conn, tid)
    return (t.status, t.assignee, t.session_id)


@pytest.mark.parametrize("verb", sorted(_ROUND2))
def test_round2_writers_change_state_unguarded(kanban_home, verb):
    setup, mutate = _ROUND2[verb]
    with kb.connect_closing() as conn:
        tid = setup(conn)
        before = _state(conn, tid)
        mutate(conn, tid)
        assert _state(conn, tid) != before, f"{verb} is not a status writer here"


@pytest.mark.parametrize("verb", sorted(_ROUND2))
def test_round2_writers_refuse_foreign_session(kanban_home, verb):
    setup, mutate = _ROUND2[verb]
    with kb.connect_closing() as conn:
        tid = setup(conn)
        before = _state(conn, tid)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo"):
            with pytest.raises(kb.ForeignSessionMutationError) as exc:
                mutate(conn, tid)
        assert f"refused {verb} on {tid}" in str(exc.value)
        assert _state(conn, tid) == before


@pytest.mark.parametrize("verb", sorted(_ROUND2))
def test_round2_writers_allow_home_and_override(kanban_home, verb):
    setup, mutate = _ROUND2[verb]
    with kb.connect_closing() as conn:
        mine = setup(conn)
        before = _state(conn, mine)
        with kb.mutation_actor(session_ids=(HOME,), profile="apollo"):
            mutate(conn, mine)
        assert _state(conn, mine) != before
        theirs = setup(conn)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                               foreign_ok="home is gone"):
            mutate(conn, theirs)
        assert any(b.endswith(f"home is gone [{verb}]") for b in _comments(conn, theirs))


# --- gateway /kanban slash path ------------------------------------------


def _slash_runner(session_id):
    from gateway.run import GatewayRunner
    from types import SimpleNamespace

    runner = object.__new__(GatewayRunner)
    runner._owns_kanban_dispatcher_lock = lambda: True
    runner._session_key_for_source = lambda source: "agent:main:telegram:dm:c1"
    # The runner's REAL async_session_store property wraps this raw store in
    # gateway.session.AsyncSessionStore, so the method the handler awaits is
    # the one the facade actually offloads. The raw lookup asserts it runs
    # OFF the event loop (a sync store call on the loop fails the test).
    import asyncio

    def _entry_for(key):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise AssertionError("raw session_store.entry_for ran on the event loop")
        if isinstance(session_id, BaseException):
            raise session_id
        return SimpleNamespace(session_id=session_id)

    runner.session_store = SimpleNamespace(entry_for=_entry_for)
    return runner


def _slash_event(text):
    from types import SimpleNamespace

    return SimpleNamespace(text=text, source=SimpleNamespace(), message_id="1",
                           reply_to_message_id=None)


@pytest.mark.asyncio
async def test_gateway_slash_binds_invoking_session(kanban_home, monkeypatch):
    """In-process /kanban: env is another session's (process-global), the
    invoking session comes from the gateway explicitly."""
    from gateway.run import GatewayRunner

    monkeypatch.setenv("_HERMES_GATEWAY", "1")
    monkeypatch.setenv("HERMES_SESSION_ID", "poisoned-global-env")
    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    home_runner = _slash_runner(HOME)
    out = await GatewayRunner._handle_kanban_command(
        home_runner, _slash_event("/kanban --board default create 'mine' --assignee worker-a --json"))
    tid = json.loads(out)["id"]
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).session_id == HOME

    other_runner = _slash_runner(OTHER)
    out = await GatewayRunner._handle_kanban_command(
        other_runner, _slash_event(f"/kanban block {tid} 'nope'"))
    assert f"refused block on {tid}" in out and HOME in out
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).status != "blocked"

    out = await GatewayRunner._handle_kanban_command(
        home_runner, _slash_event(f"/kanban block {tid} --kind needs_input 'Need: x. Why: y. How to reply: z. mine to block'"))
    assert "refused" not in out, out
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == "blocked"


@pytest.mark.asyncio
async def test_gateway_slash_session_resolution_failure_is_logged(
        kanban_home, monkeypatch, caplog):
    """A failed lookup is logged, and a create then fails CLOSED (C6, #951):
    an unstamped card would escape the home-session guard for good."""
    import logging
    from gateway.run import GatewayRunner

    monkeypatch.setenv("_HERMES_GATEWAY", "1")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    runner = _slash_runner(RuntimeError("store offline"))
    with caplog.at_level(logging.WARNING):
        out = await GatewayRunner._handle_kanban_command(
            runner, _slash_event("/kanban --board default create 'x' --json"))
    assert "session-unresolved" in out, out
    with kb.connect_closing() as conn:
        assert kb.list_tasks(conn) == []
    assert any("could not resolve invoking session" in r.getMessage()
               and "store offline" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_gateway_slash_unresolved_session_refuses_guarded_mutation(
        kanban_home, monkeypatch):
    """First-contact chat (entry_for -> no entry): a guarded mutation on a
    homed card must not run without the guard (C6, #951 L891/L897)."""
    from gateway.run import GatewayRunner

    monkeypatch.setenv("_HERMES_GATEWAY", "1")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    out = await GatewayRunner._handle_kanban_command(
        _slash_runner(HOME), _slash_event("/kanban --board default create 'homed' --assignee worker-a --json"))
    tid = json.loads(out)["id"]
    out = await GatewayRunner._handle_kanban_command(
        _slash_runner(None), _slash_event(f"/kanban block {tid} 'no session'"))
    assert "session-unresolved" in out, out
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).status != "blocked"
    # Read-only verbs still work sessionless.
    out = await GatewayRunner._handle_kanban_command(
        _slash_runner(None), _slash_event(f"/kanban show {tid}"))
    assert "session-unresolved" not in out and tid in out


# --- claim: chat-reachable CLI verb, so guarded ---------------------------


def test_foreign_claim_is_refused(kanban_home):
    with kb.connect_closing() as conn:
        tid = _ready(conn)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo"):
            with pytest.raises(kb.ForeignSessionMutationError) as exc:
                kb.claim_task(conn, tid)
        assert f"refused claim on {tid}" in str(exc.value)
        t = kb.get_task(conn, tid)
        assert (t.status, t.claim_lock) == ("ready", None)


def test_cli_foreign_claim_is_refused(kanban_home, monkeypatch, capsys):
    with kb.connect_closing() as conn:
        tid = _ready(conn)
    monkeypatch.setenv("HERMES_SESSION_ID", OTHER)
    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    rc = kc.kanban_command(kc.build_parser(_subparsers()).parse_args(
        ["claim", tid]))
    assert rc == 1
    assert f"refused claim on {tid}" in capsys.readouterr().err
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == "ready"


def test_cli_foreign_requeue_refused_then_override(kanban_home, monkeypatch):
    with kb.connect_closing() as conn:
        tid = _ready(conn)
    monkeypatch.setenv("HERMES_SESSION_ID", OTHER)
    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    out = kc.run_slash(f"requeue {tid} 'run now'")
    assert f"refused requeue on {tid}" in out and HOME in out
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == "ready"
        assert not [e for e in kb.list_events(conn, tid) if e.kind == "requeued"]
        assert _comments(conn, tid) == []
    kc.run_slash(f"requeue {tid} 'run now' --foreign-ok 'recovery'")
    with kb.connect_closing() as conn:
        assert [e for e in kb.list_events(conn, tid) if e.kind == "requeued"]
        assert _comments(conn, tid) == [
            f"takeover: foreign-session action by {OTHER} (apollo): recovery [requeue]"
        ]


def test_cli_assignee_can_requeue_foreign_home(kanban_home, monkeypatch):
    with kb.connect_closing() as conn:
        tid = _ready(conn)
    monkeypatch.setenv("HERMES_SESSION_ID", OTHER)
    monkeypatch.setenv("HERMES_PROFILE", "worker-a")
    assert "Requeued" in kc.run_slash(f"requeue {tid} 'assigned work'")
    with kb.connect_closing() as conn:
        assert [e for e in kb.list_events(conn, tid) if e.kind == "requeued"]
        assert _comments(conn, tid) == []


def test_claim_allowed_for_home_session_and_assignee(kanban_home):
    with kb.connect_closing() as conn:
        mine = _ready(conn)
        with kb.mutation_actor(session_ids=(HOME,), profile="apollo"):
            assert kb.claim_task(conn, mine) is not None
        assert kb.get_task(conn, mine).status == "running"
        theirs = _ready(conn, assignee="worker-a")
        with kb.mutation_actor(session_ids=(OTHER,), profile="worker-a"):
            assert kb.claim_task(conn, theirs) is not None
        assert kb.get_task(conn, theirs).status == "running"


def test_dispatcher_tick_still_claims_stamped_card(kanban_home, monkeypatch):
    """A real dispatch_once tick claims a card stamped by some chat session:
    the dispatcher binds no actor, so the claim guard is inert there."""
    import hermes_cli.profiles as profmod

    monkeypatch.setattr(profmod, "profile_exists", lambda name: True)
    spawned = []
    with kb.connect_closing() as conn:
        tid = _ready(conn, session_id=OTHER)
        kbd.dispatch_once(conn, spawn_fn=lambda task, ws: spawned.append(task.id))
        assert kb.get_task(conn, tid).status == "running"
    assert spawned == [tid]


def test_run_slash_session_does_not_leak(kanban_home):
    kc.run_slash("--board default list", session_id=HOME)
    assert kc._SLASH_SESSION_ID.get() is None


# --- contract: ONE choke point -------------------------------------------

import ast as _ast
import functools
import re as _re

# Writers of tasks.status/assignee/priority/session_id or dispatch-intent
# events that are NOT guarded, each with the reason it is execution lane.
EXECUTION_LANE = {
    "_release_pidless_claim": (
        "callers: kanban_dispatcher_gone.recover ONLY (the dispatcher tick's reclaim phase). Hands back a "
        "claim whose dispatcher process is gone and whose run has no worker on this host; no chat surface "
        "reaches it"),
    "record_foreign_action": (
        "callers: _home_session_guarded's wrapper ONLY, after check_home_session "
        "returned an explicit --takeover/foreign_ok override for this card and "
        "the guarded mutation succeeded. Re-homes session_id to the taker "
        "(t_5c908e14); the takeover itself already passed the guard"),
    "backfill_unhomed": (
        "callers: `kanban home-lint --backfill` (operator/cron). Writes ONLY "
        "rows whose session_id IS NULL/empty (WHERE-clause re-checked in the "
        "UPDATE), i.e. cards with no home to trespass on; never reassigns a "
        "homed card"
    ),
    # Reasons are derived from the CALLERS, not the function's intent. The
    # chat-reachable ones (CLI verb / tool / dashboard) say why a foreign
    # session still cannot change another card's status or ownership.
    "recompute_ready": (
        "callers: CLI list (kanban.py), kanban_list tool, dashboard, "
        "dispatcher. Board-wide todo->ready cascade with no task argument and "
        "no per-card choice: it only promotes cards whose parents are ALL "
        "done, the same result the next dispatcher tick produces"),
    "claim_review_task": (
        "callers: dispatcher only (no CLI verb, tool or slash path)"),
    "_reallocate_retired_scratch_workspace": (
        "callers: _workspace_admission_refused only (dispatcher tick; no CLI "
        "verb, tool or slash path). Writes only workspace_path=NULL on a "
        "scratch card; the regex hit is the WHERE status=? re-check"),
    "reset_foreign_scratch_workspace": (
        "callers: _dispatch_once_locked only (dispatcher tick, after its own "
        "claim; no CLI verb, tool or slash path). Writes only "
        "workspace_path=NULL on a scratch card; the regex hit is the WHERE "
        "status='running' run fence"),
    "_open_review_run": (
        "callers: claim_review_task (this lane) and request_changes, whose "
        "@_home_session_guarded has already run for the send-back"),
    "heartbeat_claim": (
        "callers: kanban_heartbeat tool + worker auto-heartbeat. Writes only "
        "claim_expires (never status/assignee/priority; the regex hit is the "
        "WHERE status='running'), and only when claim_lock == the caller's "
        "own lock, so a foreign process matches no row"),
    "heartbeat_worker": (
        "callers: CLI heartbeat, kanban_heartbeat tool, auto-heartbeat. Writes "
        "only last_heartbeat_at + a heartbeat event on an already-running "
        "card (the regex hit is the WHERE status='running'); it cannot "
        "change status, assignee, priority or the claim"),
    "release_stale_claims": "reaper",
    # Upstream sibling-module writers the facade-only scan never saw (2026-10-01 sync).
    "inherit_creator_origin": (
        "callers: create_task / decompose child insert, inside the creation txn; "
        "COALESCEs session_id onto the NEW card only, never re-homes an existing one"),
    "_reclaim_dead_workers": (
        "upstream dispatcher-tick helper (kanban_db_dispatch); no CLI verb, tool "
        "or slash path calls it"),
    "apply_default_assignee": (
        "upstream dispatcher-tick helper (kanban_db_default_assignee): assigns "
        "kanban.default_assignee to unassigned ready cards; no CLI verb, tool or "
        "slash path calls it"),
    # Upstream extracted these bodies into private helpers (2026-10-01 sync).
    # The guard sits on the public caller, so the helper is reached only after
    # check_home_session already passed (or from the reaper lane).
    "_claim_and_open_run": "callers: claim_task only (@_home_session_guarded('claim'))",
    "_extend_live_stale_claim": "callers: release_stale_claims only (reaper)",
    "_request_review_txn": (
        "callers: request_review only (@_home_session_guarded('request-review'))"),
    "invalidate_descendants_for_parent_reopen": "cascade of a (guarded) reopen",
    "_release_claim_for_workspace_refusal": "dispatcher spawn refusal",
    "_refuse_reclaim_unproven_death": "reaper",
    "_defer_reclaim_for_live_worker": "reaper",
    "enforce_max_runtime": "reaper",
    "detect_progress_stalls": "reaper",
    "detect_stale_running": "reaper",
    "reconcile_orphaned_running": "reaper",
    "detect_crashed_workers": "reaper",
    "_record_task_failure": "dispatcher failure accounting",
}

_STATIC_WRITE = _re.compile(
    r"UPDATE\s+tasks\s+SET[^;]*?\b(status|assignee|priority|session_id)\s*=",
    _re.S | _re.I)
_DYNAMIC_WRITE = _re.compile(r"[\"'](status|assignee|priority|session_id)\s*=\s*\?")


def _module_src(mod):
    return Path(mod.__file__).read_text(encoding="utf-8")


@functools.lru_cache(maxsize=None)
def _writers():
    # Slice pre-split lines instead of ast.get_source_segment: that call
    # re-splits the whole ~1 MB kanban_db.py once per function (quadratic),
    # which cost ~70s per scan and pushed this file past the CI per-file wall.
    # The facade AND every kanban_db_* sibling: upstream moved writers
    # (dispatch/reclaim/heartbeat) into siblings, and a facade-only scan let
    # them escape the guard check entirely (2026-10-01 parity sync).
    import importlib
    import pkgutil

    import hermes_cli as _pkg

    mods = [kb] + [
        importlib.import_module(f"hermes_cli.{m.name}")
        for m in pkgutil.iter_modules(_pkg.__path__)
        if m.name.startswith("kanban_db_")
    ]
    out = {}
    for _mod in mods:
        _scan_writers(_mod, out)
    return out


def _scan_writers(mod, out):
    src = _module_src(mod)
    lines = src.split("\n")
    for node in _ast.parse(src).body:
        if not isinstance(node, _ast.FunctionDef):
            continue
        seg = "\n".join(lines[node.lineno - 1:node.end_lineno])
        dispatch_intent = any(
            isinstance(call, _ast.Call)
            and isinstance(call.func, _ast.Name)
            and call.func.id == "_append_event"
            and len(call.args) > 2
            and isinstance(call.args[2], _ast.Constant)
            and call.args[2].value in kb._RESPAWN_GUARD_OPERATOR_REQUEUE_KINDS
            for call in _ast.walk(node)
        )
        if dispatch_intent or _STATIC_WRITE.search(seg) or (
            "UPDATE tasks" in seg and _DYNAMIC_WRITE.search(seg)
        ):
            out[node.name] = node


def _is_guarded(node):
    return any(
        isinstance(d, _ast.Call)
        and (getattr(d.func, "id", "") or getattr(d.func, "attr", "")) == "_home_session_guarded"
        for d in node.decorator_list
    )


# Generic column writers (``UPDATE tasks SET {column}``) whose column is checked
# against an allowlist INSIDE the function. Not an exemption: each is routed only
# while test_column_allowlisted_writers_refuse_guarded_columns proves the
# allowlist excludes every guarded column and the function refuses one at runtime.
_GUARDED_COLUMNS = frozenset({"status", "assignee", "priority", "session_id"})
COLUMN_ALLOWLISTED = {
    "_set_task_column": ("hermes_cli.kanban_db_workspace", "_SET_TASK_COLUMN_ALLOWED"),
}


def test_column_allowlisted_writers_refuse_guarded_columns():
    import importlib
    import sqlite3

    for fn_name, (mod_name, allow_name) in COLUMN_ALLOWLISTED.items():
        mod = importlib.import_module(mod_name)
        allowed = getattr(mod, allow_name)
        assert allowed and not (allowed & _GUARDED_COLUMNS), (fn_name, sorted(allowed))
        fn = getattr(mod, fn_name)
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE tasks (id TEXT, status TEXT, assignee TEXT, "
                     "priority INTEGER, session_id TEXT)")
        conn.execute("INSERT INTO tasks VALUES ('t_1', 'ready', 'a', 1, 's')")
        for col in sorted(_GUARDED_COLUMNS):
            with pytest.raises(ValueError):
                fn(conn, "t_1", col, "x")
        assert conn.execute("SELECT status, assignee, priority, session_id FROM tasks").fetchone() == (
            "ready", "a", 1, "s")


def test_every_status_writer_goes_through_the_guard():
    writers = _writers()
    assert len(writers) > 10, "writer scan found nothing: the scanner is broken"
    unrouted = sorted(
        n for n, node in writers.items()
        if not _is_guarded(node) and n not in EXECUTION_LANE and n not in COLUMN_ALLOWLISTED
    )
    assert not unrouted, (
        f"status/assignee/priority/session_id or dispatch-intent writers without "
        f"@_home_session_guarded: {unrouted}. Guard them, or add them to "
        f"EXECUTION_LANE with the reason no chat surface can reach them."
    )
    stale = sorted((set(EXECUTION_LANE) | set(COLUMN_ALLOWLISTED)) - set(writers))
    assert not stale, f"EXECUTION_LANE lists non-writers: {stale}"
    both = sorted(n for n in EXECUTION_LANE if _is_guarded(writers[n]))
    assert not both, f"guarded AND listed as execution lane: {both}"


def test_every_cli_verb_reaching_a_guarded_writer_binds_the_actor():
    """An unbound actor makes the guard inert, so a verb that reaches a
    guarded writer but is missing from _HOME_GUARDED_ACTIONS bypasses it."""
    guarded = {n for n, node in _writers().items() if _is_guarded(node)}
    guarded |= {
        name for name, fn in vars(kb).items()
        if callable(fn) and getattr(fn, "__home_session_action__", None)
    }
    src = _module_src(kc)
    tree = _ast.parse(src)
    funcs = {n.name: n for n in tree.body if isinstance(n, _ast.FunctionDef)}
    # Upstream moved verb bodies into kanban_ops / kanban_boards (re-imported by kanban.py).
    from hermes_cli import kanban_admit as _kad, kanban_boards as _kbo, kanban_ops as _kop
    from hermes_cli import kanban_studio_allowlist as _ksa
    for _m in (_kop, _kbo, _kad, _ksa):
        for _n in _ast.parse(_module_src(_m)).body:
            if isinstance(_n, _ast.FunctionDef):
                funcs.setdefault(_n.name, _n)
    # Verbs imported under an alias (`from hermes_cli.kanban_admit import cmd_admit as _cmd_admit`).
    for _n in tree.body:
        if isinstance(_n, _ast.ImportFrom):
            for _a in _n.names:
                if _a.asname and _a.name in funcs:
                    funcs.setdefault(_a.asname, funcs[_a.name])
    # The verb table was `handlers = {...}` inside main(); upstream hoisted it to
    # module-level `_HANDLERS = {...}`. Accept either; a miss must fail, not pass.
    table = _re.search(r"(?:_HANDLERS|handlers) = \{(.*?)\}", src, _re.S).group(1)
    verbs = dict(_re.findall(r'"([\w-]+)":\s*(_cmd_\w+)', table))

    def reach(fn, seen):
        hits = set()
        for node in _ast.walk(fn):
            if not isinstance(node, _ast.Call):
                continue
            f = node.func
            if isinstance(f, _ast.Attribute) and getattr(f.value, "id", "") == "kb":
                hits.add(f.attr)
            elif isinstance(f, _ast.Name) and f.id in funcs and f.id not in seen:
                seen.add(f.id)
                hits |= reach(funcs[f.id], seen)
        return hits

    missing = sorted(
        verb for verb, cmd in verbs.items()
        if reach(funcs[cmd], {cmd}) & guarded and verb not in kc._HOME_GUARDED_ACTIONS
    )
    assert not missing, f"CLI verbs reaching guarded writers unbound: {missing}"


def test_every_tool_reaching_a_guarded_writer_binds_the_actor():
    from tools import kanban_tools as kt

    guarded = {
        name for name, fn in vars(kb).items()
        if callable(fn) and getattr(fn, "__home_session_action__", None)
    }
    src = _module_src(kt)
    tree = _ast.parse(src)
    handlers = {n.name: n for n in tree.body if isinstance(n, _ast.FunctionDef)}
    # Registration moved from per-tool `registry.register(handler=...)` calls to
    # the `_TOOLS` tuple: `("kanban_x", SCHEMA, handler_or_wrapped, emoji)`.
    wrapped = set(_re.findall(r"handler=_with_mutation_actor\((\w+)\)", src))
    wrapped |= set(_re.findall(r"_SCHEMA,\s*_with_mutation_actor\((\w+)\)", src))
    registered = set(_re.findall(r"handler=(?:_with_mutation_actor\()?(\w+)", src))
    registered |= set(_re.findall(r"_SCHEMA,\s*(?:_with_mutation_actor\()?(_handle_\w+)", src))
    registered.discard("_handler")
    assert len(registered) >= 10, f"tool registration scan found {sorted(registered)}"
    missing = []
    for name in sorted(registered):
        node = handlers.get(name)
        if node is None:
            continue
        calls = {
            c.func.attr for c in _ast.walk(node)
            if isinstance(c, _ast.Call) and isinstance(c.func, _ast.Attribute)
        }
        if calls & guarded and name not in wrapped:
            missing.append(name)
    assert not missing, f"tool handlers reaching guarded writers unbound: {missing}"


# --- t_4de62657: birth stamping, session-first list, --takeover, home-lint ---


def test_cli_create_stamps_session_and_origin_line(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", HOME)
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "discord")
    monkeypatch.setenv("HERMES_SESSION_CHAT_NAME", "#sub-vps-n")
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", "1550")
    out = kc.run_slash("--board default create 'cli card' --body 'do the thing' --json")
    tid = json.loads(out[out.index("{"):])["id"]
    with kb.connect_closing() as conn:
        t = kb.get_task(conn, tid)
    assert t.session_id == HOME
    first = t.body.splitlines()[0]
    assert first.startswith("origin: discord #sub-vps-n (1550) \u00b7 session " + HOME)


def test_cli_create_session_none_is_unhomed(kanban_home):
    # Implicit sessionless create is refused (t_09fea045); the explicit
    # ``--session none`` opt-out still stamps the sentinel, never NULL.
    out = kc.run_slash("--board default create 'cron card' --session none --json")
    tid = json.loads(out[out.index("{"):])["id"]
    with kb.connect_closing() as conn:
        raw = conn.execute("SELECT session_id FROM tasks WHERE id = ?", (tid,)).fetchone()
    assert raw["session_id"] == kb.UNHOMED_SESSION


def test_cli_takeover_flag_is_the_override(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", OTHER)
    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME)
    assert "refused unblock" in kc.run_slash(f"unblock {tid}")
    kc.run_slash(f"unblock {tid} --takeover 'home chat is dead'")
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).status != "blocked"
        ev = [e for e in kb.list_events(conn, tid) if e.kind == "takeover"]
        assert len(ev) == 1 and ev[0].payload["reason"] == "home chat is dead"
        assert ev[0].payload["home"] == HOME
        assert ev[0].payload["by_sessions"] == [OTHER]


def test_cli_comment_on_foreign_card_always_allowed(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", OTHER)
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME)
    kc.run_slash(f"comment {tid} 'fyi from another chat'")
    with kb.connect_closing() as conn:
        assert "fyi from another chat" in _comments(conn, tid)


def test_cli_list_groups_this_session_first(kanban_home, monkeypatch):
    with kb.connect_closing() as conn:
        mine = kb.create_task(conn, title="mine", assignee="w", session_id=HOME)
        theirs = kb.create_task(conn, title="theirs", assignee="w", session_id=OTHER)
        orphan = kb.create_task(conn, title="orphan", assignee="w")
    monkeypatch.setenv("HERMES_SESSION_ID", HOME)
    out = kc.run_slash("--board default list")
    this_at, other_at = out.index("THIS SESSION (1)"), out.index("OTHER SESSIONS (2)")
    assert this_at < out.index(mine) < other_at
    assert out.index(theirs) > other_at and out.index(orphan) > other_at
    assert f"  {theirs} \u00b7 ready \u00b7 theirs" in out
    assert f"  {orphan} \u00b7 ready \u00b7 orphan [unhomed]" in out
    flat = kc.run_slash("--board default list --all")
    assert "THIS SESSION" not in flat and mine in flat and theirs in flat
    only = kc.run_slash("--board default list --this-session")
    assert mine in only and theirs not in only and orphan not in only


def test_cli_list_without_session_is_flat(kanban_home):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="w", session_id=HOME)
    out = kc.run_slash("--board default list")
    assert tid in out and "THIS SESSION" not in out


def test_home_lint_silent_when_green_and_backfill(kanban_home, capsys):
    with kb.connect_closing() as conn:
        a = kb.create_task(conn, title="a", assignee="w", session_id=HOME)
        b = kb.create_task(conn, title="b", assignee="w", session_id=HOME)
        done = kb.create_task(conn, title="d", assignee="w", session_id=HOME)
        conn.execute("UPDATE tasks SET session_id = NULL WHERE id IN (?, ?)", (b, done))
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (done,))
        conn.commit()
    args = argparse.Namespace(backfill=False, dry_run=False, json=False)
    assert kc._cmd_home_lint(args) == 1
    out = capsys.readouterr().out
    assert b in out and a not in out and done not in out
    assert kc._cmd_home_lint(argparse.Namespace(backfill=True, dry_run=True, json=False)) == 0
    with kb.connect_closing() as conn:
        assert kb.find_homeless_open_tasks(conn) == [b]
    capsys.readouterr()
    assert kc._cmd_home_lint(argparse.Namespace(backfill=True, dry_run=False, json=False)) == 0
    with kb.connect_closing() as conn:
        raw = conn.execute("SELECT session_id FROM tasks WHERE id = ?", (b,)).fetchone()
        assert raw["session_id"] == kb.UNHOMED_SESSION
        assert any(c.startswith("origin: unknown (pre-stamp or cron)") for c in _comments(conn, b))
        assert kb.backfill_unhomed(conn) == []  # idempotent
    capsys.readouterr()
    assert kc._cmd_home_lint(argparse.Namespace(backfill=False, dry_run=False, json=False)) == 0
    assert capsys.readouterr().out == ""  # silent when green


# --- t_7a8ec7c9: assignee = profile of the caller SESSION; --operator ---


def _session_in_profile_statedb(home, profile, sid):
    import sqlite3
    d = home / "profiles" / profile if profile != "default" else home
    d.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(d / "state.db")
    c.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY)")
    c.execute("INSERT INTO sessions (id) VALUES (?)", (sid,))
    c.commit()
    c.close()


def test_session_owner_profile_reads_profile_statedb(kanban_home):
    _session_in_profile_statedb(kanban_home, "aegis", OTHER)
    _session_in_profile_statedb(kanban_home, "default", "root_sess")
    assert kb.session_owner_profile(OTHER) == "aegis"
    assert kb.session_owner_profile("root_sess") == "default"
    assert kb.session_owner_profile("nope") is None


def test_assignee_session_profile_exempt_despite_root_home_env(kanban_home):
    # t_3510860e 09-25: an aegis session ran the CLI with the home repointed at
    # the root board, so the profile env read "default". The session is aegis's.
    _session_in_profile_statedb(kanban_home, "aegis", OTHER)
    with kb.connect_closing() as conn:
        tid = _card(conn, assignee="aegis")
        with kb.mutation_actor(session_ids=(OTHER,), profile="default"):
            assert kb.unblock_task(conn, tid)
        assert _comments(conn, tid) == []


def test_session_profile_not_assignee_still_refused(kanban_home):
    _session_in_profile_statedb(kanban_home, "aegis", OTHER)
    _session_in_profile_statedb(kanban_home, "daedalus", "somebody-else")  # the assignee is a live profile
    with kb.connect_closing() as conn:
        tid = _card(conn, assignee="daedalus")
        with kb.mutation_actor(session_ids=(OTHER,), profile="default"):
            with pytest.raises(kb.ForeignSessionMutationError) as exc:
                kb.unblock_task(conn, tid)
    assert '--operator "<who: why>"' in str(exc.value)


def test_operator_override_records_event_and_foreign_change_comment(kanban_home):
    _session_in_profile_statedb(kanban_home, "aegis", OTHER)
    _session_in_profile_statedb(kanban_home, "daedalus", "somebody-else")  # the assignee is a live profile
    with kb.connect_closing() as conn:
        tid = _card(conn, assignee="daedalus")
        with kb.mutation_actor(session_ids=(OTHER,), profile="default",
                               operator="Ace via Aegis: ruled (a)"):
            assert kb.unblock_task(conn, tid)
        assert kb.get_task(conn, tid).status != "blocked"
        # No takeover comment; a status verb still announces itself (t_4b826d5c).
        assert _comments(conn, tid) == [
            f"FOREIGN CHANGE by {OTHER} (Ace via Aegis: ruled (a)) [unblock]"
        ]
        ev = [e for e in kb.list_events(conn, tid) if e.kind == "operator_override"]
        assert len(ev) == 1
        assert ev[0].payload["reason"] == "Ace via Aegis: ruled (a)"
        assert ev[0].payload["action"] == "unblock"
        assert ev[0].payload["home"] == HOME
        assert not [e for e in kb.list_events(conn, tid) if e.kind == "takeover"]


def test_operator_override_refused_for_non_operator_profile(kanban_home):
    with kb.connect_closing() as conn:
        tid = _card(conn, assignee="worker-a")
        with kb.mutation_actor(session_ids=(OTHER,), profile="argus",
                               operator="argus: because"):
            with pytest.raises(kb.ForeignSessionMutationError) as exc:
                kb.unblock_task(conn, tid)
        assert "operator profiles" in str(exc.value)
        assert kb.get_task(conn, tid).status == "blocked"


def test_operator_override_needs_who_and_why(kanban_home):
    with kb.connect_closing() as conn:
        tid = _card(conn, assignee="worker-a")
        with kb.mutation_actor(session_ids=(OTHER,), profile="aegis",
                               operator="just do it"):
            with pytest.raises(kb.ForeignSessionMutationError) as exc:
                kb.unblock_task(conn, tid)
        assert "<who: why>" in str(exc.value)
        assert kb.get_task(conn, tid).status == "blocked"


def test_cli_operator_flag(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", OTHER)
    monkeypatch.setenv("HERMES_PROFILE", "aegis")
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME, assignee="daedalus")
    out = kc.run_slash(f"unblock {tid}")
    assert "refused unblock" in out and "--operator" in out
    kc.run_slash(f"unblock {tid} --operator 'Ace via Aegis: ruled (a)'")
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).status != "blocked"
        kinds = [e.kind for e in kb.list_events(conn, tid)]
        assert "operator_override" in kinds and "takeover" not in kinds
        assert "foreign_change" in kinds
        assert _comments(conn, tid) == [
            f"FOREIGN CHANGE by {OTHER} (Ace via Aegis: ruled (a)) [unblock]"
        ]


# --- t_5c908e14: --takeover re-homes; explicit --session beats parent ---


@pytest.mark.parametrize("verb,mutate", [
    ("unblock", lambda c, t: kb.unblock_task(c, t)),
    ("assign", lambda c, t: kb.assign_task(c, t, "someone-else")),
])
def test_takeover_rehomes_card_and_records_prev(kanban_home, verb, mutate):
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                               foreign_ok="home chat is dead"):
            assert mutate(conn, tid)
        assert kb.get_task(conn, tid).session_id == OTHER
        ev = [e for e in kb.list_events(conn, tid) if e.kind == "takeover"]
        assert len(ev) == 1
        assert ev[0].payload["prev_session_id"] == HOME
        assert ev[0].payload["session_id"] == OTHER
        # the taker now owns it: a follow-up needs no override
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo"):
            kb.set_task_model(conn, tid, "m")


def test_takeover_on_non_adopting_verb_does_not_rehome(kanban_home):
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                               foreign_ok="one-off"):
            assert kb.set_task_model(conn, tid, "m")
        assert kb.get_task(conn, tid).session_id == HOME


def test_complete_takeover_does_not_rehome(kanban_home):
    # complete is terminal: re-homing a finished card only moves it between
    # conversations' counts (mq-review-card-closer runs complete --takeover).
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                               foreign_ok="MQ landing confirmed"):
            assert kb.complete_task(conn, tid, result="x")
        assert kb.get_task(conn, tid).session_id == HOME
        ev = [e for e in kb.list_events(conn, tid) if e.kind == "takeover"]
        assert len(ev) == 1 and "prev_session_id" not in ev[0].payload


def test_cron_actor_takeover_does_not_rehome(kanban_home):
    # Sweeps never re-home: a cron_* session adopting would pull the card out
    # of its home conversation and route pings nowhere. The takeover event
    # still records the actor.
    cron_sid = "cron_1cd274c546db_20260925_205000"
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME)
        with kb.mutation_actor(session_ids=(cron_sid,), profile="default",
                               foreign_ok="sweep"):
            assert kb.unblock_task(conn, tid)
        assert kb.get_task(conn, tid).session_id == HOME
        ev = [e for e in kb.list_events(conn, tid) if e.kind == "takeover"]
        assert len(ev) == 1
        assert ev[0].payload["by_sessions"] == [cron_sid]
        assert "prev_session_id" not in ev[0].payload


def test_operator_override_does_not_rehome(kanban_home, monkeypatch):
    monkeypatch.setattr(kb, "_actor_profiles", lambda actor: {"aegis"})
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME)
        with kb.mutation_actor(session_ids=(OTHER,), profile="aegis",
                               operator="Ace via Aegis: ruled (a)"):
            assert kb.unblock_task(conn, tid)
        assert kb.get_task(conn, tid).session_id == HOME


def test_takeover_resubscribes_taker_chat(kanban_home, monkeypatch):
    calls = []
    import tools.kanban_tools as kt
    monkeypatch.setattr(kt, "subscribe_calling_session",
                        lambda conn, task_id, **kw: calls.append(task_id) or True)
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                               foreign_ok="adopt"):
            assert kb.unblock_task(conn, tid)
    assert calls == [tid]


def test_takeover_notify_list_shows_taker_chat(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "discord")
    monkeypatch.setenv("HERMES_SESSION_CHAT_NAME", "#sub-vps-n")
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", "1550")
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                               foreign_ok="adopt"):
            assert kb.unblock_task(conn, tid)
        subs = kbn.list_notify_subs(conn, tid)
    assert [s["chat_id"] for s in subs] == ["1550"]


def test_child_created_after_takeover_follows_new_home(kanban_home):
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                               foreign_ok="adopt"):
            assert kb.unblock_task(conn, tid)
        kid = kb.create_task(conn, title="kid", assignee="w", parents=(tid,))
        assert kb.get_task(conn, kid).session_id == OTHER


def test_explicit_session_beats_parent_home(kanban_home):
    with kb.connect_closing() as conn:
        root = kb.create_task(conn, title="root", assignee="w", session_id=HOME)
        kid = kb.create_task(conn, title="kid", assignee="w", parents=(root,),
                             session_id=OTHER, session_explicit=True)
        t = kb.get_task(conn, kid)
        assert t.session_id == OTHER
        assert f"session {OTHER}" in t.body.splitlines()[0]
        # defaulted (non-explicit) caller session still defers to the parent
        kid2 = kb.create_task(conn, title="kid2", assignee="w", parents=(root,),
                              session_id=OTHER)
        assert kb.get_task(conn, kid2).session_id == HOME


def test_cli_create_session_flag_beats_parent(kanban_home, monkeypatch):
    with kb.connect_closing() as conn:
        root = kb.create_task(conn, title="root", assignee="w", session_id=HOME)
    out = kc.run_slash(f"create kid --parent {root} --session {OTHER} --json")
    kid = json.loads(out[out.index("{"):])["id"]
    monkeypatch.setenv("HERMES_SESSION_ID", HOME)
    out2 = kc.run_slash(f"create kid2 --parent {root} --json")
    kid2 = json.loads(out2[out2.index("{"):])["id"]
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, kid).session_id == OTHER
        assert kb.get_task(conn, kid2).session_id == HOME


def test_cli_create_writes_origin_line_when_body_omits_it(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", HOME)
    out = kc.run_slash("--board default create 'no origin here' --body 'just work' --json")
    tid = json.loads(out[out.index("{"):])["id"]
    with kb.connect_closing() as conn:
        first = kb.get_task(conn, tid).body.splitlines()[0]
    assert first.startswith("origin: ") and f"session {HOME}" in first


def test_cli_create_child_with_session_none_stays_unhomed(kanban_home, monkeypatch):
    """C6 (#1118 'Unstamped child'): an explicit ``--session none`` wins over
    the parent's home instead of silently inheriting it."""
    monkeypatch.setenv("HERMES_SESSION_ID", HOME)
    parent = json.loads(kc.run_slash("--board default create 'parent' --json"))
    assert parent["session_id"] == HOME
    child = json.loads(kc.run_slash(f"create 'child' --parent {parent['id']} --session none --json"))
    assert child["session_id"] is None
    inherited = json.loads(kc.run_slash(f"create 'kid' --parent {parent['id']} --json"))
    assert inherited["session_id"] == HOME


def test_cli_create_under_foreign_parent_homes_to_the_caller(kanban_home, monkeypatch):
    """t_d59f722a (Forge L0 loader, 10-21): a session creating a child under ANOTHER
    session's card keeps the child in its own session, so it can drive it; --json
    prints the home. --home-with-parent restores inheritance."""
    with kb.connect_closing() as conn:
        root = kb.create_task(conn, title="root", assignee="w", session_id=OTHER)
    monkeypatch.setenv("HERMES_SESSION_ID", HOME)
    out = kc.run_slash(f"create kid --parent {root} --json")
    kid = json.loads(out[out.index("{"):])
    assert kid["session_id"] == HOME and kid["home"] == HOME
    with kb.connect_closing() as conn:
        t = kb.get_task(conn, kid["id"])
        assert t.session_id == HOME
        assert f"session {HOME}" in t.body.splitlines()[0]
        assert [p for p in kb.parent_ids(conn, kid["id"])] == [root]
    out2 = kc.run_slash(f"create kid2 --parent {root} --home-with-parent --json")
    kid2 = json.loads(out2[out2.index("{"):])
    assert kid2["session_id"] == OTHER and kid2["home"] == OTHER


def test_create_under_foreign_parent_inside_worker_run_keeps_lineage_home(kanban_home, monkeypatch, kanban_worker):
    """Worker fan-out still belongs to the lineage's human home (rule 1)."""
    with kb.connect_closing() as conn:
        root = kb.create_task(conn, title="root", assignee="w", session_id=OTHER)
    monkeypatch.setenv("HERMES_SESSION_ID", HOME)
    monkeypatch.setenv("HERMES_KANBAN_TASK", root)
    with kb.connect_closing() as conn:
        kid = kb.create_task(conn, title="kid", assignee="w", parents=(root,),
                             session_id=HOME, home_with_parent=False)
        assert kb.get_task(conn, kid).session_id == OTHER


# --- C5 races: ownership re-checked inside the write txn -------------------


def test_restamp_between_precheck_and_write_is_refused_inside_txn(kanban_home, monkeypatch):
    """C5 TOCTOU (PR #951): the card is re-homed after the fast pre-check; the
    re-check under the mutator's write lock must refuse and roll back."""
    with kb.connect_closing() as conn:
        tid = _card(conn)
        real = kb.check_home_session
        calls = []

        def racing(c, task_id, action):
            calls.append(action)
            out = real(c, task_id, action)
            if len(calls) == 1:
                with kb.connect_closing() as other:
                    other.execute(
                        "UPDATE tasks SET session_id = ? WHERE id = ?", (OTHER, task_id)
                    )
                    other.commit()
            return out

        monkeypatch.setattr(kb, "check_home_session", racing)
        with kb.mutation_actor(session_ids=(HOME,), profile="apollo"):
            with pytest.raises(kb.ForeignSessionMutationError):
                kb.unblock_task(conn, tid)
        assert len(calls) == 2
        assert kb.get_task(conn, tid).status == "blocked"


def test_backfill_unhomed_stamp_and_comment_are_atomic(kanban_home, monkeypatch):
    """C5 (PR #987): a failed audit comment must roll back the home stamp."""
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="legacy", assignee="worker-a")
        conn.execute("UPDATE tasks SET session_id = NULL WHERE id = ?", (tid,))
        conn.commit()

        def boom(*a, **k):
            raise RuntimeError("comment insert failed")

        real_add_comment = kb.add_comment
        monkeypatch.setattr(kb, "add_comment", boom)
        with pytest.raises(RuntimeError):
            kb.backfill_unhomed(conn)
        row = conn.execute("SELECT session_id FROM tasks WHERE id = ?", (tid,)).fetchone()
        assert row["session_id"] is None
        monkeypatch.setattr(kb, "add_comment", real_add_comment)
        assert tid in kb.backfill_unhomed(conn)
        assert kb.UNHOMED_BACKFILL_COMMENT in _comments(conn, tid)


def test_takeover_audit_is_in_the_mutators_txn(kanban_home, monkeypatch):
    """C5 #23 (PR #951): the takeover event + comment commit with the foreign
    mutation, so a failed audit rolls the mutation back (never an unaudited
    foreign mutation on disk)."""
    with kb.connect_closing() as conn:
        tid = _card(conn)

        def boom(*a, **k):
            raise RuntimeError("comment insert failed")

        monkeypatch.setattr(kb, "add_comment", boom)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                               foreign_ok="home session is gone"):
            with pytest.raises(RuntimeError):
                kb.unblock_task(conn, tid)
        assert kb.get_task(conn, tid).status == "blocked"
        kinds = [e.kind for e in kb.list_events(conn, tid)]
        assert "takeover" not in kinds


def test_parent_rehomed_before_child_insert_is_the_childs_home(kanban_home, monkeypatch):
    """C5 #44 (PR #987): the parent is re-homed after create_task's first birth
    resolution; the child must be born on the parent's CURRENT home."""
    with kb.connect_closing() as conn:
        parent = _card(conn, blocked=False)
        real = kb._resolve_birth_session
        calls = []

        def racing(c, *a, **k):
            out = real(c, *a, **k)
            calls.append(out)
            if len(calls) == 1:
                with kb.connect_closing() as other:
                    other.execute(
                        "UPDATE tasks SET session_id = ? WHERE id = ?", (OTHER, parent)
                    )
                    other.commit()
            return out

        monkeypatch.setattr(kb, "_resolve_birth_session", racing)
        child = kb.create_task(conn, title="child", assignee="worker-a", parents=[parent])
        assert kb.get_task(conn, child).session_id == OTHER


def test_refused_guarded_mutation_with_side_write_records_no_takeover(kanban_home):
    """FleetReview on #1361: a guarded mutator that writes a side event in its
    txn and then refuses (reclaim_refused shape) must not record the takeover
    or re-home the card."""
    @kb._home_session_guarded("reclaim")
    def refusing(conn, task_id):
        with kb.write_txn(conn):
            kb._append_event(conn, task_id, "reclaim_refused", {"why": "owner alive"})
        return False

    with kb.connect_closing() as conn:
        tid = _card(conn)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                               foreign_ok="adopting"):
            assert refusing(conn, tid) is False
        assert kb.get_task(conn, tid).session_id == HOME
        kinds = [e.kind for e in kb.list_events(conn, tid)]
        assert "reclaim_refused" in kinds and "takeover" not in kinds
        assert _comments(conn, tid) == []


# --- t_0b3b0667: reclaim --takeover keeps the home; --transfer-home moves it ---


def _running_card(conn, *, session_id=HOME, chat="home-chat"):
    tid = kb.create_task(conn, title="card", assignee="worker-a",
                         session_id=session_id)
    kbn.add_notify_sub(conn, task_id=tid, platform="discord", chat_id=chat)
    # A claim held by another host: no local worker to signal.
    assert kb.claim_task(conn, tid, claimer="otherhost:4242")
    return tid


def _takeover_events(conn, tid):
    return [e for e in kb.list_events(conn, tid) if e.kind == "takeover"]


def test_reclaim_takeover_keeps_home_by_default(kanban_home):
    with kb.connect_closing() as conn:
        tid = _running_card(conn)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                               foreign_ok="load shedding"):
            assert kb.reclaim_task(conn, tid, reason="load")
        task = kb.get_task(conn, tid)
        assert task.status == "ready"
        assert task.session_id == HOME
        assert [s["chat_id"] for s in kbn.list_notify_subs(conn, tid)] == ["home-chat"]
        (ev,) = _takeover_events(conn, tid)
        assert ev.payload["previous_session"] == HOME
        assert ev.payload["previous_home"] == [
            {"platform": "discord", "chat_id": "home-chat", "thread_id": ""}]
        assert ev.payload["home_transfer"] is False
        assert "prev_session_id" not in ev.payload
        assert any("home kept" in c for c in _comments(conn, tid))


def test_reclaim_transfer_home_moves_session_and_records_previous(kanban_home):
    with kb.connect_closing() as conn:
        tid = _running_card(conn)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                               foreign_ok="home chat abandoned 3d",
                               home="transfer"):
            assert kb.reclaim_task(conn, tid, reason="adopt")
        assert kb.get_task(conn, tid).session_id == OTHER
        (ev,) = _takeover_events(conn, tid)
        assert ev.payload["home_transfer"] is True
        assert ev.payload["previous_session"] == HOME
        assert ev.payload["prev_session_id"] == HOME
        assert ev.payload["session_id"] == OTHER
        assert ev.payload["previous_home"][0]["chat_id"] == "home-chat"


def test_keep_home_overrides_adopting_verb_default(kanban_home):
    with kb.connect_closing() as conn:
        tid = _card(conn, session_id=HOME)
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                               foreign_ok="one-off unblock", home="keep"):
            assert kb.unblock_task(conn, tid)
        assert kb.get_task(conn, tid).session_id == HOME
        (ev,) = _takeover_events(conn, tid)
        assert ev.payload["home_transfer"] is False


def test_mutation_actor_rejects_unknown_home_mode():
    with pytest.raises(ValueError):
        with kb.mutation_actor(session_ids=(OTHER,), home="steal"):
            pass


def test_cli_reclaim_keep_default_and_transfer_flag(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", OTHER)
    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    with kb.connect_closing() as conn:
        kept = _running_card(conn)
        moved = _running_card(conn)
    kc.run_slash(f"reclaim {kept} --takeover 'load shedding'")
    kc.run_slash(f"reclaim {moved} --takeover 'abandoned' --transfer-home")
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, kept).status == "ready"
        assert kb.get_task(conn, kept).session_id == HOME
        assert kb.get_task(conn, moved).session_id == OTHER
    out = kc.run_slash(f"reclaim {kept} --keep-home --transfer-home --takeover x")
    assert "not allowed with" in out


def _restore_mod():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "restore", Path(__file__).resolve().parents[2]
        / "scripts" / "kanban_restore_reclaim_homes.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _historical_rehome(conn, monkeypatch):
    """A pre-fix event: re-homed, no previous_home / taker_chat recorded."""
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "discord")
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", "taker-chat")
    tid = _running_card(conn)
    with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                           foreign_ok="load", home="transfer"):
        assert kb.reclaim_task(conn, tid, reason="load")
    # Pre-fix shape: the takeover ADDED the taker's chat next to the home's.
    # One-subscriber-per-card (t_484a3c72) no longer writes it, so the
    # historical row is written explicitly.
    kbn.add_notify_sub(conn, task_id=tid, platform="discord",
                      chat_id="taker-chat", also=True)
    ev = _takeover_events(conn, tid)[0]
    payload = {k: v for k, v in ev.payload.items()
               if k not in ("previous_home", "taker_chat")}
    conn.execute("UPDATE task_events SET payload = ? WHERE id = ?",
                 (json.dumps(payload), ev.id))
    conn.commit()
    return tid


def test_restore_without_taker_chat_keeps_every_sub(kanban_home, monkeypatch):
    import time
    mod = _restore_mod()
    now = int(time.time())
    with kb.connect_closing() as conn:
        tid = _historical_rehome(conn, monkeypatch)
        rows = mod.plan(conn, since=now - 60, until=now + 60,
                        by_session=None, sub_window=30)
        assert rows[0]["remove_subs"] == [] and rows[0]["note"]
        assert mod.apply(conn, rows, sub_window=30) == 1
        assert kb.get_task(conn, tid).session_id == HOME
        assert {s["chat_id"] for s in kbn.list_notify_subs(conn, tid)} == {
            "home-chat", "taker-chat"}
        # With the taker named, only the taker's sub goes.
        tid2 = _historical_rehome(conn, monkeypatch)
        rows = [r for r in mod.plan(conn, since=now - 60, until=now + 60,
                                    by_session=None, sub_window=30,
                                    taker_chats={("discord", "taker-chat", "")})
                if r["task_id"] == tid2]
        assert mod.apply(conn, rows, sub_window=30,
                         taker_chats={("discord", "taker-chat", "")}) == 1
        assert [s["chat_id"] for s in kbn.list_notify_subs(conn, tid2)] == ["home-chat"]


def test_restore_rechecks_home_inside_apply(kanban_home, monkeypatch):
    import time
    mod = _restore_mod()
    now = int(time.time())
    with kb.connect_closing() as conn:
        tid = _historical_rehome(conn, monkeypatch)
        rows = mod.plan(conn, since=now - 60, until=now + 60,
                        by_session=None, sub_window=30)
        assert rows[0]["skip"] is None
        # Between plan and apply the card is re-stamped to the same taker.
        assert kb.set_task_session(conn, tid, OTHER)
        assert mod.apply(conn, rows, sub_window=30) == 0
        assert "changed before apply" in rows[0]["skip"]
        assert kb.get_task(conn, tid).session_id == OTHER


def test_restore_script_undoes_reclaim_rehome(kanban_home, monkeypatch):
    import time
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "discord")
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", "taker-chat")
    with kb.connect_closing() as conn:
        tid = _running_card(conn)
        # Pre-fix behaviour: a reclaim takeover that moved the home.
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                               foreign_ok="load", home="transfer"):
            assert kb.reclaim_task(conn, tid, reason="load")
        assert kb.get_task(conn, tid).session_id == OTHER
        # Pre-fix shape (see _historical_rehome).
        kbn.add_notify_sub(conn, task_id=tid, platform="discord",
                          chat_id="taker-chat", also=True)
        assert {s["chat_id"] for s in kbn.list_notify_subs(conn, tid)} == {
            "home-chat", "taker-chat"}
    mod = _restore_mod()
    now = int(time.time())
    with kb.connect_closing() as conn:
        rows = mod.plan(conn, since=now - 60, until=now + 60,
                        by_session=None, sub_window=30)
        assert [(r["task_id"], r["restore_to"], r["skip"]) for r in rows] == [
            (tid, HOME, None)]
        assert rows[0]["remove_subs"] == [
            {"platform": "discord", "chat_id": "taker-chat", "thread_id": ""}]
        assert mod.apply(conn, rows, sub_window=30) == 1
        assert kb.get_task(conn, tid).session_id == HOME
        assert [s["chat_id"] for s in kbn.list_notify_subs(conn, tid)] == ["home-chat"]
        # Idempotent: the second pass skips (home no longer the taker's).
        again = mod.plan(conn, since=now - 60, until=now + 60,
                         by_session=None, sub_window=30)
        assert again[0]["skip"] and mod.apply(conn, again, sub_window=30) == 0


def test_restore_never_removes_another_thread_of_the_taker_chat(kanban_home, monkeypatch):
    import time
    mod = _restore_mod()
    now = int(time.time())
    with kb.connect_closing() as conn:
        tid = _running_card(conn)
        monkeypatch.setenv("HERMES_SESSION_PLATFORM", "slack")
        monkeypatch.setenv("HERMES_SESSION_CHAT_ID", "C1")
        monkeypatch.setenv("HERMES_SESSION_THREAD_ID", "thread-A")
        with kb.mutation_actor(session_ids=(OTHER,), profile="apollo",
                               foreign_ok="adopt", home="transfer"):
            assert kb.reclaim_task(conn, tid, reason="adopt")
        (ev,) = _takeover_events(conn, tid)
        assert ev.payload["taker_chat"] == {
            "platform": "slack", "chat_id": "C1", "thread_id": "thread-A"}
        kbn.add_notify_sub(conn, task_id=tid, platform="slack", chat_id="C1",
                          thread_id="thread-A")
        # Another conversation, same chat, different thread, same window.
        kbn.add_notify_sub(conn, task_id=tid, platform="slack", chat_id="C1",
                          thread_id="thread-B", also=True)
        rows = mod.plan(conn, since=now - 60, until=now + 60,
                        by_session=None, sub_window=30)
        assert rows[0]["remove_subs"] == [
            {"platform": "slack", "chat_id": "C1", "thread_id": "thread-A"}]
        assert mod.apply(conn, rows, sub_window=30) == 1
        left = {(s["chat_id"], s["thread_id"] or "") for s in kbn.list_notify_subs(conn, tid)}
        assert ("C1", "thread-B") in left and ("C1", "thread-A") not in left
