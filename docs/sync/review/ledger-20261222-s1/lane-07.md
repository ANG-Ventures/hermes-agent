# Lane 07 (tools) ledger, parity slice 1

Card t_2b288ccc. Conflict set reproduced with git 2.53.0; fingerprint 04ea59d0d611627a7ed71570d51f58837ef8efb4e7327e1d0cfd4b2b8a61e182 matched. 18 files resolved, 1 extra edit, 0 deletions.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| tests/tools/test_delegation_recovery_diagnostics.py | fork | Both sides added the same throwaway-repo block; only a comment differed. The fork's assertions stay: one async unit per call (R07), positional `child(*a, **kw)`. Same bytes as the integration tip, so it is not in this commit's diff. | not run |
| tools/mcp_tool_handlers.py | union of the import | Fork: resend of a write the server refused before dispatch. Upstream: auth error detail, failure message, native images. The rest merged without a conflict and was read. | none found |
| tools/mcp_tool_transport.py | union of the imports | Fork `_make_session_rejection_recorder`; upstream `_leader_start_time`, `_stdio_starttimes`. | none |
| tools/tts_tool.py | upstream | 5b671e29a4 removed the per-call `provider` parameter: `tts.provider` decides. The fork had only reworded that parameter. Its other wording and `voice_temp_dir` stay. | A caller that passes `provider` now gets the configured one and one warning. |
| tools/skill_usage.py | fork | Shared-scope eligibility kept; the org-skill sentence dropped with Skill Sync (64ad33e32d). | none |
| tools/skills_hub_github.py | combined | The fork's gh-shim check runs first, then upstream's shared `_gh_cli_token`. | The git-clone path calls `_gh_cli_token` without the shim check (FOLLOWUP). |
| tools/tour_tool.py | upstream, fork wording | Built-in tour and presets; the fork's "this app itself" is kept. | none |
| tools/voice_mode.py | combined | Upstream live STT fields; the fork's `-inf` start time. | none |
| tools/computer_use/tool.py | combined | The fork's screen-rail answer runs first, then upstream's error, whose install hint shows only for the default backend. | not exercised |
| tools/browser_use_cli.py | fork, plus upstream's daemon record | The fork's selection lease and route record stay. `_driven_daemons` records the scoped BU_NAME, so `stop_harness_daemons` reaches the daemon really driven. | not exercised |
| tests/tools/test_browser_real_profile.py | both tests kept | Two different tests added at one spot. | not run |
| tools/vision_tools.py | combined | The fork's direct-URL and yt-dlp paths, inside upstream's owner-only cache dir. | Not exercised. yt-dlp picks the mode of the file it writes; the directory is 0700. |
| tools/delegate_tool.py | fork, plus upstream's home pin | The fork's `delegate_task` stays (R07). `_parent_live_home` now feeds the transcripts, the final manifest update and the late-completion update. | See "Stale-result grace" |
| tools/delegation_live_log.py | union of the parameters | Fork `model_requested`; upstream `home`. The fork's manifest re-read uses the pinned home too. | none |
| tools/skill_manager_guards.py | combined | See "Background review guard" | OPERATOR-DECISION below |
| tools/skill_manager_tool.py | combined | The fork's shared library, batch pins, memo and exec-tier refusal stay. Upstream's display-name lookup went into `_discover_skill`. Org-sync code is gone. git had dropped `import threading`, which the fork's memo needs; restored. | The lookup reads each SKILL.md header until a directory name matches, so a miss reads all of them. |
| tools/process_registry.py | combined | Upstream's termination split, WSL note and final drain. The fork's durable output, `poll()` reader, wait limits and PTY exit status. | none found |
| tools/skills_tool.py | upstream structure, fork put back | See "Skill lookup" | skill_search is broken until its FOLLOWUP is applied |
| tools/process_registry_termination.py (extra edit) | upstream, plus the fork change | `_terminate_host_pid` moved here. Both snapshots go through `spare_dispatched_workers`, so a tree kill still leaves dispatched kanban workers alone. | none |

Fork-only names not carried, both in tools/skills_tool.py:
- `_public_skill_entry`: `_find_all_skills` now builds its rows from upstream's `_skill_catalog`.
- `record_claim` (nested): the catalog resolves SKILL.md claims. `_mark_flat_file_collisions` (new) covers legacy flat `<name>.md` files, which the catalog does not see.

`_external_scope_block` (new, skill_manager_guards.py) is the fork's external-dir check, shared by the two guards.

## Registry feature

- Row 2, delegated process completion preserves human route and execution ownership: survived in tools/process_registry.py. `transfer_ownership` (from line 2810) keeps the verified parent route and runs the watcher in a copied context with the child flag cleared (2840-2841). `_handoff_process` (3127) resolves the route from the live parent. `HANDOFF_UNAVAILABLE` (3134, 3180), `completion_requested` (609, 695) and `unread_completions_owned_by` (2801) are present. The probe moved a running process to a parent. The gateway route and watcher branch was not exercised, and the row's tests were not run.

## Background review guard

Upstream e3d2e57c9e lets the background review edit any skill and guards only delete. For content writes only the read-before-write check is left upstream, so the fork's two limits needed a place of their own:

- Delete: upstream's `_background_review_delete_guard`, with the manifest pin and the shared scope put back.
- Edit, patch, write_file, remove_file: `_background_review_write_guard` is kept with only the fork's two limits. A manifest-listed skill (or an unreadable manifest) is refused. A skill under `skills.external_dirs` is refused unless `is_shared_curatable_path` allows it.
- Taken from upstream: pinned (`hermes curator pin`), bundled, hub and user-owned skills in the profile's own tree can now be edited by the review. The fork used to refuse all of these.

OPERATOR-DECISION: background review writes. Upstream wants the review to improve every skill, external and pinned ones included. This result follows it for a profile's own skills and keeps the fork's refusal for manifest-listed skills and for shared skills outside the curator scope. Options: (a) keep this (proposed); (b) full upstream: delete `_background_review_write_guard`, and four fork tests lose their subject (two in tests/agent/test_curator_shared_scope.py, two in tests/agent/test_curator.py); (c) the old fork rule, which also refuses pinned, bundled, hub and user-owned skills: upstream's test_background_review_improves_any_skill_but_deletes_only_managed_ones then fails.

Upstream's review prompts no longer list protected skills, so the review may try a refused write and get the refusal text.

## Skill lookup

- Upstream replaced "refuse on any name collision" with an order: project, local, create_dir, external. Only two different skills in the same tier are still refused. Taken as is.
- Put back: session skill groups (as external-tier roots), the read-only shared-library fallback, the not-found text, and the internal keys skill_search reads (`_skill_md`, `_body_description`, `_redirect_to`, `_view_ambiguous`).
- The org marker left the scan signature: `read_active_org_id` no longer exists upstream, and the call would have raised on every listing.
- Same-tier duplicates are now listed by path (`a/dup`). skill_search accepts only plain names, so it no longer returns them. Before, it returned the first one, which skill_view then refused.

## Stale-result grace (not carried to the fork path)

Upstream 79e222d869 waits 2 s after the stale verdict for a child's real result. It lives in `_ChildRun`, which the fork's `_run_single_child` does not use. I did not port it: the fork reports a hung child as `timeout` / `no_progress`, and collecting after the interrupt could turn some of those into an interrupted result. The constant stays because `_ChildRun` imports it.

OPERATOR-DECISION: port that grace window into the fork's hang path, or leave it out (proposed for this slice).

## FOLLOWUP

FOLLOWUP: tools/skill_search.py needs, in `_current_scope`, `roots, _active = st._skill_search_dirs()` and `all_dirs = [d for _t, d in roots]` in place of the three-value unpack. Without it every skill_search call raises ValueError. Checked in the probe tree.
FOLLOWUP: tests/tools/test_skill_manage_library_fallback.py needs its four `_skill_search_dirs` fakes to return `(roots, local)`, with roots as `(tier, dir)` pairs, for example `([(TIER_LOCAL, local), (TIER_EXTERNAL, shared / "devops")], local)`; the empty-loadout case returns `([], local)`.
FOLLOWUP: tests/tools/test_skill_search.py needs two changes. test_redirect_to_name_skill_view_finds_ambiguous_is_ignored pins the replaced cross-tier refusal: put both copies in one tier. The org-mirror case near line 741 lost its subject: remove it.
FOLLOWUP: tests/tools/test_skill_manager_index.py line 44 and scripts/bench_skill_manager_index.py line 68 patch `_maybe_debounced_sync_push`, which is gone: drop those lines.
FOLLOWUP: tests/tools/test_delegate_stale_heartbeat_collect.py (new from upstream) expects upstream's heartbeat verdict. By reading, the two tests that call `delegate_tool._run_single_child` should fail on the fork supervisor; the third, a batch test, was not analysed. Decide with the grace question above.
FOLLOWUP: agent/curator.py line 326 needs `import hermes_yaml as yaml`. Older than this merge: the runtime dependencies no longer include PyYAML, and where it is missing `_read_harness_manifests` reports the manifests as unreadable, so every background review write and delete is refused. Seen with the worker venv on msa2-4.
FOLLOWUP: tools/delegate_tool_admission.py calls `update_manifest_statuses` without `home`. If the parent's home differs from the ambient one, a refused batch leaves its manifest at `running`. Pass the home from delegate_tool.py.
FOLLOWUP: hermes_cli/git_credentials.py `_gh_cli_token` should check `gh_is_shim_fronted` itself, so git clones do not call the gh shim either.

## Checks

- Markers: 0 in all 19 files, for all four tokens. Python: all 19 compile.
- Names against both sides: no upstream-only name missing; the two fork-only names above are the only ones missing. Names from the merge-base that are gone were all removed or moved by upstream (Skill Sync, WAV chunking, the termination split, the same-skill helpers now in agent/skill_utils.py, one nested test helper).
- Duplicate function, method or test names inside a file: none.
- pyflakes: no undefined names. A script checked that every first-party `from X import name` in the 19 files resolves in the staged tree. Its one hit, `get_provider` from agent/transcription_registry.py (voice_mode.py), is exported at run time by `_registry.export(globals())`; the import works in the probe.
- Counts of the names touched (file, pattern, matching lines):

```
tools/mcp_tool_handlers.py ^from tools.mcp_tool_errors import: 1
tools/mcp_tool_transport.py ^from tools.mcp_tool_(errors|lifecycle) import: 2
tools/delegate_tool.py home=_live_home: 2
tools/delegate_tool.py = create_live_transcripts\(: 1
tools/delegate_tool.py ^    overall_start = : 1
tools/delegate_tool.py def _parent_live_home: 1
tools/delegation_live_log.py home: Optional\[Path\] = None: 5
tools/delegation_live_log.py model_requested: Optional\[str\] = None: 2
tools/process_registry.py ^class ProcessRegistry\(: 1
tools/process_registry.py _log_delta_command = : 1
tools/process_registry.py def _terminate_host_pid: 0
tools/process_registry_termination.py spare_dispatched_workers\(: 2
tools/skill_manager_tool.py ^import threading: 1
tools/skill_manager_tool.py ^def _(find|discover)_skill\(: 2
tools/skill_manager_tool.py _background_review_(write|delete)_guard\(: 2
tools/skill_manager_guards.py ^def _background_review_(write|delete)_guard: 2
tools/skill_manager_guards.py _harness_manifest_block\(: 4
tools/skill_manager_guards.py is_shared_curatable_path\(: 2
tools/skills_tool.py ^def (_find_all_skills|_skill_catalog|_locate_skill|_skill_search_dirs)\(: 4
tools/skills_tool.py _skill_search_dirs\(\)$: 2
tools/browser_use_cli.py ^import threading: 1
tools/browser_use_cli.py _driven_daemons.add: 1
tools/vision_tools.py _secure_cache_dir\("cache/video": 2
```

- Tests: none run, neither of the two resolved test files. hermes_cli/config.py and other modules they need are still in conflict in other lanes.
- Probe scripts, in a scratch copy where the other lanes' files were upstream's version: all 15 modules tried import (14 from this lane, plus skill_search). 24 checks on skill lookup and the review guards, 15 on processes, transcripts, TTS, tour and voice, and 3 on skill_search passed. The guard checks needed the agent/curator.py follow-up applied in the copy, the skill_search checks the skill_search.py one. A probe is not the test suite.
