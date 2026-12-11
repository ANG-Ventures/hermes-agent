"""A cron run that ends on its turn cap is recorded as capped and delivered via the failure route.

It used to be delivered as a normal success (last_status "ok") with only a log warning.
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
    monkeypatch.setattr(s, "_deliver_result",
                        lambda job, content, success=True, **kw: seen["deliver"].append((content, success)))
    monkeypatch.setattr(s, "mark_job_run",
                        lambda jid, ok, err=None, **kw: seen["mark"].append((ok, err, kw.get("status"))) or True)
    return seen


def test_capped_run_is_marked_capped_and_delivered_as_failure(monkeypatch):
    seen = _patch(monkeypatch)
    s.run_one_job({"id": "capjob", "name": "nightly", "deliver": "telegram"})

    [(ok, err, status)] = seen["mark"]
    assert ok is False and status == "capped"
    assert "turn limit" in err and "max_iterations_reached(300/300)" in err
    [(content, success)] = seen["deliver"]
    assert success is False  # failure route / failure header
    assert "partial report" in content and "capped" in content


def test_uncapped_run_still_succeeds(monkeypatch):
    seen = _patch(monkeypatch, capped_reason=None)
    s.run_one_job({"id": "okjob", "name": "nightly", "deliver": "telegram"})
    assert seen["mark"] == [(True, None, None)]
    assert seen["deliver"] == [("partial report", True)]


def test_capped_status_does_not_count_as_a_failure_streak():
    job = {"failure_streak": 2, "last_status": "error", "last_error": "x"}
    _record_run_outcome(job, False, "capped: the run ended on its turn limit", None, "capped", "2026-12-11T00:00:00")
    assert job["last_status"] == "capped"
    assert job["failure_streak"] == 2
    assert job["last_error"].startswith("capped")


def test_cap_leaves_the_repeat_error_streak_as_it_was():
    """Prism ba51127bf985: neither reset nor advanced."""
    job = {"failure_streak": 2, "error_repeat_streak": 2, "last_status": "error", "last_error": "x"}
    _record_run_outcome(job, False, "capped: the run ended on its turn limit", None, "capped", "2026-12-11T00:00:00")
    assert job["failure_streak"] == 2
    assert job["error_repeat_streak"] == 2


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


def test_muted_warnings_still_deliver_the_capped_partial_report(tmp_path, monkeypatch):
    """Prism dd98a527fdac: suppress_warning_notifications mutes diagnostics, not a capped run's report."""
    from unittest.mock import patch

    from gateway.config import GatewayConfig, Platform, PlatformConfig

    from cron.scheduler_delivery import _deliver_result

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("display: {suppress_warning_notifications: true}\n")
    config = GatewayConfig()
    config.platforms[Platform.TELEGRAM] = PlatformConfig(enabled=True)
    with patch("gateway.config.load_gateway_config", return_value=config), \
            patch("cron.scheduler_delivery._deliver_standalone") as send:
        capped = {"id": "capjob", "deliver": "telegram:chat", "_capped_report": True}
        assert _deliver_result(capped, "partial report", for_failure=True, success=False) is None
        assert send.call_count == 1
        # A real failure notice is still muted.
        _deliver_result({"id": "failjob", "deliver": "telegram:chat"}, "diagnostic",
                        for_failure=True, success=False)
        assert send.call_count == 1


def test_capped_delivery_marks_the_job_and_clears_the_marker(monkeypatch):
    marks = []
    seen = _patch(monkeypatch)
    monkeypatch.setattr(s, "_deliver_result",
                        lambda job, content, success=True, **kw: marks.append(job.get("_capped_report")))
    job = {"id": "capjob", "name": "nightly", "deliver": "telegram"}
    s.run_one_job(job)
    assert marks == [True]
    assert "_capped_report" not in job
    assert seen["mark"][0][2] == "capped"
