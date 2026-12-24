# Slice 3, lane 01 (browser-vault), card t_d102d6a7

Conflict fingerprint cfc9b604f4d8f015a64e0e97eaad6b282891b224ad0d2ec6426ac052148b7cdb, reproduced on both hosts.
One commit on 3307790714c3. It does not build alone: the files import upstream modules that arrive with the merge.

## Files

- tools/browser_vault_tool.py: upstream's rewritten file (page pinning, stamps, trusted typing, read-back) with the fork's page binding, card path and target checks put back into it. The five fork tool names stay registered; upstream's single `browser_vault` is not. Every page operation first binds the document the navigation driver shows, so upstream's origin-based tab search (`_focus_bound_origin`) is left out: the fork's binding tests forbid it. Risk: medium, the binding now sits on lane 17's supervisor contract; tested against lane 17's real files.
- agent/vault_login_classifier.py: upstream's scripts plus the fork's same-origin frame walk (Apple sign-in), its refusal of hidden or moved frames, and its wider card field patterns. The frame stamps use upstream's per-operation attribute names. Risk: low.
- agent/vault_store.py: union. Upstream's file plus the fork's metadata fields `category`, `vault`, `last4`, `fill_supported`. Risk: low.
- tests/tools/test_browser_vault.py: union. One upstream case is replaced: it pinned the session of the origin search; the new case pins the session the witness selected.

Extra edits (no lane owns these files; none is in another lane's manifest as of lane 17's final branch):

- tests/vault_page_binding.py: new. A fixture that runs the operations below the page binding, and a fake backend on the real LoginBackend class.
- tests/tools/test_browser_vault_target.py, test_browser_vault_browser_use.py: imports moved to browser.supervisor, fake backend replaced. On the base most of these were red because the old fake had no `fill_context`, so their "refuses" cases proved nothing there. The harness lease test also sets Browser Use mode itself, because an unset `browser.backend` means the built-in tools.
- tests/agent/test_vault_backends.py: two upstream 1Password cases adapted to the fork's backend, which needs a category and lists fresh before every secret read.
- tests/agent/test_vault_onepassword_service_account.py, test_vault_fill_scripts.py: fakes answer the read-back and the frame walk.
- tests/tools/test_browser_vault_preview.py: runs the preview the way the Browser bar's key button does. The case for the default `target` of `browser_vault` is removed with its subject.
- tests/tools/test_browser_vault_driven_tab.py: one case removed (origin search over all saved origins).
- tests/agent/test_inline_browser_vault_identity.py: one case removed (it needs `browser_vault` registered).
- The other files only import the fixture and drop the patch of `_focus_bound_origin`.

## Registry features

None are assigned to this lane.

## Fork behaviour carried, with the test that fails without it

"Mutated" means I removed the code and saw the test fail.

- Page binding: an operation writes only in the driver's document. Mutated: test_browser_vault_target.py -k "resolution or wins", 10 failed.
- Browser Use: the supervisor must select the harness's own target. Mutated: test_browser_vault_browser_use.py::test_supervisor_selecting_another_tab_refuses.
- Browser Use: a selection lease is held for the whole operation. test_browser_vault_browser_use.py::test_real_harness_handler_holds_daemon_selection_lease, real harness, not mutated.
- Hidden same-origin frames are never stamped or filled. Mutated: test_browser_vault_target.py -k hidden, 1 failed (the tiny frame).
- Same-origin frame login is found and filled: test_browser_vault_target.py::test_same_origin_iframe_login_is_found_and_filled, not mutated.
- 1Password card on the page the user approves. Mutated: test_browser_vault_cards.py, 22 failed.
- Formatted card numbers are masked. Mutated: test_browser_vault_cards.py -k formatted, 3 failed.
- `vault.payment_fill_confirm: false` skips the prompt. Mutated: test_browser_vault_cards.py -k knob, 1 failed.
- "Vault access denied" is its own refusal. Mutated: test_browser_vault_cards.py -k access_denied, 1 failed.
- Five tool names registered: test_browser_vault.py::test_every_vault_tool_is_in_the_browser_toolset.

The four card lines count only once the cards patch below is applied.

- NO-GUARD: the witness check inside the secret-bearing script (`_witnessed` in `_eval_js_secret`). With it removed, test_browser_vault_target.py -k atomically still passes 10 of 10, because the driver check just before it refuses first. It closes the gap between that check and the write.
- NO-GUARD: `_unstamp` sends the stamp cleanup to the pinned session instead of the navigation driver.

## FOLLOWUP

- FOLLOWUP: tools/toolsets.py (_HERMES_CORE_TOOLS and the browser toolset): lane 45, REQUIRED: replace "browser_vault" with "browser_vault_list", "browser_vault_unlock", "browser_vault_fill", "browser_vault_save_login", "browser_vault_enter_code". Without it no session is offered a vault tool. Test: tests/tools/test_browser_vault.py::test_every_vault_tool_is_in_the_browser_toolset (red until then).
- FOLLOWUP: tools/schemas.py (_rewrite_input_tool_for_vault, _rewrite_browser_vault, _DYNAMIC_SCHEMA_REWRITERS): lane 45, REQUIRED: carry the fork's model_tools.py lines 458 to 520 of 3307790714c3: _VAULT_TOOLS_NO_PASSWORD_NOTE, used when "browser_vault_fill" is available; the `elif "browser_type" in available` branch of _rewrite_browser_vault; and the rows "browser_type": _rewrite_input_tool_for_vault, "browser_vault_list" and "browser_vault_fill": _rewrite_browser_vault. Otherwise the 'never type a password' note disappears from every input tool, with no error. Keep upstream's drive_preview row, but its target=preview sentence names the unregistered tool: do not add it to the fork's note.
- FOLLOWUP: tests/tools/test_browser_vault_cards.py (whole file): lane 13 lists this file: apply lane-01-cards-test.patch beside this ledger (git apply, made against 3307790714c3). It repoints tools.approval_prompt to approval.prompt and gives the fake backend the LoginBackend base and a read-back answer. With it 32 of 32 pass; with only the repoint 11 stay red.
- FOLLOWUP: pyproject.toml (browser-harness pin (and uv.lock)): lane 02: same item as lane 17's OPERATOR-DECISION 1. With upstream's 0.1.16 every vault fill in browser-use mode is refused before anything is written; with the fork pin 502ea1299c8b the merged vault code passes 26 of 26 in tests/tools/test_browser_vault_browser_use.py.
- FOLLOWUP: hermes_cli/config_defaults.py (tools.tool_search.defer): lane 03: no change needed. "browser_vault" in the list matches no registered tool; the five fork names stay eager, as on the base.
- FOLLOWUP: agent/inline_tool_executors.py ("browser_vault" entry, _browser_vault, _preview_is_default_vault_target): nobody: optional. This upstream code cannot be reached while browser_vault is not registered. Left as upstream wrote it.

## OPERATOR-DECISION

- OPERATOR-DECISION 1: the browser-harness pin, the same question as lane 17's. My evidence is in the pyproject.toml follow-up. My files work with either pin; with 0.1.16 they refuse.
- OPERATOR-DECISION 2: `browser_vault_fill` now also types the saved identifier, not only the password (upstream's rewrite, taken under R3-8). The tool text says so. To go back, change the default of `with_identifier` and the tool text.

## Tests

Run on msa2-2 (32 threads) in the staged merge: scaffold.sh 01, lane 17's WIP files in place of stand-ins, lane 06's agent/delegation_context.py, and small shims for names other lanes still owe (toolsets names, kanban_db, conftest, run_config_loaders). One file per run through the test gate, empty HOME, HERMES_HOME unset. Playwright 1.58.0 with Chromium 1208 was added to the test environment. None of that is in the commit.

| Test file | Merged | Base 3307790714c3 | Red left |
|---|---|---|---|
| tests/tools/test_browser_vault.py | 98 passed | 49 passed, 1 failed | needs the toolsets FOLLOWUP |
| tests/tools/test_browser_vault_target.py | 43 passed | 24 failed, 19 passed | |
| tests/tools/test_browser_vault_browser_use.py | 26 passed with the fork harness pin; 3 failed, 23 passed with 0.1.16 | 23 failed, 3 passed, 7 errors | OPERATOR-DECISION 1 |
| tests/tools/test_browser_vault_cli_target.py | 8 passed | 6 failed, 2 passed | |
| tests/tools/test_browser_vault_cards.py | 32 passed with the patch, 32 failed without | 11 failed, 21 passed | cards FOLLOWUP |
| tests/tools/test_browser_vault_channel_pin.py | 32 passed | new | |
| tests/tools/test_browser_vault_origin_guard.py | 15 passed | 7 failed | |
| tests/tools/test_browser_vault_page_backend.py | 5 passed | 2 passed | |
| tests/tools/test_browser_vault_plugin_isolation.py | 11 passed | 11 passed | |
| tests/tools/test_browser_vault_save_login_identifier.py | 10 passed | new | |
| tests/tools/test_browser_vault_stamps.py | 8 passed | new | |
| tests/tools/test_browser_vault_trusted_typing.py | 21 passed | new | |
| tests/tools/test_browser_vault_driven_tab.py | 10 passed | new | |
| tests/tools/test_browser_vault_preview.py | 4 passed | new | |
| tests/tools/test_browser_use_vault_target.py | 16 passed | 16 passed | |
| tests/tools/test_browser_use_vault_transaction.py | 17 passed, 1 skipped | 4 failed, 13 passed, 1 skipped | |
| tests/tools/test_builtin_browser_bot_desktop_fence.py | 6 passed | 6 passed | with lane 17's final one-line edit |
| tests/tools/test_browser_use_cli.py | 5 failed, 89 passed | 4 failed, 81 passed | lane 17: scoped daemon names, fixed in its final branch, not re-run here |
| tests/tools/test_rail_preflight.py | 21 failed, 18 passed | 39 passed | old imports and names of other lanes; lane 17's final branch edits the file, not re-run here |
| tests/agent/test_vault_backends.py | 10 passed | not run (gate) | |
| tests/agent/test_vault_onepassword_service_account.py | 13 passed | 13 passed | |
| tests/agent/test_vault_onepassword_cards.py | 41 passed | 41 passed | |
| tests/agent/test_vault_backend_browser.py | 16 passed | new | |
| tests/agent/test_vault_fill_scripts.py | 122 passed | new | |
| tests/agent/test_inline_browser_vault_identity.py | 1 passed | new | |
| tests/agent/test_vault_store.py | 6 passed | 5 passed | |
| tests/agent/test_vault_backend_registry.py | 6 passed | not run (gate) | |
| tests/agent/test_vault_unlock_tokens.py | 4 passed | 5 passed | |
| tests/agent/test_vault_key_storage.py | 17 passed | not run (gate) | |
| tests/agent/test_vault_cli_child_env.py | 6 passed | new | |
| tests/agent/test_private_credential_writers.py | 2 passed | not run (gate) | |
| tests/agent/test_vault_keychain_native.py | 2 skipped | 2 skipped | |
| tests/browser/test_browser_eval_supervisor_path.py | 4 passed | new | |
| tests/gateway/test_discord_vault_code_modal.py | 10 passed | new | |
| tests/gateway/test_slack_vault_code_modal.py | 7 passed | new | |
| tests/gateway/test_telegram_vault_code_reply.py | 5 passed | new | |
| tests/gateway/test_local_viewer_vault_prompt.py | 21 passed | 15 passed | |
| tests/tui_gateway/test_vault_prompt_unanswered.py | 6 passed | new | |
| tests/tui_gateway/test_vault_methods.py | 17 passed | 9 passed | |
| tests/hermes_cli/test_vault_key_cli.py, test_vault_sources_shape.py, test_plugin_api_vault_seams.py, test_credential_store_dirs.py, test_kanban_browser_capability_split.py | not-run | mixed | blocked by lane 21: kanban_db lacks _recent_worker_exits and others |

"Not run (gate)": the host's test gate had no memory free for the base run.

## Checks before the push

- Conflict markers (all four tokens): 0 in all 25 files. All 25 compile. lane-01.json parses.
- Function names against both sides, and duplicates inside a file:

- tools/browser_vault_tool.py | fork names gone [] | upstream names gone ['_focus_bound_origin', '_handle_vault'] | dup []
- agent/vault_login_classifier.py | fork names gone [] | upstream names gone [] | dup []
- agent/vault_store.py | fork names gone [] | upstream names gone [] | dup []
- tests/tools/test_browser_vault.py | fork names gone [] | upstream names gone ['TestBrowserVaultTools.test_the_fill_pins_the_session_focus_page_attached_not_a_later_read'] | dup []
- tests/vault_page_binding.py | fork names gone [] | upstream names gone [] | dup []
- tests/agent/test_inline_browser_vault_identity.py | fork names gone [] | upstream names gone ['test_override_handler_sees_session_and_approval_identity'] | dup []
- tests/agent/test_vault_backend_browser.py | fork names gone [] | upstream names gone [] | dup []
- tests/agent/test_vault_backends.py | fork names gone [] | upstream names gone [] | dup []
- tests/agent/test_vault_fill_scripts.py | fork names gone [] | upstream names gone [] | dup []
- tests/agent/test_vault_onepassword_service_account.py | fork names gone [] | upstream names gone [] | dup []
- tests/gateway/test_discord_vault_code_modal.py | fork names gone [] | upstream names gone [] | dup []
- tests/gateway/test_local_viewer_vault_prompt.py | fork names gone [] | upstream names gone [] | dup []
- tests/gateway/test_slack_vault_code_modal.py | fork names gone [] | upstream names gone [] | dup []
- tests/gateway/test_telegram_vault_code_reply.py | fork names gone [] | upstream names gone [] | dup []
- tests/tools/test_browser_vault_browser_use.py | fork names gone [] | upstream names gone [] | dup []
- tests/tools/test_browser_vault_channel_pin.py | fork names gone [] | upstream names gone [] | dup []
- tests/tools/test_browser_vault_driven_tab.py | fork names gone [] | upstream names gone ['test_the_driven_tab_wins_across_every_saved_origin_of_the_item'] | dup []
- tests/tools/test_browser_vault_origin_guard.py | fork names gone [] | upstream names gone [] | dup []
- tests/tools/test_browser_vault_page_backend.py | fork names gone [] | upstream names gone [] | dup []
- tests/tools/test_browser_vault_preview.py | fork names gone [] | upstream names gone ['test_omitted_target_picks_the_preview_only_without_a_managed_page'] | dup []
- tests/tools/test_browser_vault_save_login_identifier.py | fork names gone [] | upstream names gone [] | dup []
- tests/tools/test_browser_vault_stamps.py | fork names gone [] | upstream names gone [] | dup []
- tests/tools/test_browser_vault_target.py | fork names gone [] | upstream names gone [] | dup []
- tests/tools/test_browser_vault_trusted_typing.py | fork names gone [] | upstream names gone [] | dup []
- tests/tui_gateway/test_vault_prompt_unanswered.py | fork names gone [] | upstream names gone [] | dup []

The upstream names gone from browser_vault_tool.py are the origin search and the single-tool dispatcher. The module constants `BROWSER_VAULT_SCHEMA` and `_TAB_PROBES` went with them.
