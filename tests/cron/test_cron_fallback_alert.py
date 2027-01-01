"""Tests for the LOUD cron fallback alert (`_emit_cron_fallback_alert`).

A cross-provider opt-in cron job (e.g. codex-primary digest with an Anthropic
Opus fallback) runs on its primary in the normal case. If the primary fails and
the agent walks the chain to a different provider, the agent records the switch
as `_last_fallback_event`. Cron passes no `status_callback`, so that interactive
announce reaches nobody — `_emit_cron_fallback_alert` closes the gap by reading
the event after the run and firing a deliberate #alerts ping.

Invariants under test:
  INV-3  a fallback that FIRES is never silent in cron.
  INV-4  the alert can never crash the job (best-effort, swallowed).
  INV-5  the alert routes to the alert target, NOT the digest channel.
"""
import pytest

import cron.scheduler as sched


class _FakeAgent:
    def __init__(self, event):
        self._last_fallback_event = event


def _capture_deliver(monkeypatch):
    """Patch _deliver_result to record (job, content, success, wrap_override)."""
    calls = []

    def fake(job, content, success=True, adapters=None, loop=None, wrap_override=None):
        calls.append({
            "job": job, "content": content, "success": success,
            "wrap_override": wrap_override,
        })
        return None  # delivery OK

    monkeypatch.setattr(sched, "_deliver_result", fake)
    return calls


FALLBACK_EVENT = {
    "old_model": "gpt-5.5",
    "new_model": "claude-opus-4-8",
    "old_provider": "openai-codex",
    "new_provider": "claude-app",
    "reason_label": "rate limit",
}

# A job whose ``fallback`` chain DECLARES the model the run fell back to — the
# operator-configured safety net. Firing this is expected/calm (→ #logs).
DECLARED_JOB = {
    "id": "md", "name": "morning-digest", "deliver": "discord:LOGS",
    "fallback": [{"provider": "claude-app", "model": "claude-opus-4-8"}],
}
# A job with NO declared fallback — the agent walked to an undeclared model.
# That is the genuine "shouldn't happen" case (→ #alerts, loud).
UNDECLARED_JOB = {"id": "md", "name": "morning-digest", "deliver": "discord:LOGS"}


def test_declared_fallback_is_calm_and_routes_to_logs(monkeypatch):
    """A DECLARED fallback firing is the safety net working as designed:
    calm wording, routed to #logs — NOT a loud #alerts page."""
    calls = _capture_deliver(monkeypatch)
    agent = _FakeAgent(FALLBACK_EVENT)

    sched._emit_cron_fallback_alert(DECLARED_JOB, agent)

    assert len(calls) == 1
    content = calls[0]["content"]
    # calm, not the 🚨 shouldn't-happen framing
    assert "🚨" not in content
    assert "shouldn't happen" not in content.lower()
    assert "as designed" in content.lower()
    # both models still reported
    assert "claude-opus-4-8" in content and "gpt-5.5" in content
    # WHY the primary failed is surfaced (not guessed)
    assert "rate limit" in content
    # routed to #logs, not #alerts
    assert calls[0]["job"]["deliver"] == sched._DEFAULT_FALLBACK_LOG_DELIVER
    assert calls[0]["job"]["deliver"] != sched._DEFAULT_FALLBACK_ALERT_DELIVER


def test_undeclared_fallback_is_loud_and_routes_to_alerts(monkeypatch):
    """An UNDECLARED provider/model switch is genuinely unexpected: loud 🚨
    framing, routed to #alerts."""
    calls = _capture_deliver(monkeypatch)
    agent = _FakeAgent(FALLBACK_EVENT)

    sched._emit_cron_fallback_alert(UNDECLARED_JOB, agent)

    assert len(calls) == 1
    content = calls[0]["content"]
    assert "🚨" in content
    assert "UNDECLARED" in content.upper()
    # WHY the primary failed is surfaced (not guessed)
    assert "rate limit" in content
    assert calls[0]["job"]["deliver"] == sched._DEFAULT_FALLBACK_ALERT_DELIVER


def test_reason_degrades_gracefully_when_unrecorded(monkeypatch):
    """If the runtime recorded no reason, the notice says so honestly rather
    than guessing a cause."""
    calls = _capture_deliver(monkeypatch)
    event = {k: v for k, v in FALLBACK_EVENT.items() if k != "reason_label"}
    agent = _FakeAgent(event)

    sched._emit_cron_fallback_alert(DECLARED_JOB, agent)

    content = calls[0]["content"]
    assert "unrecorded" in content.lower()
    # must NOT fabricate a specific cause
    assert "rate limit" not in content


def test_alert_fires_when_fallback_event_present(monkeypatch):
    """INV-3: a fired fallback produces exactly one alert (undeclared here)."""
    calls = _capture_deliver(monkeypatch)
    job = {"id": "md", "name": "morning-digest", "deliver": "discord:LOGS"}
    agent = _FakeAgent(FALLBACK_EVENT)

    sched._emit_cron_fallback_alert(job, agent)

    assert len(calls) == 1
    content = calls[0]["content"]
    # carries the full route old→new (provider/model both sides)
    assert "openai-codex/gpt-5.5" in content
    assert "claude-app/claude-opus-4-8" in content
    assert "FALLBACK" in content.upper()
    # delivered UNWRAPPED (no "Cronjob Failed/Response" envelope) — the reported
    # job succeeded on its fallback; the alert is self-contained.
    assert calls[0]["wrap_override"] is False


def test_alert_routes_to_default_alerts_channel_not_digest(monkeypatch):
    """INV-5: an UNDECLARED fallback with no fallback_alert_deliver routes to
    #alerts — NOT the job's own deliver (#logs/digest channel)."""
    calls = _capture_deliver(monkeypatch)
    job = {"id": "md", "name": "morning-digest", "deliver": "discord:LOGS_CHANNEL"}
    agent = _FakeAgent(FALLBACK_EVENT)

    sched._emit_cron_fallback_alert(job, agent)

    alert_deliver = calls[0]["job"]["deliver"]
    assert alert_deliver == sched._DEFAULT_FALLBACK_ALERT_DELIVER
    assert alert_deliver != job["deliver"]


def test_alert_honors_explicit_fallback_alert_deliver(monkeypatch):
    calls = _capture_deliver(monkeypatch)
    job = {
        "id": "md", "name": "morning-digest", "deliver": "discord:LOGS",
        "fallback_alert_deliver": "discord:CUSTOM_ALERTS",
    }
    agent = _FakeAgent(FALLBACK_EVENT)

    sched._emit_cron_fallback_alert(job, agent)

    assert calls[0]["job"]["deliver"] == "discord:CUSTOM_ALERTS"


def test_no_alert_when_no_fallback(monkeypatch):
    """No false positives: the normal (primary-only) run emits nothing."""
    calls = _capture_deliver(monkeypatch)
    job = {"id": "md", "name": "morning-digest", "deliver": "discord:LOGS"}

    # agent with no event attr at all, and agent with explicit None
    sched._emit_cron_fallback_alert(job, _FakeAgent(None))
    sched._emit_cron_fallback_alert(job, object())  # no attr

    assert calls == []


def test_no_alert_when_event_missing_new_model(monkeypatch):
    calls = _capture_deliver(monkeypatch)
    job = {"id": "md", "name": "morning-digest", "deliver": "discord:LOGS"}
    agent = _FakeAgent({"old_model": "gpt-5.5", "new_model": ""})  # incomplete

    sched._emit_cron_fallback_alert(job, agent)

    assert calls == []


def test_alert_never_raises_when_deliver_fails(monkeypatch):
    """INV-4: a raising deliver fn must not propagate — the job stays green."""
    def boom(*a, **k):
        raise RuntimeError("discord 503")

    monkeypatch.setattr(sched, "_deliver_result", boom)
    job = {"id": "md", "name": "morning-digest", "deliver": "discord:LOGS"}
    agent = _FakeAgent(FALLBACK_EVENT)

    # Must return None without raising.
    assert sched._emit_cron_fallback_alert(job, agent) is None


def test_alert_handles_event_missing_providers(monkeypatch):
    """Degrade gracefully to bare model slugs if provider labels are absent."""
    calls = _capture_deliver(monkeypatch)
    job = {"id": "md", "name": "morning-digest", "deliver": "discord:LOGS"}
    agent = _FakeAgent({"old_model": "gpt-5.5", "new_model": "claude-opus-4-8"})

    sched._emit_cron_fallback_alert(job, agent)

    content = calls[0]["content"]
    assert "gpt-5.5" in content and "claude-opus-4-8" in content


# Greptile #385: a PROVIDER-ONLY fallback entry ({"provider": ...}, model omitted) declares
# "any model on this provider is my sanctioned net" — it must count as DECLARED.
PROVIDER_ONLY_JOB = {
    "id": "md", "name": "morning-digest", "deliver": "discord:LOGS",
    "fallback": [{"provider": "claude-app"}],
}


def test_provider_only_fallback_entry_counts_as_declared(monkeypatch):
    """A fallback that lands on ANY model of a provider-only declared entry is the
    configured safety net firing — calm #logs, never a 🚨 #alerts page."""
    calls = _capture_deliver(monkeypatch)
    agent = _FakeAgent(FALLBACK_EVENT)

    sched._emit_cron_fallback_alert(PROVIDER_ONLY_JOB, agent)

    assert len(calls) == 1
    content = calls[0]["content"]
    assert "🚨" not in content
    assert "as designed" in content.lower()
    assert calls[0]["job"]["deliver"] == sched._DEFAULT_FALLBACK_LOG_DELIVER


def test_provider_only_entry_other_provider_still_undeclared():
    """The provider-only arm must not over-match: a fallback onto a DIFFERENT
    provider than the declared one stays UNDECLARED."""
    job = {"id": "md", "fallback": [{"provider": "openai-codex"}]}
    assert sched._fallback_was_declared(job, "claude-app", "claude-opus-4-8") is False


def test_provider_only_entry_missing_runtime_provider_stays_undeclared():
    """With no runtime provider recorded, a provider-only entry cannot vouch for
    the switch — fail toward LOUD (undeclared), never silently calm."""
    job = {"id": "md", "fallback": [{"provider": "claude-app"}]}
    assert sched._fallback_was_declared(job, "", "claude-opus-4-8") is False


# t_1fbc5271: review-disposition-failsafe (pinned claude-dtlr/claude-opus-5-5, no fallback list)
# paged #alerts for claude-dtlr/claude-fable-5-1 -> claude-dtlr/claude-opus-5-5: it ended on its
# own primary. Only a run that ends on a provider/model the job never named pages.

def test_return_to_own_pinned_primary_is_declared(monkeypatch):
    calls = _capture_deliver(monkeypatch)
    job = {"id": "rdf", "name": "review-disposition-failsafe", "deliver": "discord:LOGS",
           "provider": "claude-dtlr", "model": "claude-opus-5-5"}
    event = {"old_provider": "claude-dtlr", "old_model": "claude-fable-5-1",
             "new_provider": "claude-dtlr", "new_model": "claude-opus-5-5",
             "reason_label": "connection dropped"}
    sched._emit_cron_fallback_alert(job, _FakeAgent(event))
    assert len(calls) == 1
    assert "🚨" not in calls[0]["content"]
    assert calls[0]["job"]["deliver"] == sched._DEFAULT_FALLBACK_LOG_DELIVER


@pytest.mark.parametrize("new_provider,new_model", [
    ("claude-app", "claude-opus-5-5"),      # same model, provider the job never named
    ("claude-dtlr", "claude-fable-5-1"),    # own provider, model the job never named
    ("", "claude-opus-5-5"),                # provider unrecorded: cannot vouch, stay loud
])
def test_ending_off_own_primary_stays_undeclared(new_provider, new_model):
    job = {"id": "rdf", "provider": "claude-dtlr", "model": "claude-opus-5-5"}
    assert sched._fallback_was_declared(job, new_provider, new_model) is False


# --- one declared notice per job per day (t_2efae1cd) -----------------------
# 10-06: xai-oauth was walled all day; morning-digest's declared codex fallback fired on
# every run and retry and #logs got the same "Cron fallback used" line 3x.

def test_declared_fallback_posts_once_per_job_per_day(monkeypatch):
    calls = _capture_deliver(monkeypatch)
    for _ in range(3):
        sched._emit_cron_fallback_alert(DECLARED_JOB, _FakeAgent(FALLBACK_EVENT))
    assert len(calls) == 1


def test_declared_notice_reposts_on_a_new_day(monkeypatch):
    from cron.fork_ext import fallback_notice_gate as gate
    calls = _capture_deliver(monkeypatch)
    monkeypatch.setattr(gate, "_today", lambda: "2026-10-06")
    sched._emit_cron_fallback_alert(DECLARED_JOB, _FakeAgent(FALLBACK_EVENT))
    sched._emit_cron_fallback_alert(DECLARED_JOB, _FakeAgent(FALLBACK_EVENT))
    monkeypatch.setattr(gate, "_today", lambda: "2026-10-07")
    sched._emit_cron_fallback_alert(DECLARED_JOB, _FakeAgent(FALLBACK_EVENT))
    assert len(calls) == 2


def test_declared_notice_per_job_and_per_pair(monkeypatch):
    calls = _capture_deliver(monkeypatch)
    other_job = dict(DECLARED_JOB, id="xfb", name="x-feed-brief")
    sched._emit_cron_fallback_alert(DECLARED_JOB, _FakeAgent(FALLBACK_EVENT))
    sched._emit_cron_fallback_alert(other_job, _FakeAgent(FALLBACK_EVENT))
    # a different primary failing over to the same declared model is new information
    other_pair = dict(FALLBACK_EVENT, old_provider="xai-oauth", old_model="grok-4.7")
    sched._emit_cron_fallback_alert(DECLARED_JOB, _FakeAgent(other_pair))
    assert len(calls) == 3


def test_failed_declared_delivery_is_not_recorded(monkeypatch):
    sent = []

    def flaky(job, content, success=True, adapters=None, loop=None, wrap_override=None):
        sent.append(content)
        return "discord down" if len(sent) == 1 else None

    monkeypatch.setattr(sched, "_deliver_result", flaky)
    for _ in range(3):
        sched._emit_cron_fallback_alert(DECLARED_JOB, _FakeAgent(FALLBACK_EVENT))
    assert len(sent) == 2  # the dropped one is retried; the delivered one is not repeated


# t_f238d060: 2026-10-25 a retrying job hit the same undeclared switch every ~10 min and paged
# #alerts 11x with the same line. The first page is still loud; repeats of the same pair that day
# are dropped; a new pair or a new day pages again.

def test_undeclared_fallback_pages_once_per_job_per_pair_per_day(monkeypatch):
    calls = _capture_deliver(monkeypatch)
    for _ in range(3):
        sched._emit_cron_fallback_alert(UNDECLARED_JOB, _FakeAgent(FALLBACK_EVENT))
    assert len(calls) == 1
    assert "🚨" in calls[0]["content"]
    assert calls[0]["job"]["deliver"] == sched._DEFAULT_FALLBACK_ALERT_DELIVER


def test_undeclared_fallback_repages_on_new_pair_or_new_day(monkeypatch):
    from cron.fork_ext import fallback_notice_gate as gate
    calls = _capture_deliver(monkeypatch)
    monkeypatch.setattr(gate, "_today", lambda: "2026-10-25")
    sched._emit_cron_fallback_alert(UNDECLARED_JOB, _FakeAgent(FALLBACK_EVENT))
    other_pair = dict(FALLBACK_EVENT, new_provider="openai-codex", new_model="gpt-5.5-mini")
    sched._emit_cron_fallback_alert(UNDECLARED_JOB, _FakeAgent(other_pair))
    monkeypatch.setattr(gate, "_today", lambda: "2026-10-26")
    sched._emit_cron_fallback_alert(UNDECLARED_JOB, _FakeAgent(other_pair))
    assert len(calls) == 3


@pytest.mark.parametrize("alternate_declared", [False, True])
def test_alternating_fallbacks_do_not_evict_notices(monkeypatch, alternate_declared):
    calls = _capture_deliver(monkeypatch)
    other_pair = dict(FALLBACK_EVENT, new_model="other-model")
    for _ in range(6):
        sched._emit_cron_fallback_alert(UNDECLARED_JOB, _FakeAgent(FALLBACK_EVENT))
        sched._emit_cron_fallback_alert(
            DECLARED_JOB if alternate_declared else UNDECLARED_JOB,
            _FakeAgent(FALLBACK_EVENT if alternate_declared else other_pair),
        )
    assert len(calls) == 2


def test_gate_preserves_legacy_pair_when_adding_another(tmp_path):
    import json
    from cron.fork_ext import fallback_notice_gate as gate

    path = tmp_path / "cron" / gate._STATE_NAME
    path.parent.mkdir()
    path.write_text(json.dumps({"md": {"day": "2026-10-25", "pair": "a -> b"}}))
    gate.mark_noticed(tmp_path, "md", "undeclared: a -> b", "2026-10-25")
    assert gate.already_noticed(tmp_path, "md", "a -> b", "2026-10-25")
    assert gate.already_noticed(tmp_path, "md", "undeclared: a -> b", "2026-10-25")
    gate.mark_noticed(tmp_path, "md", "a -> c", "2026-10-26")
    assert not gate.already_noticed(tmp_path, "md", "a -> b", "2026-10-26")
    assert gate.already_noticed(tmp_path, "md", "a -> c", "2026-10-26")


def test_failed_undeclared_delivery_is_retried(monkeypatch):
    sent = []

    def flaky(job, content, success=True, adapters=None, loop=None, wrap_override=None):
        sent.append(content)
        return "discord down" if len(sent) == 1 else None

    monkeypatch.setattr(sched, "_deliver_result", flaky)
    for _ in range(3):
        sched._emit_cron_fallback_alert(UNDECLARED_JOB, _FakeAgent(FALLBACK_EVENT))
    assert len(sent) == 2  # a dropped page is not recorded as noticed


# --- concurrent writers (Prism P1 on #1807, t_55458885) ----------------------
# Parallel tick threads (cron.max_parallel_jobs) and a CLI `cron run` process can both record a
# delivered notice. Unserialized, each loads the same snapshot and the last replace drops the
# other's record, so that job's notice reposts on its next run.

def test_parallel_marks_keep_every_record(tmp_path, monkeypatch):
    import threading
    import time
    from cron.fork_ext import fallback_notice_gate as gate

    real_load = gate._load

    def slow_load(path):  # widen the read-modify-replace window so an unserialized race is certain
        data = real_load(path)
        time.sleep(0.05)
        return data

    monkeypatch.setattr(gate, "_load", slow_load)
    jobs = [f"job{i}" for i in range(8)]
    threads = [threading.Thread(target=gate.mark_noticed, args=(tmp_path, j, "a -> b", "2026-10-06"))
               for j in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(gate.already_noticed(tmp_path, j, "a -> b", "2026-10-06") for j in jobs)
    assert not list((tmp_path / "cron").glob("*.tmp*"))  # no stray temp files left behind


@pytest.mark.platforms("posix")
def test_mark_waits_for_another_process_lock(tmp_path):
    import fcntl
    import threading
    from cron.fork_ext import fallback_notice_gate as gate

    cron_dir = tmp_path / "cron"
    cron_dir.mkdir()
    holder = open(cron_dir / ".fallback_notice_day.lock", "a+", encoding="utf-8")  # another writer (CLI process) holding it
    fcntl.flock(holder, fcntl.LOCK_EX)
    t = threading.Thread(target=gate.mark_noticed, args=(tmp_path, "md", "a -> b", "2026-10-06"))
    t.start()
    t.join(0.3)
    assert t.is_alive() and not (cron_dir / gate._STATE_NAME).exists()
    holder.close()
    t.join(5)
    assert gate.already_noticed(tmp_path, "md", "a -> b", "2026-10-06")


# --- bounded lock waits (Prism P1 on #1809, t_7b44bcdd) -----------------------
# mark_noticed runs in run_job's finally, before the job result is saved and delivered. A wedged
# writer holding either lock must cost a bounded wait and a skipped update, never the delivery.

@pytest.mark.platforms("posix")
def test_mark_gives_up_on_a_wedged_process_lock(tmp_path, monkeypatch):
    import fcntl
    import threading
    from cron.fork_ext import fallback_notice_gate as gate

    monkeypatch.setattr(gate, "_LOCK_TIMEOUT_SECONDS", 0.3, raising=False)
    cron_dir = tmp_path / "cron"
    cron_dir.mkdir()
    holder = open(cron_dir / ".fallback_notice_day.lock", "a+", encoding="utf-8")  # wedged CLI writer
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        t = threading.Thread(target=gate.mark_noticed, args=(tmp_path, "md", "a -> b", "2026-10-06"),
                             daemon=True)
        t.start()
        t.join(3)
        assert not t.is_alive(), "mark_noticed blocked on a held flock"
        assert not (cron_dir / gate._STATE_NAME).exists()  # skipped, no unlocked write
        assert not gate._thread_lock.locked()  # the in-process lock was released for other jobs
    finally:
        holder.close()
        t.join(5)


def test_mark_gives_up_on_a_busy_thread_lock(tmp_path, monkeypatch):
    import threading
    from cron.fork_ext import fallback_notice_gate as gate

    monkeypatch.setattr(gate, "_LOCK_TIMEOUT_SECONDS", 0.3, raising=False)
    gate._thread_lock.acquire()  # another tick thread wedged inside the critical section
    try:
        t = threading.Thread(target=gate.mark_noticed, args=(tmp_path, "md", "a -> b", "2026-10-06"),
                             daemon=True)
        t.start()
        t.join(3)
        assert not t.is_alive(), "mark_noticed blocked on the in-process lock"
        assert not (tmp_path / "cron" / gate._STATE_NAME).exists()
    finally:
        gate._thread_lock.release()
        t.join(5)


# --- the whole walk, not its last hop (t_e2018056) ----------------------------
# 2026-12-21: a Haiku job went claude-alr -> claude-dtlr -> claude-btpr -> gpt-6.1-terra 13 times and
# the notice said it left claude-btpr, "the pinned primary". Hops go through the real recorder.

ALR, DTLR, BTPR = (("claude-alr", "claude-haiku-5-5"), ("claude-dtlr", "claude-haiku-5-5"),
                   ("claude-btpr", "claude-haiku-5-5"))
TERRA = ("openai-codex", "gpt-6.1-terra")
HAIKU_JOB = {"id": "hk", "name": "haiku-job", "deliver": "discord:LOGS", "provider": ALR[0], "model": ALR[1],
             "fallback": [{"provider": p, "model": m} for p, m in (DTLR, BTPR, TERRA)]}


def _walked(*hops):
    """An agent after real failovers; each hop is (from, to, reason)."""
    import types
    from agent.chat_completion_helpers import _emit_fallback_announce

    agent = types.SimpleNamespace(provider=hops[0][0][0], model=hops[0][0][1])
    for (old_provider, old_model), (new_provider, new_model), reason in hops:
        _emit_fallback_announce(agent, old_model, new_model, new_provider, old_provider=old_provider,
                                reason=reason, announce_enabled=False)
        agent.provider, agent.model = new_provider, new_model
    return agent


THREE_HOPS = ((ALR, DTLR, "overloaded"), (DTLR, BTPR, "rate_limit"), (BTPR, TERRA, "timeout"))


def test_three_hop_chain_names_the_first_route_and_its_reason(monkeypatch):
    calls = _capture_deliver(monkeypatch)
    for _ in range(2):  # still one notice a day
        sched._emit_cron_fallback_alert(HAIKU_JOB, _walked(*THREE_HOPS))
    assert len(calls) == 1
    content = calls[0]["content"]
    assert "`claude-alr/claude-haiku-5-5` → `openai-codex/gpt-6.1-terra` (reason: **provider overloaded**)" in content
    assert "claude-btpr" not in content and "connection dropped" not in content
    assert calls[0]["job"]["deliver"] == sched._DEFAULT_FALLBACK_LOG_DELIVER


def test_single_hop_notice_is_unchanged(monkeypatch):
    calls = _capture_deliver(monkeypatch)
    sched._emit_cron_fallback_alert(HAIKU_JOB, _walked((ALR, TERRA, "overloaded")))
    assert calls[0]["content"] == (
        "↩️ Cron fallback used — `haiku-job` ran on its configured fallback model.\n"
        "`claude-alr/claude-haiku-5-5` → `openai-codex/gpt-6.1-terra` (reason: **provider overloaded**)\n"
        "The pinned primary failed for the reason above, so the run completed on its declared fallback. "
        "This is the safety net working as designed — no action needed.")


def test_a_new_walk_after_the_primary_came_back_starts_over():
    from cron.fork_ext import fallback_route
    agent = _walked((ALR, DTLR, "overloaded"), (ALR, BTPR, "timeout"), (BTPR, TERRA, "rate_limit"))
    assert fallback_route.read(agent)[:2] == ("claude-alr/claude-haiku-5-5", "openai-codex/gpt-6.1-terra")
    assert fallback_route.read(agent).reason == "connection dropped"


def test_output_line_names_the_answering_model_and_is_absent_when_the_own_model_answered():
    from cron.fork_ext import fallback_route
    agent = _walked(*THREE_HOPS)
    assert fallback_route.output_line(agent) == (
        "⚠️ openai-codex/gpt-6.1-terra answered instead of claude-alr/claude-haiku-5-5. "
        "Reason: provider overloaded.")
    agent.provider, agent.model = ALR  # primary restored inside the run
    assert fallback_route.output_line(agent) is None
    assert fallback_route.output_line(object()) is None


def test_output_line_names_a_providers_lane_as_the_config_does():
    """Such a lane runs as provider ``custom`` (t_33a8862a), on either side of the line."""
    from cron.fork_ext import fallback_route
    agent = _walked((("lane-a", "model-a"), ("lane-b", "model-b"), "overloaded"))
    agent.provider, agent.requested_provider = "custom", "lane-b"
    assert fallback_route.output_line(agent) == (
        "⚠️ lane-b/model-b answered instead of lane-a/model-a. Reason: provider overloaded.")
    agent.requested_provider, agent.model = "lane-a", "model-a"  # primary restored inside the run
    assert fallback_route.output_line(agent) is None
