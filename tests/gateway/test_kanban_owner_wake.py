"""Kanban events wake the OWNING operator session (t_1ae0c35b, Ace 2026-10-03 11:05).

Driven through the REAL notifier tick (``GatewayRunner._kanban_notifier_watcher``)
against a REAL ``SessionStore`` (the fake session registry is a store on
tmp_path holding the owner's live session). The handoff turn is captured off
the adapter the wake hands it to. PR health is the one stub (no GitHub).
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from gateway import kanban_home_route as hr
from gateway import kanban_owner_wake as ow
from gateway.config import GatewayConfig, Platform
from gateway.run import GatewayRunner
from gateway.session import SessionSource, SessionStore
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_notify as kbn
from hermes_constants import get_hermes_home
from hermes_state import SessionDB

CHAT = "1553876718639390760"     # #cc-native
OTHER_CHAT = "1502228850338435153"
HUMAN = "117431298246705156"


class Adapter:
    def __init__(self) -> None:
        self.sent: list = []
        self.handled: list = []

    async def send(self, chat_id, text, metadata=None):
        self.sent.append({"chat_id": chat_id, "text": text})

    async def handle_message(self, event):
        self.handled.append(event)
        event._gateway_accepted = True


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    for var in ("HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    assert str(tmp_path) in str(kb.kanban_db_path())
    kb.init_db()
    store = SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())
    store._db = SessionDB(db_path=tmp_path / "state.db")
    owner = store.get_or_create_session(SessionSource(
        platform=Platform.DISCORD, chat_id=CHAT, chat_type="group", user_id=HUMAN,
    ))
    adapter = Adapter()
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = {Platform.DISCORD: adapter}
    runner._kanban_sub_fail_counts = {}
    runner._kanban_dispatcher_lock_handle = object()
    runner.session_store = store
    runner._active_profile_name = lambda: "default"
    health: dict = {}
    # The one state.db read: worker / cron rows have no gateway session key.
    rows = {"20261003_cron_000000": {"source": "cron", "session_key": None},
            "20261003_110000_worker": {"source": "kanban", "session_key": None}}
    monkeypatch.setattr(hr, "read_session_row", lambda sid: rows.get(sid))
    monkeypatch.setattr(ow, "default_pr_health", lambda: (lambda repo, n: health.get((repo, n))))
    return {"store": store, "owner": owner, "adapter": adapter, "runner": runner,
            "health": health, "monkeypatch": monkeypatch}


def _cfg(**kv):
    path = get_hermes_home() / "config.yaml"
    cfg = (yaml.safe_load(path.read_text()) if path.exists() else {}) or {}
    cfg.setdefault("kanban", {}).update(kv)
    path.write_text(yaml.safe_dump(cfg))


def _tick(env):
    runner, mp = env["runner"], env["monkeypatch"]
    runner._running = True
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        if delay == 5:
            return None
        runner._running = False
        await real_sleep(0)

    mp.setattr(asyncio, "sleep", fake_sleep)
    try:
        asyncio.run(runner._kanban_notifier_watcher(interval=1))
    finally:
        mp.setattr(asyncio, "sleep", real_sleep)
    return env["adapter"].handled


def _card(env, *, session="owner", title="card", body=None, parents=()):
    sid = env["owner"].session_id if session == "owner" else session
    with kb.connect_closing() as conn:
        return kb.create_task(conn, boomerang_wake=False, title=title, assignee="worker", session_id=sid,
                              body=body, parents=parents)


def _event(tid, kind, payload=None):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, tid, kind, payload)


def _blocked(tid):
    """A real block leaves the card blocked; the notifier drops a block notice once it is not (t_05badfca)."""
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (tid,))


def _one_turn(env, handled):
    assert len(handled) == 1, [e.text for e in handled]
    ev = handled[0]
    assert ev.internal and ev.allow_gateway_control is False
    assert ev.metadata["gateway_session_key"] == env["owner"].session_key
    assert ev.metadata["gateway_session_id"] == env["owner"].session_id
    assert not ev.metadata.get("gateway_session_strict"), (
        "strict pin drops a queued wake after a compression rotation (Prism P1)")
    assert ev.source.chat_id == CHAT
    assert "Resolve it and get the chain back on track; reply in the home chat" in ev.text
    return ev.text


# --- the five triggers --------------------------------------------------------


def test_a_needs_input_block_wakes_owner_with_reason(env):
    tid = _card(env, title="Phase 4 bracket")
    _event(tid, "blocked", {"kind": "needs_input",
                            "reason": "Need a ruling: E+D, or close as FAIL."})
    text = _one_turn(env, _tick(env))
    assert tid in text and "Phase 4 bracket" in text and "needs_input" in text
    assert '"Need a ruling: E+D, or close as FAIL."' in text


def test_b_precondition_block_wakes_owner_with_reason(env):
    tid = _card(env)
    reason = "Respawn me at or after 07:45 PT 10-03 to collect the verdict."
    _event(tid, "blocked", {"kind": "dependency", "reason": reason})
    text = _one_turn(env, _tick(env))
    assert "precondition" in text and f'"{reason}"' in text


@pytest.mark.parametrize(("kind", "payload"), [
    ("crashed", {"error": "pid 1 exited with code 1"}),
    ("gave_up", {"error": "retries exhausted"}),
    ("stalled", {"progress_age_seconds": 900}),
    ("reclaimed", {"heartbeat_stale": True}),
])
def test_c_stuck_wakes_owner(env, kind, payload):
    tid = _card(env)
    _event(tid, kind, payload)
    text = _one_turn(env, _tick(env))
    assert f"stuck ({kind})" in text and tid in text


def test_d_last_blocker_done_names_ready_children(env):
    p1 = _card(env, title="parent one")
    p2 = _card(env, title="parent two")
    child = _card(env, title="child", parents=[p1, p2])
    with kb.connect_closing() as conn:
        kb.complete_task(conn, p1, summary="first parent done")
    assert _tick(env) == [], "a parent that is NOT the last blocker wakes nobody"
    with kb.connect_closing() as conn:
        kb.complete_task(conn, p2, summary="second parent done")
    text = _one_turn(env, _tick(env))
    assert p2 in text and child in text and "arm or dispatch" in text


def test_e_red_or_dirty_handback_wakes_owner(env):
    env["health"][("ANG-Ventures/hermes-agent", 1700)] = {
        "state": "open", "mergeable_state": "dirty", "failing": ["tests (3.11)"]}
    tid = _card(env)
    with kb.connect_closing() as conn:
        kb.request_review(conn, tid, force=True,
                          summary="PR ANG-Ventures/hermes-agent#1700 ready")
    text = _one_turn(env, _tick(env))
    assert "ANG-Ventures/hermes-agent#1700" in text
    assert "red: tests (3.11)" in text and "dirty" in text


_HEAD = "a" * 40
_RAW_REDS = ["suite gateway", "suite tui", "lint-x"]


def _labels_file(tmp_path, monkeypatch, entry):
    import json as _json
    path = tmp_path / "pr-red-labels.json"
    path.write_text(_json.dumps({"ANG-Ventures/hermes-agent#1710": entry}))
    monkeypatch.setenv(ow.RED_LABELS_STATE_ENV, str(path))
    return path


def _labelled_wake(env, number=1710):
    env["health"][("ANG-Ventures/hermes-agent", number)] = {
        "state": "open", "mergeable_state": "clean", "head": _HEAD, "failing": list(_RAW_REDS)}
    tid = _card(env)
    with kb.connect_closing() as conn:
        kb.request_review(conn, tid, force=True, summary=f"PR ANG-Ventures/hermes-agent#{number} ready")
    return _one_turn(env, _tick(env))


_ENTRY = {"head": _HEAD, "line": "CI reds at aaaaaaaa: OWN 1 (suite gateway) · MAIN 2",
          "counts": {"OWN": 1, "MAIN": 2, "STALE-BASE": 0, "FLAKE": 0}, "own": ["suite gateway"]}


def test_red_handback_with_labels_at_head_lists_own_reds_and_main_count(env, tmp_path, monkeypatch):
    """t_8dc6df3d: a labelled PR's wake names only the OWN reds and counts the MAIN ones."""
    _labels_file(tmp_path, monkeypatch, _ENTRY)
    text = _labelled_wake(env)
    assert "red (OWN): suite gateway; MAIN reds: 2" in text
    assert "suite tui" not in text and "lint-x" not in text


@pytest.mark.parametrize("case", ["other_head", "missing_file", "kill_switch", "all_zero"])
def test_red_handback_labels_fail_open_to_the_full_list(env, tmp_path, monkeypatch, case):
    entry = dict(_ENTRY, head="b" * 40) if case == "other_head" else dict(
        _ENTRY, counts={"OWN": 0, "MAIN": 0}) if case == "all_zero" else _ENTRY
    path = _labels_file(tmp_path, monkeypatch, entry)
    if case == "missing_file":
        path.unlink()
    if case == "kill_switch":
        monkeypatch.setenv(ow.RED_LABELS_ENV, "0")
    text = _labelled_wake(env)
    assert "red: suite gateway, suite tui, lint-x" in text and "OWN" not in text


def test_labelled_red_text_shapes():
    health = {"state": "open", "failing": ["x"], "mergeable_state": "dirty"}
    only_main = {"counts": {"OWN": 0, "MAIN": 3}, "own": []}
    assert ow.pr_is_red_or_dirty(health, only_main) == "red: 0 own (MAIN reds: 3); dirty (merge conflict)"
    stale = {"counts": {"OWN": 7, "MAIN": 0, "STALE-BASE": 2}, "own": [f"s{i}" for i in range(7)]}
    assert ow.pr_is_red_or_dirty({"state": "open", "failing": ["x"]}, stale) == (
        "red (OWN): s0, s1, s2, s3, s4, s5; MAIN reds: 0; STALE-BASE 2: rebase")
    assert ow.pr_is_red_or_dirty({"state": "open", "failing": []}, stale) is None  # green read wins


_CAP_TITLE = "ERROR: no further review: round cap reached, operator finalizes at this head"


@pytest.mark.parametrize("title,want", [
    (_CAP_TITLE, "Prism: no further review at this head (operator finalizes)"),
    ("Prism errored", "Prism check failed"),
    (None, "Prism check failed"),
])
def test_all_zero_label_at_head_with_failing_prism_is_never_red_prism(tmp_path, monkeypatch, title, want):
    """t_265197b1 (home#12163 @ 94859564, 11-15 21:38): a same-head all-zero label entry plus a failing
    Prism check is the round cap or a Prism refusal, not a red of the PR."""
    _labels_file(tmp_path, monkeypatch, {"head": _HEAD, "counts": {"OWN": 0, "MAIN": 0, "STALE-BASE": 0,
                                                                   "FLAKE": 0}, "own": [], "rows": []})
    health = {"state": "open", "mergeable_state": "blocked", "head": _HEAD, "failing": ["prism"],
              "failing_urls": ["https://github.com/o/r/runs/1"], "failing_titles": [title]}
    labels = ow.red_labels_for("ANG-Ventures/hermes-agent", 1710, _HEAD)
    text = ow.pr_is_red_or_dirty(health, labels)
    assert text == f"{want} <https://github.com/o/r/runs/1>"
    assert "red" not in text
    # a non-Prism red next to it stays named (the label did not explain it); dirty still shows
    mixed = dict(health, failing=["prism", "lint-x"], failing_titles=[title, None], mergeable_state="dirty")
    assert ow.pr_is_red_or_dirty(mixed, labels) == (
        f"red: lint-x; {want} <https://github.com/o/r/runs/1>; dirty (merge conflict)")


def test_failing_prism_without_a_same_head_label_keeps_the_old_fallback(tmp_path, monkeypatch):
    """Missing / other-head label entries keep the full failing list (Apollo's ruling on t_265197b1)."""
    health = {"state": "open", "head": _HEAD, "failing": ["prism"], "failing_titles": [_CAP_TITLE]}
    assert ow.pr_is_red_or_dirty(health, None) == "red: prism"
    _labels_file(tmp_path, monkeypatch, {"head": "b" * 40, "counts": {"OWN": 0, "MAIN": 0}, "own": []})
    assert ow.pr_is_red_or_dirty(health, ow.red_labels_for("ANG-Ventures/hermes-agent", 1710, _HEAD)) == (
        "red: prism")


def test_red_handback_on_review_hold_lane_does_not_wake(env):
    """t_54f4fde6: a red handback parked on kanban.review_hold_assignee is no decision yet: no owner wake."""
    _cfg(review_hold_assignee="review-hold")
    env["health"][("ANG-Ventures/hermes-agent", 1702)] = {
        "state": "open", "mergeable_state": "dirty", "failing": ["tests (3.11)"]}
    tid = _card(env)
    with kb.connect_closing() as conn:
        kb.request_review(conn, tid, force=True, reviewer="review-hold",
                          summary="PR ANG-Ventures/hermes-agent#1702 ready")
        assert conn.execute("SELECT assignee FROM tasks WHERE id=?", (tid,)).fetchone()[0] == "review-hold"
    assert _tick(env) == []


def test_hold_handoff_to_operator_wakes_on_red_pr_from_run_metadata(env):
    """t_1e4649b7: the hold -> operator hand-off writes a fresh review_requested; it keeps the implementation
    run, so a PR named only in that run's metadata still wakes the owner when it is red."""
    from hermes_cli import kanban_open_pr as op
    _cfg(review_hold_assignee="review-hold", review_assignee="human:apollo")
    env["monkeypatch"].setattr(op, "_default_query", lambda: (lambda repo, n: {"state": "OPEN"}))
    url = "https://github.com/ANG-Ventures/hermes-agent/pull/1703"
    tid = _card(env)
    with kb.connect_closing() as conn:
        kb.claim_task(conn, tid)
        run_id = conn.execute("SELECT current_run_id FROM tasks WHERE id=?", (tid,)).fetchone()[0]
        assert kb.complete_task(conn, tid, summary="shipped", metadata={"pr_url": url},
                                expected_run_id=run_id) is True
        assert conn.execute("SELECT assignee FROM tasks WHERE id=?", (tid,)).fetchone()[0] == "review-hold"
    assert _tick(env) == []   # parked on the hold: no decision yet
    env["adapter"].handled.clear()
    env["health"][("ANG-Ventures/hermes-agent", 1703)] = {
        "state": "open", "mergeable_state": "clean", "failing": ["tests (3.11)"]}
    with kb.connect_closing() as conn:
        assert kb.assign_task(conn, tid, "human:apollo") is True
        last = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='review_requested' "
                            "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()[0]
        assert "1703" not in last, "the PR must come from the run metadata, not the hand-off summary"
    text = _one_turn(env, _tick(env))
    assert "ANG-Ventures/hermes-agent#1703" in text and "red: tests (3.11)" in text


# --- t_83fe8bf2: a worker that parks its card (scheduled) instead of blocking it -------------------


def _claimed(env, **kw):
    tid = _card(env, **kw)
    with kb.connect_closing() as conn:
        assert kb.claim_task(conn, tid) is not None
        run_id = conn.execute("SELECT current_run_id FROM tasks WHERE id=?", (tid,)).fetchone()[0]
    return tid, run_id


def _set_actor(tid, profile):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_events SET actor_profile = ? WHERE task_id = ? AND kind = 'scheduled'",
                     (profile, tid))


@pytest.mark.parametrize("verb", ["block_deferred", "schedule"])
def test_worker_park_of_its_own_run_wakes_owner(env, verb):
    """t_3ffa8ed9 (11-28): the worker handed back hermes-skills#532, parked the card until 12:01 and no
    notice reached the operator. The worker's own park is a handback: it wakes the owner like a block."""
    tid, run_id = _claimed(env, title="skills PR handback")
    until = int(time.time()) + 6 * 3600
    reason = "Handed back ANG-Ventures/hermes-skills#532; wake me after the merge."
    with kb.connect_closing() as conn:
        if verb == "block_deferred":
            assert kb.block_task(conn, tid, reason=reason, kind="deferred", until=until, expected_run_id=run_id)
        else:
            assert kb.schedule_task(conn, tid, reason=reason, wake_at=until, expected_run_id=run_id)
        assert kb.get_task(conn, tid).status == "scheduled"
    _set_actor(tid, "worker")   # the worker's own profile (assignee == run profile)
    text = _one_turn(env, _tick(env))
    assert tid in text and "skills PR handback" in text and "parked the card until" in text
    assert f'"{reason}"' in text


def test_operator_park_does_not_wake(env):
    """An operator/CLI park synthesizes a run with no claim: not a handback."""
    tid = _card(env)
    with kb.connect_closing() as conn:
        assert kb.schedule_task(conn, tid, reason="read it after the 12-01 reads",
                                wake_at=int(time.time()) + 49 * 3600)
    _set_actor(tid, "default")
    assert _tick(env) == []


def test_operator_parking_a_running_worker_does_not_wake(env):
    """The operator ends the worker's run by parking it: the run was claimed, but the actor is not its worker."""
    tid, _run = _claimed(env)
    with kb.connect_closing() as conn:
        assert kb.schedule_task(conn, tid, reason="operator hold", wake_at=int(time.time()) + 3600)
    _set_actor(tid, "default")
    assert _tick(env) == []


def test_minted_until_does_not_wake(env):
    """``create --until`` (and the dispatcher's own re-schedules) write ``scheduled`` with no run."""
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, boomerang_wake=False, title="later", assignee="worker",
                             session_id=env["owner"].session_id, until=int(time.time()) + 3600)
    _set_actor(tid, "worker")
    assert _tick(env) == []


# --- the three non-triggers -----------------------------------------------------


def test_heartbeat_does_not_wake(env):
    tid = _card(env)
    _event(tid, "heartbeat", {"note": "epoch 3"})
    assert _tick(env) == []


def test_green_handback_does_not_wake(env):
    env["health"][("ANG-Ventures/hermes-agent", 1701)] = {
        "state": "open", "mergeable_state": "clean", "failing": []}
    tid = _card(env)
    with kb.connect_closing() as conn:
        kb.request_review(conn, tid, force=True,
                          summary="PR ANG-Ventures/hermes-agent#1701 green")
    assert _tick(env) == []


def test_done_without_gated_children_does_not_wake(env):
    tid = _card(env)
    with kb.connect_closing() as conn:
        kb.complete_task(conn, tid, summary="shipped")
    assert _tick(env) == []


def test_plain_block_without_precondition_does_not_wake(env):
    tid = _card(env)
    _event(tid, "blocked", {"kind": "dependency", "reason": "flaky"})
    assert _tick(env) == []


# --- coalescing ---------------------------------------------------------------


def test_burst_is_one_turn_and_window_holds_then_lists(env):
    a = _card(env, title="card A")
    b = _card(env, title="card B")
    _event(a, "crashed", {"error": "boom"})
    _event(a, "blocked", {"kind": "needs_input", "reason": "pick one"})
    _event(b, "gave_up", {"error": "out"})
    runner = env["runner"]
    t0 = 1_000_000.0
    state = ow.WakeState(Path(get_hermes_home()) / "gateway" / "t.json")
    state.cursors = {"default": 0}
    n = asyncio.run(ow.tick(runner, now=t0, state=state))
    handled = env["adapter"].handled
    assert n == 1 and len(handled) == 1, "N events across cards for one session = one turn"
    assert a in handled[0].text and b in handled[0].text
    assert "stuck (crashed)" in handled[0].text and "pick one" in handled[0].text
    _event(a, "blocked", {"kind": "needs_input", "reason": "second ask"})
    assert asyncio.run(ow.tick(runner, now=t0 + 60, state=state)) == 0, "inside the 10-min window"
    assert asyncio.run(ow.tick(runner, now=t0 + ow.COALESCE_SECONDS + 1, state=state)) == 1
    assert "second ask" in handled[-1].text and len(handled) == 2


# --- fallback / opt-outs ------------------------------------------------------


@pytest.mark.parametrize("session", [None, "20261003_cron_000000", "operator:apollo",
                                     "20261003_110000_worker"])
def test_card_without_live_operator_home_gets_line_only(env, session):
    tid = _card(env, session=session)
    with kb.connect_closing() as conn:
        kbn.add_notify_sub(conn, task_id=tid, platform="discord", chat_id=OTHER_CHAT,
                           chat_type="group", user_id=HUMAN, delivery_mode="notify")
    _event(tid, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    assert _tick(env) == [], "no turn for a card with no live operator home"
    assert [m["chat_id"] for m in env["adapter"].sent] == [OTHER_CHAT], "today's line still posts"
    assert env["runner"]._kanban_owner_wake_state.pending == {}, "dropped, not held for retry"


def test_non_operator_gateway_never_wakes(env):
    env["runner"]._active_profile_name = lambda: "daedalus"
    tid = _card(env)
    _event(tid, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    assert _tick(env) == []


def test_card_body_wake_off_opts_out(env):
    tid = _card(env, body="do the thing\nwake: off\n")
    _event(tid, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    assert _tick(env) == []


def test_config_knob_off_disables(env):
    _cfg(wake_owner_session=False)
    tid = _card(env)
    _event(tid, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    assert _tick(env) == []


def test_event_made_by_owner_session_is_not_news(env):
    tid = _card(env)
    _event(tid, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_events SET actor_session_id = ? WHERE task_id = ?",
                     (env["owner"].session_id, tid))
    assert _tick(env) == []


def test_notify_wake_sub_on_owner_chat_is_not_doubled(env):
    tid = _card(env)
    # t_156cc147: the sub's wake must be DELIVERED (accepted) to cover the block; a
    # rejected or downgraded one leaves the owner-wake to fire.
    _wake_sub_on_owner_chat(env, tid)
    _blocked(tid)
    _event(tid, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    handled = _tick(env)
    owner_turns = [e for e in handled if (e.metadata or {}).get("kanban_owner_wake")]
    assert owner_turns == [], "the sub's own wake covers a plain block"
    assert len(handled) == 1, "the existing notify+wake path still wakes once"


class AcceptingAdapter(Adapter):
    """Acknowledges an internal wake the way a live platform adapter does."""

    async def handle_message(self, event):
        event._gateway_accepted = True
        self.handled.append(event)


def _wake_sub_on_owner_chat(env, tid):
    accepting = AcceptingAdapter()
    env["runner"].adapters = {Platform.DISCORD: accepting}
    env["adapter"] = accepting
    with kb.connect_closing() as conn:
        kbn.add_notify_sub(conn, task_id=tid, platform="discord", chat_id=CHAT,
                           chat_type="group", user_id=HUMAN, delivery_mode="notify+wake")


def test_red_handback_with_notify_wake_sub_is_one_turn_carrying_the_red(env):
    """t_b1d26df7: one review_requested on a red PR = ONE wake, the red check in it."""
    env["health"][("ANG-Ventures/hermes-agent", 1710)] = {
        "state": "open", "mergeable_state": "clean", "failing": ["logs-noise-emitters"]}
    tid = _card(env)
    _wake_sub_on_owner_chat(env, tid)
    with kb.connect_closing() as conn:
        kb.request_review(conn, tid, force=True, summary="PR ANG-Ventures/hermes-agent#1710 ready")
    handled = _tick(env)
    assert len(handled) == 1, [e.text for e in handled]
    assert not (handled[0].metadata or {}).get("kanban_owner_wake"), "the notifier's wake is the one turn"
    assert "red: logs-noise-emitters" in handled[0].text
    assert "ANG-Ventures/hermes-agent#1710" in handled[0].text


def test_green_handback_with_notify_wake_sub_is_one_plain_turn(env):
    env["health"][("ANG-Ventures/hermes-agent", 1711)] = {
        "state": "open", "mergeable_state": "clean", "failing": []}
    tid = _card(env)
    _wake_sub_on_owner_chat(env, tid)
    with kb.connect_closing() as conn:
        kb.request_review(conn, tid, force=True, summary="PR ANG-Ventures/hermes-agent#1711 green")
    handled = _tick(env)
    assert len(handled) == 1, [e.text for e in handled]
    assert "cannot land" not in handled[0].text


def test_red_handback_owner_wake_stays_when_the_notifier_did_not_carry_it(env):
    """A wake sub alone is not proof: without the notifier's delivered enrichment for
    THIS event id the owner-wake still fires (a duplicate beats a lost red)."""
    env["health"][("ANG-Ventures/hermes-agent", 1712)] = {
        "state": "open", "mergeable_state": "dirty", "failing": []}
    tid = _card(env)
    _wake_sub_on_owner_chat(env, tid)
    with kb.connect_closing() as conn:
        kb.request_review(conn, tid, force=True, summary="PR ANG-Ventures/hermes-agent#1712")
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=_held_state(env, 0))) == 1
    assert "cannot land (ANG-Ventures/hermes-agent#1712 dirty" in env["adapter"].handled[-1].text


def test_red_handback_without_sub_still_gets_the_owner_wake(env):
    env["health"][("ANG-Ventures/hermes-agent", 1713)] = {
        "state": "open", "mergeable_state": "clean", "failing": ["lint"]}
    tid = _card(env)
    with kb.connect_closing() as conn:
        kb.request_review(conn, tid, force=True, summary="PR ANG-Ventures/hermes-agent#1713")
    text = _one_turn(env, _tick(env))
    assert "cannot land (ANG-Ventures/hermes-agent#1713 red: lint)" in text


def test_restart_does_not_replay_history(env):
    tid = _card(env)
    _event(tid, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    assert len(_tick(env)) == 1
    env["runner"]._kanban_owner_wake_state = None  # a fresh gateway life
    assert len(_tick(env)) == 1, "persisted cursor: no replay after restart"


# --- pure ---------------------------------------------------------------------


@pytest.mark.parametrize(("reason", "hit"), [
    ("Respawn me at or after 07:45 PT 10-03", True),
    ("waiting on PR#1651 to merge", True),
    ("deploy: needs the next gateway restart window", True),
    ("Unblock after the next gateway restart window", True),
    ("blocked on ANG-Ventures/hermes-agent#1651", True),
    ("flaky", False),
    ("tests fail", False),
])
def test_precondition_classifier(reason, hit):
    assert ow.names_precondition(reason) is hit


def test_pr_red_or_dirty_pure():
    assert ow.pr_is_red_or_dirty({"state": "open", "mergeable_state": "clean", "failing": []}) is None
    assert ow.pr_is_red_or_dirty({"state": "open", "mergeable_state": "blocked", "failing": []}) is None
    assert ow.pr_is_red_or_dirty({"state": "merged", "failing": ["x"]}) is None
    assert ow.pr_is_red_or_dirty(None) is None
    assert ow.pr_is_red_or_dirty({"state": "open", "failing": ["lint"]}) == "red: lint"


_GATE, _ROLLUP = "Review label gate / Review label gate", "All required checks pass"
# The real annotations on hermes-agent#1770 @ 5422e9c36 (2026-10-05): gate run 111871305156, aggregator 111884312146.
_GATE_ANN = [{"annotation_level": "failure", "message": "Process completed with exit code 1."},
             {"annotation_level": "failure",
              "message": "CI-sensitive changes require the ci-reviewed label. Add the label and re-run this check."}]
_ROLLUP_ANN = [{"annotation_level": "failure", "message": "Process completed with exit code 1."},
               {"annotation_level": "failure", "message": "1 job(s) failed: review-labels"},
               {"annotation_level": "failure",
                "message": "review-labels concluded 'failure'; expected 'success' or 'skipped'"}]


@pytest.mark.parametrize(("failing", "label_only", "labels", "mss", "want"), [
    # t_9479baf8: gate + aggregator, each verified red only for the missing label -> label pending, no wake
    ([_GATE, _ROLLUP], [True, True], [], "blocked", None),
    ([_GATE], [True], ["bug"], "blocked", None),
    # a run that did not verify (other failure reason, unreadable annotations) still wakes
    ([_GATE, _ROLLUP], [True, False], [], "blocked", f"red: {_GATE}, {_ROLLUP}"),
    ([_GATE, _ROLLUP], [False, True], [], "blocked", f"red: {_GATE}, {_ROLLUP}"),
    ([_GATE, _ROLLUP], None, [], "blocked", f"red: {_GATE}, {_ROLLUP}"),          # never verified
    ([_GATE, _ROLLUP, _ROLLUP], [True, True], [], "blocked",                      # a verdict missing per run
     f"red: {_GATE}, {_ROLLUP}, {_ROLLUP}"),
    # labelled and STILL red: the gate re-ran after the label and failed -> a real red
    ([_GATE, _ROLLUP], [True, True], ["ci-reviewed"], "blocked", f"red: {_GATE}, {_ROLLUP}"),
    # the aggregator alone is not the label gate
    ([_ROLLUP], [True], [], "blocked", f"red: {_ROLLUP}"),
    # label pending never hides a merge conflict
    ([_GATE, _ROLLUP], [True, True], [], "dirty", "dirty (merge conflict)"),
])
def test_review_label_gate_is_label_pending_not_red(failing, label_only, labels, mss, want):
    health = {"state": "open", "mergeable_state": mss, "failing": failing, "labels": labels, "label_only": label_only}
    assert ow.pr_is_red_or_dirty(health) == want


def test_rollup_failed_jobs_parses_evaluate_needs_annotation():
    assert ow.rollup_failed_jobs(_ROLLUP_ANN) == frozenset({"review-labels"})
    assert ow.rollup_failed_jobs([{"message": "2 job(s) failed: lint, tests"}]) == frozenset({"lint", "tests"})
    assert ow.rollup_failed_jobs([{"message": "Process completed with exit code 1."}]) is None
    assert ow.rollup_failed_jobs(None) is None


@pytest.mark.parametrize(("run", "ann", "want"), [
    ({"name": _GATE, "conclusion": "failure"}, _GATE_ANN, True),
    # Prism P1 b796fe55bbc1: checkout / emit_review_status.py failure, timeout, cancel -> not the missing label
    ({"name": _GATE, "conclusion": "failure"}, [{"message": "Process completed with exit code 1."}], False),
    ({"name": _GATE, "conclusion": "timed_out"}, _GATE_ANN, False),
    ({"name": _GATE, "conclusion": "cancelled"}, None, False),
    ({"name": _GATE, "conclusion": "failure"}, None, False),
    ({"name": _ROLLUP, "conclusion": "failure"}, _ROLLUP_ANN, True),
    # Prism P1 c585adb654b0: the aggregator failed on a skipped required job / a real job
    ({"name": _ROLLUP, "conclusion": "failure"}, [{"message": "1 job(s) failed: tests"}], False),
    ({"name": _ROLLUP, "conclusion": "failure"}, [{"message": "2 job(s) failed: review-labels, tests"}], False),
    ({"name": _ROLLUP, "conclusion": "failure"}, None, False),
    ({"name": "tests / pytest", "conclusion": "failure"}, _GATE_ANN, False),
])
def test_label_gate_red_only_per_run(run, ann, want):
    assert ow._label_gate_red_only(run, ann) is want


def _fake_1770(monkeypatch, runs, anns, labels=(), calls=None):
    sha = "5422e9c36d2e5b3b26e62c0bd11ffa3086256619"

    def fake(path):
        if calls is not None:
            calls.append(path)
        if path == "repos/ANG-Ventures/hermes-agent/pulls/1770":
            return {"state": "open", "merged_at": None, "mergeable_state": "blocked", "head": {"sha": sha},
                    "labels": [{"name": x} for x in labels]}
        if path.startswith(f"repos/ANG-Ventures/hermes-agent/commits/{sha}/check-runs"):
            rows = [dict(r, status="completed", check_suite={"id": 9}) for r in runs]
            return {"check_runs": rows if path.endswith("&page=1") else []}
        for rid, ann in anns.items():
            if path == f"repos/ANG-Ventures/hermes-agent/check-runs/{rid}/annotations?per_page=100":
                return ann
        raise AssertionError(path)
    monkeypatch.setattr(ow, "_gh_json", fake)
    return ow.query_pr_health("ANG-Ventures/hermes-agent", 1770)


def test_query_pr_health_1770_is_label_pending(monkeypatch):
    """The #1770 handback 2026-10-05: gate + aggregator red on the missing label -> no 'cannot land' wake."""
    health = _fake_1770(monkeypatch, [{"id": 1, "name": _GATE, "conclusion": "failure"},
                                      {"id": 2, "name": _ROLLUP, "conclusion": "failure"}],
                        {1: _GATE_ANN, 2: _ROLLUP_ANN}, labels=["fleet"])
    assert health["labels"] == ["fleet"]
    assert health["label_only"] == [True, True]
    assert ow.pr_is_red_or_dirty(health) is None


def test_query_pr_health_checks_every_rollup(monkeypatch):
    """Prism P1 7d6845520733: two aggregator runs (different workflow prefixes); the second failed on skipped tests."""
    other = "Other CI / All required checks pass"
    health = _fake_1770(monkeypatch, [{"id": 1, "name": _GATE, "conclusion": "failure"},
                                      {"id": 2, "name": _ROLLUP, "conclusion": "failure"},
                                      {"id": 3, "name": other, "conclusion": "failure"}],
                        {1: _GATE_ANN, 2: _ROLLUP_ANN, 3: [{"message": "1 job(s) failed: tests"}]})
    assert sorted(health["failing"]) == sorted([_GATE, _ROLLUP, other])
    assert ow.pr_is_red_or_dirty(health) is not None


@pytest.mark.parametrize("gate_ann", [None, [{"message": "Process completed with exit code 1."}]])
def test_query_pr_health_gate_failed_for_another_reason_wakes(monkeypatch, gate_ann):
    health = _fake_1770(monkeypatch, [{"id": 1, "name": _GATE, "conclusion": "failure"},
                                      {"id": 2, "name": _ROLLUP, "conclusion": "failure"}],
                        {1: gate_ann, 2: _ROLLUP_ANN})
    assert ow.pr_is_red_or_dirty(health) == f"red: {_GATE}, {_ROLLUP}"


def test_query_pr_health_reads_no_annotations_for_a_code_red(monkeypatch):
    calls = []
    health = _fake_1770(monkeypatch, [{"id": 1, "name": _GATE, "conclusion": "failure"},
                                      {"id": 4, "name": "tests / pytest", "conclusion": "failure"}], {}, calls=calls)
    assert not [c for c in calls if "/annotations" in c]
    assert "label_only" not in health
    assert ow.pr_is_red_or_dirty(health) is not None


# --- cancelled duplicate check runs (t_65e5d76f) ------------------------------

# The real set on ANG-Ventures/hermes-home#2694 head 0a6680ba789e: two
# concurrency-cancelled override_lint runs and the success that superseded them,
# each in its own check suite, all workflow 368437559 / pull_request.
_SHA_2694 = "0a6680ba789e159616aa8a0b3bd876937c5c54c1"
_RUNS_2694 = [
    {"id": 111348374621, "name": "override_lint / override_lint", "status": "completed",
     "conclusion": "cancelled", "check_suite": {"id": 100688518781}},
    {"id": 111348374885, "name": "override_lint / override_lint", "status": "completed",
     "conclusion": "cancelled", "check_suite": {"id": 100688518866}},
    {"id": 111348380187, "name": "override_lint / override_lint", "status": "completed",
     "conclusion": "success", "check_suite": {"id": 100688523611}},
]
_WF_2694 = {"workflow_runs": [
    {"check_suite_id": s, "workflow_id": 368437559, "event": "pull_request"}
    for s in (100688518781, 100688518866, 100688523611)]}


def _fake_gh(monkeypatch, runs, workflow_runs, calls=None):
    def fake(path):
        if calls is not None:
            calls.append(path)
        if path == "repos/ANG-Ventures/hermes-home/pulls/2694":
            return {"state": "open", "merged_at": None, "mergeable_state": "clean",
                    "head": {"sha": _SHA_2694}}
        if path.startswith(f"repos/ANG-Ventures/hermes-home/commits/{_SHA_2694}/check-runs"):
            return {"check_runs": runs} if path.endswith("&page=1") else {"check_runs": []}
        if path.startswith("repos/ANG-Ventures/hermes-home/actions/runs?head_sha="):
            if callable(workflow_runs):
                return workflow_runs(path)
            return workflow_runs if path.endswith("&page=1") else {"workflow_runs": []}
        raise AssertionError(path)
    monkeypatch.setattr(ow, "_gh_json", fake)


def test_pr_2694_superseded_cancels_are_not_red(monkeypatch):
    _fake_gh(monkeypatch, _RUNS_2694, _WF_2694)
    health = ow.query_pr_health("ANG-Ventures/hermes-home", 2694)
    assert health["failing"] == []
    assert ow.pr_is_red_or_dirty(health) is None


def test_pr_2694_unreadable_workflow_map_fails_closed(monkeypatch):
    _fake_gh(monkeypatch, _RUNS_2694, None)
    health = ow.query_pr_health("ANG-Ventures/hermes-home", 2694)
    assert health["failing"] == ["override_lint / override_lint"] * 2


def test_all_pass_head_skips_the_workflow_read(monkeypatch):
    calls: list = []
    runs = [dict(r, conclusion="success") for r in _RUNS_2694]
    _fake_gh(monkeypatch, runs, _WF_2694, calls)
    assert ow.query_pr_health("ANG-Ventures/hermes-home", 2694)["failing"] == []
    assert not any("actions/runs" in c for c in calls)


def test_superseded_suite_on_a_later_workflow_page_still_merges(monkeypatch):
    """Prism P1 (#1706): >100 workflow runs on a head. The cancelled run's suite is
    on page 2; reading page 1 only left it suite-keyed and the PR read red."""
    filler = [{"check_suite_id": 900000 + n, "workflow_id": 1, "event": "push"} for n in range(100)]
    pages = {1: filler,
             2: [{"check_suite_id": s, "workflow_id": 368437559, "event": "pull_request"}
                 for s in (100688518781, 100688518866, 100688523611)]}

    def wf_pages(path):
        return {"workflow_runs": pages.get(int(path.rsplit("page=", 1)[1]), [])}
    _fake_gh(monkeypatch, _RUNS_2694, wf_pages)
    assert ow.query_pr_health("ANG-Ventures/hermes-home", 2694)["failing"] == []


def _paged_check_runs(monkeypatch, page_fn):
    def fake(path):
        if path == "repos/ANG-Ventures/hermes-home/pulls/2694":
            return {"state": "open", "merged_at": None, "mergeable_state": "clean",
                    "head": {"sha": _SHA_2694}}
        if "/check-runs" in path:
            return page_fn(int(path.rsplit("page=", 1)[1]))
        return {"workflow_runs": []}
    monkeypatch.setattr(ow, "_gh_json", fake)


def test_unreadable_later_check_run_page_is_unknown_not_green(monkeypatch):
    """Prism P1 (#1706 r2): a failure on page 1 + an unreadable page 2 must not read green."""
    page1 = [{"id": n, "name": f"c{n}", "conclusion": "success", "check_suite": {"id": 1}}
             for n in range(99)] + [{"id": 99, "name": "tests", "conclusion": "failure",
                                     "check_suite": {"id": 1}}]
    _paged_check_runs(monkeypatch, lambda page: {"check_runs": page1} if page == 1 else None)
    assert ow.query_pr_health("ANG-Ventures/hermes-home", 2694) is None


def test_page_cap_exhausted_is_unknown(monkeypatch):
    """Prism P1 (#1706 r2): every page full up to the cap is a partial list, not a verdict."""
    full = [{"id": n, "name": f"c{n}", "conclusion": "success", "check_suite": {"id": 1}}
            for n in range(100)]
    _paged_check_runs(monkeypatch, lambda page: {"check_runs": full})
    assert ow.query_pr_health("ANG-Ventures/hermes-home", 2694) is None


def _run(rid, concl, suite, name="lint"):
    return {"id": rid, "name": name, "conclusion": concl, "check_suite": {"id": suite}}


def test_red_check_names_rules():
    wf = {1: (10, "pull_request"), 2: (10, "pull_request"), 3: (20, "pull_request"),
          4: (10, "push")}
    # all runs of a check cancelled: stays red
    assert ow.red_check_names([_run(1, "cancelled", 1), _run(2, "cancelled", 2)], wf) == ["lint"]
    # a later failure is never hidden by an earlier success
    assert ow.red_check_names([_run(1, "success", 1), _run(2, "failure", 2)], wf) == ["lint"]
    # a re-run success supersedes an earlier failure of the SAME check
    assert ow.red_check_names([_run(1, "failure", 1), _run(2, "success", 2)], wf) == []
    # skipped is no verdict: the failure still decides
    assert ow.red_check_names([_run(1, "failure", 1), _run(2, "skipped", 2)], wf) == ["lint"]
    # another workflow's same-named success hides nothing
    assert ow.red_check_names([_run(1, "failure", 1), _run(3, "success", 3)], wf) == ["lint"]
    assert ow.red_check_names([_run(1, "cancelled", 1), _run(3, "success", 3)], wf) == ["lint"]
    # a push run is not a re-run of the pull_request run
    assert ow.red_check_names([_run(1, "failure", 1), _run(4, "success", 4)], wf) == ["lint"]
    # one suite: the newest run decides
    assert ow.red_check_names([_run(1, "failure", 1), _run(2, "success", 1)]) == []
    assert ow.red_check_names([_run(1, "timed_out", 1, "e2e")]) == ["e2e"]


# --- re-triggered workflow runs (t_fb481152) --------------------------------

# ANG-Ventures/hermes-agent#1716 head e76641293: the two override_lint rows, the
# cancelled one 6 s before the identical re-trigger that passed.
_SHA_1716 = "e76641293ab35ee4de3a90ea215e2f4242a19d27"
_RUNS_1716 = [
    {"id": 111388156989, "name": "override_lint / override_lint", "status": "completed",
     "conclusion": "success", "check_suite": {"id": 100724626287}},
    {"id": 111388147366, "name": "override_lint / override_lint", "status": "completed",
     "conclusion": "cancelled", "check_suite": {"id": 100724617396}},
]
_WF_1716 = [
    {"id": 37186083245, "check_suite_id": 100724626287, "workflow_id": 368437481,
     "event": "pull_request", "conclusion": "success"},
    {"id": 37186079963, "check_suite_id": 100724617396, "workflow_id": 368437481,
     "event": "pull_request", "conclusion": "cancelled"},
]

# ANG-Ventures/hermes-agent#1718 head 94ad2960: every workflow was triggered twice
# 1 s apart and GitHub cancelled the first set. The green Docker re-run SKIPPED its
# publish jobs (so their only verdict rows are the cancelled ones), and the cancelled
# CI run's always() aggregate wrote a FAILURE while the newer CI run was still going.
_SHA_1718 = "94ad296012c75806b74f0481a42548e541ff1fed"
_DOCKER_OLD, _DOCKER_NEW, _CI_OLD, _CI_NEW, _OL_OLD, _OL_NEW = (
    100731181019, 100731182812, 100731181671, 100731183727, 100731181669, 100731183662)


def _row(rid, suite, concl, name, status="completed"):
    return {"id": rid, "name": name, "status": status, "conclusion": concl,
            "check_suite": {"id": suite}}


_RUNS_1718 = [
    _row(111395931391, _DOCKER_NEW, "skipped", "merge"),
    _row(111395931085, _DOCKER_NEW, "skipped", "publish"),
    _row(111395931036, _DOCKER_NEW, "skipped", "Docker phase requirements met"),
    _row(111395701466, _DOCKER_NEW, "success", "Detect affected areas"),
    _row(111395644061, _DOCKER_NEW, "success", "Resolve release phase"),
    _row(111395644032, _CI_OLD, "failure", "All required checks pass"),
    _row(111395643404, _DOCKER_OLD, "cancelled", "Docker phase requirements met"),
    _row(111395643354, _DOCKER_OLD, "cancelled", "merge"),
    _row(111395643248, _DOCKER_OLD, "cancelled", "publish"),
    _row(111395642464, _DOCKER_OLD, "cancelled", "Detect affected areas"),
    _row(111395638931, _DOCKER_OLD, "cancelled", "Resolve release phase"),
    _row(111395640160, _CI_OLD, "cancelled", "Detect affected areas"),
    _row(111396234081, _CI_NEW, None, "Python tests / Run tests slice 3/16", "in_progress"),
    _row(111395642183, _OL_NEW, "success", "override_lint / override_lint"),
    _row(111395639950, _OL_OLD, "cancelled", "override_lint / override_lint"),
]
_WF_1718 = [
    {"id": 37188536850, "check_suite_id": _DOCKER_OLD, "workflow_id": 304434613,
     "event": "pull_request", "conclusion": "cancelled"},
    {"id": 37188537099, "check_suite_id": _CI_OLD, "workflow_id": 340224912,
     "event": "pull_request", "conclusion": "cancelled"},
    {"id": 37188537097, "check_suite_id": _OL_OLD, "workflow_id": 368437481,
     "event": "pull_request", "conclusion": "cancelled"},
    {"id": 37188537568, "check_suite_id": _DOCKER_NEW, "workflow_id": 304434613,
     "event": "pull_request", "conclusion": "success"},
    {"id": 37188537908, "check_suite_id": _CI_NEW, "workflow_id": 340224912,
     "event": "pull_request", "conclusion": None},
    {"id": 37188537882, "check_suite_id": _OL_NEW, "workflow_id": 368437481,
     "event": "pull_request", "conclusion": "success"},
]


def _fake_repo_gh(monkeypatch, repo, number, sha, runs, workflow_runs):
    def fake(path):
        if path == f"repos/{repo}/pulls/{number}":
            return {"state": "open", "merged_at": None, "mergeable_state": "blocked",
                    "head": {"sha": sha}}
        if path.startswith(f"repos/{repo}/commits/{sha}/check-runs"):
            return {"check_runs": runs if path.endswith("&page=1") else []}
        if path.startswith(f"repos/{repo}/actions/runs?head_sha={sha}"):
            if workflow_runs is None:
                return None
            return {"workflow_runs": workflow_runs if path.endswith("&page=1") else []}
        raise AssertionError(path)
    monkeypatch.setattr(ow, "_gh_json", fake)


def test_pr_1716_two_row_override_lint_is_not_red(monkeypatch):
    _fake_repo_gh(monkeypatch, "ANG-Ventures/hermes-agent", 1716, _SHA_1716, _RUNS_1716, _WF_1716)
    health = ow.query_pr_health("ANG-Ventures/hermes-agent", 1716)
    assert health["failing"] == []
    assert ow.pr_is_red_or_dirty(health) is None


def test_pr_1718_superseded_workflow_runs_are_not_red(monkeypatch):
    _fake_repo_gh(monkeypatch, "ANG-Ventures/hermes-agent", 1718, _SHA_1718, _RUNS_1718, _WF_1718)
    health = ow.query_pr_health("ANG-Ventures/hermes-agent", 1718)
    assert health["failing"] == []
    assert ow.pr_is_red_or_dirty(health) is None


def test_pr_1718_unreadable_workflow_runs_fail_closed(monkeypatch):
    _fake_repo_gh(monkeypatch, "ANG-Ventures/hermes-agent", 1718, _SHA_1718, _RUNS_1718, None)
    failing = ow.query_pr_health("ANG-Ventures/hermes-agent", 1718)["failing"]
    assert "All required checks pass" in failing and "publish" in failing


def test_failure_in_the_newer_run_still_reads_red(monkeypatch):
    runs = _RUNS_1718 + [_row(111396999999, _CI_NEW, "failure", "All required checks pass")]
    _fake_repo_gh(monkeypatch, "ANG-Ventures/hermes-agent", 1718, _SHA_1718, runs, _WF_1718)
    assert ow.query_pr_health("ANG-Ventures/hermes-agent", 1718)["failing"] == [
        "All required checks pass"]


def test_superseded_suites_rules():
    wf = [{"id": 1, "check_suite_id": 11, "workflow_id": 7, "event": "pull_request",
           "conclusion": "cancelled"},
          {"id": 2, "check_suite_id": 12, "workflow_id": 7, "event": "pull_request",
           "conclusion": "success"},
          {"id": 3, "check_suite_id": 13, "workflow_id": 7, "event": "push",
           "conclusion": "cancelled"},
          {"id": 4, "check_suite_id": 14, "workflow_id": 8, "event": "pull_request",
           "conclusion": "failure"},
          {"id": 5, "check_suite_id": 15, "workflow_id": 8, "event": "pull_request",
           "conclusion": "success"}]
    # only a CANCELLED run with a newer run of the same (workflow, event) is superseded:
    # the push run has no newer push sibling, and a failed run is never hidden this way
    assert ow._superseded_suites(wf) == frozenset({11})
    # the newest run of a workflow is never superseded, even when cancelled
    assert ow._superseded_suites([dict(wf[1], conclusion="cancelled"), wf[0]]) == frozenset({11})


def test_cancelled_then_skipped_same_check():
    wf = {1: (10, "pull_request"), 2: (10, "pull_request")}
    # a newer skipped run of the same check supersedes the cancelled one
    assert ow.red_check_names([_run(1, "cancelled", 1), _run(2, "skipped", 2)], wf) == []
    # an OLDER skipped run does not: the cancel is the latest word
    assert ow.red_check_names([_run(1, "skipped", 1), _run(2, "cancelled", 2)], wf) == ["lint"]
    # rows in a superseded suite are dropped whatever their conclusion
    assert ow.red_check_names([_run(1, "failure", 1)], wf, frozenset({1})) == []


def test_heartbeat_is_never_a_trigger_pure():
    assert "heartbeat" not in ow.SCAN_KINDS
    assert ow.is_stuck("heartbeat", {}) is False
    assert ow.is_stuck("reclaimed", {"heartbeat_stale": False}) is False


# --- Prism round 1 (P1s) ------------------------------------------------------


def _held_state(env, t0):
    state = ow.WakeState(Path(get_hermes_home()) / "gateway" / "held.json")
    state.cursors = {"default": 0}
    return state


def test_p1_classification_failure_does_not_advance_cursor(env, monkeypatch):
    tid = _card(env)
    _event(tid, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    state = _held_state(env, 0)
    real = ow._classify_row
    calls = {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **kw)

    monkeypatch.setattr(ow, "_classify_row", flaky)
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=state)) == 0
    assert asyncio.run(ow.tick(env["runner"], now=1001.0, state=state)) == 1, "retried, not lost"
    assert "ruling?" in env["adapter"].handled[-1].text


@pytest.mark.parametrize("blob_in", ["title", "child status"])
def test_a_wake_that_cannot_be_saved_costs_that_wake_only(env, blob_in):
    """t_ffedb05f: queued, it made every state write of the gateway raise, and with it every tick before delivery."""
    bad, good = _card(env, title="bad"), _card(env, title="good")
    child = _card(env, title="child", parents=(bad,))
    with kb.connect_closing() as conn, kb.write_txn(conn):
        if blob_in == "title":
            conn.execute("UPDATE tasks SET title = X'FF41' WHERE id = ?", (bad,))
        else:
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (bad,))
            conn.execute("UPDATE tasks SET status = X'FF41' WHERE id = ?", (child,))
    state = _held_state(env, 0)
    _event(bad, *(("blocked", {"kind": "needs_input", "reason": "lost"}) if blob_in == "title" else ("completed", {})))
    _event(good, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    for n in range(1, ow.ROW_RETRY_LIMIT):
        assert asyncio.run(ow.tick(env["runner"], now=1000.0 + n, state=state)) == 0
        assert list(state.row_failures.values()) == [n] and state.pending == {}     # counted, tried again
    assert asyncio.run(ow.tick(env["runner"], now=1100.0, state=state)) == 1        # skipped: the next card's wake
    assert "ruling?" in _one_turn(env, env["adapter"].handled) and state.row_failures == {}
    with kb.connect_closing() as conn:
        assert ow.WakeState(state.path).cursors == {"default": kb.max_event_id(conn)}   # and the state is saved


def test_a_title_that_turns_into_a_blob_while_its_wake_is_held_costs_nothing(env):
    """A held wake reads its card again on every tick. With the BLOB in it the state could not be written any more, and
    no wake of the gateway went out."""
    held, good = _card(env, title="held"), _card(env, title="good")
    _event(held, "blocked", {"kind": "needs_input", "reason": "first?"})
    state, handle = _held_state(env, 0), env["adapter"].handle_message

    async def not_taken(event):
        event._gateway_accepted = False

    env["adapter"].handle_message = not_taken
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=state)) == 0 and state.pending
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET title = X'FF41' WHERE id = ?", (held,))
    assert asyncio.run(ow.tick(env["runner"], now=1001.0, state=state)) == 0
    [card] = ow.WakeState(state.path).pending.values()
    assert card["title"] == "held"
    env["adapter"].handle_message = handle
    _event(good, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    assert asyncio.run(ow.tick(env["runner"], now=1002.0, state=state)) == 1
    assert "first?" in (text := _one_turn(env, env["adapter"].handled)) and "ruling?" in text
    assert ow.WakeState(state.path).pending == {}


def test_a_blob_the_held_wake_does_not_keep_costs_nothing(env):
    """The queue's own defaults and routing come first: an empty BLOB title is held as "", a routed wake's home
    is its recipient."""
    rcpt = _recipient_session(env)
    empty, routed = _card(env, title="empty"), _card(env, title="routed")
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET title = X'' WHERE id = ?", (empty,))
        conn.execute("UPDATE tasks SET session_id = X'FF41' WHERE id = ?", (routed,))
    _event(empty, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    _event(routed, "review_deadman", {"by": "kanban-review-deadman", "waiting_min": 25, "episode": 1, "cycle": 0,
                                      "recipient_route": "fallback", "recipient_session_key": rcpt.session_key})
    state = _held_state(env, 0)
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=state)) == 2 and state.row_failures == {}
    assert [e.metadata["gateway_session_key"] for e in env["adapter"].handled] == [
        env["owner"].session_key, rcpt.session_key]


def test_p1_rehomed_while_held_does_not_wake_old_owner(env):
    tid = _card(env)
    _event(tid, "blocked", {"kind": "needs_input", "reason": "first"})
    state = _held_state(env, 0)
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=state)) == 1
    _event(tid, "blocked", {"kind": "needs_input", "reason": "second"})
    asyncio.run(ow.tick(env["runner"], now=1001.0, state=state))  # held in the window
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET session_id = ? WHERE id = ?", ("20261003_cron_000000", tid))
    assert asyncio.run(ow.tick(env["runner"], now=1000.0 + ow.COALESCE_SECONDS + 1, state=state)) == 0
    assert len(env["adapter"].handled) == 1, "the former owner is not told it owns the card"


def test_p1_wake_off_added_while_held_is_honoured(env):
    tid = _card(env)
    _event(tid, "blocked", {"kind": "needs_input", "reason": "first"})
    state = _held_state(env, 0)
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=state)) == 1
    _event(tid, "blocked", {"kind": "needs_input", "reason": "second"})
    asyncio.run(ow.tick(env["runner"], now=1001.0, state=state))
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET body = ? WHERE id = ?", ("x\nwake: off\n", tid))
    assert asyncio.run(ow.tick(env["runner"], now=1000.0 + ow.COALESCE_SECONDS + 1, state=state)) == 0
    assert state.pending == {}


def test_p1_fresh_event_survives_expiry_of_old_ones(env):
    tid = _card(env)
    state = _held_state(env, 0)
    key = f"default|{tid}"
    state.pending[key] = {"board": "default", "task_id": tid, "home_sid": env["owner"].session_id,
                          "title": "card", "items": [{"event_id": 1, "kind": "crashed",
                                                      "actor_sid": "", "trigger": "stuck",
                                                      "reason": "old", "queued_at": 0.0}]}
    _event(tid, "blocked", {"kind": "needs_input", "reason": "fresh ask"})
    now = ow.PENDING_MAX_AGE_SECONDS + 100.0
    assert asyncio.run(ow.tick(env["runner"], now=now, state=state)) == 1
    text = env["adapter"].handled[-1].text
    assert "fresh ask" in text and "old" not in text


def test_p1_sub_for_another_participant_does_not_suppress_owner_wake(env):
    tid = _card(env)
    with kb.connect_closing() as conn:
        kbn.add_notify_sub(conn, task_id=tid, platform="discord", chat_id=CHAT,
                           chat_type="group", user_id="220000000000000001",
                          delivery_mode="notify+wake")
    _event(tid, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    handled = _tick(env)
    owner_turns = [e for e in handled if (e.metadata or {}).get("kanban_owner_wake")]
    assert len(owner_turns) == 1, "a sub naming another participant wakes THAT session, not the owner"


def test_wake_off_card_is_never_queued(env):
    tid = _card(env, body="wake: off")
    _event(tid, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    state = _held_state(env, 0)
    ow.scan(state, 1000.0, None)
    assert state.pending == {}, "an opted-out card is filtered at scan, not just at delivery"


# --- Prism round 2 (P1s) ------------------------------------------------------


def test_p1r2_unknown_pr_health_is_retried_not_consumed(env):
    tid = _card(env)
    with kb.connect_closing() as conn:
        kb.request_review(conn, tid, force=True, summary="PR ANG-Ventures/hermes-agent#1702")
    state = _held_state(env, 0)
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=state)) == 0, "GitHub down"
    env["health"][("ANG-Ventures/hermes-agent", 1702)] = {
        "state": "open", "mergeable_state": "dirty", "failing": []}
    assert asyncio.run(ow.tick(env["runner"], now=1001.0, state=state)) == 1, "retried once readable"
    assert "dirty" in env["adapter"].handled[-1].text


def test_p1r2_profile_gate_applies_to_the_owner_session(env):
    store = env["store"]
    worker_owned = store.get_or_create_session(SessionSource(
        platform=Platform.DISCORD, chat_id=OTHER_CHAT, chat_type="group", user_id=HUMAN,
        profile="daedalus",
    ))
    tid = _card(env, session=worker_owned.session_id)
    _event(tid, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    assert _tick(env) == [], "an owner on a non-operator profile is not woken by an operator gateway"
    assert env["runner"]._kanban_owner_wake_state.pending == {}, "dropped at the gate, not held"


def test_unchanged_owner_wake_tick_does_not_write_or_sync(env, monkeypatch):
    runner = env["runner"]
    assert asyncio.run(ow.tick(runner, use_default_pr_health=False)) == 0
    path = ow.state_path()
    before = (path.stat().st_mtime_ns, path.parent.stat().st_mtime_ns)
    # Exercise the actual idle scan after a reload, not just an in-memory cache hit.
    runner._kanban_owner_wake_state = None
    create_temp = Mock(wraps=ow.tempfile.mkstemp)
    fsync = Mock(wraps=ow.os.fsync)
    monkeypatch.setattr(ow.tempfile, "mkstemp", create_temp)
    monkeypatch.setattr(ow.os, "fsync", fsync)
    assert asyncio.run(ow.tick(runner, use_default_pr_health=False)) == 0
    create_temp.assert_not_called()
    fsync.assert_not_called()
    assert (path.stat().st_mtime_ns, path.parent.stat().st_mtime_ns) == before


@pytest.mark.skipif(ow._WINDOWS, reason="POSIX directory fsync")
def test_p1r2_state_write_is_fsynced(env, monkeypatch):
    synced = []
    real = ow.os.fsync
    monkeypatch.setattr(ow.os, "fsync", lambda fd: (synced.append(fd), real(fd))[1])
    path = Path(get_hermes_home()) / "gateway" / "fs.json"
    state = ow.WakeState(path)
    state.write_owner_wake_state(1.0)
    assert len(synced) == 2, "file and directory are both fsynced"
    replace = Mock(wraps=ow.os.replace)
    monkeypatch.setattr(ow.os, "replace", replace)
    synced.clear()
    state.cursors["default"] = 10
    state.write_owner_wake_state(2.0)
    state.write_owner_wake_state(3.0)
    replace.assert_called_once()
    assert len(synced) == 2
    assert ow.WakeState(path).cursors == {"default": 10}


def test_owner_wake_retries_directory_sync_failure(tmp_path, monkeypatch):
    if ow._WINDOWS:
        pytest.skip("POSIX directory fsync")
    state = ow.WakeState(tmp_path / ow.STATE_FILENAME)
    replace = Mock(wraps=ow.os.replace)
    fsync = ow.os.fsync
    sync = Mock(side_effect=[None, OSError("directory sync failed"), None, None])

    def sync_fd(fd):
        sync(fd)
        fsync(fd)

    monkeypatch.setattr(ow.os, "replace", replace)
    monkeypatch.setattr(ow.os, "fsync", sync_fd)
    state.write_owner_wake_state(1.0)
    state.write_owner_wake_state(2.0)
    state.write_owner_wake_state(3.0)
    assert state.path.exists()
    assert replace.call_count == 2 and sync.call_count == 4


def test_owner_wake_delivers_during_state_write_failure(env, monkeypatch, caplog):
    tid = _card(env)
    _blocked(tid)
    _event(tid, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    runner = env["runner"]
    state = _held_state(env, 0)
    with monkeypatch.context() as mp:
        mp.setattr(ow.os, "replace", Mock(side_effect=OSError("checkpoint unavailable")))
        assert asyncio.run(ow.tick(runner, now=1000, state=state, use_default_pr_health=False)) == 1
    assert tid in _one_turn(env, env["adapter"].handled)
    assert "checkpoint unavailable" in caplog.text
    assert not state.path.exists() and not state.pending and state.last_wake
    assert not list(state.path.parent.glob(".owner-wake-*"))

    assert asyncio.run(ow.tick(runner, now=1005, state=state, use_default_pr_health=False)) == 0
    restored = ow.WakeState(state.path)
    assert not restored.pending and restored.last_wake == state.last_wake
    assert len(env["adapter"].handled) == 1


def test_owner_wake_retries_rejected_turn_after_restart(env, monkeypatch):
    tid = _card(env)
    _blocked(tid)
    _event(tid, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    runner = env["runner"]
    adapter = env["adapter"]
    state = _held_state(env, 0)
    rejected = []

    async def reject(event):
        rejected.append((event._gateway_accepted, bool(ow.WakeState(state.path).pending)))

    with monkeypatch.context() as mp:
        mp.setattr(adapter, "handle_message", reject)
        assert asyncio.run(ow.tick(runner, now=1000, state=state, use_default_pr_health=False)) == 0
    assert rejected == [(False, True)]

    restored = ow.WakeState(state.path)
    assert restored.pending and not restored.last_wake
    assert asyncio.run(ow.tick(runner, now=1005, state=restored, use_default_pr_health=False)) == 1
    assert tid in _one_turn(env, adapter.handled)
    restored = ow.WakeState(state.path)
    assert not restored.pending and restored.last_wake
    assert asyncio.run(ow.tick(runner, now=1010, state=restored, use_default_pr_health=False)) == 0
    assert len(adapter.handled) == 1


def test_worker_only_gateway_skips_the_scan(env, monkeypatch):
    env["runner"]._active_profile_name = lambda: "daedalus"
    monkeypatch.setattr(ow, "scan", lambda *a, **k: (_ for _ in ()).throw(AssertionError("scanned")))
    assert asyncio.run(ow.tick(env["runner"], now=1.0, state=_held_state(env, 0))) == 0


# --- t_121bd42e: cancelled-then-rerun ordering + the wake names the run url --

def test_cancel_then_rerun_success_same_check_is_green():
    # [cancelled@t0, success@t0+17s], one check: the newer run decides
    runs = [_run(1, "cancelled", 1, "override_lint / override_lint"),
            _run(2, "success", 1, "override_lint / override_lint")]
    assert ow.red_check_names(runs) == []


def test_trailing_cancel_after_success_keeps_current_rule():
    # [success@t0, cancelled@t0+17s]: a cancel carries no verdict and the same-sha
    # success still grades the head (mirrors kanban-review-merge-pass effective_checks)
    runs = [_run(1, "success", 1), _run(2, "cancelled", 1)]
    assert ow.red_check_names(runs) == []
    # a cancel with no other verdict on the check is still red
    assert ow.red_check_names([_run(2, "cancelled", 1)]) == ["lint"]


def test_red_wake_text_names_the_judged_check_run_url(monkeypatch):
    url_old = "https://github.com/o/r/runs/1"
    url_new = "https://github.com/o/r/runs/2"
    runs = [dict(_row(1, 7, "success", "e2e"), html_url=url_old),
            dict(_row(2, 7, "failure", "e2e"), html_url=url_new)]
    _fake_repo_gh(monkeypatch, "o/r", 5, "a" * 40, runs, [])
    health = ow.query_pr_health("o/r", 5)
    assert health["failing"] == ["e2e"]
    assert health["failing_urls"] == [url_new]   # the newest run, the one that judged red
    assert ow.pr_is_red_or_dirty(health) == f"red: e2e <{url_new}>"
    # an older health dict without urls still renders names only
    assert ow.pr_is_red_or_dirty({"state": "open", "failing": ["e2e"]}) == "red: e2e"


def test_f_scheduled_wake_on_nonspawnable_card_wakes_owner_once(env):
    tid = _card(env, title="scheduled apollo card")
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET assignee = 'apollo' WHERE id = ?", (tid,))
    _event(tid, "schedule_elapsed")
    _event(tid, "unblocked")
    _event(tid, "skipped_nonspawnable", {"assignee": "apollo"})
    text = _one_turn(env, _tick(env))
    assert tid in text and "scheduled wake elapsed; card is assigned to apollo and cannot auto-spawn" in text
    assert text.count("scheduled wake elapsed") == 1, "schedule_elapsed + its skip are one wake (t_a3fdba7e)"
    env["adapter"].handled.clear()
    assert _tick(env) == [], "the second tick must not re-wake"


def test_f_skip_written_by_another_home_still_wakes(env):
    """A skipped_nonspawnable for an assignee this home CAN spawn (another home's dispatcher, its own
    kanban.dispatch_profiles) still wakes once: the schedule_elapsed here did not."""
    sid = env["owner"].session_id
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, boomerang_wake=False, title="shared", assignee="default", session_id=sid)
    _event(tid, "schedule_elapsed")
    _event(tid, "skipped_nonspawnable", {"assignee": "default"})
    text = _one_turn(env, _tick(env))
    assert text.count("scheduled wake elapsed; card is assigned to default") == 1


def _scheduled_wake_elapses(env, assignee):
    """The real path: park with a wake time, then the dispatcher's wake_due_scheduled, with the real
    kanban_lifecycle_guards triggers installed by init_db (t_a3fdba7e)."""
    sid = env["owner"].session_id
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, boomerang_wake=False, title="scheduled wake", assignee=assignee, session_id=sid)
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        assert {"tasks_human_ready_insert", "tasks_human_ready_update"} <= names
        wake = int(time.time()) - 60
        assert kb.schedule_task(conn, tid, reason="park until the wake", wake_at=wake)
        assert kb.wake_due_scheduled(conn, now=wake + 1) == [tid]
    return tid


def test_scheduled_wake_on_human_card_wakes_owner_once(env):
    """t_a3fdba7e: the human-ready trigger demotes the woken card to todo inside the same statement, so the
    dispatcher never sees it ready and never writes skipped_nonspawnable; schedule_elapsed itself wakes."""
    tid = _scheduled_wake_elapses(env, "human:apollo")
    with kb.connect_closing() as conn:
        assert conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()[0] == "todo"
        kinds = [r[0] for r in conn.execute("SELECT kind FROM task_events WHERE task_id = ?", (tid,))]
    assert "schedule_elapsed" in kinds and "skipped_nonspawnable" not in kinds
    handled = _tick(env)
    text = _one_turn(env, handled)
    assert tid in text and "scheduled wake elapsed; card is assigned to human:apollo" in text
    env["adapter"].handled.clear()
    assert _tick(env) == [], "the second tick must not re-wake"


def test_apollo_wake_explains_last_park_and_orders_choices(env):
    tid = _scheduled_wake_elapses(env, "human:apollo")
    with kb.connect_closing() as conn:
        now = int(time.time())
        assert kb.schedule_task(conn, tid, reason="QA", wake_at=now - 1)
        for reason in ("vendor confirmation", None):
            assert kb.set_schedule_wake(conn, tid, actor="default", reason=reason, wake_at=now)[0]
        assert kb.wake_due_scheduled(conn, now=now) == [tid]
    text = _one_turn(env, _tick(env))
    assert 'wake 2; it was parked for: "vendor confirmation"' in text
    assert text.index("close the card") < text.index("assign it to a worker") < text.index("park it again")
    assert "leftover on its own card" in text and "name who and what" in text


def _idle_ids(conn):
    return [row[0] for row in conn.execute(
        "SELECT task_id FROM task_events WHERE kind='schedule_elapsed' "
        "AND json_extract(payload, '$.idle_todo') ORDER BY id")]


def test_apollo_idle_empty_tick_is_read_only(env, monkeypatch):
    with kb.connect_closing() as conn:
        monkeypatch.setattr(kb, "write_txn", lambda conn: pytest.fail("unexpected writer"))
        assert kb.wake_due_scheduled(conn) == []


def test_apollo_idle_burst_oldest_first(env, monkeypatch):
    now = int(time.time())
    with kb.connect_closing() as conn:
        ids = [kb.create_task(conn, title=f"quiet {i}", session_id=env["owner"].session_id,
                              boomerang_wake=False, assignee="human:apollo") for i in range(36)]
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET created_at = ?", (now - 100000,))
            conn.executemany("UPDATE task_events SET created_at = ? WHERE task_id = ?",
                             [(now - 90000 + i, tid) for i, tid in enumerate(ids)])
        for tick in range(1, 6):
            kb.wake_due_scheduled(conn, now=now)
            assert _idle_ids(conn) == ids[:min(3 * tick, 12)]
        monkeypatch.setattr(kb, "_board_home_kanban_cfg", lambda: {
            "apollo_idle_wake_per_tick": 2, "apollo_idle_wake_per_day": 15})
        for count in (14, 15, 15):
            kb.wake_due_scheduled(conn, now=now)
            assert _idle_ids(conn) == ids[:count]


def test_apollo_quiet_day_wakes_only_eligible_todo_once(env, monkeypatch):
    now = int(time.time())
    cutoff = now - 86400
    with kb.connect_closing() as conn:
        def card(owner="human:apollo", **kwargs):
            return kb.create_task(conn, title="idle", session_id=env["owner"].session_id,
                                  boomerang_wake=False, assignee=owner, **kwargs)

        tid = card()
        parent = card("human:ace")
        card(parents=[parent])
        active = card()
        dated = card()
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET created_at = ?", (cutoff,))
            conn.execute("UPDATE task_events SET created_at = ?", (cutoff,))
            conn.execute("UPDATE tasks SET next_eligible_at = ? WHERE id = ?", (now + 60, dated))
            kb._append_event(conn, active, "commented", {})
        assert kb.wake_due_scheduled(conn, now=now - 1) == []
        with monkeypatch.context() as m:
            m.setattr(kb, "_board_home_kanban_cfg", lambda: {"apollo_idle_wake": False})
            assert kb.wake_due_scheduled(conn, now=now) == []
        assert kb.wake_due_scheduled(conn, now=now) == []  # not a timed transition
        assert kb.wake_due_scheduled(conn, now=now + 1) == []
        assert kb.get_task(conn, tid).status == "todo"
        assert _idle_ids(conn) == [tid]
    text = _one_turn(env, _tick(env))
    assert tid in text and "quiet for 24 hours" in text and "close the card" in text


def test_scheduled_wake_claimed_by_another_home_does_not_wake(env):
    """Prism 7523c52873b5: this home's kanban.dispatch_profiles refuses `default`, but another home's
    dispatcher on the shared board claimed the card after the wake; the owner must not be told it cannot
    spawn."""
    import hermes_cli.kanban_db_dispatch as kdd

    env["monkeypatch"].setattr(kdd, "_dispatch_profile_allowlist", lambda _norm: frozenset({"sage"}))
    tid = _scheduled_wake_elapses(env, "default")
    _event(tid, "claimed", {"lock": "other-home:1"})
    assert _tick(env) == []


def test_scheduled_wake_back_into_review_wakes_the_owner_once(env):
    """Prism 4110afae5b9c: a review card parked with `kanban schedule` resumes in review. With no subscription
    and no red PR nothing else wakes the owner, so schedule_elapsed gives exactly one owner turn per wake; any
    other turn for the same wake coalesces in one turn per card per COALESCE_SECONDS."""
    sid = env["owner"].session_id
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, boomerang_wake=False, title="parked review", assignee="default", session_id=sid)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'review', assignee = 'human:apollo' WHERE id = ?", (tid,))
        wake = int(time.time()) - 60
        assert kb.schedule_task(conn, tid, reason="wait for the readback", wake_at=wake)
        assert kb.wake_due_scheduled(conn, now=wake + 1) == [tid]
        assert conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()[0] == "review"
    text = _one_turn(env, _tick(env))
    assert tid in text and text.count("scheduled wake elapsed; card is assigned to human:apollo") == 1
    env["adapter"].handled.clear()
    assert _tick(env) == [], "the second tick must not re-wake"


def test_scheduled_wake_on_spawnable_card_does_not_wake(env):
    tid = _scheduled_wake_elapses(env, "default")   # profile_exists("default") is always True
    with kb.connect_closing() as conn:
        assert conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()[0] == "ready"
    assert _tick(env) == []


def test_f_plain_nonspawnable_skip_does_not_wake(env):
    tid = _card(env)
    _event(tid, "skipped_nonspawnable", {"assignee": "apollo"})
    assert _tick(env) == []


def test_last_blocker_done_by_the_operator_profile_still_wakes(env):
    """t_4c7da648: notify_suppress never eats a last-blocker-done wake, even when the
    operator's own profile closed the parent (the children need arming either way)."""
    p1 = _card(env, title="only parent")
    child = _card(env, title="child", parents=[p1])
    with kb.connect_closing() as conn:
        kb.complete_task(conn, p1, summary="parent done")
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_events SET actor_profile = 'default' WHERE task_id = ? AND kind = 'completed'",
                     (p1,))
    text = _one_turn(env, _tick(env))
    assert child in text and "arm or dispatch" in text
    with kb.connect_closing() as conn:
        assert [e for e in kb.list_events(conn, p1) if e.kind == "notify_suppressed"] == []


def test_owner_wake_receipt_failure_keeps_the_item(env, monkeypatch):
    """Prism 91fac1e92097: an unpersisted notify_suppressed receipt never withholds a wake."""
    from gateway import kanban_notify_suppress as ns
    monkeypatch.setattr(ns, "record_suppressed", lambda *a, **k: False)
    tid = _card(env)
    _event(tid, "stalled", {"reason": "no heartbeat"})
    # pretend the stuck event is a self-operator completed-like kind under a widened config
    monkeypatch.setattr(ns, "resolve_config", lambda *a, **k: ns.parse_config(
        {"notify_suppress": {"kinds": ["completed", "stalled"]}}))
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_events SET actor_profile = 'default' WHERE task_id = ?", (tid,))
    # stalled is in NEVER_SUPPRESS anyway: protected kinds beat config -> wakes
    assert "stuck (stalled)" in _one_turn(env, _tick(env))


# --- t_156cc147: t_e248dbe7's needs_input block (event 957601) reached no session ----------


ROTATED_SID = "20261017_065006_4af9ab24"   # the card's home, rotated out of the store by compression


def _replay_957601(env, monkeypatch, *, downgrade):
    """The 2026-10-19 08:52 shape: a needs_input block on a card homed to a compression-rotated
    raw session id, with a notify+wake sub on the owner's Discord chat. ``downgrade`` is the
    contention gate's verdict for the sub's wake (the Studio sat at load1 > pause_above)."""
    from gateway import kanban_watchers as kw

    monkeypatch.setattr(kw, "_wake_downgrade_reason", lambda *a, **k: downgrade)
    rows = {ROTATED_SID: {"source": "discord", "session_key": env["owner"].session_key}}
    monkeypatch.setattr(hr, "read_session_row", lambda sid: rows.get(sid))
    assert env["store"].lookup_by_session_id(ROTATED_SID) is None, "home sid must be rotated"
    tid = _card(env, session=ROTATED_SID, title="skill re-layout C")
    _wake_sub_on_owner_chat(env, tid)
    _blocked(tid)
    _event(tid, "blocked", {
        "kind": "needs_input", "recurrences": 1, "source_status": "ready",
        "reason": "Wave 1 (generative-art) committed locally: branch daedalus/t_e248dbe7-wave1 @ "
                  "2cbaeb8df856, verify PASS. Apollo lands it.\nunblock_when: ruling:wave1-live"})
    return tid


def test_957601_downgraded_sub_wake_still_wakes_the_owner(env, monkeypatch):
    """RED before t_156cc147: the sub's wake went out as a notify, and has_wake_sub's
    "a sub exists" cut still dropped the owner-wake: no turn anywhere, pending {}."""
    tid = _replay_957601(env, monkeypatch, downgrade="host load 89")
    handled = _tick(env)
    owner_turns = [e for e in handled if (e.metadata or {}).get("kanban_owner_wake")]
    assert len(owner_turns) == 1, [e.text for e in handled]
    assert len(handled) == 1, "the downgraded sub delivered a line, not a turn"
    text = owner_turns[0].text
    assert tid in text and "needs_input" in text and "2cbaeb8df856" in text
    assert owner_turns[0].metadata["gateway_session_key"] == env["owner"].session_key
    assert [m["chat_id"] for m in env["adapter"].sent] == [CHAT], "the passive line still posts"


def test_957601_delivered_sub_wake_is_one_turn(env, monkeypatch):
    """The other half of the contract: when the sub's wake IS delivered, it is the one turn."""
    tid = _replay_957601(env, monkeypatch, downgrade=None)
    handled = _tick(env)
    assert len(handled) == 1, [e.text for e in handled]
    assert not (handled[0].metadata or {}).get("kanban_owner_wake"), "the notifier's wake is the turn"
    assert tid in handled[0].text


def test_needs_input_drop_logs_at_info(env, caplog):
    """A needs_input item dropped without a delivered turn leaves an INFO line naming why."""
    import logging

    tid = _card(env, session="20261003_cron_000000")
    _event(tid, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    with caplog.at_level(logging.INFO, logger="gateway.kanban_owner_wake"):
        assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=_held_state(env, 0))) == 0
    lines = [r.getMessage() for r in caplog.records
             if r.levelno == logging.INFO and "needs_input" in r.getMessage()]
    assert len(lines) == 1 and tid in lines[0] and "no live session-store entry" in lines[0], lines


def test_rejected_sub_wake_falls_back_to_the_owner_wake(env, monkeypatch):
    """t_156cc147: a sub wake the adapter does not accept (WakeNotAccepted) marks nothing, so the
    owner still gets its turn. Before the fix the sub's existence alone withheld it."""
    adapter = env["adapter"]
    accept = adapter.handle_message

    async def reject_sub(event):
        if (event.metadata or {}).get("kanban_owner_wake"):
            await accept(event)
        else:
            adapter.handled.append(event)

    monkeypatch.setattr(adapter, "handle_message", reject_sub)
    tid = _card(env)
    with kb.connect_closing() as conn:
        kbn.add_notify_sub(conn, task_id=tid, platform="discord", chat_id=CHAT,
                           chat_type="group", user_id=HUMAN, delivery_mode="notify+wake")
    _event(tid, "blocked", {"kind": "needs_input", "reason": "ruling?"})
    handled = _tick(env)
    owner_turns = [e for e in handled if (e.metadata or {}).get("kanban_owner_wake")]
    assert len(owner_turns) == 1 and tid in owner_turns[0].text, [e.text for e in handled]


# --- t_a80a80d1: a repeat needs_input block routed to TRIAGE (block_loop_detected) -----------------------------
_LOOP = {"kind": "needs_input", "recurrences": 2, "limit": 2, "source_status": "ready",
         "reason": "Need a ruling on the wave-2 split."}


def _triage(env, monkeypatch, *, downgrade=None, sub=True, status="triage", assignee="worker"):
    from gateway import kanban_watchers as kw

    monkeypatch.setattr(kw, "_wake_downgrade_reason", lambda *a, **k: downgrade)
    tid = _card(env, title="wave 2 split")
    if sub:
        _wake_sub_on_owner_chat(env, tid)
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = ?, assignee = ? WHERE id = ?", (status, assignee, tid))
    _event(tid, "block_loop_detected", dict(_LOOP))
    return tid


def _owner_turns(handled):
    return [e for e in handled if (e.metadata or {}).get("kanban_owner_wake")]


def test_triage_move_with_downgraded_sub_wake_still_wakes_the_owner(env, monkeypatch):
    """RED before t_a80a80d1: the sub's wake went out as a notify and the owner-wake never scanned the kind."""
    tid = _triage(env, monkeypatch, downgrade="host load 89")
    handled = _tick(env)
    turns = _owner_turns(handled)
    assert len(turns) == 1 and len(handled) == 1, [e.text for e in handled]
    assert tid in turns[0].text and "TRIAGE" in turns[0].text and "waits on your ruling" in turns[0].text
    assert "needs_input" in turns[0].text and "Need a ruling on the wave-2 split." in turns[0].text


def test_triage_move_with_no_subscription_wakes_the_owner_once(env, monkeypatch):
    """RED before t_a80a80d1: a reopened card had no sub left, and nothing else woke the home session."""
    tid = _triage(env, monkeypatch, sub=False)
    handled = _tick(env)
    turns = _owner_turns(handled)
    assert len(turns) == 1 and len(handled) == 1, [e.text for e in handled]
    assert tid in turns[0].text and "TRIAGE" in turns[0].text


def test_triage_move_with_delivered_sub_wake_is_one_turn(env, monkeypatch):
    """The notifier's DELIVERED wake marks the event carried: the owner-wake adds no second turn."""
    tid = _triage(env, monkeypatch, downgrade=None)
    handled = _tick(env)
    assert len(handled) == 1, [e.text for e in handled]
    assert not (handled[0].metadata or {}).get("kanban_owner_wake"), "the notifier's wake is the turn"
    assert tid in handled[0].text


def test_triage_move_on_a_card_that_left_triage_does_not_wake(env, monkeypatch):
    """Freshness: the card was ruled on (back to ready) before the tick; the triage wake is stale."""
    _triage(env, monkeypatch, sub=False, status="ready")
    assert _tick(env) == []


def test_triage_move_on_a_human_owned_card_is_left_to_the_deferral(env, monkeypatch):
    """Send-back round 1 (F189 W4 / Prism b6fa11ff16ee): the downgraded wake of a human:* card is PARKED by the
    human-owner deferral, which fires it. The owner-wake adds no turn of its own: at most one per event."""
    tid = _triage(env, monkeypatch, downgrade="proc_paused", assignee="human:apollo")
    _tick(env)
    handled = _tick(env)  # a second tick: the owner-wake must not pick the event up later either
    assert len(handled) == 1 and not _owner_turns(handled), [e.text for e in handled]
    assert tid in handled[0].text and "(deferred " in handled[0].text, "the one turn is the deferral's"


# --- t_3151f3fd: a routed review_deadman event wakes the recipient the producer resolved --------------------------
def _recipient_session(env):
    return env["store"].get_or_create_session(SessionSource(
        platform=Platform.DISCORD, chat_id=OTHER_CHAT, chat_type="group", user_id=HUMAN))


@pytest.mark.parametrize("route", ["alerts-home", "fallback"])
def test_routed_review_deadman_wakes_the_named_recipient_not_the_home(env, route):
    """hermes-home review deadman, card homed to an #alerts session: the event names the operator sub's session.
    One turn into THAT session; the home session gets nothing."""
    rcpt = _recipient_session(env)
    tid = _card(env)
    _event(tid, "review_deadman", {"by": "kanban-review-deadman", "waiting_min": 25, "episode": 1, "cycle": 0,
                                   "recipient_route": route, "recipient_session_key": rcpt.session_key,
                                   "recipient_chat": OTHER_CHAT, "recipient_profile": "default"})
    handled = _tick(env)
    assert len(handled) == 1, [e.text for e in handled]
    ev = handled[0]
    assert ev.metadata["gateway_session_key"] == rcpt.session_key
    assert ev.source.chat_id == OTHER_CHAT and tid in ev.text
    assert len(_tick(env)) == 1, "no second turn on the next tick"


def test_home_route_review_deadman_still_wakes_the_home(env):
    tid = _card(env)
    _event(tid, "review_deadman", {"by": "kanban-review-deadman", "waiting_min": 25, "episode": 1, "cycle": 0})
    [ev] = _tick(env)
    assert ev.metadata["gateway_session_key"] == env["owner"].session_key


def test_routed_recipient_is_read_only_from_review_deadman_events():
    assert ow.routed_recipient({"kind": "review_deadman", "payload": {
        "recipient_route": "alerts-home", "recipient_session_key": "k"}}) == "k"
    assert ow.routed_recipient({"kind": "review_deadman", "payload": {
        "recipient_route": "home", "recipient_session_key": "k"}}) == ""
    assert ow.routed_recipient({"kind": "blocked", "payload": {
        "recipient_route": "fallback", "recipient_session_key": "k"}}) == ""



# --- t_6a70430e: a routed mechanical_wake event wakes the recipient the producer resolved --------------------------
def _mech(tid, extra=None):
    _event(tid, "mechanical_wake", dict({"by": "card-mechanical-wake", "source": "detached-run",
                                         "episode": "detached:r1", "text": "job x rc=1"}, **(extra or {})))


@pytest.mark.parametrize("route", ["alerts-home", "fallback"])
def test_routed_mechanical_wake_wakes_the_named_recipient_not_the_home(env, route):
    rcpt = _recipient_session(env)
    tid = _card(env)
    _mech(tid, {"recipient_route": route, "recipient_session_key": rcpt.session_key,
                "recipient_chat": OTHER_CHAT, "recipient_profile": "default"})
    handled = _tick(env)
    assert len(handled) == 1, [e.text for e in handled]
    assert handled[0].metadata["gateway_session_key"] == rcpt.session_key
    assert handled[0].source.chat_id == OTHER_CHAT and tid in handled[0].text


def test_home_route_mechanical_wake_wakes_the_home(env):
    tid = _card(env)
    _mech(tid, {"recipient_route": "home", "recipient_session_key": "ignored"})
    [ev] = _tick(env)
    assert ev.metadata["gateway_session_key"] == env["owner"].session_key


def test_mechanical_wake_without_a_recipient_wakes_the_home(env):
    tid = _card(env)
    _mech(tid)
    [ev] = _tick(env)
    assert ev.metadata["gateway_session_key"] == env["owner"].session_key


def test_routed_mechanical_wake_to_a_recipient_with_no_live_session_wakes_nobody_else(env):
    tid = _card(env)
    _mech(tid, {"recipient_route": "fallback", "recipient_session_key": "agent:main:discord:group:999:999"})
    handled = _tick(env)
    assert all(e.metadata.get("gateway_session_key") != env["owner"].session_key for e in handled), \
        "a routed event never falls back to the home session"


def test_routed_recipient_reads_both_producer_kinds():
    p = {"recipient_route": "fallback", "recipient_session_key": "k"}
    assert ow.routed_recipient({"kind": "mechanical_wake", "payload": p}) == "k"
    assert ow.routed_recipient({"kind": "review_deadman", "payload": p}) == "k"
    assert ow.routed_recipient({"kind": "mechanical_wake", "payload": dict(p, recipient_route="home")}) == ""


# --- t_b087ccd7: a foreign session's comment on a parked card -------------------

FOREIGN = "20261115_203225_eaba8156"
_real_time = time.time


def _parked(tid, status="scheduled"):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = ?, next_eligible_at = ? WHERE id = ?",
                     (status, int(time.time()) + 6 * 3600, tid))


def _comment(env, tid, body, *, session=FOREIGN, author="default"):
    env["monkeypatch"].setenv("HERMES_SESSION_ID", session)
    try:
        with kb.connect_closing() as conn:
            kb.add_comment(conn, tid, author, body)
    finally:
        env["monkeypatch"].delenv("HERMES_SESSION_ID", raising=False)


def _comment_state(env):
    state = ow.WakeState(Path(get_hermes_home()) / "gateway" / "c.json")
    state.cursors = {"default": 0}
    state.comment_floor = {"default": 0}
    return state


def test_foreign_comment_on_deferred_card_wakes_owner_once(env):
    tid = _card(env, title="review desk card")
    _parked(tid)
    ruling = "Filer ruling: hold lifted, the desk lands it. " + "x" * 400
    _comment(env, tid, ruling)
    state = _comment_state(env)
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=state)) == 1
    text = _one_turn(env, env["adapter"].handled)
    assert tid in text and FOREIGN in text and "commented while the card is scheduled" in text
    assert ruling[:300] in text and ruling[:301] not in text, "first 300 chars only"
    assert asyncio.run(ow.tick(env["runner"], now=1000.0 + ow.COALESCE_SECONDS + 1, state=state)) == 0


def test_second_foreign_comment_within_debounce_does_not_wake(env):
    tid = _card(env)
    _parked(tid, "blocked")
    _comment(env, tid, "first ruling")
    state = _comment_state(env)
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=state)) == 1
    _comment(env, tid, "second ruling, a minute later")
    assert asyncio.run(ow.tick(env["runner"], now=1060.0, state=state)) == 0
    assert asyncio.run(ow.tick(env["runner"], now=1000.0 + ow.COALESCE_SECONDS + 1, state=state)) == 0
    assert len(env["adapter"].handled) == 1 and not state.pending


@pytest.mark.parametrize(("author", "session"), [
    ("kanban", FOREIGN), ("obligations", FOREIGN), ("detached-run", FOREIGN),
    ("unverified:default", FOREIGN), ("default", "cron_abc123_20261211"),
])
def test_machine_comment_on_parked_card_does_not_wake(env, author, session):
    tid = _card(env)
    _parked(tid)
    _comment(env, tid, "automation line", session=session, author=author)
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=_comment_state(env))) == 0
    assert env["adapter"].handled == []


def test_own_session_comment_on_parked_card_does_not_wake(env):
    tid = _card(env)
    _parked(tid)
    _comment(env, tid, "note to self", session=env["owner"].session_id)
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=_comment_state(env))) == 0
    assert env["adapter"].handled == []


def test_foreign_comment_on_running_card_does_not_wake(env):
    tid = _card(env)
    _comment(env, tid, "fyi")
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=_comment_state(env))) == 0


def test_comment_on_ready_card_later_parked_does_not_wake(env):
    """Prism 21635d93c512: the status the comment was WRITTEN under decides, not the status at scan time."""
    tid = _card(env)
    _comment(env, tid, "fyi, posted while the card was not parked")
    _parked(tid)
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=_comment_state(env))) == 0
    assert env["adapter"].handled == []


def test_comment_on_parked_card_later_ready_is_decided_by_delivery_freshness(env):
    """The snapshot (blocked) makes it eligible; the card going ready before the tick is the delivery-time
    freshness check's call, as for every other trigger (ready is not final: it still wakes)."""
    tid = _card(env)
    _parked(tid, "blocked")
    _comment(env, tid, "ruling posted while parked")
    with kb.connect_closing() as conn:
        row = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'commented' "
                           "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
    assert json.loads(row[0])["status"] == "blocked"
    _parked(tid, "ready")
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=_comment_state(env))) == 1
    assert "commented while the card is blocked" in _one_turn(env, env["adapter"].handled)


def test_first_upgraded_tick_skips_comment_history_then_wakes_on_a_new_one(env):
    """Prism eff0ec0a3b73: an old foreign comment past the saved lifecycle cursor is history, not news."""
    tid = _card(env)
    _parked(tid)
    _comment(env, tid, "week-old ruling")
    state = ow.WakeState(Path(get_hermes_home()) / "gateway" / "c.json")
    state.cursors = {"default": 0}   # an upgraded gateway: lifecycle cursor saved, no comment floor yet
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=state)) == 0
    assert state.cursors["default"] > 0 and state.comment_floor["default"] > 0
    _comment(env, tid, "fresh ruling")
    assert asyncio.run(ow.tick(env["runner"], now=1000.0 + ow.COALESCE_SECONDS + 1, state=state)) == 1
    assert '"fresh ruling"' in _one_turn(env, env["adapter"].handled)


def test_owner_comment_cannot_reserve_the_debounce_window(env):
    """Prism d393bbec54a2: an owner comment the scan could not attribute (the card's home is the session KEY)
    is cut as the owner's before the debounce, so the foreign comment right after it still wakes."""
    tid = _card(env, session=env["owner"].session_key)
    _parked(tid)
    _comment(env, tid, "owner note", session=env["owner"].session_id)
    _comment(env, tid, "foreign ruling")
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=_comment_state(env))) == 1
    text = _one_turn(env, env["adapter"].handled)
    assert '"foreign ruling"' in text and "owner note" not in text


def test_excerpt_is_bound_to_the_comment_id(env):
    """Prism 7f4eb61c7063: two comments by one author in one second, different sessions: quote the foreign one."""
    tid = _card(env)
    _parked(tid)
    env["monkeypatch"].setattr(kb.time, "time", lambda: 1_797_000_000.0)
    _comment(env, tid, "foreign ruling")
    _comment(env, tid, "owner note", session=env["owner"].session_id)
    env["monkeypatch"].setattr(kb.time, "time", _real_time)
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=_comment_state(env))) == 1
    text = _one_turn(env, env["adapter"].handled)
    assert '"foreign ruling"' in text and "owner note" not in text


def test_legacy_comment_event_without_id_gets_no_excerpt(env):
    with kb.connect_closing() as conn:
        assert ow.comment_text(conn, "t_x", None) == ""


def test_gateway_slash_comment_from_idle_chat_wakes_owner(env):
    """Prism b66c38ca1d47: an in-gateway ``/kanban comment`` runs before a turn binds a session and with no
    ambient HERMES_SESSION_ID; the explicit slash caller must still be the event's actor session."""
    from hermes_cli import kanban as kcli
    from hermes_cli import kanban_identity as kid

    tid = _card(env)
    _parked(tid)
    env["monkeypatch"].setattr(kb, "_process_is_gateway", lambda: True)
    # The live operator gateway proves its own label (no ``unverified:`` prefix on the author).
    env["monkeypatch"].setattr(kid, "_runs_under_operator_gateway", lambda name: True)
    kcli.run_slash(f"comment {tid} --body 'Please resume'", session_id=FOREIGN)
    with kb.connect_closing() as conn:
        row = conn.execute("SELECT actor_session_id FROM task_events WHERE task_id = ? AND kind = 'commented' "
                           "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
    assert row[0] == FOREIGN
    env["monkeypatch"].setattr(kb, "_process_is_gateway", lambda: False)
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=_comment_state(env))) == 1
    assert '"Please resume"' in _one_turn(env, env["adapter"].handled)


# --- t_acf9069c: a card handed to another session's home wakes the receiver ----

SENDER = "20261111_224326_f1a10ee6"


def _todo_operator_card(env, body):
    """The measured shape (t_0e5a4856, t_618b6dcb): a todo card on human:apollo, homed to the receiver."""
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, boomerang_wake=True, title="Prism router fault", assignee="human:apollo",
                             session_id=env["owner"].session_id, body=body)
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (tid,))
    return tid


def _home_moved(env, tid, *, actor, previous, to):
    env["monkeypatch"].setenv("HERMES_SESSION_ID", actor)
    try:
        with kb.connect_closing() as conn, kb.write_txn(conn):
            kb._append_event(conn, tid, "home_moved", {
                "previous_session": previous, "session_id": to,
                "to": {"platform": "discord", "chat_id": CHAT, "session_id": ""},
                "to_label": f"<#{CHAT}>", "pointers": []})
            return conn.execute("SELECT MAX(id) FROM task_events WHERE task_id = ?", (tid,)).fetchone()[0]
    finally:
        env["monkeypatch"].delenv("HERMES_SESSION_ID", raising=False)


def test_home_moved_to_another_session_wakes_the_receiver_once(env):
    body = ("Prism router answers 503 on every review.\nSeen 20:30 on mac-studio.\n"
            "third line\nfourth line\nfifth line\nsixth line\nseventh line")
    tid = _todo_operator_card(env, body)
    _home_moved(env, tid, actor=SENDER, previous=SENDER, to=env["owner"].session_id)
    state = _comment_state(env)
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=state)) == 1
    text = _one_turn(env, env["adapter"].handled)
    assert tid in text and SENDER in text and "handed to this session" in text
    assert "Prism router answers 503 on every review." in text and "Seen 20:30 on mac-studio." in text
    assert "seventh line" not in text, "first lines of the body only"


def test_home_moved_replayed_does_not_wake_twice(env):
    tid = _todo_operator_card(env, "hand-over body")
    _home_moved(env, tid, actor=SENDER, previous=SENDER, to=env["owner"].session_id)
    state = _comment_state(env)
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=state)) == 1
    state.cursors = {"default": 0}   # the same event scanned again (cursor rewound, a second scan)
    assert asyncio.run(ow.tick(env["runner"], now=1000.0 + ow.COALESCE_SECONDS + 1, state=state)) == 0
    reloaded = ow.WakeState(state.path)   # and after a restart
    reloaded.cursors = {"default": 0}
    assert asyncio.run(ow.tick(env["runner"], now=1000.0 + 2 * ow.COALESCE_SECONDS + 2, state=reloaded)) == 0
    assert len(env["adapter"].handled) == 1


def test_home_moved_to_self_does_not_wake(env):
    tid = _todo_operator_card(env, "body")
    own = env["owner"].session_id
    _home_moved(env, tid, actor=own, previous=SENDER, to=own)   # the receiver took the card itself
    _home_moved(env, tid, actor=SENDER, previous=own, to=own)   # a no-op rehome (same home before and after)
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=_comment_state(env))) == 0
    assert env["adapter"].handled == []


def test_cards_held_by_the_start_line_share_one_home_turn_and_start_no_child(env):
    """t_33fac8f7: held cards are boomerang cards; a child per card would add agents to the host refusing starts."""
    from hermes_cli.kanban_studio_load_wake import WAKE_SOURCE
    with kb.connect_closing() as conn:
        tids = [kb.create_task(conn, boomerang_wake=True, title=f"held {i}", assignee="worker",
                               session_id=env["owner"].session_id) for i in range(2)]
    for tid in tids:
        _event(tid, "mechanical_wake", {"source": WAKE_SOURCE, "text": f"{tid} is ready and has waited 31 min"})
    text = _one_turn(env, _tick(env))
    assert all(f"{tid} is ready and has waited 31 min" in text for tid in tids)


@pytest.mark.parametrize(("app", "title", "want"), [
    (5078964, "Open P1", None), (5078964, "Round cap reached: no further review", "Prism: no further review at this head"),
    (15368, "Open P1", "red: prism")])
def test_an_open_review_is_not_red_ci_in_the_owner_wake(monkeypatch, app, title, want):
    """t_ba39110a: on green CI the review App's failing run woke the owner with ``red: prism``."""
    _fake_gh(monkeypatch, [{"id": 1, "name": "ci", "conclusion": "success", "check_suite": {"id": 1}},
                           {"id": 2, "name": "prism", "conclusion": "failure", "check_suite": {"id": 2},
                            "app": {"id": app}, "output": {"title": title}, "html_url": "u"}], {})
    said = ow.pr_is_red_or_dirty(ow.query_pr_health("ANG-Ventures/hermes-home", 2694))
    assert (said or "").startswith(want) if want else said is None
