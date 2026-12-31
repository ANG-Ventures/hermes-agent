"""Runs batches: each chat is switched between its turns, by its own ``/model`` handler, and can be put back.

Every state change is on disk before the next step, so after a restart the watcher (``tick``) goes on: chats
still waiting are switched, and a batch whose ``until`` has come is reverted.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any, Optional

from gateway.chat_model_pins import ChatModelPins
from gateway.model_batch.records import OPEN_STATES, Batch, BatchFiles, Row, new_id
from gateway.model_batch.request import BatchRefused, BatchRequest
from gateway.model_batch.selection import Actor, Selection, on_fallback, route_line, same_route, saved_choice
from gateway.model_batch.turns import BUSY, run_after_turn, run_when_idle, turn_mark
from hermes_constants import canonical_reasoning_word

logger = logging.getLogger(__name__)

TICK_SECONDS = 5.0
_CHATS_AT_ONCE = 3  # a compaction is a full-context model call
_SWITCH_TIMEOUT = 120.0  # a cold model list fetch can take 15 s
_COMPRESS_TIMEOUT = 900.0
_UNTIL_TRIES, _UNTIL_RETRY_SECONDS = 5, 300.0  # an automatic revert that fails: nobody is there to repeat it


def engine_of(runner: Any) -> "ModelBatches":
    engine = vars(runner).get("_model_batches")
    if engine is None:
        from hermes_constants import get_process_hermes_home
        engine = vars(runner)["_model_batches"] = ModelBatches(runner, BatchFiles(get_process_hermes_home()))
    return engine


class ModelBatches:
    def __init__(self, runner: Any, files: BatchFiles):
        self._runner, self._files = runner, files
        self._batches: Optional[dict[str, Batch]] = None
        self._load_lock, self._save_lock = asyncio.Lock(), asyncio.Lock()
        self._slots = asyncio.Semaphore(_CHATS_AT_ONCE)
        self._busy_rows: set[tuple[str, str]] = set()  # (batch id, session key) being worked on now
        self._armed: dict[tuple[str, str], Any] = {}  # ... -> the turn whose end will switch it
        self._tasks: set[asyncio.Task] = set()

    # -- what the surfaces call -------------------------------------------------------------------

    async def switch(self, request: BatchRequest, actor: Actor,
                     approved: Optional[frozenset[tuple[str, ...]]] = None) -> tuple[Batch, list[str]]:
        """``(batch, warnings)``; the batch runs in the background unless this is a dry run. ``approved``: the
        ``Row.move`` of each listed chat a person said yes to; no other move is made."""
        selection = Selection(self._runner, request, actor)
        rows = await selection.rows()
        for row in rows:
            if row.state == "planned" and approved is not None and row.move not in approved:
                row.state, row.note = "skipped", "its model or target changed after you were asked"
        batch = Batch(id=new_id(), created_at=time.time(), actor=actor.name, reason=request.reason.strip(),
                      effort=request.effort.strip().lower(), compress=request.compress, until=request.until, rows=rows)
        if request.dry_run:
            return batch, selection.warnings
        if selection.warnings and not request.yes:
            raise BatchRefused("\n".join([*selection.warnings, "Nothing was changed. Add --yes to go ahead."]))
        for row in rows:
            if row.state == "planned":
                row.state = "waiting"
        batches = await self._loaded()
        await self._replace_waiting({row.session_key for row in batch.open_rows}, batch.id)
        batches[batch.id] = batch
        await self._save(batch)
        self._start(batch)
        return batch, selection.warnings

    async def revert(self, request: BatchRequest, actor: Actor) -> tuple[Batch, list[Row]]:
        """The batch and those of its rows that are put back."""
        batch = await self.find(request.batch, revertable=True)
        chosen = named_rows(batch.revertable, request.session_ids, f"batch {batch.id} has nothing to revert for")
        if not chosen:
            raise BatchRefused(f"batch {batch.id} has nothing to revert")
        if not request.dry_run:
            await self._revert_rows(batch, chosen, actor.name, request.reason.strip() or f"revert of {batch.id}")
        return batch, chosen

    async def find(self, batch_id: str = "", *, revertable: bool = False) -> Batch:
        """The named batch, else the newest one (``revertable``: the newest with something to put back)."""
        batches = await self._loaded()
        if batch_id:
            if (batch := batches.get(batch_id)) is None:
                raise BatchRefused(f"there is no batch {batch_id}")
            return batch
        for batch in sorted(batches.values(), key=lambda b: b.created_at, reverse=True):
            if batch.revertable or not revertable:
                return batch
        raise BatchRefused("there is no batch to revert" if revertable else "no batch was run here yet")

    async def settled(self, batch: Batch) -> None:
        """Wait until every chat that is idle now has been moved."""
        while any(row.in_hand for row in batch.rows):
            await asyncio.sleep(0.5)

    async def tick(self) -> None:
        if getattr(self._runner, "_draining", False):
            return
        for batch in list((await self._loaded()).values()):
            if batch.until is not None and batch.until <= time.time():
                await self._expire(batch)
            elif batch.open_rows:
                self._start(batch)

    async def _expire(self, batch: Batch) -> None:
        """Revert a batch whose time has come. A chat that could not be put back is ``switched`` again: it stays
        due for a few tries, after which ``_put_back`` tells the chat."""
        due = batch.revertable
        batch.until_tries += bool(due)
        again = (due or batch.open_rows) and batch.until_tries < _UNTIL_TRIES
        batch.until = time.time() + _UNTIL_RETRY_SECONDS if again else None
        if due:
            await self._revert_rows(batch, due, batch.actor, f"the time set for {batch.id} has come")
        else:
            await self._save(batch)

    async def watch(self) -> None:
        while self._runner._running:
            await asyncio.sleep(TICK_SECONDS)
            try:
                await self.tick()
            except Exception:
                logger.exception("Model batch tick failed")

    # -- records ----------------------------------------------------------------------------------

    async def _loaded(self) -> dict[str, Batch]:
        async with self._load_lock:
            if self._batches is None:
                self._batches = await asyncio.to_thread(self._files.load)
            return self._batches

    async def _save(self, batch: Batch) -> None:
        async with self._save_lock:  # rows of one batch finish at the same time
            await asyncio.to_thread(self._files.save, batch)

    async def _replace_waiting(self, keys: set[str], batch_id: str) -> None:
        """A newer batch decides for a chat that an older one has not switched yet."""
        for older in (await self._loaded()).values():
            replaced = [row for row in older.rows if row.state == "waiting" and row.session_key in keys]
            for row in replaced:
                row.state, row.note = "cancelled", f"replaced by {batch_id}"
            if replaced:
                await self._save(older)

    async def _revert_rows(self, batch: Batch, rows: list[Row], actor: str, reason: str) -> None:
        batch.reverted_by, batch.revert_reason = actor, reason
        for row in rows:
            if row.state == "waiting" and not row.prior_saved:
                row.state, row.note = "cancelled", "reverted before it was switched"
            else:
                row.state, row.note = "reverting", ""
        await self._save(batch)
        self._start(batch)

    # -- the work ---------------------------------------------------------------------------------

    def _start(self, batch: Batch) -> None:
        for row in batch.open_rows:
            if (batch.id, row.session_key) not in self._busy_rows:
                task = asyncio.create_task(self._advance(batch, row))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

    async def _advance(self, batch: Batch, row: Row) -> None:
        """Move one open row on: now when its chat is idle, else arm the end of the running turn."""
        mark = (batch.id, row.session_key)
        if mark in self._busy_rows:
            return
        self._busy_rows.add(mark)
        try:
            entry = self._runner.session_store.entry_for(row.session_key)
            if entry is None:
                await self._settle(batch, row, "failed", "the chat's session is gone")
                return
            source = self._runner._source_as_user(entry, row.acting_user)
            if source is None:
                await self._settle(batch, row, "switched" if row.state == "reverting" else "failed",
                                   "the chat is no longer the owner's")
                return
            if self._runner._delivery_adapter_for(source) is None:
                row.note = "waiting for its platform to connect"
                return
            async with self._slots:
                done = await run_when_idle(self._runner, row.session_key, source, lambda: self._work(batch, row, source))
            if done is BUSY:
                await self._arm(batch, row, source)
        except Exception as exc:  # health: allow BLE001 -- one chat's fault ends its row, with a traceback, not the batch
            await self._fail(batch, row, exc)
        finally:
            self._busy_rows.discard(mark)

    async def _arm(self, batch: Batch, row: Row, source: Any) -> None:
        mark, turn = (batch.id, row.session_key), turn_mark(self._runner, source)
        if not row.mid_turn:
            row.mid_turn = True
            await self._save(batch)
        if turn is None or self._armed.get(mark) == turn:
            return  # no reply to wait for (the next tick looks again), or already armed
        self._armed[mark] = turn

        async def at_turn_end() -> None:
            self._armed.pop(mark, None)
            if row.state not in OPEN_STATES or mark in self._busy_rows:
                return
            compacts = batch.compress and row.state == "waiting"
            if compacts and self._slots.locked():
                return  # the next tick queues it for a slot; waiting here would hold up the chat
            self._busy_rows.add(mark)
            try:
                async with self._slots if compacts else contextlib.nullcontext():
                    await self._work(batch, row, source)
            except Exception as exc:  # health: allow BLE001 -- as in _advance
                await self._fail(batch, row, exc)
            finally:
                self._busy_rows.discard(mark)

        run_after_turn(self._runner, source, at_turn_end, timeout=_COMPRESS_TIMEOUT if batch.compress else _SWITCH_TIMEOUT)

    async def _fail(self, batch: Batch, row: Row, exc: Exception) -> None:
        """Call from an ``except`` block. A chat that could not be put back can be reverted again."""
        logger.exception("Model batch %s: %s failed", batch.id, row.session_id)
        await self._settle(batch, row, "switched" if row.state == "reverting" else "failed", f"{type(exc).__name__}: {exc}")

    async def _settle(self, batch: Batch, row: Row, state: Any, note: str = "") -> None:
        self._armed.pop((batch.id, row.session_key), None)
        row.state, row.note, row.mid_turn = state, note, False
        await self._save(batch)

    async def _work(self, batch: Batch, row: Row, source: Any) -> None:
        async with self._runner._async_profile_scope_for_source(source):
            if row.state == "waiting":
                await self._switch(batch, row, source)
            # Reverted while its switch ran: go on at once, still between the chat's turns.
            if row.state == "reverting":
                await self._put_back(batch, row, source)

    async def _switch(self, batch: Batch, row: Row, source: Any) -> None:
        key = row.session_key
        if not row.prior_saved:  # once: after a restart mid-switch the chat may already hold the target
            prior, revision = await self._saved(key)
            if row.state != "waiting":  # reverted or replaced meanwhile
                return
            row.prior, row.prior_revision, row.prior_saved = prior, revision, True
            if batch.effort:  # the landed one before it lands: a stop in between must not hide it from a revert
                row.prior_effort, row.landed_effort = self._effort(key), canonical_reasoning_word(batch.effort)
            if prior:  # changed since the batch was made, when it waited for a turn to end
                row.from_model, row.from_provider = prior["model"], prior["provider"]
            await self._save(batch)
        if batch.compress and not row.compressed:
            await self._compress(row, source)
            await self._save(batch)
        commands = [row.command]
        if batch.effort:
            commands.append(f"/reasoning {batch.effort}")
        done = await self._run(key, source, commands)
        now, revision = await self._saved(key)
        # What /model saved is the truth, also when it spells the route in another way than was foreseen. One that
        # landed before a restart wrote the pin; the target alone proves nothing, a chat on its fallback had it before.
        landed = "/model" in done["landed"] or (
            same_route(now, {"model": row.to_model, "provider": row.to_provider})
            and (now, revision) != (row.prior, row.prior_revision))
        if now is None or not landed:
            await self._settle(batch, row, "failed", _first_line(done["replies"]))
            return
        row.to_model, row.to_provider = now["model"], now["provider"]
        row.to_alias, row.landed_revision = now.get("alias", ""), revision
        row.landed_effort = self._effort(key) if batch.effort else ""
        if row.serving:
            await self._free_other_topics(key)
        await self._settle(batch, row, "reverting" if row.state == "reverting" else "switched")
        await self._runner._send_model_switch_followup(
            source, f"🔀 Moved to `{route_line(row.to_model, row.to_provider)}` (was `{row.serving or route_line(row.from_model, row.from_provider)}`) "
                    f"by {batch.actor}: {batch.reason}")

    async def _put_back(self, batch: Batch, row: Row, source: Any) -> None:
        key = row.session_key
        now, revision = await self._saved(key)
        landed = _same_choice(now, {"model": row.to_model, "provider": row.to_provider, "alias": row.to_alias})
        # The same model again, set by a later batch or /model, is a newer choice.
        newer = bool(row.landed_revision) and revision != row.landed_revision
        if not landed or newer:
            # A batch that only took the chat off its fallback landed on the prior choice: having it is no revert.
            back = not landed and _same_choice(now, row.prior)
            await self._settle(batch, row, "reverted" if back else "kept",
                               "" if back else "its model was changed after the batch; left as it is")
            return
        commands = [_restore_command(row.prior)]
        restore_effort = bool(row.landed_effort) and self._effort(key) == row.landed_effort
        if restore_effort:
            commands.append(f"/reasoning {row.prior_effort}")
        done = await self._run(key, source, commands)
        before, (now, revision) = (now, revision), await self._saved(key)
        # As in _switch: after a move off a fallback the prior model is there also when /model was refused.
        if not same_route(now, row.prior) or not ("/model" in done["landed"] or (now, revision) != before):
            why = _first_line(done["replies"])
            await self._settle(batch, row, "switched", f"not reverted: {why}")
            if batch.until_tries and batch.until is None:  # the last automatic try
                await self._runner._send_model_switch_followup(
                    source, f"⚠️ This chat should be back on `{route_line(row.from_model, row.from_provider)}` by now, but "
                            f"stays on `{route_line(row.to_model, row.to_provider)}`: {why}. Try "
                            f"`/model-batch --revert --batch {batch.id}`.")
            return
        await self._hand_back(row.prior_revision, revision)
        effort_back = not restore_effort or self._effort(key) == row.prior_effort
        await self._settle(batch, row, "reverted", "" if effort_back else f"its effort was not put back to {row.prior_effort}")
        await self._runner._send_model_switch_followup(
            source, f"🔀 Moved back to `{route_line(row.from_model, row.from_provider)}` (was "
                    f"`{route_line(row.to_model, row.to_provider)}`) by {batch.reverted_by}: {batch.revert_reason}")

    async def _saved(self, session_key: str) -> tuple[Optional[dict[str, Any]], str]:
        """The chat's own choice and the revision of its pin, the revision first: a change in between makes it
        stale, so a revert leaves the chat alone."""
        def read() -> tuple[Optional[dict[str, Any]], str]:
            store = self._runner.session_store
            pin = store._chat_pin_key(session_key)
            revision = ChatModelPins(store.sessions_dir).revision(*pin) if pin else ""
            return saved_choice(self._runner, session_key), revision
        return await asyncio.to_thread(read)

    async def _free_other_topics(self, session_key: str) -> None:
        """The chat's other sessions share its choice, which did not change: nothing else takes them off their fallback."""
        store = self._runner.session_store
        pin = store._chat_pin_key(session_key)
        for entry in store.snapshot_entries() if pin else ():
            other = entry.session_key
            if other == session_key or store._chat_pin_key(other, entry) != pin:
                continue
            if on_fallback(agent := self._runner._resident_agent_for(other)):
                await asyncio.to_thread(self._runner._clear_fallback_for_user_route, other, agent)
                self._runner._evict_cached_agent(other, release_after_turn=True)

    async def _hand_back(self, prior: str, restored: str) -> None:
        """A revert put back what an earlier batch had set: that batch can be reverted next."""
        for batch in list((await self._loaded()).values()) if prior else ():
            if rows := [row for row in batch.rows if row.landed_revision == prior]:
                for row in rows:
                    row.landed_revision = restored
                await self._save(batch)

    async def _run(self, session_key: str, source: Any, commands: list[str]) -> dict[str, list[str]]:
        """Each command through its typed handler (``landed``, ``replies``), its reply kept for the row instead of posted. The /model
        confirmation prompt is skipped: whoever ran the batch saw its warnings."""
        return await self._runner._run_agent_route_commands(session_key, source, commands, quiet=True)

    def _effort(self, session_key: str) -> str:
        """The ``/reasoning`` argument that gives the chat its present effort."""
        state = self._runner._peek_session_state(session_key)
        chosen = state.conversation.reasoning_override if state is not None else None
        if chosen is None:
            chosen = getattr(self._runner.session_store.entry_for(session_key), "reasoning_override", None)
        if not chosen:
            return "reset"
        if chosen.get("persistent"):
            return "persistent"
        return "none" if chosen.get("enabled") is False else str(chosen["effort"])

    async def _compress(self, row: Row, source: Any) -> None:
        """The chat's normal ``/compress``. One that fails does not stop the switch; the row says so."""
        from agent.conversation_compression_manual import MIN_MESSAGES, parse_compress_args
        from agent.manual_compression_feedback import MANUAL_TRIGGER_CLAUSE

        entry = self._runner.session_store.entry_for(row.session_key)
        try:
            history = await self._runner.async_session_store.load_transcript(entry.session_id)
            if len(history) < MIN_MESSAGES:
                row.compressed = "no: too short"
                return
            outcome = await self._runner._run_manual_compression_outcome(source, entry, history, parse_compress_args(""))
        except Exception as exc:
            logger.warning("Model batch: compacting %s failed", row.session_id, exc_info=True)
            row.compressed = f"no: {type(exc).__name__}: {exc}"
            return
        row.tokens_before, row.tokens_after = outcome.before_tokens, outcome.after_tokens
        why = _first_line([outcome.text]).removeprefix("🗜️ ").replace(MANUAL_TRIGGER_CLAUSE, "")  # nobody typed it
        row.compressed = "yes" if outcome.status == "compressed" else f"no: {why}"
        if (entry := self._runner.session_store.entry_for(row.session_key)) is not None:
            row.session_id = entry.session_id  # a compaction can continue the chat under a new id


def named_rows(rows: list[Row], names: tuple[str, ...], why_not: str) -> list[Row]:
    """Those of *rows* that *names* (session ids or keys) ask for; all of them without names."""
    chosen = [row for row in rows if not names or row.session_id in names or row.session_key in names]
    if missing := set(names) - {name for row in chosen for name in (row.session_id, row.session_key)}:
        raise BatchRefused(f"{why_not} {', '.join(sorted(missing))}")
    return chosen


def _same_choice(a: Optional[dict[str, Any]], b: Optional[dict[str, Any]]) -> bool:
    """The same route through the same alias, which can name another endpoint of the lane."""
    return same_route(a, b) and (a or {}).get("alias", "") == (b or {}).get("alias", "")


def _restore_command(prior: Optional[dict[str, Any]]) -> str:
    if prior is None:
        return "/model reset"
    if prior.get("alias"):  # an alias names its own lane and endpoint
        return f"/model {prior['alias']} --session"
    return f"/model {prior['model']} --provider {prior['provider']} --session"


def _first_line(replies: list[str]) -> str:
    text = next((line.strip() for reply in replies for line in str(reply).splitlines() if line.strip()), "")
    return text.removeprefix("❌ ") or "the /model command changed nothing"
