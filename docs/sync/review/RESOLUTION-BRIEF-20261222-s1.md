# Resolution brief: parity slice 1 (upstream v0.21.6), 2026-12-22

Card t_08b8570b opened this slice. Tracker: t_e6213bba. The lane manifest is `docs/sync/review/LANES-20261222-s1.json`; it is the authority on who owns which file.

## Reproduce the conflict set

Work in your own clone of ANG-Ventures/hermes-agent with the upstream tag v0.21.6 fetched.

    git checkout --detach 05fb9c9f1457c9f22a85a08d72da352eb427362e
    git merge --no-commit --no-ff 818c13be1dc4fd28987e1e881a9408224afd4535
    git ls-files -u | sha256sum

The last command must print `04ea59d0d611627a7ed71570d51f58837ef8efb4e7327e1d0cfd4b2b8a61e182`. If it does not, stop and report your git version and config (this was measured with git 2.53.0, default config, rerere off).

Never commit that merge. Resolve your files, copy them out, `git merge --abort`, branch `parity/s1/lane-NN` from the integration tip, copy them in, make one commit, push. No force-push, no `git stash`, no push to the integration branch or main.

## What you may edit

Your `files`, your `extra_edits`, and your `restore_from_fork` paths. Nothing else. If a fix belongs in another file, write a `FOLLOWUP: <file> needs <change>` line in your own ledger, `docs/sync/review/ledger-20261222-s1/lane-NN.md`. Do not edit the lane 00 ledger.

Take `extra_edits` files from the staged merge tree, not from the integration tip: most of them are new upstream modules that do not exist on the fork yet.

## Method per conflict class

The `kinds` counts in the manifest tell you the shape of each file's hunks. Get the base text with `git checkout --conflict=diff3 -- <file>` before you start on it.

| Class | Rule |
|---|---|
| add (both sides added, base empty) | Usually keep both. Then search the whole file for each name you kept: git can leave a second copy outside the markers. |
| udel (upstream removed it, fork kept or changed it) | Find the upstream commit and why. Subject gone: drop it. Code moved: carry the fork change to the new place. |
| fdel (fork removed it, upstream kept or changed it) | Find the fork commit. A deliberate fork removal stays removed. |
| sem (both changed the same text) | Read both histories. Upstream's structure wins and the fork behavior is put back into it. Never pick a side blind. |
| UD, DU, AA files | The manifest `notes` say where the logic went and what is proposed. |
| Tests | Keep the union. Drop a fork test only when its subject is gone, and name the replacement in your ledger. |
| Workflows | Fork CI layout wins (runner variables, merge_group, sliced matrix). Take upstream steps that fit it. No bare upstream runner labels such as `ubuntu-latest-32-core`. |

Upstream copies of a fork feature are canonical (doctrine D2): start from theirs and re-apply only the real fork deltas. An author search over the 4,070 commits found one that credits the fork (a1a8a0320d, a co-author line on a compaction test), so expect few absorbed features in this slice.

A space-ignoring merge is never allowed. It drops one side and looks clean.

## Per-file checks before you push

1. No conflict markers left.
2. Python compiles. JSON, YAML and TOML parse.
3. Compare function names against both sides. Every fork-only and upstream-only name is present or explained in your ledger.
4. For each registry feature your lane lists, name it in the ledger and say how it survived.
5. No test suites on the lane cards unless the card says so.

## Fork code that upstream moved out of a conflicted file

This is the easiest way to lose fork work in this slice. The fork changed these functions, and upstream moved them elsewhere (one was deleted). Taking upstream's side of the conflict looks right and silently drops the fork change. Compare `git diff 612d8e44a233 05fb9c9f1457 -- <old file>` and carry the change into the new file.

| Function (fork-modified) | Conflicted file it left | Where upstream has it now | Lane |
|---|---|---|---|
| `SessionMessagesMixin._resolve_carried_row_ids` | hermes_state_messages.py | hermes_state_coverage.py | 03 |
| `_build_branch_agent` | tui_gateway/methods_session.py | tui_gateway/methods_session_branch.py | 03 |
| `_branch_live` | tui_gateway/methods_session.py | tui_gateway/methods_session_branch.py | 03 |
| `read_board_metadata` | hermes_cli/kanban_db.py | hermes_cli/kanban_db_boards.py | 04 |
| `write_board_metadata` | hermes_cli/kanban_db.py | hermes_cli/kanban_db_boards.py | 04 |
| `list_boards` | hermes_cli/kanban_db.py | hermes_cli/kanban_db_boards.py | 04 |
| `remove_board` | hermes_cli/kanban_db.py | hermes_cli/kanban_db_boards.py | 04 |
| `GatewayInboundMixin._dispatch_plugin_message_injection` | gateway/run_inbound.py | gateway/run_plugin_injection.py | 06 |
| `_component_check_auth` | plugins/platforms/discord/adapter.py | plugins/platforms/discord/adapter_component_auth.py | 06 |
| `_background_review_write_guard` | tools/skill_manager_guards.py | deleted upstream (e3d2e57c9e) | 07 |
| `ProcessRegistry._terminate_host_pid` | tools/process_registry.py | tools/process_registry_termination.py | 07 |
| `_init_fallback_chain` | agent/agent_init.py | agent/agent_init_fallback.py | 08 |
| `_emit_compression_attempt_telemetry` | agent/conversation_compression.py | agent/conversation_compression_telemetry.py | 08 |
| `_get_auxiliary_task_config` | agent/auxiliary_client.py | agent/auxiliary_task_config.py | 10 |

The scan covers non-test Python functions that existed at the merge-base. It does not see fork-added functions whose callers moved, or code moved from inside a function.

## Known traps in this slice

1. **mem0.** Upstream removed its bundled mem0. The fork's provider is a different implementation and stays. Git shows only README.md and `__init__.py` as conflicts and deletes `plugins/memory/mem0/plugin.yaml` without one, because the fork never changed that file. Lane 01 restores it. The manifest line `extra: mem0` points at a pyproject extra that upstream dropped; the hosted-mode path (`from mem0 import MemoryClient`) needs that package, the self-hosted REST path does not. Lane 01 records which it kept.
2. **Home Assistant.** Upstream moved the platform and the `ha_*` tools to a catalog plugin, and git deletes the bundled copies without a conflict. `hermes_cli/left_core_migration.py` installs the plugin over the network at gateway or agent start for homes that use it. See the operator decisions.
3. **honcho, openviking, supermemory, tirith, skill sync** also left core. The no-conflict deletions are listed under `verification.auto_deleted_no_conflict`.
4. **Config version.** The fork is at 49 and upstream at 50. The number sits in the same hunk as the FORK-ONLY block in `config_defaults.py`. The result needs 50 and the block. `restart_drain_timeout` stays 180.
5. **Background review guard.** Upstream deleted `_background_review_write_guard`; the fork's manifest pin and shared-skills scope lived inside it.
6. **Kanban boards.** Upstream now lets an explicit board outrank the env pin and requires `board.json`. Check fork callers that rely on the pin.
7. **Startup tips.** The tip loader stops at the first missing number. Upstream removed tips and renumbered to t377, so the fork-only tip t381 is now t378. The next slice may add its own t378.
8. **Generated files.** Lane 00 took upstream's copies, so they lack the fork's fields until they are rendered again. After all lanes are in, the assembler runs:

       python scripts/gen_gateway_contracts.py
       python scripts/build_model_catalog.py
       python scripts/dump_desktop_slash_registry.py
       uv lock (then uv lock --check)

   The desktop slash registry is the one file in the desktop subtree that then differs from upstream. `tests/hermes_cli/test_desktop_slash_registry.py` needs it.
9. **Lockfiles.** `uv.lock` and `pm/lock.json` changed on both sides and merged without a conflict. A clean text merge does not prove a lockfile is consistent.

## Operator decisions wanted before the slice closes

1. Home Assistant: take the catalog plugin and install it before the restart (proposed, it follows upstream's shape), or restore the bundled files. If nothing is done, the `ha_*` tools depend on a network install at first start.
2. honcho, openviking and tirith: accept the deletions (proposed). Confirm no fleet profile sets `memory.provider` to one of the removed providers; this card did not read fleet configs.
3. mem0 and Home Assistant have no row in `docs/sync/fork-features.json`. mem0 needs one with canaries, or a later slice can drop part of it unnoticed.

## Registry features touched in this slice

Lifecycle in brackets. C = conflicted files, B = files changed by both sides that merged without a conflict.

- row 0 [upstream-intended] C1 B1: Discord typing cadence, owner-matched stop and in-flight refresh survive adapter replacement without a tool-progress event
- row 1 [fork-permanent] C21 B4: wake headers name their kind from producer metadata: '🔔 kanban wake · review · t_X', '🔔 goal wake · check-in 1/3', loop/delegation/process/restart/watcher/heartbeat/webhook; the card id comes only from card_id metadata, never the wake text
- row 2 [upstream-intended] C1 B1: delegated process completion preserves human route and execution ownership
- row 3 [upstream-intended] C8 B8: chat model pins and cross-session reply mismatch announcements
- row 4 [absorbed] C0 B2: cron-subagent approval gate reads ContextVar not raw env
- row 5 [fork-permanent] C6 B6: systemd restart exits 0, darwin/launchd exits 75
- row 6 [upstream-intended] C6 B6: hygiene compaction announces in-chat on success
- row 7 [fork-permanent] C0 B2: messaging + moa toolsets present
- row 8 [absorbed] C0 B3: telegram polling never drops pending updates on recovery
- row 16 [absorbed] C0 B2: compute-host turn isolation (supervisor, delta/control protocol, synthetic heavy turn, AC-4 certify harness)
- row 17 [fork-permanent] C7 B9: slash commands /undo and /redo (half-turn rewind with redo branch)
- row 18 [fork-permanent] C8 B9: slash command /branch (alias /fork) incl. Discord context-inheriting thread spawn
- row 19 [fork-permanent] C8 B8: slash command /merge (fold a branch summary into its parent session)
- row 20 [fork-permanent] C7 B8: slash command /fast (OpenAI Priority Processing / Anthropic Fast Mode toggle)
- row 21 [absorbed] C1 B0: discord free-response channels: scalar coercion + quoted-bot-mention exemption
- row 22 [upstream-intended] C0 B1: telegram intake sentinel makes silent inbound update drops visible
- row 23 [upstream-intended] C0 B1: cron refuses provably cross-vendor model/provider pairs at create/update time
- row 25 [upstream-intended] C2 B0: gateway runtime footer fork fields: provider_model, context_full, reasoning
- row 26 [upstream-intended] C9 B8: model/provider transitions announce once on the originating chat surface
- row 27 [upstream-intended] C8 B6: reasoning-effort-only changes announce with symmetric before/after identity
- row 28 [upstream-intended] C3 B1: Claude Code CLI subscription usage caps classify as a quota, not a transport fault
- row 29 [upstream-intended] C3 B1: model-provider plugin discovery never runs at import (lazy _PROVIDER_PREFIXES / URL map / CANONICAL_PROVIDERS / _PROVIDER_LABELS / _KNOWN_PROVIDER_NAMES)
- row 30 [upstream-intended] C7 B7: provider-registry generation seam (hermes_cli/provider_seam.py): the nine provider-registry containers are copy-on-write facades, and refresh() triggers run before provider recognition (registry-pins v0.2 hot registration)
- row 31 [fork-permanent] C2 B0: gateway contracts accept the fork warm-client wire (session.create cache_scope, prompt.submit room) — frozen from pipecat-house-voice
- row 32 [upstream-intended] C3 B1: per-turn no-first-byte wall budget across the fallback chain (#1890 933500a32)
- row 33 [fork-permanent] C1 B0: relay deploy-drain sleep is credited against the no-first-byte wall budget (#1894 d4f54eae5)
- row 34 [upstream-intended] C1 B0: same-model wall-budget skip removed; budget cut carries lane/elapsed_s/pool_headers and banner class no_first_byte_budget (#1920 9c3d78e1f)
- row 36 [fork-permanent] C0 B1: confirmed long relay quota exhaustion advances the native fallback chain instead of sleeping (#1979 4c80b2a9b)
- row 37 [fork-permanent] C2 B1: kanban notify_suppress: withhold the home session's own close echo, incl. Discord threads (t_4c7da648 #1901, t_d654c294)
- row 38 [fork-permanent] C2 B1: kanban owner-wake: kanban events give the owning operator session a turn; one wake per event with the notifier (t_1ae0c35b, t_b1d26df7)
- row 39 [fork-permanent] C4 B1: kanban-wake-contract: one kanban event -> exactly N owner turns across notifier + owner-wake + notify_suppress (t_0ea2883c; #1901, #2019, #2021)
- row 40 [upstream-intended] C1 B1: HTTP-200 refusal floor: banner + route-changes log name the seat, route, and Anthropic stop_details category/explanation (t_5d79bfea, t_a123064d)
- row 41 [upstream-intended] C2 B3: delegation fallback_providers: auto / pinned-child chain contract
- row 42 [upstream-intended] C3 B0: internal-turn silence: a long reply beside a NO_REPLY line is delivered, not swallowed
- row 43 [upstream-intended] C0 B3: whatsapp opt-in gate: a display/behaviour key in whatsapp: never auto-enables the adapter; a dead writer's platforms entries are dropped on every status write (t_83ff59d4)
- row 44 [fork-permanent] C1 B1: model-switch registry pins: inline provider-PROFILE aliases switch to their profile; the picker binds ONE provider_seam snapshot per listing
- row 45 [upstream-intended] C2 B0: gateway persists the inbound platform_message_id on the user row (restart backfill / re-delivery dedupe authority)
- row 46 [fork-permanent] C1 B0: resume-pending guidance consumes the boot scheduler's per-session disposition (auto/always resumes continue, in-flight tool calls named)
- row 48 [upstream-intended] C2 B0: /queue verbs on every surface + /stop holds the queue + /queue run release + bare `rm` lists / `rm all` clears
- row 49 [fork-permanent] C1 B1: fallback banner: one cause record per failover, a timer never becomes the cause; relay seat/route/quota window carried onto every failover row (t_94a2b0e4)
- row 50 [fork-permanent] C1 B3: Fork slash shortcuts: /s -> /stop, /st -> /steer, /m -> /model, /r -> /reasoning (plus /q -> /queue) as registry aliases
- row 51 [fork-permanent] C3 B2: /goal continuation re-fires only after a turn that changed state (write-class tool call) or a human message; read-only/no-tool wakes leave the next nudge to the idle check-in (t_c4ac59ae)
- row 52 [fork-permanent] C1 B1: turn-lease flush window: an inbound while the previous turn still holds the turn lease (slot released, persist/deliver running) is queued, not dispatched; stale holder = invalidated, not superseded; a lease rejection holds the prompts queued behind it (t_d659b247)
- row 53 [upstream-intended] C0 B1: idle-TTL-evicted AIAgent closes its per-agent LCM context-engine clone (release_clients/close -> _shutdown_context_engine)
- row 54 [fork-permanent] C1 B1: LCM MessageStore.close() is mutually exclusive with every connection use (typed StoreClosed after close), and an AIAgent's context-engine shutdown requested mid-turn is deferred to the end of that turn
- row 55 [upstream-intended] C4 B8: SessionDB periodic PASSIVE WAL checkpoint runs on its own connection, off SessionDB._lock
- row 56 [upstream-intended] C1 B0: cron claim heartbeats and fire_claim_fence ownership check run off _jobs_lock (sqlite mode)
- row 57 [upstream-intended] C0 B1: gateway GoalManager/LoopManager construction and get_meta never run on the event loop (executor hops in async defs)
- row 59 [upstream-intended] C0 B1: gateway_health._safe_profile caches the active profile name per home key (no realpath per heartbeat)
- row 60 [upstream-intended] C0 B1: global LogRecord factory resolves the hermes home once per raw path (lru_cache), not per log record
- row 61 [upstream-intended] C1 B1: Discord admission reuses one process-wide PairingStore; split-dir pairing migration runs once per (home, active) per process
- row 63 [upstream-intended] C3 B0: kanban dispatcher tick hot path: memoised git toplevel/remotes per workspace, stat-keyed board-home config parse, fork-free macOS _pid_alive, orphan sweep once per window
- row 64 [upstream-intended] C1 B0: cron runtime-mirror flush is single-flight per process and double-checked under _jobs_lock (no herd re-reading jobs.json)
- row 66 [upstream-intended] C1 B0: a relay-summed prompt reading right after a usage-less reply is billed but never adopted as the context size (compressor, usage anchor, meter)
- row 68 [upstream-intended] C5 B11: gateway sends the reply before post-turn hooks (/goal judge, loop tick) run; a goal stopped, paused, replaced or re-evaluated during the send or judge gets no stale continuation
- row 69 [upstream-intended] C18 B1: a command the busy path would reject (/model, /reasoning, /moa...) sent while /stop is still tearing the turn down waits (bounded 120 s) for the slot release and then runs on the idle path, instead of replying 'Agent is running, wait or /stop first'; a stop that outlives the bound gets an honest 'still finishing' reply
- row 70 [upstream-intended] C6 B6: /stop's durable user-stopped marker reads only the newest message row (get_messages latest=True limit=1), and every stop logs PHASE=stop_stages (per-stage time + default-pool queue) and rowid_s/store_s on PHASE=user_stopped
- row 71 [upstream-intended] C0 B1: busy /stop runs the async-delegation cancel off the event loop and fails open: a TimeoutError on state/async-delegations.lock no longer escapes /stop before the marker, adapter interrupt and slot release
- row 72 [upstream-intended] C0 B2: mark_user_stopped / clear_user_stopped persist with the single-entry routing UPSERT (_save_entry), not the whole-index rewrite plus sessions.json mirror; still durable before the method returns
- row 73 [upstream-intended] C1 B2: goal/loop orphan GC: a reset rotation (/new, /reset, suspended auto-reset, compression-exhausted reset) retires the replaced session's ACTIVE /goal and /loop as 'superseded', and an hourly reaper on the goal idle-wake watcher retires active rows that no routed key holds and that were idle >= goals.orphan_gc_days (default 7, 0 = off) as 'orphaned'; retire never deletes (/goal resume restores)
- row 74 [fork-permanent] C5 B2: /model <effort word> (and /m high, /m med --global) sets reasoning effort instead of switching model
- row 75 [fork-permanent] C4 B1: Claude relay lanes replay tool-call arguments in the provider's generated key order (send-path canonicalization keeps compact separators, drops sort_keys there); every other lane keeps upstream's sorted bytes; prompt_caching.keep_tool_arg_order: false sorts everywhere
- row 76 [upstream-intended] C6 B6: the gateway imports every first-party module at boot, before MCP discovery, so a checkout moved under it cannot mix code versions; HERMES_GATEWAY_BOOT_PRELOAD=0 turns it off
