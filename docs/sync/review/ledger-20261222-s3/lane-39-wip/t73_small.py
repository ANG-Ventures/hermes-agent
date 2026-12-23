import sys
sys.path.insert(0, "..")
from t73_hunks import File
from t73_store import sub

f = File("hermes_cli/loops.py", "../conf/hermes_cli_loops.py")
f.put(1, f.theirs(1).replace("db.state_meta.get(", "db.state_meta.get_committed("))
f.put(2, f.theirs(2)[:f.theirs(2).index("    def complete_tick(")] + f.ours(2))
f.put(3, f.ours(3).replace("        self._save()\n", "        if not self._save_claimed():\n            return self._claim_lost()\n", 1)
      .replace('or verdict not in {"done", "blocked"}):', 'or verdict not in {"done", *BLOCKED_VERDICTS}):')
      .replace('        self.refresh()\n        s = self._state\n        until,',
               '        from hermes_cli.goals import BLOCKED_VERDICTS\n\n        self.refresh()\n        s = self._state\n        until,'))
f.finish([
    ('''        raw = db.get_meta_committed(key)
        new = _retired_loop_json(raw, session_id=session_id, status=status, reason=reason)
        return new is not None and bool(db.compare_and_set_meta(key, raw, new))''',
     '''        raw = db.state_meta.get_committed(key)
        new = _retired_loop_json(raw, session_id=session_id, status=status, reason=reason)
        return new is not None and db.state_meta.replace(key, raw, new)'''),
    ("    state.status, state.paused_reason, state.awaiting_response = status, reason, False\n",
     "    state.status, state.paused_reason, state.awaiting_response, state.queued_turn = status, reason, False, \"\"\n"),
    ('''        # 2. Evidence-based --until judge (reuses the /goal judge; fail-open).
''', '''        # 2. Evidence-based --until judge (reuses the /goal judge; fail-open), now or after the reply is sent.
'''),
])

sub("hermes_cli/goals/kanban_loop.py", [
    ("import BLOCKED_VERDICTS, DEFAULT_MAX_TURNS, _truncate, judge_goal\n",
     "import (\n    BLOCKED_VERDICTS, DEFAULT_MAX_CONSECUTIVE_TRANSPORT_FAILURES, DEFAULT_MAX_TURNS, _truncate, judge_goal,\n)\n"),
    ('''    as CONTINUE (workers finish via kanban tools, not by parking).
''', '''    as CONTINUE (workers finish via kanban tools, not by parking). After
    ``DEFAULT_MAX_CONSECUTIVE_TRANSPORT_FAILURES`` unreachable-judge evaluations the card is
    blocked (``"paused_judge_unreachable"``) instead of burning the turn budget.
'''),
    ("    nudged_to_finalize = False\n\n    while True:", "    nudged_to_finalize = False\n    consecutive_transport_failures = 0\n\n    while True:"),
    ("_wait, _transport_failed = judge_goal(", "_wait, transport_failed = judge_goal("),
    ('''        if _transport_failed:
            _log(f"kanban goal loop: judge transport failed on turn {turns_used}; stopping")
            return _result("stopped", "judge transport failure")
''', ""),
    ('''        if verdict in BLOCKED_VERDICTS:
''', '''        consecutive_transport_failures = consecutive_transport_failures + 1 if transport_failed else 0
        if consecutive_transport_failures >= DEFAULT_MAX_CONSECUTIVE_TRANSPORT_FAILURES:
            _log(
                f"kanban goal loop: task {task_id} paused because the judge API "
                f"was unreachable {consecutive_transport_failures} times; blocking"
            )
            _block(
                "Goal-mode judge API was unreachable for "
                f"{consecutive_transport_failures} consecutive evaluations. "
                "Worker completion could not be evaluated; retry when the judge "
                f"transport is healthy. Last judge error: {_truncate(reason, 300)}"
            )
            return _result("paused_judge_unreachable", "judge unreachable")

        if verdict in BLOCKED_VERDICTS:
'''),
])

NEW = ["DEFAULT_CHECKIN_MINUTES", "DEFAULT_MAX_IDLE_CHECKINS", "DEFAULT_MAX_INCOMPLETE_TURNS", "DEFAULT_NO_PROGRESS_TURNS",
       "DEFAULT_ORPHAN_GC_DAYS", "GOAL_CHECKIN_PREFIX", "goal_judge_available", "is_goal_synthetic_text",
       "kanban_handoff_rejection", "list_active_goal_session_ids", "reap_orphaned_goals_and_loops", "retire_goal",
       "same_active_goal", "undo_idle_wake"]
import pathlib
import re
p = pathlib.Path("hermes_cli/goals/__init__.py")
s = p.read_text()
m = re.search(r"from hermes_cli\.goals\.manager import \(\n(.*?)\n\)\n", s, re.S)
names = [n.strip(" ,") for n in m[1].split("\n")] + NEW
s = s[:m.start(1)] + "\n".join(f"    {n}," for n in sorted(names, key=str.lower)) + s[m.end(1):]
m = re.search(r"__all__ = \[\n(.*?)\n\]", s, re.S)
names = [n.strip(' ,"') for n in m[1].split("\n")] + NEW
s = s[:m.start(1)] + "\n".join(f'    "{n}",' for n in sorted(names)) + s[m.end(1):]
p.write_text(s)

sub("hermes_cli/goals/progress.py", [
    ('    edited = dict(previous, goal=current["goal"], edited_round_key=current["edited_round_key"])\n',
     '    # ``revision`` counts saves, so the edit\'s own save moves it too.\n'
     '    edited = dict(previous, goal=current["goal"], edited_round_key=current["edited_round_key"],\n'
     '                  revision=current["revision"])\n'),
])
sub("session_rules/automation.py", [
    ("DEFAULT_MAX_TURNS = 250\n",
     "# The /goal turn budget when ``goals.max_turns`` is unset: the fork keeps 20 (upstream moved it to 250).\nDEFAULT_MAX_TURNS = 20\n"),
])
