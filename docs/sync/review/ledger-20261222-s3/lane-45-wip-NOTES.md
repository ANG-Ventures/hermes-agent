# Lane 45 (t_c30b733f) WIP notes, parked by the operator 2026-12-23

Not the deliverable. There is no ledger and no lane-45.json yet. The conflict fingerprint matched the brief (cfc9b604...).
To resume: stage the merge, copy the files of this commit over it, run scaffold.sh 45, uv sync, test.

## Resolved, no markers, not tested

- Upstream stubs taken whole: toolsets.py, model_tools.py, tools/tool_result_storage.py, tools/tool_search.py, tools/thread_context.py
- Fork deltas carried into tools/toolsets.py, schemas.py, calls.py, results.py, deferral.py, context.py
- hermes_cli/tools_config.py, hermes_cli/subcommands/tools.py, tools/registry.py, agent/tool_dispatch_helpers.py
- tools/code_execution_rpc.py, code_execution_tool.py, code_kernel.py, code_kernel_remote.py
- tests/fixtures/resolution_allowlist.json, tests/tools/conftest.py, test_code_execution.py, test_code_kernel.py

## Decisions

- Registry: the fork's `extra_accepted_args` is dropped for upstream's `compat_args`. `strict_args=True` refuses undeclared names. The undeclared-name warning is kept for every tool.
- FOLLOWUP lane 49: `delegate_task` must register with `strict_args=True` and `compat_args` = goal, context, role, max_iterations, background, output_schema, images. `extra_accepted_args=` now raises TypeError.
- Residual risk: upstream's tools/arg_coercion.py coerces less for a `strict_args` tool, and that now reaches `delegate_task`.
- Cell spill: upstream's `_sanitize_cell_spill` replaces the fork's `_redact_cell_spill`. The fork's lookahead, card mask and line-boundary cap are in `_spill_full_stdout`.
- Trust name: upstream's `untrusted_source` wins, then the fork's `_trust_name` (bridge row, execute_code marker).
- The Yuanbao row is left out of `CONFIGURABLE_TOOLSETS` (R3-4).

## Left

1. OPEN DEFECT: in the scaffold tree these fork tool names are in the toolsets but `registry.get_entry()` returns None: the 16 fork `browser_*` tools, `kanban_attachment_read`, `mem0_remember`, `session_model`, `skill_search`, `send_message`, `mixture_of_agents`. Cause not found. Check first whether upstream's `tools.registry._TOOL_MODULES` list needs the fork modules; some names may be missing only because another lane's file is on upstream's side. Upstream's `browser_vault` IS registered, and the fork does not register it (lanes 17, 01).
2. Under pytest an import of an old module name fails: "toolsets has moved: import tools.toolsets" (hermes_agent/compat/finder.py). Repoint the fork callers and tests: agent/fork_ext/tool_gate.py, tools/capability_gap_hooks.py (model_tools), hermes_cli/setup_quick.py, the `broken_test_importers` of the lane entry, tests/agent/test_fork_custom_toolsets.py, and tests that name `_redact_cell_spill`, `extra_accepted_args` or patch `model_tools`.
3. Run the test files that name the lane's modules. Compare function names against both sides. Write lane-45.md and lane-45.json. Push parity/s3/lane-45 as one commit.

## Tests run

- tests/agent/test_fork_custom_toolsets.py: collection error (item 2), 0 tests ran. No other test file was run.
- A plain import of the lane's modules in the scaffold tree succeeded.
- msa2-4 was short of memory: the test gate waited 300 s before that one run.
