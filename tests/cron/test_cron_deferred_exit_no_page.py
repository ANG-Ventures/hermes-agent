"""rc 76 is the house DEFERRED exit (hermes-home scripts/lib/cron_exit_contract.py DEFERRED_RC): the
target host is away or in its other OS, nothing ran. cron/jobs.py records it as last_status "deferred"
(t_5c58441f); the failure pager must not page it either (t_59584170: member-pressure-deploy paged
"⚠️ **member-pressure-deploy** · rc=76" every 15 min while the MacBook was off the home network)."""

import cron.scheduler as scheduler
from cron.jobs import is_deferred_exit
from cron.scheduler import _compose_run_delivery

JOB = {"name": "member-pressure-deploy", "id": "d909ba80225c", "no_agent": True}
DEFERRED = ("Script exited with code 76\n\nstdout:\n"
            "member-pressure-deploy: deferred, ssh gave no answer (mbp-2026: Host is down); nothing written")
FAILED = "Script exited with code 1\n\nstderr:\nmember-pressure-deploy: rsync failed"


def _no_ledger(monkeypatch):
    calls = []
    monkeypatch.setattr(scheduler, "_upsert_incident_for_failure",
                        lambda job, err, **kw: (calls.append(err), (False, "inc1"))[1])
    return calls


def test_rc76_is_not_paged_and_opens_no_incident(monkeypatch):
    calls = _no_ledger(monkeypatch)
    text, blocked, silent, acked, inc = _compose_run_delivery(
        dict(JOB), success=False, error=DEFERRED, final_response="", output_file=None)
    assert text == "" and not blocked and not acked and inc is None
    assert calls == []


def test_rc1_still_pages_in_the_house_shape(monkeypatch):
    calls = _no_ledger(monkeypatch)
    text, *_ = _compose_run_delivery(
        dict(JOB), success=False, error=FAILED, final_response="", output_file=None)
    assert text.startswith("⚠️ **member-pressure-deploy** · rc=1"), text
    assert calls == [FAILED]


def test_shared_rule_matches_only_rc76():
    assert is_deferred_exit(DEFERRED)
    assert not is_deferred_exit(FAILED)
    assert not is_deferred_exit("Script exited with code 760")
    assert not is_deferred_exit(None)
