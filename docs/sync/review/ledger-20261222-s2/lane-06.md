# Lane 06 (tui) ledger, parity slice 2 (upstream v0.23.0)

Card t_b572c3d2. Ours 387f58d33da3, theirs 2bd378ed1b8d, base 818c13be1dc4. The staged merge printed the expected
conflict fingerprint `24cfa78d683cc7b68d1a6d226f70483e1bbf2d01c84508fd6da7bd2b96dceb53` (git 2.53.0, default config).
24 files, 48 hunks resolved. 4 extra edits. The commit is not buildable alone. No file was lint-normalised (R4 unused).

## Files

- `hermes_cli/cli_tui_mixin.py`: theirs. Upstream moved the fast-Enter block to `hermes_cli/cli_enter_burst.py`. The fork's `-inf` start value for `_last_config_check` merged and is kept. Risk: the fork's `-inf` fallback for `_tui_last_text_change` belongs in the new file (FOLLOWUP 2).
- `hermes_cli/main_tui_launch.py`: both. Fork `hint_value(title)` quoting, upstream short `resume_id` on the Session line. The fork's removal of `_pin_kanban_board_env` survived.
- `hermes_cli/web_routers/files.py`: import list is the union; every imported name is used. Fork `_managed_listing_entry` (broken symlink does not fail a listing) kept; its annotation is now `dict[...]` for upstream's lint.
- `hermes_cli/web_server.py`: both. Fork `_DesktopCronDispatchGate`, state.db path log and off-loop read helpers kept; upstream's lifespan move taken. The fork's checkout-hold block went to `web_server_app.py`.
- `tests/hermes_cli/test_web_server.py`: theirs. Upstream removed the two heal-on-read tests and the fresh-store test: a browse read no longer opens the store writable (1eda335ae04; replacement `tests/hermes_cli/test_browse_schema_drift.py`). The fork had added index assertions to one of them. That test now pins a contract upstream replaced. Risk: the browse catch-up adds tables and columns only, so the fork's two recency indexes return at the next writable open, not on the read.
- `tests/hermes_cli/test_web_server_files.py`: import union (`json`, `os`, `Path`), all used.
- `tests/hermes_cli/test_dashboard_param_clamps.py`: theirs. Upstream's client no longer enters the lifespan, so the thread the fork waited for never starts.
- `tests/hermes_cli/test_pty_session.py`: theirs. Both sides replaced sleeps with waits; upstream's use the shared `async_wait_until`. The fork helper `wait_until` had no user left and was removed.
- `tests/tui_gateway/conftest.py`: fork fixture and the lock-owner import kept, upstream's import form. `return` inside `finally` rewritten as a condition (upstream lint B012), same behaviour.
- `tests/tui_gateway/test_change_watcher_sessions.py`: theirs. Upstream fixed the same-tick miss in the code (`_settled_mtime`) and tests it, so the fork's wait-for-tick loop is not needed.
- `tests/tui_gateway/test_compute_host.py`: theirs. Upstream waits the supervisor's own hello budget (10 s). The fork constant (30 s) is gone. Risk: a loaded runner has 10 s, not 30.
- `tests/tui_gateway/test_change_watcher.py`: union, one fork test and two upstream tests.
- `tests/tui_gateway/test_tui_gateway_server.py`: hunk 1 keeps the three fork tests; the base test beside them moved to `test_tui_gateway_server_deep_truncate.py`. Hunk 2 keeps the fork's `def` line; upstream's copy lost it, so that body was fused into the test above. Hunk 3 is theirs: all browser.manage tests moved to `test_tui_gateway_server_browser_manage.py`; the fork's only edit there was one dropped mock line. Two fork tests adjusted to the merged contract: a refused notice may be offered twice (it is requeued now), and the orphan-drop test marks its event `restored` (a live orphan is parked now).
- `tui_gateway/contracts/registry.py`: both. Fork re-execution-safe `_declare` kept, upstream `unknown_method_message` added. Upstream's new `canonical_method` called `_declare` with one argument too few for the fork signature, outside the markers; fixed.
- `tui_gateway/hosted_room_driver.py`: both imports (`logging`, `sqlite3`), both used.
- `tui_gateway/methods_session.py`: both. Fork source sanitising plus upstream's new `profile_home` argument.
- `tui_gateway/methods_tools.py`: fork `redo` kept, `initiate-setup` dropped (upstream removed the command and its handler).
- `tui_gateway/methods_config_set.py`: both. Fork route-aware fast check kept; upstream's account check for Ultrafast added after it, asked only on the openai-codex provider, and an unknown answer never refuses. `footer` and `daybreak` setters both present.
- `tui_gateway/methods_slash.py`: union of the `reasoning` and `autoprune` mirrors.
- `tui_gateway/session_lifecycle.py`: both. Fork `_session_run_thread` kept, upstream's boundary return value taken. Hunk 2 theirs: upstream made the same change (3ae67dc3d6f, stop no longer ends background delegations).
- `tui_gateway/change_watcher.py`: upstream's `_files_sig` for pairing (same signature as the fork's); fork watch on `cron/jobs.runtime.json` kept.
- `tui_gateway/session_notifications.py`: upstream structure (park, defer, back-off), fork behaviour put back:
  - None from `_run_prompt_submit` still means submitted; only False is a refusal.
  - Accepted turns use the retrying receipt.
  - The orphan drop still counts a delivery attempt. It moved into `_notif_unowned_event`.
  - A refused kanban batch is kept. Poll clocks start at `-inf`.
  - `_notif_defer_event` now runs in the home that produced the event. The fork claims there; upstream's version would have updated the wrong store and left the notice claimed until its lease ran out.
  - Risk: a refused kanban batch is retried every 5 s and shows an error each time (FOLLOWUP 4).
- `tui_gateway/server.py`: theirs for the four moved blocks, fork appendix kept whole. See row 77 and the moved functions.
- `ui-tui/src/app/slash/commands/session.ts`: both. See rows 50 and 74. `gw?.isCanonical` in the model handler, because the fork test's context has no `gw`.

## Extra edits (clean-merged files, read once)

- `tui_gateway/slash_worker_client.py`: `_SlashWorker.run` takes `web` and sends it. Checked the only caller (`slash.exec`).
- `tui_gateway/session_registry.py`: cache-scope stamp in `_start_agent_build`; sanitised source in `_init_session`; `turn_system_context` in `_lazy_resume_info` and `_fallback_session_info`; `pinned` in `_session_live_item`. Upstream's changes to these functions (poller stop, config outage, display anchors) are untouched.
- `tui_gateway/agent_factory.py`: `_make_agent` takes `source`, resolves the tier once and sends the tier's request overrides. Upstream's `onboarding_toolsets` wrap is kept.
- `hermes_cli/web_server_app.py`: the checkout-hold publisher is in `standalone_lifespan` (start before yield, cancel first on exit). `http_lifespan` has none (FOLLOWUP 6).

## Registry features

- Row 50 (slash shortcuts): kept. `ui-tui/src/app/slash/commands/session.ts`, `aliases: ['m']` on model and `aliases: ['r']` on reasoning. /s, /st and /q are in other lanes' files.
- Row 74 (/model with an effort word): kept. `session.ts` `effortLevelFromModelArg` runs before upstream's shared-gateway branch, so it works on both routes, and `runReasoningCommand` carries upstream's new body. Server side: `_mirror_reasoning` and `rewrite_model_effort_command` in `methods_slash.py`, the rewrite in `slash.exec` in `methods_tools.py`.
- Row 77 (server.py overrides): 15 overrides compared with the new sibling bodies. 12 siblings are unchanged. 3 changed and are ported into `server.py`:
  - `_compute_host_turn_frame`: `explicit_cwd`.
  - `_run_prompt_submit`: `report_ownership_refusal`, the turn segment identity and its three clean-ups. The checkout-hold message also stays quiet for requeued notifications, which would otherwise repeat it on every retry.
  - `_history_to_messages`: tool labels from hidden rows, withheld prompt text; `agent.first_task_prompt` no longer exists.
  - `_fleet_mirror_fast` also accepts upstream's new word `ultra`.

## Follow-ups

1. FOLLOWUP: `tests/fork_canaries/test_fork_canary_tui_server_overrides.py` needs three new digests (same value on Python 3.11, 3.13 and 3.14): `compute_host_bridge.py::_compute_host_turn_frame` = `78bf8634b5855a23`, `prompt_turn.py::_run_prompt_submit` = `a115c9e555937964`, `session_history.py::_history_to_messages` = `1cff75b87f14c8ac`. The canary is red until then.
2. FOLLOWUP: `hermes_cli/cli_enter_burst.py` needs `float("-inf")` instead of `0.0` as the two `_tui_last_text_change` fallbacks (fork behaviour; matters only in the first 50 ms of the monotonic clock).
3. FOLLOWUP: other lanes must keep these fork names, which this lane's files or the other `tui_gateway` files import:
   - lane 10: `hermes_cli/models.py` (`fast_gate_base_url`, `resolve_fast_mode_capability`, `resolve_fast_mode_capability_for_configured_route`, `service_tier_request_overrides`), `hermes_cli/providers.py` (`infer_api_mode_from_provider`), `hermes_cli/model_switch.py` (`canonicalise_switch_result`)
   - lane 15: `tools/async_delegation.py` (`complete_event_delivery_with_retry`, `note_event_delivery_attempt`, and the producer-home scoping of claim and release)
   - lane 17: `agent/usage_pricing.py` (`prompt_tokens_unknown`, `session_total_tokens_unknown`, `session_usage_unknown_flags`), `agent/auxiliary_client.py` (`per_model_builtins_enabled`)
   - lane 19: `hermes_cli/kanban.py` (`WEB_CHAT_ENV`, `WEB_CHAT_SURFACE`, `_CHAT_ADMIN_ONLY_ACTIONS`, `chat_admin_refusal`, `slash_action`)
   - lane 23: `agent/system_prompt.py` (`static_prefix_kwargs`), `agent/conversation_compression.py` (`compactions_in_flight`), `agent/turn_context.py` (`STAGED_TURN_RAW_KEY`)
4. FOLLOWUP: `tests/tui_gateway/test_kanban_notify_poller.py` has a stub `accept(rid, sid, sess, text)` without `**kwargs`. Once it takes them, pass `report_ownership_refusal=False` in `_notif_poll_kanban_scoped` so a kept batch retries quietly.
5. FOLLOWUP: `tui_gateway/methods_browser.py` (lane 02) merged clean to upstream's version, which has no `browser.manage` `use` action. Under R1 the fork keeps its browser tools; lane 02 should say whether that switch must come back.
6. FOLLOWUP: `hermes_cli/web_server_app.py::http_lifespan` (the web app served inside the gateway) does not install the `serve` checkout hold. I did not check whether the gateway's own hold covers turns that arrive that way. Check at assembly.

No OPERATOR-DECISION lines.

## Checks

- Markers: 0 of all four tokens in the 24 files and the 4 extra edits.
- Compile: `python3.11 -m py_compile` on all 27 Python files, ok. `session.ts`: types stripped and parsed by node 24.21, prettier 3.9.9 clean. Not type-checked (no node_modules).
- Lint: ruff 0.15.22 with upstream's `ruff.toml` on the 27 Python files, "All checks passed!".
- Names against both sides: no fork-only or upstream-only function or class is missing, except `wait_until` in `test_pty_session.py` (above). No duplicated names.
- Bare names: every global that the 50 modules bound to `server.py` read was looked up in the merged namespace. The result is the same as on a clean upstream checkout, nothing new is missing.
- Call arguments: 4,866 calls checked against `tui_gateway` signatures. 17 mismatches, all from the check matching a different function of the same name.
- Counts of names touched: `_DECLARED_BY[` 1, `"redo": _cmd_redo` 1, `"footer": _set_footer` 1, `checkout_publisher_task` 4, `explicit_cwd` in the turn frame 1, `_mirror_reasoning` 2, `_mirror_autoprune` 2. No SQL statement was touched.
- Test files: none run. For all 9, the imports or `tests/conftest.py` still hold other lanes' markers.
- Probes instead, on a scratch copy of upstream v0.23.0 plus this lane's files, all of `tui_gateway/` and the fork-only modules, with a temporary home. This is not the merged tree, and missing fork names were stubbed:
  - `tui_gateway.server` (262 methods) and `hermes_cli.web_server` import.
  - Notice dispatch: True and None complete the receipt; False defers, waits 0.25 s and requeues; an exception releases. A kanban batch is kept only on False.
  - `_notif_defer_event` runs under the producer's home.
  - `standalone_lifespan` installs the hold, starts the publisher and cancels it on exit.
  - Ultrafast is refused only on openai-codex when the account's catalog says no.
  - `_declare` refuses a real duplicate and accepts a re-executed module.
