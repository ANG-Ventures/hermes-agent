# Slice 3, lane 06 (subagent-background), card t_dd7fefd8

Base 3307790714c3, theirs 8868ca718caa. Conflict fingerprint matched the brief (cfc9b604f4d8).
The commit is not buildable alone: it needs lanes 08, 44, 49 and the rest of the slice.
The assembler reads `lane-06.json`; a path not listed there was not changed.

## The seven lane files

| File | Choice | Why, residual risk |
|---|---|---|
| agent/subagents/background.py | upstream's module plus the fork's durable layer | Outbox, restart recovery, parking, claims and compaction are re-applied at the new home (R3-7). SQL went to the delegation_mirror repository. Risk: 3,400 lines with two ledgers (JSON registry, SQLite mirror) that must agree |
| agent/delegation_context.py | both sides | upstream's delegation id beside the fork's root and worker-authority functions |
| tests/tools/test_async_delegation.py | both sides, upstream's patch targets | see Name comparison |
| tests/tools/test_finite_delegation_outcomes.py | both sides | |
| tests/hermes_cli/test_finite_chat_delegation.py | both sides | not proven green, see the table |
| tests/gateway/test_stop_ends_background_delegations.py | stays deleted | R3-5. Already absent on the base |
| tests/tools/test_async_delegation_fd_leak.py | deleted | new home tests/agent/subagents/test_async_delegation_fd_leak.py: 3 passed |

## Extra edits

| File | What |
|---|---|
| `agent/subagents/redaction.py` | nobody's file. Adds `unwrap_parent_copies` (bbff98420ae1) |
| `persistence/authority/delegation_mirror.py` | new. Interface for the fork's delivery-mirror verbs |
| `persistence/core/backend.py` | nobody's file. One attribute on the store protocol, `delegation_mirror` |
| `persistence/sqlite/_backend.py` | byte for byte the file of parity/s3/lane-08 (its `fork` line and my `delegation_mirror` line) |
| `persistence/sqlite/authority/delegation_mirror.py` | new. Its SQL; upstream's guard forbids SQL outside persistence/ |
| `tests/_delegation_ledger.py` | new. Raw ledger access for tests, in place of the removed `ad._transaction` |
| `tests/contracts/_reference/authority/delegation_mirror.py` | new. In-memory reference |
| `tests/contracts/authority/test_delegation_mirror_contract.py` | new. 5 cases on both backends |
| `tests/gateway/test_admitted_completion_sweep.py` | importer repointed to the new modules |
| `tests/gateway/test_async_delegation_receipt_hygiene.py` | importer repointed to the new modules |
| `tests/gateway/test_coalesced_receipt_cancellation.py` | importer repointed to the new modules |
| `tests/gateway/test_completion_claim_cancellation.py` | importer repointed to the new modules |
| `tests/gateway/test_completion_delivery.py` | importer repointed to the new modules |
| `tests/gateway/test_completion_executor_shutdown.py` | importer repointed to the new modules |
| `tests/gateway/test_completion_receipt_profile_scope.py` | importer repointed to the new modules |
| `tests/gateway/test_goal_idle_wake_off_loop.py` | importer repointed to the new modules |
| `tests/gateway/test_stop_keeps_background_delegations.py` | importer repointed to the new modules |
| `tests/gateway/test_stop_survives_delegation_lock_timeout.py` | importer repointed to the new modules |
| `tests/hermes_cli/test_kanban_orphan_create.py` | importer repointed to the new modules |
| `tests/tools/test_async_delegation_boot_scoped_cancel.py` | importer repointed to the new modules |
| `tests/tools/test_async_delegation_boundaries.py` | importer repointed to the new modules |
| `tests/tools/test_async_delegation_cancel_attribution.py` | importer repointed to the new modules |
| `tests/tools/test_async_delegation_cancel_terminal.py` | importer repointed to the new modules |
| `tests/tools/test_async_delegation_compaction.py` | importer repointed to the new modules |
| `tests/tools/test_async_delegation_lock_contention.py` | importer repointed to the new modules |
| `tests/tools/test_async_delegation_numeric_binding_boundary.py` | importer repointed to the new modules |
| `tests/tools/test_async_delegation_parking.py` | importer repointed to the new modules |
| `tests/tools/test_async_delegation_persistence.py` | importer repointed to the new modules |
| `tests/tools/test_async_delegation_registry_boundaries.py` | importer repointed to the new modules |
| `tests/tools/test_async_delegation_terminal_receipts.py` | importer repointed to the new modules |
| `tests/tools/test_async_delegation_tombstone_start_phase.py` | importer repointed to the new modules |
| `tests/tools/test_background_delegation_survives_turn_interrupt.py` | importer repointed to the new modules |
| `tests/tools/test_delegate_admission_rejection.py` | importer repointed to the new modules |
| `tests/tools/test_delegate_background_admission.py` | importer repointed to the new modules |
| `tests/tools/test_delegate_detached.py` | importer repointed to the new modules |
| `tests/tools/test_delegate_late_completion.py` | importer repointed to the new modules |
| `tests/tools/test_delegate_sign_grant_background.py` | importer repointed to the new modules |
| `tests/tools/test_delegate_sign_grant_close.py` | importer repointed to the new modules |
| `tests/tools/test_delegation_unit_worker.py` | importer repointed to the new modules |
| `tools/async_delegation_store.py` | nobody's file. The bbff98420ae1 copy with imports repointed (redaction after the values are plain JSON) |

`tests/gateway/test_completion_delivery.py`: the staged merge brings 16 upstream names into this file. The first version of this
lane had lost them; the file is now a 3-way merge with the staged result, and every other extra edit was checked for the same loss
(none). `test_batch_claim_exception_...` now expects a requeue (False), which is what upstream's sibling claim does on an error.
`tests/gateway/test_goal_idle_wake_off_loop.py` is also changed by lane 39 (import line only at its wip); this copy contains that change.

## The fixes from the integration branch (bbff98420ae1)

| Fix | Where now | Test that fails without it |
|---|---|---|
| a result nobody owns spends one attempt per process (361d4464dbb) | background.py `note_event_delivery_attempt` | the tip's tests/tui_gateway/test_restored_delegation_transport.py, repointed (FOLLOWUP) |
| a stale copy of a delivered result spends no attempt (d81808ee1ea) | delegation_mirror `note_delivery_attempt`, pending rows only | contract test file; not mutation-checked |
| redaction per JSON leaf, after the result is plain JSON (c2e1280c479) | async_delegation_store.py `_terminal_payload`, `append_terminal` | test_async_delegation_registry_boundaries.py `test_a_credential_in_the_runner_result_...` (new, fails for either line) |
| parent copies are unwrapped first (c2e1280c479) | redaction.py `unwrap_parent_copies` | test_delegated_output_redaction.py `test_forced_copies_are_projected_...` |
| a detached delegation whose parent row is gone still runs (cc49becc341) | lane 49, agent/subagents/child_run.py: present in its final branch | tests/tools/test_delegate_transcript_readiness.py at the tip; not run here |

Newer integration commits touch these old paths too (947a5b68b18, cc4a655c69e). Not carried: R3-11 merges the moved branch at the end,
and that merge must send them to the new paths.

## Other fork behaviour carried

| Behaviour | Test that fails without it |
|---|---|
| a result without an event id does not reopen a delivered row | test_async_delegation_terminal_receipts.py `test_terminal_sync_does_not_reset_receipt[delivered]` (mutation run) |
| /stop leaves background units running, /new ends them (R3-5) | test_stop_keeps_background_delegations.py, 4 cases, with the lane 34 FOLLOWUPs applied |
| parking after the delivery budget | test_async_delegation_parking.py (not mutation-checked) |

NO-GUARD: `_recoveries` skips rows already delivered or parked. No test failed with the line removed, while the lane 44 UPDATE rule was applied in the overlay: that rule covers the same case. Keep both.

## Registry features

- Row 2 (delegated completion keeps the human route and execution ownership): test_restored_delegation_ownership.py, test_kanban_worker_authority_isolation.py, test_web_search_budget_callers.py pass.
- Row 62 (stamp-keyed registry read cache, compaction of delivered bodies): test_async_delegation_compaction.py, 24 passed.

## Moved functions and name comparison

background.py against tools/async_delegation.py, names not present:
- `_connect`, `_db_path`, `_initialize_schema`, `_transaction`, `_json_object`: storage is behind persistence/ now.
- `_sync_completion`, `_update_delivery`, `_replay_pending`, `_recover_abandoned_delegations`, `mark_completion_delivered`: verbs of the coordination and delegation_mirror repositories.
- `_same_completion_event`: imported from persistence/authority/delegation_mirror.py.
- `_DURABLE_RETENTION_SECONDS`, `_FAILURE_SURFACE_WINDOW_S`, `_MAX_DURABLE_PENDING`: persistence/authority/coordination.py, same values (7 d, 24 h, 1000).
- `_dispatch_admitted`: folded into upstream's `_dispatch`.
- upstream's `_DEFAULT_MAX_ASYNC_CHILDREN`: dropped; `_max_async` reads the dispatcher's own bound (one bound per limit).
test_async_delegation.py: `test_connect_*` (2) are upstream's `test_ledger_*`; `test_schema_init_preserves_*` (2) tested the removed `_initialize_schema`; `test_streaming_child_counts_as_alive` was upstream's and upstream deleted it.

## Decisions

OPERATOR-DECISION: none that needs an answer. Lane 49's decision 1 holds here: the fork's whole-function dispatch stays, so agent/subagents/batch.py does not pass durable specs and its units are not restart-durable if anyone switches to it.

## Follow-ups

FOLLOWUP: lane 44, `persistence/authority/coordination.py`, DELEGATION_MAX_DELIVERY_ATTEMPTS, class DeliveryState: set DELEGATION_MAX_DELIVERY_ATTEMPTS = 10 (fork value, R6; upstream 8) and add the member PARKED = "parked". Without PARKED, reading a parked row raises.
FOLLOWUP: lane 44, `persistence/sqlite/authority/coordination.py`, recover_abandoned_delegations: the UPDATE also sets delivery_claim=NULL, delivery_claimed_at=NULL, and its WHERE gains: AND delivery_state IN ('pending', 'dropped') AND (delivery_claim IS NULL OR delivery_claimed_at < ?), with the extra last parameter now - DELEGATION_CLAIM_STALE_SECONDS.
FOLLOWUP: lane none, `tests/contracts/_reference/authority/coordination_delegations.py`, DelegationLedger.recover_abandoned_delegations: same rule in the reference store: skip a row whose delivery_state is not pending/dropped or whose claim is not stale; clear delivery_claim and delivery_claimed_at on the update.
FOLLOWUP: lane 34, `gateway/session_persistence.py`, _save_entry: DEADLOCK on /stop: with lock_held=True the last branch calls _save_entries(), which takes _lock again. Add before the else: elif lock_held: self._persist_routing_data(*self._snapshot_routing_locked()). Read at lane-34-wip; told on t_0b4af8c7.
FOLLOWUP: lane 34, `gateway/session_persistence.py`, _settle_loaded_routes: _seed_chat_model_pins(entries), _redirect_legacy_alias_routes(entries) and _find_session_key_conflict(entries=entries) do not exist in that form in gateway/session.py (_seed_chat_model_pins_locked(), _redirect_legacy_alias_routes_locked() -> int, _find_session_key_conflict(candidate=None)). Lane 34 has to settle names and arguments. Told on t_0b4af8c7.
FOLLOWUP: lane 49, `tests/test_one_bound_per_limit.py`, test_cron_cap_lookup_failure_runs_the_claimed_job_inline: monkeypatch.setattr(dt, "_get_max_async_children", _boom) becomes monkeypatch.setattr(ct, "_get_max_async_children", _boom): tools/cronjob_tools.py now binds the name at import. With it: 18 passed.
FOLLOWUP: lane 27, `tests/tools/test_async_delegation_ack_no_boot_replay.py`, the three subprocess strings: `from tools import async_delegation as ad` becomes `from agent.subagents import background as ad`, and `with ad._transaction() as conn:` becomes `from tests._delegation_ledger import ledger_transaction` plus `with ledger_transaction() as conn:`. The first change was run (1 of 2 passes); the second was not.
FOLLOWUP: lane none, `tests/tui_gateway/test_restored_delegation_transport.py`, imports: the integration tip bbff98420ae1 has the guard for one attempt per process; repoint tools.async_delegation -> agent.subagents.background, tools.process_registry -> terminal_backends.process_registry, tools.process_registry_notifications -> agent.completion_notices.rendering. With that the tip's version passes 4 of 4.

## Checks

```
conflict markers (all four tokens) in 45 files: 0
compile(): 45 of 45 ok
duplicated function, class or test names in one scope: 0 (typing overloads excluded)
data files: none in this lane except lane-06.json, which parses

```

## Tests

Single files through the test gate, sandboxed HOME, 16 cores, on msa2-3. The tree is an OVERLAY: this lane's files, the other lanes' branches as they stood, and local copies of the lane 34 and lane 44 FOLLOWUPs. It is not the assembled tree, so the repair wave must run these again.

| Test file | Result | Class of what is red |
|---|---|---|
| `tests/agent/subagents/test_async_delegation_client_ledger.py` | 1 passed |  |
| `tests/agent/subagents/test_async_delegation_fd_leak.py` | 3 passed |  |
| `tests/agent/subagents/test_async_delegation_requeue.py` | 4 passed |  |
| `tests/agent/subagents/test_async_delegation_worker_routing.py` | 3 passed |  |
| `tests/contracts/authority/test_delegation_mirror_contract.py` | 10 passed |  |
| `tests/gateway/test_admitted_completion_sweep.py` | 26 passed |  |
| `tests/gateway/test_async_delegation_receipt_hygiene.py` | 14 passed |  |
| `tests/gateway/test_coalesced_receipt_cancellation.py` | 4 passed |  |
| `tests/gateway/test_completion_claim_cancellation.py` | 19 passed |  |
| `tests/gateway/test_completion_delivery.py` | 118 passed |  |
| `tests/gateway/test_completion_executor_shutdown.py` | 1 passed |  |
| `tests/gateway/test_completion_receipt_profile_scope.py` | 1 passed |  |
| `tests/gateway/test_goal_idle_wake_off_loop.py` | 4 passed |  |
| `tests/gateway/test_stop_keeps_background_delegations.py` | 4 passed | needs the lane 34 FOLLOWUPs; without them one case is red, then hangs |
| `tests/gateway/test_stop_survives_delegation_lock_timeout.py` | 2 passed |  |
| `tests/hermes_cli/test_finite_chat_delegation.py` | 4 failed, 2 passed | NOT PROVEN, blocked by other lanes' files. As each fix went into the overlay the quiet case moved on: gateway/session_persistence.py (34), ContextCompressor.reset_skew_calibration (in lane 31's wip), then an ImportError for _SERVICE_TIER_OVERRIDE_KEYS from agent/agent_init.py, where I stopped (01:20 ruling). oneshot, redirected and resumed fail too; their output does not show the cause. The 2 TTY cases pass |
| `tests/hermes_cli/test_kanban_orphan_create.py` | 33 passed |  |
| `tests/test_one_bound_per_limit.py` | 1 failed, 17 passed | lane 49's file, FOLLOWUP; 18 passed with it |
| `tests/tools/test_async_delegation_ack_no_boot_replay.py` | 2 failed | lane 27's file, FOLLOWUP |
| `tests/tools/test_async_delegation_boot_scoped_cancel.py` | 7 passed |  |
| `tests/tools/test_async_delegation_boundaries.py` | 3 passed |  |
| `tests/tools/test_async_delegation_cancel_attribution.py` | 18 passed |  |
| `tests/tools/test_async_delegation_cancel_terminal.py` | 3 passed |  |
| `tests/tools/test_async_delegation_compaction.py` | 24 passed |  |
| `tests/tools/test_async_delegation_failed_surface.py` | 11 passed |  |
| `tests/tools/test_async_delegation_lock_contention.py` | 11 passed |  |
| `tests/tools/test_async_delegation_numeric_binding_boundary.py` | 60 passed |  |
| `tests/tools/test_async_delegation_orphan_sweep.py` | 14 passed |  |
| `tests/tools/test_async_delegation_parking.py` | 8 passed |  |
| `tests/tools/test_async_delegation_persistence.py` | 44 passed |  |
| `tests/tools/test_async_delegation.py` | 39 passed, 1 skipped, 3 xfailed |  |
| `tests/tools/test_async_delegation_record_retention.py` | 1 passed |  |
| `tests/tools/test_async_delegation_registry_boundaries.py` | 87 passed |  |
| `tests/tools/test_async_delegation_report_capacity.py` | 3 passed |  |
| `tests/tools/test_async_delegation_retirement.py` | 1 passed |  |
| `tests/tools/test_async_delegation_stale_profile_scope.py` | 1 passed |  |
| `tests/tools/test_async_delegation_terminal_receipts.py` | 121 passed |  |
| `tests/tools/test_async_delegation_tombstone_start_phase.py` | 8 passed |  |
| `tests/tools/test_async_delegation_worker.py` | 2 passed |  |
| `tests/tools/test_background_delegation_survives_turn_interrupt.py` | 8 passed |  |
| `tests/tools/test_delegate_admission_rejection.py` | 16 passed |  |
| `tests/tools/test_delegate_background_admission.py` | 12 passed |  |
| `tests/tools/test_delegate_detached.py` | 15 passed |  |
| `tests/tools/test_delegated_output_redaction.py` | 15 passed |  |
| `tests/tools/test_delegate_late_completion.py` | 9 passed |  |
| `tests/tools/test_delegate_sign_grant_background.py` | 33 passed |  |
| `tests/tools/test_delegate_sign_grant_close.py` | 11 passed |  |
| `tests/tools/test_delegation_unit_worker.py` | 1 failed, 39 passed | stale premise: test_custom_base_url_env_on_the_parent_url_never_sends_the_config_endpoints_key. Its safety assertion passes; its last line expects the resolver to bind the config's key to CUSTOM_BASE_URL, and upstream's hermes_cli/runtime_provider_custom.py no longer does. Left for the repair wave |
| `tests/tools/test_finite_delegation_outcomes.py` | 13 passed |  |
| `tests/tools/test_kanban_worker_authority_isolation.py` | 7 passed |  |
| `tests/tools/test_restored_delegation_ownership.py` | 2 passed |  |
| `tests/tools/test_web_search_budget_callers.py` | 16 passed |  |
