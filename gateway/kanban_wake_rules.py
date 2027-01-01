"""The skill rules a wake helper of each row needs, quoted into its brief (t_a4c738df).

Every quote is a contiguous passage of the named file, line breaks aside: edit the skill first, then copy the passage
here. The rows' quotes follow what 1,661 helpers opened on 2026-12-31 (``boomerang`` SKILL.md in 80% of them).
"""
from __future__ import annotations

from typing import Iterable

_WAKES = "boomerang/references/auto-handled-kanban-wakes.md"
_PRISM = "boomerang/references/prism-sendback-child-reads.md"
_BLOCKED = "boomerang/references/blocked-assess-child-reads.md"
_OWN_RED = "boomerang/references/own-red-child-reads.md"
_DIRTY = "boomerang/references/dirty-pr-child-reads.md"
_TRAIN = "boomerang/references/main-train-inherited-replay-red-child-reads.md"
_WORKER = "kanban-worker/SKILL.md"

_MOVED = (_WAKES, (
    "re-read the card's status, assignee and the PR head twice, first and again right before the verdict.",
    "A moved card or head means `surface` with \"no action needed\" and your read of the old head as carry-forward "
    "evidence; any write verdict is refused as `state moved`."))

#: wake row -> ((skill file, (quote, ...)), ...)
ROW_RULES = {
    "completed": (
        (_WAKES, (
            "On an already-`done` card `complete` is the right verdict: the executor writes only the verification "
            "receipt (`request_changes` is refused on a done card). Do not comment on the card yourself; a comment is a "
            "newer event and can read as `state moved`. Stage any correction as a file.",)),
        ("boomerang/references/completed-draft-pr-child-reads.md", (
            "If the card is still `done`, surface a confirmed defect with the exact send-back item in the summary",
            "If the PR matches the card and only an operator ruling remains, surface that decision.")),
        ("boomerang/references/research-report-card-child-reads.md", (
            "List each \"check this first\" or \"I could not\" line. When a read-only query on the live host answers it, "
            "run it. This is the part the owner cannot get from the report.",
            "`operator-read: required` or \"Done when the operator has read\" means `surface`: a child's read is not "
            "the operator's.")),
    ),
    "own_repo_review_red": (
        _MOVED,
        (_WAKES, (
            "A child on a dirty-PR `own_repo_review_red` wake answers with the rebase/conflict read, never a claim that "
            "the red is inherited.",)),
        (_DIRTY, (
            "`budget_gate` (D4) withholds every machine send-back once the budget is spent and hands the three choices "
            "to the operator; only an operator send-back passes. A child's `request_changes` would be a machine "
            "send-back past that gate. Surface, lead with the choice, and stage the tested resolution so either choice "
            "is one step.",
            "`ls cache/scratch/del-*/` for the card before building anything.")),
    ),
    "own_repo_review_all_keys_answered": (_MOVED,),
    "own_repo_review_human": (
        _MOVED,
        (_OWN_RED, (
            "Read the card's newest owner comment before choosing the action.** When it says an outside read of this "
            "head is running, or \"no worker action until my answer\", the action is `surface` with a draft to fold in.",
            "Count causes, not labels.",
            "An OWN label whose reason is \"lint names <file>, in the PR's diff\" is a file match, not a finding "
            "match.")),
        ("boomerang/references/prism-refused-check-child-reads.md", (
            "Prism refused the PR. No review exists at the head, nothing is owed by the worker, the verdict is "
            "`surface`.",)),
        ("boomerang/references/merged-mid-read-child-reads.md", (
            "Once merged, finish as an after-merge read. The verdict is `surface`; a send-back no longer applies.",)),
    ),
    "review_park_return": (
        (_WAKES, (
            "Ask whether the acceptance it parked on can still arrive.",
            "An acceptance that cannot arrive is `surface`, never `comment_why_waits`.")),
        ("boomerang/references/park-return-train-watcher-child-reads.md", (
            "An empty watcher log is normal.** The wrapper captures each suite's output with `$(...)`, so `log` stays 0 "
            "bytes until the first suite returns. `rc` absent plus a live pid (`pgrep -fl accept-<pr>`) means it is "
            "still in WAIT.",
            "Say when the watcher will end and how.")),
        _MOVED,
    ),
    "changes_requested": (
        (_WAKES, (
            "The dispatcher re-claims a sent-back card within seconds (`claimed` then `spawned` under the implementer), "
            "and the claim recorded status `ready`, so `redispatch` is refused as `state moved`.",
            "Answer `surface` with \"no board action needed\" and spend the turn on what the board does not show: is the "
            "send-back on the card verbatim, and can each asked change work where the changed code RUNS (the job's "
            "checkout, interpreter and env), not only in a full checkout.")),
        (_PRISM, (
            "Re-read `pulls/<N> .head.sha` before every measurement",
            "The route's card comment strips backticks from the finding body and cuts the repro",
            "Get the exact string on the Studio with `python3.14 scripts/prism-finding.py <key>`.",
            "Run the exact repro at the new head, then the mirror image.** A worker fixes the string Prism printed.")),
    ),
    "blocked_assess": (
        (_BLOCKED, (
            "`retry` re-runs the same worker, so it is right only when you have measured the prerequisite as met. "
            "Everything else is `surface`, and the value of the run is what the worker's comment does not say. Read-only "
            "throughout; never run `sudo` to see whether it would work.",
            "A `ruling:<name>` predicate means the owner's written ruling opens it; a child cannot supply that.",
            "Re-measure the prerequisite on the host it names, with the same call the consumer makes, not only the "
            "worker's description",
            "Ask whether it clears with nobody acting, and when. Give the estimate with its inputs and say it is one",
            "Re-read the card's status and newest event right before the verdict.")),
    ),
    "crash_first_occurrence": (
        (_WORKER, (
            "`outcome: \"timed_out\"` — the previous attempt hit `max_runtime_seconds`.",
            "`outcome: \"crashed\"` — OOM or segfault.",
            "`outcome: \"spawn_failed\"` + `error: \"...\"` — usually a profile config issue (missing credential, bad "
            "PATH).")),
        (_WAKES, (
            "The child cannot pause to ask.** `clarify` and re-forking are refused at dispatch; if it needs guidance the "
            "whole wake comes back to the session with its reason.",)),
    ),
    "review_deadman": (
        _MOVED,
        (_WAKES, (
            "a sibling `own_repo_review_human` child is usually mid-read on the same head. Find it before you export "
            "anything.",
            "`boomerang_handback_delivered` events with no operator comment after them mean the owner's turn queue is "
            "behind, not that the surface was lost: still `surface` (never `comment_why_waits` to quiet the deadman), "
            "run nothing on the PR tree, and report only the delta.",
            "the owner's last comment says the stamp waits on a test run of theirs: check that run is alive first.",
            "the conflict is the operator's send-back, not a reason to stop reading.")),
    ),
    "mechanical_wake": (
        (_WAKES, (
            "read what the watcher's script checks before repeating its last log line.** `var/detached/<job>/script` and "
            "`job.json` sit beside the log (`obligation: null` = no obligation row to read).",)),
        (_TRAIN, (
            "`carried_from: before range` means the tree was already red when this commit landed. The replay names the "
            "first commit of its range that shows the red, not the commit that caused it. Do not trust that line alone: "
            "prove it.",
            "Any miss is `surface`: a failure in the PR's own files, no fix on main, a red at or after the fix commit, "
            "or nobody set to read the next train.",
            "No `carried_from` on the verdict line means the red is the PR's own. It can still be `acknowledge` when the "
            "fix is already on main")),
    ),
}


def rules_text(row: str) -> str:
    """The row's quotes under their file names, "" for a row with none."""
    return "\n".join(f"{source}:\n" + "\n".join(f"- \"{quote}\"" for quote in quotes)
                     for source, quotes in ROW_RULES.get(row, ()))


# --- the verdict rules a lean helper's brief carries itself (t_443be00d) ------------------------------------------
# In our words, not quoted: what each action makes ``kanban_boomerang_wake._write_action`` do, and what the executor
# accepts. Change the executor and this text together.

ACTION_MEANINGS = {
    "complete": "the work is done and you verified it. A card in review is closed with your summary; a card that is "
                "already done keeps its state and gets the receipt of your check.",
    "request_changes": "the handback has a gap you can name. The card goes from review back to its worker with your "
                       "`findings`, at least one, each a thing to fix. Refused on a card that is not in review.",
    "redispatch": "the card's own worker should go on with it. The card is sent back or queued again with your summary; "
                  "you do not pick the worker.",
    "retry": "the card is unblocked or queued again, so that its own worker runs again.",
    "handled": "nothing is left to do for this event. A receipt and your summary as one comment are written; the card "
               "stays in review.",
    "comment_why_waits": "the card waits on something outside the operator. One comment with your three `why_waits` "
                         "fields is written; the card stays in review.",
    "acknowledge": "nothing in the event needs the card's owner. A receipt and your summary as one comment are written; "
                   "the card's state does not change and no obligation is claimed or resolved.",
    "approve": "your read passes. One operator APPROVE is stamped at the exact head you name, and the PR then lands. "
               "Refused when the PR is closed, a draft, held, or at another head.",
    "surface": "the owner has to decide or act, or you could not establish one of the other actions. The card's state "
               "does not change; your summary and evidence go to the home session as its starting point, and the summary "
               "to the card as a comment.",
}


def verdict_rules(allowed: Iterable[str], quotes: str) -> str:
    """What the allowed actions mean and what the executor accepts, then ``quotes`` (:func:`rules_text` of the row)."""
    return (
        "What each allowed action means. The gateway does the one write after it checked your verdict:\n"
        + "".join(f"- `{action}`: {ACTION_MEANINGS[action]}\n" for action in sorted(allowed))
        + "Rules for the verdict:\n"
        "- Verify before you decide. Each `evidence` item is one check you ran in this run: the command and its result. "
        "Say what you did not check; never report a check you did not run.\n"
        "- Any other action is refused. Never land, merge or enqueue a PR, arm a lander, edit config or touch another "
        "card. The only board write you have is a comment, marked as a subagent's. Post the ones the steps below ask for; "
        "any other is rarely needed, because the gateway writes your summary, and it can read as `state moved`.\n"
        "- When in doubt, `surface`. You cannot ask a question or start a fork: if you need guidance, `surface` and say "
        "what you need.\n"
        "- Read the card's status and its PR's head again right before the verdict. If the card was sent back, got a new "
        "run or changed status, or the head moved, any write is refused as `state moved`: `surface` what you found.\n"
        "- The verdict names no card, PR, status or worker: the gateway takes those from the event and the live board.\n"
        "- Exactly one verdict block, with the nonce below, valid JSON, nothing after it. No block, two blocks or a "
        "wrong nonce: nothing is written and the event goes to the home session unhandled.\n"
        "- `summary` is one line that stands on its own; the card keeps its first 300 characters.\n"
        + (f"For this kind of event, quoted from the skill files named (no need to load them):\n{quotes}\n" if quotes else ""))
