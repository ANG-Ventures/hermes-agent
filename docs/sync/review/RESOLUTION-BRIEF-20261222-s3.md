# Resolution brief: parity slice 3, the last slice (frozen upstream target), 2026-12-22

Card t_7cfd78d6 opened this slice. Tracker: t_e6213bba. The lane manifest is `docs/sync/review/LANES-20261222-s3.json`. It is the authority on who owns which file. Read your own entry in it first: it holds your notes, moved functions, broken imports and tests.

## Reproduce the conflict set

Work in your own clone of ANG-Ventures/hermes-agent, with NousResearch/hermes-agent fetched as a second remote.

    git checkout --detach 3307790714c38b4fbfd7e05aa9ec56c32ab7f6eb
    git merge --no-commit --no-ff 8868ca718caa2783317e0ea144fcdfdc73bb93f5
    git ls-files -u | sha256sum

The last command must print `cfc9b604f4d8f015a64e0e97eaad6b282891b224ad0d2ec6426ac052148b7cdb`. If it does not, stop and report your git version and config (measured with git 2.53.0, default config, rerere off).

The first commit is behind the integration branch on purpose (R3-11). Do not merge the newer branch tip or fork main into your work.

Never commit that merge. Resolve your files, copy them out, `git merge --abort`, branch `parity/s3/lane-NN` from the first commit above, copy them in, make one commit, push. No force-push, no `git stash`, no push to the integration branch or main. `git merge --abort` refuses when you edited a file that had merged without a conflict: copy your files out, `git checkout HEAD -- <that file>` (it is staged), then abort.

**Put your card id in the commit subject**, for example `parity s3 lane 07 (t_xxxxxxxx): ...`. A lane branch whose commit does not name its card cannot be closed.

Every lane card carries the line `requires: none`.

If a push is refused with a `push-timeout` text, wait two minutes and try again, up to five times, then attach a git bundle.

## What you may edit

- Your `files`, your `extra_edits`, and the test files listed under your `broken_test_importers`. A new test file is fine.
- No two lanes share a file. If a fix belongs in another lane's file, write `FOLLOWUP: <file> needs <change>` in your own ledger, `docs/sync/review/ledger-20261222-s3/lane-NN.md`. A call you cannot make is an `OPERATOR-DECISION:` line there. Do not edit the lane 00 ledger.
- A file nobody owns that you must edit: take it, list it under `extra_edits` in your JSON, and say so in the ledger. The assembler checks for two lanes doing this to one file.

Next to the ledger, write `lane-NN.json` with the lists `resolved`, `deleted`, `extra_edits` and `followups`. The assembler applies only what that file lists. Take `extra_edits` files from the staged merge tree, not from the first commit: many are new upstream modules.

## Speed rules

1. **Do your own follow-ups.** Everything that lands in a file you may edit is done by you, now. List only what needs another lane's file. Slice 2 left 200 follow-ups to the assembler and that took most of its time.
2. **Test before you hand back.** Run the test files that name your modules, one file at a time, through the test gate (skill `worker-test-gate`), and fix what you broke. The section Testing in a half-merged tree says how.
3. **Run on your preferred host** (lane table). In slice 2 six lanes landed on one 32-core host.

## The main trap of this slice: the hunk count hides the work

Upstream moved whole subsystems. In 18 conflicted files **upstream's side is only a generated stub** that forwards to the new module. The file shows one or two hunks. If you "resolve" them you either keep dead fork code at the old path or drop the fork's changes. The same holds for files upstream deleted.

Do this for each stub or deleted file:

1. Old path: take upstream's stub byte for byte, or delete the file. R3-7: never keep an old path alive beside the new one.
2. Carry the fork's change into the new home with a real three-way merge:

        git show :1:<old path> > base.py ; git show :2:<old path> > fork.py
        git show 8868ca718caa2783317e0ea144fcdfdc73bb93f5:<new home> > home.py
        git merge-file -p --diff3 --diff-algorithm=histogram fork.py base.py home.py > merged.py

   When one file became several, repeat it per new home and keep from each result only what belongs there.
3. Check the names. A function the fork added has no counterpart in the new home, so a clean merge can still lose it.

Stub files (changed+added fork names):

| Old path (now a stub) | New home | Fork names | Lane |
|---|---|---|---|
| tools/approval.py | approval/gate.py | 6+2 | 13 |
| tools/bot_desktop/browser.py | browser/desktop_profile.py | 3+4 | 17 |
| tools/bot_desktop/sandbox_host.py | bots/desktop/sandbox_host.py, bots/desktop/runtime.py | 3+2 | 17 |
| tools/bot_mode_dm.py | bots/dm_delivery.py, tools/message_agent_tool.py | 1+0 | 17 |
| tools/browser_supervisor.py | browser/supervisor.py | 4+0 | 17 |
| tools/credential_files.py | terminal_backends/credential_files.py | 0+0 | 37 |
| tools/environments/base.py | terminal_backends/environment.py, terminal_backends/local.py, terminal_backends/environment_foreground.py | 6+7 | 37 |
| tools/environments/local.py | terminal_backends/local.py, terminal_backends/environment.py | 8+2 | 37 |
| tools/mcp_tool_agent.py | agent/tool_snapshot.py | 1+0 | 48 |
| tools/process_registry.py | terminal_backends/process_registry.py, gateway/systemd_scope.py | 19+27 | 27 |
| tools/self_repo_guard.py | approval/detection/self_repo_guard.py | 1+1 | 13 |
| tools/terminal_tool_backends.py | terminal_backends/backends.py | 2+0 | 37 |
| tools/terminal_tool_lifecycle.py | terminal_backends/lifecycle.py | 1+0 | 37 |
| tools/tool_result_storage.py | tools/results.py | 1+2 | 45 |
| tools/tool_search.py | tools/deferral.py | 1+0 | 45 |
| tools/url_safety.py | utils/url_safety.py, agent/process_bootstrap.py | 1+2 | 13 |
| tools/write_approval.py | approval/write_approval.py | 2+2 | 13 |
| toolsets.py | tools/toolsets.py | 2+0 | 45 |

Files upstream deleted that the fork had changed:

| Deleted path | New home by name | Fork names | Lane |
|---|---|---|---|
| acp_adapter/server.py | acp_adapter/gateway_server.py, acp_adapter/history.py | 1+0 | 43 |
| agent/credential_pool.py | agent/credential_pool/pool.py, agent/credential_pool/entries.py, agent/credential_pool/seeding.py | 25+12 | 29 |
| agent/shell_hooks.py | agent/shell_hooks/consent.py, agent/shell_hooks/spec.py, agent/shell_hooks/wire.py | 9+19 | 48 |
| hermes_cli/dingtalk_auth.py | none by name | 1+0 | 42 |
| hermes_state_api_content.py | none by name | 1+0 | 23 |
| hermes_state_compression.py | persistence/sqlite/conversation/_store/compression.py, agent/runtime_session_compression.py, agent/runtime_session_store.py | 4+1 | 44 |
| hermes_state_coverage.py | persistence/sqlite/conversation/_store/coverage.py | 1+0 | 23 |
| hermes_state_detached_results.py | persistence/sqlite/conversation/_store/detached_results.py, persistence/conversation/messages.py, persistence/sqlite/conversation/messages.py | 1+0 | 23 |
| hermes_state_fts.py | persistence/sqlite/_schema_ddl.py, persistence/sqlite/_schema.py, persistence/sqlite/admin/_maintenance.py | 2+0 | 08 |
| hermes_state_gateway.py | persistence/sqlite/gateway/_routes.py, persistence/sqlite/authority/coordination.py, persistence/authority/coordination.py | 5+0 | 44 |
| hermes_state_maintenance.py | persistence/sqlite/housekeeping/maintenance.py, persistence/housekeeping/maintenance.py, persistence/sqlite/admin/_maintenance.py | 3+1 | 07 |
| hermes_state_messages.py | persistence/sqlite/conversation/_store/messages.py, persistence/sqlite/conversation/_store/messages_sql.py, persistence/conversation/messages.py | 23+17 | 23 |
| hermes_state_mutations.py | persistence/sqlite/authority/_mutation.py, persistence/authority/runtime.py | 3+1 | 23 |
| hermes_state_portability.py | persistence/sqlite/housekeeping/_portability.py, persistence/sqlite/conversation/_store/portability.py, session_rules/imports.py | 1+0 | 44 |
| hermes_state_profile_repair.py | persistence/sqlite/admin/profile_repair.py, persistence/core/admin.py, hermes_cli/sessions_repair_profiles.py | 2+0 | 07 |
| hermes_state_runtime.py | persistence/sqlite/authority/_admission_store.py, persistence/sqlite/authority/_runtime.py, persistence/sqlite/workers/_receipt.py | 3+0 | 44 |
| hermes_state_schema.py | persistence/sqlite/_schema.py | 6+3 | 08 |
| hermes_state_sessions.py | persistence/sqlite/conversation/_store/sessions.py, persistence/conversation/sessions.py | 15+3 | 44 |
| hermes_state_titles.py | persistence/sqlite/conversation/_store/titles.py, persistence/conversation/sessions.py, agent/runtime_session_lifecycle.py | 0+1 | 44 |
| hermes_state_usage.py | persistence/sqlite/conversation/_store/usage.py, persistence/sqlite/_holder.py, agent/runtime_session_store.py | 8+5 | 44 |
| hermes_state_worker_context.py | persistence/sqlite/workers/_context.py | 1+0 | 44 |
| plugins/platforms/qqbot/adapter.py | none by name | 2+0 | 42 |
| plugins/platforms/wecom/adapter.py | none by name | 1+0 | 42 |
| plugins/platforms/wecom/streaming.py | none by name | 1+0 | 42 |
| plugins/platforms/weixin/adapter.py | none by name | 9+15 | 42 |
| plugins/platforms/yuanbao/adapter.py | none by name | 5+0 | 42 |
| tools/browser_session_lifecycle.py | browser/session_lifecycle.py | 3+2 | 17 |
| tools/file_operations_common.py | tools/builtin/files/models.py | 1+1 | 15 |
| tools/file_state.py | tools/builtin/files/state.py | 4+19 | 15 |
| tools/mcp_tool.py | tools/mcp/models.py, tools/mcp/connection.py | 1+2 | 48 |
| tools/mcp_tool_config.py | tools/mcp/transport.py | 1+0 | 48 |
| tools/mcp_tool_handlers.py | tools/mcp/handlers.py, tools/mcp/policy.py | 4+2 | 48 |
| tools/mcp_tool_health.py | tools/mcp/connection.py | 0+1 | 48 |
| tools/mcp_tool_transport.py | tools/mcp/connection.py, tools/mcp/transport.py | 2+0 | 48 |
| tools/openrouter_client.py | none by name | 0+3 | 49 |
| tools/shell_heredoc.py | approval/detection/shell_heredoc.py | 2+2 | 13 |
| tools/threat_patterns.py | approval/threat_patterns.py | 1+0 | 13 |

`model_tools.py`, `hermes_state.py`, `hermes_state_common.py`, `hermes_cli/sqlite_util.py`, `hermes_cli/oneshot.py` and `acp_adapter/session.py` are hand-written remains, not generated stubs, but the same rule applies: the logic is elsewhere. The manifest notes say where.

These fork names exist only in such a file. Nothing else in the staged tree mentions them, so no search and no import error will tell you they are gone:

- `agent/credential_pool.py` (lane 29): `_SINGLETON_FRESHNESS_GROUPS`, `_drop_stale_singleton_token_material`, `_LOCAL_AUTH_STATUS_CODES`, `_LOCAL_AUTH_FAILURE_REASONS`, `CredentialPool._sync_codex_entry_from_auth_store`, `CredentialPool._adopt_rotated_entry_unlocked`, `_kimi_state_expires_at_ms`, `_seed_kimi_singleton`
- `agent/shell_hooks.py` (lane 48): `_HOOK_LABEL_ALLOWED`, `_HOOK_LAUNCHER_STEMS`, `_STDOUT_DETAIL_LIMIT`, `_STDERR_DETAIL_LINES`, `_output_detail`, `_TRACEBACK_HEADER`, `_MISSING_MODULE`, `_EXCEPTION_LINE`, `_crash_diagnosis`, `_malfunction_block`, `_terminal_session_cwd`, `_terminal_session_git_env`, `_terminal_session_git_config_env`
- `hermes_cli/oneshot.py` (lane 10): `_LIVE_AGENT`
- `hermes_state_messages.py` (lane 23): `_SERVED_MASK_FAULTS`, `STEER_ORIGIN_HEADER`, `_RECONCILE_KEY_COLUMNS`, `SessionMessagesMixin._mask_served_secrets`, `SessionMessagesMixin._recompute_last_active_best_effort`, `SessionMessagesMixin._raise_if_compaction_introduced_duplicate_results`, `SessionMessagesMixin._update_row_with_metadata`, `SessionMessagesMixin._prescan_display_identities`, `SessionMessagesMixin._restore_withheld_display_prompt`
- `hermes_state_schema.py` (lane 08): `_USAGE_UNKNOWN_FLAG_COLUMNS`, `_usage_unknown_flag_suffix`, `SessionSchemaMixin._ensure_trigram_fts_schema`
- `hermes_state_sessions.py` (lane 44): `SessionSessionsMixin.ARCHIVE_END_REASON`, `SessionSessionsMixin._unarchive_lineage_rows`, `SessionSessionsMixin._archive_lineage_rows`
- `hermes_state_titles.py` (lane 44): `SessionTitlesMixin.set_auto_title_if_empty`
- `hermes_state_usage.py` (lane 44): `_USAGE_UNKNOWN_FLAGS`, `_LAST_TURN_FLAGS`, `_LAST_TURN_COUNTERS`, `SessionUsageMixin._token_guard_is_noop`
- `tools/approval.py` (lane 13): `_gate_bypassed`
- `tools/bot_desktop/browser.py` (lane 17): `_launched_by_session`
- `tools/browser_session_lifecycle.py` (lane 17): `_builtin_lifecycle`, `_cleanup_builtin_profile`
- `tools/environments/base.py` (lane 37): `shell_scope`, `envs_with_live_foreground`, `BaseEnvironment._scoped_snapshot_path`
- `tools/environments/local.py` (lane 37): `_scrub_delegated_child_kanban_env`
- `tools/file_state.py` (lane 15): `_cross_process_enabled`, `_lock_roots`, `_lock_order_key`, `_lock_files_for`, `_lock_file_for`, `_PROC_START`, `_publish_writer`, `_foreign_writer`, `_foreign_writer_in`, `_forget_published`, `FileStateRegistry._sibling_conflict`
- `tools/mcp_tool.py` (lane 48): `_HTTP_INFLIGHT_PROBE_INTERVAL`, `_HTTP_INFLIGHT_PROBE_TIMEOUT`
- `tools/mcp_tool_handlers.py` (lane 48): `_RESEND_OUTCOME_UNCERTAIN_MSG`, `_resend_session_rejected_write`
- `tools/mcp_tool_health.py` (lane 48): `MCPServerHealthMixin._watch_http_session`
- `tools/openrouter_client.py` (lane 49): `_current_key`
- `tools/process_registry.py` (lane 27): `_process_output_dir`, `_DRAIN_MAX_BYTES`, `_DRAIN_DEADLINE_SECONDS`, `ProcessSession.stdout_closed`, `ProcessSession._replay_completion`, `_terminal_wait_limit`, `_executor_deadline`, `_wait_auto_notify_opted_in`, `ProcessRegistry._file_reader_loop`, `ProcessRegistry._load_durable_output`, `ProcessRegistry._read_durable_exit_code`, `ProcessRegistry._pty_exit_status`, `ProcessRegistry._discard_durable_files`
- `tools/self_repo_guard.py` (lane 13): `_scratch_dir_hint`
- `tools/tool_result_storage.py` (lane 45): `_host_spill_unreachable_reason`, `_inline_head_tail`
- `tools/url_safety.py` (lane 13): `SENSITIVE_QUERY_PARAM_NAMES`
- `tools/write_approval.py` (lane 13): `_create_preview`

(14 more in the Weixin adapter, which R3-4 drops.)

`tools/environments/delegated_child_qos.py` is a fork-only file in a folder that upstream turned into a stub package. It must move to `terminal_backends/` (lane 37), or it cannot be imported.

## Method per conflict class

The `kinds` counts in the manifest tell you the shape of each file's hunks. Get the base text with `git checkout --conflict=diff3 -- <file>` before you start on it.

| Class | Rule |
|---|---|
| add (both sides added, base empty) | Usually keep both. Then search the whole file for each name you kept: git can leave a second copy outside the markers. |
| udel (upstream removed it, fork kept or changed it) | Find the upstream commit and why. Subject gone: drop it. Code moved: carry the fork change to the new place. |
| fdel (fork removed it, upstream kept or changed it) | Find the fork commit. A deliberate fork removal stays removed. |
| sem (both changed the same text) | Read both histories. Upstream's structure wins and the fork behaviour is put back into it. Never pick a side blind. |
| UD, DU, AA, AU files | The manifest `notes` say where the logic went and what is proposed. |
| Tests | Keep the union. Drop a fork test only when its subject is gone, and name the replacement in your ledger. |
| Workflows | Upstream's structure where it folded or moved jobs (R3-9), with the fork's runner labels, merge_group and slicing. No `blacksmith` label and no upstream larger-runner label. |

**Upstream removed tests in bulk** on the target's last day ("remove low-value tests"). 138 of the conflicted test files are touched by it. A fork-added or fork-changed case stays. A case the fork never changed goes, as upstream decided.

Upstream copies of a fork feature are canonical (doctrine D2): start from theirs and re-apply only the real fork deltas.

A space-ignoring merge is never allowed. It drops one side and looks clean.

The linter recipe from slice 2 is gone: it changes 1,980 hunks into 1,983 here.

## Testing in a half-merged tree

Your clone still has conflict markers in every other lane's files, so nothing imports. After resolving your own files, fill the rest with upstream's side. Save this as `scaffold.sh` outside the tree and run it with your lane number:

    git fetch https://github.com/ANG-Ventures/hermes-agent.git parity/s3/lane-00-prepass
    bash /path/to/scaffold.sh NN
    uv tool run uv@0.13.5 sync --locked --extra all --group dev --python 3.14

    # scaffold.sh NN: fill every file you do not own, so that your files can be imported and tested.
    # Run it in the root of your own staged merge, after your files are resolved. Never commit the result.
    set -eu
    git show FETCH_HEAD:docs/sync/review/LANES-20261222-s3.json > "$(git rev-parse --git-dir)/lanes.json"
    LANE="$1" python3 - <<'PY'
    import json, os, subprocess
    def g(*a):
        return subprocess.run(["git", *a], check=True, capture_output=True).stdout
    m = json.load(open(os.path.join(g("rev-parse", "--git-dir").decode().strip(), "lanes.json")))
    mine = set(next(l for l in m["lanes"] if l["lane"] == os.environ["LANE"])["files"])
    pre, stages = m["lane_00"], {}
    for row in g("ls-files", "-u", "-z").decode().split("\0"):
        if row:
            meta, path = row.split("\t", 1)
            stages.setdefault(path, set()).add(meta.split()[2])
    for path, st in stages.items():
        if path in mine:
            continue
        if path in pre["resolved"]:
            blob = g("show", "FETCH_HEAD:" + path)
        elif {"2", "3"} <= st:
            blob = g("show", ":3:" + path)      # upstream's side
        elif st == {"2"}:
            blob = g("show", ":2:" + path)      # fork file in a folder upstream renamed
        else:
            if os.path.exists(path):
                os.remove(path)                 # deleted on one side
            continue
        open(path, "wb").write(blob)
    # Three stand-ins. Without them about 580 modules fail to import. Skipped where the real fix is there.
    def patch(path, have, old, new):
        s = open(path, encoding="utf-8").read()
        if have not in s:
            open(path, "w", encoding="utf-8").write(s.replace(old, old + new, 1) if old else s + new)
    patch("gateway/shutdown_watchdog.py", "DEFAULT_LIVENESS_STARVATION_LOAD_FACTOR", "",
          "\nDEFAULT_LIVENESS_STARVATION_LOAD_FACTOR, DEFAULT_LIVENESS_STARVATION_MAX_HOLD_S = 2.0, 900.0\n")
    line = "from hermes_cli.auth_plugin_providers import HomeScopedRegistry  # mirrored rows are read per home\n"
    patch("hermes_cli/auth.py", "insert_after", line,
          "HomeScopedRegistry.insert_after = lambda self, after, row: self.__setitem__(row.id, row)\n")
    path = "tui_gateway/contracts/registry.py"
    s = open(path, encoding="utf-8").read()
    open(path, "w", encoding="utf-8").write(
        s.replace("_declare(CANONICAL_NAMESPACES, entry)", "_declare(CANONICAL_NAMESPACES, entry, sys._getframe(1).f_globals)"))
    print("scaffold ready:", len(set(stages) - mine), "files filled")
    PY

I ran this script in a fresh clone with every file on upstream's side and imported 3,570 modules one by one: 32 failed. Most of those are fork names that another lane still has to restore. I ran no test file, so the test side is unproven.

If `uv` is not on your PATH, look for a copy under `~/.hermes-worker/tools/uv-*/uv` (gpu-box has 0.12.3 there, and it ran the command above). Do not install uv into the host's own bin folder.

Copy your resolved files out BEFORE you run the scaffold, and commit only from that copy. A red test can mean "another lane's file is on upstream's side here". Check which file the failing name belongs to. If it is not yours, record the test in your ledger as `BLOCKED-BY lane NN` and go on. `tests/conftest.py` is upstream's in the scaffold too.

## Per-file checks before you push

1. No conflict markers left. Python compiles. JSON, YAML and TOML parse.
2. Compare function names against both sides. Every fork-only and upstream-only name is present or explained in your ledger.
3. Every row of your `moved_functions` is answered: carried to which place, or dropped and why. There are 307 in all; 171 have the same name somewhere else. The match is by name only, so read the code.
4. Every name under `fork_names_clean_files_import_from_your_files` (505 in all) still exists, or you wrote a FOLLOWUP for each caller.
5. Every `call_signature_breaks` row still fits.
6. Every registry feature your lane lists is named in the ledger, with how it survived.
7. The test files you ran, with their result.

## Rulings made for slice 3

- **R3-1 Session store.** Fork behaviour goes into `persistence/`: the 85 fork-changed functions, the arguments `row_ids_out`, `static_prefix_len` and `require_user_role`, and half-turn undo and redo with the restore operation of card t_08ccd3b7. Fork callers may keep importing `hermes_state.py` in this slice. Lanes 23, 44, 08, 07 split it by function family. Each answers "where did the logic move" function by function and runs the store's test files.
- **R3-2 Config migrations 53 to 61.** Take the migration code as written. Keep the fork's values: `clarify_timeout` 3600, the delegation iteration cap, the fork's `goals.max_turns`, `plugins.auto_apply` off. Language servers are restored at rollout on the 17 profiles that use them. Each kept value gets a test of the default it reads when unset. All other changed defaults follow R6.
- **R3-3 Google plugin.** Take upstream's merged `google` provider plugin. The fork's `google-ai-ultra` keeps its name and wins the registration. If both cannot register, the solstice half stays unregistered. One test proves which provider answers to the name.
- **R3-4 Accepted removals and moves:** ByteRover and RetainDB memory; Google Meet and the Teams pipeline; Yuanbao, Feishu, QQ, WeCom, Weixin and DingTalk; the in-tree MCP catalog; the CJK search tokenizer. Fork edits in the platforms are dropped unless the lane finds a fleet config that uses one; name what you checked. The in-process ACP server: lane 43 says what replaces it and proves a coding session still starts. If nothing replaces it, keep the fork's and say so.
- **R3-5 Stop.** A messaging stop ends the running turn and leaves background units and background processes running, including those that earlier turns started. Upstream's wider stop (dccbdaf9263) is not taken. Test it.
- **R3-6 Kanban.** The fork's deferred and until parking owns the wake. Upstream's deadline wake (c7ec353126c) must not make a second one: one card event, one turn, judged by the fork's wake-contract canary. Workers keep the fork's launch. Upstream's `-P` start, PID registration and memory limits are taken where they do not change who launches.
- **R3-7 Module splits.** Base on upstream's new layout and re-apply the fork's deltas there. Never keep an old path alive beside the new one. Prove every fork-only tool and toolset name at its new location, and list where each is registered.
- **R3-8 Browser.** The fork's built-in browser tools stay as fork-only modules, repointed to upstream's `browser/` package. The vault tool takes upstream's rewritten fill checks with the fork's vault and card-masking guards re-applied. Lanes 17 and 01.
- **R3-9 Build and docs.** pnpm, `apps/docs` and the folded workflow job are upstream's. R5 applies to the folded job.
- **R3-10 Verification lane** (50) owns the clean-merged product files that import a module that is gone, and the registry rows whose files merged clean with upstream changes. Each gets "still works, proved by <test>" or a fix.
- **R3-11 Base.** The candidate keeps the frozen parents and is merged with the moved branch at the end. The verification lane takes its row list from the 240-row registry file on fork main.

One reading of mine: R3-10 gives all broken importers to the verification lane, while R3-7 and R3-8 give delegation and browser to their own groups. I followed the narrower ruling, so 7 fork delegation modules are in lane 49 and 11 browser modules in lane 17. The verification lane has the other 18 and re-runs the check over all of them on the assembled tree.

## Rulings carried from slice 2 (do not ask again)

General:

- R1 The fork keeps its built-in browser tools; upstream's replacement comes in switched off, and an unset `browser.backend` means the built-in tools. The setup picker can still install the agent-browser CLI, and its package recipe stays.
- R2 Spotify is upstream's catalog plugin.
- R3 Deletions accepted: Copilot providers, Langfuse, the bundled MCP server, holographic memory, Singularity, OpenClaw import.
- R5 CI runner labels are ours. No Blacksmith label, no hosted larger label. The 13 workflows on literal hosted labels keep that exact value. Upstream's Blacksmith-published checkout action stays, always pinned to a 40-character sha.
- R6 An upstream default that changed without a migration keeps the fork's current value.

Gateway and turns:

- Messages that arrive during a turn behave exactly as on the fork: queue verbs, hold, steer, person-first order, restart spool, acknowledgement text. The mechanism is `gateway.chat_queue_in_process`, on when unset. Local and API sessions use upstream's session authority.
- Labelled wakes (kanban, goal, loop) stay on the fork's adapter path and out of upstream's durable queue.
- A chat message that arrives after shutdown began is queued, spooled and answered once after the restart.
- Gateway stop and restart refuse without a terminal while work is live, unless `--yes` or `--interrupt`: upstream's.
- `sessions.auto_prune` stays True, and upstream's low-disk question never fires.
- A background result pinned to a delegate child goes to the human session that owns it. An undeliverable result is parked after 30 minutes by elapsed time, not by count.
- A 402 usage-window answer falls back to the next model. `data_policy_denied` ends the turn.
- The hygiene agent is built on a worker thread (hermes-agent 1236), in upstream's file locations.

Kanban, cron, delegation, terminal:

- Kanban workers keep the fork's launch and its environment (placement, browser lease, capability modes).
- `worktrees.archive_dirty` stays off, also where the config cannot be read.
- `delegation.gateway_mode` stays background. `terminal.process_wait_auto_notify` stays off when unset.
- `terminal.persistent_shell` works for ssh, and local persistence is on: upstream's.
- `spawn_local` accepts both `durable_output` and `restore_login_path`.
- A cron tick with no ready gateway holds agent jobs. A one-shot missed by more than two minutes keeps the fork's 6 hour late fire. A capped run is booked as capped.

Agent, models, tools, CLI:

- Images per request, the 60-character limit on edited skill descriptions, and signed-thinking replay (MiniMax, Bedrock, Vertex, Foundry, in-flight tool loop): upstream's. The fork's flagged relays keep their own window.
- `memory.prefetch_spill_enabled` stays True. The silent default model stays `z-ai/glm-5.2`, also in the generated catalog.
- The nine config defaults in lane 12's slice 2 table stay at the fork's values.
- Half-turn undo and redo work in the classic CLI. That fix is in this slice's base.

CI and build:

- `catalog-tests`, `remote-backends`, `blob-size-check` and `prompt-surface-diff` are start-by-hand only and stay out of `ci.yaml`. The detached-spawn and config-reader lints are report-only. `HERMES_TEST_FORKSERVER` stays unset.
- The uv `exclude-newer` window is upstream's 3 days for this campaign.

## Rulings carried from slice 1

1. Desktop subtree: upstream's, wholesale. Desktop CI on the fork stays off.
2. Optional upstream features stay off. A fault they cause is fixed and reported in one line.
3. honcho, openviking, supermemory and the bundled tirith scanner: upstream's deletions accepted. Home Assistant: upstream's catalog plugin. mem0: the fork provider stays whole.
4. Phone numbers pass unmasked on the memory hand-off. Keys stay masked.
5. The fork keeps restart drain (180), `compression.hygiene_hard_message_limit` (400), `compression.hygiene_timeout_seconds` (None), the curator ages (60 and 120), the delegation iteration cap, `goals.max_turns` 20 and `plugins.auto_apply` off. Upstream's default is taken for the prompt cache lifetime.
6. Kanban: the database pin outranks an explicit board. Goal mode retries an unreachable judge, then blocks. The board table offers only moves the fork server accepts.
7. A fallback with the same model name keeps the cached agent. The two-second stale-result grace stays out of the hang path. The turn lease lives on while the state database is locked and a lock-free read still names this holder.
8. Background review: a profile's own skills follow upstream; manifest-listed and shared skills outside the curator scope refuse the write.
9. The review-label gate stays. Upgrade shards start on a pull request only for the fork's narrow path list. Upstream's code-health job must not block.
10. Signed thinking on direct Anthropic, Sonnet 5.5 with reasoning off, and screenshot routing for a model not known to accept images: upstream's.
11. Gateway service-definition ownership takes upstream's shape.
12. The fork's lint rules stay for fork-only files. No mass reformat.
13. The send tool entry in the fork's `messaging` toolset may go; it is deliberately not a model tool.
14. The footer command is upstream's handler plus the fork's rule not to write when nothing changes.
15. Upstream release tags are pushed to the fork when the slice lands.

The slice 1 ruling that keeps `solstice` out is replaced by R3-3.

## Names that vanish with no conflict

**Toolsets** (lane 45). The code is now `tools/toolsets.py`; the root file is a stub. Upstream's file lacks all of these fork names:

- In `_HERMES_CORE_TOOLS`: `browser_back`, `browser_click`, `browser_console`, `browser_get_images`, `browser_lease_release`, `browser_navigate`, `browser_press`, `browser_scroll`, `browser_snapshot`, `browser_type`, `browser_vault_enter_code`, `browser_vault_fill`, `browser_vault_list`, `browser_vault_save_login`, `browser_vault_unlock`, `browser_vision`, `kanban_attachment_read`, `mem0_remember`, `session_model`, `skill_search`. The fork removed one: `browser_vault`.
- Toolsets: `file_read`, `skills_read`, `messaging`, `moa`, `session_model`.
- In the `skills` toolset: `skill_search`.

Prove them from the registry at run time, not by search.

**Kanban split.** No fork name is missing from the staged kanban files today (7,369 checked). They are at risk only if a lane takes upstream's side, so check them again on your result.

The whole tree: every fork-only function, class and module-level name still appears somewhere in the staged tree. Conflict markers still hold both sides, so this only proves that git itself dropped nothing.

## Broken by the merge with no conflict

Files that merged clean and use a module or name that is gone. The bracket says where upstream's own forwarding table (`hermes_agent/compat/moves.py`) sends it; "no forwarding entry" means the import fails. Repoint all of them (R3-7), also where forwarding would work.

- lane 17: `tools/browser_camofox.py` uses `tools.browser_session_cdp` (browser.session_cdp)
- lane 17: `tools/browser_lease.py` uses `tools.environments.streams` (terminal_backends.streams)
- lane 17: `tools/browser_tool.py` uses `tools.bot_desktop.runtime.desktop_env` (bots.desktop.runtime.desktop_env), `tools.bot_desktop.runtime.published_env` (bots.desktop.runtime.published_env)
- lane 17: `tools/browser_tool_cdp.py` uses `tools.browser_session_cdp` (browser.session_cdp), `tools.browser_supervisor_dialogs` (no forwarding entry)
- lane 17: `tools/browser_tool_cloud.py` uses `tools.terminal_scope.terminal_env` (terminal_backends.terminal_scope.terminal_env)
- lane 17: `tools/browser_tool_lifecycle.py` uses `tools.browser_lightpanda` (no forwarding entry)
- lane 17: `tools/browser_tool_real_profile.py` uses `tools.browser_lightpanda` (no forwarding entry)
- lane 17: `tools/browser_tool_session.py` uses `tools.bot_desktop.runtime.ensure_started_for_tool` (bots.desktop.runtime.ensure_started_for_tool), `tools.bot_desktop.runtime.published_env` (bots.desktop.runtime.published_env), `tools.browser_lightpanda` (no forwarding entry), `tools.environments.streams` (terminal_backends.streams), `tools.interrupt` (tools.context)
- lane 17: `tools/browser_tool_snapshot.py` uses `tools.spill_safety` (no forwarding entry)
- lane 49: `tools/async_delegation_kanban.py` uses `tools.async_delegation` (agent.subagents.background), `tools.delegate_tool_config` (agent.subagents.config), `tools.file_state` (no forwarding entry)
- lane 49: `tools/delegate_detached.py` uses `tools.delegate_tool_registry` (agent.subagents.registry), `tools.delegate_tool` (agent.subagents.spawn), `tools.file_state` (no forwarding entry)
- lane 49: `tools/delegate_pool_placement.py` uses `tools.delegate_tool_config` (agent.subagents.config), `tools.terminal_scope.TerminalPolicyRefusal` (terminal_backends.terminal_scope.TerminalPolicyRefusal), `tools.terminal_scope.get_terminal_scope` (terminal_backends.terminal_scope.get_terminal_scope), `tools.terminal_scope.reset_terminal_scope` (terminal_backends.terminal_scope.reset_terminal_scope), `tools.terminal_scope.set_terminal_scope` (terminal_backends.terminal_scope.set_terminal_scope)
- lane 49: `tools/delegate_tool_admission.py` uses `tools.async_delegation` (agent.subagents.background), `tools.delegate_tool` (agent.subagents.spawn), `tools.delegation_live_log` (agent.subagents.live_log)
- lane 49: `tools/delegate_tool_fork.py` uses `tools.delegate_tool_child_run` (no forwarding entry), `tools.delegate_tool_progress` (no forwarding entry)
- lane 49: `tools/delegate_tool_routing.py` uses `tools.delegate_tool_config` (agent.subagents.config)
- lane 49: `tools/delegation_unit_worker.py` uses `tools.async_delegation` (agent.subagents.background), `tools.delegate_tool` (agent.subagents.spawn), `tools.file_state` (no forwarding entry)
- lane 50: `agent/codex_owner.py` uses `agent.credential_pool._upsert_entry` (no forwarding entry)
- lane 50: `agent/home_deletion_guard.py` uses `tools.shell_heredoc` (no forwarding entry)
- lane 50: `agent/route_snapshot.py` uses `tools.delegate_tool_config` (agent.subagents.config)
- lane 50: `docs/boomerang-v2/evidence/qa-output/inv1_probe.py` uses `tools.delegate_tool` (agent.subagents.spawn)
- lane 50: `evals/gateway_status_render/inflight_delegate_canary.py` uses `tools.delegate_tool_child_run` (no forwarding entry)
- lane 50: `gateway/admitted_completion_sweep.py` uses `tools.async_delegation` (agent.subagents.background)
- lane 50: `gateway/kanban_boomerang_wake.py` uses `tools.delegate_tool_child_run` (no forwarding entry), `tools.delegate_tool_registry` (agent.subagents.registry), `tools.delegate_tool` (agent.subagents.spawn)
- lane 50: `gateway/kanban_wake_child_route.py` uses `tools.delegate_tool_config` (agent.subagents.config)
- lane 50: `hermes_cli/kanban_headroom.py` uses `tools.environments.ssh` (terminal_backends.ssh)
- lane 50: `hermes_cli/kanban_home_move.py` uses `tools.send_message_tool` (gateway.outbound.send)
- lane 50: `hermes_cli/kanban_worker_hosts.py` uses `tools.environments.ssh` (terminal_backends.ssh)
- lane 50: `hermes_cli/kanban_worker_ident_probe.py` uses `tools.environments.remote_common` (terminal_backends.remote_common), `tools.environments.ssh` (terminal_backends.ssh)
- lane 50: `persistence/sqlite/_state/lockowners.py` uses `hermes_state_holders` (no forwarding entry)
- lane 50: `plugins/memory/mem0/__init__.py` uses `tools.daemon_pool.DaemonThreadPoolExecutor` (agent.daemon_pool.DaemonThreadPoolExecutor)
- lane 50: `plugins/memory/mem0/rerank_guard.py` uses `tools.send_message_tool` (gateway.outbound.send)
- lane 50: `tools/dev_probes/boomerang_v2_p2_live.py` uses `tools.delegate_tool` (agent.subagents.spawn)
- lane 50: `tools/file_operations_lint_shell.py` uses `tools.file_operations_common` (tools.builtin.files.models)
- lane 50: `tools/mixture_of_agents_tool.py` uses `tools.openrouter_client` (no forwarding entry)

About 190 test files have the same fault. They are listed per lane under `broken_test_importers`. Lane 49 has 74 of them.

Calls that no longer fit the function they reach. The first group is broken whatever the lanes do; the others break if the lane takes upstream's signature:

- lane 12: gateway/kanban_wake_defer.py:527 calls gateway/wake.py::deliver_wake: unknown keyword wake_kind
- lane 12: gateway/kanban_wake_defer.py:517 calls gateway/wake.py::deliver_wake: unknown keyword wake_kind,metadata
- lane 12: gateway/run_inbound_unauthorized.py:107 calls gateway/warning_notifications.py::present_notification: unknown keyword chat_id,thread_id
- lane 20: hermes_cli/provider_catalog.py:87 calls hermes_cli/models_catalog_static.py::listed_canonical_providers: too many positional
- lane 21: hermes_cli/kanban_host_capabilities.py:1026 calls hermes_cli/kanban_db.py::block_task: unknown keyword require_unclaimed_ready
- lane 21: hermes_cli/kanban_linear_intake.py:440 calls hermes_cli/kanban_db.py::create_task: unknown keyword no_worker,boomerang_wake,_fixed_id,_native_intake_grant
- lane 21: hermes_cli/kanban_mirror_sender.py:365 calls hermes_cli/kanban_db_connect.py::connect: unknown keyword readonly
- lane 21: hermes_cli/kanban_placement_block.py:332 calls hermes_cli/kanban_db.py::unblock_task: unknown keyword comment
- lane 21: hermes_cli/kanban_placement_block.py:383 calls hermes_cli/kanban_db.py::unblock_task: unknown keyword comment
- lane 21: hermes_cli/kanban_placement_failfast.py:206 calls hermes_cli/kanban_db.py::block_task: unknown keyword loop_breaker
- lane 21: hermes_cli/kanban_placement_failfast.py:228 calls hermes_cli/kanban_db.py::block_task: unknown keyword loop_breaker
- lane 21: hermes_cli/kanban_priority_door.py:402 calls hermes_cli/kanban_db.py::block_task: unknown keyword require_unclaimed_ready
- lane 21: hermes_cli/kanban_review_handoff.py:31 calls hermes_cli/kanban_db.py::_append_event: unknown keyword _status_after
- lane 21: hermes_cli/kanban_swarm.py:198 calls hermes_cli/kanban_db.py::create_task: unknown keyword no_worker
- lane 21: hermes_cli/kanban_unknown_pin.py:66 calls hermes_cli/kanban_db.py::block_task: unknown keyword require_unclaimed_ready
- lane 22: hermes_cli/web_routers/skills.py:497 calls tools/skill_manager_tool.py::_create_skill: unknown keyword justification
- lane 22: tools/skill_search.py:386 calls tools/skills_tool.py::find_all_skills: unknown keyword with_paths
- lane 32: gateway/run_adapters_recovery.py:801 calls gateway/run.py::_reconnect_backoff: too many positional
- lane 33: agent/fallback_wiring.py:470 calls agent/agent_runtime_helpers.py::restore_primary_runtime: unknown keyword _policy_decision,_failed_class
- lane 33: agent/model_slots.py:49 calls agent/agent_runtime_helpers.py::switch_model: unknown keyword persist_billing_route,persist_fallback
- lane 36: hermes_cli/kanban_worker_route.py:746 calls hermes_cli/model_switch.py::switch_model: unknown keyword probe_catalog
- lane 36: plugins/blackbox/store.py:1976 calls agent/usage_pricing.py::get_pricing_entry: unknown keyword at
- lane 36: plugins/blackbox/store.py:1977 calls agent/usage_pricing.py::get_pricing_entry: unknown keyword at
- lane 43: tui_gateway/contracts/registry.py:114 calls tui_gateway/contracts/registry.py::_declare: missing declarer
- lane 44: agent/runtime_session_store.py:711 calls persistence/authority/coordination.py::acquire_turn_lease_waiting: unknown keyword wait_notice_backoff,wait_notice_max_interval_seconds

The check is static. It covers direct calls and private methods with a unique name, not calls through objects.

## Changed defaults

I loaded the default config of all three trees and compared. No default was changed by both sides. Upstream changed these, and the fork still has the old value:

| Key | Fork and base | Upstream |
|---|---|---|
| _config_version | 52 | 61 |
| agent.clarify_timeout | 3600 | 90 |
| compression.codex_responses_native | false | "auto" |
| compression.prepare_ahead | false | true |
| delegation.max_iterations | 250 | null |
| goals.max_turns | 20 | 250 |
| lsp.enabled | true | false |
| lsp.install_strategy | "auto" | "manual" |
| moa.presets.default.reference_models | (list) | (list) |
| model_catalog.url | (list) | (list) |
| plugins.auto_apply | false | true |
| prompt_caching.cache_ttl | "5m" | "auto" |
| tools.tool_search.defer | (list) | (list) |
| tts.openai.voice | "alloy" | "" |
| voice.gpt_live.model | "gpt-live-1" | "" |
| voice.gpt_live.voice | "marin" | "cedar" |
| voice.voice_chat_mode | "chained" | "auto" |

By the rulings above, `prompt_caching.cache_ttl` takes upstream's value and `_config_version` follows the migrations. The others keep the fork's value (R3-2, R6). Lane 03 owns the file.

`model_catalog.url` is the odd one: upstream moved the file to a new address. Lane 03 checks that the old address still answers. If it does not, take the new one and say so.

New keys, no fork value to keep. Slice 1 ruling 2 applies: an optional feature stays off. `agent.audio_input_mode` "auto", `agent.codex_request_compression` true, `agent.offline_wait_minutes` 360, `agent.video_input_mode` "auto", `approvals.approvers` ["*"], `approvals.approvers_only` false, `approvals.shared_chat_always` true, `approvals.tools` {}, `compression.context_hard_ceiling_seconds` 0, `delegation.auto_resume` false, `delegation.auto_resume_deadline_minutes` 360, `delegation.max_resumable` 32, `delegation.resumable_ttl_hours` 48, `display.answer_wrap` "word", `display.program_resume` true, `display.program_status` true, `display.prompt_suggestions` true, `gateway.api_port` 0, `gateway.sessiondb_loop_guard` "off", `onboarding.step` null, `plugins.mcp_tools` {}, `privacy.private_account_usage` false, `prompt_caching.route_ttl_ceilings` {}, `runtime.disk_reserve_mb` 16, `security.redact_phone_numbers` true, `security.require_https_downloads` false, `skills.index_desc_limit` 60, `telegram.extra.plain_drafts` false, `terminal.ssh_passthrough_env` true, `terminal.ssh_sync_files` true, `webapp.isolate_listener` false, `worktree_min_free_gb` 2, `x_search.provider` null. Another 32 are voice and speech keys.

Look at four of them:

- `display.prompt_suggestions` true sends one more model request after a turn. It goes off.
- `agent.offline_wait_minutes` 360 keeps a turn waiting when the machine is offline. Check it against the fork's no-first-byte budget (rows 32 to 34).
- `security.redact_phone_numbers` true must not mask numbers on the memory hand-off (slice 1 ruling 4).
- Upstream's in-band restart now waits for idle with no time limit. The fork's 180 second drain stays (slice 1 ruling 5). Lane 12.

## Other known traps

1. **Runner labels.** The staged `.github` files still hold 90 lines with a Blacksmith `runs-on`, many in files that merged clean. Lanes 47 and 46 own them, the clean ones as `extra_edits`. Also search for `blacksmith-[0-9]`, because the label lint accepts some.
2. **New workflows that arrive with no conflict:** canary-e2e, catalog-core-imports, catalog-dead-repos, codeql, codeql-canaries, deploy-docs-vercel, desktop-deps-warm, desktop-perf, desktop-release-linux, desktop-release-publish, desktop-release-win32-bundle, docker-preview, install-e2e-macos-bundled, install-e2e-windows-bundled, language-packs-pin, plugin-catalog-review-relay, plugin-catalog-trusted-tier, repo-guards, sign-pm-inputs. As in slice 2: start-by-hand only, except repo-guards, the folded job of R3-9. The same two lanes have these files as `extra_edits`. The fork's `ci-local.yaml` still calls eleven workflows that upstream folded away.
3. **`tools/openrouter_client.py`** was deleted as unused. The fork's mixture tool imports it. See the note in lane 49.
4. **state.db** goes from schema 32 to 35. The fork's own schema changes must sit on top of that order. Lane 08.
5. **Wake headers.** Slice 2 found seven new upstream wake producers with no wake kind. Look for new ones in every gateway, cron and bots file you touch.
6. **Registry paths go stale.** `docs/sync/fork-features.json` names files that moved. No lane edits that file. Write a FOLLOWUP with the new path; the verification lane collects them.
7. **`scripts/move/`** is upstream's own tool for repointing imports after a move. It works from move commits. I did not try it on fork files.
8. **R3-1's "17 modify/delete files"** are the `hermes_state_*.py` files. `hermes_state.py` itself is a conflicted file with 14 more moved names, in lane 08.

## Assembly

Generated files are regenerated here, never merged by hand. Lane 00 took upstream's copies, so they lack the fork's fields until then.

    python scripts/gen_gateway_contracts.py
    python scripts/build_model_catalog.py
    python scripts/dump_desktop_slash_registry.py
    python scripts/dump_slash_exec_verdicts.py
    python scripts/gen_gateway_command_parity.py
    python scripts/gen_serve_handler_ledger.py
    python scripts/gen_plugin_api_docs.py
    python scripts/ci/prompt_surface.py          (read its help for the write mode)
    uv lock, with uv 0.13.5, then uv lock --check
    pnpm install --lockfile-only, after the package.json files are resolved
    HERMES_UPDATE_WIRE_SNAPSHOT=1 python -m pytest tests/agent/transports/test_provider_wire_snapshot.py   (then read the diff)

I have not run these. Then: compile everything, import every module, and run the broken-import and call-signature checks again.

## Lane table

Load is hunks plus fork-changed functions that must move. Ordered easy to hard. The four store lanes and lanes 27, 29, 37, 48 and 49 need the strongest workers.

| Lane | Name | Preferred host | Files | Hunks | Load | Moved functions | Extra files |
|---|---|---|---|---|---|---|---|
| 01 | browser-vault | ci-box | 4 | 33 | 33 | 0 | 0 |
| 02 | build-tests | gpu-box | 28 | 42 | 42 | 0 | 0 |
| 03 | cli-config | ci-box | 10 | 41 | 43 | 2 | 2 |
| 04 | gw-busy-inbound | msa2-1 | 7 | 42 | 43 | 1 | 0 |
| 05 | gw-slash | ci-box | 14 | 44 | 44 | 0 | 0 |
| 06 | subagent-background | gpu-box | 7 | 35 | 37 | 2 | 0 |
| 07 | store-admin | ci-box | 28 | 29 | 45 | 9 | 7 |
| 08 | store-front | msa2-2 | 10 | 15 | 43 | 22 | 2 |
| 09 | gw-runner | ci-box | 10 | 46 | 47 | 0 | 0 |
| 10 | cli-core | ace-media | 19 | 41 | 48 | 3 | 0 |
| 11 | cli-service | ci-box | 24 | 49 | 49 | 0 | 0 |
| 12 | gw-shutdown | msa2-3 | 16 | 49 | 49 | 0 | 0 |
| 13 | approval | ci-box | 14 | 29 | 50 | 16 | 9 |
| 14 | chat-completion | gpu-box | 15 | 51 | 52 | 1 | 1 |
| 15 | files | ci-box | 16 | 12 | 51 | 11 | 2 |
| 16 | media | msa2-4 | 20 | 50 | 52 | 2 | 0 |
| 17 | browser-core | ci-box | 13 | 17 | 34 | 14 | 17 |
| 18 | aux-client | gpu-box | 14 | 52 | 54 | 2 | 0 |
| 19 | cron-jobs | ci-box | 11 | 51 | 54 | 3 | 0 |
| 20 | providers | nas-fleet | 21 | 53 | 54 | 0 | 0 |
| 21 | kanban-db | ci-box | 15 | 53 | 55 | 2 | 2 |
| 22 | memory-skills | gpu-box | 24 | 53 | 55 | 2 | 0 |
| 23 | store-messages | ci-box | 11 | 6 | 56 | 29 | 7 |
| 24 | ci-scripts | ace-ai | 20 | 56 | 57 | 1 | 0 |
| 25 | docs | ci-box | 23 | 54 | 57 | 0 | 0 |
| 26 | kanban-dispatch | gpu-box | 17 | 53 | 57 | 3 | 1 |
| 27 | process-registry | ci-box | 5 | 13 | 57 | 19 | 3 |
| 28 | turn-context | msa2-1 | 11 | 55 | 57 | 2 | 0 |
| 29 | credpool-auth | ci-box | 12 | 18 | 57 | 26 | 4 |
| 30 | cron-scheduler | gpu-box | 18 | 57 | 58 | 1 | 0 |
| 31 | compression | ci-box | 21 | 59 | 59 | 0 | 0 |
| 32 | gw-run | msa2-2 | 17 | 58 | 59 | 1 | 0 |
| 33 | runtime-helpers | ci-box | 11 | 49 | 56 | 5 | 2 |
| 34 | gw-sessions | gpu-box | 20 | 58 | 60 | 2 | 0 |
| 35 | turn-recovery | ci-box | 13 | 58 | 60 | 2 | 1 |
| 36 | model-meta | msa2-3 | 17 | 60 | 63 | 3 | 0 |
| 37 | terminal | ci-box | 14 | 39 | 60 | 18 | 7 |
| 38 | turn-loop | gpu-box | 19 | 63 | 63 | 0 | 0 |
| 39 | gw-notify-goals | ci-box | 12 | 62 | 63 | 2 | 2 |
| 40 | discord-telegram | msa2-4 | 15 | 62 | 64 | 2 | 1 |
| 41 | gw-turn | ci-box | 9 | 62 | 64 | 2 | 1 |
| 42 | gw-platform-base | gpu-box | 21 | 53 | 62 | 20 | 0 |
| 43 | tui | ci-box | 32 | 60 | 64 | 3 | 3 |
| 44 | store-sessions | nas-fleet | 20 | 9 | 66 | 37 | 18 |
| 45 | tools-schemas | ci-box | 17 | 51 | 64 | 14 | 6 |
| 46 | ci-release | gpu-box | 20 | 67 | 67 | 0 | 12 |
| 47 | ci-checks | ci-box | 30 | 53 | 68 | 0 | 12 |
| 48 | mcp-hooks | gpu-box | 23 | 7 | 70 | 18 | 11 |
| 49 | subagent-spawn | ci-box | 14 | 44 | 48 | 5 | 8 |
| 50 | verification | gpu-box | 0 | 0 | 0 | 0 | 18 |

## Registry features touched in this slice

C = conflicted files, B = files changed by both sides that merged without a conflict, MOVED = files of the row that upstream moved. The rows are from the 84-row file on this slice's base. File names are in the manifest.

- row 0 [upstream-intended] C2 B1 MOVED0 lanes 40 42: Discord typing cadence, owner-matched stop and in-flight refresh survive adapter replacement without a tool-progress event
- row 1 [fork-permanent] C33 B17 MOVED0 lanes 09 12 32 39 41 42: wake headers name their kind from producer metadata: '🔔 kanban wake · review · t_X', '🔔 goal wake · check-in 1/3', loop/delegation/process/restart/watcher/heartbeat/webhook; the card id comes only from card_id metadata, never the wake text
- row 2 [upstream-intended] C5 B3 MOVED6 lanes 06 27 39: delegated process completion preserves human route and execution ownership
- row 3 [upstream-intended] C36 B9 MOVED0 lanes 04 09 12 14 32 34 39 40 41: chat model pins and cross-session reply mismatch announcements
- row 4 [absorbed] C3 B0 MOVED5 lanes 13 34: cron-subagent approval gate reads ContextVar not raw env
- row 5 [fork-permanent] C24 B5 MOVED0 lanes 04 09 12 32 39 41: systemd restart exits 0, darwin/launchd exits 75
- row 6 [upstream-intended] C24 B5 MOVED0 lanes 04 09 12 32 39 41: hygiene compaction announces in-chat on success
- row 7 [fork-permanent] C2 B0 MOVED1 lanes 42 45: messaging + moa toolsets present
- row 8 [absorbed] C2 B1 MOVED0 lanes 40: telegram polling never drops pending updates on recovery
- row 16 [absorbed] C1 B1 MOVED0 lanes 43: compute-host turn isolation (supervisor, delta/control protocol, synthetic heavy turn, AC-4 certify harness)
- row 17 [fork-permanent] C27 B6 MOVED0 lanes 04 05 09 10 12 32 39 41: slash commands /undo and /redo (half-turn rewind with redo branch)
- row 18 [fork-permanent] C28 B7 MOVED0 lanes 04 05 09 10 12 32 39 40 41: slash command /branch (alias /fork) incl. Discord context-inheriting thread spawn
- row 19 [fork-permanent] C27 B7 MOVED0 lanes 04 05 09 12 32 39 40 41: slash command /merge (fold a branch summary into its parent session)
- row 20 [fork-permanent] C26 B6 MOVED0 lanes 04 05 09 12 32 39 41: slash command /fast (OpenAI Priority Processing / Anthropic Fast Mode toggle)
- row 21 [absorbed] C1 B1 MOVED0 lanes 40: discord free-response channels: scalar coercion + quoted-bot-mention exemption
- row 22 [upstream-intended] C1 B0 MOVED0 lanes 40: telegram intake sentinel makes silent inbound update drops visible
- row 23 [upstream-intended] C1 B0 MOVED0 lanes 30: cron refuses provably cross-vendor model/provider pairs at create/update time
- row 24 [upstream-intended] C0 B1 MOVED0 lanes none: test hygiene: evict MagicMock telegram modules before the real-PTB polling suite
- row 25 [upstream-intended] C7 B0 MOVED0 lanes 09 41: gateway runtime footer fork fields: provider_model, context_full, reasoning
- row 26 [upstream-intended] C32 B6 MOVED0 lanes 04 05 09 12 14 32 33 39 41: model/provider transitions announce once on the originating chat surface
- row 27 [upstream-intended] C28 B6 MOVED0 lanes 04 09 12 14 32 33 39 41: reasoning-effort-only changes announce with symmetric before/after identity
- row 28 [upstream-intended] C4 B0 MOVED0 lanes 14 33 35 38: Claude Code CLI subscription usage caps classify as a quota, not a transport fault
- row 29 [upstream-intended] C4 B1 MOVED0 lanes 20 36: model-provider plugin discovery never runs at import (lazy _PROVIDER_PREFIXES / URL map / CANONICAL_PROVIDERS / _PROVIDER_LABELS / _KNOWN_PROVIDER_NAMES)
- row 30 [upstream-intended] C11 B7 MOVED0 lanes 20 29 36: provider-registry generation seam (hermes_cli/provider_seam.py): the nine provider-registry containers are copy-on-write facades, and refresh() triggers run before provider recognition (registry-pins v0.2 hot registration)
- row 31 [fork-permanent] C2 B0 MOVED0 lanes 43: gateway contracts accept the fork warm-client wire (session.create cache_scope, prompt.submit room) — frozen from pipecat-house-voice
- row 32 [upstream-intended] C7 B0 MOVED0 lanes 03 14 28 35: per-turn no-first-byte wall budget across the fallback chain (#1890 933500a32)
- row 33 [fork-permanent] C1 B0 MOVED0 lanes 35: relay deploy-drain sleep is credited against the no-first-byte wall budget (#1894 d4f54eae5)
- row 34 [upstream-intended] C1 B0 MOVED0 lanes 14: same-model wall-budget skip removed; budget cut carries lane/elapsed_s/pool_headers and banner class no_first_byte_budget (#1920 9c3d78e1f)
- row 36 [fork-permanent] C1 B0 MOVED0 lanes 35: confirmed long relay quota exhaustion advances the native fallback chain instead of sleeping (#1979 4c80b2a9b)
- row 37 [fork-permanent] C3 B1 MOVED0 lanes 12: kanban notify_suppress: withhold the home session's own close echo, incl. Discord threads (t_4c7da648 #1901, t_d654c294)
- row 38 [fork-permanent] C3 B1 MOVED0 lanes 12: kanban owner-wake: kanban events give the owning operator session a turn; one wake per event with the notifier (t_1ae0c35b, t_b1d26df7)
- row 39 [fork-permanent] C9 B1 MOVED0 lanes 09 12 41: kanban-wake-contract: one kanban event -> exactly N owner turns across notifier + owner-wake + notify_suppress (t_0ea2883c; #1901, #2019, #2021)
- row 40 [upstream-intended] C2 B0 MOVED0 lanes 14 38: HTTP-200 refusal floor: banner + route-changes log name the seat, route, and Anthropic stop_details category/explanation (t_5d79bfea, t_a123064d)
- row 41 [upstream-intended] C6 B1 MOVED1 lanes 03 20 49: delegation fallback_providers: auto / pinned-child chain contract
- row 42 [upstream-intended] C10 B2 MOVED1 lanes 03 09 41: internal-turn silence: a long reply beside a NO_REPLY line is delivered, not swallowed
- row 43 [upstream-intended] C3 B0 MOVED0 lanes 32 42: whatsapp opt-in gate: a display/behaviour key in whatsapp: never auto-enables the adapter; a dead writer's platforms entries are dropped on every status write (t_83ff59d4)
- row 44 [fork-permanent] C2 B0 MOVED0 lanes 36: model-switch registry pins: inline provider-PROFILE aliases switch to their profile; the picker binds ONE provider_seam snapshot per listing
- row 45 [upstream-intended] C3 B0 MOVED0 lanes 09 28: gateway persists the inbound platform_message_id on the user row (restart backfill / re-delivery dedupe authority)
- row 46 [fork-permanent] C1 B0 MOVED0 lanes 09: resume-pending guidance consumes the boot scheduler's per-session disposition (auto/always resumes continue, in-flight tool calls named)
- row 47 [fork-permanent] C1 B0 MOVED0 lanes 26: kanban PR acceptance gate: the human review lane (`human` / `human:<name>`) reads with the ambient login, never as a profile
- row 48 [upstream-intended] C4 B1 MOVED0 lanes 04: /queue verbs on every surface + /stop holds the queue + /queue run release + bare `rm` lists / `rm all` clears
- row 49 [fork-permanent] C2 B0 MOVED0 lanes 14 35: fallback banner: one cause record per failover, a timer never becomes the cause; relay seat/route/quota window carried onto every failover row (t_94a2b0e4)
- row 50 [fork-permanent] C2 B4 MOVED0 lanes 05: Fork slash shortcuts: /s -> /stop, /st -> /steer, /m -> /model, /r -> /reasoning (plus /q -> /queue) as registry aliases
- row 51 [fork-permanent] C9 B0 MOVED1 lanes 03 09 39 41: /goal continuation re-fires only after a turn that changed state (write-class tool call) or a human message; read-only/no-tool wakes leave the next nudge to the idle check-in (t_c4ac59ae)
- row 52 [fork-permanent] C5 B0 MOVED0 lanes 04 32: turn-lease flush window: an inbound while the previous turn still holds the turn lease (slot released, persist/deliver running) is queued, not dispatched; stale holder = invalidated, not superseded; a lease rejection holds the prompts queued behind it (t_d659b247)
- row 53 [upstream-intended] C1 B0 MOVED0 lanes 33: idle-TTL-evicted AIAgent closes its per-agent LCM context-engine clone (release_clients/close -> _shutdown_context_engine)
- row 54 [fork-permanent] C2 B0 MOVED0 lanes 28: LCM MessageStore.close() is mutually exclusive with every connection use (typed StoreClosed after close), and an AIAgent's context-engine shutdown requested mid-turn is deferred to the end of that turn
- row 55 [upstream-intended] C24 B5 MOVED19 lanes 07 08 23 44: SessionDB periodic PASSIVE WAL checkpoint runs on its own connection, off SessionDB._lock
- row 56 [upstream-intended] C1 B0 MOVED0 lanes 19: cron claim heartbeats and fire_claim_fence ownership check run off _jobs_lock (sqlite mode)
- row 57 [upstream-intended] C2 B0 MOVED0 lanes 05 39: gateway GoalManager/LoopManager construction and get_meta never run on the event loop (executor hops in async defs)
- row 58 [upstream-intended] C1 B0 MOVED0 lanes 30: cron preflight caches primary-home profile_routes on the config files' stat signature
- row 59 [upstream-intended] C0 B2 MOVED0 lanes none: gateway_health._safe_profile caches the active profile name per home key (no realpath per heartbeat)
- row 60 [upstream-intended] C1 B0 MOVED0 lanes 02: global LogRecord factory resolves the hermes home once per raw path (lru_cache), not per log record
- row 61 [upstream-intended] C2 B2 MOVED0 lanes 40 42: Discord admission reuses one process-wide PairingStore; split-dir pairing migration runs once per (home, active) per process
- row 62 [upstream-intended] C1 B0 MOVED3 lanes 06: async-delegation registry: stamp-keyed read cache (shared read-only object, private copy for writers) and compaction of DELIVERED terminal outbox bodies
- row 63 [upstream-intended] C6 B0 MOVED0 lanes 21 26: kanban dispatcher tick hot path: memoised git toplevel/remotes per workspace, stat-keyed board-home config parse, fork-free macOS _pid_alive, orphan sweep once per window
- row 64 [upstream-intended] C1 B0 MOVED0 lanes 19: cron runtime-mirror flush is single-flight per process and double-checked under _jobs_lock (no herd re-reading jobs.json)
- row 66 [upstream-intended] C2 B0 MOVED0 lanes 28: a relay-summed prompt reading right after a usage-less reply is billed but never adopted as the context size (compressor, usage anchor, meter)
- row 68 [upstream-intended] C30 B5 MOVED20 lanes 04 07 08 23 39 42 44: gateway sends the reply before post-turn hooks (/goal judge, loop tick) run; a goal stopped, paused, replaced or re-evaluated during the send or judge gets no stale continuation
- row 69 [upstream-intended] C23 B16 MOVED0 lanes 04 32: a command the busy path would reject (/model, /reasoning, /moa...) sent while /stop is still tearing the turn down waits (bounded 120 s) for the slot release and then runs on the idle path, instead of replying 'Agent is running, wait or /stop first'; a stop that outlives the bound gets an honest 'still finishing' reply
- row 70 [upstream-intended] C24 B5 MOVED0 lanes 04 09 12 32 39 41: /stop's durable user-stopped marker reads only the newest message row (get_messages latest=True limit=1), and every stop logs PHASE=stop_stages (per-stage time + default-pool queue) and rowid_s/store_s on PHASE=user_stopped
- row 71 [upstream-intended] C1 B0 MOVED0 lanes 32: busy /stop runs the async-delegation cancel off the event loop and fails open: a TimeoutError on state/async-delegations.lock no longer escapes /stop before the marker, adapter interrupt and slot release
- row 72 [upstream-intended] C10 B3 MOVED0 lanes 04 34: mark_user_stopped / clear_user_stopped persist with the single-entry routing UPSERT (_save_entry), not the whole-index rewrite plus sessions.json mirror; still durable before the method returns
- row 73 [upstream-intended] C5 B0 MOVED1 lanes 03 34 39: goal/loop orphan GC: a reset rotation (/new, /reset, suspended auto-reset, compression-exhausted reset) retires the replaced session's ACTIVE /goal and /loop as 'superseded', and an hourly reaper on the goal idle-wake watcher retires active rows that no routed key holds and that were idle >= goals.orphan_gc_days (default 7, 0 = off) as 'orphaned'; retire never deletes (/goal resume restores)
- row 74 [fork-permanent] C7 B3 MOVED0 lanes 04 10 43: /model <effort word> (and /m high, /m med --global) sets reasoning effort instead of switching model
- row 75 [fork-permanent] C5 B3 MOVED0 lanes 03 14 28 33 38: Claude relay lanes replay tool-call arguments in the provider's generated key order (send-path canonicalization keeps compact separators, drops sort_keys there); every other lane keeps upstream's sorted bytes; prompt_caching.keep_tool_arg_order: false sorts everywhere
- row 76 [upstream-intended] C25 B5 MOVED0 lanes 04 09 12 32 39 41: the gateway imports every first-party module at boot, before MCP discovery, so a checkout moved under it cannot mix code versions; HERMES_GATEWAY_BOOT_PRELOAD=0 turns it off
- row 77 [fork-permanent] C19 B14 MOVED0 lanes 43: tui_gateway/server.py overrides of split-sibling helpers are re-read when upstream changes the sibling body
- row 78 [fork-permanent] C6 B1 MOVED0 lanes 04 12 32 42: chats keep the fork's in-process queue while upstream's session authority runs: gateway.chat_queue_in_process, on unless set to false
- row 79 [fork-permanent] C3 B0 MOVED0 lanes 10 26: a dispatcher-spawned kanban worker runs its turn in its own process, with the placement, browser lease and capability modes of its spawn, and registers its own shell hooks
- row 80 [upstream-intended] C4 B0 MOVED0 lanes 17 27 37: a background terminal command started for a bot DM carries completion_required
- row 81 [fork-permanent] C0 B1 MOVED0 lanes none: gh credential probes skip a gh binary that is fronted by the fleet gh-shim, which refuses `gh auth token`
- row 82 [upstream-intended] C1 B0 MOVED0 lanes 18: an ACP agent that stops with a refusal returns text that carries the refusal marker
- row 83 [upstream-intended] C2 B3 MOVED0 lanes 16: language servers are capped per host, not per session
