# Lane 43 (tui), card t_d1bd923c

Base O 3307790714c3, theirs T 8868ca718caa. Staged merge reproduced on two hosts, fingerprint cfc9b604f4d8... both times.
All 32 lane files are resolved. This commit is not buildable alone: it needs the other lanes.

How the tests ran: on a LOCAL overlay (staged merge, scaffold, then every pushed lane or wip branch, then this lane).
Two local stubs stood in for lane 34 in `gateway/session.py` and are not committed: `_seed_chat_model_pins(entries)` as
a no-op, and the `entries=` keyword on `_find_session_key_conflict`.

## Defects that merged clean and are fixed here

| # | Defect | Fix | Test that fails without it (mutation run) |
|---|---|---|---|
| 1 | `agent/replay_cleanup.py` lost `import re`; every high-risk confirmation check raised NameError | import restored | test_resume_confirmation_expiry.py: 38 of 40 fail |
| 2 | Room worker crashed at start: the fork's WAL anchor read `self.db_path`, which upstream removed | `_open_wal_anchor` finds the file from the store's scope and placement | none for the anchor itself, see NO-GUARD |
| 3 | A room worker stopped just after start missed the stop signal; `stop(timeout=5)` returned False. The fork opens the anchor between the stop check and `_wake.clear()` | anchor opened after the clear | test_change_watcher_groups.py: 1 fails |
| 4 | Cold resume put a timestamp on an old confirmation, so canonicalization rewrote the LIVE row and a later edit archived one extra row | `resume.model_history`, used by every model-history loader | test_resume_confirmation_expiry.py: 26 fail |
| 5 | A new /branch of an old chat was stamped with the parent's times: it sorted under newer chats and the idle archive could pick it | `timestamp` left out of the copied fields and stripped from the copied rows | test_branch_copied_confirmation_expiry.py: 3 fail |
| 6 | After a half-turn undo, the changed-files hint could miss edits the undone reply made before its row was written | `_undo_hint_after` gives no stamp when the undone span starts at a reply, so the span starts at the prompt | test_undo_rollback_hint_profile.py: 1 fails |

## Files

Product. "Upstream + fork" means upstream's structure with the fork's changes put back into it.

- `acp_adapter/server.py`: DELETED (upstream 0c43b135941). See R3-4 below.
- `acp_adapter/session.py`: upstream's file. The fork's `include_timestamp` in `SessionManager._restore` went with the class.
- `acp_adapter/tools.py`: upstream + fork `mixture_of_agents` entry.
- `tui_gateway/agent_factory.py`: upstream + fork `source` (sanitized client label) and service-tier request overrides.
- `tui_gateway/change_watcher.py`: upstream + fork `jobs.runtime.json` signal for `cron.changed`.
- `tui_gateway/compute_host.py`: upstream + fork `turn_system_context`, locked `_run_thread` read, `source`.
- `tui_gateway/contracts/canonical.py`: upstream + fork `restore` operation and `half_turn` rewind text.
- `tui_gateway/contracts/prompt_voice.py`: upstream + fork `system_context`, `room`.
- `tui_gateway/contracts/sessions.py`: upstream + fork `cache_scope`, `pinned`, `rewound_ids`, `prefill_text`, `session.redo`.
- `tui_gateway/methods_complete.py`: upstream + fork `apply_picker_prefs`.
- `tui_gateway/methods_prompt.py`: upstream + fork `system_context`, redo-stack clear on a user turn, `model_history`.
- `tui_gateway/methods_session.py`: upstream + fork `cache_scope`, capability flags, `pinned`, desktop auto-resume hook, sanitized source, DB undo/redo.
- `tui_gateway/methods_session_branch.py`: upstream + defect 5.
- `tui_gateway/methods_slash.py`: upstream + fork `/reasoning` live mirror, `/m <effort>` rewrite, alias resolution.
- `tui_gateway/methods_tools.py`: upstream + fork `/redo`, live slash output on `command.dispatch`, web-chat child env.
- `tui_gateway/model_switch.py`: upstream + fork slot canonicalisation of a user's pick.
- `tui_gateway/prompt_turn.py`: upstream + fork `_replay_row_timestamps`, now read from `_fork_after_row_id`.
- `tui_gateway/server.py`: the 15 fork overrides re-merged against upstream's new sibling bodies; undo/redo run `hermes_undo` through `_run_undo_core`; defects 4 and 6.
- `tui_gateway/session_auto_continue.py`: upstream's batch drain + fork: a different `system_context` ends the batch; route-note relabel.
- `tui_gateway/session_lifecycle.py`: upstream + fork `_run_thread_lock` (start and publish in one section).
- `tui_gateway/session_notifications.py`: upstream + fork orphan attempt count, done/archived ends a subscription, refused kanban batch kept, timed-out renderer.
- `tui_gateway/session_workdir.py`: upstream + fork route-note relabel and card masking. The old `_branch_copied_rows` marker is replaced by upstream's `_fork_after_row_id`.

Residual risk: `server.py` overrides win over the siblings, so a later upstream fix in a sibling still needs the canary
(row 77). `_run_undo_core` opens a second `hermes_state.SessionDB` handle and swaps `hermes_undo._session_db` under a lock.

Tests in the lane table:

- `tests/acp_adapter/test_server.py`: DELETED with its subject. Its one fork-changed case, `test_compact_compresses_context`, tested the removed in-process slash commands.
- `tests/acp_adapter/test_session.py`, `test_failed_turn_closure.py`: upstream's files. Two fork-changed cases had only the removed classes as subject: `test_save_session_preserves_existing_messages_on_encode_failure`, `test_acp_refusal_closes_the_turn_and_is_not_replayed_into_the_next_prompt`.
- `tests/acp_adapter/test_acp_mcp_discovery.py`: upstream + the fork's early-discovery case.
- `tests/tui_gateway/conftest.py`: union; a duplicated import block removed.
- `tests/tui_gateway/test_hosted_room_driver_runtime.py`: upstream + fork WAL case, on the store handle.
- `tests/tui_gateway/test_inline_rpc_gil_starvation.py`: fork's ordering witness, upstream's `session.save` case kept.
- `tests/tui_gateway/test_protocol.py`: upstream + fork cases. One fork change was a renamed lambda argument; upstream's spelling is kept.
- `tests/tui_gateway/test_tui_gateway_server.py`: upstream's split + fork cases. Fork changes to cases that moved are in the five split files below. `test_init_session_fires_reset_hook` was removed upstream; the fork had only changed its test doubles.
- `tests/tui_gateway/test_ws_orphan_races.py`: upstream + `params` on the resume double.

Extra edits (no lane owns them, taken from the staged merge):

- `agent/replay_cleanup.py`: defect 1. Lane 50 pushed the same file; when I compared them, the bytes were identical.
- `tui_gateway/hosted_room_driver.py`: defects 2 and 3.
- `tui_gateway/resume.py`, `tui_gateway/session_registry.py`: defect 4.
- `tui_gateway/contracts/registry.py` (in the lane table): the missing declarer on `_declare(CANONICAL_NAMESPACES, ...)`.
- `tests/fork_canaries/test_fork_canary_tui_server_overrides.py`: 15 digests re-recorded after the sibling changes were ported.
- `tests/acp_adapter/test_title_thread_shutdown.py`: two cases dropped, their subject was `acp_adapter/server.py`.
- `tests/tui_gateway/test_tui_gateway_server_{config_and_slash,dispatch_and_redirect,history_guards,prompt_submit,runtime_fallback_and_tts}.py`: fork changes to moved cases.
- `test_resume_confirmation_expiry.py`, `test_branch_copied_confirmation_expiry.py`, `test_desktop_auto_resume.py`, `test_undo_redo.py`: ported from SessionDB to the storage interface. In the branch file two cases are renamed, because the marker is now one read: `test_marker_read_raising_on_a_{non_branch_session,branch}...`.
- Tests changed to match a ruling or a kept fork rule: `test_drain_queued_prompt_freeze_hold.py` (batch drain), `test_kanban_stray_delegate_subs.py` (a done card ends its subscription, t_6d6e9467), `test_confab_notice_status_kind.py` (re-tag moved to `_agent_status_update`), `test_compression_config_hot_reload.py` (R6: native compaction off when unset), `test_session_control.py` (fork goal `revision`), `test_undo_rollback_hint_profile.py` (half-turn undo).

## moved_functions

- `HermesACPAgent._run_agent_turn`: dropped with the class. Inline join of a background delegate_task (t_09a0e73f, t_02b39be4) existed because nothing under acp_adapter drained the completion queue; the title coroutine fix (t_af257407) was in the same function. Turns of the gateway client run in the gateway process.
- `SessionManager._restore`: dropped with the class.
- `_persist_branch`: now in `tui_gateway/methods_session_seed.py`. The fork's copied-rows marker is upstream's `_fork_after_row_id`.

## R3-4: the ACP server

`acp_adapter/gateway_server.py` (`GatewayACPAgent`) replaces it. The base already ran it: `HermesACPAgent()` with no session
manager returned `GatewayACPAgent` from `__new__`, and `entry.py` passed none.
A coding session still starts: `tests/acp_adapter/test_gateway_new_cold.py` passed (22 s) on the overlay with the lane 34 stubs.
It launches `python -m acp_adapter.entry`, the module behind `hermes-acp`, over stdio against a real gateway and a fake
model, loads a session, gets a prompt answered, restarts the gateway and does it again. Repeat it on the assembled tree.

## Registry features

- Row 16 compute-host isolation: kept. test_iso_certify_seam, test_compute_host, test_compute_host_phase1 pass.
- Row 31 warm-client wire: kept. test_fork_canary_warm_wire_contract, contracts/test_fork_warm_client_params pass.
- Row 74 `/model <effort>`: kept. test_fork_canary_model_effort_typo, test_slash_reasoning_live_mirror pass.
- Row 77 server.py overrides: kept, digests re-recorded. test_fork_canary_tui_server_overrides passes.

## FOLLOWUP

- FOLLOWUP: gateway/session.py (lane 34) needs `SessionStore._seed_chat_model_pins(entries)`. gateway/session_persistence.py `_settle_loaded_routes` calls it; only `_seed_chat_model_pins_locked()` exists. Without it the gateway does not boot.
- FOLLOWUP: gateway/session.py (lane 34) `_find_session_key_conflict` needs an `entries=None` keyword that replaces `self._entries` when given; the same caller passes it.
- FOLLOWUP: tools/terminal_tool.py (lane 37) `_executor_safe_foreground_timeout` must import `_EXECUTOR_DEADLINE_MARGIN_S` from `terminal_backends.process_registry_wait` (lane 27 put it there), not from `terminal_backends.process_registry`. Until then the terminal call fails with ImportError.
- FOLLOWUP: tests/acp_adapter/test_acp_delegate_inline.py (lane 49) imports the deleted `acp_adapter.server`. Drop its first three cases; keep the fourth, `test_dispatch_shim_wake_target_honours_the_delegation_declaration`, and remove the import.
- FOLLOWUP: apps/shared/src/gateway-contract.generated.ts and gateway-contract.openrpc.json: run scripts/gen_gateway_contracts.py at assembly.

## NO-GUARD

- NO-GUARD: the WAL anchor (t_dd40e9f2). `test_idle_poll_does_not_recreate_the_wal_files` still passes when `_open_wal_anchor` returns None, likely because the new store keeps its own handle open. The anchor may no longer be needed; I kept it.
- NO-GUARD: I ran mutations only for the six defects above. The other carried fork changes are named per file, and I did not map each one to a test that fails without it.

## OPERATOR-DECISION

- OPERATOR-DECISION: a TUI/desktop backlog now drains as ONE turn (upstream `_ac_claim_batch`); the fork ran one turn per queued prompt. Taken from upstream because the slice 2 ruling gives local sessions upstream's behaviour. To go back, make `_ac_claim_batch` return one entry.
- OPERATOR-DECISION: `session.undo` keeps the fork's half-turn, so one undo removes the reply and leaves the prompt. Upstream removes the whole turn.

## Tests

| Test file | Result |
|---|---|
| test_tui_gateway_server.py | 352 passed |
| test_tui_gateway_server_history_guards.py | 36 passed |
| test_resume_confirmation_expiry + test_branch_copied_confirmation_expiry + test_desktop_auto_resume | 138 passed |
| test_change_watcher_groups + test_hosted_room_driver_runtime | 56 passed |
| test_undo_redo, test_undo_rollback_hint_profile | 4 and 1 passed |
| test_session_control, test_compression_config_hot_reload | 35 and 21 passed |
| test_confab_notice_status_kind, test_kanban_stray_delegate_subs, test_drain_queued_prompt_freeze_hold | 9, 3 and 2 passed |
| Registry tests + tests/tui_gateway/contracts | 171 passed, 1 failed (generated contracts, see FOLLOWUP) |
| acp_adapter: test_entry, test_gateway_entry_lifecycle, test_gateway_new_cold, test_failed_turn_closure, test_session, test_acp_mcp_discovery, test_title_thread_shutdown, test_gateway_event_mapping | 7, 2, 1, 5, 4, 1, 1, 13 passed |
| All other tests/tui_gateway/test_*.py, run once in six groups | 3,546 passed, 1 skipped, 15 failed; every failure is classed here |

The six-group run was before the last fixes and before the second lane 34 stub. Reds from it that are now fixed: test_session_control, test_undo_redo, test_undo_rollback_hint_profile.

Reds left:

- test_restored_delegation_transport `[detached-startup-False]`: red on the base too (run there, same assertion). The fork counts an attempt on this drop (#408).
- test_heartbeat_tui_tick (1), test_reap_respects_canonical_ledger (1): `_find_session_key_conflict(entries=)`, lane 34. Both files pass once that stub is in place.
- test_user_device_sidecar (1), test_sidecar_grant_renewal (1): the `terminal_tool` import above. Both files pass with that import corrected locally.
- test_slash_worker_real_cli_route (1): `/fast ultrafast` in the CLI does not ask the account endpoint. The handler is in hermes_cli/cli_commands_mixin.py (lane 10). Not diagnosed further.
- test_vault_preview_fill (1): the vault fill runs one more page expression than the test double expects; tools/browser_vault_tool.py is lane 01's. Not diagnosed further.
- test_voice_turn_spoken_note (2): prompt.submit hands the voice marker to the agent (seen with a print), but the note is not in the request's last user text. agent/turn_context.py is lane 28's. Not diagnosed further.
- test_display_watch (1), test_ws_concurrent_reads (1), test_ws_frozen_peer (1): failed in the group run, pass alone. Cause not known.

Not run: the rest of tests/acp_adapter. The full folder, run before the second lane 34 stub, passed the 414 s command limit without a result.

## Checks

- Conflict markers (all four tokens) in the files of this commit: 0. Every Python file compiles.
- Names against base, fork and upstream: every fork-only and upstream-only name is present, except the test names listed above. No duplicated function or test name inside a file.
- Fork-changed function bodies compared with upstream: the only product function that ends up equal to upstream is `session_workdir._workdir_row_model_config`, whose fork change was the old `_branch_copied_rows` marker.
