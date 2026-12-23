import sys
sys.path.insert(0, "..")
from t73_hunks import File

f = File("hermes_cli/goals/manager.py", "../conf/hermes_cli_goals_manager.py")
o, t, put = f.ours, f.theirs, f.put

put(1, "import contextlib\nimport functools\nimport hashlib")
put(2, o(2).strip("\n").replace("def _within_idle_horizon", "def _within_idle_horizon", 1) + "\n" + t(2))
fork_fields = o(3)
i = fork_fields.index("    # Stamped by resume():")
j = fork_fields.index("    # Bumped by every save an evaluate_after_turn makes")
fork_fields = fork_fields[:i] + fork_fields[j:]
put(3, fork_fields + "\n" + t(3).replace(
    '    resumed_at: float = 0.0\n',
    '    # Stamped by resume(): part of the active goal\'s identity (same_active_goal), so a pause+resume\n'
    '    # (which enqueues its own continuation) is not mistaken for a nonterminal edit.\n'
    '    resumed_at: float = 0.0\n'))
put(4, '''        ints = {k: int(data.get(k) or 0) for k in (
            "turns_used", "consecutive_incomplete_turns", "consecutive_parse_failures", "consecutive_transport_failures",
            "waiting_on_delegations", "idle_wakes", "toolless_turns", "revision", "evaluation_writes", "blocker_checks", "round")}
        floats = {k: float(data.get(k) or 0.0) for k in (
            "created_at", "last_turn_at", "waiting_until", "waiting_since", "last_idle_wake_at", "next_blocker_check_at")}''')
put(5, o(5) + "\n" + t(5))
put(6, "        raw = db.state_meta.get_committed(_meta_key(session_id))")
put(7, o(7)[o(7).index("# Identifies this process in retry claims"):])
put(8, '''    progress_state: Optional[GoalState] = None,
    completion_handoff: bool = False,
    cancel_check: Optional[Callable[[], bool]] = None,''')
put(9, '''        from hermes_cli.goal_judge_chain import chain_config, judge_chain
        policy = chain_config(timeout)
        if policy is not None:
            answered: list[str] = []  # the winning rung's reply: its criteria updates feed ``reconcile`` below

            def parse(text: str):
                parsed = _parse_judge_response(text)
                if not parsed[2]:
                    answered[:] = [text]
                return parsed

            result = judge_chain(policy, system_prompt, prompt, _goal_judge_max_tokens(), parse, cancel_check=cancel_check)
            if progress_state is not None and answered:
                reconcile(progress_state, report_excerpt(last_response, _JUDGE_RESPONSE_SNIPPET_CHARS),
                          _extract_json_object(answered[0]) or {})
            return result
        raw = _call_goal_judge_llm(call_llm, system_prompt, prompt, timeout)''')
h10 = o(10)[:o(10).index("class GoalManager:")]
put(10, t(10) + "\n" + h10.rstrip("\n"))
put(11, '''        self._state: Optional[GoalState]
        self._state, self._stored = _load_goal_raw(session_id)
        self._evaluating = False
        self._judged: Optional[dict[str, Any]] = None
        self.superseded = False

''' + o(11)[o(11).index("    def reload("):] + "\n\n" + t(11)[t(11).index("    @contextlib.contextmanager"):])
put(12, '''    def _save(self, *, new_blocker: bool = False) -> GoalState:
        """User verbs and fresh read-modify-writes write. Two callers hold a possibly stale copy, so their
        write is compare-and-set (following a compression that moved the row) and drops when it lost:
        inside ``unless_replaced`` the loss sets ``superseded``; in a bare ``evaluate_after_turn`` it reloads
        and raises ``_StaleGoalWrite`` (the user ran /goal pause or clear while the judge ran)."""
        state = self._state
        assert state is not None
        db = _get_session_db() if self.session_id else None
        if db is None:  # not persisted (warned); _stored still mirrors the row as last seen
            save_goal(self.session_id, state, new_blocker=new_blocker)
            return state
        state.revision += 1
        if self._evaluating:
            state.evaluation_writes += 1
        if self._judged is None and not self._evaluating:
            try:
                _write_goal(db, _meta_key(self.session_id), state, new_blocker)
                self._stored = state.to_json()
            except Exception as exc:
                logger.debug("GoalManager: goal write failed: %s", exc)
            return state
        expected = self._stored
        try:
            if self._judged is None and expected is None:
                landed = self.session_id if _replace_row(db, _meta_key(self.session_id), None, state.to_json()) else None
            else:
                matches = (rotation.matches_snapshot(GoalState.from_json, self._judged) if self._judged is not None
                           else lambda raw: raw == expected)
                landed = rotation.claimed_write(db, self.session_id, _meta_key, matches,
                    lambda sid, raw: _write_goal(db, _meta_key(sid), state, new_blocker, expected=raw))
        except Exception as exc:
            if not self._evaluating:
                raise
            logger.debug("GoalManager: goal write failed: %s", exc)
            return state
        if landed is not None:
            self.session_id, self._stored = landed, state.to_json()
            if self._judged is not None:
                self._judged, self.superseded = _identity(state), False  # a barrier may clear before the verdict is saved
            return state
        if self._judged is not None:
            self.superseded = True
            return state
        logger.info("GoalManager: goal for %s changed since load; dropped the stale write", self.session_id)
        self.refresh()
        raise _StaleGoalWrite(expected)  # abort: nothing more of this evaluation may touch the new row

    def _require_goal(self, expected_title: str | None = None, expected_created_at: float | None = None) -> GoalState:''')
h13 = o(13)[:o(13).index("    def resume(")]
put(13, h13.replace("db.compare_and_set_meta(_meta_key(self.session_id), raw, new)",
                    "_replace_row(db, _meta_key(self.session_id), raw, new)") + t(13))
put(14, "        self._state.announced_park = None\n" + t(14))
put(15, t(15).replace(
    'f"⏳ Goal parked (judge) — waiting on {seconds}s: {reason}")',
    '\n                         self._announce_park(self._state, f"⏳ Goal parked (judge) — waiting on {seconds}s: {reason}"))'
    ).replace('"wait", reason, \n', '"wait", reason,\n')
    .replace("def _subagents_decision(self, live: int)", "def _subagents_decision(self, state: GoalState, live: int)")
    .replace('''                         f"⏳ Goal holding — {reason}; it resumes when their results arrive.")''',
             '''                         self._announce_park(state, f"⏳ Goal holding — {reason}; it resumes when their results arrive.",
                                             key="subagents"))'''))
wrapper = '''    def evaluate_after_turn(self, last_response: str, *, baseline: Any = _UNPINNED, **kwargs: Any) -> dict[str, Any]:
        """See ``_evaluate_after_turn``. A save that lost to a newer stored state (the user paused,
        cleared or replaced the goal while the judge ran) never continues on the stale copy; a nonterminal
        edit of the same goal (/goal add during the judge) is judged again on the edited row.
        ``baseline``: the stored row when the turn ended; a different row now is a goal the turn never saw.
        Inside ``unless_replaced`` a lost goal also sets ``superseded``, and a reworded objective is left to
        ``continue_after_edit``."""
        self.superseded = False
        db = _get_session_db()
        if db is not None:  # CAS baseline = the row as of evaluation start, not construction
            sid = self.session_id
            try:
                sid = rotation.live_session(db, sid, _meta_key)  # a compression may have moved the row
                now = _load_goal_raw(sid, strict=True)
            except Exception as exc:  # keep the loaded state; the CAS still guards the write
                logger.warning("GoalManager: goal refresh for %s failed, keeping loaded state: %s", self.session_id, exc)
                now = (self._state, self._stored)
            if now[1] != self._stored:  # another manager wrote the row since our last load/save
                if self._judged is not None and not same_active_goal(self._state, now[0]):
                    self.superseded = True
                    return self._stale_decision(now[0], "goal changed since the turn ended")
                self._state, self._stored = now
                if self._judged is not None:
                    self._judged = _identity(self._state)
            self.session_id = sid
        # A nonterminal edit to the same active goal (/subgoal during the send) is judged on the edited
        # row; only a pause, clear, done or replacement skips (nothing else re-arms the loop then).
        if baseline is not _UNPINNED and baseline != self._stored and not same_active_goal(_row_state(baseline), self._state):
            logger.info("GoalManager: goal for %s changed since the turn ended; skipped the evaluation", self.session_id)
            return self._stale_decision(self._state, "goal changed since the turn ended")
        for attempt in range(_STALE_RETRIES + 1):
            decision = None
            self._evaluating = True
            try:
                decision = self._evaluate_after_turn(last_response, **kwargs)
                evaluated = _row_state(self._stored)
            except _StaleGoalWrite as lost:
                evaluated = _row_state(lost.args[0])  # the row the failed CAS expected; _save reloaded the newer one
            finally:
                self._evaluating = False
            if decision is not None:
                if self._judged is None or not self.superseded:
                    return decision
                current, raw = _load_goal_raw(rotation.live_session(db, self.session_id, _meta_key))
                if (attempt == _STALE_RETRIES or not same_active_goal(evaluated, current)
                        or evaluated.goal != current.goal):  # a reworded objective: continue_after_edit
                    return decision
                self._state, self._stored, self._judged, self.superseded = current, raw, _identity(current), False
            # Retry only a nonterminal edit; a row another evaluation advanced keeps the old abort.
            elif not same_active_goal(evaluated, self._state):
                break
            logger.info("GoalManager: goal for %s was edited while the judge ran; re-evaluating", self.session_id)
        return self._stale_decision(self._state, "goal changed while the judge ran")

    @staticmethod
    def _stale_decision(state: Optional[GoalState], reason: str) -> dict[str, Any]:
        return {**_decision(state.status if state else None, False, None, "stale", reason, ""), "held": "stale"}

'''
blockers = t(16)[:t(16).index("    def evaluate_after_turn(")]
put(16, blockers.replace("self._subagents_decision(live)", "self._subagents_decision(state, live)")
    + wrapper + "    def _evaluate_after_turn(")
put(17, '''        active_delegations: int = 0, count_reply_misses: bool = True,
        user_message: str = "", verify_at: float = 0.0,
''' + o(17).replace("active_delegations: int = 0, real_event", "real_event"))
put(18, o(18).rstrip('"') + "\n\n" + t(18).split("\n\n", 1)[1])
put(19, '''            state.goal, last_response, subgoals=state.subgoals or None, progress_state=state,
            contract=state.contract if state.has_contract() else None, cancel_check=judge_cancelled,''')
put(20, None)

subs = [
    # The judge's system prompt: progress rules, the kanban hand-off note and the fallback chain compose.
    ('''    system_prompt = JUDGE_SYSTEM_PROMPT
    if completion_handoff:''', '''    system_prompt = JUDGE_SYSTEM_PROMPT
    if progress_state is not None:
        system_prompt = _JUDGE_POLICY + PROGRESS_RULES
        prompt += progress_prompt(progress_state)
    if completion_handoff:'''),
    ('''    if not (isinstance(data.get("verdict"), str) and data["verdict"].strip().lower() in {"done", "blocked", "continue", "wait"}):
''', '''    known = {"done", "blocked", "needs_user", "needs_external", "continue", "wait"}
    if not (isinstance(data.get("verdict"), str)
            and data["verdict"].strip().lower().replace("-", "_").replace(" ", "_") in known):
'''),
    ('    if verdict not in {"done", "blocked", "needs_user", "needs_external", "continue", "wait"}:\n        verdict = "continue"\n', ''),
    ("        from tools.process_registry import process_registry\n        process_registry.require_completion",
     "        from terminal_backends.process_registry import process_registry\n        process_registry.require_completion"),
    # list_prefix records
    ('''        rows = db.list_meta_prefix("goal:")
    except Exception as exc:
        logger.debug("GoalManager: list_meta_prefix failed: %s", exc)
        return []
    out = []
    for key, raw in rows:
        try:
            if raw and json.loads(raw).get("status") == "active":
                out.append(key[len("goal:"):])''', '''        rows = db.state_meta.list_prefix("goal:")
    except Exception as exc:
        logger.debug("GoalManager: list_prefix failed: %s", exc)
        return []
    out = []
    for entry in rows:
        try:
            if entry.value and json.loads(entry.value).get("status") == "active":
                out.append(entry.key[len("goal:"):])'''),
    ('''def _write_goal(db, key: str,''', '''def _replace_row(db: Any, key: str, expected: Optional[str], value: str) -> bool:
    """Write *key* only while it still holds *expected* (None = no row yet); True if written."""
    if expected is not None:
        return db.state_meta.replace(key, expected, value)

    def create(txn) -> bool:
        if txn.get(key) is not None:
            return False
        txn.set(key, value)
        return True

    return db.state_meta.transact(create)


def _write_goal(db, key: str,'''),
    ('''    execute_write = getattr(db, "_execute_write", None)
    if execute_write is None:
        return False
    key = _meta_key(session_id)

    def _txn(conn) -> bool:
        row = conn.execute("SELECT value FROM state_meta WHERE key = ?", (key,)).fetchone()
        if not row or not after.get("_row"):
            return False
        state = GoalState.from_json(row[0])
''', '''    if db is None:
        return False
    key = _meta_key(session_id)

    def _refund(txn) -> bool:
        raw = txn.get(key)
        if not raw or not after.get("_row"):
            return False
        state = GoalState.from_json(raw)
'''),
    ('''            conn.execute("UPDATE state_meta SET value = ? WHERE key = ?", (state.to_json(), key))
        return bool(changed)

    try:
        return bool(execute_write(_txn))''', '''            txn.set(key, state.to_json())
        return bool(changed)

    try:
        return bool(db.state_meta.transact(_refund))'''),
    ('''        raw = db.get_meta_committed(key)
        new = _retired_goal_json(raw, status, reason)
        return new is not None and bool(db.compare_and_set_meta(key, raw, new))''',
     '''        raw = db.state_meta.get_committed(key)
        new = _retired_goal_json(raw, status, reason)
        return new is not None and _replace_row(db, key, raw, new)'''),
    ('''def _orphan_gc_session_activity_sql() -> str:
    """Session-store recency for a ``sessions s`` row: the fleet's canonical freshest-of (the
    ``last_activity_at`` heartbeat that ``touch_session_activity`` stamps during API/tool/compaction
    work before any message lands, the newest message, else ``started_at``) and ``effective_last_active``.
    The scan and the in-transaction recheck both use this one expression."""
    from hermes_state_common import _sql_session_last_active

    return f"MAX(COALESCE(s.effective_last_active, 0), COALESCE({_sql_session_last_active('s')}, 0))"


''', ''),
    ('''        for key, raw in db.list_meta_prefix(prefix):
            sid = key[len(prefix):]
            last = _active_row_clock(prefix, raw)''', '''        for entry in db.state_meta.list_prefix(prefix):
            sid, raw = entry.key[len(prefix):], entry.value
            last = _active_row_clock(prefix, raw)'''),
    ('''    ids = sorted(activity)
    recency = _orphan_gc_session_activity_sql()
    for i in range(0, len(ids), _ORPHAN_GC_SCAN_CHUNK):
        chunk = ids[i:i + _ORPHAN_GC_SCAN_CHUNK]
        rows = db._read_all(
            f"SELECT s.id, {recency} FROM sessions s WHERE s.id IN ({','.join('?' * len(chunk))})",
            tuple(chunk),
        )
        for sid, last in rows:
            activity[sid] = max(activity[sid], float(last or 0.0))
''', '''    for sid, last in db.state_meta.sessions_last_active(sorted(activity)).items():
        activity[sid] = max(activity[sid], last)
'''),
    ("_ORPHAN_GC_SCAN_CHUNK = 500  # bound on one sessions IN (...) read\n", ""),
    ('''    key = f"{prefix}{sid}"
    recency = _orphan_gc_session_activity_sql()

    def _txn(conn) -> Optional[tuple[str, str]]:
        def _raw(k):
            row = conn.execute("SELECT value FROM state_meta WHERE key = ?", (k,)).fetchone()
            return row[0] if row else None

        raw = _raw(key)
''', '''    key = f"{prefix}{sid}"

    def _recheck(txn) -> Optional[tuple[str, str]]:
        raw = txn.get(key)
'''),
    ('sibling = _raw(f"{p}{sid}")', 'sibling = txn.get(f"{p}{sid}")'),
    ('''        srow = conn.execute(f"SELECT {recency} FROM sessions s WHERE s.id = ?", (sid,)).fetchone()
        if srow is not None and float(srow[0] or 0.0) > cutoff:
''', '''        if (txn.session_last_active(sid) or 0.0) > cutoff:
'''),
    ('''        conn.execute("UPDATE state_meta SET value = ? WHERE key = ?", (new, key))
        return raw, new

    return db._execute_write(_txn)''', '''        txn.set(key, new)
        return raw, new

    return db.state_meta.transact(_recheck)'''),
    ('db.compare_and_set_meta(f"{prefix}{sid}", written[1], written[0])',
     '_replace_row(db, f"{prefix}{sid}", written[1], written[0])'),
    ("won = db.compare_and_set_meta(_meta_key(self.session_id), self._stored, raw)",
     "won = _replace_row(db, _meta_key(self.session_id), self._stored, raw)"),
    # identity across an objective edit (upstream /goal edit keeps the round)
    ('''    A nonterminal edit (/subgoal, gate, contract, check-in interval) keeps this true; pause, clear, done,
    resume, a replacement or another evaluation's write makes it false."""''',
     '''    A nonterminal edit (/subgoal, gate, contract, check-in interval, a reworded objective: ``edit`` keeps the
    round key) keeps this true; pause, clear, done, resume, a replacement or another evaluation's write makes
    it false."""'''),
    ("        and a.goal == b.goal and a.created_at == b.created_at",
     "        and (a.goal == b.goal or goal_round_key(a) == goal_round_key(b)) and a.created_at == b.created_at"),
    ('''        self._state = load_goal(self.session_id)

    # --- introspection''', '''        self._state, self._stored = _load_goal_raw(self.session_id)

    # --- introspection'''),
    ('''        previous, current = self._judged, load_goal(self.session_id)
''', '''        previous, (current, stored) = self._judged, _load_goal_raw(self.session_id)
'''),
    ('''        self._judged, self.superseded = _identity(current), False
        current.turns_used''', '''        self._judged, self._stored, self.superseded = _identity(current), stored, False
        current.turns_used'''),
    ('''    def _announce_park(self, state: GoalState, message: str) -> str:
        """``message`` the first time this park is seen, else "": one chat line per park."""
        key = self._park_key(state)
''', '''    def _announce_park(self, state: GoalState, message: str, *, key: str = "") -> str:
        """``message`` the first time this park is seen, else "": one chat line per park."""
        key = key or self._park_key(state)
'''),
    ('''            return self._subagents_decision(live)

        prior_turns_used''', '''            return self._subagents_decision(state, live)

        prior_turns_used'''),
    ('''            if _get_session_db() is None:
                return False
            current, raw = _load_goal_raw(self.session_id, strict=True)''',
     '''            db = _get_session_db()
            if db is None:
                return False
            current, raw = _load_goal_raw(rotation.live_session(db, self.session_id, _meta_key), strict=True)'''),
    ('''    "GOAL_ALREADY_SEEN_KICK",
    "JUDGE_USER''', '''    "DEFAULT_CHECKIN_MINUTES",
    "DEFAULT_MAX_IDLE_CHECKINS",
    "DEFAULT_MAX_INCOMPLETE_TURNS",
    "DEFAULT_NO_PROGRESS_TURNS",
    "DEFAULT_ORPHAN_GC_DAYS",
    "GOAL_ALREADY_SEEN_KICK",
    "GOAL_CHECKIN_PREFIX",
    "JUDGE_USER'''),
    ('''    "goal_kick_prompt",
    "judge_goal",
''', '''    "goal_judge_available",
    "goal_kick_prompt",
    "is_goal_synthetic_text",
    "judge_goal",
    "kanban_handoff_rejection",
'''),
    ('''    "last_user_message_from_db",
    "load_goal",
''', '''    "last_user_message_from_db",
    "list_active_goal_session_ids",
    "load_goal",
'''),
    ('''    "parse_contract",
    "run_gate",
    "save_goal",
]''', '''    "parse_contract",
    "reap_orphaned_goals_and_loops",
    "retire_goal",
    "run_gate",
    "same_active_goal",
    "save_goal",
    "undo_idle_wake",
]'''),
]
f.finish(subs)
