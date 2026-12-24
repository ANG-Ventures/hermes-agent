# Lane 15 (delegation-process): slice 2 ledger, card t_cfc5a8a0

Base 387f58d33da3, theirs 2bd378ed1b8d (v0.23.0). Fingerprint reproduced: 24cfa78d683c (git 2.53.0).
All 15 files were merged with the lint-normalising recipe (R4, ruff 0.15.22, safe fixes): 66 raw hunks, 52 after it.

## Files

| File | Choice | Residual risk |
|---|---|---|
| tests/gateway/test_async_delegation_session_binding.py | Union: the fork's delegated-route tests, then upstream's compression and route-ownership tests. | Not run. Depends on lanes 09, 11, 21. |
| tests/hermes_cli/test_finite_chat_delegation.py | Upstream's `resumed` mode plus the fork's `MALLOC_ARENA_MAX`. | Not run. |
| tests/tools/test_delegate_child_cache_ttl.py | Fork's tests; upstream only changed formatting here. The two base tests the fork had already replaced stay out. | Not run. |
| tools/checkpoint_manager.py | Upstream `_too_broad`: covers the fork's resolved-home check and also home's ancestors. | None known. |
| tools/spill_safety.py | Upstream `make_user_dir` plus the fork's `newline` argument. | None known. |
| tools/delegation_live_log.py, tools/delegate_tool_registry.py | No hunk left after normalising; both sides present. | None known. |
| tools/delegate_tool_child_run.py | Upstream profile scope and redaction, fork's inherited-row strip inside it. | `_ChildRun` is not the fork's live runner; see delegate_tool.py. |
| tools/delegate_tool_dispatch.py | Upstream text plus the fork's ACP mention. | Not on the fork's hot path. |
| tools/delegate_tool_config.py | Both sets of helpers. Upstream `_child_reasoning` now strips the fork's session-only persistent reasoning. `gateway_mode` unset means background (R6). | None known. |
| tools/process_registry_notifications.py | Upstream structure; fork's silence hint and `Event:` receipt line kept. | None known. |
| tools/process_registry_checkpoint.py | Two kinds of file-backed job told apart by `exit_path`: with it = the fork's restart-durable job, finished from the exit file; without it = upstream's worker log, read by the log reader. | None known. |
| tools/process_registry.py | Upstream `_spawn_job`, worker log and login PATH; the fork's durable output, shell-init files and handle-lost path put back. A durable job is spawned unowned (like `persist_on_release`), because it must outlive this process. Under a registered worker the worker log takes precedence over `durable_output`. | The worker-log branch was read, not exercised. |
| tools/async_delegation.py | Fork's JSON registry stays canonical; upstream's worker ledger, session fence, redaction, startup stamp and requeue added. | See notes 1 and 2. |
| tools/delegate_tool.py | Fork's `_delegate_task_impl` and `_run_single_child` stay the live path (ledger R07). Upstream's changes to the parts the fork bypasses were ported in: per-task backend routes, profile scope, speed tier, refused tasks, route report, redaction, joined-session mode, close of built siblings after a refusal. | See notes 3 to 6. |

Notes

1. Every persisted copy (JSON outbox, SQLite row, late-result file) is scrubbed by force. For a restart-durable unit the queued event is that same payload, so the parent also gets the scrubbed text even with `security.redact_secrets: false`. Non-durable units honour the setting.
2. `requeue_admitted_completion` (upstream) also reopens the fork's JSON receipt, SQLite first. Without that the replayed copy's claim is refused. A fenced session's refusal carries `reason: session_closed`.
3. A call that owns its route (per-call model/provider, `credentials_cfg`, a recovered record, the parent's own route) does not ask the delegation backend. All others do.
4. A unit with a route from a non-default backend is not restart-durable and never runs on kanban or detached: those rebuild children from the `delegation` section and would lose the profile, tier and effort. The fleet uses the default backend, so nothing changes today.
5. A task with an undeclared field is now refused (upstream rule). The fork's fields `inherit_context`, `inherit_mode`, `skills`, `placement`, `sign_grant` are accepted.
6. Not ported: `delegation.prefix_stagger_seconds` (upstream default 0, off) works only in upstream's `_run_children_parallel`, so setting it has no effect on the fork's path.

## Registry features

- Row 2 (process completion keeps route and ownership): survived. `process_registry.py` completion event and spawn fields, `process_registry_checkpoint.py` recovery with `parent_session_id` and watcher routes; upstream's `process_registry_ownership.py` now holds `_reap_untracked`, body compared equal plus upstream's job-group release.
- Row 41 (fallback_providers auto / pinned child): survived, `delegate_tool_config.py` `_resolve_child_fallback_chain` (`is_auto_chain` at line 622) and its call with `child_provider`, `child_model`, `child_base_url`.
- Row 42 (long reply beside NO_REPLY is delivered): this lane's part survived, `process_registry_notifications.py` `COMPLETION_SILENCE_HINT` at line 505 and its use at 568. The delivery rule itself is in gateway files of other lanes.
- Row 62 (registry read cache and compaction): survived. The cache is in `tools/async_delegation_store.py` (not conflicted); the compacted-payload branch is in `async_delegation.py` `_sync_completion` at line 365.

## OPERATOR-DECISION

- OPERATOR-DECISION: `delegation.gateway_mode`. Upstream default `auto`, kept at `background` when unset. `auto` would make a chat whose interim messages are off wait inside the turn for its subagents and get one answer, instead of a status line and a later message. Setting the key to `auto` or `inline` works.
- OPERATOR-DECISION: `terminal.process_wait_auto_notify`. Upstream default true, kept off when unset. When on, the second unchanged wait or poll turns on a completion message and tells the model to stop waiting. On the fork that message is off by default (`display.background_process_agent_notify`), so the model would stop and never be woken. When the operator sets the key to true, the promoted process is marked as required so its message is delivered.

## Follow-ups

FOLLOWUP: hermes_cli/config_defaults.py (lane 12) needs `delegation.gateway_mode: "background"` (line 1659 in the staged file) and `terminal.process_wait_auto_notify: False` (line 421). The code already behaves that way when the keys are unset; the table would show the wrong value.
FOLLOWUP: cli-config.yaml.example line 538 shows `process_wait_auto_notify: true`; it should be false or commented out.
FOLLOWUP: website/docs/user-guide/features/delegation.md (lane 16), website/docs/user-guide/configuration.md and website/docs/user-guide/features/tools.md describe upstream's defaults for these two keys.
FOLLOWUP: tests/gateway/test_gateway_delegation_mode.py and tests/tools/test_process_wait_auto_notify.py (no lane) pin upstream's defaults. The cases that leave the key unset need `gateway_mode: auto` or `process_wait_auto_notify: true` set explicitly.
FOLLOWUP: tests/tools/test_delegation_route_fields.py (no lane) captures children by patching `tools.delegate_tool._run_batch`, which the fork's path does not call. Capture at `_run_single_child` instead. The other new delegation backend tests should be checked for the same patch.
FOLLOWUP: tools/terminal_tool.py (lane 08) must keep the fork's `release_delegate_shell_scope`; `delegate_tool.py` imports it when a child ends.

## Checks

- Markers: 0 of all four tokens in all 15 files. All 15 compile. ruff F rules (undefined, redefined, unused local; F401 excluded) clean on all 15.
- Function, class and module-level names against both sides (missing = on one side only and not in the result; dup = more copies than either side had):

```
tests/gateway/test_async_delegation_session_binding.py 33 missing [] dup [] markers 0
tests/hermes_cli/test_finite_chat_delegation.py 10 missing [] dup [] markers 0
tests/tools/test_delegate_child_cache_ttl.py 10 missing [('test_child_1h_becomes_5m_and_wire_markers_drop_ttl', '-', 't', 'b'), ('test_real_spawn_path_applies_it', '-', 't', 'b')] dup [] markers 0
tools/checkpoint_manager.py 79 missing [] dup [] markers 0
tools/delegate_tool_child_run.py 63 missing [('_defer_close_after_timeout._drain_once', '-', 't', 'b')] dup [] markers 0
tools/delegate_tool_dispatch.py 26 missing [] dup [] markers 0
tools/delegate_tool_registry.py 30 missing [] dup [] markers 0
tools/delegation_live_log.py 37 missing [] dup [] markers 0
tools/process_registry_checkpoint.py 6 missing [] dup [] markers 0
tools/spill_safety.py 5 missing [] dup [] markers 0
tools/process_registry_notifications.py 43 missing [] dup [] markers 0
tools/delegate_tool_config.py 55 missing [] dup [] markers 0
tools/process_registry.py 180 missing [('=HEARTBEAT_OUTPUT_CHARS', 'o', '-', 'b'), ('=_WSL_LAUNCHER_NAMES', 'o', '-', 'b'), ('ProcessRegistry._reap_untracked', 'o', '-', 'b'), ('_is_wsl_launcher_command', 'o', '-', 'b')] dup ['_wait_auto_notify_opted_in'] markers 0
tools/delegate_tool.py 173 missing [] dup ['_run_single_child._finish_entry', '=_FORK_TASK_FIELDS', '_hot_path_routes'] markers 0
tools/async_delegation.py 206 missing [('=_DEFAULT_MAX_ASYNC_CHILDREN', '-', 't', 'b')] dup ['_Unarchivable', '_redacted_for_archive'] markers 0
```

- Missing names explained: `_drain_once`, `_DEFAULT_MAX_ASYNC_CHILDREN` and the two cache-ttl tests were removed by the fork before this slice. `HEARTBEAT_OUTPUT_CHARS`, `_WSL_LAUNCHER_NAMES`, `_is_wsl_launcher_command` and `_reap_untracked` were moved by upstream to sibling modules. The names listed as dup are new helpers of this lane, one copy each.
- Test files: none run. The staged tree still holds other lanes' markers in modules they import.
- Behaviour probes: run on a throwaway tree, not on the real merge. Other lanes' conflicted files were filled in mechanically from one side, and the agent class, two tier helpers, `release_delegate_shell_scope` and the profile credential lookup were stubs. They exercise this lane's code only. All passed:
  - process registry: plain, durable and login-PATH spawns with exit codes; adoption of a durable job after its spawner exited, both still running and already finished; wait policy off when unset and on when set.
  - async delegation, durable and not: secret absent from the SQLite row and the JSON file, claim, delivered, requeue, claim again; session fence; startup stamp.
  - delegate_task: single, batch, redaction, undeclared field refused, `delegation.model`, per-task backend routes with one refused task, background with a refused task, joined session, profile scope. A fork task was refused by the lane check in the probe, so a successful fork was not exercised.
- `extra_edits`: none. Clean-merged files read because this lane's code landed in or calls them: `process_registry_ownership.py`, `process_registry_wsl.py`, `process_registry_output_log.py`, `process_registry_wait_policy.py`, `delegate_tool_routes.py`, `delegate_tool_tuning.py`, `delegation_redaction.py`, `async_delegation_worker.py`. No fault found.
