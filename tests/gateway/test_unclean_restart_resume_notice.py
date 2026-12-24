"""After an UNCLEAN prior life, a boot-resumed session must be TOLD why.

Incident 2026-09-20 16:01 (Apollo). The event loop was blocked ~30s writing
``sessions.json`` (``utils.py:230`` ``atomic_replace``); the loop-liveness
watchdog fired ``os._exit(75)`` at 16:01:08 from its own thread. launchd
relaunched the gateway at 16:04:16 and three Discord sessions were boot-resumed
(``PHASE=boot_resume_scheduled ... reason=restart_interrupted``). Their replies
landed at 16:08-16:09 with **no explanation of the seven-minute silence**.

The existing interrupt notice (``_INTERRUPT_REASON_GATEWAY_RESTART =
"Gateway restarting"``) is emitted from the GRACEFUL drain path only. An
``os._exit`` from a watchdog thread runs no drain, so no in-process notice is
possible — the only place that can still speak is the NEXT boot, on the resume
path, before the resumed turn runs.

Contract locked here:

(a) prior life ended UNCLEAN (watchdog exit 75 / SIGKILL / no exit path ran)
    => ONE short notice is posted to the session BEFORE the resumed turn runs,
    naming the time, the exit reason and (when known) the blocking site;
(b) a SIGKILL whose sender the ledger attributed => the notice names the killer;
(c) prior life exited CLEAN => no notice at all (the drain already told them);
(d) two resumes of the same session in one boot => exactly ONE notice;
(e) the send raising => the resume still runs, the error is logged.

Hermetic: pure predicates plus the real ``GatewayRunner`` methods driven
in-process against a temp home. No gateway process is ever spawned.
"""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest
from datetime import datetime

from gateway.fork_ext.unclean_restart_notice import (
    UNCLEAN_NOTICE_RESUME_REASONS,
    PriorLifeVerdict,
    claim_restart_notice,
    classify_prior_life,
    format_restart_notice,
    get_restart_notice_ledger_path,
    read_last_event_loop_blocked_site,
    read_planned_restart,
    read_planned_restart_for_sentinel,
    prior_life_reference_at,
    planned_restart_detail,
    PLANNED_RESTART_WINDOW_S,
)
from gateway.run import GatewayRunner
from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source

_KEY = "agent:main:telegram:dm:123456:u1"

# What this boot's sentinel looks like after lifecycle_ledger._claim_sentinel
# carried the previous life's verdict forward.
_WATCHDOG_SENTINEL = {
    "phase": "running",
    "pid": 4242,
    "started_at": "2026-09-20T23:04:16+00:00",
    "prior_phase": "exited",
    "prior_exit_code": 75,
    "prior_exit_reason": "loop_liveness_watchdog",
    "prior_exited_at": "2026-09-20T23:01:08+00:00",
}

_SIGKILL_SENTINEL = {
    "phase": "running",
    "pid": 4243,
    "started_at": "2026-09-20T23:04:16+00:00",
    "prior_unclean_exit": True,
    "prior_killer": "SIGKILL",
    "prior_kill_sender": "Python[35502]",
    "prior_kill_sender_label": "ai.hermes.gateway-watchdog",
    "prior_exited_at": "2026-09-20T23:01:08+00:00",
}

_CLEAN_SENTINEL = {
    "phase": "running",
    "pid": 4244,
    "started_at": "2026-09-20T23:04:16+00:00",
    "prior_phase": "exited",
    "prior_exit_code": 0,
    "prior_exit_reason": "graceful_shutdown",
    "prior_exited_at": "2026-09-20T23:01:08+00:00",
}


# --------------------------------------------------------------------------
# (1) Pure classification + formatting
# --------------------------------------------------------------------------


def test_watchdog_exit_75_is_unclean_and_names_reason_and_site():
    verdict = classify_prior_life(
        _WATCHDOG_SENTINEL, site="utils.py:230 atomic_replace"
    )
    assert verdict.unclean is True
    assert verdict.exit_code == 75
    assert verdict.exit_reason == "loop_liveness_watchdog"
    assert verdict.boot_id == "2026-09-20T23:04:16+00:00"

    text = format_restart_notice(verdict)
    assert text
    # the time of the DEATH, not of the boot
    assert "23:01" in text
    assert "exit 75" in text
    assert "event loop blocked" in text
    assert "utils.py:230 atomic_replace" in text
    assert "resuming" in text.lower()
    # one short message, not a wall
    assert text.count("\n") == 0
    assert len(text) < 320


def test_sigkill_prior_life_names_the_killer_and_sender_label():
    verdict = classify_prior_life(_SIGKILL_SENTINEL, site=None)
    assert verdict.unclean is True
    assert verdict.killer == "SIGKILL"

    text = format_restart_notice(verdict)
    assert text
    assert "SIGKILL" in text
    assert "ai.hermes.gateway-watchdog" in text
    assert "23:01" in text


def test_clean_prior_exit_produces_no_notice():
    verdict = classify_prior_life(_CLEAN_SENTINEL, site=None)
    assert verdict.unclean is False
    assert format_restart_notice(verdict) is None


def test_missing_or_empty_sentinel_is_not_treated_as_unclean():
    for sentinel in (None, {}, {"phase": "running"}):
        verdict = classify_prior_life(sentinel, site=None)
        assert verdict.unclean is False
        assert format_restart_notice(verdict) is None


def test_unattributed_unclean_exit_still_notifies_without_inventing_a_cause():
    verdict = classify_prior_life(
        {
            "phase": "running",
            "started_at": "2026-09-20T23:04:16+00:00",
            "prior_unclean_exit": True,
            "prior_killer": "unattributed",
            "prior_exited_at": "2026-09-20T23:01:08+00:00",
        },
        site=None,
    )
    assert verdict.unclean is True
    text = format_restart_notice(verdict)
    assert text
    assert "SIGKILL" not in text
    assert "exit 75" not in text


def test_restart_interrupted_is_the_gated_resume_reason():
    assert "restart_interrupted" in UNCLEAN_NOTICE_RESUME_REASONS
    assert "restart_consumed" not in UNCLEAN_NOTICE_RESUME_REASONS


def test_event_loop_blocked_site_is_read_from_the_log_tail(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir(parents=True)
    (logs / "gateway.log").write_text(
        "noise\n"
        "PHASE=event_loop_blocked platform=discord seconds=30 "
        "site=utils.py:230 atomic_replace\n"
        "more noise\n",
        encoding="utf-8",
    )
    assert read_last_event_loop_blocked_site(tmp_path) == "utils.py:230 atomic_replace"


def test_event_loop_blocked_site_absent_is_none(tmp_path):
    assert read_last_event_loop_blocked_site(tmp_path) is None


# --------------------------------------------------------------------------
# (2) Idempotency ledger — once per session per boot
# --------------------------------------------------------------------------


def test_notice_ledger_claims_once_per_session_per_boot(tmp_path):
    assert claim_restart_notice("boot-A", _KEY, home=tmp_path) is True
    assert claim_restart_notice("boot-A", _KEY, home=tmp_path) is False
    # a different session in the same boot still gets its own notice
    assert claim_restart_notice("boot-A", "other:key", home=tmp_path) is True
    # a NEW boot resets the ledger (a crash loop must re-notify each boot)
    assert claim_restart_notice("boot-B", _KEY, home=tmp_path) is True
    assert claim_restart_notice("boot-B", _KEY, home=tmp_path) is False

    payload = json.loads(
        get_restart_notice_ledger_path(tmp_path).read_text(encoding="utf-8")
    )
    assert payload["boot_id"] == "boot-B"
    assert payload["notified"] == [_KEY]


def test_notice_ledger_survives_a_corrupt_file(tmp_path):
    path = get_restart_notice_ledger_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    # fail-open: a corrupt ledger must not silence the notice
    assert claim_restart_notice("boot-A", _KEY, home=tmp_path) is True
    assert claim_restart_notice("boot-A", _KEY, home=tmp_path) is False


# --------------------------------------------------------------------------
# (3) Runner wiring — the notice lands BEFORE the resumed turn
# --------------------------------------------------------------------------


def _resume_runner(tmp_path, sentinel, site=None):
    runner, adapter = make_restart_runner()
    for name in (
        "_run_startup_resume_event",
        "_maybe_notify_unclean_restart",
        "_prior_life_verdict",
        "_session_state",
        "_peek_session_state",
        "_release_running_agent_state",
        "_clear_pending_boot_resume",
        "_thread_metadata_for_target",
    ):
        setattr(runner, name, getattr(GatewayRunner, name).__get__(runner, GatewayRunner))
    runner._pending_boot_resumes = {}
    runner._startup_resume_active = set()
    runner._startup_resume_modes = {}
    runner._unclean_restart_home = tmp_path
    runner._unclean_restart_sentinel = sentinel
    runner._unclean_restart_site = site
    return runner, adapter


def _resume_event():
    from gateway.platforms.base import MessageEvent, MessageType

    return MessageEvent(
        text="",
        message_type=MessageType.TEXT,
        source=make_restart_source(),
        internal=True,
    )


class _OrderRecordingAdapter:
    """Records the interleaving of notice sends and the resumed dispatch."""

    def __init__(self, inner):
        self._inner = inner
        self.order: list[str] = []
        self.sent: list[str] = []
        self._session_tasks: dict = {}

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.order.append("send")
        self.sent.append(content)
        return await self._inner.send(
            chat_id, content, reply_to=reply_to, metadata=metadata
        )

    async def handle_message(self, event):
        self.order.append("handle_message")
        return None

    def __getattr__(self, name):
        return getattr(self._inner, name)


@pytest.mark.asyncio
async def test_notice_is_posted_before_the_resumed_turn_runs(tmp_path):
    """(a) the incident shape: exit 75 => one notice, then the resume turn."""
    runner, base_adapter = _resume_runner(
        tmp_path, _WATCHDOG_SENTINEL, site="utils.py:230 atomic_replace"
    )
    adapter = _OrderRecordingAdapter(base_adapter)

    await runner._run_startup_resume_event(
        adapter, _resume_event(), _KEY, resume_reason="restart_interrupted"
    )

    assert adapter.order == ["send", "handle_message"], adapter.order
    assert len(adapter.sent) == 1
    notice = adapter.sent[0]
    assert "23:01" in notice
    assert "exit 75" in notice
    assert "utils.py:230 atomic_replace" in notice


@pytest.mark.asyncio
async def test_sigkill_notice_names_the_killer_through_the_runner(tmp_path):
    """(b) killer/sender attribution survives the wiring, not just the formatter."""
    runner, base_adapter = _resume_runner(tmp_path, _SIGKILL_SENTINEL)
    adapter = _OrderRecordingAdapter(base_adapter)

    await runner._run_startup_resume_event(
        adapter, _resume_event(), _KEY, resume_reason="restart_interrupted"
    )

    assert len(adapter.sent) == 1
    assert "SIGKILL" in adapter.sent[0]
    assert "ai.hermes.gateway-watchdog" in adapter.sent[0]


@pytest.mark.asyncio
async def test_clean_prior_exit_posts_no_notice(tmp_path):
    """(c) the graceful drain already said 'Gateway restarting' — stay quiet."""
    runner, base_adapter = _resume_runner(tmp_path, _CLEAN_SENTINEL)
    adapter = _OrderRecordingAdapter(base_adapter)

    await runner._run_startup_resume_event(
        adapter, _resume_event(), _KEY, resume_reason="restart_interrupted"
    )

    assert adapter.order == ["handle_message"]
    assert adapter.sent == []


@pytest.mark.asyncio
async def test_non_restart_interrupted_reason_posts_no_notice(tmp_path):
    """A self-initiated clean restart resume is not this notice's business."""
    runner, base_adapter = _resume_runner(tmp_path, _WATCHDOG_SENTINEL)
    adapter = _OrderRecordingAdapter(base_adapter)

    await runner._run_startup_resume_event(
        adapter, _resume_event(), _KEY, resume_reason="restart_consumed"
    )

    assert adapter.sent == []


@pytest.mark.asyncio
async def test_two_resumes_in_one_boot_produce_exactly_one_notice(tmp_path):
    """(d) idempotent: a re-scheduled resume (or a crash loop) must not spam."""
    runner, base_adapter = _resume_runner(tmp_path, _WATCHDOG_SENTINEL)
    adapter = _OrderRecordingAdapter(base_adapter)

    for _ in range(2):
        await runner._run_startup_resume_event(
            adapter, _resume_event(), _KEY, resume_reason="restart_interrupted"
        )

    assert adapter.order.count("send") == 1, adapter.order
    assert adapter.order.count("handle_message") == 2


@pytest.mark.asyncio
async def test_send_failure_does_not_block_the_resume(tmp_path, caplog):
    """(e) best-effort: the notice is never allowed to eat the resumed turn."""
    runner, base_adapter = _resume_runner(tmp_path, _WATCHDOG_SENTINEL)
    adapter = _OrderRecordingAdapter(base_adapter)

    async def _boom(*_a, **_kw):
        adapter.order.append("send_raised")
        raise RuntimeError("discord 503")

    adapter.send = _boom

    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        await runner._run_startup_resume_event(
            adapter, _resume_event(), _KEY, resume_reason="restart_interrupted"
        )

    assert adapter.order == ["send_raised", "handle_message"], adapter.order
    assert any(
        "unclean-restart notice" in r.getMessage().lower() for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


@pytest.mark.asyncio
async def test_notice_failure_inside_classification_is_swallowed(tmp_path):
    """A malformed sentinel must not take the resume down with it."""
    runner, base_adapter = _resume_runner(tmp_path, {"phase": ["not", "a", "string"]})
    adapter = _OrderRecordingAdapter(base_adapter)

    await runner._run_startup_resume_event(
        adapter, _resume_event(), _KEY, resume_reason="restart_interrupted"
    )

    assert "handle_message" in adapter.order


# --------------------------------------------------------------------------
# (4) The lifecycle ledger must carry the prior life's exit info forward
# --------------------------------------------------------------------------


def test_claim_sentinel_carries_prior_watchdog_exit_forward(tmp_path):
    """Without this, an exit-75 life is invisible to the next boot.

    ``shutdown_watchdog`` calls ``mark_exited(75, reason=...)`` before
    ``os._exit``, so the sentinel reads ``phase=exited`` and
    ``detect_unclean_exit`` correctly returns None — the death is *recorded*
    but the record is then overwritten by the next boot's claim.
    """
    from gateway.lifecycle_ledger import (
        get_lifecycle_sentinel_path,
        mark_exited,
        record_startup,
    )

    mark_exited(75, reason="loop_liveness_watchdog", home=tmp_path)
    record_startup(home=tmp_path)

    sentinel = json.loads(
        get_lifecycle_sentinel_path(tmp_path).read_text(encoding="utf-8")
    )
    assert sentinel["phase"] == "running"
    assert sentinel["prior_exit_code"] == 75
    assert sentinel["prior_exit_reason"] == "loop_liveness_watchdog"
    assert sentinel["prior_phase"] == "exited"

    verdict = classify_prior_life(sentinel, site=None)
    assert verdict.unclean is True
    assert "exit 75" in (format_restart_notice(verdict) or "")


def test_claim_sentinel_carries_a_graceful_exit_forward_as_clean(tmp_path):
    from gateway.lifecycle_ledger import (
        get_lifecycle_sentinel_path,
        mark_exited,
        record_startup,
    )

    mark_exited(0, reason="graceful_shutdown", home=tmp_path)
    record_startup(home=tmp_path)

    sentinel = json.loads(
        get_lifecycle_sentinel_path(tmp_path).read_text(encoding="utf-8")
    )
    assert sentinel["prior_exit_reason"] == "graceful_shutdown"
    assert classify_prior_life(sentinel, site=None).unclean is False


# --------------------------------------------------------------------------
# Planned-restart suppression (2026-09-22)
# --------------------------------------------------------------------------

def _ledger(tmp_path, rows):
    p = tmp_path / "logs" / "gateway-restart-ledger.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return p


_WATCHDOG_ENDED = "2026-09-22T03:47:22+00:00"  # prior_exited_at
_WATCHDOG_EPOCH = datetime.fromisoformat(_WATCHDOG_ENDED).timestamp()


def test_kickstart_row_within_window_marks_the_restart_planned(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_PROFILE", "default")
    _ledger(tmp_path, [
        {"event": "intent", "target_profile": "default", "epoch": _WATCHDOG_EPOCH - 100,
         "initiator_profile": "aegis", "token": "abc"},
        {"event": "kickstart", "target_profile": "default", "epoch": _WATCHDOG_EPOCH - 40,
         "initiator_profile": "aegis", "token": "abc"},
    ])
    row = read_planned_restart(_WATCHDOG_ENDED, tmp_path)
    assert row and row["event"] == "kickstart" and row["initiator_profile"] == "aegis"


def test_kickstart_row_for_another_profile_does_not_count(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_PROFILE", "default")
    _ledger(tmp_path, [
        {"event": "kickstart", "target_profile": "aegis", "epoch": _WATCHDOG_EPOCH - 40},
    ])
    assert read_planned_restart(_WATCHDOG_ENDED, tmp_path) is None


def test_kickstart_row_outside_window_does_not_count(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_PROFILE", "default")
    _ledger(tmp_path, [
        {"event": "kickstart", "target_profile": "default",
         "epoch": _WATCHDOG_EPOCH - PLANNED_RESTART_WINDOW_S - 60},
    ])
    assert read_planned_restart(_WATCHDOG_ENDED, tmp_path) is None


def test_missing_or_corrupt_ledger_fails_open(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_PROFILE", "default")
    assert read_planned_restart(_WATCHDOG_ENDED, tmp_path) is None
    p = tmp_path / "logs" / "gateway-restart-ledger.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{not json\n", encoding="utf-8")
    assert read_planned_restart(_WATCHDOG_ENDED, tmp_path) is None
    assert read_planned_restart(None, tmp_path) is None


def test_planned_watchdog_exit_names_who_and_how():
    """The 2026-09-21 20:48 shape: SIGTERM from our own safe-restart, drain timed
    out, shutdown watchdog fired (exit 1). Unclean from the process's view but
    REQUESTED. 2026-09-22 Ace: "can we get a notification in chat if it's related
    to a safe restart or what caused this freeze?" — so ONE line naming the
    initiator and the mechanism, not silence and not the crash phrasing."""
    sentinel = dict(_WATCHDOG_SENTINEL, prior_exit_code=1,
                    prior_exit_reason="shutdown_watchdog")
    verdict = classify_prior_life(
        sentinel, planned={"event": "kickstart", "initiator_profile": "aegis",
                           "detail": "kickstart -k"}
    )
    assert verdict.unclean is True          # the FACT is preserved
    assert verdict.planned is True
    msg = format_restart_notice(verdict)
    assert msg is not None
    assert "by aegis" in msg and "kickstart -k" in msg and "planned" in msg, msg
    assert "UNPLANNED" not in msg and "exit 1" not in msg and "watchdog" not in msg, msg
    assert "\n" not in msg and len(msg) < 200, msg


def test_planned_and_unplanned_notices_are_one_family():
    """Same shape, different verdict word — a reader learns one format."""
    sentinel = dict(_WATCHDOG_SENTINEL, prior_exit_code=1, prior_exit_reason="shutdown_watchdog")
    planned = format_restart_notice(classify_prior_life(
        sentinel, planned={"event": "kickstart", "initiator_profile": "deploy"}))
    unplanned = format_restart_notice(classify_prior_life(sentinel, planned=None))
    assert planned and unplanned
    assert planned.startswith("\U0001f504 Restarted") and unplanned.startswith("\u26a0\ufe0f Restarted")
    assert "planned" in planned and "UNPLANNED" in unplanned
    assert unplanned.endswith("resuming where I left off.") and planned.endswith("resuming where I left off.")


def test_unplanned_watchdog_exit_still_notifies():
    sentinel = dict(_WATCHDOG_SENTINEL, prior_exit_code=1,
                    prior_exit_reason="shutdown_watchdog")
    verdict = classify_prior_life(sentinel, planned=None)
    assert verdict.planned is False
    text = format_restart_notice(verdict)
    assert text and "shutdown watchdog" in text


# --------------------------------------------------------------------------
# SIGKILL at launchd ExitTimeOut: no prior_exited_at (2026-09-24 12:12)
# --------------------------------------------------------------------------
# Aegis full-reloaded Apollo (token f81667c9b917). The old pid never drained in
# 60 s, launchd SIGKILLed it, so no exit path ran and the sentinel carried no
# prior_exited_at. The reference fell back to prior_started_at -- the PREVIOUS
# boot, 70 min before the kickstart row -- and every session was told
# "Restarted -- UNPLANNED" for a restart the ledger fully explained.

_PREV_BOOT = "2026-09-24T18:02:31+00:00"      # prior life began (11:02 PDT)
_KICKSTART_EPOCH = datetime.fromisoformat("2026-09-24T19:11:12+00:00").timestamp()
_THIS_BOOT = "2026-09-24T19:12:27+00:00"      # new life began (12:12 PDT)

_SIGKILLED_AT_EXIT_TIMEOUT = {
    "phase": "running",
    "pid": 45339,
    "started_at": _THIS_BOOT,
    "prior_unclean_exit": True,
    "prior_killer": "unattributed",
    "prior_kill_attribution_reason": "probe_timeout",
    "prior_started_at": _PREV_BOOT,
}


def _aegis_full_reload_rows(pid_before=99678):
    common = {"target_profile": "default", "initiator_profile": "aegis",
              "token": "f81667c9b917", "full_reload": True, "pid_before": pid_before}
    return [
        dict(common, event="intent", epoch=_KICKSTART_EPOCH - 94,
             busy_policy="interrupt",
             detail="origin_source=flags resolved_via=external"),
        dict(common, event="kickstart", epoch=_KICKSTART_EPOCH, detail="full-reload"),
        dict(common, event="reconnected", epoch=_KICKSTART_EPOCH + 67, pid_after=45339),
    ]


def test_sigkilled_prior_life_with_ledger_kickstart_is_planned(tmp_path, monkeypatch):
    """AC(1): no prior_exited_at, kickstart 70 min after prior_started_at -> planned by aegis."""
    monkeypatch.setenv("HERMES_PROFILE", "default")
    _ledger(tmp_path, _aegis_full_reload_rows())
    row = read_planned_restart_for_sentinel(_SIGKILLED_AT_EXIT_TIMEOUT, tmp_path)
    assert row is not None and row["event"] == "kickstart"
    verdict = classify_prior_life(_SIGKILLED_AT_EXIT_TIMEOUT, planned=row)
    assert verdict.planned is True and verdict.planned_by == "aegis"
    msg = format_restart_notice(verdict)
    assert msg and "by aegis (full-reload)" in msg and "UNPLANNED" not in msg, msg


def test_sigkilled_prior_life_without_ledger_row_stays_unplanned(tmp_path, monkeypatch):
    """AC(2) negative control: nothing in the ledger -> still UNPLANNED."""
    monkeypatch.setenv("HERMES_PROFILE", "default")
    assert read_planned_restart_for_sentinel(_SIGKILLED_AT_EXIT_TIMEOUT, tmp_path) is None
    _ledger(tmp_path, [])
    row = read_planned_restart_for_sentinel(_SIGKILLED_AT_EXIT_TIMEOUT, tmp_path)
    assert row is None
    msg = format_restart_notice(classify_prior_life(_SIGKILLED_AT_EXIT_TIMEOUT, planned=row))
    assert msg and "UNPLANNED" in msg


def test_reference_never_falls_back_to_the_previous_boot_start():
    assert prior_life_reference_at(_SIGKILLED_AT_EXIT_TIMEOUT) == _THIS_BOOT
    hb = dict(_SIGKILLED_AT_EXIT_TIMEOUT, prior_last_heartbeat_at="2026-09-24T19:11:40+00:00")
    assert prior_life_reference_at(hb) == "2026-09-24T19:11:40+00:00"
    exited = dict(hb, prior_exited_at="2026-09-24T19:11:50+00:00")
    assert prior_life_reference_at(exited) == "2026-09-24T19:11:50+00:00"


def test_pid_identity_beats_the_time_window(tmp_path, monkeypatch):
    """A row aimed at the dead pid explains it however long the drain took."""
    monkeypatch.setenv("HERMES_PROFILE", "default")
    far = [dict(r, epoch=r["epoch"] - 3600) for r in _aegis_full_reload_rows()]
    _ledger(tmp_path, far)
    sentinel = dict(_SIGKILLED_AT_EXIT_TIMEOUT, prior_pid=99678)
    row = read_planned_restart_for_sentinel(sentinel, tmp_path)
    assert row is not None and row["event"] == "kickstart"
    # ...but only for THAT pid, and never a row written after this boot.
    assert read_planned_restart_for_sentinel(dict(sentinel, prior_pid=11111), tmp_path) is None
    late = [dict(r, epoch=_KICKSTART_EPOCH + 7200) for r in _aegis_full_reload_rows()]
    _ledger(tmp_path, late)
    assert read_planned_restart_for_sentinel(sentinel, tmp_path) is None


def test_intent_resolver_plumbing_is_not_shown_as_the_cause():
    intent = {"event": "intent", "initiator_profile": "aegis", "full_reload": True,
              "detail": "origin_source=flags resolved_via=external"}
    assert planned_restart_detail(intent) == "full-reload"
    kick = {"event": "kickstart", "detail": "full-reload",
            "reason": "ProcessType=Interactive plist fix"}
    assert planned_restart_detail(kick) == "full-reload: ProcessType=Interactive plist fix"
    msg = format_restart_notice(classify_prior_life(
        _SIGKILLED_AT_EXIT_TIMEOUT, planned=dict(kick, initiator_profile="aegis")))
    assert "by aegis (full-reload: ProcessType=Interactive plist fix)" in msg, msg


def test_boot_claim_carries_prior_pid_and_heartbeat_for_a_sigkilled_life(tmp_path, monkeypatch):
    """The sentinel the notice reads must carry the join key and the death time."""
    from gateway import lifecycle_ledger as ll
    from gateway.shutdown_watchdog import get_loop_heartbeat_path

    ll._write_sentinel({"phase": "running", "pid": 99678, "start_time": 1.0,
                        "started_at": _PREV_BOOT}, tmp_path)
    hb = get_loop_heartbeat_path(tmp_path)
    hb.parent.mkdir(parents=True, exist_ok=True)
    hb.write_text(json.dumps({"pid": 99678, "updated_at": "2026-09-24T19:11:40+00:00"}))
    monkeypatch.setattr(ll, "_pid_is_sentinel_owner", lambda *a, **k: False)  # upstream renamed the liveness probe
    evidence = ll.detect_unclean_exit(tmp_path)
    assert evidence is not None
    ll._claim_sentinel(evidence, tmp_path)
    sentinel = json.loads(ll.get_lifecycle_sentinel_path(tmp_path).read_text())
    assert sentinel["prior_pid"] == 99678
    assert sentinel["prior_last_heartbeat_at"] == "2026-09-24T19:11:40+00:00"


@pytest.mark.asyncio
async def test_runner_announces_the_sigkilled_safe_restart_as_planned(tmp_path, monkeypatch):
    """End-to-end through GatewayRunner._prior_life_verdict (the site that regressed)."""
    monkeypatch.setenv("HERMES_PROFILE", "default")
    _ledger(tmp_path, _aegis_full_reload_rows())
    runner, base_adapter = _resume_runner(tmp_path, _SIGKILLED_AT_EXIT_TIMEOUT)
    adapter = _OrderRecordingAdapter(base_adapter)
    await runner._run_startup_resume_event(
        adapter, _resume_event(), _KEY, resume_reason="restart_interrupted"
    )
    assert len(adapter.sent) == 1, adapter.sent
    assert "by aegis (full-reload)" in adapter.sent[0], adapter.sent[0]
    assert "UNPLANNED" not in adapter.sent[0]


def test_reason_on_the_intent_row_reaches_the_kickstart_banner(tmp_path, monkeypatch):
    """Banners must NAME the cause: a reason recorded on the intent row of the
    same token is shown next to the kickstart row's mechanism."""
    monkeypatch.setenv("HERMES_PROFILE", "default")
    rows = _aegis_full_reload_rows()
    rows[0]["reason"] = "ProcessType=Interactive plist fix"
    _ledger(tmp_path, rows)
    row = read_planned_restart_for_sentinel(_SIGKILLED_AT_EXIT_TIMEOUT, tmp_path)
    assert row["event"] == "kickstart"
    msg = format_restart_notice(classify_prior_life(_SIGKILLED_AT_EXIT_TIMEOUT, planned=row))
    assert "by aegis (full-reload: ProcessType=Interactive plist fix)" in msg, msg


# --------------------------------------------------------------------------
# Safe-reboot: a planned MACHINE reboot is not UNPLANNED (2026-12-23 13:58)
# --------------------------------------------------------------------------
# Reboot token d3d0b793e1be issued shutdown at 13:57:16 PT; the gateway (pid
# 38177) drained and exited 1/graceful_shutdown at 13:58:01. The reboot path
# wrote no ledger row, so four sessions were told "UNPLANNED (exit 1:
# graceful_shutdown)" for a reboot the owner had approved.

_REBOOT_EPOCH = datetime.fromisoformat("2026-12-23T21:57:16+00:00").timestamp()
_REBOOTED_SENTINEL = {
    "phase": "running",
    "pid": 2288,
    "started_at": "2026-12-23T22:00:57.160282+00:00",
    "prior_phase": "exited",
    "prior_pid": 38177,
    "prior_exit_code": 1,
    "prior_exit_reason": "graceful_shutdown",
    "prior_exited_at": "2026-12-23T21:58:01.616995+00:00",
}


def _reboot_row(**over):
    return dict({"event": "reboot", "target_profile": "default", "initiator_profile": "aegis",
                 "token": "d3d0b793e1be", "epoch": _REBOOT_EPOCH, "pid_before": 38177,
                 "reason": "kernel update"}, **over)


def _reboot_notice(tmp_path, rows):
    _ledger(tmp_path, rows)
    row = read_planned_restart_for_sentinel(_REBOOTED_SENTINEL, tmp_path)
    return format_restart_notice(classify_prior_life(_REBOOTED_SENTINEL, planned=row))


@pytest.mark.asyncio
async def test_runner_announces_a_safe_reboot_as_planned(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_PROFILE", "default")
    _ledger(tmp_path, [_reboot_row()])
    runner, base_adapter = _resume_runner(tmp_path, _REBOOTED_SENTINEL)
    adapter = _OrderRecordingAdapter(base_adapter)
    await runner._run_startup_resume_event(
        adapter, _resume_event(), _KEY, resume_reason="restart_interrupted"
    )
    hhmm = datetime.fromisoformat(_REBOOTED_SENTINEL["prior_exited_at"]).astimezone().strftime("%H:%M")
    assert adapter.sent == [
        f"\U0001f504 Restarted at {hhmm} \u2014 planned machine reboot "
        "(by aegis: kernel update); resuming where I left off."
    ]


def test_reboot_row_outranks_an_earlier_kickstart_of_the_same_pid(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_PROFILE", "default")
    msg = _reboot_notice(tmp_path, [
        _reboot_row(event="kickstart", token="old", epoch=_REBOOT_EPOCH - 600, detail="kickstart -k"),
        _reboot_row(),
    ])
    assert "planned machine reboot (by aegis: kernel update)" in msg, msg


@pytest.mark.parametrize("rows", [
    pytest.param([], id="crash-without-a-row"),
    pytest.param([_reboot_row(target_profile="aegis")], id="another-profile"),
    pytest.param([_reboot_row(pid_before=111)], id="older-pid"),
    pytest.param([_reboot_row(), _reboot_row(event="reboot_cancelled", epoch=_REBOOT_EPOCH + 1)],
                 id="shutdown-refused"),
])
def test_unrelated_reboot_rows_leave_the_notice_unplanned(tmp_path, monkeypatch, rows):
    monkeypatch.setenv("HERMES_PROFILE", "default")
    msg = _reboot_notice(tmp_path, rows)
    assert "UNPLANNED (exit 1: graceful_shutdown)" in msg, msg


def test_a_cancelled_reboot_does_not_hide_a_later_one(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_PROFILE", "default")
    msg = _reboot_notice(tmp_path, [
        _reboot_row(token="t1", epoch=_REBOOT_EPOCH - 900),
        _reboot_row(token="t1", epoch=_REBOOT_EPOCH - 899, event="reboot_cancelled"),
        _reboot_row(),
    ])
    assert "planned machine reboot" in msg, msg
