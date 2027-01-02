"""/goal: a standing objective the agent keeps working toward, judged after every turn.

- ``manager``: goal state and its persistence, the judge, completion gates and contracts, and
  ``GoalManager`` (the one object every surface drives, through ``hermes_cli.goal_command``).
- ``kanban_loop``: the kanban worker goal loop (a goal-mode worker driven turn by turn until it
  finishes its card), judged by ``manager``'s judge.
- ``prompts``: the continuation prompts of the turns the loop starts.
- ``pre_turn_probe``: the script the gateway asks before it starts such a turn, and the quiet schedule.
- ``status_due``: the goal status the owner is owed: the prompts that ask for it, how a sent one is seen.
- ``held_wakes``: what ``hermes pause`` holds of a goal until the resume.
- ``freeze``: the digest of a path a frozen gate pins.
- ``gate_scope``: where a gate runs and with which environment.
- ``rotation``: a judged goal or loop write that raced a rotating compression lands on the continuation.
"""
import hermes_cli.goal_judge_chain  # loaded with the judge's caller, so both come from one tree (t_ea52c190)
from hermes_cli.goals.kanban_loop import (
    KANBAN_GOAL_CONTINUATION_TEMPLATE,
    KANBAN_GOAL_FINALIZE_TEMPLATE,
    run_kanban_goal_loop,
)
from hermes_cli.goals.manager import (
    BLOCKED_VERDICTS,
    clear_goal,
    CONTINUATION_PROMPT_TEMPLATE,
    CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE,
    CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE,
    count_active_delegations,
    DEFAULT_CHECKIN_MINUTES,
    DEFAULT_JUDGE_TIMEOUT,
    DEFAULT_MAX_IDLE_CHECKINS,
    DEFAULT_MAX_INCOMPLETE_TURNS,
    DEFAULT_MAX_TURNS,
    DEFAULT_NO_PROGRESS_TURNS,
    DEFAULT_ORPHAN_GC_DAYS,
    draft_contract,
    DRAFT_CONTRACT_SYSTEM_PROMPT,
    gather_background_processes,
    GOAL_ALREADY_SEEN_KICK,
    goal_judge_available,
    goal_kick_prompt,
    GoalContract,
    GoalGate,
    GoalManager,
    GoalState,
    is_goal_synthetic_event,
    is_goal_synthetic_text,
    judge_goal,
    JUDGE_USER_PROMPT_TEMPLATE,
    JUDGE_USER_PROMPT_WITH_CONTRACT_TEMPLATE,
    JUDGE_USER_PROMPT_WITH_SUBGOALS_TEMPLATE,
    kanban_handoff_rejection,
    last_user_message_content,
    last_user_message_from_db,
    list_active_goal_session_ids,
    load_goal,
    migrate_goal_to_session,
    parse_contract,
    reap_orphaned_goals_and_loops,
    retire_goal,
    run_gate,
    same_active_goal,
    save_goal,
    undo_idle_wake,
)
from hermes_cli.goals.status_due import GOAL_CHECKIN_PREFIX, GOAL_REPORT_LINE, GOAL_REPORT_PREFIX, has_goal_status
from hermes_cli.goals.turn_events import newest_turn_event_at, turn_was_real_event

__all__ = [
    "BLOCKED_VERDICTS",
    "CONTINUATION_PROMPT_TEMPLATE",
    "CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE",
    "CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE",
    "DEFAULT_CHECKIN_MINUTES",
    "DEFAULT_JUDGE_TIMEOUT",
    "DEFAULT_MAX_IDLE_CHECKINS",
    "DEFAULT_MAX_INCOMPLETE_TURNS",
    "DEFAULT_MAX_TURNS",
    "DEFAULT_NO_PROGRESS_TURNS",
    "DEFAULT_ORPHAN_GC_DAYS",
    "DRAFT_CONTRACT_SYSTEM_PROMPT",
    "GOAL_ALREADY_SEEN_KICK",
    "GOAL_CHECKIN_PREFIX",
    "GOAL_REPORT_LINE",
    "GOAL_REPORT_PREFIX",
    "GoalContract",
    "GoalGate",
    "GoalManager",
    "GoalState",
    "JUDGE_USER_PROMPT_TEMPLATE",
    "JUDGE_USER_PROMPT_WITH_CONTRACT_TEMPLATE",
    "JUDGE_USER_PROMPT_WITH_SUBGOALS_TEMPLATE",
    "KANBAN_GOAL_CONTINUATION_TEMPLATE",
    "KANBAN_GOAL_FINALIZE_TEMPLATE",
    "clear_goal",
    "count_active_delegations",
    "draft_contract",
    "gather_background_processes",
    "goal_judge_available",
    "goal_kick_prompt",
    "has_goal_status",
    "is_goal_synthetic_event",
    "is_goal_synthetic_text",
    "judge_goal",
    "kanban_handoff_rejection",
    "last_user_message_content",
    "last_user_message_from_db",
    "list_active_goal_session_ids",
    "load_goal",
    "migrate_goal_to_session",
    "newest_turn_event_at",
    "parse_contract",
    "reap_orphaned_goals_and_loops",
    "retire_goal",
    "run_gate",
    "run_kanban_goal_loop",
    "same_active_goal",
    "save_goal",
    "turn_was_real_event",
    "undo_idle_wake",
]
