# Lane 43 (tui), card t_d1bd923c: parked WIP

Base O 3307790714c3, theirs T 8868ca718caa. Fingerprint of the staged merge matched (cfc9b604...).
NO TEST HAS PASSED YET. No test case has run: every attempt stopped at import/collection.

## Files done (resolved, no conflict markers; not verified by a test)
All 32 lane files. `acp_adapter/server.py` and `tests/acp_adapter/test_server.py` are deleted (upstream 0c43b135941).
Also edited: `tui_gateway/contracts/registry.py` (missing declarer), `tests/acp_adapter/test_title_thread_shutdown.py`
(two cases dropped, their subject was acp_adapter/server.py), `tests/fork_canaries/test_fork_canary_tui_server_overrides.py`
(15 digests re-recorded after porting the sibling changes into server.py), and five upstream split test files
`tests/tui_gateway/test_tui_gateway_server_{config_and_slash,dispatch_and_redirect,history_guards,prompt_submit,runtime_fallback_and_tts}.py`
(fork changes to cases that moved there).

## Decisions to check
- session.undo/redo run hermes_undo on a second `hermes_state.SessionDB` handle for the session's store, under
  `_undo_core_lock` (server.py `_run_undo_core`). Needs lane 08's SessionDB stand-in.
- Fork store verbs are called as `db.fork.<verb>` / `persistence.fork.<verb>` (lane 08's door).
- `update_system_prompt(..., static_prefix_len=)` needs lane 44's protocol change.
- Branch-copied approvals: `_branch_copied_rows` is replaced by upstream's `_fork_after_row_id` (prompt_turn.py
  `_replay_row_timestamps`, session_workdir.py).
- A queued batch also ends where `system_context` changes (session_auto_continue.py `_ac_claim_batch`).

## Left
1. Get an importable test tree, then run the tests file by file (16 cores for gateway-starting files).
   Scaffold alone or with lanes 07+08: `import tui_gateway.server, run_agent` printed no error with 07+08.
   Known mixes that fail: 08 without 07 (`register_live_writer`); 06 with 08 (`delegation_mirror`, both edit
   persistence/sqlite/_backend.py); 39 with 44 (`OBLIGATION_MAX_UNDELIVERED_ROWS`, both edit
   persistence/authority/coordination.py); 22+28+31 or the wide mix (`redact_signing_material` missing from the
   scaffold's agent/redact.py).
2. Port `tests/tui_gateway/test_branch_copied_confirmation_expiry.py` to `_fork_after_row_id` (it still names
   `_branch_copied_rows`). Fork cases appended to test_tui_gateway_server.py had import paths rewritten only;
   their fake stores may need the persistence interface.
3. Check names against both sides (brief, per-file checks 2 to 6). An unresolved-global scan listed
   `_account_method/ConnectorErrorReason`, `_hot_swap_live_sessions/nullcontext`, `_projects_method/_registry`;
   each name is defined in its own module, so they look like rebinding artefacts, not confirmed.
4. R3-4: prove a coding session starts through the hermes-acp entry. Decide whether the deleted ACP server's fork
   deltas (inline join of background delegate_task, t_09a0e73f / t_02b39be4; title coroutine, t_af257407) need a
   home in the gateway path.
5. Write ledger `lane-43.md` and `lane-43.json`, delete this file, then one commit on O as `parity/s3/lane-43`.
