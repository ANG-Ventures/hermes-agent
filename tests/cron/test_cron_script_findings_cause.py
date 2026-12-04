"""A failed no_agent cron's Cause and its "same error" key come from the FINDINGS it printed (t_c7381202).

Before: browsers-pin-follow's notice quoted its routine first line ("bump: ... -> none") while the
FINDINGS block further down named the fault, and the incident signature (first 200 chars) keyed on
that same routine prefix.
"""
from cron.incidents import _error_signature
from cron.jobs import _record_run_outcome
from cron.scheduler import _repeated_script_error_page, _summarize_cron_failure_for_delivery
from cron.script_findings import failure_key, script_findings

JOB = {"id": "b7f49d0deb15", "name": "browsers-pin-follow", "no_agent": True}


def _err(finding: str, status: str = "bump: pin 476b066d browsers main 476b066d (no open PR) -> none") -> str:
    return (
        "Script exited with code 1\n"
        "stdout:\n"
        f"{status}\n"
        "image ci: equal (image 51ea01f0b439) -> clear quiet\n"
        "studio: install deferred, 1 open lease(s)\n"
        "browsers-pin-follow: FINDINGS\n"
        f"  - {finding}\n"
        "[full output: rtk recall 8cf2c42a7da7]"
    )


def test_status_line_first_findings_later_quotes_the_finding():
    lines = _summarize_cron_failure_for_delivery(JOB, _err("studio install deferred by an open lease")).splitlines()
    assert lines[0] == "⚠️ **browsers-pin-follow** · rc=1"
    assert lines[1] == "browsers-pin-follow: FINDINGS: studio install deferred by an open lease"
    assert not any(ln.startswith("bump:") for ln in lines)


def test_stuck_page_cause_is_the_finding():
    err = _err("studio install deferred by an open lease")
    job = dict(JOB, last_status="error", last_error=err, error_repeat_streak=2)
    page = _repeated_script_error_page(job, err)
    assert "stuck: same error 3 runs in a row" in page
    assert "\nCause: browsers-pin-follow: FINDINGS: studio install deferred by an open lease\n" in page


def test_inline_findings_and_several_items_are_quoted_capped():
    inline = "Script exited with code 1\nstdout:\nhost-lanes-drift: read 4 host(s)\nhost-lanes-drift: FINDINGS: ace-ai:K37, ace-media:K1"
    assert script_findings(inline) == "host-lanes-drift: FINDINGS: ace-ai:K37, ace-media:K1"
    many = _err("a " * 400)
    cause = _summarize_cron_failure_for_delivery(JOB, many).splitlines()[1]
    assert cause.startswith("browsers-pin-follow: FINDINGS: a a") and len(cause) <= 300 and cause.endswith("…")
    two = _err("first item").replace("  - first item\n", "  - first item\n  - second item\n")
    assert script_findings(two) == "browsers-pin-follow: FINDINGS: first item; second item"


def test_different_findings_are_not_the_same_error():
    a, b = _err("studio install deferred by an open lease"), _err("login_on_acquire units not on the configured image")
    assert failure_key(a) != failure_key(b)
    # stuck page: the previous run's different finding resets the streak, so no page
    assert _repeated_script_error_page(dict(JOB, last_status="error", last_error=a, error_repeat_streak=2), b) is None
    # recorded streak
    job = dict(JOB, last_status="error", last_error=a, error_repeat_streak=2)
    _record_run_outcome(job, False, b, None, None, "2026-12-04T06:21:48")
    assert job["error_repeat_streak"] == 1
    # incident grouping: the routine first 200 chars are equal, the signature is not
    assert a[:200] == b[:200]
    assert _error_signature(JOB["id"], a) != _error_signature(JOB["id"], b)


def test_same_finding_under_a_changed_status_line_is_the_same_error():
    a = _err("studio install deferred by an open lease", status="bump: pin 476b066d -> none")
    b = _err("studio install deferred by an open lease", status="bump: pin 8957e5f8 -> none")
    assert a != b and failure_key(a) == failure_key(b)
    job = dict(JOB, last_status="error", last_error=a, error_repeat_streak=1)
    _record_run_outcome(job, False, b, None, None, "2026-12-04T06:21:48")
    assert job["error_repeat_streak"] == 2
    assert _error_signature(JOB["id"], a) == _error_signature(JOB["id"], b)


def test_no_findings_marker_keeps_the_old_rules():
    # no marker: cause = first stdout line (house page, t_4bcf8c20), key = the error byte for byte
    err = "Script exited with code 1\nstdout:\nseat-pace-forecast: 1 seat(s) over threshold (0 new)"
    assert script_findings(err) is None and failure_key(err) == err
    assert _summarize_cron_failure_for_delivery(JOB, err).splitlines()[1] == "seat-pace-forecast: 1 seat(s) over threshold (0 new)"
    # prose that is not the marker
    for text in ("⚠️ FLEET MODEL DRIFT — 1 finding(s)", "fleet-port-lint --tick: NEW FINDINGS (2 class(es), listed above)",
                 "x: FINDINGS"):  # a block marker with no items
        assert script_findings(f"Script exited with code 1\nstderr:\n{text}") is None
    assert failure_key(None) is None and script_findings("Script timed out after 5s: x") is None


def _with_stderr(err: str, stderr: str) -> str:
    head, rest = err.split("\n", 1)
    return f"{head}\nstderr:\n{stderr}\n{rest}"


def test_same_finding_with_a_new_stderr_tail_is_a_new_error():
    # t_7597d9ad: a later step crashing beside an unchanged finding is not "the same error"
    finding = "studio install deferred by an open lease"
    a = _with_stderr(_err(finding), "warning: lease probe slow")
    b = _with_stderr(_err(finding), "Traceback (most recent call last):\n  File \"x.py\", line 3\nKeyError: 'image'")
    assert script_findings(a) == script_findings(b)  # the cause line is still the finding
    assert failure_key(a) != failure_key(b)
    assert failure_key(_err(finding)) != failure_key(b)  # a crash appearing beside the finding too
    assert _repeated_script_error_page(dict(JOB, last_status="error", last_error=a, error_repeat_streak=2), b) is None
    job = dict(JOB, last_status="error", last_error=a, error_repeat_streak=2)
    _record_run_outcome(job, False, b, None, None, "2026-12-04T06:21:48")
    assert job["error_repeat_streak"] == 1
    assert _error_signature(JOB["id"], a) != _error_signature(JOB["id"], b)


def test_same_finding_with_the_same_stderr_tail_is_a_repeat():
    finding = "studio install deferred by an open lease"
    a = _with_stderr(_err(finding, status="bump: pin 476b066d -> none"), "step 1 ok\nKeyError: 'image'")
    # earlier stderr lines and whitespace/case in the tail do not split the streak
    b = _with_stderr(_err(finding, status="bump: pin 8957e5f8 -> none"), "step 1 ok (2s)\n  keyerror:   'image'  ")
    assert failure_key(a) == failure_key(b)
    job = dict(JOB, last_status="error", last_error=a, error_repeat_streak=1)
    _record_run_outcome(job, False, b, None, None, "2026-12-04T06:21:48")
    assert job["error_repeat_streak"] == 2
    assert _error_signature(JOB["id"], a) == _error_signature(JOB["id"], b)
    assert "stuck: same error 3 runs in a row" in _repeated_script_error_page(
        dict(JOB, last_status="error", last_error=a, error_repeat_streak=2), b)


def test_no_marker_with_stderr_keeps_byte_equality():
    err = "Script exited with code 2\nstderr:\nCANNOT-ASSESS: VPN tunnel is not up\nstdout:\nx: ok"
    assert failure_key(err) == err


def test_long_findings_do_not_push_the_stderr_tail_out_of_the_incident_signature():
    # Prism 3fdd9cca7a72: the incident signature reads only the first 200 normalised chars
    out = "Script exited with code 1\nstdout:\nFINDINGS: " + "x" * 200
    a, b = (_with_stderr(out, f"KeyError: {k}") for k in "ab")
    assert failure_key(a) != failure_key(b)
    assert _error_signature(JOB["id"], a) != _error_signature(JOB["id"], b)
    assert _error_signature(JOB["id"], a) == _error_signature(JOB["id"], _with_stderr(out, "  keyerror: A "))


def test_stderr_tail_does_not_displace_findings_in_the_incident_signature():
    # Prism 3fdd9cca7a72 round 2: findings differing late in the 200-char budget stay distinct
    out = "Script exited with code 1\nstdout:\nFINDINGS: " + "x" * 150
    a, b = (_with_stderr(out + k, "KeyError: image") for k in "ab")
    assert _error_signature(JOB["id"], a) != _error_signature(JOB["id"], b)
    # same long findings: different stderr -> different signature, same stderr -> same
    long_out = "Script exited with code 1\nstdout:\nFINDINGS: " + "y" * 400
    c, d, e = (_with_stderr(long_out, s) for s in ("KeyError: a", "KeyError: b", "keyerror:  a "))
    assert _error_signature(JOB["id"], c) != _error_signature(JOB["id"], d)
    assert _error_signature(JOB["id"], c) == _error_signature(JOB["id"], e)


def test_signature_without_stderr_tail_is_unchanged_from_the_prefix_rule():
    import hashlib

    from cron.incidents import _normalize_error
    for err in (_err("studio install deferred by an open lease"), "Script exited with code 2\nstderr:\nboom"):
        want = hashlib.sha256(JOB["id"].encode() + _normalize_error(failure_key(err))[:200].encode()).hexdigest()[:12]
        assert _error_signature(JOB["id"], err) == want


def test_findings_differing_only_past_char_200_are_different_incidents():
    # ruling:t_7597d9ad-signature (b): a FINDINGS block is signed whole, no cut
    out = "Script exited with code 1\nstdout:\nFINDINGS: " + "x" * 300
    a, b = (_with_stderr(out + k, "KeyError: image") for k in "ab")
    assert _error_signature(JOB["id"], a) != _error_signature(JOB["id"], b)
    assert _error_signature(JOB["id"], out + "a") != _error_signature(JOB["id"], out + "b")  # no stderr too
    assert _error_signature(JOB["id"], a) == _error_signature(JOB["id"], _with_stderr(out + "a", "keyerror:  image"))


def test_no_marker_output_differing_only_past_char_200_keeps_one_signature():
    # Pinned on purpose (ruling:t_7597d9ad-signature): raw output with no FINDINGS marker varies run
    # to run (counters, ids, timings), so only its first 200 normalised chars sign. Do not widen it.
    import hashlib

    from cron.incidents import _normalize_error
    head = "Script exited with code 1\nstdout:\n" + "status line " * 20
    a, b = head + "run took 3.1s id=aa11", head + "run took 9.7s id=ff42"
    assert _error_signature(JOB["id"], a) == _error_signature(JOB["id"], b)
    want = hashlib.sha256(JOB["id"].encode() + _normalize_error(a)[:200].encode()).hexdigest()[:12]
    assert _error_signature(JOB["id"], a) == want
