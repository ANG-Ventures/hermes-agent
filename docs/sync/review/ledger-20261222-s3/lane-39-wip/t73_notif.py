import sys
sys.path.insert(0, "..")
from t73_hunks import File
from t73_store import sub

f = File("gateway/run_notifications.py", "../conf/gateway_run_notifications.py")
o, t, put = f.ours, f.theirs, f.put
put(1, o(1) + "\n" + t(1))
put(2, o(2).replace("_parse_session_key(", "parse_session_key("))
put(3, o(3)[:o(3).index("            async with self._completion_event_scope(evt):")] + t(3))
put(4, "            synth_event.set_turn_origin(_process_event_turn_origin(evt))\n" + o(4))
put(5, '''                    from agent.subagents import background as async_delegation
                    # The claim also reconciles the JSON outbox receipt when another holder already settled the
                    # row. Until it returns, _ledger.claim owns a cancelled claim's cleanup; the caller's
                    # settle takes over only a claim that is already held.
                    claim_id = await _ledger.claim(
                        self._settle_durable_claim,
                        lambda: async_delegation.claim_event_delivery(evt, f"gateway:{id(self)}"),
                        delegation_id,
                    )
                    if claim_id is None:''')
put(6, t(6))
put(7, o(7))
put(8, t(8))
put(9, '''            if not accepted:  # an accepted batch's receipts were written above, both formats together
                operation = "defer" if refused or claim.defer else "release"
                await _ledger.settle_claims(self._settle_durable_claim, [
                    (operation, claim.delegation_id, claim.claim_id),
                    *((operation, str(sibling.get("delegation_id") or ""), claim_id) for sibling, claim_id in sibling_claims),
                ])''')
put(10, t(10).replace("                from gateway.session_automation import completion_admission, producer_identity\n", "")
    .replace("if completion_admission(self, item[1], route=route) is None]", "if not self._completion_committed(item[1], route=route)]"))
put(11, t(11))
put(12, o(12).replace("self._completion_committed(evt)", "self._completion_committed(evt, route=route)"))
g = t(13)
a = g.index("        header = (")
b = g.index("        if getattr(self, 'session_authority', None) is not None:")
ind = lambda s: "\n".join(("    " + ln if ln else ln) for ln in s.split("\n"))
put(13, g[:g.index("        blocks = [")]
    + '''        blocks = [primary_text, *(text for _evt, text, _claim_id in claimed)]
        settled = False
        admitted: list = []
        try:
            if not siblings:
                delivered = await self._deliver_completion_notification(primary_text, primary_evt)
                settled = True
                return delivered
''' + ind(g[a:b].rstrip("\n")) + '''
            if getattr(self, 'session_authority', None) is not None:
                from agent.completion_notices.rendering import completion_resumes_parent, delegation_wakes_parent
                primary_evt = dict(primary_evt, _automation_identities=self._producer_identities(
                    [primary_evt, *(e for e, _ in siblings)]),
                    # One admission carries the whole batch: a failed sibling wakes the parent too, and a
                    # sibling the parent carries on from resumes it under a cron-run primary.
                    **({"_sibling_failed": True} if any(delegation_wakes_parent(e) for e, _ in siblings) else {}),
                    **({"_sibling_resumes": True} if any(completion_resumes_parent(e) for e, _ in siblings) else {}))
            delivered = await self._deliver_completion_notification(
                consolidated, primary_evt, sibling_claims=siblings, admitted=admitted,
            )
            settled = True
        finally:
            if not settled and not admitted:
                # Cancelled or raised before the primary was admitted (an admitted batch's receipts
                # finish off-thread even when the awaiter is cancelled; a refused/failed one releases or
                # defers its sibling claims itself): release every sibling we claimed so a retry or
                # another consumer can take the rows, honestly leaving them pending.
                await _ledger.settle_claims(self._settle_durable_claim, [
                    ("release", str(evt.get("delegation_id") or ""), claim_id) for evt, claim_id in siblings])''')
put(14, "        from gateway.admitted_completion_sweep import SWEEP_INTERVAL_S, sweep_admitted_completions\n"
    + t(14) + "\n        last_admitted_sweep = last_kanban_drain = None")
h = o(15)
put(15, h[h.index("                # Admitted wakes that never"):])
put(16, t(16).replace('evt.get("type") == "async_delegation"]', 'evt.get("type") in self._ASYNC_DELEGATION_EVENT_TYPES]')
    .replace('evt.get("type") != "async_delegation"]', 'evt.get("type") not in self._ASYNC_DELEGATION_EVENT_TYPES]'))
put(17, t(17))

subs = [
    ('''    def _settle_durable_claim_sync(kind''', '''    def _settle_durable_claim(kind'''),
    ('''        """Best-effort ``drop``/``release`` of a durable completion claim."""''',
     '''        """Best-effort ``drop``/``release`` of a durable completion claim. It waits on the SQLite writer lock,
        so the event loop never calls it: ``_ledger.settle_claims`` runs it on the ledger pool."""'''),
    ('''        try:
            return await self._preflight_completion_target(evt, claim, is_async)
        except BaseException:
            # Cancelled (or failed) while verifying the target: the row was claimed above but the caller
            # never sees this claim object, so release it here or it stays held until the orphan sweep.
            if claim.claim_id:
                await self._settle_durable_claim("release", claim.delegation_id, claim.claim_id)
            raise

    async def _preflight_completion_target(self, evt: dict, claim: _CompletionClaim, is_async: bool):
        """Target verification half of ``_preflight_completion_delivery`` (claim already taken)."""
''', ''),
    ('''                if claim.claim_id:
                    await self._settle_durable_claim("drop", claim.delegation_id, claim.claim_id)
                claim.proceed = False
                return claim
''', '''                await _ledger.settle_claims(
                    self._settle_durable_claim, [("drop", claim.delegation_id, claim.claim_id)])
                claim.proceed = False
                return claim
'''),
    ("                from tools.async_delegation import acknowledge_event_outbox\n",
     "                from agent.subagents.background import acknowledge_event_outbox\n"),
    ("        from tools.async_delegation import complete_event_delivery_with_retry\n",
     "        from agent.subagents.background import complete_event_delivery_with_retry\n"),
    ("        from tools.process_registry import COMPLETION_SILENCE_HINT\n",
     "        from agent.completion_notices.rendering import COMPLETION_SILENCE_HINT\n"),
    ("                from tools.async_delegation import active_count, kanban_active_count\n",
     "                from agent.subagents.background import active_count, kanban_active_count\n"),
    ('''        """Bind the event's profile before the pre-flight, admission and durable-ledger reads: recovered
        and supervised watchers start in launch scope, where a served profile's session looks gone."""
        from gateway.run import _async_profile_runtime_scope
        from hermes_constants import get_hermes_home_override
''', '''        """Bind the event's profile before the pre-flight, admission and durable-ledger reads: recovered
        and supervised watchers start in launch scope, where a served profile's session looks gone.

        A JSON-outbox event is stamped with ``_registry_profile_home`` by its PRODUCER; its receipt and
        SQLite claim live in that home, so it is bound directly. Others resolve through their source."""
        from gateway.run import _async_profile_runtime_scope
        from hermes_constants import get_hermes_home_override
        if producer_home := str(evt.get("_registry_profile_home") or "").strip():
            if get_hermes_home_override() == producer_home:
                return contextlib.nullcontext()
            return _async_profile_runtime_scope(Path(producer_home))
'''),
    ('''    def _producer_completion_scope(self, evt: dict):
        """Scope of the PRODUCER that owns the event's durable rows.

        A JSON-outbox event is stamped with ``_registry_profile_home`` by its producer; its receipt and
        SQLite claim live in that home, so classification, injection and receipts bind it directly.
        Unstamped events fall back to the source-derived ``_completion_event_scope``.
        """
        from gateway.run import _async_profile_runtime_scope
        from hermes_constants import get_hermes_home_override
        home = str(evt.get("_registry_profile_home") or "").strip()
        if not home:
            return self._completion_event_scope(evt)
        if get_hermes_home_override() == home:
            return contextlib.nullcontext()
        return _async_profile_runtime_scope(Path(home))

''', ''),
    ('''        # A bare executor future: shield(to_thread(...)) wraps a separately cancellable Task that
        # loop shutdown cancels, dropping a still-queued receipt write (Prism ad88cba956ad class).
        # copy_context().run keeps to_thread's contextvar hand-off: the SQLite receipt resolves
        # state.db from the ambient profile-home override (Prism 0d646d6f5979).
        await asyncio.shield(asyncio.get_running_loop().run_in_executor(
            None, contextvars.copy_context().run, self._acknowledge_accepted_completions, receipts))''',
     '''        # A shielded ledger-pool future, never shield(to_thread(...)): that wraps a separately cancellable
        # Task that loop shutdown cancels, dropping a still-queued receipt write (Prism ad88cba956ad class).
        # The pool keeps the caller's context, so the SQLite receipt resolves state.db from the ambient
        # profile-home override (Prism 0d646d6f5979), and shutdown waits for it before closing state.db.
        await asyncio.shield(_ledger.submit(lambda: self._acknowledge_accepted_completions(receipts)))'''),
    ('''    def _completion_committed(self, evt: dict) -> bool:''',
     '''    def _completion_committed(self, evt: dict, *, route: Optional[str] = None) -> bool:'''),
    ('''        return completion_admission(self, evt) is not None
''', '''        return completion_admission(self, evt, route=route) is not None
'''),
    ('''    _KANBAN_DRAIN_INTERVAL_S = 5.0
''', '''    def _requeue_refused_async_group(self, group: list[dict], completion_queue) -> None:
        """A refused group retries in this boot while an adapter/session store reconnects, on a backoff and
        BOUNDED: a permanently unroutable event otherwise ping-pongs the queue forever. Parked events
        re-deliver from the durable outbox on the next boot."""
        self._back_off_refused_completions(group)
        for evt in group:
            retries = int(evt.get("_temporary_retries", 0)) + 1
            evt["_temporary_retries"] = retries
            refused_since = evt.setdefault("_temporary_refused_since", time.monotonic())
            if time.monotonic() - refused_since < self._TEMPORARY_DELIVERY_RETRY_SECONDS:
                completion_queue.put(evt)
            else:
                logger.warning(
                    "Async delegation event %s undeliverable for %d min (%d "
                    "temporary-failure retries); parking until next boot (outbox remains durable)",
                    evt.get("event_id") or evt.get("delegation_id"),
                    self._TEMPORARY_DELIVERY_RETRY_SECONDS // 60, retries,
                )

    _KANBAN_DRAIN_INTERVAL_S = 5.0
'''),
]
f.finish(subs)

sub("gateway/run_notifications_ledger.py", [
    ("def _submit(fn: Callable[[], Any]) -> asyncio.Future:\n    return",
     "def submit(fn: Callable[[], Any]) -> asyncio.Future:\n    \"\"\"``fn`` on the ledger pool, as an awaitable; shield it when a cancelled caller must not drop it.\"\"\"\n    return"),
    ("    future = _submit(lambda: [settle(*op) for op in ops])", "    future = submit(lambda: [settle(*op) for op in ops])"),
    ("    future = _submit(lambda: late.landed(fn()))", "    future = submit(lambda: late.landed(fn()))"),
    ('''                runner._back_off_refused_completions(group)
                for evt in group:
                    _pr.completion_queue.put(evt)
        except''', '''                runner._requeue_refused_async_group(group, _pr.completion_queue)
        except'''),
])

f = File("gateway/run_notifications_ownership.py", "../conf/gateway_run_notifications_ownership.py")
o, t, put = f.ours, f.theirs, f.put
put(1, '''    async def _is_route_current_session(self, row: Any) -> bool:
        """True when ``row`` is the live session its routing key points at: a human route, even
        if ``_delegate_from`` rode in on compression/gateway_recovery (t_b9d81184)."""
        key = str(row.session_key or "").strip()
        if not key or row.ended_at:
            return False
        try:
            entry = await cast(Any, self).async_session_store.lookup_by_session_key(key)
        except Exception:
            logger.debug("Route lookup failed for %s", key, exc_info=True)
            return False
        return entry is not None and entry.session_id == row.session_id

''' + t(1))
put(2, "            if await self._is_route_current_session(row):\n                return deliver(session_id, row)\n" + t(2))
put(3, t(3))
f.finish()

f = File("gateway/run_notifications_update.py", "../conf/gateway_run_notifications_update.py")
o, t, put = f.ours, f.theirs, f.put
put(1, o(1) + "\n" + t(1).split("\n", 1)[1])
put(2, o(2))
f.finish()
