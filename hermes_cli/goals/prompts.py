"""The goal loop's continuation prompts: what each turn the loop starts is told to do."""
from __future__ import annotations

_STEERING_PRIORITY = (
    "If the user interrupts, address their message before doing more goal work. "
    "Answer questions first; never infer permission to resume from a notification."
)

CONTINUATION_PROMPT_TEMPLATE = (
    "[Continuing toward your standing goal]\n"
    "Goal: {goal}\n\n"
    + _STEERING_PRIORITY + "\n\n"
    "Continue working toward this goal. Take the next concrete step. "
    "If you believe the goal is complete, state so explicitly and stop. "
    "If you are blocked and need input from the user, say so clearly and stop."
)

# With a completion contract: the block tells the agent what "done" means, how to prove it, what
# not to break, scope, and when to stop — so it targets the verification surface.
CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE = (
    "[Continuing toward your standing goal]\n"
    "Goal: {goal}\n\n"
    + _STEERING_PRIORITY + "\n\n"
    "Completion contract:\n"
    "{contract_block}\n\n"
    "Continue working toward the outcome above. Take the next concrete step. "
    "Stay within the stated boundaries and do not violate the constraints. "
    "Before claiming the goal is done, satisfy the Verification criterion and "
    "show the concrete evidence (command output, file contents, test result). "
    "If you hit the stated stop condition or are otherwise blocked and need "
    "user input, say so clearly and stop."
)

# With /goal add criteria: surfaced verbatim to the agent and to the judge.
CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE = (
    "[Continuing toward your standing goal]\n"
    "Goal: {goal}\n\n"
    + _STEERING_PRIORITY + "\n\n"
    "Goal checklist (✓ previously reported, ○ outstanding; recheck if contradicted):\n"
    "{subgoals_block}\n\n"
    "Continue working toward the goal AND all additional criteria. Take "
    "the next concrete step. If you believe the goal and every "
    "additional criterion are complete, state so explicitly and stop. "
    "If you are blocked and need input from the user, say so clearly "
    "and stop."
)

# An idle blocker re-check: one short goal turn that verifies the blocker and does nothing else.
BLOCKER_VERIFY_PROMPT_TEMPLATE = (
    "[Checking the blocker on your paused goal]\n"
    "Goal: {goal}\n"
    "The goal paused waiting on this external condition: {blocker}\n\n"
    "This automated check is not a user reply. Never infer approval. Use read-only tools to confirm the "
    "sign-in or the state the goal needed. Take no other action toward the goal. Reply with what "
    "you found, and say plainly whether the blocker is cleared."
)

# Fed back when a quality gate fails: bounded output is the evidence to repair against (no judge).
GOAL_GATE_FAILED_PREFIX = "[Continuing toward your standing goal — a quality gate failed]\nGoal:"
CONTINUATION_PROMPT_GATE_FAILED_TEMPLATE = (
    GOAL_GATE_FAILED_PREFIX + " {goal}\n\n"
    + _STEERING_PRIORITY + "\n\n"
    "The quality gate command below must pass before this goal can be "
    "declared done, and it just failed (attempt {attempt}/{max_retries}):\n"
    "  $ {command}\n"
    "Exit code: {exit_code}\n"
    "Output (tail):\n"
    "```\n"
    "{output}\n"
    "```\n\n"
    "Fix the underlying problem so this gate passes, then re-run it to "
    "confirm. Do not declare the goal complete while any gate fails. If the "
    "gate itself is wrong or cannot pass, say so clearly and stop."
)

# /goal draft: turn a plain objective into a reviewable contract (after Codex's "draft the goal").
DRAFT_CONTRACT_SYSTEM_PROMPT = (
    "You turn a user's plain-language objective into a structured completion "
    "contract for an autonomous coding agent. The contract has five fields:\n"
    "- outcome: the single end state that must be true when done\n"
    "- verification: the specific test / command / artifact that PROVES the "
    "outcome (must be concrete and checkable)\n"
    "- constraints: what must NOT change or regress\n"
    "- boundaries: which files, dirs, tools, or systems are in scope\n"
    "- stop_when: the condition under which the agent should stop and ask "
    "for human input instead of pushing on\n\n"
    "Infer sensible, specific values from the objective and any project "
    "context implied by it. Prefer concrete verification (a named test "
    "command, a build, a benchmark) over vague phrases. Keep each field to "
    "one or two sentences. If a field genuinely cannot be inferred, use an "
    "empty string for it.\n\n"
    "Reply ONLY with a single JSON object on one line:\n"
    '{"outcome": "...", "verification": "...", "constraints": "...", '
    '"boundaries": "...", "stop_when": "..."}'
)
