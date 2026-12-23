# Lane 06 WIP notes (t_dd7fefd8, run 126427, stopped for the gpu-box power-off)

Not the final commit. Final branch: parity/s3/lane-06, ONE commit on 3307790714c3. Drop this file and lane-06-wip/ from it.
Merge fingerprint cfc9b604f4d8 was not re-checked in this file; re-stage per the brief (prepass tip 8bab25f6073c).

## Done: all 7 lane files resolved
- agent/subagents/background.py: upstream's module plus the fork's durable layer, taken from bbff98420 (one attempt per
  process for an unowned result; redaction per JSON leaf before finalization).
- agent/delegation_context.py: both sides kept.
- tests/tools/test_async_delegation.py, tests/tools/test_finite_delegation_outcomes.py,
  tests/hermes_cli/test_finite_chat_delegation.py: resolved on upstream's patch targets.
- DELETE tests/gateway/test_stop_ends_background_delegations.py (R3-5; absent on the base already).
- DELETE tests/tools/test_async_delegation_fd_leak.py (new home tests/agent/subagents/). Deleted in this commit.
- 31 broken test importers repointed.

## Extra edits (no lane owns them)
persistence/core/backend.py, persistence/sqlite/_backend.py, agent/subagents/redaction.py (unwrap_parent_copies),
tools/async_delegation_store.py (bbff98420 copy, imports repointed). New: persistence/authority/delegation_mirror.py,
persistence/sqlite/authority/delegation_mirror.py, tests/_delegation_ledger.py, the in-memory reference and the contract
test. Why: upstream moved the ledger SQL behind persistence/; the fork's delivery-mirror SQL needed a home there.

## Left
1. Finish the per-file test sweep and fix what this merge broke (list1; partial results in sweep2-partial.txt).
   Read in the first sweep, not yet fixed: tests that patch names on agent.subagents.spawn that upstream moved
   (_resolve_delegation_credentials -> agent.subagents.routes, _get_child_timeout -> agent.subagents.child_run);
   ad._update_delivery / ad._sync_completion uses in test_admitted_completion_sweep.py,
   test_async_delegation_receipt_hygiene.py and test_async_delegation_compaction.py.
2. Check the "detached delegation whose parent row is gone still runs" fix (tools/delegate_tool_child_run.py at
   bbff98420): NOT carried or checked yet; its new home is probably lane 49's child_run.py.
3. A test for the R3-5 stop rule on the new layout (test_stop_keeps_background_delegations.py is the candidate).
4. Function-name comparison, duplicate-name check, final ledger lane-06.md and manifest lane-06.json.

## Follow-ups already known (other lanes' files)
- lane 44, persistence/authority/coordination.py: DELEGATION_MAX_DELIVERY_ATTEMPTS = 10 (fork value, R6; upstream 8) and
  DeliveryState.PARKED = "parked" (rows are parked, and reading one fails without it).
- lane 13, utils/url_safety.py: SENSITIVE_QUERY_PARAM_NAMES, SENSITIVE_PERSIST_PARAM_NAMES, sensitive_query_param_name.
- lane 32, gateway/status.py: get_current_boot_id, is_boot_id_alive; gateway/run_config_loaders.py:
  provider_routing_agent_kwargs.
- lane 34, gateway/session_context.py: restore_session_vars, _SESSION_DELEGATION_ASYNC, delegation_async_supported,
  declare_stateless_for_delegation.
- lane 49, agent/subagents/config.py: _get_detached_background, _get_kanban_launch_fallback; agent/subagents/batch.py
  (no owner) must pass durable_spec / detached / kanban per unit to registered_batch, or no unit is durable.
- lane 02, tests/conftest.py: TEST_PLACEMENT_ROOT_RECEIPT (every tests/gateway file errors without it).

## Testing locally
Run scaffold.sh 06, then lane-06-wip/t_dd7f_shims.py: it appends the missing fork names above to other lanes' files, for
tests only. Never commit those. Apply the lane 44 edit by hand too, and add TEST_PLACEMENT_ROOT_RECEIPT to
tests/conftest.py. rt.sh and sweep.sh hold this workspace's paths.

## Run 126512 (msa2-4, parked by the operator at about 01:00 PST, 2026-12-23)
No resolved file changed in this run; the list under Done still stands.
- Merge re-staged on git 2.53.0 from prepass tip 8bab25f6073c: fingerprint cfc9b604f4d8 matches.
- Scaffold, shims and uv sync work on a pool host. lane-06-wip/setup.sh now does all of it in one go, including the two
  hand edits (lane 44, tests/conftest.py) and an `import logging` the shim forgot in gateway/session_context.py. That
  import line has NOT been run yet.
- Tests run: only tests/gateway/test_completion_executor_shutdown.py, and it stopped at collection on that missing
  import. No test passed or failed on product code in this run. The sweep still has to be done for every file in list1.
- The local gate on msa2-4 was memory-saturated. `test-gate --remote` accepts the staged-merge tree and ran on
  ACE-MEDIA: use lane-06-wip/rt-remote.sh.
- Read, not tested: the bbff98420 fixes for one attempt per process (_drop_counted) and per-leaf redaction
  (unwrap_parent_copies) are present in background.py and agent/subagents/redaction.py.
- Left item 2 answered: FOLLOWUP lane 49, agent/subagents/child_run.py::_reserve_child_transcript (line 60 staged).
  Upstream's `except BaseException` closes the child and re-raises. Carry cc49becc341: when the error is
  sqlite3.IntegrityError, the parent id is set and _db_flush_session_row_gone(child, parent_id) is true, log a warning
  and return without closing. Still to check: which exception persistence.sessions.create raises for a missing parent,
  and whether agent.session_persistence._db_flush_session_row_gone survives the merge.
