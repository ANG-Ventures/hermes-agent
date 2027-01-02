"""The bookkeeping a wake helper may ask for on one chat's cards, behind that chat's switch (t_c9994094).

Owner, Discord 1588587377499177040: a trial. A helper has no board access. It returns a verdict, and the executor of
``kanban_boomerang_wake`` asks :func:`plan` whether the verdict may be applied, then :func:`write` to apply it.

Switch: ``delegation.boomerang.wake_child.wide_actions.<home session id>: true``, read at every use, for the session of
the chat that the event resolves to. Anything but a plain true, or a config that cannot be read, is off, and then nothing
here changes what a helper may do. Each action also has a stop file under ``state/`` (:data:`STOP_FILES`) that refuses it
for every chat.

``close`` asks the card closer itself (hermes-home ``kanban-review-merge-pass.py --dry-run --pr``, which writes nothing)
and repeats none of its rules. That dry run leaves out one gate of the live pass, the operator's read of a merged prose
PR, so ``prose_read_gate.py`` is asked as the cron closer asks it.

No verdict starts a worker: ``close`` refuses a card that others wait for, ``resolve_obligation`` an obligation that a card
waits for, and ``park`` takes only a card in review, which comes back to review.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, NamedTuple, Optional

from gateway import kanban_boomerang_yes as _yes

logger = logging.getLogger(__name__)

CLOSE, PARK, RESOLVE, DROP, NOTE = "close", "park", "resolve_obligation", "drop_followup", "note"
#: The comment is the whole action: ``kanban_wake_receipt.commit`` writes it with the receipt, both or neither.
COMMENT_ONLY = frozenset({DROP, NOTE})
#: wake row -> the actions the switch adds to ``kanban_boomerang_wake.ALLOWED``.
ADDED = {
    "completed": frozenset({DROP, NOTE}),
    "mechanical_wake": frozenset({CLOSE, PARK, RESOLVE, DROP, NOTE}),
    "review_park_return": frozenset({CLOSE, PARK, DROP}),
}
ACTIONS = frozenset().union(*ADDED.values())
#: Present, or unreadable = the action is refused for every chat and the event goes to the chat. Read at every verdict.
STOP_FILES = {action: f"boomerang-wake-{action.replace('_', '-')}.disabled" for action in ACTIONS}
CLOSER_TIMEOUT_S = 120
WOULD_CLOSE = "WOULD-CLOSE"
#: What may end a park early. Every other ``unblock_when`` kind waits for a person or a host: the chat decides those.
PARK_PREDICATES = ("pr_merged", "card_done")
_DROP_WORDS = 3   # close_receipts.py takes no shorter reason

_BRIEF = {
    CLOSE: ("close: the card's work is merged and nothing on it is open. The card closer is asked first, and when it says "
            "no the event goes to the chat with its reason. Not for a card with an open PR, a `merge-hold:` comment or "
            "`operator-read: required`. When the event is a job's open obligation that is settled too, add "
            "\"resolve_obligation\": \"<why it is settled>\"."),
    PARK: ("park: a card in review waits for something that comes by itself. Add \"park\": {\"until\": \"<ISO time or "
           "+6h>\"}, the time it comes back at the latest, and when one event ends the wait sooner also "
           "\"unblock_when\": \"pr_merged:<owner/repo#n>\" or \"card_done:<card id>\" in the same object. The summary is "
           "the reason. Not when it waits for a person's answer."),
    RESOLVE: ("resolve_obligation: the finished job of this event left an open obligation and nothing is left to do for "
              "it. The summary is the reason. Not when the job must be fixed or run again."),
    DROP: ("drop_followup: a follow-up in the last handback needs no card, because it is done, a duplicate or a known "
           "limit. Add \"drops\": [{\"item\": \"<its whole line, unchanged>\", \"why\": \"<3 or more words>\"}]. Not for "
           "work that must still happen: the chat makes the card."),
    NOTE: ("note: the event needs no action, but the card should say what you found. The summary is the comment. Not when "
           "somebody has to act on it."),
}


class Plan(NamedTuple):
    """A verdict that passed every check, ready to write."""
    pr: str = ""                        # close: the merged PR, owner/repo#n
    obligation: Any = None              # the job's own open obligation, when the verdict settles it
    until: int = 0                      # park
    reason: str = ""                    # park, resolve_obligation
    lines: tuple = ()                   # drop_followup: the comment's lines


class Refused(RuntimeError):
    """The verdict may not be applied; the text says why and goes to the chat."""


# --- the switch ---------------------------------------------------------------------------------------------------

def on(entry: dict) -> bool:
    """The switch of the chat the event resolved to at dispatch (blocking). An older session id that the card still holds
    decides nothing, and an event without a live chat is off. The config is read strictly: of a file that is broken now,
    the last good copy may still say true."""
    from gateway.kanban_wake_child_route import wake_child_cfg
    from hermes_cli.config_store import ConfigLayer, ConfigStore, OnReadError
    from hermes_cli.kanban_coordinator import away

    try:
        if away() is not None:      # the closer's scripts and the operator's verbs stay with the board's home
            return False
        config = ConfigStore.active().read(ConfigLayer.MERGED, on_error=OnReadError.RAISE, readonly=True)
        chats = wake_child_cfg(config.get("delegation") or {}).get("wide_actions")
    except Exception as exc:  # health: allow BLE001 -- an unreadable switch is off
        logger.warning("kanban wide actions: switch not read, off: %s", type(exc).__name__)
        return False
    return isinstance(chats, dict) and chats.get(entry.get("home_chat_sid") or "") is True


async def at_dispatch(runner: Any, entry: dict) -> bool:
    """Note the session id of the event's chat on the claim, for :func:`on`: a card may hold a session key, an older
    session of the chat or an operator's name instead. True: the chat keeps its helper for a
    ``mechanical_wake`` type that is listed on ``straight_to_chat``."""
    from gateway import kanban_boomerang_wake as ah

    try:
        home = await asyncio.to_thread(ah._entry_home, getattr(runner, "session_store", None), entry,  # noqa: SLF001
                                       entry.get("home_sid") or "")
        entry["home_chat_sid"] = str(getattr(home, "session_id", "") or "")
    except Exception as exc:  # health: allow BLE001 -- a chat that cannot be read has no switch
        logger.warning("kanban wide actions: chat of %s not read: %s", entry.get("task_id"), type(exc).__name__)
    return entry.get("row") == ah.ROW_MECHANICAL_WAKE and await asyncio.to_thread(on, entry)


def added(entry: dict) -> frozenset:
    """The actions the switch adds for this event; empty while it is off."""
    more = ADDED.get(entry.get("row") or "", frozenset())
    return more if more and on(entry) else frozenset()


def brief(more: frozenset) -> str:
    if not more:
        return ""
    return ("For this chat you may also return the actions below. Where a line above refuses every other action or says "
            "that you cannot close, park or resolve, these lines win. You still write nothing yourself: the gateway checks the verdict and does it. "
            "Return `surface` for anything that needs a ruling, a landing, hands-on work or the owner.\n"
            + "".join(f"- {_BRIEF[action]}\n" for action in sorted(more)))


# --- may it be applied? -------------------------------------------------------------------------------------------

def plan(kb: Any, conn: Any, entry: dict, verdict: dict) -> Plan:
    """Every check of a wide verdict (blocking: a close reads GitHub and runs the closer). Raises :class:`Refused`."""
    action, tid = verdict["action"], entry["task_id"]
    _not_stopped(action)
    task = kb.get_task(conn, tid)
    if task is None or task.status == "archived":
        raise Refused("the card is gone or archived")
    if action == CLOSE:
        return _plan_close(kb, conn, entry, verdict, task)
    if action == PARK:
        return _plan_park(kb, verdict, task)
    if action == RESOLVE:
        own = _job_obligation(kb, conn, entry)
        _starts_nothing(kb, conn, tid, action, own)
        return Plan(obligation=own, reason=_line(verdict.get("summary")))
    if action == DROP:
        return Plan(lines=_drop_lines(kb, entry, verdict))
    return Plan()


def prepare(kb: Any, conn: Any, entry: dict, verdict: dict, moved: Any) -> None:
    """Plan a wide verdict right before its write. ``moved``: the executor's own check, asked again because the closer's
    answer takes seconds."""
    if verdict["action"] not in ACTIONS:
        return
    verdict["_plan"] = plan(kb, conn, entry, verdict)
    if why := moved(entry, kb, conn, verdict["action"]):
        raise RuntimeError(why)


def _line(text: Any) -> str:
    return " ".join(text.split()) if isinstance(text, str) else ""


def _not_stopped(action: str) -> None:
    from hermes_constants import get_default_hermes_root

    # The verdict runs in its chat's profile; the stop for every chat is the file of the installation.
    if _yes._stop(STOP_FILES[action]) or _yes._stop(STOP_FILES[action], get_default_hermes_root()):  # noqa: SLF001
        raise Refused(f"{action} is stopped (state/{STOP_FILES[action]} present or unreadable)")


def _event_payload(kb: Any, conn: Any, entry: dict) -> dict:
    events = kb.list_events(conn, entry["task_id"])
    return next((ev.payload for ev in events if ev.id == int(entry["event_id"])), None) or {}


def _job_obligation(kb: Any, conn: Any, entry: dict) -> Any:
    """The one open, unheld obligation that the finished job of this event left on this card."""
    from hermes_cli import kanban_work_obligations as obligations

    payload = _event_payload(kb, conn, entry)
    found = None
    if payload.get("source") == "detached-run":
        found = obligations.get_by_source(conn, entry["task_id"], str(payload.get("episode") or ""))
    elif payload.get("source") == "obligation-reconciler" and len(payload.get("obligations") or []) == 1:
        found = next((ob for ob in obligations.list_obligations(conn, task_id=entry["task_id"])
                      if ob.id == payload["obligations"][0] and ob.source_key.startswith("detached:")), None)
    if found is None:
        raise Refused("the event names no obligation of one finished job")
    if found.state != "open_unclaimed":
        raise Refused(f"obligation {found.id} is {found.state}, not open and unheld")
    return found


def _plan_park(kb: Any, verdict: dict, task: Any) -> Plan:
    from hermes_cli.kanban_db_waits import _early_exits, parse_spec

    if task.status != "review":
        raise Refused(f"only a card in review can be parked; this one is {task.status} and could come back to a worker")
    asked = verdict.get("park")
    until, event = (asked.get("until"), asked.get("unblock_when")) if isinstance(asked, dict) else (None, None)
    if not isinstance(until, str) or not until.strip():
        raise Refused("the park names no time it ends at (park.until)")
    try:
        at = kb.parse_wake_at(until)
        kind, target = parse_spec(event) if event else ("", None)
    except (ValueError, TypeError, AttributeError) as exc:
        raise Refused(f"the board does not take the end of this park: {exc}") from exc
    if at <= time.time():
        raise Refused(f"the park would end in the past ({until})")
    reason = _reason(verdict)
    if event:
        if kind not in PARK_PREDICATES or re.search(r"\s", target or ""):
            raise Refused(f"a helper's park ends on {' or '.join(PARK_PREDICATES)}, not on {_line(event)!r}")
        reason += f"\nunblock_when: {kind}:{target}"
    # The board also reads the reason and, when that names nothing, the card's body.
    ends = {spec[0] for spec in _early_exits(at, reason, task.body)}
    if ends - set(PARK_PREDICATES):
        raise Refused(f"the board would end this park on {', '.join(sorted(ends))}, which a helper may not choose")
    return Plan(until=at, reason=reason)


def _reason(verdict: dict) -> str:
    """The verdict's summary for a board field: the executor's own cut, and no wait predicate of its own."""
    from gateway.kanban_boomerang_wake import MARKER, _comment_text

    said = _comment_text(verdict.get("summary"))
    if not said:
        raise Refused("the verdict gives no reason")
    return f"{MARKER} {re.sub(r'(?i)unblock_when', 'unblock-when', said)}"


# --- drop_followup ------------------------------------------------------------------------------------------------

def _drop_lines(kb: Any, entry: dict, verdict: dict) -> tuple:
    """One ``- <item> dropped -- <why>`` line per drop. An item must be open by the closer's own reading."""
    drops = verdict.get("drops")
    if not isinstance(drops, list) or not drops:
        raise Refused("the verdict names no follow-up to drop (drops)")
    said = _closer_script("lib/close_receipts.py", "check", "--db", str(kb.kanban_db_path(entry.get("board"))),
                          entry["task_id"])
    open_items = {ln.strip() for ln in said.splitlines() if ln.startswith("- ")}
    lines = []
    for drop in drops:
        item, why = (str(drop.get("item") or "").strip(), _line(drop.get("why"))) if isinstance(drop, dict) else ("", "")
        item = item if item.startswith("- ") else f"- {item}"
        if item not in open_items:
            raise Refused(f"not an open follow-up of the last handback: {item[:120]}")
        if len(why.split()) < _DROP_WORDS:
            raise Refused(f"a dropped follow-up needs a reason of {_DROP_WORDS} or more words: {item[:120]}")
        lines.append(f"{item} dropped -- {why}")
    return tuple(dict.fromkeys(lines))


# --- close --------------------------------------------------------------------------------------------------------

def _closer_script(name: str, *args: str) -> str:
    """Stdout of one of hermes-home's closer scripts. One that is missing, slow or fails refuses the verdict."""
    from hermes_constants import get_default_hermes_root

    script = Path(get_default_hermes_root()) / "scripts" / name
    if not script.is_file():
        raise Refused(f"the closer's {name} is not installed")
    # As kanban_boomerang_yes: the child must not pass for a helper or a worker.
    env = {k: v for k, v in os.environ.items() if k not in ("HERMES_DELEGATED_CHILD_CONTEXT", "HERMES_KANBAN_TASK")}
    try:
        # The gateway's own interpreter, as the live merge pass has it: one without PyYAML reads every record switch as
        # off, and so can answer otherwise than the live closer does.
        proc = subprocess.run([sys.executable, str(script), *args], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
                              timeout=CLOSER_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refused(f"the closer's {name} did not run: {type(exc).__name__}") from exc
    if proc.returncode:
        said = (proc.stderr or "").strip().splitlines()
        raise Refused(f"the closer's {name} failed, rc {proc.returncode}: {said[-1][:200] if said else 'no message'}")
    return proc.stdout


def _plan_close(kb: Any, conn: Any, entry: dict, verdict: dict, task: Any) -> Plan:
    from gateway.kanban_wake_queue import merge_hold
    from hermes_cli import kanban_work_obligations as obligations
    from hermes_cli.kanban_operator_read import REQUIRED_RE
    from hermes_cli.kanban_records_pr_state import card_held

    tid = task.id
    if task.status != "review":
        raise Refused(f"the card closer closes cards in review; this one is {task.status}")
    if merge_hold(tid, lambda: kb.list_comments(conn, tid), lambda: card_held(conn, tid)):
        raise Refused(_yes.MERGE_HOLD_REFUSAL)
    if REQUIRED_RE.search(task.body or ""):
        raise Refused("the card says operator-read: required")
    own, why = None, _line(verdict.get(RESOLVE))
    if why:
        _not_stopped(RESOLVE)
        own = _job_obligation(kb, conn, entry)
    left = [ob.id for ob in obligations.list_obligations(conn, task_id=tid, open_only=True) if not own or ob.id != own.id]
    if left:
        raise Refused(f"the card has an open obligation: {', '.join(left)}")
    _starts_nothing(kb, conn, tid, CLOSE, own)
    return Plan(pr=_closer_agrees(kb, conn, entry), obligation=own, reason=why)


def _starts_nothing(kb: Any, conn: Any, tid: str, action: str, obligation: Any) -> None:
    """Refuse a write that could start an open card: one that waits for ``obligation``, or for the close of this card by a
    link or a park. Asked in the plan and again at the write, because the closer runs in between."""
    from hermes_cli.kanban_db_board_registry import KanbanBoardUnreadable, parked_on

    try:
        if obligation and (waiting := parked_on("obligation_resolved", obligation.id)):
            raise Refused(f"resolving obligation {obligation.id} could start {', '.join(waiting)}, which waits for it")
        if action != CLOSE:
            return
        linked = [child for child, kind in kb.child_links(conn, tid) if (kind or kb.DEFAULT_LINK_KIND) in kb.GATING_LINK_KINDS
                  and kb.get_task(conn, child).status not in ("done", "archived")]
        if waiting := list(dict.fromkeys(linked + parked_on("card_done", tid))):
            raise Refused(f"closing it could start {', '.join(waiting)}, which waits for it")
    except KanbanBoardUnreadable as exc:
        raise Refused(f"whether a parked card waits for it could not be read: {exc}") from exc


def _closer_agrees(kb: Any, conn: Any, entry: dict) -> str:
    """A merged PR that is the card's own, once the card closer has said that it would close the card."""
    from hermes_cli.kanban_open_pr import extract_pr_refs, split_fleet

    tid, event = entry["task_id"], _event_payload(kb, conn, entry)
    named = f"{event['repo']}#{event['pr']}" if event.get("repo") and event.get("pr") else ""
    recorded = kb._card_recorded_pr_refs(conn, tid)  # noqa: SLF001
    merged = []
    for ref in split_fleet(extract_pr_refs(*recorded, entry.get("pr"), named))[0]:
        name, live = f"{ref.repo}#{ref.number}", _yes.pr_read_fn(ref.repo, int(ref.number))
        if not live:
            raise Refused(f"PR {name} could not be read")
        if live["state"] == "open":
            raise Refused(f"PR {name} is open")
        if live["state"] == "merged":
            merged.append((ref, name, live["head"]))
    if not merged:
        raise Refused("the card closer closes a card on its merged PR, and the card names none")
    said = [ln.strip() for ln in _closer_script("kanban-review-merge-pass.py", "--dry-run", "--pr", merged[0][1]).splitlines()
            if ln.strip().startswith(f"{tid} | ")]
    if not said:
        raise Refused("the card closer gives no verdict on this card")
    for line in said:
        answer = line.split(" | ", 2)[-1]
        if re.split(r" \| |; ", line)[-1] != WOULD_CLOSE:
            raise Refused(f"the card closer says: {answer[:300]}")
    for ref, name, head in merged:
        held = _closer_script("prose_read_gate.py", "--db", str(kb.kanban_db_path(entry.get("board"))), tid, ref.repo,
                              str(ref.number), head).strip()
        if held:
            raise Refused(f"the card closer says: {held.splitlines()[-1][:300]} ({name})")
    return _tied_to_card(tid, [name for _ref, name, _head in merged])


def _tied_to_card(tid: str, merged: list) -> str:
    """The first PR that the board's own check ties to this card. The close asks it again; asked here, a refusal comes
    before any write."""
    from hermes_cli.kanban_survivor import SurvivorUnavailable, _verified_explicit

    why = ""
    for name in merged:
        try:
            _verified_explicit(tid, None, name)
            return name
        except SurvivorUnavailable as exc:
            why = str(exc)
    raise Refused(f"the board cannot tie the merged PR to this card: {why[:300]}")


# --- the write ----------------------------------------------------------------------------------------------------

def write(kb: Any, conn: Any, entry: dict, verdict: dict, summary: str) -> None:
    """The board write of a planned verdict, inside the executor's ``mutation_actor``; nothing for :data:`COMMENT_ONLY`,
    which the receipt's transaction writes. What the board says against it is raised as :class:`Refused`."""
    try:
        _write(kb, conn, entry, verdict, summary)
    except Exception as exc:
        raise Refused(f"write refused: {exc}") from exc


def _write(kb: Any, conn: Any, entry: dict, verdict: dict, summary: str) -> None:
    action, tid, made = verdict["action"], entry["task_id"], verdict["_plan"]
    if action in (CLOSE, RESOLVE):
        _starts_nothing(kb, conn, tid, action, made.obligation)
    if made.obligation:
        # Before a close: the board cannot do both in one transaction, and a refusal here leaves the card in review.
        _resolve(conn, made)
    if action == CLOSE:
        try:
            _close(kb, conn, entry, made, summary)
        except Exception as exc:
            if made.obligation:
                raise RuntimeError(f"{exc} (its obligation {made.obligation.id} is already resolved)") from exc
            raise
    elif action == PARK:
        if not kb.block_task(conn, tid, kind="deferred", until=made.until, reason=made.reason):
            raise RuntimeError("park refused")


def drop_comment(entry: dict, verdict: dict) -> tuple:
    """``(author, text)`` of a drop. An operator's label, because close_receipts.py counts no other answer. The mark comes
    first: without it the comment would count as the operator acting on the card, and end the closer's hold after an
    operator's park."""
    from gateway.kanban_boomerang_wake import MARKER

    head = f"{MARKER} {DROP} (delegation {entry['delegation_id']})"
    return _yes.APPROVE_BY, "\n".join((head, *verdict["_plan"].lines))


def _resolve(conn: Any, made: Plan) -> None:
    from hermes_cli import kanban_work_obligations as obligations

    obligations.resolve(conn, made.obligation.id, f"dropped: {made.reason}", expected_gen=made.obligation.holder_gen)


def _close(kb: Any, conn: Any, entry: dict, made: Plan, summary: str) -> None:
    from gateway.kanban_boomerang_wake import MARKER, VIA

    tid = entry["task_id"]
    repo, _, number = made.pr.partition("#")
    metadata = {"via": VIA, "delegation_id": entry["delegation_id"]}
    contract = str(kb.get_task(conn, tid).completion_contract or "")
    if "/" in contract:   # a card with a PR contract completes only with its PR named
        metadata["published_pr"] = contract if "/pull/" in contract else f"https://github.com/{repo}/pull/{number}"
    # No ``survivor_unbound``: a PR that the board cannot tie to this card is for the chat to judge.
    done = kb.complete_task(conn, tid, summary=f"{MARKER} {summary}", metadata=metadata, survivor_pr=made.pr,
                            expect_status="review")
    status = kb.get_task(conn, tid).status
    if not done or status != "done":
        raise RuntimeError(f"the board did not close the card, it is {status}")


# --- what the card and the chat read ------------------------------------------------------------------------------

_DONE = {CLOSE: "closed", PARK: "parked", RESOLVE: "resolved the job's obligation on", DROP: "dropped a follow-up of",
         NOTE: "left a note on", "acknowledge": "acknowledged an event of", "comment_why_waits": "said why it waits:"}


def detail(verdict: dict) -> str:
    """What the card comment says besides the summary."""
    made = verdict.get("_plan")
    if not made:
        return ""
    parts = [f"PR {made.pr}"] if made.pr else []
    if made.until:
        parts.append(f"until {time.strftime('%Y-%m-%d %H:%M %Z', time.localtime(made.until))}")
    parts += [ln for ln in made.reason.splitlines()[1:]] if made.until else []
    parts += [f"obligation {made.obligation.id}"] if made.obligation else []
    return "".join(f"; {part}" for part in parts)


def chat_line(entry: dict, action: str, summary: str) -> str:
    """The finished event as its chat reads it with its next message."""
    return f"helper {_DONE.get(action, f'finished ({action})')} {entry['task_id']}: {summary}"
