# Lane 12 (cli-core), parity slice 2, card t_cecb400b

Ours 387f58d33da3, theirs 2bd378ed1b8d (v0.23.0), base 818c13be1dc4. Conflict fingerprint matched (24cfa78d...). 22 files resolved, 1 extra edit, 0 deleted. Lint normalising (R4) was not used on any file.

## The operator ruling that arrived during the run

**A kanban worker keeps the fork's in-process launch.** Upstream made the whole classic CLI a viewer of the shared gateway, not only `_init_agent`. The switch is `kanban_worker_in_process()` in `hermes_cli/cli_agent_setup_mixin.py` (true when `HERMES_KANBAN_TASK` is set). With it on:

- `cli_agent_setup_mixin.py`: `_init_agent` builds `run_agent.AIAgent`, waits for its own MCP servers and opens the local session store. The seven arguments only `GatewayAgent` takes are left out. Tokens are minted here, not deferred to a gateway.
- `cli.py`: `_init_session_store` opens the local store, default toolsets come from the platform resolver, skills preload runs (upstream returns early on a gateway store), and exit cleanup again stops delegations and MCP servers.
- `main.py`: `_chat_runs_at_gateway` is false, so plugins, MCP servers and shell hooks are discovered in the worker.
- `cli_single_query.py`: plugin tools get their CLI reference. `cli_chat_turn_mixin.py`: `@` references are expanded here.

Two fork behaviours of the worker launch did not come back: state.db and checkpoint maintenance at CLI start (left to the gateway's housekeeping), and the "Unknown toolsets" startup warning.

`worktrees.archive_dirty` is False (second ruling, R6).

## Files

| File | Choice and why | Residual risk |
|---|---|---|
| hermes_cli/commands.py | Upstream's rows, fork aliases s/st/m/r/q kept. `/browser` keeps the fork's `use` subcommand (R1). | Locale rows, see FOLLOWUP 4 |
| hermes_cli/commands_platforms.py | Slack `/hermes`-only set is the union, without `initiate-setup`, which upstream removed. | none known |
| hermes_cli/hooks.py | Upstream plus the fork's `infra_failure` and `error_detail` output. | none known |
| hermes_cli/plugins.py, plugins_loader.py | Upstream's split. The fork's `sys.modules` snapshot in `_evict_modules` is in upstream's copy too. | none known |
| hermes_cli/plugins_dispatch.py | Fork refusal messages, no cooldown for `on_session_end` (t_4e9dd8d5), per-call gate, `HookInvocation`, put into upstream's new `invoke_hook` shape. | none known |
| hermes_cli/profiles.py | Upstream's split. The import-time call into the deleted `hermes_cli/setup_profile.py` is gone. | none known |
| hermes_cli/cli_commands_mixin.py | Upstream's split. `/browser` works on the fork's browser modules and closes both browser stacks (R1). | On a gateway session, connect/disconnect go to the gateway |
| hermes_cli/cli_chat_turn_mixin.py | Upstream's layout. Fork: redo stack cleared on send, no model-switch note (t_53ad66c4), worker `@` expansion. | none known |
| hermes_cli/cli_session_mixin.py | Fork half-turn undo/redo on top of upstream's `_rewind_to_user_ordinal`. `_undo_warm_only` and `_undo_last_user_turn` were merged into `_undo_user_turns`. | OPERATOR-DECISION 2 |
| hermes_cli/cli_status_bar_mixin.py | Upstream, with the fork's "unknown" cache ratio. | none known |
| hermes_cli/cli_single_query.py | Upstream's `turn_exit` helper. Fork reasons `pool_exhausted` and `pinned_provider_unavailable` added to its set. | none known |
| hermes_cli/main.py | Upstream, plus fork imports, the Kimi OAuth flow and the worker launch. | Needs `_model_flow_kimi_oauth` in model_setup_flows (other lane) |
| hermes_cli/cli_agent_setup_mixin.py | Upstream, plus pinned-provider refusal, persistent-reasoning refusal, `_bind_route_known` and the worker launch. | See the ruling above |
| hermes_cli/config.py | Upstream's config backend. Fork `config set` keeps comments when the backend has a local file. Fork delegation and effort checks, revoked .env values and `read_host_root_config` kept. | Needs `roundtrip_yaml_render` in utils.py (other lane) |
| hermes_cli/config_defaults.py | Schema 52. Every fork-only key kept. Upstream's `OptionalEnvVars` replaces the fork's `LazyFilledDict` for env vars (same lazy contract). | R6 table below |
| cli.py | Upstream, plus fork methods, the browser fallback notice and cleanup of both browser stacks. | none known |
| tests/hermes_cli/test_cli_preloaded_skills.py | Kept (upstream dropped it, the code is still there). New test: a worker builds `AIAgent`, any other CLI builds `GatewayAgent`. | none known |
| tests/hermes_cli/test_config.py | Union: upstream had dropped two migration tests whose steps still exist. | none known |
| tests/hermes_cli/test_mcp_startup.py | Fork's ordering check on upstream's `rl` command. New test: a worker discovers its own plugins, MCP servers and hooks. | none known |
| tests/hermes_cli/test_safe_mode.py | Upstream's end-to-end test, plus the plugin-discovery test. The fork's `test_cmd_chat_safe_mode_sets_env_before_startup` is dropped: `--safe-mode` now goes to the gateway client. | End-to-end test not proven, see Tests |
| tests/hermes_cli/test_stream_json.py | Upstream (the patched names are no longer called on that path). | none known |
| hermes_cli/cli_session_switch.py (extra edit) | Fork's `_bind_route_known` call added to the moved `_sync_agent_to_session`. Merged file read once: import resolves, call sits before the session-state reset. | none known |

## Moved functions

- `_sync_agent_to_session`: carried to `cli_session_switch.py`.
- `_TRANSIENT_PROVIDER_REASONS`: now built from `hermes_cli/turn_exit.py` plus the two fork reasons.
- `CORE_DECLARED_ENV_NAMES`: now served by the module `__getattr__` in `config.py`.

## Registry features

- row 17 undo/redo: `commands.py` 105 and 107, `cli.py` `_handle_redo_command`, `cli_session_mixin.py`. Fork undo and retry tests pass.
- row 18 branch: `commands.py` 114. row 19 merge: `commands.py` 117, and in the Slack set. row 20 fast: `commands.py` 243, `cli.py` `_fast_capability`.
- row 50 shortcuts: `commands.py` 137, 157, 161, 205, 239.
- row 74 `/model <effort>`: `cli.py` 1281, before the gateway setting dispatch.
- `config_defaults.py`: row 32 line 34, row 75 line 932, row 42 line 1114, row 41 line 1596 (check in `config.py`), row 51 line 1699, row 73 line 1711.

## R6: defaults kept at the fork's current behaviour

The seven ruled values were read back from the merged file: drain 180, hygiene limit 400, hygiene timeout None, curator 60/120, max_turns 20, auto_apply False.

OPERATOR-DECISION 1: these are held at today's behaviour. Say which to move to upstream's value.

| Key | Fork | Upstream | What upstream's value does |
|---|---|---|---|
| sessions.auto_prune | True | False | stops pruning old ended sessions |
| worktrees.archive_dirty | False | True | archives, then deletes idle dirty or unpushed worktrees |
| worktrees.install_state_retention_days | 0 | 14 | deletes install state of missing checkouts |
| delegation.gateway_mode | background | auto | joins subagents inside the turn where interim messages are off |
| terminal.process_wait_auto_notify | False | True | after two silent waits, tells the model to stop polling |
| runtime.malloc_arena_max | 0 | 4 | caps glibc memory arenas (Linux only) |
| vision.replay_recent_images | 0 | 3 | re-sends recent images on rebuilt turns, more tokens |
| gateway.bot_loop_guard.max_hops | 1000 | 4 | ends a bot-to-bot exchange after 4 messages |
| gateway.bot_loop_guard.bot_replies_expect_reply | True | False | a bot's answer is not answered again |

Left at upstream's value: `display.cli_layout` modern, `display.inline_images` auto, `gateway.unmanaged_idle_exit_seconds` 600 (auto-started gateways only), `sessions.orphan_end_grace_s` 300 (replaces the old 20 s reaper), `approvals.discord_prompt_timeout` 300 (two Discord prompts used 120).

OPERATOR-DECISION 2: outside kanban workers, the classic CLI and `-q` now run on the shared gateway. There, `/undo N` counts user turns, not half-turns, and `/redo` says it is unavailable, because the gateway has no verb to restore rewound rows. Accept, or card a gateway redo verb.

## Followups

`lane-12-unowned.patch`, next to this file, is ready for files no lane owns. It applies to the staged tree.

- FOLLOWUP 1: hermes_cli/config_migrations_browser.py needs the R1 no-op for step 52 (in the patch, with a test).
- FOLLOWUP 2: tools/process_registry_wait_policy.py needs its code fallback set to False. It reads the user config without defaults, so `config_defaults.py` alone has no effect (in the patch).
- FOLLOWUP 3: hermes_cli/cli_tui_runtime_mixin.py needs its `_show_browser_backend_notice()` call back (in the patch).
- FOLLOWUP 4: locales/*.yaml need the fork's `/browser use` keys back: status_browser_use, status_browser_use_note, status_chrome, status_use_off_hint, usage_use, use_disabled, use_enabled, use_off_hint, use_on_hint, use_usage. All 17 locale files are still in conflict and in no lane's list.
- FOLLOWUP 5: tools/delegate_tool_config.py (lane 15) needs `gateway_delegation_inline` to fall back to "background", not "auto". Same reason as 2: checked with an empty config, it still joins inline.
- FOLLOWUP 6: hermes_state_messages.py (lane 21) must keep `require_user_role` on `rewind_to_message`, or half-turn undo fails.

## Checks

- Conflict markers in the 23 files: 0. Python compiles: 23 of 23. ruff F811, F821, F822, F823, E9: clean.
- Names: nothing either side added is missing, except the merges named above (`_undo_warm_only`, `_undo_last_user_turn`, the `LazyFilledDict` import, `_TRANSIENT_PROVIDER_REASONS` as an import). No duplicate function or test names.

## Tests

The staged tree cannot import (other lanes still hold markers), so I ran in a scratch copy: my 23 files, and stand-ins for other lanes' conflicted files (both sides joined where that compiled, else one side). `tests/conftest.py` was skipped for the same reason. This is evidence for these files, not for the assembled tree.

- The five lane test files plus test_lazy_provider_discovery, test_undo_redo_half_turn and test_cli_retry: 241 passed, 5 failed.
- 4 of the 5 are `test_windows_writer_rejects_mixed_case_protected_name`, marked Windows-only; the skipped conftest is what deselects them.
- The fifth is upstream's `test_canonical_safe_launch_...`, which starts a real gateway. It stopped on a missing package in my environment. Not proven: run it at assembly.
- Control: with the worker switch forced to False, the worker test fails.
- The unowned patch: test_config_migration_52_browser.py, 25 passed.
- Not tested: a real dispatched worker end to end. Do that on the assembled tree before any deploy.
