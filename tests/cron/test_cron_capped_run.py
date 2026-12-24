"""A cron run that ends on its turn cap is recorded as a failed run and delivered as one.

It used to be delivered as a normal success (last_status "ok") with only a log warning. Now it
takes the failure delivery path wholesale (route, mute rules, classification, incident, streaks).
No new stored status: last_status is "error" and last_error starts "capped:"; only the notice
head differs.
"""
import cron.scheduler as s
from cron.jobs import _record_run_outcome


def _patch(monkeypatch, *, capped_reason="max_iterations_reached(300/300)", final="partial report"):
    seen = {"deliver": [], "mark": []}

    def fake_run_job(job, *, defer_agent_teardown=None, **kw):
        if capped_reason:
            job["_capped"] = capped_reason  # what run_job sets for a max-iteration handoff
        return (True, "out", final, None)

    monkeypatch.setattr(s, "run_job", fake_run_job)
    monkeypatch.setattr(s, "save_job_output", lambda jid, out: f"/tmp/{jid}.txt")
    # An agent job's notice is queued for the gateway (upstream v0.23.0), not sent from the worker.
    monkeypatch.setattr("cron.delivery_queue.enqueue",
                        lambda execution_id, job, content, *, for_failure=False:
                        seen["deliver"].append((content, not for_failure)) or {"status": "pending"})
    monkeypatch.setattr(s, "_upsert_incident_for_failure",
                        lambda job, err, **kw: seen.setdefault("incident", []).append(err) or (False, None))
    monkeypatch.setattr(s, "mark_job_run",
                        lambda jid, ok, err=None, **kw: seen["mark"].append((ok, err, kw.get("status"))) or True)
    return seen


def test_capped_run_is_marked_failed_with_capped_error_and_delivered_as_failure(monkeypatch):
    seen = _patch(monkeypatch)
    s.run_one_job({"id": "capjob", "name": "nightly", "deliver": "telegram"})

    [(ok, err, status)] = seen["mark"]
    assert ok is False and status is None  # no new stored status: mark_job_run writes "error"
    assert err.startswith("capped: ") and "turn limit" in err and "max_iterations_reached(300/300)" in err
    [(content, success)] = seen["deliver"]
    assert success is False  # failure route / failure header
    assert "partial report" in content and "turn limit" in content


def test_uncapped_run_still_succeeds(monkeypatch):
    seen = _patch(monkeypatch, capped_reason=None)
    s.run_one_job({"id": "okjob", "name": "nightly", "deliver": "telegram"})
    assert seen["mark"] == [(True, None, "delivery_queued")]  # the notice waits in the delivery queue
    assert seen["deliver"] == [("partial report", True)]


def test_capped_run_counts_toward_the_failure_streak():
    job = {"failure_streak": 2, "last_status": "error", "last_error": "x"}
    _record_run_outcome(job, False, "capped: the run ended on its turn limit", None, None, "2026-12-11T00:00:00")
    assert job["last_status"] == "error"
    assert job["failure_streak"] == 3
    assert job["last_error"].startswith("capped")


def test_two_identical_caps_in_a_row_count_as_a_repeat():
    """Prism f25c557fd263: a capped run is a failed run for the repeat streak too."""
    cap = "capped: the run ended on its turn limit (max_iterations_reached(300/300))"
    job = {"last_status": "ok", "last_error": None, "error_repeat_streak": 0, "failure_streak": 0}
    _record_run_outcome(job, False, cap, None, None, "2026-12-11T00:00:00")
    assert job["error_repeat_streak"] == 1
    _record_run_outcome(job, False, cap, None, None, "2026-12-11T01:00:00")
    assert job["error_repeat_streak"] == 2
    assert job["failure_streak"] == 2


def test_cap_and_error_follow_the_same_error_rule():
    cap = "capped: the run ended on its turn limit (max_iterations_reached(300/300))"
    job = {"last_status": "error", "last_error": "boom", "error_repeat_streak": 3}
    _record_run_outcome(job, False, cap, None, None, "2026-12-11T00:00:00")
    assert job["error_repeat_streak"] == 1  # cap after a different error
    _record_run_outcome(job, False, "boom", None, None, "2026-12-11T01:00:00")
    assert job["error_repeat_streak"] == 1  # different error after a cap


def test_capped_run_opens_the_failure_incident_like_any_failed_run(monkeypatch):
    seen = _patch(monkeypatch)
    s.run_one_job({"id": "capjob", "name": "nightly", "deliver": "telegram"})
    [err] = seen["incident"]
    assert "turn limit" in err


def test_capped_delivery_is_the_failure_delivery(monkeypatch):
    """Same route and classification as a failed run: for_failure + success=False, no capped marker."""
    calls = []
    _patch(monkeypatch)
    monkeypatch.setattr("cron.delivery_queue.enqueue",
                        lambda execution_id, job, content, *, for_failure=False:
                        calls.append((dict(job), for_failure)) or {"status": "pending"})
    s.run_one_job({"id": "capjob", "name": "nightly", "deliver": "telegram"})
    [(job, for_failure)] = calls
    assert for_failure is True
    assert not [k for k in job if "capped" in k]


def test_silent_partial_reply_gives_the_notice_head_only(monkeypatch):
    """Prism 1836199c0921: the cron silence token is never report content."""
    seen = _patch(monkeypatch, final="[SILENT]")
    s.run_one_job({"id": "capjob", "name": "nightly", "deliver": "telegram"})
    [(content, _success)] = seen["deliver"]
    assert "[SILENT]" not in content
    assert "turn limit" in content and "Partial result below" not in content


def test_capped_notice_points_to_the_saved_output_file(monkeypatch):
    """Prism 53f14ef1463e: run history alone does not hold the output."""
    seen = _patch(monkeypatch)
    s.run_one_job({"id": "capjob", "name": "nightly", "deliver": "telegram"})
    [(content, _success)] = seen["deliver"]
    assert "/tmp/capjob.txt" in content


def test_muted_warnings_mute_a_capped_run_like_any_failure(tmp_path, monkeypatch):
    """suppress_warning_notifications applies to a capped run exactly as to a failed run."""
    from unittest.mock import patch

    from gateway.config import GatewayConfig, Platform, PlatformConfig

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("display: {suppress_warning_notifications: true}\n")
    config = GatewayConfig()
    config.platforms[Platform.TELEGRAM] = PlatformConfig(enabled=True)
    _patch(monkeypatch)
    from cron.scheduler_delivery import _deliver_result
    monkeypatch.setattr(s, "_deliver_result", _deliver_result)
    with patch("gateway.config.load_gateway_config", return_value=config), \
            patch("cron.scheduler_delivery._deliver_standalone") as send:
        s.run_one_job({"id": "capjob", "name": "nightly", "deliver": "telegram:chat"})
        assert send.call_count == 0
