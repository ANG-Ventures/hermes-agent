# Lane 01 (t_d102d6a7) WIP, stopped because ci-box is powering off

Base: 3307790714c3. Start here, then rebuild as ONE commit on parity/s3/lane-01 (without this folder).

## Files done (marker-free, compile)
- agent/vault_login_classifier.py, agent/vault_store.py
- tools/browser_vault_tool.py: upstream's file plus the fork's page binding, card path and five tool names.
  Upstream's single `browser_vault` is not registered. The `target='preview'` route was removed.
- tests/tools/test_browser_vault.py: adapted to the above
- tests/vault_page_binding.py: new shared fixture (runs fill/save_login/enter_code below the page binding)

## Results in a scaffold tree (stand-ins for lane 17, so not final proof)
Fully green: channel_pin 32, origin_guard 15, page_backend 5, plugin_isolation 11, save_login_identifier 10,
stamps 8, trusted_typing 21 (all test_browser_vault_*), tests/agent/test_vault_backend_browser 16.
These need other-tests.patch, except plugin_isolation.
Last run with failures, fixes since then NOT re-run:
- test_browser_vault: 96 passed, 2 failed. One got a fake `code: session_changed`; the other needs tools/toolsets.py
  to list the five browser_vault_* names (not my file).
- test_vault_fill_scripts: 119 passed, 3 failed. Fake DOM got getComputedStyle.
- test_browser_use_vault_target 13/3 failed, test_browser_use_vault_transaction 12/5 failed: fakes edited.
Still failing or not run:
- driven_tab: 2 need lane 17's fit_default_socket_dir; 1 expects upstream's origin tab search, left out on purpose.
- test_vault_backends: 2 failed (1Password "not fillable" / "not listed" messages), not looked into.
- preview: 11 failed, its route is not wired in the fork.
- cards: 32 failed on the approval.prompt move (lane 13's file).
- target, browser_use, cli_target (real Chromium): never ran on the merged code; the browser was missing.
- Gateway/tui prompt tests: import errors from other lanes' names; shims added, not re-run.
Unmerged fork base on ci-box, same Chromium 1260: target 24 failed/19 passed, browser_use 23 failed/3 passed/7 errors,
cli_target 6/2, cards 11 failed/21 passed. Cause unknown; compare against a base run on the new host.

## Files left
- lane-01.md and lane-01.json in docs/sync/review/ledger-20261222-s3/ (not written)
- Decide scope: other-tests.patch edits test files outside my manifest. None is in a lane's file list, but
  lane 17's manifest names three of them and lane 13 owns test_browser_vault_cards.py. Take as extra_edits or
  write FOLLOWUP lines (brief, "What you may edit").
- FOLLOWUPs: toolsets.py names; agent/inline_tool_executors.py `browser_vault` entry; agent/file_safety.py:548 text;
  tests/agent/test_inline_browser_vault_identity.py; tools/browser_harness_dirs.py fit_default_socket_dir;
  browser/supervisor.py focus_page must return both session_id and target_id.

## Helpers here
standins.py.txt (scaffold stand-ins, never commit), t.sh.txt, all.sh.txt (test runners; paths are ci-box's),
other-tests.patch (apply with -p1 after s#repo/## and s#scaf/##).
Prepass tip read: 8bab25f6073c (only the brief's scaffold paragraph changed).
