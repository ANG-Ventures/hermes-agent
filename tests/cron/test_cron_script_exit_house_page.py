"""no_agent script-exit pages render in the house shape (t_4bcf8c20).

Before (09-29, 9 pages in 6 h): "⚠️ Cronjob Failed: X / 🪪 Job ID / ------ / ⚠️ Cron 'X' failed:
Script exited with code 1 stdout: <177 whitespace-collapsed chars>..." -- the subject said twice,
no rc in the subject, the cause truncated mid-word.
After: subject = job + rc, then the script and where its output is saved. No line of the output is
quoted (operator ruling 5, t_03e5947d; upstream 6b6db4ae759: a monitor's ``curl -u user:token`` line
reached chat). Findings (exit 1) optionally re-route via cron.findings_deliver_map.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import cron.scheduler as sched
from cron.scheduler import (
    _compose_run_delivery,
    _deliver_result,
    _findings_deliver_job,
    _repeated_script_error_page,
    _summarize_cron_failure_for_delivery,
)
from hermes_constants import display_hermes_home

ERR = (
    "Script exited with code 1\n"
    "stdout:\n"
    "⚠️ FLEET MODEL DRIFT — 1 finding(s)\n"
    "• .hermes/t_d90b64f2: FAIL host-load brief matches 'Benchmark' without an explicit host constraint\n"
    "fix: add host: to the brief (kanban t_d90b64f2)\n"
    "-------------\n"
    "checked 412 briefs in 3.2s"
)
JOB = {"id": "89c26ec1e405", "name": "fleet-model-drift-watch", "no_agent": True,
       "script": "fleet-model-drift-watch.py",
       "deliver": "discord:1480528231286181948"}


def _log():
    return f"{display_hermes_home()}/cron/output/89c26ec1e405/"


LEAK = "hunter2-app-password"
_CMD = f"curl -u monitor:{LEAK} https://example.test/health"


def test_script_exit_page_names_script_rc_and_log():
    assert _summarize_cron_failure_for_delivery(JOB, ERR).splitlines() == [
        "⚠️ **fleet-model-drift-watch** · rc=1",
        "`fleet-model-drift-watch.py` exited with code 1. Its output is not quoted here because it can hold credentials.",
        f"Log: {_log()} (`hermes cron runs 89c26ec1e405`)",
    ]


@pytest.mark.parametrize("error", [
    f"Script exited with code 1\nstdout:\n{_CMD}\nsecond",
    f"Script exited with code 2\nstderr:\nTraceback (most recent call last):\n  x\nCalledProcessError: {_CMD}",
    f"Script exited with code 1\nstdout:\nwatch: FINDINGS: {_CMD}\nfix: {_CMD}",
    f"Script exited with code 1\nstdout:\nwatch: FINDINGS\n  - {_CMD}",
    f"Script exited with code -15\nKilled by gateway shutdown mid-run\nstderr:\n{_CMD}",
    f"Script execution failed: Command '{_CMD}' could not start",
    f"Script interrupted by the cron script runner's code-skew drain (exit -15). It re-runs.\nstderr:\n{_CMD}",
])
def test_no_output_line_reaches_any_failure_message(error):
    """Ruling 5: the per-run page, the stuck page and the composed delivery all stay free of it."""
    repeat = dict(JOB, last_status="error", last_error=error, error_repeat_streak=2)
    stuck = _repeated_script_error_page(repeat, error)
    assert stuck and "stuck: same error 3 runs in a row" in stuck
    texts = [_summarize_cron_failure_for_delivery(JOB, error), stuck]
    for job in (JOB, repeat):
        texts.append(_compose_run_delivery(
            job, success=False, error=error, final_response=error, output_file=None)[0])
    for text in texts:
        assert text and LEAK not in text and "example.test" not in text, text
        assert _log() in text, text


def test_a_key_pasted_as_the_script_is_not_named():
    page = _summarize_cron_failure_for_delivery(dict(JOB, script=LEAK), ERR)
    assert LEAK not in page and "The script exited with code 1" in page


def test_agent_job_keeps_the_old_summary():
    job = dict(JOB, no_agent=False)
    assert _summarize_cron_failure_for_delivery(job, ERR).startswith("⚠️ Cron 'fleet-model-drift-watch' failed:")


def test_timeout_contract_is_not_reshaped():
    out = _summarize_cron_failure_for_delivery(JOB, "Script timed out after 60s: /x.sh")
    # Merged copy table wording ("its script timed out"); the point is that the runner's timeout
    # contract is never reshaped into the house page.
    assert out.startswith("⚠️ Cron 'fleet-model-drift-watch' failed: its script timed out.")


def _send(job, content):
    from gateway.config import Platform

    pconfig = MagicMock()
    pconfig.enabled = True
    cfg = MagicMock()
    cfg.platforms = {Platform.TELEGRAM: pconfig}
    with patch("gateway.config.load_gateway_config", return_value=cfg), \
         patch("gateway.outbound.send._send_to_platform",
               new=AsyncMock(return_value={"success": True})) as send_mock:
        _deliver_result(job, content, success=False)
    return send_mock.call_args.kwargs.get("content") or send_mock.call_args[0][-1]


def test_wrapper_does_not_restate_the_subject():
    job = dict(JOB, deliver="origin", origin={"platform": "telegram", "chat_id": "1"})
    sent = _send(job, _summarize_cron_failure_for_delivery(JOB, ERR))
    lines = sent.splitlines()
    assert lines[0] == "⚠️ **fleet-model-drift-watch** · rc=1"
    assert "Cronjob Failed" not in sent
    assert lines[-1].startswith("-# cron fleet-model-drift-watch · job 89c26ec1e405")
    assert len(lines) <= 8


def test_wrapper_still_heads_a_non_script_failure():
    job = {"id": "j", "name": "morning-digest", "deliver": "origin",
           "origin": {"platform": "telegram", "chat_id": "1"}}
    assert _send(job, "RuntimeError: boom").startswith("⚠️ **Cronjob Failed: morning-digest**")


def test_stuck_page_is_house_shaped_and_names_script_and_log():
    job = dict(JOB, last_status="error", last_error=ERR, error_repeat_streak=2)
    lines = _repeated_script_error_page(job, ERR).splitlines()
    assert lines[0] == "🚨 **fleet-model-drift-watch** · stuck: same error 3 runs in a row"
    assert lines[1] == "Cause: `fleet-model-drift-watch.py` exited with code 1"
    assert lines[2].startswith("Fix: ")
    assert _log() in lines[3]
    assert len(lines) <= 8


def test_findings_reroute_only_exit1_with_report_when_mapped():
    mapping = {"cron": {"findings_deliver_map": {"discord:1480528231286181948": "discord:1480525090331561984"}}}
    with patch.object(sched, "load_config", return_value=mapping):
        assert _findings_deliver_job(JOB, ERR)["deliver"] == "discord:1480525090331561984"
        blind = ERR.replace("code 1", "code 2")
        assert _findings_deliver_job(JOB, blind)["deliver"] == JOB["deliver"]  # exit 2 still pages
        no_report = "Script exited with code 1\nstderr:\nboom"
        assert _findings_deliver_job(JOB, no_report)["deliver"] == JOB["deliver"]  # exit 1, no report = down
        empty_then_err = "Script exited with code 1\nstdout:\n  \nstderr:\nboom"
        assert _findings_deliver_job(JOB, empty_then_err)["deliver"] == JOB["deliver"]  # blank stdout section
        other = dict(JOB, deliver="discord:1552284606907023370")
        assert _findings_deliver_job(other, ERR)["deliver"] == other["deliver"]  # unmapped target
        assert _findings_deliver_job(dict(JOB, no_agent=False), ERR) is not None
        assert _findings_deliver_job(dict(JOB, no_agent=False), ERR)["deliver"] == JOB["deliver"]
    with patch.object(sched, "load_config", return_value={}):
        assert _findings_deliver_job(JOB, ERR)["deliver"] == JOB["deliver"]  # default: unchanged
