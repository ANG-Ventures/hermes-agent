"""How a batch is asked for and shown: the control-socket verb, ``/model-batch`` and their shared table."""

from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import shlex
import time
from collections import Counter
from typing import Any, Callable, Optional

from gateway.model_batch.engine import engine_of
from gateway.model_batch.records import Batch, Row
from gateway.model_batch.request import BatchRefused, BatchRequest, parse_tokens
from gateway.model_batch.selection import Actor, route_line

VERB = "session-model-batch"
SERVER_TIMEOUT = 90.0  # a request asks the lane for its models and the platform about each chat
CLIENT_TIMEOUT = SERVER_TIMEOUT + 5.0
_CHAT_ROWS = 30  # a chat message is not a report; the CLI prints every row
_USAGE = ("Usage: `/model-batch --where platform=discord provider=claude-alr --model fable-t --reason \"why\"` "
          "(also `--all-active` or session ids; `--provider`, `--effort`, `--compress`, `--until +6h`), "
          "`/model-batch --revert`, `/model-batch --status`. It lists the chats first and asks before it moves them.")


# -- the table ------------------------------------------------------------------------------------

_SHOWN = ("session_key", "session_id", "title", "platform", "profile", "from_model", "from_provider", "to_model",
          "to_provider", "state", "note", "mid_turn", "compressed", "tokens_before", "tokens_after")


def view(batch: Batch, rows: list[Row], *, dry_run: bool = False, warnings: Optional[list[str]] = None) -> dict[str, Any]:
    """What a client needs to print *rows* of the batch, those its reader may see; plain JSON."""
    reverts = dry_run or batch.revertable or batch.open_rows
    return {"batch": "" if dry_run else batch.id, "until": batch.until if reverts else None, "warnings": warnings or [],
            "in_hand": any(row.in_hand for row in rows),
            "rows": [{name: getattr(row, name) for name in _SHOWN} for row in rows]}


def table(answer: dict[str, Any], *, limit: Optional[int] = None) -> str:
    rows = [Row(**row) for row in answer["rows"]]
    lines = [_row_line(row) for row in rows[:limit]]
    if limit is not None and len(rows) > limit:
        lines.append(f"... and {len(rows) - limit} more")
    counts = Counter("waiting for its turn to end" if row.mid_turn else _STATE_WORDS[row.state] for row in rows)
    summary = f"{len(rows)} chats: " + ", ".join(f"{n} {word}" for word, n in counts.items()) if rows else "No chat matches."
    if answer["batch"]:
        summary = f"Batch {answer['batch']}. {summary}"
    if answer["until"]:
        summary += time.strftime("; reverts by itself at %Y-%m-%d %H:%M", time.localtime(answer["until"]))
    return "\n".join([*lines, summary, *answer["warnings"]])


_STATE_WORDS = {"planned": "to move", "waiting": "in progress", "reverting": "being put back", "kept": "left as they are"} | {
    state: state for state in ("skipped", "switched", "failed", "reverted", "cancelled")}


def _row_line(row: Row) -> str:
    result = "after its running turn" if row.mid_turn else _STATE_WORDS[row.state]
    if row.compressed:
        size = f" {row.tokens_before:,} -> {row.tokens_after:,} tokens" if row.tokens_before and row.tokens_after else ""
        result += f"; compressed {row.compressed}{size}"
    if row.note:
        result += f": {row.note}"
    moves = f"{route_line(row.from_model, row.from_provider)} -> {route_line(row.to_model, row.to_provider)}"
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
    if request.status or request.revert:
        batch = await (engine.revert(request, actor) if request.revert else engine.find(actor, request.batch))
        return view(batch, engine.rows_for(actor, batch.rows))
    batch, warnings = await engine.switch(request, actor, approved)
    return view(batch, batch.rows, dry_run=request.dry_run, warnings=warnings)


# -- the slash command ----------------------------------------------------------------------------

async def slash_command(runner: Any, event: Any) -> Optional[str]:
    """``/model-batch``: list what would change, then ask, then do it."""
    text = event.get_command_args().strip()
    if not text:
        return _USAGE
    try:
        request = parse_tokens(shlex.split(text))
        actor = await _chat_actor(runner, event)
        preview = await perform(runner, dataclasses.replace(request, dry_run=not request.status), actor)
    except ValueError as exc:  # BatchRefused, or shlex on an open quote
        return f"❌ {exc}"
    listing = table(preview, limit=_CHAT_ROWS)
    asked = _changing(preview, request)
    if request.status or request.dry_run or not asked:
        return listing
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
        runner._track_background_task(_report(runner, event.source, actor, started["batch"]))
        return f"🔀 Batch {started['batch']} started; the result follows here."

    prefix = runner._typed_command_prefix_for(event.source.platform)
    verb = "Put these chats back?" if request.revert else "Move these chats?"
    return await runner._request_slash_confirm(
        event=event, command="model-batch", title=verb, handler=on_choice,
        message=f"{listing}\n\n**{verb}** Text fallback: `{prefix}approve` or `{prefix}cancel`.")


async def _report(runner: Any, source: Any, actor: Actor, batch_id: str) -> None:
    engine = engine_of(runner)
    batch = await engine.find(actor, batch_id)
    await engine.settled(batch)
    await runner._send_model_switch_followup(
        source, table(view(batch, engine.rows_for(actor, batch.rows)), limit=_CHAT_ROWS))


def _changing(answer: dict[str, Any], request: BatchRequest) -> list[Row]:
    """The rows of a preview that a yes would change."""
    states = {"switched", "waiting"} if request.revert else {"planned"}
    wanted = set(request.session_ids) if request.revert else set()
    return [Row(**row) for row in answer["rows"] if row["state"] in states
            and (not wanted or wanted & {row["session_id"], row["session_key"]})]


async def _chat_actor(runner: Any, event: Any) -> Actor:
    """The sender's reach: the owner's chats on every platform, or an admin's own on this one."""
    from gateway.owner_reach import configured_owner_ids
    from gateway.slash_access import policy_for_runner_source

    platform, user_id = event.source.platform.value, str(event.sender_id() or "")
    owners = await asyncio.to_thread(configured_owner_ids)
    name = event.source.user_name or user_id
    if user_id and user_id in owners.get(platform, ()):
        return Actor(name, owners)
    policy = policy_for_runner_source(runner, event.source)
    if user_id and policy.enabled and policy.is_admin(user_id):
        return Actor(name, {platform: frozenset({user_id})}, admin_only=True)
    raise BatchRefused("only this gateway's owner, or an admin listed for this platform, may move other chats")
