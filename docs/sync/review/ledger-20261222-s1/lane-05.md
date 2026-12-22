# Lane 05 (CLI) ledger, parity slice 1, 2026-12-22

Card t_70601ec3. Ours 05fb9c9f1457, theirs 818c13be1dc4, base 612d8e44a233. The conflict fingerprint matched
(04ea59d0...e182, git 2.53.0). 20 files resolved, none deleted, no extra edits.

## Files

| File | Side | What and why | Residual risk |
|---|---|---|---|
| hermes_cli/cli_session_mixin.py | both | /compress rotation carries the route baseline (fork) and moves a live /yolo to the new id (upstream approval_yolo). Upstream deleted the two yolo methods; no caller is left. | none known |
| hermes_cli/_subprocess_compat.py | both | bounded_git_probe takes upstream's env argument and keeps the fork's GIT_OPTIONAL_LOCKS=0. | none known |
| hermes_cli/commands_platforms.py | both | Slack demotion set is the fork's four names plus upstream's initiate-setup. Rendered list is exactly 50; every canonical command is native, demoted on purpose, or Slack-reserved (status, topic). | at the cap: the next new canonical command needs a demotion |
| hermes_cli/profiles.py | both | import keeps the fork's cron store scrub, then upstream's release_setup_copy. drop_profile_role dropped: upstream deleted profile roles (c3f85bc54f). | none known |
| hermes_cli/tools_config.py | both | default-off set loses homeassistant (toolset left core), keeps the fork's moa, file_read, skills_read. | if the operator restores the bundled Home Assistant files, put homeassistant back here |
| hermes_cli/version_info.py | fork | both sides added the same --no-optional-locks flag; only the comment differs. The result equals the fork file, so the commit shows no diff for it. | none |
| hermes_cli/main.py | upstream, fork gate kept | startup calls upstream's _recover_update_debts_on_startup, but not for `hermes kanban` (fork #187: board reads must not import the update stack). | a gateway left paused by a killed update is resumed by the next non-kanban launch, not by a kanban command |
| hermes_cli/plugins.py | both | on_turn_abandoned (fork) and the two on_human_input hooks (upstream); upstream's shorter approval comment. | none known |
| hermes_cli/_launchers.py | both | stage_launcher resolves with publication=True (upstream) and keeps the fork's foreign-store and stand-in guards. New helper _published_store makes both guards compare against the store the interpreter came from; without it an inherited HERMES_RUNTIME_DIR would make them compare against the wrong store. | two guards now overlap. Upstream lets the owning home take back a launcher another home rebound; the fork's guard still refuses while that launcher works (ruling 2026-11-02, never rebind a working launcher). Same behaviour as the fork today |
| hermes_cli/cli_loops_mixin.py | fork table, upstream helper | verbs stay in the shared queue_verbs.py; upstream's _parse_queue_index is kept because the merged handlers call it. _QUEUE_VERBS dropped (no user). _cmd_queue: a bare rm lists only when there is no text, so the follow-up can report a bad index. | malformed digits still raise until the queue_verbs.py follow-up lands (the fork has this bug today) |
| hermes_cli/worktree_ops.py | upstream, fork flag kept | upstream's dirty check (repo-safe env, include symlinks ignored) with --no-optional-locks added to its status call. | callers must pass repo_root, see follow-ups |
| tests/hermes_cli/conftest.py | both | fork's launchd and module-purge fixtures plus upstream's private checkout lock. | the launchd stub patches update_cmd while update_cmd_fleet calls its own copy, so it has no effect; already so on the fork |
| hermes_cli/oneshot.py | both | _LIVE_AGENT tracking (fork) and relay_session_id passed to _close_agent (upstream). | none known |
| tests/hermes_cli/test_config_check_diagnostics.py | both | upstream's new mcp-* cases with the fork's `vanished` in place of `messaging`, which is a real toolset here. | none known |
| hermes_cli/cli_chat_turn_mixin.py | both | fork's reload-skills note only (the model-switch note was retired in #2490 and nothing writes it), upstream's voice-turn flag, both session-rotation carries. | none known |
| hermes_cli/config.py | both | imports unioned. get_env_value_prefer_dotenv: upstream's op:// carve-out, then the .env value, then the fork's revocation check. The op:// branch also records the resolved value, as credential_pool does, so removing the line revokes it. | none known |
| hermes_cli/config_defaults.py | both | version 50, FORK-ONLY block kept, restart_drain_timeout 180, upstream's new drain comment. | none known |
| hermes_cli/backup.py | both | cache keep-list has claude-usage and generated. Restore does the cron pair first (fork), then the per-file loop with upstream's auth.json failure tracking. | a refused cron pair is logged but does not make the restore return False; already so on the fork |
| hermes_cli/cli_commands_mixin.py | both | /branch: the child row gets the fork's branch_reasoning inside upstream's with_session_yolo. /reasoning: upstream's 3-part route plus the fork's persistent mode. | needs api_mode in effort_display_label, see follow-ups |
| hermes_cli/update_cmd.py | both | quoted rollback remedy (fork) and upstream's _windows_gateway_resume, _record_stop and frozen no-prompt import. | none known |

## Registry features

- row 17, /undo and /redo: commands_platforms.py:404: neither is demoted; both render as native Slack commands. Definitions are in commands.py (no conflict).
- row 18, /branch (alias /fork): commands_platforms.py: renders natively on Slack. The CLI handler in cli_commands_mixin.py:1085 keeps the --here parsing and the route carry.
- row 19, /merge: commands_platforms.py:404: stays in the fork's demoted set, reached as /hermes merge on Slack.
- row 20, /fast: commands_platforms.py: renders natively on Slack.
- row 32, no-first-byte wall budget: config_defaults.py:49, value 600.
- row 41, delegation fallback_providers: config_defaults.py:1587 (None) and its validator, config.py:1119 1130.
- row 42, internal-turn silence: config_defaults.py:1105, value 12.
- row 48, /queue verbs: cli_loops_mixin.py:47 422 454 486 (handler table, dispatcher, run, release mode). Exercised: list, bare rm, rm all, edit, run.
- row 50, slash shortcuts: commands_platforms.py builds Slack aliases from the registry, unchanged. The aliases s, st, m, r, q are in commands.py (no conflict).
- row 51, /goal continuation after a state change: config_defaults.py:1693 1696 (nudge_on_read_only_turns and self_chain, both False).
- row 73, goal/loop orphan GC: config_defaults.py:1702, value 7.
- row 75, tool-arg key order on Claude relay lanes: config_defaults.py:921, value True.

## Follow-ups in other files

FOLLOWUP: hermes_cli/queue_verbs.py (no lane owns it) needs: parse_queue_payload calls int() on any str.isdigit() token, so `/queue rm ②`, `/queue edit ² x`, `/queue move 1 ⑦` and a 5000-digit index raise ValueError out of the slash handler (upstream fixed this in d5d7f2c387, but the fork parses here first). Add a helper that returns None on ValueError; when the first index is None return QueueOp(kind, text=rest); use the helper for the move destination too. The CLI side is ready for it (_cmd_queue tests `not op.text`). Tried in memory: all five malformed cases then print the usage line and leave the queue alone.
FOLLOWUP: tests/hermes_cli/test_cli_init.py (no lane owns it) needs: test_queue_malformed_index_prints_usage_instead_of_raising: drop the params rm-bare and rm-trailing-words. The fork contract differs by ruling: bare rm lists the items (2026-10-18), `rm 1 extra` is a prompt (2026-10-13). The other five params pass only after the queue_verbs.py follow-up.
FOLLOWUP: tests/hermes_cli/test_worktree_prune_no_lock_residue.py (no lane owns it) needs: lines 70 and 88: _worktree_is_dirty now requires repo_root (upstream c3655fece6). Pass str(repo) as the second argument, else TypeError.
FOLLOWUP: hermes_cli/kanban_db_workspace.py (lane 04) needs: the conflicted dirty check must call _worktree_is_dirty(str(wp), str(repo_root)) and keep the fork's _audit_workspace_deletion block.
FOLLOWUP: agent/reasoning_effort.py (lane 10) needs: effort_display_label must keep upstream's 4th parameter api_mode: _handle_reasoning_command now passes (provider, model, api_mode). Without it /reasoning raises TypeError.

OPERATOR-DECISION: none.

## Checks

- Tirith: `grep -i tirith` over the 20 files finds nothing.
- Config: DEFAULT_CONFIG was flattened and compared three ways. Every key changed by one side has that side's value, and no key was changed by both. Merged has 1128 keys (base 929, fork 1120, upstream 937).
- pyflakes: no message in a merged file that neither side already had.
- Line deltas: every line either side added or removed is carried, except lines rewritten to hold both changes and the drops named above.
- Functions upstream removed from these files: none had been changed by the fork.

Exercised with a script, not a test suite. The launcher, config, worktree, git-probe, hook and Slack checks passed
on the staged tree. backup.py does not import there because other lanes' files still have markers, so the backup,
rollback-text and /queue checks, and the canonical-by-canonical Slack check, ran on a copy where those files are
upstream's version (cron/jobs.py the fork's):

- launcher: own store published; a foreign home, an inherited HERMES_RUNTIME_DIR, a stand-in home, and a stand-in home with that override all leave it byte-identical
- .env reader: op:// yields to the resolved value; a removed line revokes it; a shell value stays; .env wins
- worktree: an include symlink is not dirty, an untracked file is, the status call has --no-optional-locks
- backup: a snapshot with jobs.json and config.yaml restores; a missing auth.json returns False
- /queue: see row 48; the malformed-index cases raise as merged and print usage with the follow-up applied

Tests:

- tests/hermes_cli/test_config_check_diagnostics.py: cannot run on the staged tree (kanban_db.py has markers). On the copy with --noconftest: 2 passed.
- tests/hermes_cli/conftest.py: compiled only, not run.
- The other 18 files are not tests. No other test file was run.

Markers (all four tokens), compile, and names against both sides. `missing` is a name that should have survived,
`dup` a name defined more often than on either side; `extra` is the one new helper:

```
hermes_cli/cli_session_mixin.py: markers=0 compiles=yes names=41 missing=[] extra=[] dup={} fork_only=4 upstream_only=0 gone_by_upstream=2 gone_by_fork=0
hermes_cli/_subprocess_compat.py: markers=0 compiles=yes names=31 missing=[] extra=[] dup={} fork_only=0 upstream_only=3 gone_by_upstream=0 gone_by_fork=0
hermes_cli/commands_platforms.py: markers=0 compiles=yes names=25 missing=[] extra=[] dup={} fork_only=3 upstream_only=0 gone_by_upstream=0 gone_by_fork=0
hermes_cli/profiles.py: markers=0 compiles=yes names=126 missing=[] extra=[] dup={} fork_only=2 upstream_only=8 gone_by_upstream=1 gone_by_fork=0
hermes_cli/tools_config.py: markers=0 compiles=yes names=60 missing=[] extra=[] dup={} fork_only=0 upstream_only=1 gone_by_upstream=1 gone_by_fork=0
hermes_cli/version_info.py: markers=0 compiles=yes names=14 missing=[] extra=[] dup={} fork_only=1 upstream_only=0 gone_by_upstream=0 gone_by_fork=0
hermes_cli/main.py: markers=0 compiles=yes names=118 missing=[] extra=[] dup={} fork_only=6 upstream_only=1 gone_by_upstream=2 gone_by_fork=0
hermes_cli/plugins.py: markers=0 compiles=yes names=154 missing=[] extra=[] dup={} fork_only=6 upstream_only=2 gone_by_upstream=1 gone_by_fork=0
hermes_cli/_launchers.py: markers=0 compiles=yes names=39 missing=[] extra=['_published_store'] dup={} fork_only=6 upstream_only=4 gone_by_upstream=0 gone_by_fork=0
hermes_cli/cli_loops_mixin.py: markers=0 compiles=yes names=52 missing=[] extra=[] dup={} fork_only=2 upstream_only=1 gone_by_upstream=0 gone_by_fork=0
hermes_cli/worktree_ops.py: markers=0 compiles=yes names=50 missing=[] extra=[] dup={} fork_only=0 upstream_only=4 gone_by_upstream=0 gone_by_fork=0
tests/hermes_cli/conftest.py: markers=0 compiles=yes names=23 missing=[] extra=[] dup={} fork_only=10 upstream_only=2 gone_by_upstream=0 gone_by_fork=0
hermes_cli/oneshot.py: markers=0 compiles=yes names=23 missing=[] extra=[] dup={} fork_only=1 upstream_only=0 gone_by_upstream=0 gone_by_fork=0
tests/hermes_cli/test_config_check_diagnostics.py: markers=0 compiles=yes names=4 missing=[] extra=[] dup={} fork_only=0 upstream_only=0 gone_by_upstream=0 gone_by_fork=0
hermes_cli/cli_chat_turn_mixin.py: markers=0 compiles=yes names=18 missing=[] extra=[] dup={} fork_only=0 upstream_only=1 gone_by_upstream=0 gone_by_fork=0
hermes_cli/config.py: markers=0 compiles=yes names=207 missing=[] extra=[] dup={} fork_only=9 upstream_only=2 gone_by_upstream=4 gone_by_fork=0
hermes_cli/config_defaults.py: markers=0 compiles=yes names=5 missing=[] extra=[] dup={} fork_only=0 upstream_only=0 gone_by_upstream=0 gone_by_fork=0
hermes_cli/backup.py: markers=0 compiles=yes names=94 missing=[] extra=[] dup={} fork_only=25 upstream_only=1 gone_by_upstream=0 gone_by_fork=0
hermes_cli/cli_commands_mixin.py: markers=0 compiles=yes names=116 missing=[] extra=[] dup={} fork_only=0 upstream_only=0 gone_by_upstream=26 gone_by_fork=0
hermes_cli/update_cmd.py: markers=0 compiles=yes names=72 missing=[] extra=[] dup={} fork_only=1 upstream_only=13 gone_by_upstream=1 gone_by_fork=0
```

Count of each name touched (file, text, lines containing it):

```
hermes_cli/cli_session_mixin.py | transfer_session_yolo( | 1
hermes_cli/cli_session_mixin.py | _carry_route_known( | 1
hermes_cli/cli_chat_turn_mixin.py | transfer_session_yolo( | 1
hermes_cli/cli_chat_turn_mixin.py | _carry_route_known( | 1
hermes_cli/cli_commands_mixin.py | with_session_yolo( | 1
hermes_cli/cli_commands_mixin.py |  transfer_session_yolo( | 1
hermes_cli/cli_commands_mixin.py | _carry_route_known( | 1
hermes_cli/_subprocess_compat.py | GIT_OPTIONAL_LOCKS" | 1
hermes_cli/_subprocess_compat.py | env or noninteractive_git_env() | 1
hermes_cli/commands_platforms.py | initiate-setup | 1
hermes_cli/profiles.py | release_setup_copy( | 2
hermes_cli/profiles.py | store_pair.scrub( | 2
hermes_cli/profiles.py | drop_profile_role | 0
hermes_cli/tools_config.py | _DEFAULT_OFF_TOOLSETS = | 1
hermes_cli/version_info.py | status_command = [ | 1
hermes_cli/main.py | _recover_update_debts_on_startup() | 1
hermes_cli/plugins.py | "pre_approval_request" | 1
hermes_cli/plugins.py | "on_turn_abandoned" | 1
hermes_cli/_launchers.py | publication=True) | 4
hermes_cli/worktree_ops.py | def _worktree_is_dirty | 1
hermes_cli/oneshot.py | _LIVE_AGENT = None | 2
hermes_cli/oneshot.py | _close_agent(agent, session_db | 2
hermes_cli/oneshot.py | relay_session_id = None | 1
hermes_cli/cli_chat_turn_mixin.py | _voice_turn_pending | 1
hermes_cli/config.py | VALID_REASONING_EFFORTS, get | 1
hermes_cli/config.py | mkstemp_beside | 2
hermes_cli/config.py | dotenv_revoked( | 2
hermes_cli/config_defaults.py | "_config_version":  | 1
hermes_cli/config_defaults.py | "restart_drain_timeout":  | 1
hermes_cli/backup.py | _KEPT_CACHE_SUBDIRS = | 1
hermes_cli/backup.py | auth_restore_failed = False | 1
hermes_cli/backup.py | store_pair.restore( | 2
hermes_cli/update_cmd.py | _record_stop(stop_class) | 1
hermes_cli/update_cmd.py | _manual_rollback_remedy( | 3
hermes_cli/update_cmd.py | def _rollback_if_pulled_syntax_error | 1
hermes_cli/update_cmd.py | no_prompt_git_kwargs as | 1
hermes_cli/update_cmd.py | import hint_value | 1
```

Counts above 1 are separate uses: release_setup_copy and store_pair.scrub run on clone and on import;
_LIVE_AGENT is the module default and the reset; the rest are a definition or import plus its calls, or a comment.
