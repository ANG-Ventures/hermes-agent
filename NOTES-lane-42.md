# Lane 42 (t_63dc61fa) WIP notes. Remove this file from the final branch.
Base 3307790714c3, theirs 8868ca718caa. Conflict fingerprint matched the brief.

## Done: all 21 lane files
Resolved (14): gateway/platforms/{base,event,helpers,webhook,api_server,api_server_openai_routes,api_server_runs,
api_server_turn_boundary}.py, gateway/outbound/send.py, plugins/platforms/{matrix,slack,whatsapp,line,ntfy}/adapter.py
Deleted (7, R3-4): hermes_cli/dingtalk_auth.py, qqbot, wecom (adapter, streaming), weixin, yuanbao adapters,
tests/gateway/test_weixin_plugin.py. Checked on the Studio: 30 config.yaml files (none has one of these platforms
`enabled`) and 9 gateway_state.json files (none lists one). The .env files were NOT read (guard).
Extra edit: gateway/platforms/base_delivery_ledger.py (no lane owns it): card-number masking and the wake
slash-text ledger rule moved there with upstream's code.
Tests edited: the 8 in this commit; also deleted test_weixin_state_write_off_loop.py and
test_yuanbao_cron_wrapper_strip.py (subjects left core).

## Calls to record in the ledger
- webhook: upstream's identity for signed deliveries (digest of the body) and uniform 404 on a bad signature are kept;
  the fork's outcome-based deliver_only (wait, 409, release on failure) is kept on top. Test updated to match.
- slack: over-budget slash reply keeps first and LAST parts (fork) inside upstream's new post budget.
- matrix: fork sync cursor stays the default; upstream catch_up_window_seconds, when set, replaces it.
- whatsapp: npm install stays off the event loop; pasteable manual command kept.

## Left
1. base.py: check `_macos_proxy_cache` (gone from merge, flagged still in upstream).
2. tests/gateway/test_matrix_restart_continuity.py: 3 failed, 41 passed (voice/encrypted media after restart: media is
   a URL, not a local file). Not diagnosed. May be this lane's matrix merge.
3. With fork names grafted into the scaffold: test_platform_lock_acquire_off_loop (2 failed; discord/telegram are
   lane 40), test_chat_queue_in_process_switch (1 failed), test_post_turn_hooks_after_delivery (5 failed, 16 errors).
   Not diagnosed at that stage.
4. Run the related test files (413 listed; the run was cut by the host shutdown), 16 cores per run.
5. Write docs/sync/review/ledger-20261222-s3/lane-42.md and lane-42.json (resolved, deleted, extra_edits, followups),
   covering registry rows 0, 1, 7, 43, 61, 68, 78 and the moved_functions rows.
6. One commit on 3307790714c3, branch parity/s3/lane-42, subject containing (t_63dc61fa).

Helper scripts and partial test results: attached to the card as lane42-tools.tgz.
## Second run (126537, msa2-2, 2026-12-23): parked on the operator's order. No resolved file changed in this run.
Done:
- Conflict fingerprint reproduced on git 2.53.0 (cfc9b604...). All resolved .py files parse, no conflict markers.
- Item 1 above is closed: `_macos_proxy_cache` is replaced by the fork's `_system_proxy_cache` (never blocks the loop);
  `reset_macos_proxy_cache` is kept as an alias, `tests/gateway/test_proxy_mode.py` calls it.
- Name check against both sides: no fork-only name and no upstream-only name is missing, no duplicates.
- Fork deltas in functions where the merge equals upstream's text, read one by one:
  base `_record_delivery_obligation` and `send_final_ledgered` -> base_delivery_ledger.py (carried);
  `_process_message_background` -> `_process_message_in_task` (carried);
  `truncate_message` -> base_chunking.py (upstream's inline (i/n) tag; compare it with the fork's `_chunk_indicator`);
  api_server `_conversation_history_for_session` (the new store's replay key list has timestamp; not run);
  `response_turn_start_index` -> session_rules/results.py `result_turn_start` reads current_turn_user_idx, but only
  after the turn uid; slack `_send_slash_ephemeral` (head and tail rule is in the caller, see the calls above).
Tests run in this run: NONE.
Test scaffold: 28 other lanes had pushed wip branches; overlay.sh puts them over scaffold.sh's tree. That tree did not
import: files of lanes that have not pushed lack fork names (first one: agent/error_classifier.py
`is_relay_same_route_wait`, lane 35). graft.sh and heal2.py tried to graft them; heal2.py was still failing at its
150-step limit and stepped many files back to upstream, so do NOT reuse that tree. Better: re-run overlay.sh once lanes
28, 31, 32, 33, 35, 36, 38, 39, 41, 45, 48 and 49 have pushed, then run the tests.
A wider search finds 1153 test files that name this lane's modules (first run: 413). Start with tests.txt, then
tests/gateway/test_{matrix,webhook,slack,whatsapp,line,ntfy,api_server}*.
Left: items 2 to 6 above.
The branch files are the authority: in the second run's scratch tree base.py and test_webhook_deliver_only.py were altered by the test scaffold only.
