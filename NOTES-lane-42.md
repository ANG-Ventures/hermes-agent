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
