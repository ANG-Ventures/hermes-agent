"""How a batch is asked for and shown: the control-socket verb, ``/model-batch`` and their shared table."""

from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import logging
import shlex
import time
from collections import Counter
from typing import Any, Callable, Optional

from gateway.model_batch.engine import engine_of, named_rows
from gateway.model_batch.records import Batch, Row
from gateway.model_batch.request import BatchRefused, BatchRequest, parse_tokens
from gateway.model_batch.selection import Actor, route_line

logger = logging.getLogger(__name__)

VERB = "session-model-batch"
SERVER_TIMEOUT = 90.0  # a request asks the lane for its models and the platform about each chat
CLIENT_TIMEOUT = SERVER_TIMEOUT + 5.0
_CHAT_SKIPPED = 10  # skipped chats named in a chat message; the CLI prints every row
_USAGE = ("Usage: `/model-batch --where platform=discord provider=claude-alr --model fable-t --reason \"why\"` "
          "(also `--all-active` or session ids; `--provider`, `--effort`, `--compress`, `--until +6h`), "
          "`/model-batch --revert`, `/model-batch --status`. It lists the chats first and asks before it moves them, unless approvals are off.")


# -- the table ------------------------------------------------------------------------------------

_SHOWN = ("session_key", "session_id", "title", "platform", "profile", "from_model", "from_provider", "to_model",
          "to_provider", "serving", "state", "note", "mid_turn", "others", "compressed", "tokens_before", "tokens_after")


def view(batch: Batch, rows: list[Row], *, dry_run: bool = False, warnings: Optional[list[str]] = None) -> dict[str, Any]:
    """What a client needs to print *rows* of the batch; plain JSON."""
    reverts = dry_run or batch.revertable or batch.open_rows
    return {"batch": "" if dry_run else batch.id, "until": batch.until if reverts else None, "warnings": warnings or [],
            "in_hand": any(row.in_hand for row in rows),
            "rows": [{name: getattr(row, name) for name in _SHOWN} for row in rows]}


def table(answer: dict[str, Any], *, skipped: Optional[int] = None, only: Optional[frozenset[str]] = None) -> str:
    """One line per row and a summary. ``skipped``: at most so many chats that stay as they are; every chat that
    moves is always listed. ``only``: list just these session keys; the summary still counts all."""
    rows = [Row(**row) for row in answer["rows"]]
    listed = [row for row in rows if only is None or row.session_key in only]
    stay = [row for row in listed if row.state == "skipped"]
    lines = [_row_line(row) for row in [*(row for row in listed if row.state != "skipped"), *stay[:skipped]]]
    if hidden := len(listed) - len(lines):
        lines.append(f"... and {hidden} more skipped")
    counts = Counter("waiting for its turn to end" if row.mid_turn else _word(row) for row in rows)
    summary = f"{len(rows)} chats: " + ", ".join(f"{n} {word}" for word, n in counts.items()) if rows else "No chat matches."
    if answer["batch"]:
        summary = f"Batch {answer['batch']}. {summary}"
    if answer["until"]:
        summary += time.strftime("; reverts by itself at %Y-%m-%d %H:%M", time.localtime(answer["until"]))
    return "\n".join([*lines, summary, *answer["warnings"]])


_STATE_WORDS = {"planned": "to move", "waiting": "in progress", "reverting": "being put back", "kept": "left as they are"} | {
    state: state for state in ("skipped", "switched", "failed", "reverted", "cancelled")}


def _word(row: Row) -> str:
    return "not put back" if row.stuck else _STATE_WORDS[row.state]


def _row_line(row: Row) -> str:
    result = "after its running turn" if row.mid_turn else _word(row)
    if row.compressed:
        size = f" {row.tokens_before:,} -> {row.tokens_after:,} tokens" if row.tokens_before and row.tokens_after else ""
        result += f"; compressed {row.compressed}{size}"
    if row.others:
        result += f"; {row.others} more sessions of that chat follow it"
    if row.note:
        result += f": {row.note}"
    fallback = f" (now on its fallback {row.serving})" if row.serving else ""
    moves = f"{route_line(row.from_model, row.from_provider)}{fallback} -> {route_line(row.to_model, row.to_provider)}"
    return f"{row.session_id}  {row.title[:40] or '(untitled)'}  {moves if row.to_provider else ''}  {result}"


# -- the control socket ---------------------------------------------------------------------------

def control_verb(runner: Any, loop: asyncio.AbstractEventLoop) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """The handler ``hermes sessions set-model`` talks to. It runs on the socket's own worker, never the loop."""

    def handler(params: dict[str, Any]) -> dict[str, Any]:
        future = asyncio.run_coroutine_threadsafe(_answer(runner, params), loop)
        try:
            return future.result(timeout=SERVER_TIMEOUT)
        except BatchRefused as exc:
            return {"refused": str(exc)}
        except concurrent.futures.TimeoutError:
            future.cancel()
            return {"refused": f"the gateway did not finish the request in {SERVER_TIMEOUT:.0f} s; see --status"}

    return handler


async def _answer(runner: Any, params: dict[str, Any]) -> dict[str, Any]:
    from gateway.owner_reach import configured_owner_ids

    request = BatchRequest.from_params(params["request"])
    # Whoever reaches this socket is the operator of this gateway: the owner's own chats, on every platform.
    actor = Actor(str(params["actor"]), await asyncio.to_thread(configured_owner_ids))
    return await perform(runner, request, actor)


async def perform(runner: Any, request: BatchRequest, actor: Actor,
                  approved: Optional[frozenset[tuple[str, ...]]] = None) -> dict[str, Any]:
    engine = engine_of(runner)
    if request.revert:
        return view(*await engine.revert(request, actor))
    if request.status:
        batch = await engine.find(request.batch)
        return view(batch, named_rows(batch.rows, request.session_ids, f"batch {batch.id} has no chat"))
    batch, warnings = await engine.switch(request, actor, approved)
    return view(batch, batch.rows, dry_run=request.dry_run, warnings=warnings)


# -- the slash command ----------------------------------------------------------------------------

async def slash_command(runner: Any, event: Any) -> Optional[str]:
    """``/model-batch``: list every chat that would change, then ask, then do it."""
    text = event.get_command_args().strip()
    if not text:
        return _USAGE
    try:
        request = parse_tokens(shlex.split(text))
        actor, user_id = await _chat_actor(event), str(event.sender_id())
        preview = await perform(runner, dataclasses.replace(request, dry_run=not request.status), actor)
    except ValueError as exc:  # BatchRefused, or shlex on an open quote
        return f"❌ {exc}"
    try:
        listing = await _told_in(runner, event.source, user_id, preview)
    except BatchRefused as exc:
        return f"❌ {exc}"
    asked = _changing(preview, request)
    if request.status or request.dry_run or not asked:
        return listing
    # Of its own: a prompt is cut to one message, and a yes is only good for chats that were shown.
    if not await _posted(runner, event, listing):
        return "❌ The list of chats could not be posted here, so nothing was changed."
    # The yes is for the chats and the batch in this list, whatever matches the flags when it comes.
    bound = dataclasses.replace(request, session_ids=tuple(row.session_key for row in asked), where=(),
                                all_active=False, batch=preview["batch"], yes=True)
    approved = frozenset(row.move for row in asked)

    async def on_choice(choice: str) -> str:
        if choice == "cancel":
            return "🟡 Cancelled; no chat was changed."
        try:
            started = await perform(runner, bound, actor, approved)
        except BatchRefused as exc:
            return f"❌ {exc}"
        runner._track_background_task(_report(runner, event.source, started["batch"], bound.session_ids, user_id))
        return f"🔀 Batch {started['batch']} started; the result follows here."

    from approval.slash_confirm import gate_on
    if not gate_on(runner._read_user_config(), "destructive_slash_confirm"):   # approvals are off: the list is posted, nothing is asked
        return await on_choice("once")

    prefix = runner._typed_command_prefix_for(event.source.platform)
    count = "this chat" if len(asked) == 1 else f"these {len(asked)} chats"
    verb = f"Put {count} back?" if request.revert else f"Move {count}?"
    return await runner._request_slash_confirm(  # approval-gate-ok: gate_on above; with approvals off nothing is asked
        event=event, command="model-batch", title=verb, handler=on_choice, requester_only=True,
        message=f"**{verb}** See the list above. Text fallback: `{prefix}approve` or `{prefix}cancel`.")


async def _posted(runner: Any, event: Any, text: str) -> bool:
    adapter = runner._delivery_adapter_for(event.source)
    if adapter is None:
        return False
    metadata = runner._thread_metadata_for_source(event.source, runner._reply_anchor_for_event(event))
    return bool((await adapter.send(str(event.source.chat_id), text, metadata=metadata)).success)


async def _report(runner: Any, source: Any, batch_id: str, session_keys: tuple[str, ...], user_id: str) -> None:
    engine = engine_of(runner)
    batch = await engine.find(batch_id)
    await engine.settled(batch)
    answer = view(batch, [row for row in batch.rows if row.session_key in session_keys])
    try:
        text = await _told_in(runner, source, user_id, answer)
    except BatchRefused:  # the batch has run: the counts are all that may be said here
        text = (f"{table(answer, only=_rows_of_chat(runner, source, answer))}\nThe other chats could not be listed in "
                f"your direct messages; use `/model-batch --status --batch {batch.id}` there.")
    await runner._send_model_switch_followup(source, text)


async def _told_in(runner: Any, source: Any, user_id: str, answer: dict[str, Any]) -> str:
    """The text for *source*'s chat. Where others read along it lists that chat only; the full list goes to the
    owner's direct chat first. :class:`BatchRefused` when that cannot be delivered."""
    if source.chat_type == "dm" and not source.shared_session:
        return table(answer, skipped=_CHAT_SKIPPED)
    here = _rows_of_chat(runner, source, answer)
    text = table(answer, skipped=_CHAT_SKIPPED, only=here)
    if not (others := len(answer["rows"]) - len(here)):
        return text
    if not await _sent_directly(runner, source, user_id, table(answer, skipped=_CHAT_SKIPPED)):
        raise BatchRefused("others can read this chat and the list could not be sent to your direct messages, so nothing "
                           "was changed. Run it in a direct chat with me, or use `hermes sessions set-model`.")
    return f"{text}\n{others} of them are in other places; your direct messages have the full list."


def _rows_of_chat(runner: Any, source: Any, answer: dict[str, Any]) -> frozenset[str]:
    """The session keys in *answer* that belong to *source*'s own chat."""
    def place(where: Any) -> tuple[Any, ...]:
        return where.platform, str(where.chat_id), str(where.thread_id or "")

    keys = [row["session_key"] for row in answer["rows"]]
    entries = [entry for key in keys if (entry := runner.session_store.entry_for(key)) is not None]
    return frozenset(entry.session_key for entry in entries if entry.origin is not None and place(entry.origin) == place(source))


async def _sent_directly(runner: Any, source: Any, user_id: str, text: str) -> bool:
    adapter = runner._delivery_adapter_for(source)
    find = getattr(adapter, "direct_chat_id", None)
    if find is None:
        return False
    try:
        return bool((await adapter.send(await find(user_id), text)).success)
    except Exception:
        logger.warning("Model batch: no direct message to the owner on %s", source.platform.value, exc_info=True)
        return False


def _changing(answer: dict[str, Any], request: BatchRequest) -> list[Row]:
    """The rows of a preview that a yes would change."""
    states = {"switched", "waiting"} if request.revert else {"planned"}
    return [Row(**row) for row in answer["rows"] if row["state"] in states]


async def _chat_actor(event: Any) -> Actor:
    """The sender, who must be the owner. An admin of a platform is not: a shared thread does not show who is in it."""
    from gateway.owner_reach import configured_owner_ids

    user_id = str(event.sender_id() or "")
    owners = await asyncio.to_thread(configured_owner_ids)
    if user_id and user_id in owners.get(event.source.platform.value, ()):
        return Actor(event.source.user_name or user_id, owners)
    raise BatchRefused("only this gateway's owner (gateway.owner_reach.owner_ids) may move other chats")
