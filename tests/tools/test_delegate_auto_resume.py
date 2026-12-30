"""``delegation.auto_resume``: the scheduler continues a limit-stopped child on its own conversation, never more than
``MAX_AUTO_ATTEMPTS`` times, and never once its parent moved on (the parent wins).

Only the model is scripted; the child build, registry, SessionDB, async dispatch, durable records and the scheduler's
own tick are real, against a temp HERMES_HOME.
"""

import json
import time
from unittest.mock import patch

import pytest

from tests.tools.test_delegate_continue import _completion, _parent, _ScriptedModel
from tests.tools.test_delegate_resumable import _db_rows, _git, raw_holder


class _AlwaysLimited(_ScriptedModel):
    """Every turn ends on a provider limit whose reset has already passed (due at once)."""

    def __call__(self, **kw):
        child = super().__call__(**kw)
        ok = child.run_conversation.side_effect

        def run_conversation(user_message, conversation_history=None, **rest):
            result = ok(user_message, conversation_history=conversation_history, **rest)
            return {**result, "completed": False, "failed": True, "error": "limit", "failure_reason": "rate_limit",
                    "failure_resets_at": time.time() - 1}
        child.run_conversation.side_effect = run_conversation
        return child


def _settled(delegation_id):
    """The unit's completion once it finished: the queued event, or, for a unit every child of which waits on a
    promised automatic resume (silent: nothing queued), the event its ledger row recorded."""
    import sqlite3

    from persistence_assembly import profile_scope, store_location
    from tests.waiting import wait_until

    def row():
        conn = sqlite3.connect(store_location(profile_scope()))  # health: allow HX015 -- test reads a temp-home store
        try:
            got = conn.execute("SELECT state, delivery_state, event_json FROM async_delegations WHERE delegation_id=?",
                               (delegation_id,)).fetchone()
        finally:
            conn.close()
        return got if got and got[0] != "running" and got[2] else None
    _state, delivery, event = wait_until(row, what=f"{delegation_id} to finish")
    return _completion(delegation_id) if delivery == "pending" else json.loads(event)


def _repo(tmp_path, name):
    repo = tmp_path / name
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    (repo / "a.txt").write_text("a")
    _git("add", "a.txt", cwd=repo)
    _git("commit", "-qm", "init", cwd=repo)
    return repo


def _enable(*, gateway=True, **extra):
    """``delegation.auto_resume`` on; *gateway*: this process owns the profile the way a gateway does (the only
    process whose watcher resumes its children, so the only one whose stop notices promise a resume)."""
    from gateway.runtime_ownership import process_ownership
    from hermes_constants import get_hermes_home
    (get_hermes_home() / "config.yaml").write_text(json.dumps(
        {"delegation": {"auto_resume": True, "worktree_isolation": True, **extra}}))
    if gateway:
        process_ownership.reserve([get_hermes_home()])


def _scheduler(parent, dispatched):
    """The scheduler's ``start``: the same continue the gateway performs, on this test's parent."""
    from agent.subagents.continuation import continue_subagent

    def start(record, unit, message):
        out = json.loads(continue_subagent(record["subagent_id"], message, parent, background=True, auto=True))
        if out.get("status") != "dispatched":
            return out.get("error") or "not dispatched"
        dispatched.append(out["delegation_id"])
        return None
    return start


def test_a_child_that_keeps_hitting_the_limit_is_resumed_at_most_twice_and_says_why(tmp_path):
    from agent.subagents.spawn import delegate_task
    from agent.subagents.auto_resume import MAX_AUTO_ATTEMPTS, tick
    from tools.terminal_tool import record_session_cwd

    _enable()
    model, parent, dispatched = _AlwaysLimited(), _parent(), []
    parent._current_task_id = "parent-task"
    record_session_cwd("parent-task", str(_repo(tmp_path, "repo")))
    with patch("run_agent.AIAgent", side_effect=model):
        out = json.loads(delegate_task(tasks=[{"goal": "write the parser"}], background=True, parent_agent=parent))
        first = _settled(out["delegation_id"])
        sid = out["subagent_ids"][0]
        assert first["results"][0]["auto_resume"]["at"] <= time.time()  # the stop notice promises the resume
        for _ in range(MAX_AUTO_ATTEMPTS + 2):
            before = len(dispatched)
            tick(_scheduler(parent, dispatched), capacity=3)
            if len(dispatched) > before:
                last = _settled(dispatched[-1])
    assert len(dispatched) == MAX_AUTO_ATTEMPTS  # every attempt hit the limit again; no third one ran
    assert len(model.turns) == 1 + MAX_AUTO_ATTEMPTS and {t["session_id"] for t in model.turns} == {
        model.turns[0]["session_id"]}  # always the child's own conversation
    assert "auto_resume" not in last["results"][0]  # the last stop no longer promises a resume
    state, _pinned, record = _db_rows(parent)[sid]
    assert (state, record["auto_attempts"]) == ("resumable", MAX_AUTO_ATTEMPTS)  # still continuable by hand
    assert f"gave up after {MAX_AUTO_ATTEMPTS} automatic attempts" in record["auto_note"]
    assert last["results"][0]["auto_gave_up"] and "gave up" in last["results"][0]["error"]  # the one failure


@pytest.mark.parametrize("parent_moved_on", ["new_work_same_repo", "parent_reset", "new_work_other_repo"])
def test_the_parent_wins_a_child_is_not_resumed_once_its_parent_moved_on(tmp_path, parent_moved_on):
    """Explicit cancel only: a limit-stopped child is superseded (kept, pinned, never resumed) when the parent
    conversation was reset; new work the parent starts, in the same repository or elsewhere, does not cancel it."""
    from agent.subagents.spawn import delegate_task
    from agent.subagents.auto_resume import SUPERSEDED, tick
    from tools.terminal_tool import record_session_cwd

    _enable()
    parent, dispatched = _parent(), []
    parent._current_task_id = "parent-task"
    repo = _repo(tmp_path, "repo")
    record_session_cwd("parent-task", str(repo))
    limited, fine = _AlwaysLimited(), _ScriptedModel()
    with patch("run_agent.AIAgent", side_effect=limited):
        out = json.loads(delegate_task(tasks=[{"goal": "write the parser"}], background=True, parent_agent=parent))
        _settled(out["delegation_id"])
        sid = out["subagent_ids"][0]
    with patch("run_agent.AIAgent", side_effect=fine):
        if parent_moved_on == "parent_reset":
            parent.persistence.sessions.end(parent.session_id, "new_session")
        else:
            if parent_moved_on == "new_work_other_repo":
                record_session_cwd("parent-task", str(_repo(tmp_path, "elsewhere")))
            again = json.loads(delegate_task(tasks=[{"goal": "write the parser, take two"}], background=True,
                                             parent_agent=parent))
            _settled(again["delegation_id"])
        with patch("run_agent.AIAgent", side_effect=limited):
            resumed = tick(_scheduler(parent, dispatched), capacity=3)
            if dispatched:
                _settled(dispatched[-1])

    state, pinned, record = _db_rows(parent)[sid]
    if parent_moved_on in ("new_work_other_repo", "new_work_same_repo"):
        assert resumed == [sid] and record["auto_attempts"] == 1
        return
    assert (resumed, state, pinned) == ([], SUPERSEDED, 1), record.get("auto_note")
    assert len(limited.turns) == 1  # the old child never ran again
    assert record["auto_note"]


def test_stop_on_a_waiting_child_dismisses_it_and_releases_its_pin(tmp_path):
    from agent.subagents.spawn import delegate_task
    from agent.subagents.auto_resume import tick
    from tools.terminal_tool import record_session_cwd

    _enable()
    parent, dispatched = _parent(), []
    parent._current_task_id = "parent-task"
    record_session_cwd("parent-task", str(_repo(tmp_path, "repo")))
    with patch("run_agent.AIAgent", side_effect=_AlwaysLimited()):
        out = json.loads(delegate_task(tasks=[{"goal": "write the parser"}], background=True, parent_agent=parent))
        _settled(out["delegation_id"])
        sid = out["subagent_ids"][0]
        stopped = json.loads(delegate_task(action="stop", subagent_id=sid, parent_agent=parent))
        assert tick(_scheduler(parent, dispatched), capacity=3) == []
    assert stopped["status"] == "dismissed", stopped
    state, pinned, record = _db_rows(parent)[sid]
    assert (state, pinned, dispatched) == ("stopped", 0, [])
    assert record["auto_note"] == "dismissed by its parent"


@pytest.mark.parametrize("at_home", ["a part", "nothing"])
def test_a_transcript_still_being_moved_in_delays_the_resume_and_does_not_end_it(tmp_path, at_home):
    """``delegation.unit_store: own``: the child's rows are in its unit's store until the gateway has imported them.
    "no saved transcript ... Spawn a new task" would be false then, and one early try must not switch the resume off."""
    import shutil

    from agent.subagents.auto_resume import tick
    from agent.subagents.continuation import continue_subagent
    from agent.subagents.spawn import delegate_task
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_profile_repair, profile_scope
    from tools.delegation_unit_store import STILL_MOVING, open_unit_store, unit_store_dir
    from tools.terminal_tool import record_session_cwd

    _enable()
    model, parent, dispatched = _AlwaysLimited(), _parent(), []
    parent._current_task_id = "parent-task"
    record_session_cwd("parent-task", str(_repo(tmp_path, "repo")))
    with patch("run_agent.AIAgent", side_effect=model):
        out = json.loads(delegate_task(tasks=[{"goal": "write the parser"}], background=True, parent_agent=parent))
        _settled(out["delegation_id"])
        sid, child = out["subagent_ids"][0], model.turns[0]["session_id"]
        home = open_profile_repair(profile_scope(), read_only=False)
        whole = home.export_session_for_move(child)
        if at_home == "nothing":
            home.import_moved_session({**whole, "messages": []}, profile_name="default", replace=True)
        with open_unit_store("deleg_x:1", None) as own:
            own.sessions.create(NewSession(session_id=child, source="subagent"))
            own.messages.append_batch(child, [NewMessage(role="user", content="more than the home store has")])
        by_hand = json.loads(continue_subagent(sid, "go on", parent, background=True))["error"]
        assert STILL_MOVING in by_hand and "deleg_x_1" in by_hand and "Spawn a new task" not in by_hand
        tick(_scheduler(parent, dispatched), capacity=3)
        _state, _pinned, record = _db_rows(parent)[sid]
        assert (dispatched, record.get("auto_off"), record.get("auto_attempts") or 0) == ([], None, 0), "refunded"
        assert STILL_MOVING in record["auto_note"]
        shutil.rmtree(unit_store_dir(profile_scope().profile_dir, "deleg_x:1"))  # the import has finished
        home.import_moved_session(whole, profile_name="default", replace=True)
        tick(_scheduler(parent, dispatched), capacity=3)
        assert len(dispatched) == 1
        _settled(dispatched[0])


def test_a_leftover_store_with_no_readable_file_holds_back_only_the_children_of_its_unit(tmp_path):
    """Nothing in such a store says whose it is. The child's record names the unit it ran in; a store of any other
    unit does not refuse its continue, with ``delegation.unit_store: home`` too (t_0ce5befd, reader fault 7)."""
    import shutil

    from agent.subagents.continuation import continue_subagent
    from agent.subagents.spawn import delegate_task
    from persistence_assembly import profile_scope
    from tools.delegation_unit_store import STILL_MOVING, unit_store_dir
    from tools.terminal_tool import record_session_cwd

    def _unreadable(unit_id):
        directory = unit_store_dir(profile_scope().profile_dir, f"{unit_id}:g0:0000aaaa")
        directory.mkdir(parents=True)
        for name in ("state.db", "unit.json"):
            (directory / name).write_bytes(b"not a database" * 500)
        return directory

    _enable()
    model, parent = _AlwaysLimited(), _parent()
    parent._current_task_id = "parent-task"
    record_session_cwd("parent-task", str(_repo(tmp_path, "repo")))
    with patch("run_agent.AIAgent", side_effect=model):
        out = json.loads(delegate_task(tasks=[{"goal": "write the parser"}], background=True, parent_agent=parent))
        _settled(out["delegation_id"])
        sid = out["subagent_ids"][0]
        record = _db_rows(parent)[sid][2]
        own = _unreadable(record.get("unit_id") or record["delegation_id"])
        refused = json.loads(continue_subagent(sid, "go on", parent, background=True))
        assert STILL_MOVING in refused["error"] and own.name in refused["error"]
        shutil.rmtree(own)
        _unreadable("deleg_of_another_parent")
        went_on = json.loads(continue_subagent(sid, "go on", parent, background=True))
        assert "error" not in went_on, went_on
        _settled(went_on["delegation_id"])


def _forget_unit_store(parent, sid):
    """The child's record as versions before ``unit_store`` wrote it."""
    holder = raw_holder(parent.persistence)
    with holder._lock:
        holder._conn.execute("UPDATE resumable_subagents SET record_json = json_remove(record_json, '$.unit_store')"
                             " WHERE subagent_id = ?", (sid,))
        holder._conn.commit()


@pytest.mark.parametrize("written_by", ["this version", "an older one"])
@pytest.mark.parametrize("mode", ["home", "own"])
def test_a_grandchild_is_held_by_the_unreadable_store_it_wrote_to(mode, written_by):
    """A child joined inside a unit's child writes the outer unit's store, while its record names only its own inline
    delegation (Prism f7cd5e929c6f): it went on from the part of its transcript that had reached the home store."""
    import shutil

    from agent.subagents.continuation import continue_subagent
    from agent.subagents.spawn import delegate_task
    from persistence_assembly import profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session
    from tools.delegation_unit_store import STILL_MOVING, open_unit_store, unit_store_dir

    _enable(unit_store=mode)
    model, parent, attempt = _ScriptedModel(), _parent(), "deleg_outer:g0:0000aaaa"
    with patch("run_agent.AIAgent", side_effect=model):
        with open_unit_store(attempt, parent.session_id) as own:
            out = json.loads(delegate_task(tasks=[{"goal": "write the parser"}], background=False,
                                           parent_agent=_parent(db=own)))
        (sid, (_state, _pinned, record)), = _db_rows(parent).items()
        assert "deleg_outer" not in (record["unit_id"], record["delegation_id"]), out
        if written_by == "an older one":
            _forget_unit_store(parent, sid)
        seed_session(parent.persistence, record["session_id"], "subagent", parent_session_id=parent.session_id)
        seed_messages(parent.persistence, record["session_id"], {"role": "user", "content": "write the parser"})
        directory = unit_store_dir(profile_scope().profile_dir, attempt)
        for name in ("state.db", "unit.json"):
            (directory / name).write_bytes(b"not a database" * 500)
        refused = json.loads(continue_subagent(sid, "go on", parent, background=True))
        assert STILL_MOVING in refused.get("error", "") and directory.name in refused["error"], refused
        directory.rename(directory.with_name("deleg_outer_g0_0000bbbb"))  # another attempt's
        if written_by == "an older one":  # nothing says that it is another's
            assert STILL_MOVING in json.loads(continue_subagent(sid, "go on", parent, background=True)).get("error", "")
            shutil.rmtree(directory.parent)
        went_on = json.loads(continue_subagent(sid, "go on", parent, background=True))
        assert "error" not in went_on, went_on
        _completion(went_on["delegation_id"])
