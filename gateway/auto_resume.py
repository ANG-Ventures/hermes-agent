"""Safety helpers for gateway interrupted-turn auto-continuation.

There are two distinct resume kinds:

* SIBLING auto-continue resumes a different session amputated by a gateway
  drain timeout.
* SELF resume-handoff starts a fresh synthesized turn for the session that
  intentionally initiated the restart, preserving its handoff note.

This module supports the existing boot-resume scheduler in ``gateway.run``. It
classifies persisted tool-call tails, names the taxonomy, and stores the
SIBLING auto-resume credit per durable checkpoint; it does not schedule turns itself.

Session counters live in a separate sessions-v2 ledger, migrated once from v1.
Rollback to any legacy release is supported: legacy gateways do not enforce the
v2 cap and never open its ledger. Rolling forward resumes from persisted v2
counts (legacy-era attempts are not counted). Legacy repairs cannot erase v2;
a reader whose ledger records that migration actually carried v1 counters, and
then finds those legacy counters gone, warns once and trusts v2. Provenance is
recorded at migration time rather than inferred from a missing legacy key, so a
host that never had legacy counters is never reported as a rollback incident.
The seven-day TTL still intentionally refills the cap.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import tempfile
import threading
from functools import wraps
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from agent.message_metadata import UNANSWERED_VOICE_NOTE_KEY  # noqa: F401  (re-exported)
from hermes_cli.config import cfg_get
from session_rules.recovery import DANGLING_NOTICES, RENAMED_MEMORY_TOOLS, is_projected_orphan
from session_rules.tool_outcomes import is_unfinished_tool_result
from session_rules.turns import STEER_DISPLAY_KIND
from utils.gil import short_switch_interval

logger = logging.getLogger(__name__)

RESUME_KIND_SIBLING = "sibling"
RESUME_KIND_SELF = "self"

_SELF_RESUME_REASONS = frozenset(
    {
        "restart_interrupted",
        "restart_consumed_interrupted",
    }
)


def resume_kind_for_reason(reason: str | None) -> str:
    """Return the authority-table resume kind for a persisted reason."""
    return RESUME_KIND_SELF if reason in _SELF_RESUME_REASONS else RESUME_KIND_SIBLING


def _resume_reason_phrase(reason: str | None) -> str:
    """Map a session ``resume_reason`` to the recovery-note phrase.

    Used both to build the system note injected into the resumed turn and by
    tests, so the wording has a single source of truth (no drift-prone mirror).
    An unrecognized/None reason falls back to the generic phrasing.
    """
    _phrases: dict[str | None, str] = {
        "restart_timeout": "a gateway restart",
        "shutdown_timeout": "a gateway shutdown",
        "reboot_interrupted": "a machine reboot",
        "restart_consumed_interrupted": "a gateway restart",
    }
    return _phrases.get(reason, "a gateway interruption")


def turn_resume_limit(requested_mode: str) -> int:
    """How often one interrupted turn may auto-resume without progress: once in ``auto``,
    ``agent.auto_resume_max_attempts_per_turn`` (default 3, clamped to [1, 100]) in ``always``."""
    if requested_mode != "always":
        return 1
    from gateway.run import _load_gateway_config

    raw = cfg_get(_load_gateway_config(), "agent", "auto_resume_max_attempts_per_turn")
    try:
        value = DEFAULT_AUTO_RESUME_MAX_ATTEMPTS_PER_TURN if raw is None else int(raw)
    except (TypeError, ValueError):
        value = DEFAULT_AUTO_RESUME_MAX_ATTEMPTS_PER_TURN
    return max(1, min(value, 100))


def fallback_has_standing_work(disposition: dict[str, Any], session_id: str | None) -> bool:
    """True when an ``always`` resume fell back to prompt only because its per-turn credit is spent, in
    a session with an active /goal or /loop: asking there would leave that work idle. Every other
    fallback, and ``auto`` mode, still asks."""
    from hermes_cli.loops import has_active_goal_or_loop

    return bool(disposition.get("always_credit_spent")) and has_active_goal_or_loop(session_id)


def turn_credit_spent_reason(limit: int) -> str:
    times = "once" if limit == 1 else f"{limit} times without progress"
    return f"this interrupted turn was already auto-continued {times}"


AUTO_RESUME_ATTEMPT_TTL_SECONDS = 7 * 24 * 60 * 60
_STORE_VERSION = 1

# How many consecutive boot auto-resumes of the SAME session may be scheduled
# before the gateway stops resuming it. The once-ever credit above is keyed on
# ``(session_key, assistant_rowid)``, which is the wrong grain for a session
# that is re-amputated every boot: each restart interrupts a NEW assistant row,
# so the credit is fresh every time, and a ``kind=self`` resume skips the credit
# entirely. Both were live on 2026-09-20, when one dead Discord session replayed
# its whole ~450k-char history across ten overnight boots. The counter here is
# per-SESSION and boot-independent; forward progress on a resumed turn clears it
# (see ``GatewayRunner._apply_post_turn_resume_gate``), so only resumes that
# achieved nothing accumulate. ``<= 0`` disables the cap.
DEFAULT_AUTO_RESUME_MAX_ATTEMPTS = 3
DEFAULT_AUTO_RESUME_MAX_ATTEMPTS_PER_TURN = 3

# Auto-resume is allowlist-based.  Unknown tools fail closed because plugins and
# MCP servers can expose arbitrary side effects under names core cannot classify.
_READ_ONLY_TOOLS = frozenset(
    {
        "browser_get_images",
        "browser_snapshot",
        "ha_get_state",
        "ha_list_entities",
        "ha_list_services",
        "lcm_describe",
        "lcm_doctor",
        "lcm_expand",
        "lcm_expand_query",
        "lcm_grep",
        "lcm_load_session",
        "lcm_status",
        "memory_profile",
        "memory_search",
        "read_file",
        "search_files",
        "session_search",
        "skill_view",
        "skills_list",
        "vision_analyze",
        "web_extract",
        "web_search",
    }
)

# These known core surfaces mutate state or can dispatch mutations.  A persisted
# result proves completion and is safe to continue past; a missing result is the
# exact ambiguous tail the mechanical gate must stop.
_MUTATING_TOOLS = frozenset(
    {
        "browser_back",
        "browser_click",
        "browser_navigate",
        "browser_press",
        "browser_scroll",
        "browser_type",
        "clarify",
        "delegate_task",
        "execute_code",
        "ha_call_service",
        "kanban_block",
        "kanban_comment",
        "kanban_complete",
        "kanban_create",
        "kanban_heartbeat",
        "kanban_link",
        "memory",
        "memory_conclude",
        "patch",
        "process",
        "skill_manage",
        "terminal",
        "todo",
        "write_file",
    }
)


@dataclass(frozen=True)
class InterruptedTurnAssessment:
    """Mechanical auto-resume disposition for one persisted interrupted turn."""

    turn_rowid: int | None
    auto_eligible: bool
    suspect_tool: str | None = None
    reason: str | None = None


# A finish_reason that proves the assistant ended its turn on purpose. Every
# other value (None, "tool_calls", "interrupt_close", "verification_required",
# anything a future provider invents) is treated as unproven and therefore
# resumable — this gate only ever SKIPS work on positive evidence.
_COMPLETED_FINISH_REASONS = frozenset({"stop"})

# Rows the gateway persists as bookkeeping, never as conversation. run.py
# appends a ``session_meta`` row (model, platform) AFTER a new session's first
# turn is persisted, so every single-turn transcript ends
# ``assistant(stop) -> session_meta``; system injections (restart notes) are
# likewise dropped before the agent sees history (``_last_transcript_timestamp``
# in gateway/run.py skips the same set). Judging ``rows[-1]`` without skipping
# these made every finished first-turn session look unanswered and fail closed
# into a full resume turn (2026-09-20: four fresh sessions re-prompted on one
# marker-less boot, one of them ``/stop``ped).
_TRANSCRIPT_METADATA_ROLES = frozenset({"session_meta", "system"})


def has_resumable_work(messages: Iterable[dict[str, Any]]) -> bool:
    """True when the persisted tail leaves work a boot-resume turn could continue.

    ``resume_pending`` is a HEDGE, not a diagnosis: ``stop()`` marks every
    running session before the drain so a SIGKILL mid-drain cannot lose
    in-flight work, and ``suspend_recently_active()`` re-marks everything that
    looked recently active after an unclean exit. Both are correct. What is
    missing is the counterpart: when the process is killed before the drain's
    clear-the-hedge pass runs, sessions whose turn had ALREADY finished keep
    the marker, and the next boot spends a full LLM turn "recovering" a
    conversation that ended with a delivered answer.

    The persisted transcript is the ground truth the marker lacks. This answers
    the only question that matters at schedule time — *is anything actually
    unfinished?* — and it fails CLOSED: anything unrecognized, unreadable, or
    ambiguous reports True and resumes exactly as before. A skip requires
    positive proof of completion: the last row is an assistant message, with no
    unanswered tool calls, non-empty content, and an explicit ``stop``.
    """
    rows = [
        row
        for row in messages
        if isinstance(row, dict)
        and row.get("role") not in _TRANSCRIPT_METADATA_ROLES
        # Restart redelivery replays it as its own turn; a resume turn could not see it.
        and not is_unanswered_voice_note(row)
    ]
    if not rows:
        # No conversational transcript to reason about — keep today's behaviour.
        return True

    tail = rows[-1]
    if tail.get("role") != "assistant":
        # A trailing user/tool/other row means the assistant never answered it.
        return True
    if tail.get("tool_calls") not in (None, [], "", {}):
        # Tool calls with no results after them: the turn was cut mid-flight.
        return True
    if tail.get("finish_reason") not in _COMPLETED_FINISH_REASONS:
        return True

    content = tail.get("content")
    if isinstance(content, str):
        return not content.strip()
    # Non-string content (native blocks) counts as delivered when non-empty.
    return content in (None, [], {}, "")


# ``display_metadata`` flag on a voice note persisted AFTER its turn was /stopped (run_inbound
# ``_persist_voice_after_stop``). It is the user's speech but not a message sent after the stop,
# so it must not supersede the ``user_stopped`` marker (t_2f936364).
POST_STOP_VOICE_NOTE_KEY = "post_stop_voice_note"
# UNANSWERED_VOICE_NOTE_KEY is set next to it when no /stop, /new, /reset or eviction invalidated the
# turn (a shutdown or restart drain cancelled the handler): no model turn ever carried the note. Restart
# redelivery treats the row as absent and replays the message once; the row stays out of live replay
# (hermes_state_messages) and the boot-resume tail, so only the replay's own row carries the note.


def is_unanswered_voice_note(row: Any) -> bool:
    """True for a voice-note row whose turn a drain cut mid-STT (``UNANSWERED_VOICE_NOTE_KEY``)."""
    meta = row.get("display_metadata") if isinstance(row, dict) else None
    return isinstance(meta, dict) and bool(meta.get(UNANSWERED_VOICE_NOTE_KEY))


def user_stop_blocks_resume(
    stopped_at_message_id: int | None,
    messages: Iterable[dict[str, Any]],
) -> bool:
    """True when an explicit ``/stop`` still governs this transcript.

    ``has_resumable_work`` judges the persisted TAIL, and a ``/stop``ped turn
    whose transcript ends mid-tool-call is byte-identical to one a restart
    amputated — so the tail alone re-prompts a turn the user deliberately
    killed (2026-09-20: "one of them ``/stop``ped"). The durable
    ``user_stopped`` marker is the missing evidence, and this is where it is
    weighed.

    The marker is superseded by the user's NEXT message, not by a clock: a
    non-empty human row persisted AFTER the marker's ``last_message_id``
    proves the conversation continued past the stop, so a later interruption
    resumes normally. Comparing rowids rather than timestamps keeps the
    decision correct across clock skew and across the marker-clearing path
    failing (a SIGKILL between the user's message landing and the clear).

    Fails CLOSED on the marker, which is the opposite of every other gate in
    this module and is deliberate: the ruling is that a ``/stop``ped turn is
    NEVER auto-resumed. An unknown ``stopped_at_message_id`` therefore blocks
    until a real user message clears the marker.
    """
    if stopped_at_message_id is None:
        return True
    for row in messages:
        if not isinstance(row, dict):
            continue
        if not _is_nonempty_human_message(row):
            continue
        meta = row.get("display_metadata")
        if isinstance(meta, dict) and meta.get(POST_STOP_VOICE_NOTE_KEY):
            continue
        rowid = _message_id(row)
        if rowid is not None and rowid > stopped_at_message_id:
            return False
    return True


def _message_id(row: dict[str, Any]) -> int | None:
    value = row.get("id")
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _is_nonempty_human_message(row: dict[str, Any]) -> bool:
    if row.get("role") != "user":
        return False
    content = row.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    return content not in (None, [], {})


def _turn_segment(messages: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The last turn's rows. A mid-turn steer neither opens a turn nor is evidence about one, so it is left out."""
    rows = [row for row in messages if isinstance(row, dict) and row.get("display_kind") != STEER_DISPLAY_KIND]
    start = 0
    for index, row in enumerate(rows):
        if _is_nonempty_human_message(row):
            start = index
    return rows[start:]


async def read_wire_rows(db: Any, session_id: str, *, last_turn: bool = False, **page: Any) -> list[dict[str, Any]]:
    """Stored rows as wire dicts; *page* is ``TranscriptRead`` paging. ``last_turn`` reads only the rows
    ``_turn_segment`` keeps: sqlite3 gives up the GIL on every row, so with one busy thread a whole transcript
    costs about 10 ms a row (18.7 s of a 50 s stop for 19 resumed chats, t_046f5a98)."""
    from persistence.conversation.messages import TranscriptRead

    async def read(**paging: Any) -> list[dict[str, Any]]:
        rows = await db.aio.messages.read_transcript(
            session_id, TranscriptRead(preserve_unparseable_tool_calls=True, **paging))
        return [row.as_wire_row() for row in rows]

    # The store also counts a steer and a blank line as user text: step back over those, one row each.
    # With no opening message at all, the whole transcript is the last turn.
    offset = 0
    with short_switch_interval():
        while last_turn and (start := await db.aio.messages.latest_row_id(session_id, offset=offset)) is not None:
            first = await read(after_id=start - 1, limit=1)
            if first and first[0].get("display_kind") != STEER_DISPLAY_KIND and _is_nonempty_human_message(first[0]):
                return first + await read(after_id=first[0]["id"])
            offset += 1
        return await read(**page)


def _real_resume_result(row: dict[str, Any]) -> bool:
    """Synthetic repairs, timeouts and interrupted calls are not receipts."""
    content = row.get("content")
    if is_projected_orphan(row) or content in DANGLING_NOTICES:
        return False
    return not is_unfinished_tool_result(row)


def _call_arguments(call: dict) -> Any:
    args = call["function"].get("arguments")
    if isinstance(args, str):
        try:
            return json.loads(args)
        except ValueError:
            return args
    return args


def _work_command(command: Any) -> bool:
    from gateway.fork_ext.restart_policy import _command_invokes_safe_restart

    if not isinstance(command, str) or not command.strip():
        return False
    # Reject stand-alone clock probes, not a target or search term named date.
    import re
    if re.fullmatch(r"(?:env +)?(?:[\w./-]+/)?date(?: +[^;&|\n]*)?", command.strip()):
        return False
    if re.fullmatch(r"(?:/bin/)?(?:ba)?sh +-c +['\"]date['\"]", command.strip()):
        return False
    if _command_invokes_safe_restart(command):
        return False
    if "gateway restart" not in " ".join(command.split()):
        return True
    # A literal search is not a restart. Keep compound commands conservative.
    return bool(re.fullmatch(r"(?:grep|rg)\s+[^;&|`$\n]+", command.strip()))


def _process_wait_identity(args: Any, result: dict) -> str | None:
    if not isinstance(args, dict) or args.get("action") != "wait":
        return None
    session_id = args.get("session_id")
    if (not isinstance(session_id, str) or not session_id.strip() or result.get("completion_reason") != "exited"
            or ("session_id" in result and result["session_id"] != session_id.strip())
            or result.get("termination_source") or type(result.get("exit_code")) is not int
            or not isinstance(result.get("output"), str)
            or not _work_command(result.get("command"))):
        return None
    return session_id.strip()


def _receipt_text(name: str, row: dict) -> str:
    content = row.get("content")
    if not isinstance(content, str) or not content.strip() or not _real_resume_result(row):
        return ""
    text = content.strip()
    if name in ("web_search", "web_extract") and text.startswith(f'<untrusted_tool_result source="{name}">\n'):
        # Inspect only the stored JSON payload. Never rewrite the model-visible row.
        closing = "\n</untrusted_tool_result>"
        if not text.endswith(closing):
            return ""
        text = text[:-len(closing)].partition("\n\n")[2].strip()
        if is_unfinished_tool_result({"content": text, "effect_disposition": row.get("effect_disposition")}):
            return ""
    return text


def _successful_receipt(name: str, text: str) -> dict | None:
    from tools.results import shape_failure_error

    try:
        result = json.loads(text)
        if not isinstance(result, dict):
            return None
    except ValueError:
        return None
    statuses = ("exited",) if name == "process_manage" else ("success", "ok", "completed", "done")
    if (result.get("error") or result.get("failed") or result.get("skipped") or result.get("guardrail_refusal")
            or shape_failure_error(result) or result.get("success") is False or result.get("ok") is False
            or result.get("verified") is False or result.get("exit_code", 0) != 0
            or result.get("status", "success") not in statuses
            or result.get("auto_backgrounded") or result.get("yielded_session_id")):
        return None
    return result


def _web_receipts(name: str, result: dict) -> set[tuple[str, str]]:
    if name == "web_search":
        data = result.get("data")
        hits = data.get("web") if isinstance(data, dict) else None
        if result.get("success") is not True or not isinstance(hits, list):
            return set()
        # Queries, result limits and rankings can change while serving the same cached hits.
        evidence = set()
        for hit in hits:
            if isinstance(hit, dict) and not hit.get("error"):
                fields = [hit.get(field) for field in ("url", "title", "description")]
                if any(isinstance(field, str) and field.strip() for field in fields):
                    evidence.add((name, json.dumps(fields, sort_keys=True)))
        return evidence
    pages = result.get("results")
    if not isinstance(pages, list):
        return set()
    # A fresh redirect can report its final URL while the cached page reports
    # the requested URL. The extracted body is the evidence in both receipts.
    return {(name, page["content"])
            for page in pages if isinstance(page, dict) and not page.get("error")
            and isinstance(page.get("content"), str) and page["content"].strip()}


def _command_receipt(command: str, cwd: Any) -> tuple[str, str]:
    # A completed wait and a foreground result prove the same work.
    directory = os.path.normpath(cwd) if isinstance(cwd, str) and cwd else None
    import shlex
    try:
        words = shlex.split(command, comments=True)
    except ValueError:
        words = [command.strip()]
    return ("terminal", json.dumps([words, directory]))


def _object_receipts(name: str, args: Any, result: dict, text: str) -> set[tuple[str, str]]:
    from tools.results import file_mutation_result_landed

    if name in ("web_search", "web_extract"):
        return _web_receipts(name, result)
    if name == "process_manage":
        session_id = _process_wait_identity(args, result)
        if session_id is None:
            return set()
        return {("process_id", session_id), _command_receipt(result["command"], result.get("cwd"))}
    if name == "terminal":
        # An acknowledgement from the spawner carries its own exit code.
        if not isinstance(args, dict) or args.get("background") or result.get("session_id"):
            return set()
        command = args.get("command") or args.get("cmd") or args.get("script")
        if not _work_command(command) or type(result.get("exit_code")) is not int:
            return set()
        # Output can vary on every poll. A repeat at the same target is still one step.
        return {_command_receipt(command, result.get("cwd") or args.get("workdir"))}
    if name == "read_file":
        # File tools return JSON envelopes, even for HTML/XML/JSON source files.
        body = result.get("content")
        if not isinstance(body, str) or not body.strip():
            return set()
        path = args.get("path") if isinstance(args, dict) else None
        if not isinstance(path, str) or not path:
            return {(name, body)}
        # Reading a changing log again or paging over lines already seen is
        # not new work. Credit only the source positions actually returned.
        start = args.get("offset", 1)
        if type(start) is not int:
            return set()
        target = os.path.normpath(path)
        if start < 0:
            return {(name, json.dumps([target, "tail"]))}
        return {(name, json.dumps([target, n])) for n in range(start, start + len(body.splitlines()))}
    if name in ("write_file", "patch") and not file_mutation_result_landed(name, text):
        return set()
    if not (name in ("write_file", "patch") or result.get("success") is True or result.get("ok") is True
            or result.get("verified") is True or "status" in result or (name in _READ_ONLY_TOOLS and bool(result))):
        return set()
    if name == "write_file" and isinstance(args, dict):
        path = result.get("resolved_path") or args.get("path")
        if isinstance(path, str) and path and isinstance(args.get("content"), str):
            return {(name, json.dumps([os.path.normpath(path), args["content"]]))}
    return {(name, json.dumps([args, result], sort_keys=True))}


def _progress_receipts(call: dict, row: dict) -> set[tuple[str, str]]:
    """Canonical evidence from a successful matched result, with no transcript edits."""
    from tools.results import has_failure_marker

    name, _ = _tool_name(call)
    if name is None or (name not in _READ_ONLY_TOOLS and name not in _MUTATING_TOOLS and name != "process_manage"):
        return set()
    text = _receipt_text(name, row)
    if not text:
        return set()
    args = _call_arguments(call)
    if text.startswith("{"):
        result = _successful_receipt(name, text)
        return _object_receipts(name, args, result, text) if result is not None else set()
    if (name in _READ_ONLY_TOOLS and name not in ("web_search", "web_extract") and not has_failure_marker(text)
            and not text.lower().startswith(("error", "failed", "skipped", "cancelled", "interrupted", "not run", "<", "["))):
        if name == "read_file":
            return _object_receipts(name, args, {"content": text}, text)
        return {(name, json.dumps([args, text], sort_keys=True))}
    return set()


def resume_progress_checkpoint(messages: Iterable[dict[str, Any]]) -> int | None:
    """Latest matched successful batch after a synthetic resume, never the initial interruption."""
    seen: set[str] = set()
    pending: dict[str, dict] = {}
    receipts: set[tuple[str, str]] = set()
    batch_receipts: set[tuple[str, str]] = set()
    unresolved_writes: set[str] = set()
    returned_writes: set[str] = set()
    checkpoint = batch = None
    complete = novel = resumed = False
    for item in _turn_segment(messages):
        role = item.get("role")
        if role == "user":
            resumed = item.get("content") == ""
            pending.clear()
        elif role == "assistant":
            pending.clear()
            batch_receipts.clear()
            batch = _message_id(item)
            complete = True
            novel = False
            calls = item.get("tool_calls")
            if calls is not None and not isinstance(calls, list):
                return None  # damaged call data cannot exclude an unresolved mutation
            if isinstance(calls, list):
                for call in calls:
                    name, call_id = _tool_name(call)
                    if not name or not call_id or call_id in seen:
                        if name in ("write_file", "patch") or call_id in unresolved_writes:
                            return None  # no receipt can resolve an ambiguously identified write
                        complete = False
                        continue
                    pending[call_id] = call
                    if name in ("write_file", "patch"):
                        unresolved_writes.add(call_id)
                    seen.add(call_id)
        elif role == "tool" and batch:
            call_id = item.get("tool_call_id")
            if not isinstance(call_id, str) or call_id in returned_writes:
                return None  # conflicting write results cannot establish a reliable checkpoint
            call = pending.pop(call_id, None)
            if call:
                if call_id in unresolved_writes:
                    returned_writes.add(call_id)
                evidence = _progress_receipts(call, item)
                # Publish credit only for a fully verified batch. A read must not
                # reset the breaker while an adjacent mutation is unresolved.
                if not evidence:
                    complete = False
                    if item.get("effect_disposition") == "none":
                        unresolved_writes.discard(call_id)
                else:
                    read_only = call["function"]["name"] in _READ_ONLY_TOOLS
                    unresolved_writes.discard(call_id)
                    if resumed and evidence - receipts and not (
                        call["function"]["name"] == "process_manage" and evidence & receipts
                    ):
                        novel = True
                    # Only reads may be retried for credit when a sibling fails.
                    (batch_receipts if read_only else receipts).update(evidence)
                if not pending and complete:
                    receipts.update(batch_receipts)
                    if novel:
                        checkpoint = batch
    return None if unresolved_writes else checkpoint


def _stable_turn_rowid(rows: list[dict[str, Any]]) -> int | None:
    """Automatic continuations are counted per checkpoint, not per boot.

    A synthetic empty user row and a new interrupt_close are not progress.
    Only advance past the original interruption for a new assistant batch
    with a matching persisted result. A second boot seeing the same work
    gets the same id. The independent session and restart caps still apply.
    """
    for index, row in enumerate(rows):
        if row.get("role") == "user" and row.get("content") == "":
            prior = [
                _message_id(candidate)
                for candidate in rows[:index]
                if candidate.get("role") == "assistant"
            ]
            prior = [rowid for rowid in prior if rowid is not None]
            if not prior:
                return None
            return resume_progress_checkpoint(rows) or prior[-1]

    interrupted = [
        _message_id(row)
        for row in rows
        if row.get("role") == "assistant"
        and row.get("finish_reason") == "interrupt_close"
    ]
    interrupted = [rowid for rowid in interrupted if rowid is not None]
    if interrupted:
        return interrupted[0]

    assistants = [
        _message_id(row) for row in rows if row.get("role") == "assistant"
    ]
    assistants = [rowid for rowid in assistants if rowid is not None]
    return assistants[-1] if assistants else None


def _tool_name(call: Any) -> tuple[str | None, str | None]:
    if not isinstance(call, dict):
        return None, None
    call_id = call.get("id")
    function = call.get("function")
    if not isinstance(call_id, str) or not call_id:
        return None, None
    if not isinstance(function, dict):
        return None, call_id
    name = function.get("name")
    if not isinstance(name, str) or not name.strip():
        return None, call_id
    name = name.strip()
    return RENAMED_MEMORY_TOOLS.get(name, name), call_id  # the interrupted process may have run the old names


def assess_interrupted_turn(
    messages: Iterable[dict[str, Any]], *, before_first_call: bool = False,
) -> InterruptedTurnAssessment:
    """Classify a persisted interrupted-turn tail conservatively.

    Read-only calls may be incomplete.  Known mutating calls require a matching
    persisted tool-result row.  Unknown or malformed calls and orphaned results are
    ambiguous and therefore prompt-only.
    """

    # The durable claim's watermark already bounds the turn. A later observed
    # user row must not hide an unanswered tool call inside that interval.
    rows = list(messages) if before_first_call else _turn_segment(messages)
    turn_rowid = _stable_turn_rowid(rows)
    if turn_rowid is None and before_first_call and all(
            row.get('role') in ('user', 'system', 'session_meta') and not row.get('tool_calls') for row in rows):
        # A durable claim supplies the checkpoint even before the first model response.
        return InterruptedTurnAssessment(turn_rowid=None, auto_eligible=True)
    if turn_rowid is None:
        return InterruptedTurnAssessment(
            turn_rowid=None,
            auto_eligible=False,
            reason="missing persisted assistant rowid",
        )

    results: dict[str, list[tuple[int, Any]]] = {}
    for index, row in enumerate(rows):
        if row.get("role") != "tool":
            continue
        call_id = row.get("tool_call_id")
        if not isinstance(call_id, str) or not call_id:
            return InterruptedTurnAssessment(
                turn_rowid=turn_rowid,
                auto_eligible=False,
                reason="unclassifiable tool result",
            )
        results.setdefault(call_id, []).append((index, row))

    seen_call_ids: set[str] = set()
    for index, row in enumerate(rows):
        raw_calls = row.get("tool_calls")
        if raw_calls in (None, []):
            continue
        if row.get("role") != "assistant" or not isinstance(raw_calls, list):
            return InterruptedTurnAssessment(
                turn_rowid=turn_rowid,
                auto_eligible=False,
                reason="unclassifiable tool call",
            )
        for call in raw_calls:
            name, call_id = _tool_name(call)
            if name is None or call_id is None:
                return InterruptedTurnAssessment(
                    turn_rowid=turn_rowid,
                    auto_eligible=False,
                    suspect_tool=name,
                    reason="unclassifiable tool call",
                )
            if call_id in seen_call_ids:
                return InterruptedTurnAssessment(
                    turn_rowid=turn_rowid,
                    auto_eligible=False,
                    suspect_tool=name,
                    reason="duplicate tool call id",
                )
            seen_call_ids.add(call_id)
            completed = any(
                position > index and _real_resume_result(result)
                for position, result in results.get(call_id, [])
            )
            if name in _READ_ONLY_TOOLS:
                continue
            if name == "process_manage" and any(
                position > index and _progress_receipts(call, result)
                for position, result in results.get(call_id, [])
            ):
                continue
            if name in _MUTATING_TOOLS:
                if completed:
                    continue
                return InterruptedTurnAssessment(
                    turn_rowid=turn_rowid,
                    auto_eligible=False,
                    suspect_tool=name,
                    reason=f"incomplete mutating tool call: {name}",
                )
            return InterruptedTurnAssessment(
                turn_rowid=turn_rowid,
                auto_eligible=False,
                suspect_tool=name,
                reason=f"unclassifiable tool call: {name}",
            )

    orphaned = set(results) - seen_call_ids
    if orphaned:
        return InterruptedTurnAssessment(
            turn_rowid=turn_rowid,
            auto_eligible=False,
            reason="unclassifiable orphaned tool result",
        )

    return InterruptedTurnAssessment(turn_rowid=turn_rowid, auto_eligible=True)


_INFLIGHT_ARGS_PREVIEW_CHARS = 300
_INFLIGHT_MAX_CALLS = 5


def describe_inflight_tool_calls(messages: Iterable[dict[str, Any]]) -> str | None:
    """Name the tool calls in the interrupted turn that have no real result.

    A restart that lands mid-tool-call leaves an assistant ``tool_calls`` row
    with no result, or with the synthetic interrupted result. The resume note
    used to tell the model to skip those, which is how a PR create, a merge
    and a chain launch were dropped on 2026-09-25. This returns one line the
    resumed turn can act on: read-only calls are safe to re-issue, and for
    any other call the model has to check whether it took effect before
    running it again. Returns None when nothing was cut mid-call.
    """
    rows = _turn_segment(messages)
    answered: set[str] = set()
    for row in rows:
        if row.get("role") != "tool":
            continue
        call_id = row.get("tool_call_id")
        if isinstance(call_id, str) and call_id and _real_resume_result(row):
            answered.add(call_id)

    pending: list[tuple[str, bool]] = []
    for row in rows:
        calls = row.get("tool_calls")
        if isinstance(calls, str):
            # Raw state.db rows carry tool_calls as JSON text.
            try:
                calls = json.loads(calls)
            except ValueError:
                continue
        if row.get("role") != "assistant" or not isinstance(calls, list):
            continue
        for call in calls:
            name, call_id = _tool_name(call)
            if name is None or call_id in answered:
                continue
            args = (call.get("function") or {}).get("arguments", "")
            if not isinstance(args, str):
                try:
                    args = json.dumps(args, ensure_ascii=False)
                except (TypeError, ValueError):
                    args = str(args)
            args = " ".join(args.split())
            if len(args) > _INFLIGHT_ARGS_PREVIEW_CHARS:
                args = args[:_INFLIGHT_ARGS_PREVIEW_CHARS] + "…"
            read_only = name in _READ_ONLY_TOOLS
            kind = (
                "read-only: re-issue it"
                if read_only
                else "may have taken effect: check its effect before re-running it"
            )
            pending.append((f"{name}({args}) [{kind}]", read_only))
    if not pending:
        return None
    # The cap only drops READ-ONLY calls: the interrupted tail is stripped
    # from the resumed history, so a mutating call left out of this note can
    # never be checked or finished (C7 k89).
    kept = [
        text for i, (text, read_only) in enumerate(pending)
        if i < _INFLIGHT_MAX_CALLS or not read_only
    ]
    extra = len(pending) - len(kept)
    shown = "; ".join(kept)
    if extra > 0:
        shown += f"; …and {extra} more read-only"
    return (
        "Tool calls in flight when the gateway stopped (no result recorded): "
        f"{shown}."
    )


def _serialized_store_call(method):
    """Serialize read/modify/write across dispatch workers sharing one store."""
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return locked


class AutoResumeAttemptStore:
    """Seven-day durable per-turn auto-resume credits plus per-session counters.

    Two distinct store faults, with deliberately different handling, because
    both directions of "just latch it off" were measured causing real harm on
    PR #761:

    * **Unreadable** (torn write, bad edit, truncation). This file is a counter
      cache, not precious data, so it is REPAIRED: reset to an empty valid
      store and carry on counting. Latching reads off instead left the
      per-session cap permanently disabled, which reproduced the very replay
      storm the cap exists to stop (10/10 uncapped boot resumes). The credits
      recorded before the reset are genuinely lost, so ``has_attempt`` — and
      only ``has_attempt`` — keeps failing closed for the rest of the process
      rather than minting fresh ones off an emptied file.
    * **Unwritable** (perms, full disk, bad chown). This cannot self-heal, and
      an unrecordable attempt means the cap has no way to bound anything. The
      store reports that honestly via :meth:`session_resume_verdict` so the
      scheduler can stop replaying instead of replaying silently forever. It
      does NOT retire ``resume_pending``: the transcript is untouched and the
      next real user message continues the conversation, so the denial is
      reversible the moment the disk is.
    """

    def __init__(
        self,
        path: Path,
        *,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._lock = threading.RLock()
        self.path = Path(path)
        self.session_path = self.path.with_name(self.path.stem + ".sessions-v2.json")
        self._warned_legacy_reset = False
        # Whether the one-time v1->v2 migration actually carried counters over.
        # Provenance, not inference: an absent legacy key means "loss" only for
        # a store that once HAD legacy counters. Every fresh install also has
        # no legacy key, and must not be reported as a rollback incident.
        self._migrated_v1_counters = False
        self._legacy_extra = {}
        self._now = now
        # Rowid credits were destroyed by a repair; has_attempt must not mint
        # fresh ones off the emptied file for the remainder of this process.
        self._credits_lost = False
        # Persistence is known-broken: nothing this store is told can be
        # recorded, so nothing it reports can bound anything.
        self._degraded = False
        # A successful write proves the path is persistable; probed lazily once.
        self._persist_proven = False
        self._warned_unreadable = False
        self._warned_degraded = False

    # ---- fault handling ---------------------------------------------------

    def _warn_unreadable(self, exc: Exception | str) -> None:
        if self._warned_unreadable:
            return
        self._warned_unreadable = True
        logger.warning(
            "%s was unreadable and has been reset to an empty counter store "
            "(%s). Per-turn auto-resume credits recorded before the reset are "
            "lost, so interrupted turns fall back to prompt mode for the rest "
            "of this process; per-session boot-resume counting continues from "
            "zero.",
            self.path.name,
            exc,
        )

    def _warn_degraded(self, exc: Exception | str) -> None:
        if self._warned_degraded:
            return
        self._warned_degraded = True
        logger.warning(
            "%s cannot be written (%s); the per-session boot auto-resume cap "
            "has no durable counter, so boot resumes are SKIPPED (resume_pending "
            "is left set and the transcript is untouched) rather than replayed "
            "unbounded. Fix the permissions or free space at %s.",
            self.path.name,
            exc,
            self.path.parent,
        )

    def _degrade(self, exc: Exception) -> None:
        self._degraded = True
        self._persist_proven = False
        self._warn_degraded(exc)

    def _persist(
        self,
        attempts: list[dict[str, Any]],
        session_attempts: dict[str, dict[str, Any]],
    ) -> bool:
        """Write the store, converting a write failure into the degraded latch.

        Never raises: a failed write must not be mistaken for an unreadable
        file (which would trigger a repair that empties a perfectly good store
        on a host whose only problem is a read-only directory).
        """
        try:
            self._write(attempts, session_attempts)
        except Exception as exc:
            self._degrade(exc)
            return False
        self._persist_proven = True
        return True

    def _repair(self, exc: Exception) -> bool:
        """Reset an unreadable store to empty. True when the reset landed."""
        self._credits_lost = True
        self._warn_unreadable(exc)
        try:
            self._write_json(self.session_path, {"version": 2, "session_attempts": {}})
        except Exception as write_exc:
            self._degrade(write_exc)
            return False
        return True

    def _validate(self, raw: Any) -> list[dict[str, Any]]:
        if not isinstance(raw, dict) or raw.get("version") != _STORE_VERSION:
            raise ValueError("unsupported or missing store version")
        attempts = raw.get("attempts")
        if not isinstance(attempts, list):
            raise ValueError("attempts must be a list")
        validated: list[dict[str, Any]] = []
        for item in attempts:
            if not isinstance(item, dict):
                raise ValueError("attempt entry must be an object")
            session_key = item.get("session_key")
            rowid = item.get("assistant_rowid")
            attempted_at = item.get("attempted_at")
            if not isinstance(session_key, str) or not session_key:
                raise ValueError("attempt session_key must be a non-empty string")
            if isinstance(rowid, bool) or not isinstance(rowid, int) or rowid <= 0:
                raise ValueError("attempt assistant_rowid must be a positive integer")
            if isinstance(attempted_at, bool) or not isinstance(attempted_at, (int, float)):
                raise ValueError("attempt attempted_at must be numeric")
            validated.append(
                {
                    "session_key": session_key,
                    "assistant_rowid": rowid,
                    "attempted_at": float(attempted_at),
                }
            )
        return validated

    def _validate_session_attempts(self, raw: Any) -> dict[str, dict[str, Any]]:
        """Validate the per-session boot-resume counters.

        Absent in legacy v1 is valid and means zero for one-time migration.
        Once a v2 ledger exists, legacy counters are never imported again.
        """
        counters = raw.get("session_attempts") if isinstance(raw, dict) else None
        if counters is None:
            return {}
        if not isinstance(counters, dict):
            raise ValueError("session_attempts must be an object")
        validated: dict[str, dict[str, Any]] = {}
        for session_key, item in counters.items():
            if not isinstance(session_key, str) or not session_key:
                raise ValueError("session_attempts key must be a non-empty string")
            if not isinstance(item, dict):
                raise ValueError("session_attempts entry must be an object")
            count = item.get("count")
            attempted_at = item.get("attempted_at")
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError("session_attempts count must be a non-negative integer")
            if isinstance(attempted_at, bool) or not isinstance(attempted_at, (int, float)):
                raise ValueError("session_attempts attempted_at must be numeric")
            validated[session_key] = {
                "count": count,
                "attempted_at": float(attempted_at),
            }
            checkpoint = item.get("progress_rowid")
            if type(checkpoint) is int and checkpoint > 0:
                validated[session_key]["progress_rowid"] = checkpoint
        return validated

    def _load_state(self) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]] | None:
        """Return ``(credits, counters)``, repairing an unreadable file.

        ``None`` means only one thing now: the store could not be made usable
        because the *disk* is the problem (the repair write itself failed).
        Unreadable-but-writable resolves to an empty store, so a bad file can
        never leave the cap permanently blind.
        """
        if self._degraded:
            return None
        raw = {"version": _STORE_VERSION, "attempts": []}
        attempts = []
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
                attempts = self._validate(raw)
            except Exception as exc:
                self._credits_lost = True
                self._warn_unreadable(exc)
                raw = {"version": _STORE_VERSION, "attempts": []}
                if not self._persist_legacy([]):
                    return None
        # Preserve the legacy shape (including frozen v1 counters, if present).
        self._legacy_extra = {k: v for k, v in raw.items() if k not in {"version", "attempts"}}
        try:
            if self.session_path.exists():
                ledger = json.loads(self.session_path.read_text(encoding="utf-8-sig"))
                if not isinstance(ledger, dict) or ledger.get("version") != 2:
                    raise ValueError("unsupported session ledger version")
                if "session_attempts" not in ledger:
                    raise ValueError("missing session_attempts")
                counters = self._validate_session_attempts(ledger)
                # Provenance travels in the ledger, so the warning fires only
                # for a store whose migration actually carried v1 counters.
                self._migrated_v1_counters = bool(ledger.get("migrated_from_v1_counters"))
                if (
                    counters
                    and self._migrated_v1_counters
                    and not raw.get("session_attempts")
                    and not self._warned_legacy_reset
                ):
                    self._warned_legacy_reset = True
                    logger.warning(
                        "%s has no legacy counters alongside %s; legacy may have reset "
                        "them; trusting the v2 ledger, not reimporting v1.",
                        self.path.name, self.session_path.name,
                    )
            else:
                counters = self._validate_session_attempts(raw)
                # Record whether this one-time migration actually carried v1
                # counters, so a later reader can tell a legacy reset apart
                # from a fresh install that never had any.
                self._migrated_v1_counters = bool(counters)
                # Establish ownership even for an empty migration, so a later
                # rollback cannot reintroduce obsolete v1 counters.
                if not self._persist(attempts, counters):
                    return None
        except Exception as exc:
            return (attempts, {}) if self._repair(exc) else None
        cutoff = self._now() - AUTO_RESUME_ATTEMPT_TTL_SECONDS
        current = [item for item in attempts if item["attempted_at"] >= cutoff]
        fresh = {
            key: value
            for key, value in counters.items()
            if value["attempted_at"] >= cutoff
        }
        if len(current) != len(attempts) or len(fresh) != len(counters):
            # A TTL prune failing to persist is a real persistence fault; the
            # in-memory view is still accurate, so return it and let the
            # degraded latch govern the next call.
            self._persist(current, fresh)
        return current, fresh

    def _load(self) -> list[dict[str, Any]] | None:
        state = self._load_state()
        return None if state is None else state[0]

    def _write(
        self,
        attempts: list[dict[str, Any]],
        session_attempts: dict[str, dict[str, Any]],
    ) -> None:
        # Write v2 first: a crash or legacy writer can never erase its counters.
        self._write_json(
            self.session_path,
            {
                "version": 2,
                "session_attempts": session_attempts,
                "migrated_from_v1_counters": self._migrated_v1_counters,
            },
        )
        self._write_json(self.path, {**self._legacy_extra, "version": _STORE_VERSION, "attempts": attempts})

    def _persist_legacy(self, attempts: list[dict[str, Any]]) -> bool:
        try:
            self._write_json(self.path, {"version": _STORE_VERSION, "attempts": attempts})
        except Exception as exc:
            self._degrade(exc)
            return False
        return True

    @staticmethod
    def _write_json(path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            data,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ) + "\n"
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temp_path = Path(handle.name)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, path)
            if os.name == "posix":
                # The file fsync above protects contents; the directory fsync
                # makes the renamed entry itself survive a kernel/power crash.
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    try:
                        os.fsync(directory_fd)
                    except OSError as exc:
                        unsupported = {
                            errno.EINVAL,
                            errno.ENOTSUP,
                            getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
                        }
                        if exc.errno not in unsupported:
                            raise
                        logger.warning(
                            "Directory fsync is unsupported for %s; atomic rename "
                            "completed without a directory durability barrier: %s",
                            path.parent,
                            exc,
                        )
                finally:
                    os.close(directory_fd)
        finally:
            if temp_path is not None and temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass

    @_serialized_store_call
    def has_attempt(self, session_key: str, assistant_rowid: int, limit: int = 1) -> bool:
        """True when this interrupted turn already spent its ``limit`` credits.

        Fails CLOSED, and is the ONE consumer that still does. Two faults reach
        here and both mean the same thing for this question — the credit ledger
        cannot be trusted — so both deny: a degraded store (``None``), and a
        repaired one (``_credits_lost``), where the file now parses but is
        empty precisely because the prior credits were discarded. Reporting
        "no attempt recorded" off an emptied ledger would mint a fresh
        unattended replay for every interrupted turn on the host.

        The denial is small and reversible: the resume drops from ``auto`` to
        ``prompt``, the transcript is untouched, the user gets a banner, and
        the next message continues the conversation. That is why this may fail
        closed while the cap must not — see :meth:`session_resume_verdict`.
        """
        attempts = self._load()
        if attempts is None or self._credits_lost:
            return True
        return self._spent(attempts, session_key, assistant_rowid) >= limit

    @_serialized_store_call
    def credit_spent(self, session_key: str, assistant_rowid: int, limit: int = 1) -> bool:
        """True only when the ledger shows ``limit`` credits spent: :meth:`has_attempt` without its
        fail-closed answer for a ledger that cannot be trusted."""
        attempts = self._load()
        if attempts is None or self._credits_lost:
            return False
        return self._spent(attempts, session_key, assistant_rowid) >= limit

    @staticmethod
    def _spent(attempts: list[dict[str, Any]], session_key: str, assistant_rowid: int) -> int:
        return sum(
            item["session_key"] == session_key
            and item["assistant_rowid"] == assistant_rowid
            for item in attempts
        )

    @_serialized_store_call
    def consume(self, session_key: str, assistant_rowid: int, limit: int = 1) -> bool:
        """Record a scheduled auto continuation; false means fail closed.

        Fails CLOSED alongside ``has_attempt``, and for the same reason: an
        unrecordable credit would be re-granted on the next boot. False demotes
        the resume to ``prompt`` mode, which is the bounded degradation.
        """

        state = self._load_state()
        if state is None:
            return False
        attempts, session_attempts = state
        if self._spent(attempts, session_key, assistant_rowid) >= limit:
            return False
        attempts.append(
            {
                "session_key": session_key,
                "assistant_rowid": assistant_rowid,
                "attempted_at": float(self._now()),
            }
        )
        return self._persist(attempts, session_attempts)

    # ---- per-session boot-resume cap -------------------------------------
    #
    # Distinct grain from the (session_key, assistant_rowid) credits above and
    # deliberately NOT folded into them: the rowid credit answers "was THIS
    # interrupted turn already continued once", which resets whenever a restart
    # amputates a new turn. These counters answer "how many boots in a row have
    # we resumed this session without it getting anywhere", which is the
    # question the 2026-09-20 replay storm needed answered.

    @_serialized_store_call
    def credit_progress(
        self, session_key: str, checkpoint: int, apply_breaker_credit: Callable[[int], int],
    ) -> bool:
        """Spend a transcript checkpoint once across boots, before either loop gate runs.

        False only when the store cannot account for it; True also when there is nothing left to credit."""
        state = self._load_state()
        if state is None or self._credits_lost:
            return False
        attempts, counters = state
        counter = counters.get(session_key)
        if counter is None:
            from gateway.fork_ext.restart_policy import _auto_resume_max_attempts
            if _auto_resume_max_attempts() > 0:
                return True
            # Disabled attempt accounting still needs a durable breaker watermark.
            counter = counters[session_key] = {}
        if checkpoint <= counter.get("progress_rowid", 0):
            return True
        if any(item["session_key"] == session_key and item["assistant_rowid"] >= checkpoint
               for item in attempts):
            return True
        # The breaker records its reset atomically with its own watermark.
        # On retry it can skip an applied reset while we finish this write.
        # After a partial write, subtract only the attempts covered by that reset.
        count = counter.get("count", 0)
        covered = apply_breaker_credit(count)
        counter.update(count=max(0, count - covered), progress_rowid=checkpoint, attempted_at=float(self._now()))
        return self._persist(attempts, counters)

    @_serialized_store_call
    def session_attempt_count(self, session_key: str) -> int | None:
        """Attempts recorded for ``session_key``; ``None`` when unknowable.

        ``None`` now means only "persistence is broken" — an unreadable file
        repairs to an empty store and legitimately reports ``0``. Reporting a
        store fault as a large number (the ``1_000_000`` sentinel this
        replaced) capped every session on the host at once.
        """
        state = self._load_state()
        if state is None:
            return None
        return int(state[1].get(session_key, {}).get("count", 0))

    def _persistable(
        self,
        attempts: list[dict[str, Any]],
        session_attempts: dict[str, dict[str, Any]],
    ) -> bool:
        """True when this store can durably record what it is told.

        Probed by rewriting the state already on disk — atomic, idempotent, and
        done at most once per instance. It has to happen at CHECK time rather
        than at record time: ``record_session_attempt`` runs after the resume is
        already scheduled, so discovering there that the counter cannot be
        persisted is one full transcript replay too late, every boot, forever.
        """
        if self._degraded:
            return False
        if self._persist_proven:
            return True
        return self._persist(attempts, session_attempts)

    @_serialized_store_call
    def session_resume_verdict(
        self, session_key: str, max_attempts: int
    ) -> tuple[bool, int | None]:
        """Decide whether ``session_key`` may be boot-resumed again.

        Returns ``(allowed, attempts_or_None)``. ``attempts is None`` on a
        denial means "this store cannot bound anything" rather than "budget
        spent", and the caller MUST leave ``resume_pending`` set for it — the
        session is owed a resume it simply cannot account for, so the denial has
        to stay reversible.

        Three outcomes, each learned from a measured failure on PR #761:

        * under budget, or the cap disabled → allowed.
        * provably at/over budget → denied with a count. Retiring the marker is
          correct here: the evidence is about the SESSION.
        * persistence broken → denied with ``None``. Answering "allowed" here
          is what reproduced the incident — 10 boots, 10 full-transcript
          replays, zero cap lines, because nothing could ever be counted.
        """
        if max_attempts <= 0:
            return True, None
        state = self._load_state()
        if state is None:
            return False, None
        attempts, session_attempts = state
        if not self._persistable(attempts, session_attempts):
            return False, None
        count = int(session_attempts.get(session_key, {}).get("count", 0))
        return count < max_attempts, count

    @_serialized_store_call
    def session_cap_reached(self, session_key: str, max_attempts: int) -> bool:
        """True when ``session_key`` may not be boot-resumed again."""
        allowed, _count = self.session_resume_verdict(session_key, max_attempts)
        return not allowed

    @_serialized_store_call
    def record_session_attempt(self, session_key: str) -> int | None:
        """Increment and persist ``session_key``'s counter; return the new count.

        ``None`` means the attempt could NOT be recorded. The bound does not
        depend on this call succeeding: ``session_resume_verdict`` proves the
        store is writable BEFORE allowing the resume, so a failure here means
        the disk broke between the two and the next boot's check will deny.
        """
        state = self._load_state()
        if state is None:
            return None
        attempts, session_attempts = state
        count = int(session_attempts.get(session_key, {}).get("count", 0)) + 1
        session_attempts[session_key] = {
            **session_attempts.get(session_key, {}),
            "count": count,
            "attempted_at": float(self._now()),
        }
        if not self._persist(attempts, session_attempts):
            return None
        return count

    @_serialized_store_call
    def clear_session_attempts(self, session_key: str) -> None:
        """Forget ``session_key``'s counter after real forward progress.

        Fails OPEN by omission: if the counter cannot be cleared the session
        keeps a budget it has earned back, which costs at most a skipped resume
        that a user message undoes. The opposite — pretending it cleared — is
        what would license an unbounded replay.
        """
        state = self._load_state()
        if state is None:
            return
        attempts, session_attempts = state
        if session_attempts.pop(session_key, None) is None:
            return
        self._persist(attempts, session_attempts)
