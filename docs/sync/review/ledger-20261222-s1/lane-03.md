# Lane 03 (state-tui) ledger, parity slice 1 (upstream v0.21.6)

Card t_41f60a44. Ours 05fb9c9f1457, theirs 818c13be1dc4, base 612d8e44a233. Conflict fingerprint matched
(`04ea59d0...e182`, 230 unmerged paths, git 2.53.0). This commit is not buildable alone.

## Main finding: tui_gateway/server.py shadows split-module helpers

After `register()`, the fork's `server.py` redefines 15 helpers that split siblings own (the "Fleet overrides" block).
Upstream changed five of them in the siblings. Git merged those siblings cleanly, and the fork copy in `server.py` would
have hidden every one of those changes with no conflict marker. One copy would also have failed at run time:
`_run_prompt_submit` called `_finish_turn`, which upstream split into two functions and removed. All five are ported:

| Override in server.py | Upstream change ported |
|---|---|
| `_run_prompt_submit` | `_finish_turn` -> `_release_turn_scopes` + `_post_turn_housekeeping` (new try/finally), `note_task_done` before `message.complete`, `_turn_user_input` cleared per turn |
| `_handle_busy_submit` | sets `_turn_user_input` |
| `_mirror_slash_side_effects` | busy text names a running /compress; catches `CompressionBusy` |
| `_compress_session_history` (body in `_compress_session_history_core`) | forwards `snapshot_is_current` to `compress_now` |
| `_history_to_messages` | `first_task_prompt.visible_text` on user rows |

The other ten have an identical upstream body at base and at v0.21.6: `_reset_session_agent`, `_fail_inflight_turn`,
`_compute_host_turn_frame`, `_on_compute_host_turn_done`, `_submit_prompt_to_compute_host`, `_on_tool_start`,
`_enqueue_prompt`, `_drain_queued_prompt`, `_sync_bot_capabilities`, `handle_request`.

## Files

- `gateway/shutdown_flush.py`: union of imports (`sqlite3`, `threading`), both used. `drain_transcript_spool` merged cleanly: fork lane fence first, then upstream sort key and quarantine. Risk: low.
- `hermes_constants_scratch.py`: fork out-of-process cwd probe kept; `victims` takes upstream's `(proc, cwd)` tuple type in the one place that survives. Risk: low.
- `tui_gateway/methods_slash.py`: union; fork comment on the retired `/prompt` viewer plus upstream `refine`. Risk: low.
- `tui_gateway/methods_tools.py`: union; `redo` (fork) and `initiate-setup` (upstream) in `_SLASH_BUILTINS`. Risk: low.
- `tui_gateway/methods_prompt.py`: union; upstream `voice_turn` and fork `turn_system_context`. Risk: low.
- `tests/tui_gateway/test_tui_gateway_server.py`: both asserts kept (agent closed, nothing pre-warmed). Upstream renamed `..._does_not_orphan_worker` to `..._does_not_orphan_resources`; the renamed test holds the fork asserts. Risk: low.
- `tui_gateway/contracts/prompt_voice.py`: union; `voice_turn`, `system_context`, `room`. Risk: low.
- `tests/tui_gateway/test_inline_rpc_gil_starvation.py`: upstream's `session.save` case written with the fork's `monkeypatch.setitem`; the fork had dropped the stopwatch `t0`, so it stays dropped. Risk: low.
- `tui_gateway/session_lifecycle.py`: fork ruling kept (a stop does not end background delegations, t_8c4608e6) with upstream's `and not compressing` guard. Risk: low.
- `tests/hermes_cli/test_pty_session.py`: fork `wait_until` kept beside upstream's new tests. Risk: low.
- `tests/tui_gateway/test_gui_surface_toolsets.py`: union of the two new classes. Risk: low.
- `hermes_state.py`: union of imports; `_TOKEN_DELTA_ROUTE_FIELDS` has upstream `task` plus the fork flag fields, so deltas with different tasks never coalesce. Risk: low.
- `tui_gateway/contracts/sessions.py`: union; `idempotency_key` + `cache_scope`, `_lineage_root_id` + `pinned`. Risk: low.
- `hermes_state_messages.py`: upstream moved three helpers to `hermes_state_coverage.py`; removed here. `_archive_named_rows` takes `merged_away` and `display_prescan`; the fork duplicate-result check and recency recompute stay around the call. Risk: medium, both sides changed compaction.
- `tui_gateway/server.py`: declared cache scope is stamped before upstream's atomic attach; `_lazy_info_route` replaces the removed `_session_default_model`; `turn_system_context` stays on both lazy payloads; overrides ported as above. The fork `/compress` mutex stays as an inner floor and now raises upstream's `CompressionBusy`; `_ManualCompressionInProgress` is removed because every route already catches the upstream type. Risk: medium.
- `hermes_state_sessions.py`: `reopen_session` captures the recency root, then calls upstream's shared retire helper. `delete_sessions` runs the fork orphan/recency bookkeeping over upstream's expanded chain, so continuations are covered. Risk: medium.
- `hermes_state_usage.py`: signature has the fork `last_turn_*` / `*_unknown` arguments and upstream `task`; the no-op guard path stays and passes `task` through. Risk: low.
- `tui_gateway/methods_session.py`: upstream `create_overrides` (ValueError -> 4002) plus fork `cache_scope`; DB-backed undo kept with the compress-aware busy text; `_manual_compress_turn` adopted; branch helpers removed (moved). One edit outside a hunk: upstream's new idempotent `session.create` reply lacked the fork capability fields `turn_system_context` and `declared_cache_scope`, so a retried create would have lost them; added. Risk: medium.
- `tests/hermes_state/test_hermes_state.py`: stays deleted (fork split it). Two new upstream tests and the changed title-repair asserts are ported to `tests/test_hermes_state_search.py`. The old fork assert (the older duplicate title is nulled) pinned a contract upstream replaced. Risk: low.

Extra edits:

- `tui_gateway/methods_session_branch.py`: fork deltas of `_build_branch_agent` and `_branch_live` carried in (client `source`, sanitized, instead of `platform_override`).
- `hermes_state_coverage.py`: fork delta of `_resolve_carried_row_ids` carried in (a unique identity match when the dict has no timestamp).
- `tests/test_hermes_state_search.py`: ported tests, see above.
- `tests/test_hermes_state_messages.py`: listed for this lane, no change needed.

## Registry features

- Row 31 (warm-client wire): `cache_scope` at `tui_gateway/contracts/sessions.py:144`, `system_context` / `room` at `tui_gateway/contracts/prompt_voice.py:41,45`; read at `methods_session.py:425`, stamped at `server.py:1224`. Both models accepted the fields in the probe.
- Row 55 (WAL checkpoint off the lock): `hermes_state.py:1829` `_kick_wal_checkpoint` and `:1839` `_checkpoint_conn_locked`, called at `:1369`. Outside every hunk, unchanged.
- Row 68 (reply before post-turn hooks): the state side is `get_meta_committed` (`hermes_state.py:2110`) and `compare_and_set_meta` (`:2129`), unchanged. The gateway side is not in this lane.
- Row 74 (`/model <effort word>`): `rewrite_model_effort_command` is imported at `methods_slash.py:507`, `methods_tools.py:1194` and `server.py:4943` and called on the next line; `_mirror_reasoning` at `methods_slash.py:444`.

## Checks

- Markers: 0 in all 21 files (all four tokens).
- Python: all 21 files compile. No data files in this lane.
- Names against both sides: nothing missing except `_ManualCompressionInProgress` (above); no duplicate function, method or test name in any lane source file.
- Name resolution: every global that code in the shared `server.py` namespace loads is defined somewhere in it; same for the seven state/flush/scratch modules.
- Kept-name line counts: `merged_away` 3 and `display_prescan` 5 in `hermes_state_messages.py`; `create_overrides(` 1 in `methods_session.py`; `client_source` 2 in `methods_session_branch.py`. Each is definition plus uses, no second copy.

Tests:

- `tests/hermes_cli/test_pty_session.py`: run with `--noconftest` (conftest imports a file another lane holds). 33 passed, 1 failed: `test_hosts_pid_sees_the_lease_holding_grandchild_of_a_real_pty` hit a conflict marker in `hermes_cli/_subprocess_compat.py` (not this lane). Re-run after assembly.
- `test_tui_gateway_server.py`, `test_inline_rpc_gil_starvation.py`, `test_gui_surface_toolsets.py`, `test_hermes_state_search.py`: not run. Their imports reach files other lanes still hold in conflict. The ported title tests are therefore unproven.

Probes (scripts, not suites; isolated HOME). Other lanes' conflicted modules were served in memory from a throwaway
union, ours or upstream copy, so this shows the lane code runs, not that the assembled tree does:

- State: a `voice_chat` delta keeps the session model and books under its task; a chain delete returns 1, keeps the branch, and the recency audit is empty; reopen retires the marked row; compaction with and without row ids leaves summary + tail active; a merged `user;user` pair is named (`{25}` merged away).
- TUI (collaborators stubbed): a held `/compress` mutex answers 4009 or text on all three routes; Stop during compaction leaves `running` set; a branch gets the client source and an idempotent retry returns the same child; a full turn settles in upstream's order with the fork footer; both create replies carry the fork capabilities.
- Scratch reaper: a real process with its cwd in a doomed directory was reaped.

## Follow-ups

- FOLLOWUP: agent/message_metadata.py needs to keep the fork names `OVERSIZED_USER_PROMPT`, `UNANSWERED_VOICE_NOTE_KEY`, `WITHHELD_PROMPT`; `hermes_state_messages.py` imports them.
- FOLLOWUP: agent/agent_runtime_helpers.py needs upstream's `MERGED_DURABLE_ROWS` stamp in `repair_message_sequence`. In the probe, `_proved_coverage` missed the merged rows with the throwaway copy of that file and named them with upstream's copy.
- FOLLOWUP: agent/prompt_builder.py needs to stop importing `ORG_ACTIVE_MARKER`; the merged `agent/skill_utils.py` no longer defines it.
- FOLLOWUP: docs/sync/fork-features.json needs a row for the `server.py` overrides, with a check that fails when a sibling's upstream body changes. Later slices will hit the same trap.

## Operator decisions

None.
