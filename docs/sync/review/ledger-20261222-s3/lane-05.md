# Lane 05 (gw-slash), card t_c433a423

14 files / 44 hunks resolved, 15 extra edits in tests no lane owns, 1 new upstream test dropped. Staged-merge fingerprint
cfc9b604f4d8 matched the brief. The commit is not buildable alone: these files import modules that arrive with the merge.

## Resolved files

| File | Choice and why | Residual risk |
|---|---|---|
| gateway/slash_commands.py | Upstream's mixin split. Fork copies of /status, /reasoning, _resolve_context_figures and _cleanup_old_agent_for_reset removed here; their fork deltas moved into the status, model and session mixins. The fork's /undo, /reset, /compress inner, /usage and locked /model stay here and shadow the mixin copies, as on the fork, with upstream's changes to undo and reset folded in. /stop is the fork's (R3-5). /merge and /branch use self.persistence. /usage names the fallback model (upstream #133993) | Highest of the lane: a later upstream edit to a shadowed mixin method has no effect. /undo and /redo not proven (FOLLOWUP) |
| gateway/slash_commands_session.py | Upstream's flow. Fork put back: branch notice row, `_branch_point_len` = rows copied, `display_kind` copied, inherited model and reasoning pins with `--fresh`, thread intro and context pin, agent for /compress built off the event loop | `_branch_point_len` counts rows after without_projected_orphans, not len(history) |
| gateway/slash_commands_model.py | Upstream's file. Fork put back: per-chat switch locks and ordered config save, reply before save, slot pins, stale-code guard switch, capability gate in place of `_fast_route_supports` | Big fork surface; see Tests |
| gateway/slash_commands_status.py | Upstream's file. Fork put back: -1 compaction sentinel never shown, post-compaction estimate marked "~", display-only pin when its credentials do not resolve, multi-subscription usage block | none known |
| gateway/slash_commands_goals.py | Upstream's file. Fork put back: GoalManager and LoopManager built and dispatched in the executor, per-session goal lock with reload under it | none known |
| gateway/slash_access.py | Upstream's file plus the fork's `admin_key`, so a refusal names the right config key | none known |
| hermes_cli/commands.py | Union. Fork commands and the /s, /st, /m, /r, /q aliases kept; /resume-handoff is gateway_only | Generated registries need a rebuild (FOLLOWUP) |
| hermes_cli/commands_platforms.py | Upstream's file. Fork put back: lexical skill-root match (no per-skill realpath on the loop), fork commands demoted under the Telegram cap, gateway_args_hint | none known |
| tests/gateway/test_fast_command.py | Union. The malformed-identity test now plants its row in the routing table: sessions.json is only a mirror | none known |
| tests/gateway/test_branch_thread_command.py | Union | none known |
| tests/gateway/test_channel_overrides.py | Union; the wildcard test writes each profile's own config.yaml, which upstream now reads | none known |
| tests/gateway/test_usage_command.py | Union; account fetches patched at slash_commands_status | Mocks get_last_turn_usage (FOLLOWUP) |
| tests/hermes_cli/test_branch_command.py | Upstream's gateway-owned fixtures; the fork's persistent-opt-in test ported to them | See NO-GUARD |
| tests/hermes_cli/test_commands.py | Union; /sessions is folded into /resume upstream | none known |

## Extra edits (tests in no lane; a new upstream file is included whole)

| File | Change |
|---|---|
| tests/gateway/test_stop_keeps_background_processes.py | NEW. Guard for R3-5 |
| tests/gateway/test_stop_durable_recovery.py | R3-5: the idle and fallback stops end no background unit and no process |
| tests/gateway/test_stop_revokes_slash_confirmation.py | The reply starts with upstream's text; the fork adds the queue-hold note |
| tests/gateway/test_stop_generation_races.py, test_telegram_topic_handoff_reset.py, test_local_goal_gate_owner_admin.py, test_reset_paused_queue_discard_command.py | Test doubles follow the merged signatures and import homes |
| tests/gateway/test_slash_access_dispatch.py | Expected hint honours gateway_args_hint |
| tests/gateway/test_channel_override_displays.py | Captures the switch at hermes_cli.model_switch.switch_model |
| tests/gateway/test_queue_idle_parity.py | resolve_command reads "_" as "-", so the /set_home exception is gone |
| tests/hermes_cli/test_reasoning_persistent_gate.py | Expects the fork's refusal when no route is resolved |
| tests/gateway/test_branch_fork_notice_and_overrides.py, test_branch_thread_context_pin.py, test_discord_branch_thread_merge.py, test_compress_command.py | Moved from the deleted store to the storage interface; /compress asserts the guarded token reset against the live session id |

Deleted: tests/gateway/test_stop_kills_chat_processes.py (new upstream test of dccbdaf9263's wider stop, not taken by R3-5).
gateway/fork_ext/restart_followups.py: this lane's one-line edit was dropped, lane 04's edit covers it.

## Checks on the committed files

- Conflict markers, all four tokens: 0 in every file. Python: every file parses. No data files in this lane.
- Duplicate function or test name inside a file: none in the 14 files.
- Function names against both sides: every name gone is accounted for.
  - Moved into a mixin: _cleanup_old_agent_for_reset, _resolve_context_figures, _handle_status_command, _handle_reasoning_command.
  - Replaced: _fast_route_supports (fork capability gate). The model mixin's _handle_model_command_locked lives in slash_commands.py.
  - Removed upstream, fork copy unchanged from base: /commands, /sessions, the gateway /heartbeat and /subgoal handlers,
    _branch_row, _strip_resume_name, _list_titled_sessions, _configured_provider, and the tests listed under them.

## Tests

Run on msa2-1 in the staged merge with the other lanes' branches of about 03:20 PST laid over it. Lane 34's session.py does not
load a routing index yet, so runs marked (S) used scaffold stand-ins for its missing names; none of that is committed. These
runs prove lane 05's code in that tree, not in the assembled one. Not listed means not run on the final files.

| Test file | Passed / failed | Class of the reds |
|---|---|---|
| test_usage_command | 32 / 0 | |
| test_commands (hermes_cli) | 53 / 0 | |
| test_branch_command (hermes_cli) | 12 / 0 (S) | |
| test_branch_thread_command | 4 / 0 (S) | |
| test_fast_command | 50 / 0 (S) | |
| test_channel_overrides | 8 / 0 (S) | |
| test_channel_override_displays | 7 / 0 | |
| test_compress_command | 43 / 0 (S) | |
| test_branch_fork_notice_and_overrides | 14 / 0 (S) | |
| test_discord_branch_thread_merge | 26 / 0 (S) | |
| test_branch_thread_context_pin | 23 / 0 (S) | |
| test_stop_keeps_background_processes | 2 / 0 | with upstream's /stop body put back: 0 / 2 |
| test_stop_revokes_slash_confirmation | 10 / 0 (S) | hangs without the scaffold: lane 34, first FOLLOWUP |
| test_stop_durable_recovery | 8 / 3 (S) | stale against the fork's queue hold, FOLLOWUP |
| test_undo_rewind_session | 1 / 3 (S) | lane 34, `_db_for_session_id` |
| test_switch_announce | 10 / 0 | |
| test_status_command | 14 / 0 (S) | |
| test_slash_access_dispatch | 30 / 0 (S) | |
| test_queue_idle_parity | 140 / 0 (S) | |
| test_loop_command | 10 / 0 (S) | |
| test_goal_loop_state_never_on_loop | 3 / 0 (S) | |
| test_goal_dispatch (hermes_cli) | 61 / 0 (S) | |
| test_reasoning_persistent_gate (hermes_cli) | 14 / 0 (S) | |
| test_reset_paused_queue_discard_command, test_stop_generation_races, test_local_goal_gate_owner_admin | 2 / 0 each (S) | |
| test_telegram_topic_handoff_reset | 1 / 0 (S) | |

An earlier sweep of 202 files naming these modules (02:20 PST, older lane branches) gave 1848 passed, 478 failed, 78 errors.
Most stopped on names other lanes had not delivered; they were not classed one by one. The repair wave should rerun them.

## Registry features

| Row | Feature | State |
|---|---|---|
| 17 | /undo and /redo | Registered; handler carried. NOT PROVEN: rewind_session is broken in lane 34's wip |
| 18 | /branch and the Discord thread | test_branch_fork_notice_and_overrides, test_branch_thread_context_pin, test_discord_branch_thread_merge |
| 19 | /merge | test_discord_branch_thread_merge::TestMergeCommand |
| 20 | /fast | test_fast_command |
| 26 | Switch announced once | test_switch_announce |
| 50 | /s /st /m /r /q aliases | test_commands |
| 57 | Goal and loop managers off the event loop | test_goal_loop_state_never_on_loop |

R3-5: /stop ends the running turn and leaves background units and processes running. Guard: test_stop_keeps_background_processes.

## FOLLOWUP

- gateway/session.py mark_user_stopped (lane 34): BLOCKER in its wip. It calls `_save_entry(..., lock_held=True)` while it holds `self._lock`; `_save_entries` in gateway/session_persistence.py takes the same non-reentrant lock, so /stop hangs for ever (stack: mark_user_stopped -> _save_entry -> _save_entries -> io_guard.acquire). The fork deferred that write to the lock release through `_StoreLock`. Carry `_StoreLock`, or move the save after the `with self._lock` block, still before the method returns. Guard: tests/gateway/test_stop_revokes_slash_confirmation.py (hangs today, 10/0 with the save outside the lock).
- gateway/session.py and gateway/session_persistence.py (lane 34): define `_seed_chat_model_pins(entries)`, `_redirect_legacy_alias_routes(entries)` (returns a pair, second item the retired keys), `_find_session_key_conflict(entries=...)`, `_next_routing_generation_locked` and `class _StoreLock`; all are called and none is defined in its wip. Without them every load of a non-empty routing index raises AttributeError.
- gateway/session.py rewind_session (lane 34): calls `self._db_for_session_id`, which is gone, so /undo and /redo (registry row 17) answer with an error. Guard: tests/gateway/test_undo_rewind_session.py (1 passed, 3 failed on this today).
- hermes_undo.py (in no lane): still built on SessionDB; `_undo_tail_suffix` in gateway/slash_commands.py imports private helpers from it. Check it together with rewind_session.
- persistence usage store (lane 44): /usage reads the last-turn card through `store.aio.usage.get_last_turn_usage(session_id)`. Lane 44's final has that method only on hermes_state.SessionDB. Add it to the storage interface's usage store; until then /usage silently omits the persisted card. test_usage_command.py mocks the method, so it does not catch this.
- persistence/sqlite/_backend.py: lanes 06 and 08 both edit it. Keep "delegation_mirror" in the attribute list (both have it), or no store opens.
- tests/gateway/test_stop_durable_recovery.py, the 3 cases of test_wedged_marker_writer_unblocks_stop_and_finalizer_and_reconciles: expected red. They wait for `adapter.get_pending_message` during a stop, and gateway/run_agent_cache.py `_interrupt_and_clear_session` (lane 32) skips that call for stop_command reasons because the fork holds queued messages. Rewrite the hook onto the hold path, or drop the three cases.
- gateway/run_agent_cache.py `_schedule_chat_process_stop` and gateway/stop_processes.py: no caller in lane 05 (R3-5). Check for other callers after assembly, then drop both. test_stop_durable_recovery.py imports gateway.stop_processes to prove it is not called; drop those lines too.
- Regenerate after assembly: the desktop slash registry, the slash exec verdicts and the gateway command parity page (their tests compare against hermes_cli/commands.py).

Asked of lane 32 earlier and now present in its final: target_model on _resolve_runtime_agent_kwargs, provider_routing_agent_kwargs,
_inherit_branch_context_pin and the gateway/run.py fork names this lane calls.

## NO-GUARD

- Fork CLI tests test_branch_creates_new_session and test_branch_sets_resumed_flag are gone with upstream's gateway-owned /branch.
  A new session is covered by test_branch_copies_history; the `_resumed` flag has no test left.
- /usage last-turn card on a real store (mocked only).

## OPERATOR-DECISION

None.
