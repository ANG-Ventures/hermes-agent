# Lane 07 (tools-skills-web) ledger, parity slice 2

Card t_23bc260c. Conflict set reproduced with git 2.53.0; fingerprint 24cfa78d683cc7b68d1a6d226f70483e1bbf2d01c84508fd6da7bd2b96dceb53 matched. 25 files resolved, 0 extra edits, 0 deletions. The lane has no registry features.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| agent/background_review.py | clean after normalising | No hunk left. Upstream's secret-prompt mute, finite-turn gate and `release_cache_parity_fork` sit beside the fork's exit fence, mem0 tool and no-compaction rule. | none found |
| agent/web_search_registry.py | clean after normalising | Upstream changed only lint style here. | none |
| tests/agent/test_image_eviction_policy.py | both test blocks | One edit to an upstream test: `test_unfixable_upload_breach_under_byte_pressure_fits_and_still_steps` now passes `budget=24 * MB`. It asserts 24 MB, and the fork's default is 96 MB. | not run |
| tests/tools/test_mcp_tool_issue_948.py | both imports | `threading` (fork) and `Path` (upstream). | not run |
| tests/tools/test_send_message_tool.py | fork fixture, upstream import path | The Discord probe-cache reset stays. The signal limiter is imported from `plugins.platforms.signal`. | not run |
| tests/tools/test_skill_manager_tool.py | both test blocks | Fork: create sees unsubscribed groups. Upstream: content lock. | not run |
| tests/tools/test_skill_usage.py | both test blocks | Fork: a curator read is not a use. Upstream: lock flag. | not run |
| tools/mcp_tool.py | upstream | The death supervisor moved to `hermes_cli/process_identity.py` (d66b9cd9ce). See Moved functions. | none found |
| tools/mcp_tool_config.py | combined | Fork: `HERMES_KANBAN_BOARD` is not passed to MCP children (e34b8e77b6). Upstream: `HERMES_HOME` is pinned to the served profile. | none found |
| tools/mcp_tool_transport.py | union of the imports | Fork `_make_session_rejection_recorder`, upstream `_MCP_HTTP_MAX_BODY_BYTES`. Both are used. | none |
| tools/skill_usage.py | clean after normalising | Upstream's lock functions and the `read_skill_name` rename came in beside the fork's shared scope. No caller of the old name is left in the tree. | none found |
| tools/transcription_cloud.py | clean after normalising | Upstream changed only lint style here. | none |
| tools/vision_tools.py | clean after normalising | Upstream: `make_user_dir`, docstrings. The fork's URL and yt-dlp paths stay. | Upstream's docstring no longer names `browser_vision`, which the fork keeps (R1). Text only. |
| tools/web_tools.py | clean after normalising, one import dropped | `_rescue_extract` is no longer imported here, as upstream. Nothing in the file used it. A test that still patches it here now fails loudly instead of reaching the real rescue. | FOLLOWUP 3 |
| tools/web_tools_truncate.py | clean after normalising | Upstream's budget for error bodies, the fork's vendor names in the trim. | none |
| tools/mcp_tool_handlers.py | combined | Upstream's progress callback goes through the fork's session-pinned call, HTTP loss watcher and refused-write resend. | A costed call whose resend is refused again keeps its charge, as upstream does for any failed call. |
| tools/skill_manager_batch.py | clean after normalising | Upstream changed only annotations. The content lock reaches batches through the shared preflight. | none found |
| tools/skill_manager_guards.py | combined | Upstream's content lock runs first, for every caller. Then the delete guard, or the fork's manifest and shared-scope write guard. The fork's carry check stays. | none found |
| tools/web_tools_extract.py | upstream structure, fork put back | See Web extract. | FOLLOWUP 3 |
| agent/skill_utils.py | clean after normalising | Upstream's config backend, cache lock and word-boundary clip. The fork's shared-tree functions stay. | none found |
| tools/tts_tool.py | combined | Upstream's ElevenLabs voice search. The fork's neutral wording stays, also inside upstream's new sentence constant, so its replace still matches. | none found |
| agent/curator.py | combined | The skip test is now pinned, or protected under any alias (fork), or locked (upstream). | none found |
| agent/image_eviction_policy.py | upstream structure, fork put back | See Image policy. | OPERATOR-DECISION 1 |
| tools/skill_manager_tool.py | combined | Fork: shared library, exec-tier refusal, near-duplicate check. Upstream: description limit on every SKILL.md write. See Fault without a marker. | OPERATOR-DECISION 2 |
| tools/skills_tool.py | upstream names and dedup, fork put back | See Skill lookup. | FOLLOWUP 1: skill_search is down until it is applied |

## Lint normalising (R4)

Used on all 25 files, by the brief's recipe (ruff 0.15.22, upstream's ruff.toml, safe fixes on the base and fork copies). "Clean after normalising" means no hunk was left. The fork's `# noqa: BLE001` and `# noqa: F401` comments went with it, as upstream's did, and so did the reason text written after them.

Upstream's ruff.toml still reports 6 findings, all in fork code: skill_manager_guards.py:179, skill_manager_tool.py:315, 864 and 906, vision_tools.py:1286 and 1331. Left for the assembler's fork exemptions (ruling 17).

Names (functions, classes, nested functions, module names, imports) against both sides. No file has a duplicate definition, and no name present in all three versions is missing.

| File | Added by fork | Fork names lost | Added by upstream | Upstream names lost |
|---|---|---|---|---|
| agent/background_review.py | 16 | none | 2 | none |
| agent/web_search_registry.py | 0 | none | 0 | none |
| tests/agent/test_image_eviction_policy.py | 11 | none | 22 | none |
| tests/tools/test_mcp_tool_issue_948.py | 1 | none | 8 | none |
| tests/tools/test_send_message_tool.py | 1 | none | 2 | none |
| tests/tools/test_skill_manager_tool.py | 9 | none | 16 | none |
| tests/tools/test_skill_usage.py | 1 | none | 3 | none |
| tools/mcp_tool.py | 2 | none | 2 | none |
| tools/mcp_tool_config.py | 0 | none | 7 | none |
| tools/mcp_tool_transport.py | 1 | none | 5 | none |
| tools/skill_usage.py | 5 | none | 5 | none |
| tools/transcription_cloud.py | 0 | none | 0 | none |
| tools/vision_tools.py | 17 | none | 1 | none |
| tools/web_tools.py | 3 | 'import _rescue_extract' | 0 | none |
| tools/web_tools_truncate.py | 1 | none | 0 | none |
| tools/mcp_tool_handlers.py | 6 | none | 9 | none |
| tools/skill_manager_batch.py | 1 | none | 0 | none |
| tools/skill_manager_guards.py | 15 | none | 1 | none |
| tools/web_tools_extract.py | 4 | '_dispatch_extract._timeout_entries' | 5 | none |
| agent/skill_utils.py | 5 | none | 7 | none |
| tools/tts_tool.py | 1 | none | 7 | none |
| agent/curator.py | 20 | none | 1 | none |
| agent/image_eviction_policy.py | 2 | 'import Tuple' | 18 | none |
| tools/skill_manager_tool.py | 34 | none | 2 | none |
| tools/skills_tool.py | 6 | none | 13 | none |

The three losses are intended. `_timeout_entries` now sits inside `_fetch_with_rescue`. The `Tuple` import and the `_rescue_extract` import have no user left.

## Moved functions

- `_spawn_death_supervisor` (mcp_tool.py): now `_spawn_supervisor` in hermes_cli/process_identity.py, which I read. The fork had added `encoding="utf-8", errors="replace"` to the Popen. Upstream's has the encoding. The error mode has nothing to act on: we write only ASCII `register`/`unregister` lines and read nothing back. No edit needed. No caller of the old names is left.
- `_skill_search_dirs`, `_find_all_skills`, `_locate_skill` (skills_tool.py): renamed in place to the public names. The fork's session skill groups, `with_paths` and `not_found_ok` are carried.

## Fault without a marker

`_create_skill_locked` (fork) called `_validate_frontmatter(content, new_skill=True)`. Upstream removed that parameter and git reported nothing there. Every justified near-duplicate create would have raised TypeError. Fixed; the limit is now enforced in `_guarded_write`.

## Web extract

- Upstream's shape: `_dispatch_extract` calls `_fetch_with_rescue`, checks redirect targets again, then writes the cache.
- The fork's paid-URL cap, breaker and keyed fallbacks now live inside `_fetch_with_rescue`. A page served by a fallback vendor also goes through the redirect check and is still not cached.
- Upstream's new rule, that a target page's own HTTP error never triggers the rescue (76911b77f2), now also stops the keyed fallbacks. Before, a batch of 404 pages was sent to the next paid vendor.
- The rescue functions are read from this module, as upstream does, not through `tools.web_tools`. Two upstream test files patch them here. The fork tests that patched the other place are in FOLLOWUP 3.

## Image policy

- Kept from the fork: 96 MB byte budget, and both limits read from the fleet catalog on every call.
- Taken from upstream: the limit of 20 images applies only when some image is over 2000 px or cannot be measured, otherwise 100. Whole-batch retirement and the per-session latch also come in.
- `outbound_image_block_limit` reads the catalog threshold for the strict case.
- Anthropic's cap is 3000 px since 2026-10-29 (fleet catalog). I left upstream's 2000. It errs on the strict side.

## Skill lookup

- Repeat views now compare the served content (eedf3944e9), so `_source_path` left the result. I removed it from the fork's library read too; only the old dedup used it.
- Kept: the placed-worker skill gate, the read-only library fallback, no usage record for a library read.

## Operator decisions

1. OPERATOR-DECISION: images per request. Not a config key: `OUTBOUND_IMAGE_LIMIT` stays 20, but upstream uses 100 when every image is known to be within 2000 px. The fork retires the oldest 8 screenshots at image 21; the merged code does so at image 101 or at 96 MB. Taken, because it is upstream's fix for needless cache rewrites (8b1ccb67d3). Effect: long screenshot sessions send more images per request. To keep today's behaviour, return the strict limit from `outbound_image_block_limit` in both cases.
2. OPERATOR-DECISION: skill descriptions. The fork applies the 60-character limit only when a skill is created. Upstream (df92e33081) also refuses an edit or patch that changes a description to one over 60. Body edits of skills with a long description still work. On the Studio 976 of 1,553 shared skills are over 60 now, so agents could no longer reword those except to shorten them. Taken, because upstream's tests in this lane pin it. To keep today's behaviour, call `_description_budget_error` only for creates; two upstream tests then lose their subject.

## Followups

1. FOLLOWUP: tools/skill_search.py needs `st._find_all_skills(` -> `st.find_all_skills(` (line 386) and `st._skill_search_dirs()` -> `st.skill_search_dirs()` (line 478), plus the name in the docstring (line 5). REQUIRED: without it every skill_search call answers "Skill search is unavailable right now", with no exception. I ran it both ways: as merged it is unavailable, with the two renames it returns the result.
2. FOLLOWUP: tests/tools/test_skill_manage_library_fallback.py needs `"_skill_search_dirs"` -> `"skill_search_dirs"` at lines 139, 157, 220 and 235.
   FOLLOWUP: tests/tools/test_skill_search.py needs `st._find_all_skills()` -> `st.find_all_skills()` at lines 597, 946 and 947.
3. FOLLOWUP: tests/tools/test_web_keyed_fallbacks.py extract tests must patch `tools.web_tools_extract` instead of `web_tools`: `_rescue_extract` at lines 76, 91 and 131, `_rescue_eligible` at lines 118 and 133. Line 105 is a search test and stays.
   FOLLOWUP: tests/tools/test_web_extract_budget.py line 265: patch `tools.web_tools_extract._rescue_eligible`.
   FOLLOWUP: tests/tools/test_web_extract_local_pdf.py line 187: patch `_rescue_eligible` on `tools.web_tools_extract`.
   FOLLOWUP: tests/tools/test_web_extract_timeout.py take upstream's copy: lines 38-40 go back to patching `wte`.
4. FOLLOWUP: tests/fixtures/prompt_surface/tools/*.json regenerate with scripts/ci/prompt_surface.py at assembly. At least text_to_speech.json and skill_manage.json differ, because the fork's tool texts differ from upstream's.

## Checks

- Conflict markers (all four tokens): 0 in every file. Python: all 25 compile. No data files in this lane.
- Callers: I searched every Python file in the staged tree for names these 20 source files no longer define. The only real hits are in FOLLOWUP 1 to 3.
- Kept names counted: `new_skill` 0 in skill_manager_tool.py; `progress_callback` reaches `call_tool` once; `_make_session_rejection_recorder` imported once, used once; `local` and `justification` once each in the `skill_manage` signature.
- Tests: none of the 5 test files was run. Each imports modules that still hold markers in the staged tree (tools/registry.py, utils.py, run_agent.py, agent/context_compressor.py among them).
- Probes: 39 checks of my own passed, 0 failed. They ran outside the repository in a copy of the staged tree where the 283 non-test Python files that still held markers were replaced by upstream's copy. So they show these files work with upstream's neighbours, not with the other lanes' results. Covered: image limits and catalog (7), web extract routing, breaker, cache and redirect check (9), skill create, patch, lock, manifest pin, view, library read and curator lock (16), MCP child environment, progress callback, lost HTTP session and TTS schema (7).
- Not exercised: a real MCP server, a real web vendor, a background review run.
