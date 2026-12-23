# Lane 25 (docs), card t_b7fbdd48: WIP notes. Stopped early because ci-box is powered off.

All 23 lane files are resolved here, with no conflict markers: 21 resolved, 2 deleted (`website/package.json`, the old zh-Hans `slash-commands.md`). Extra edit: `apps/docs/content/zh-Hans/reference/slash-commands.md` carries the 2 fork lines of the deleted page.

## Left to do

1. `cli-config.yaml.example`: `test_config_edit_seed.py::test_template_seeded_config_changes_no_shipped_default_but_the_model` fails. The template sets `memory.*` and `terminal.*` values that differ from the default config. `test_shared_metrics_config_off_default.py::test_the_daily_snapshot_names_only_changed_shipped_settings` fails too (`custom` beside `former_default`). Neither is diagnosed. The scaffold had upstream's `config_defaults.py`, with 4 values set to the fork's by hand, so compare each active template value with the FORK's defaults first. It may only be lane 03's file.
2. Write `lane-25.md` and `lane-25.json`, delete this file, make ONE commit on 3307790714c3 as `parity/s3/lane-25`, push.

## Choices

- Fork values kept in the docs: goals.max_turns 20, clarify_timeout 3600, delegation.max_iterations 250, prepare_ahead false, codex_responses_native false, prompt_suggestions false, gateway_mode background, lsp on/auto, auto_prune on.
- Fork behaviour kept: messaging /stop ends only the turn (R3-5); role="orchestrator" is opt-in; no current kanban board; timed parks use --at / SCHEDULED_UNTIL / kind=deferred (R3-6); codex_context_policy; per_model_builtins; /queue run; Telegram backlog commands not run; 1Password token passed inline.
- Upstream taken: merged commands (/backup, /reload mcp, /verbose focus, /platforms, /model --runtime), async_rewake, resumable subagents, network wait, "agent" for "profile".
- Dropped: teams_pipeline and google_meet rows (R3-4); agent.verbose in the example (upstream 1fef5330642: nothing reads it); the website `qs` pin (`qs` is not in pnpm-lock.yaml).
- Added: a `session_model` row in tools-reference.md, which `test_reference_lists_advertised_tool_actions` needs.
- relay-fallback-attribution.md: front matter added. Not in the navigation; it was not in the fork's sidebar either.

## Assumptions other lanes must confirm (candidate FOLLOWUP lines)

- Lane 49: `role` stays a delegate_task argument.
- Lane 26: kanban_schedule keeps the fork's contract (no `until` field).
- Lane 03: the defaults above. offline_wait_minutes is documented as upstream's 360.
- apps/docs pages outside this lane were not checked for upstream defaults (for example lsp.md, sessions.mdx, voice-mode.md).

## Tests run (scaffolded tree, single files through test-gate --local)

Scaffold-only stand-ins were added for lanes 02 and 21: kanban_db `_worker_processes`, `_worker_identities`, `_recent_worker_exits`; conftest `TEST_PLACEMENT_ROOT_RECEIPT`.

- Passed: docs_site/{test_content_syntax, test_check_doc_links, test_generate_skill_docs, test_extract_skills, test_extract_plugins, test_legacy_build_outputs, test_catalog_rules_mirror}; skills/{test_skill_pages_match_shipped_skills, test_authoring_standards, test_skill_docs_contract, test_document_env_blocks, test_optional_skill_self_paths, test_skill_document_contracts, test_bundled_skill_doc_placeholders}; scripts/test_check_no_tmp_literals; utils/test_roundtrip_yaml_next_section_comments; agent/{test_prompt_cache_ttl_default, test_shell_hooks}; tools/test_shared_container_task_id; plugins/conformance/test_plugin_surface_conformance; ci/test_lockfile_diff; hermes_cli/{test_config_migration_54_cache_ttl, test_config_unversioned_migration, test_setup_telemetry, test_ignore_user_config_flags, test_model_info_free_tier, test_left_core_migration, test_left_core_qqbot, test_left_core_yuanbao, test_plugin_platform_toolset_rows}.
- ci/test_docs_drift: 1 failed, 4 passed. The scaffold's upstream config still has codex_gpt55_autoraise. With the fork's defaults the check is red on the base too (about 155 keys, plus /boomerang /overview /redo /resume-handoff).
- BLOCKED-BY missing `provider_routing_agent_kwargs` in gateway/run_config_loaders.py: 6 of 8 in test_config_edit_seed, 2 of 11 in gateway/test_display_config; e2e security/test_secret_redaction does not collect. e2e kanban/test_kanban_rate_limit_review also ended rc 4; its log was not read.
- test_left_core_weixin: 47 passed, 2 errors ("the worker contract requires real uv": uv was not on PATH).
- The generated page security-1password.md is byte-identical to a fresh run of generate-skill-docs.py.
