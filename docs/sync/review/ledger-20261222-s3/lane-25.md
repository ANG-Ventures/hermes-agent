# Lane 25 (docs), card t_b7fbdd48

Base 3307790714c3, theirs 8868ca718caa, conflict fingerprint cfc9b604f4d8 (matches the brief). 23 files: 21 resolved, 2 deleted, 1 extra edit. No Python file, no registry feature and no moved function is in this lane.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| `apps/docs/content/en/reference/slash-commands.md` | merged | Upstream's merged commands (/backup, /reload mcp, /verbose focus, /platforms, /model --runtime). Fork kept: messaging /stop ends only the turn (R3-5), /queue run and the /stop hold, /fast ultrafast, no current kanban board. | /boomerang, /overview, /redo, /resume-handoff are undocumented, as on the base |
| `apps/docs/content/en/user-guide/configuration.mdx` | merged | Upstream text; fork defaults stated: goals 20, clarify 3600, delegation cap 250, prepare_ahead and prompt_suggestions off, lsp on/auto, malloc_arena_max 0. | none known |
| `apps/docs/content/en/user-guide/features/delegation.md` | merged | Upstream structure. Fork kept: opt-in role="orchestrator", cap 250, messaging /stop leaves background children running (R3-5). | none known; lane 49's ledger keeps `role` |
| `apps/docs/content/en/user-guide/features/goals.md` | merged | Upstream text; fork's 20-turn budget and completion_required parking. | none known |
| `apps/docs/content/en/user-guide/features/kanban.md` | merged | Fork contract for timed parks: one stored wake, one waker (R3-6). `--until` and the tool's `until` field are documented as aliases, matching lane 26's wip. The wake row names the fork's `schedule_elapsed` event (lane 21's wip). | lanes 21 and 26 were read as wip, not final |
| `apps/docs/content/en/developer-guide/context-compression-and-caching.md` | merged | Fork defaults: codex_responses_native false, prepare_ahead false; upstream's description of `auto` kept as opt-in. | none known |
| `apps/docs/content/en/developer-guide/gateway-session-lifecycle.md` | merged | Upstream's new module path (agent.subagents.background) and drop rule on reset; fork's rule that /stop is not a reset. | none known |
| `apps/docs/content/en/developer-guide/relay-fallback-attribution.md` | fork page, new folder | AU: accepted in apps/docs; front matter added. | not in the navigation; it was not in the fork's sidebar either |
| `apps/docs/content/en/reference/cli-commands.md` | merged | Upstream's import, export and --body-file text; fork's rule that a card goes to --board or the parent's board. | none known |
| `apps/docs/content/en/reference/environment-variables.md` | merged | HERMES_KANBAN_DB: both sides' precedence text, including the refusal of a --board that names another board. | none known |
| `apps/docs/content/en/reference/tools-reference.md` | merged | Both sides. Added a `session_model` row. kanban_schedule states the fork's refusal of a park that nothing would wake. | none known |
| `apps/docs/content/en/reference/toolsets-reference.md` | union | kanban row lists both sides' tools (kanban_attachment_read is the fork's). | none known |
| `apps/docs/content/en/user-guide/features/built-in-plugins.md` | upstream removal | teams_pipeline and google_meet rows dropped (R3-4). | none known |
| `apps/docs/content/en/user-guide/features/hooks.md` | union | No line of either side lost. | none known |
| `apps/docs/content/en/user-guide/messaging/telegram.md` | merged | Backlog kept on a cold boot (both sides); fork's limit of 5 retries on a 409; clarify default 3600. | none known |
| `apps/docs/content/en/user-guide/skills/optional/security/security-1password.md` | generated | Output of generate-skill-docs.py from the resolved SKILL.md. | none known |
| `apps/docs/content/zh-Hans/reference/cli-commands.md` | merged | Same choice as the English page. | none known |
| `apps/docs/content/zh-Hans/reference/environment-variables.md` | merged | Same choice as the English page. | none known |
| `apps/docs/content/zh-Hans/user-guide/features/kanban.md` | merged | Dispatcher line: fork's pin of HERMES_KANBAN_DB, upstream's word for agent. | none known |
| `optional-skills/security/1password/SKILL.md` | merged | Upstream: the Hermes terminal does not inherit the token. Fork: use the fleet service-account token. Result: pass the token inline on each `op` command, read from its file. | the inline form was not run against 1Password in this lane |
| `cli-config.yaml.example` | merged | Upstream template with every active value equal to the fork's default. agent.verbose dropped (upstream 1fef5330642: nothing reads it). per_model_builtins commented out, so the old alias still works. | depends on lane 03's defaults |
| `website/i18n/zh-Hans/docusaurus-plugin-content-docs/current/reference/slash-commands.md` | deleted | Moved by upstream (cdf4e2406b9); the 2 fork lines are in the extra edit below. | none known |
| `website/package.json` | deleted | Fumadocs replaced Docusaurus (fc535da47d5). The `qs` pin is dropped: `qs` is not in pnpm-lock.yaml. | none known |
| `apps/docs/content/zh-Hans/reference/slash-commands.md` | extra edit | Carries the 2 changed fork lines of the deleted page. | none known |

## Follow-ups

FOLLOWUP: hermes_cli/config_schema.py (lane 03): FallbackSection must keep the fork defaults no_first_byte_budget_seconds 600 and still_waiting_notice_seconds 120, and RuntimeSection.malloc_arena_max must be 0. Lane 03's wip already has all three; only confirm that its final branch keeps them.

FOLLOWUP: hermes_cli/config_defaults.py (lane 03): keep process_wait_auto_notify False, codex_responses_native False, prefetch_spill_enabled True, delegation.max_iterations 250, per_model_builtins None, codex_tier_notice True. The lane 03 wip has the values the template needs.

FOLLOWUP: apps/docs/content/en/user-guide/features/lsp.md and the zh-Hans page (no lane, merge clean): they say language servers are off by default, enabled false, install_strategy manual. Lane 03's wip keeps the fork defaults enabled True, install_strategy auto. Change en lines 9-12, 51, 335, 382-386 and 570, zh lines 35, 185 and 260; or change the default. See OPERATOR-DECISION 1.

FOLLOWUP: apps/docs/content/en/user-guide/messaging/discord.md line 805, zh-Hans discord.md line 701, zh-Hans telegram.md line 1202 (no lane): agent.clarify_timeout default is `3600` seconds, not `90`.

FOLLOWUP: apps/docs/content/zh-Hans/user-guide/features/goals.md lines 32-155 (no lane): the goal budget default is 20, not 250 (max_turns: 20, 1/20, N/20).

FOLLOWUP: apps/docs/content/zh-Hans/user-guide/features/delegation.md line 337 (no lane): max_iterations default is 250; null means unlimited.

FOLLOWUP: apps/docs/content/zh-Hans/reference/tools-reference.md line 95 (no lane): a kanban_schedule call with no wake time is refused unless the card body names `unblock_when: event:<name>`.

FOLLOWUP: apps/docs/content/en/guides/delegation-patterns.md line 224 (no lane): a messaging `/stop` ends only the turn and does not cancel background delegation (R3-5); the CLI and TUI `/stop` does.

FOLLOWUP: apps/docs/content/en/user-guide/features/kanban.md (this lane): if lanes 21 or 26 change `until`, `--until` or `schedule_elapsed` after their wip, correct the section 'Scheduled parks wake on their deadline'.

FOLLOWUP: scripts/ci/docs_drift_baseline.json: after assembly run `python scripts/ci/check_docs_drift.py --update`, then read the diff. The check is red on the base too.

## Fork behaviour carried

- Template values equal the fork's defaults: `test_config_edit_seed.py::test_template_seeded_config_changes_no_shipped_default_but_the_model`. Control: its function `off_default_settings` reports only `model` for this template, and also `runtime.malloc_arena_max` and `compression.per_model_builtins` for the earlier draft (d0ce2348c301).
- `session_model` row: `test_reference_lists_advertised_tool_actions`.
- The generated 1Password page matches its SKILL.md: `test_skill_pages_match_shipped_skills.py`.

NO-GUARD: no test reads the fork wording in the prose pages (messaging /stop, role opt-in, one wake per park, goal budget 20, clarify 3600, no current board).

## Operator decisions

OPERATOR-DECISION: 1. Language servers. R3-2 says the rollout restores them on 17 profiles, which reads as default off. Lane 03's wip and this lane keep the fork default (on, auto). If the default becomes off, change `lsp` in configuration.mdx and in the commented block of cli-config.yaml.example; lsp.md is then already right.

## Tests

Run 3 tree: upstream's tree with lane 03's wip files and this lane's files on top. Single gate calls on msa2-4, sandboxed HOME, HERMES_HOME unset.

| Test file | Result |
|---|---|
| docs_site/test_content_syntax, docs_site/test_check_doc_links, hermes_cli/test_config_edit_seed | 24 passed |
| docs_site/test_generate_skill_docs, hermes_cli/test_shared_metrics_config_off_default, skills/test_document_env_blocks, skills/test_skill_pages_match_shipped_skills, ci/test_docs_drift | 31 passed, 1 failed |

The failure is `test_docs_drift.py::test_no_new_undocumented_config_keys_or_slash_commands`. It is red on the base too: the check lists 152 config keys and 4 slash commands there, and 160 keys here. 12 keys are new in this list. 11 of them are artifacts of the test tree, which had upstream's raw pages: the cleanly merged pages in the staged index document them. The other, `browser.allow_unsafe_evaluate`, was exempted by the fork's baseline file.

Run 1, in a scaffolded merge tree, before the last edits to the template, configuration.mdx, kanban.md and tools-reference.md:

- Passed: docs_site/{test_extract_skills, test_extract_plugins, test_legacy_build_outputs, test_catalog_rules_mirror}; skills/{test_authoring_standards, test_skill_docs_contract, test_optional_skill_self_paths, test_skill_document_contracts, test_bundled_skill_doc_placeholders}; scripts/test_check_no_tmp_literals; utils/test_roundtrip_yaml_next_section_comments; agent/{test_prompt_cache_ttl_default, test_shell_hooks}; tools/test_shared_container_task_id; plugins/conformance/test_plugin_surface_conformance; ci/test_lockfile_diff; hermes_cli/{test_config_migration_54_cache_ttl, test_config_unversioned_migration, test_setup_telemetry, test_ignore_user_config_flags, test_model_info_free_tier, test_left_core_migration, test_left_core_qqbot, test_left_core_yuanbao, test_plugin_platform_toolset_rows}.
- test_left_core_weixin: 47 passed, 2 errors (uv was not on PATH).
- gateway/test_display_config: 9 passed, 2 failed, BLOCKED-BY missing `provider_routing_agent_kwargs` in gateway/run_config_loaders.py.
- Not run: e2e security/test_secret_redaction (does not collect, same missing name). e2e kanban/test_kanban_rate_limit_review ended rc 4; its log was not read.

## Checks before the push

```
conflict markers (4 tokens) in 22 files: 0
front matter and cli-config.yaml.example parse as YAML: yes
Python files: none, so no compile, function-name or duplicate-name comparison applies
headings repeated in a page but not in upstream's page: 0
paths also changed by another pushed s3 lane branch: 0
```
