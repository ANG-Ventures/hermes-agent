import sys
sys.path.insert(0, "..")
from t73_hunks import File

f = File("gateway/run_goals.py", "../conf/gateway_run_goals.py")
o, t, put = f.ours, f.theirs, f.put
put(1, "import contextvars\nimport functools")
put(2, o(2) + "\n" + t(2))
put(3, o(3).replace('''        """Configured /goal turn budget (default 20)."""
        try:
            return int(self._goals_config().get("max_turns", 20) or 20)''',
                    '''        """Configured /goal turn budget."""
        try:
            return int(self._goals_config().get("max_turns", DEFAULT_MAX_TURNS) or DEFAULT_MAX_TURNS)'''))
put(4, '''        from agent.estop import check_paused

        if check_paused("heartbeat", logger):
            return  # `hermes pause`: leave the tick unclaimed so it fires after `hermes resume`
''' + t(4).replace("if getattr(self, 'session_authority', None) is not None:",
                   "if getattr(self, 'session_authority', None) is not None and not chat_queue_in_process(self, source):"))
put(5, '        event = self._synthetic_prompt_event(source, prompt, internal=internal, wake_kind="heartbeat")')
put(6, '''        self, *, session_entry: Any, source: Any, final_response: str, event: Any = None, goal_pin: Any = None,
        turn_completed: bool = True, run_generation: int | None = None, turn_received_at: float | None = None,
        stop_epoch: int | None = None, user_message: str | tuple[tuple[int, str], ...] = "",''')
put(7, t(7) + "\n" + o(7).split("\n", 1)[1])
put(8, o(8) + '''

        def judge():  # a goal replaced while the judge ran keeps its row: no stale save or continuation
            with mgr.unless_replaced():
                result = mgr.evaluate_after_turn(
                    final_response or "", **({"baseline": goal_pin[0]} if goal_pin else {}),
                    user_initiated=bool(user_message), user_message=user_message, real_event=_real_event,
                    made_tool_calls=_made_tools, no_progress_turns=_no_progress,
                    turn_effect=_effect, user_spoke=_user_spoke or _goal_turn,
                    nudge_on_read_only_turns=_nudge_read_only, checkin_minutes=_checkin, max_checkins=_max_checkins,
                    turn_completed=turn_completed, human_message=_user_spoke,
                    max_incomplete_turns=self._goal_int_setting("max_incomplete_turns", DEFAULT_MAX_INCOMPLETE_TURNS),
                    goal_self_turn=_self_turn,
                )
                if mgr.superseded:
                    return mgr.continue_after_edit(result) or result
                return result''')
put(9, t(9))
h10 = o(10).split("\n", 1)
put(10, h10[0] + '''
        if mgr.superseded:
            logger.info("goal continuation for %s dropped: goal changed while the judge ran", _sid)
            return
''' + h10[1])
h11 = o(11)[:o(11).index('        if getattr(source, "platform", None) == Platform.LOCAL:')]
put(11, h11.replace('''                lambda: _load_goal_raw(mgr.session_id, strict=True))''',
                    '''                lambda: _load_goal_raw(live_session(_get_session_db(), mgr.session_id, _meta_key), strict=True))''')
    .replace("        from hermes_cli.goals import _load_goal_raw, same_active_goal\n",
             "        from hermes_cli.goals.manager import _get_session_db, _load_goal_raw, _meta_key, same_active_goal\n"
             "        from hermes_cli.goals.rotation import live_session\n")
    + t(11).replace("prompt, mgr.state, stop_epoch)", "prompt, state_now, stop_epoch)", 1)
    .replace('''        if source.platform == Platform.LOCAL or (executing_admission.get() and source.platform != Platform.API_SERVER):
''', '''        # A chat on the fork's in-process queue always drains one: its continuation stays off the durable FIFO.
        if source.platform == Platform.LOCAL or (
                executing_admission.get() and source.platform != Platform.API_SERVER
                and not chat_queue_in_process(self, source)):
'''))
put(12, t(12).replace('''            followup = self._synthetic_prompt_event(source, prompt)
''', '''            # Synthetic continuation from the goal judge, not authored by the human. Without ``internal``
            # the shared-multi-user sender prefix would stamp "[<user>] " onto it (impersonation; same
            # class as the boot-resume ghost message, 2026-07-10).
            followup = self._synthetic_prompt_event(source, prompt, internal=True, wake_kind="goal", wake_sub="continue")
            followup._goal_self_continuation = True  # provenance for the self-chain hold (t_1e82dd00)
'''))
put(13, o(13).rstrip("\n") + "\n\n" + t(13))
put(14, '''        self, *, agent_result: Any, source: Any, is_internal: bool, event: Any = None, goal_pin: Any = None,
        parts: tuple = ("goal continuation", "loop completion"), stop_epoch: int | None = None, touch: bool = True,''')
h15 = t(15)
i = h15.index("        # Empty interrupted/errored responses must not drive")
j = h15.index("        # The turn's tick claim;")
k = h15.index("        if final_text.strip() and not no_evidence:")
put(15, h15[:i].replace("touch_activity=not is_internal,", "touch_activity=touch and not is_internal,")
    + '''        # Blank failed turns still need goal failure accounting; blank successful turns can
        # reset that streak without judging. An in-flight /loop tick must always be settled. A failed
        # turn with text (a refusal: its folder is gone) is no evidence either (the TUI's hook skips it
        # the same way): the tick is released with no text, so a --until judge never grades it, and the
        # goal at most counts it as incomplete.
        failed = setup_ended or self._turn_failed()
        # A turn the user stopped is no evidence either: its text is the interruption notice, so
        # judging it re-admitted the continuation the user had just cancelled. The TUI's hook
        # skips interrupted turns the same way; nor is a stop a failure the goal should count.
        interrupted = self._turn_interrupted()
        no_evidence = failed or interrupted
''' + h15[j:k] + '''        explicit_completed = (agent_result.get("completed") if isinstance(agent_result, dict)
                              else getattr(event, "_goal_turn_completed", None))
        from agent.turn_failure_copy import is_max_iteration_handoff

        completed = (explicit_completed is not False and not failed) or is_max_iteration_handoff(agent_result)
        unexecuted_wake = (getattr(event, "_goal_idle_wake", False) is True
                           and getattr(event, "_goal_execution_started", False) is not True)
        if (not unexecuted_wake and not setup_ended and not interrupted
                and ((final_text.strip() and not failed) or explicit_completed is not None)):
            hooks.insert(0, ("goal continuation", functools.partial(
                self._post_turn_goal_continuation, event=event, goal_pin=goal_pin, turn_completed=completed,
                stop_epoch=stop_epoch, user_message=_goal_reply(event, is_internal),
                turn_received_at=getattr(event, "_received_at", None))))''')
put(16, t(16))
put(17, '''        if session_key and self._stop_latched(session_key):
            return  # /stop latched: hold the tick (stays due) instead of firing it into the held queue

        def _load():
            # Both read state.db under the store's lock; a writer holding it would freeze the loop.
            return None if goal_blocks_loop_tick(sid) else LoopManager(session_id=sid)

        mgr = await self._run_in_executor_with_context(_load)
        if mgr is None or not mgr.is_due(now):''')
put(18, '''            in_process = chat_queue_in_process(self, source)
            if slash or in_process or not await admit_route_wake(
                    self, adapter, source, wakeup, "loop-tick", request_id=claim,
                    heartbeat_session_id=sid if quiet else None):
                if busy:  # no committed input to queue behind yet: wait for idle (heartbeat's rule)
                    await self._run_in_executor_with_context(mgr.abandon_tick)
                    return
                if not await self._authorize_source_prepared(source, lambda: self._revived_sender_authorized(source, "loop", sid)):  # ty: ignore[missing-attribute]  # GatewayRunner mixin
                    await self._run_in_executor_with_context(mgr.abandon_tick)  # nothing ran; re-checked at the next interval
                    return
                # A slash tick is completed below while its command's turn is only spawned: its claim is
                # released by then, so the turn carries the empty one (the guard passes it, and its own
                # post-turn hook never completes a later tick's claim).
                event = self._loop_tick_event(source, wakeup, "" if slash else claim, sid, quiet)
                refused = []

                def _admit(key: str) -> bool:
                    # The /stop check above precedes the adapter's own awaits: re-check at the claim
                    # (same class as Prism eb13daf988ed).
                    if self._stop_latched(key):
                        refused.append(key)
                        return False
                    return True

                event._admission_check = _admit
                await adapter.handle_message(event)
                if refused:  # nothing ran: roll the tick back (stays due)
                    await self._run_in_executor_with_context(mgr.abandon_tick)
                    return
                if getattr(event, "_dead_home_diverted", False) is True:
                    # t_9aadce69: diverted, no turn will complete this tick: settle it here (else it stays
                    # awaiting_response and every later scan skips the loop).
                    await self._run_in_executor_with_context(mgr.complete_tick, "")
                    return
            # A slash tick is completed here, at dispatch (caps + scheduling): a pure command never reaches
            # the post-turn completion hook, and a skill's spawned turn reaches it with the empty claim.
            if slash:''')
f.finish([
    ("            from hermes_cli.goals import _load_goal_raw\n            sid =",
     "            from hermes_cli.goals.manager import _load_goal_raw\n            sid ="),
    ('''        event: Any = None,
    ) -> None:
        """Run the post-turn hooks (the /goal judge) AFTER''', '''        event: Any = None, stop_epoch: int | None = None,
    ) -> None:
        """Run the post-turn hooks (the /goal judge) AFTER'''),
    ("kwargs = dict(agent_result=agent_result, source=source, is_internal=is_internal, event=event)",
     "kwargs = dict(agent_result=agent_result, source=source, is_internal=is_internal, event=event, stop_epoch=stop_epoch)"),
    ('''            # is_internal=True: no routing touch before''', '''            # touch=False: no routing touch before'''),
    ('''                self, **{**kwargs, "is_internal": True}, parts=("loop completion",))''',
     '''                self, **kwargs, touch=False, parts=("loop completion",))'''),
    ('''        if msg and source is not None:
            await self._defer_goal_status_notice_after_delivery(source, msg)

    async def _post_turn_loop_judge''', '''        if msg and source is not None:
            await self._defer_goal_status_notice_after_delivery(source, msg, run_generation=run_generation)

    async def _post_turn_loop_judge'''),
    ('''            await self._defer_goal_status_notice_after_delivery(source, msg, run_generation=run_generation)

    async def _release_dropped''', '''            await self._defer_goal_status_notice_after_delivery(source, msg)

    async def _release_dropped'''),
    ('''        event = self._synthetic_prompt_event(source, wakeup, internal=True)
        if claim is not None:''', '''        event = self._synthetic_prompt_event(source, wakeup, internal=True, wake_kind="loop")
        if claim is not None:'''),
    ('''            source, session_key = self._loop_route_source(route, route.get("profile") or profile)
''', '''            # Off the loop (Aegis, 2026-09-23): the source resolver reads the session store, which
            # under 6+ live turns convoyed behind the writer lock and blocked the loop for 10-50 s.
            source, session_key = await self._run_in_executor_with_context(
                self._loop_route_source, route, route.get("profile") or profile)
'''),
    ('''        # slash-command loop (and any loop without an authority) waits for the chat to go idle: it stays
        # due and the next scan retries.
''', '''        # slash-command loop (and any loop without an authority, or on the in-process chat queue) waits for
        # the chat to go idle: it stays due and the next scan retries.
'''),
    ("        if busy and not self._loop_queues_behind_busy(mgr.state):\n",
     "        if busy and (chat_queue_in_process(self, source) or not self._loop_queues_behind_busy(mgr.state)):\n"),
    ('''            is_command = wakeup.lstrip().startswith("/")
''', ""),
    ('''        # construct''', '''        # construct''') if False else ("    # ── /goal idle wakes (gateway safety net)", "    # ── /goal idle wakes (gateway safety net)"),
])
