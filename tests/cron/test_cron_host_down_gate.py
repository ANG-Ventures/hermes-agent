"""Cron failure relay honours the fleet host-down gate (card t_8c04a5d2).

While a host's owner-deadman latch is armed, a cron delivery bound for #alerts
that is ABOUT that host is demoted to #logs with a ``[host-down: …]`` prefix
and a ledger row — never dropped. The policy mirrors notify.py's
``_host_down_decision`` (hermes-home, card t_0a889b04). These tests drive the
real ``_deliver_result`` choke point with only the network send stubbed.
"""

import contextlib
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cron import scheduler
from cron.scheduler import _deliver_result, _failure_streak_nudge, _summarize_cron_failure_for_delivery

ALERTS = "1480528231286181948"
LOGS = "1480525090331561984"

HOSTS = {
    "hosts": {
        "ace-ai": {
            "ips": ["192.168.1.216"],
            "names": ["ace-ai", "aceai"],
            "latch": "state/ace-ai-deadman/paged",
            "owner": "ace-ai-host-deadman",
            "dependents": ["qbt-private-missingfiles-monitor"],
        },
        "nas": {
            "ips": ["192.168.1.159"],
            "names": ["fleet nas", "nas"],
            "latch": "state/nas-deadman/paged",
            "owner": "nas-host-deadman",
            "dependents": [],
        },
    },
    "transport_signatures": ["Host is down", "rc=255"],
}


@pytest.fixture()
def fleet(tmp_path, monkeypatch):
    root = tmp_path / "fleet"
    (root / "scripts" / "lib").mkdir(parents=True)
    (root / "scripts" / "lib" / "fleet-hosts.json").write_text(json.dumps(HOSTS), encoding="utf-8")
    home = root / "profiles" / "worker"  # profile-scoped home: table found by walking up
    home.mkdir(parents=True)
    monkeypatch.setattr(scheduler, "get_hermes_home", lambda: home)
    return root


def _arm(root, host="ace-ai", since="2026-09-23T21:01:00Z"):
    latch = root / HOSTS["hosts"][host]["latch"]
    latch.parent.mkdir(parents=True, exist_ok=True)
    latch.write_text(since, encoding="utf-8")
    return latch


def _qbt_job(**extra):
    job = {
        "id": "qbt1",
        "name": "qbt-private-missingfiles-monitor",
        "script": "qbt-private-missingfiles-monitor.py",
        "schedule": {"kind": "interval"},
        "failure_streak": 4,
        "deliver": f"discord:{ALERTS}",
    }
    job.update(extra)
    return job


def _deliver(job, content):
    from gateway.config import Platform

    pconfig = MagicMock()
    pconfig.enabled = True
    cfg = MagicMock()
    cfg.platforms = {Platform.DISCORD: pconfig}
    with patch("gateway.config.load_gateway_config", return_value=cfg), \
         patch("tools.send_message_tool._send_to_platform",
               new=AsyncMock(return_value={"success": True})) as send:
        err = _deliver_result(job, content)
    assert err is None
    send.assert_called_once()
    args = send.call_args[0]
    return str(args[2]), args[3]  # chat_id, message


def _failure_content(job, error):
    # Exactly what run_one_job composes for a failed run.
    return _summarize_cron_failure_for_delivery(job, error) + _failure_streak_nudge(job)


def test_a_latch_armed_qbt_failure_routes_to_logs_with_prefix_and_ledger(fleet):
    latch = _arm(fleet)
    job = _qbt_job()
    content = _failure_content(job, "cannot read torrents/info: RuntimeError")
    assert "failed 5 runs in a row" in content  # the streak nudge rides along

    chat, msg = _deliver(job, content)

    assert chat == LOGS
    assert "[host-down: ace-ai since 2026-09-23T21:01:00Z — deferred to ace-ai-host-deadman]" in msg
    assert "failed 5 runs in a row" in msg  # demoted, never dropped
    rows = [json.loads(l) for l in (latch.parent / "suppressed.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["producer"] == "qbt-private-missingfiles-monitor"
    assert rows[0]["head"] and set(rows[0]) == {"ts", "producer", "head"}


def test_b_latch_armed_output_names_a_different_up_host_is_unchanged(fleet):
    latch = _arm(fleet)
    job = _qbt_job(name="nas-scrub", script="nas-scrub.py")
    content = _failure_content(job, "zpool degraded on fleet NAS 192.168.1.159")

    chat, msg = _deliver(job, content)

    assert chat == ALERTS
    assert "[host-down" not in msg
    assert not (latch.parent / "suppressed.jsonl").exists()


def test_c_no_latch_is_unchanged(fleet):
    job = _qbt_job()
    content = _failure_content(job, "cannot read torrents/info: RuntimeError")

    chat, msg = _deliver(job, content)

    assert chat == ALERTS
    assert "[host-down" not in msg


def test_names_only_down_host_defers(fleet):
    _arm(fleet)
    job = _qbt_job(name="other", script="other.py")
    chat, msg = _deliver(job, _failure_content(job, "ssh to ace-ai failed"))
    assert chat == LOGS
    assert "[host-down: ace-ai since" in msg


def test_transport_signature_no_host_named_defers(fleet):
    _arm(fleet)
    job = _qbt_job(name="other", script="other.py")
    chat, _ = _deliver(job, _failure_content(job, "ssh exited rc=255"))
    assert chat == LOGS


def test_owner_deadman_itself_is_exempt(fleet):
    _arm(fleet)
    job = _qbt_job(name="ace-ai-host-deadman", script="ace-ai-host-deadman.py")
    chat, _ = _deliver(job, "ACE-AI is DOWN")
    assert chat == ALERTS


def test_owner_exemption_is_scoped_to_the_host_it_owns(fleet):
    """ace-ai's deadman reporting on a DOWN nas must not bypass nas's gate (#1026 C4)."""
    _arm(fleet)
    nas_latch = _arm(fleet, "nas")
    job = _qbt_job(name="ace-ai-host-deadman", script="ace-ai-host-deadman.py")
    chat, msg = _deliver(job, "rsync to fleet nas 192.168.1.159 failed")
    assert chat == LOGS
    assert "[host-down: nas since" in msg and "deferred to nas-host-deadman" in msg
    assert (nas_latch.parent / "suppressed.jsonl").exists()


def test_owner_note_about_its_own_host_still_pages_with_another_host_down(fleet):
    _arm(fleet)
    _arm(fleet, "nas")
    job = _qbt_job(name="ace-ai-host-deadman", script="ace-ai-host-deadman.py")
    for content in ("ACE-AI is DOWN", "ACE-AI is DOWN; fleet nas also unreachable", "ssh exited rc=255"):
        chat, msg = _deliver(job, content)
        assert chat == ALERTS and "[host-down" not in msg, content


def test_non_alerts_target_untouched(fleet):
    _arm(fleet)
    job = _qbt_job(deliver="discord:999")
    chat, msg = _deliver(job, _failure_content(job, "cannot read torrents/info"))
    assert chat == "999" and "[host-down" not in msg


def test_fail_open_on_corrupt_table(fleet):
    _arm(fleet)
    (fleet / "scripts" / "lib" / "fleet-hosts.json").write_text("{not json", encoding="utf-8")
    job = _qbt_job()
    chat, msg = _deliver(job, _failure_content(job, "cannot read torrents/info"))
    assert chat == ALERTS and "[host-down" not in msg


def test_no_table_is_inert(tmp_path, monkeypatch):
    monkeypatch.setattr(scheduler, "get_hermes_home", lambda: tmp_path)
    job = _qbt_job()
    chat, _ = _deliver(job, "cannot read torrents/info")
    assert chat == ALERTS


def test_ledger_not_written_when_demoted_delivery_fails(fleet):
    """k88: the ledger row counts a DELIVERED deferral; a failed send must not
    leave a row behind (the retry path would otherwise double-count it)."""
    from gateway.config import Platform

    latch = _arm(fleet)
    job = _qbt_job()
    pconfig = MagicMock()
    pconfig.enabled = True
    cfg = MagicMock()
    cfg.platforms = {Platform.DISCORD: pconfig}
    with patch("gateway.config.load_gateway_config", return_value=cfg), \
         patch("tools.send_message_tool._send_to_platform",
               new=AsyncMock(return_value={"error": "Discord send failed"})):
        err = _deliver_result(job, _failure_content(job, "cannot read torrents/info"))
    assert err and "Discord send failed" in err
    assert not (latch.parent / "suppressed.jsonl").exists()


def test_ledger_not_written_when_only_a_same_id_other_platform_target_delivers(fleet):
    """#logs failed; a telegram target with the SAME chat id succeeded. The deferral
    never reached #logs, so no ledger row."""
    from gateway.config import Platform

    latch = _arm(fleet)
    job = _qbt_job(deliver=f"discord:{ALERTS},telegram:{LOGS}")
    pconfig = MagicMock()
    pconfig.enabled = True
    cfg = MagicMock()
    cfg.platforms = {Platform.DISCORD: pconfig, Platform.TELEGRAM: pconfig}

    async def send(platform, pcfg, chat_id, *a, **k):
        if platform == Platform.DISCORD:
            return {"error": "Discord send failed"}
        return {"success": True}

    with patch("gateway.config.load_gateway_config", return_value=cfg), \
         patch("tools.send_message_tool._send_to_platform", new=send):
        err = _deliver_result(job, _failure_content(job, "cannot read torrents/info"))
    assert err and "Discord send failed" in err
    assert not (latch.parent / "suppressed.jsonl").exists()


def test_ledger_row_is_flushed_as_soon_as_logs_delivery_succeeds(fleet):
    """The #logs send landed; the row must be on disk before later targets run,
    so an abort or worker exit during them cannot lose a delivered deferral."""
    from gateway.config import Platform

    latch = _arm(fleet)
    ledger = latch.parent / "suppressed.jsonl"
    job = _qbt_job(deliver=f"discord:{ALERTS},telegram:12345")
    pconfig = MagicMock()
    pconfig.enabled = True
    cfg = MagicMock()
    cfg.platforms = {Platform.DISCORD: pconfig, Platform.TELEGRAM: pconfig}
    seen_at_later_target = []

    async def send(platform, pcfg, chat_id, *a, **k):
        if platform == Platform.TELEGRAM:
            seen_at_later_target.append(ledger.exists())
        return {"success": True}

    with patch("gateway.config.load_gateway_config", return_value=cfg), \
         patch("tools.send_message_tool._send_to_platform", new=send):
        _deliver_result(job, _failure_content(job, "cannot read torrents/info"))
    assert seen_at_later_target == [True]


def test_prefix_rides_only_the_demoted_target(fleet):
    """FleetReview #31: the host-down prefix was applied to the SHARED content,
    so every target (not only the demoted #alerts one) got it."""
    from gateway.config import Platform

    _arm(fleet)
    job = _qbt_job(deliver=f"discord:{ALERTS},discord:999")
    content = _failure_content(job, "cannot read torrents/info: RuntimeError")
    pconfig = MagicMock()
    pconfig.enabled = True
    cfg = MagicMock()
    cfg.platforms = {Platform.DISCORD: pconfig}
    with patch("gateway.config.load_gateway_config", return_value=cfg), \
         patch("tools.send_message_tool._send_to_platform",
               new=AsyncMock(return_value={"success": True})) as send:
        assert _deliver_result(job, content) is None
    sent = {str(c[0][2]): c[0][3] for c in send.call_args_list}
    assert set(sent) == {LOGS, "999"}
    assert "[host-down: ace-ai since" in sent[LOGS]
    assert "[host-down" not in sent["999"]


# ── t_d6eba317 / t_107189b1: a demoted copy deferred to ONLY planned / paused hosts is an agent-log row ─────────────
# 2026-12-02 01:55 PT #logs: "[host-down: nas since 09:45:43Z, deferred to nas-host-deadman] kanban-boards-backup
# rc=1, NAS copy FAILED" while nas sat in a fleet-pause. Routing stays main's (latches only); a planned mark only
# decides whether an already-demoted #logs copy is posted or held. Stand-ins with the contract of hermes-home
# scripts/lib/agent_inbox.py (write_agent_log, logs_split_disabled, load_config) and scripts/lib/host_window.py
# (pause_hold: WINDOW_PHASES, lease_until + GRACE_S; it does not validate paused_at, as the installed one).
AGENT_LIB = '''
import json, os
from pathlib import Path
def logs_split_disabled(root):
    return os.environ.get("NOTIFY_LOGS_AUDIENCE_SPLIT", "").strip() == "0"
def split_disabled(root):
    return True      # the #alerts split is not under test here: an #alerts delivery posts
def load_config(root):
    return {"default_audience": "agent", "human_logs_producers": []}
def audience(producer, message, cfg, explicit=None):
    return "human"
def write_agent_log(root, producer, sev, message, now=None, **extra):
    d = Path(root) / "state" / "agent-logs"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "day.jsonl"
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps({"producer": producer, "sev": sev, "text": message, **extra}) + "\\n")
    return p
'''
HOST_WINDOW_LIB = '''
import json, time
from pathlib import Path
WINDOW_PHASES = ("draining", "paused", "paused-forced", "paused-partial", "resuming")
GRACE_S = 900
def pause_hold(host, root=None, now=None):
    t = time.time() if now is None else now
    try:
        m = json.loads((Path(root) / "state" / "fleet-pause" / host / "manifest.json").read_text())
    except (OSError, ValueError):
        return None
    if m.get("host") != host or m.get("phase") not in WINDOW_PHASES:
        return None
    return m if t < float(m["lease_until"]) + GRACE_S else None
'''
NAS_FAIL = "kanban-boards-backup rc=1, NAS copy FAILED (fleet nas unreachable)"


@pytest.fixture()
def planned_fleet(fleet, monkeypatch):
    (fleet / "scripts" / "lib" / "agent_inbox.py").write_text(AGENT_LIB, encoding="utf-8")
    (fleet / "scripts" / "lib" / "host_window.py").write_text(HOST_WINDOW_LIB, encoding="utf-8")
    monkeypatch.delenv("NOTIFY_LOGS_AUDIENCE_SPLIT", raising=False)
    return fleet


def _pause(root, host="nas", phase="paused", lease_s=3900, age_s=2400, **over):
    import time as _t
    d = root / "state" / "fleet-pause" / host
    d.mkdir(parents=True, exist_ok=True)
    now = int(_t.time())
    m = {"id": f"20261202T091536Z-{host}-1a2b3c4d", "host": host, "phase": phase, "by": "apollo",
         "reason": "pause-all", "paused_at": now - age_s, "lease_until": now - age_s + lease_s}
    m.update(over)
    (d / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
    return d / "manifest.json"


def _mark(root, host="nas", reason="disk swap"):
    import time as _t
    d = root / "state" / "planned-down"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{host}.json").write_text(json.dumps({"since": _t.time() - 60, "until": _t.time() + 3600,
                                                "reason": reason, "by": "apollo"}), encoding="utf-8")


def _backup_job(**extra):
    return _qbt_job(id="kbb1", name="kanban-boards-backup", script="kanban-boards-backup.sh", failure_streak=0,
                    **extra)


@contextlib.contextmanager
def _discord(side_effect=None):
    from gateway.config import Platform

    pconfig = MagicMock()
    pconfig.enabled = True
    cfg = MagicMock()
    cfg.platforms = {Platform.DISCORD: pconfig}
    with patch("gateway.config.load_gateway_config", return_value=cfg), \
         patch("tools.send_message_tool._send_to_platform",
               new=AsyncMock(return_value={"success": True}, side_effect=side_effect)) as send:
        yield send


def _sent(send):
    return [(str(c[0][2]), c[0][3]) for c in send.call_args_list]


def _deliver_any(job, content):
    with _discord() as send:
        err = _deliver_result(job, content)
    assert err is None
    return _sent(send)


def _agent_rows(root):
    p = root / "state" / "agent-logs" / "day.jsonl"
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def test_d_paused_latched_host_cron_failure_is_an_agent_log_row_not_a_logs_post(planned_fleet):
    _arm(planned_fleet, "nas")                     # the latch is armed (12-02: since 09:45:43Z)
    _pause(planned_fleet, "nas")
    job = _backup_job()
    assert _deliver_any(job, _failure_content(job, NAS_FAIL)) == []      # nothing posted anywhere
    rows = _agent_rows(planned_fleet)
    assert len(rows) == 1 and rows[0]["producer"] == "cron:kanban-boards-backup" and rows[0]["held_host"] == "nas"
    assert rows[0]["held_reason"] == "fleet-pause 20261202T091536Z-nas-1a2b3c4d: pause-all"
    assert NAS_FAIL in rows[0]["text"]
    sup = planned_fleet / "state" / "nas-deadman" / "suppressed.jsonl"       # the ledger row stays
    assert [json.loads(l)["producer"] for l in sup.read_text(encoding="utf-8").splitlines()] == ["kanban-boards-backup"]
    assert not job.get("_notification_all_targets_suppressed")   # counts as the #logs copy it replaces


def test_d_planned_down_mark_on_a_latched_host_is_held(planned_fleet):
    _arm(planned_fleet, "nas")
    _mark(planned_fleet, "nas")
    job = _backup_job()
    assert _deliver_any(job, _failure_content(job, NAS_FAIL)) == []
    rows = _agent_rows(planned_fleet)
    assert len(rows) == 1 and rows[0]["held_reason"] == "planned-down: disk swap"


def test_d_unplanned_latch_still_posts_the_demoted_copy(planned_fleet):
    _arm(planned_fleet, "nas")
    job = _backup_job()
    sent = _deliver_any(job, _failure_content(job, NAS_FAIL))
    assert [c for c, _ in sent] == [LOGS] and "[host-down: nas since" in sent[0][1]
    assert _agent_rows(planned_fleet) == [] and not job.get("_notification_all_targets_suppressed")


def test_e_planned_mark_without_a_latch_routes_as_main(planned_fleet):
    _pause(planned_fleet, "nas")                   # rule 1: a mark never arms a host
    job = _backup_job()
    assert [c for c, _ in _deliver_any(job, _failure_content(job, NAS_FAIL))] == [ALERTS]
    _pause(planned_fleet, "nas", lease_s=3600, age_s=3600 + 901)        # expired lease + grace, latched
    _arm(planned_fleet, "nas")
    sent = _deliver_any(job, _failure_content(job, NAS_FAIL))
    assert [c for c, _ in sent] == [LOGS] and "[host-down: nas since" in sent[0][1]
    assert _agent_rows(planned_fleet) == []


def test_e_kill_switch_keeps_the_logs_post(planned_fleet, monkeypatch):
    _arm(planned_fleet, "nas")
    _pause(planned_fleet, "nas")
    monkeypatch.setenv("NOTIFY_LOGS_AUDIENCE_SPLIT", "0")
    job = _backup_job()
    sent = _deliver_any(job, _failure_content(job, NAS_FAIL))
    assert [c for c, _ in sent] == [LOGS] and "[host-down: nas since" in sent[0][1]
    assert _agent_rows(planned_fleet) == []


def test_e_agent_log_write_failure_keeps_the_logs_post(planned_fleet):
    _arm(planned_fleet, "nas")
    _pause(planned_fleet, "nas")
    (planned_fleet / "state" / "agent-logs").write_text("not a directory", encoding="utf-8")
    job = _backup_job()
    assert [c for c, _ in _deliver_any(job, _failure_content(job, NAS_FAIL))] == [LOGS]


def test_held_reason_in_the_agent_log_is_redacted(planned_fleet):
    _arm(planned_fleet, "nas")
    m = _pause(planned_fleet, "nas", reason="rotate OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz0123456789")
    job = _backup_job()
    assert _deliver_any(job, _failure_content(job, NAS_FAIL)) == []
    rows = _agent_rows(planned_fleet)
    assert m.exists() and len(rows) == 1 and "abcdefghijklmnopqrstuvwxyz0123456789" not in json.dumps(rows[0])


def test_held_reason_is_redacted_before_it_is_capped(planned_fleet):
    # Prism 321c52ea1853: capping before redaction cut the closing quote off a JSON password.
    _arm(planned_fleet, "nas")
    head = "fleet-pause 20261202T091536Z-nas-1a2b3c4d: "      # the gate's held_reason label
    tail = ' {"password":"opaque-credential'                  # a 200-char cut lands right after the value
    _pause(planned_fleet, "nas", reason="x" * (200 - len(head) - len(tail)) + tail + '"}')
    job = _backup_job()
    assert _deliver_any(job, _failure_content(job, NAS_FAIL)) == []
    rows = _agent_rows(planned_fleet)
    assert len(rows) == 1 and "opaque-credential" not in json.dumps(rows[0])
    assert len(rows[0]["held_reason"]) <= 200


# ── The six reader cases of the second-vendor read on db044b4c0b0c (t_107189b1). Each fails on that head. ──────────
STUCK_ERR = "Script exited with code 2\nstdout:\nssh to nas failed"


@pytest.fixture()
def incidents(monkeypatch):
    marked = []
    monkeypatch.setattr(scheduler, "_upsert_incident_for_failure", lambda *a, **k: (False, "inc"))
    monkeypatch.setattr(scheduler, "_mark_incident_alerted", marked.append)
    return marked


def _stuck_job(streak, **extra):
    return _backup_job(no_agent=True, last_status="error", last_error=STUCK_ERR, error_repeat_streak=streak, **extra)


def test_reader_1_mixed_unplanned_latch_and_planned_unlatched_host_keeps_alerts(planned_fleet):
    _arm(planned_fleet, "ace-ai")                  # latched, not planned
    _pause(planned_fleet, "nas")                   # planned, not latched
    job = _backup_job()
    sent = _deliver_any(job, "backup to ace-ai and nas failed")
    assert [c for c, _ in sent] == [ALERTS] and _agent_rows(planned_fleet) == []


def test_reader_2_unrelated_identifier_is_not_held(planned_fleet):
    _arm(planned_fleet, "ace-ai")
    _mark(planned_fleet, "nas")
    job = _backup_job()
    sent = _deliver_any(job, "could not parse input field customer-nas-code")
    assert [c for c, _ in sent] == [ALERTS] and _agent_rows(planned_fleet) == []


def test_reader_3_stuck_page_is_never_held(planned_fleet, incidents):
    # The hold was lost across the delivery-queue worker, so the page was never re-issued. Now there is no hold.
    _arm(planned_fleet, "nas")
    _pause(planned_fleet, "nas")
    job = _stuck_job(scheduler._REPEATED_ERROR_PAGE_TICKS - 1)
    with _discord() as send:
        assert scheduler._deliver_crash_failure(job, STUCK_ERR, adapters=None, loop=None) == (None, "delivered")
    sent = _sent(send)
    assert [c for c, _ in sent] == [LOGS] and scheduler._STUCK_PAGE_TAIL in sent[0][1]
    assert _agent_rows(planned_fleet) == [] and incidents == ["inc"]


def test_reader_4_stuck_page_is_alert_once_after_a_partial_fanout(planned_fleet, incidents):
    # A partial fan-out failure left the old pending marker set and re-sent the page every tick.
    job = _stuck_job(scheduler._REPEATED_ERROR_PAGE_TICKS, stuck_page_held=True,
                     deliver=f"discord:{ALERTS},discord:999")
    with _discord() as send:
        assert scheduler._deliver_crash_failure(job, STUCK_ERR, adapters=None, loop=None) == (None, "suppressed_acked")
    assert _sent(send) == []


def test_reader_5_held_copy_counts_as_the_demoted_logs_copy(planned_fleet, incidents, monkeypatch):
    # Operator ruling on t_107189b1: a held copy is accounted exactly as main's demoted #logs copy (delivered,
    # alerted, cooldown started); only where the bytes go differs. Same with and without a findings reroute.
    _arm(planned_fleet, "nas")
    _pause(planned_fleet, "nas")
    monkeypatch.setattr(scheduler, "load_config", lambda: {"cron": {
        "findings_deliver_map": {"discord:999": f"discord:{ALERTS}"}}})
    err = "Script exited with code 1\nstdout:\nssh to nas failed"
    for job in (_backup_job(no_agent=True, deliver="discord:999"), _backup_job(no_agent=True)):
        with _discord() as send:
            assert scheduler._deliver_crash_failure(job, err, adapters=None, loop=None) == (None, "delivered")
        assert _sent(send) == []
    assert incidents == ["inc", "inc"] and len(_agent_rows(planned_fleet)) == 2


def test_reader_6_bad_pause_manifest_is_not_planned_for_that_host_only(planned_fleet):
    _arm(planned_fleet, "ace-ai")
    _pause(planned_fleet, "nas", paused_at="Infinity")
    job = _backup_job()
    sent = _deliver_any(job, "ssh to ace-ai failed")                    # main's demotion survives
    assert [c for c, _ in sent] == [LOGS] and "[host-down: ace-ai since" in sent[0][1]
    _arm(planned_fleet, "nas")
    sent = _deliver_any(job, "ssh to nas failed")                       # the bad manifest does not hold
    assert [c for c, _ in sent] == [LOGS] and _agent_rows(planned_fleet) == []


# ── Second outside read on 12c88d3a7516 (t_107189b1). Each fails on that head. ───────────────────────────────────
def test_reader_p1_muted_findings_reroute_then_unmuted_matches_main(planned_fleet, monkeypatch, tmp_path):
    # No planned mark anywhere. A findings reroute to a target the warning mute hides is "delivered" on main and
    # the incident is alerted; once the mute is lifted the same failure stays inside the repeat cooldown.
    from cron import incidents as inc

    monkeypatch.setattr(inc, "EXECUTIONS_FILE", tmp_path / "cron" / "executions.db")
    cfg = {"cron": {"findings_deliver_map": {"discord:999": "discord:888"}},
           "display": {"suppress_warning_notifications": True}}
    monkeypatch.setattr(scheduler, "load_config", lambda: cfg)
    err = "Script exited with code 1\nstdout:\nqueue depth 41 over 40"
    with _discord() as send:
        out = scheduler._deliver_crash_failure(_backup_job(no_agent=True, deliver="discord:999"), err,
                                               adapters=None, loop=None)
    assert out == (None, "delivered") and _sent(send) == []
    assert [i["state"] for i in inc.list_incidents()] == ["alerted"]
    cfg["display"]["suppress_warning_notifications"] = False
    with _discord() as send:
        out = scheduler._deliver_crash_failure(_backup_job(no_agent=True, deliver="discord:999"), err,
                                               adapters=None, loop=None)
    assert out == (None, "suppressed_acked") and _sent(send) == []


def test_reader_p6_host_window_systemexit_at_load_still_delivers(planned_fleet):
    # A helper that raises SystemExit while loading means "not planned": both targets post as on main.
    (planned_fleet / "scripts" / "lib" / "host_window.py").write_text("raise SystemExit(19)\n", encoding="utf-8")
    _arm(planned_fleet, "nas")
    job = _backup_job(deliver=f"discord:{ALERTS},discord:999")
    sent = dict(_deliver_any(job, _failure_content(job, NAS_FAIL)))
    assert set(sent) == {LOGS, "999"} and "[host-down: nas since" in sent[LOGS]
    assert _agent_rows(planned_fleet) == []
