"""cron/runtime_state.RUNTIME_FIELDS has a consumer in ANG-Ventures/hermes-home (t_c188ddc1).

hermes-home's scripts/lib/cron_runtime_fields.py RUNTIME_FIELDS tells four git-side jobs.json classifiers (the
runtime committer, home-reconcile-origin, deploy_live, recent-revert-lint) which per-job keys the scheduler owns. It
is a copy, not an import: deploy_live runs standalone on a pool host and the lints run in hermes-home CI, and neither has
this tree. hermes-home is private, so this CI cannot read the copy; HOME_PIN below is it, as of HOME_REF.

A key added here that HOME_PIN does not list fails this test: the home classifiers would read the key as a definition
change. On 2026-12-04 next_run_expr (50213d8346) reached the Studio first and the deploy self-test failed
cron_runtime_fields_parity_tests from 15:21 to 18:08 PST; interval_fire_tick (2194917414) did the same for 26 h on
11-26..27. Order for a new key:
  1. hermes-home PR: add the key to scripts/lib/cron_runtime_fields.py RUNTIME_FIELDS (home may list a key this
     tree does not yet have; its parity case checks home >= runtime).
  2. here: add the key to RUNTIME_FIELDS, copy home's set into HOME_PIN, set HOME_REF to that merge commit.
A key removed here needs no home change first (home keeps a key nobody writes; harmless).
"""

import re

from cron import runtime_state

HOME_FILE = "ANG-Ventures/hermes-home scripts/lib/cron_runtime_fields.py"
HOME_REF = "b909f7a06cd661b71a83d7507f9919424a6e73e6"   # hermes-home main: adds manual_run_restore_at
HOME_PIN = frozenset({
    "fire_claim", "run_claim", "pending_slot", "last_dispatch",
    "last_run_at", "next_run_at", "last_status", "last_error", "last_delivery_error",
    "last_delivery_unverified", "last_delivery_queued", "last_fire_error",
    "failure_streak", "error_repeat_streak", "manual_run_at", "manual_run_prompt",
    "preflight_alerted", "restart_requeue", "restart_requeue_count", "interval_fire_at",
    "interval_fire_tick",
    "unreachable_retry", "quota_hold_until", "quota_hold_cron_expr", "monitor_state",
    "replay_pending",
    "next_run_expr",
    "last_failure",
    "last_run_silent", "last_delivery_reached_none", "last_delivery_reached_none_execution_id",
    "canonical_completions",
    "last_outcome",
    "quota_hold_deadline",
    "manual_run_restore_at",
})
HOME_REPEAT_COMPLETED = "repeat.completed"


def test_every_runtime_field_is_in_hermes_home():
    missing = sorted(set(runtime_state.RUNTIME_FIELDS) - HOME_PIN)
    assert not missing, (
        "cron/runtime_state.py RUNTIME_FIELDS adds %s, which %s does not list (pinned at %s). Land the key in "
        "hermes-home first, then copy its RUNTIME_FIELDS into HOME_PIN here and set HOME_REF to that merge commit "
        "(%s docstring)." % (missing, HOME_FILE, HOME_REF[:12], __name__))


def test_repeat_completed_matches_hermes_home():
    assert runtime_state.REPEAT_COMPLETED == HOME_REPEAT_COMPLETED


def test_home_ref_names_a_commit():
    assert re.fullmatch(r"[0-9a-f]{40}", HOME_REF), "HOME_REF must be the full hermes-home merge sha"
