"""t_f4e8ecde: on a card homed to ``operator:<name>``, a foreign comment and a changed home are one line each in the
subscribed chat, and a handback is a turn there, also while it is parked on the review-hold lane."""
from __future__ import annotations

import asyncio
import logging
import time

import pytest

from gateway import kanban_operator_home as oph
from gateway import kanban_owner_wake as ow
from gateway.config import GatewayConfig
from gateway.platforms.base import SendResult
from tests.gateway.test_kanban_hold_wake import BUSY, _operator_card, gate  # noqa: F401
from tests.gateway.test_kanban_owner_wake import (
    CHAT, FOREIGN, OTHER_CHAT, SENDER, _cfg, _comment, _home_moved, _parked, _tick, env,  # noqa: F401
)
from tests.gateway.test_kanban_wake_rows import _fresh_memo  # noqa: F401 -- each test's board counts its events from 1
from hermes_cli import kanban_db as kb
from hermes_constants import get_default_hermes_root

HOLD = "_review-hold"
OPERATOR = "operator:apollo"


def _lines(env):  # health: allow F811 -- a pytest fixture
    return [s for s in env["adapter"].sent if s["text"].startswith("📌")]


def _switch_off():
    path = get_default_hermes_root().joinpath(*oph.OFF)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def _parked_card(env, **kw):  # health: allow F811 -- a pytest fixture
    tid = _operator_card(**kw)
    _parked(tid, "blocked")
    _tick(env)   # the first tick only sets the comment floor
    return tid


def _hand_back(tid, reviewer=HOLD):
    _cfg(review_hold_assignee=HOLD)
    with kb.connect_closing() as conn:
        kb.request_review(conn, tid, force=True, reviewer=reviewer, summary="PR ANG-Ventures/hermes-home#21654 open")


@pytest.mark.parametrize("card", [{}, {"mode": "notify"}, {"chat": OTHER_CHAT}, {"assignee": "human:apollo"}])
def test_each_foreign_comment_is_one_line_and_no_turn(env, gate, card):  # health: allow F811 -- a pytest fixture
    tid = _parked_card(env, **card)
    _comment(env, tid, "ruling: take B\nand land it")
    _comment(env, tid, "second ruling, the same minute")
    _tick(env)
    assert _tick(env) == []
    first, second = _lines(env)
    assert first["chat_id"] == card.get("chat", CHAT)
    assert tid in first["text"] and FOREIGN in first["text"] and "ruling: take B and land it" in first["text"]
    assert "second ruling" in second["text"]


def test_the_subscribed_sessions_own_comment_is_no_news(env, gate):  # health: allow F811 -- a pytest fixture
    tid = _parked_card(env)
    _comment(env, tid, "note to self", session=env["owner"].session_id)
    assert _tick(env) == [] and _lines(env) == []


def test_a_home_moved_to_the_operator_is_one_line(env, gate):  # health: allow F811 -- a pytest fixture
    tid = _parked_card(env)
    _home_moved(env, tid, actor=SENDER, previous=SENDER, to=OPERATOR)
    _tick(env)
    env["runner"]._kanban_owner_wake_state.cursors = {"default": 0}   # the same event scanned again
    assert _tick(env) == []
    [line] = _lines(env)
    assert tid in line["text"] and SENDER in line["text"]


@pytest.mark.parametrize("why", [BUSY, None])
@pytest.mark.parametrize("reviewer", [HOLD, None])
def test_a_handback_is_one_turn_on_the_hold_lane_and_under_host_load(env, gate, why, reviewer):  # health: allow F811 -- a pytest fixture
    gate["why"] = why
    tid = _operator_card()
    _hand_back(tid, reviewer)
    _tick(env)
    [turn] = _tick(env)
    assert tid in turn.text and "PR ANG-Ventures/hermes-home#21654 open" in turn.text
    assert turn.source.chat_id == CHAT and _lines(env) == []
    with kb.connect_closing() as conn:
        assert not [e for e in kb.list_events(conn, tid) if e.kind == "notify_suppressed"]


def test_a_line_whose_send_failed_is_sent_on_a_later_tick(env, gate, monkeypatch):  # health: allow F811 -- a pytest fixture
    tid = _parked_card(env)
    _comment(env, tid, "ruling")
    send = env["adapter"].send

    async def refuse(*a, **k):
        raise RuntimeError("discord 503")

    monkeypatch.setattr(env["adapter"], "send", refuse)
    _tick(env)
    monkeypatch.setattr(env["adapter"], "send", send)
    _tick(env)
    _tick(env)
    assert len(_lines(env)) == 1


def test_the_switch_file_is_read_per_event(env, gate):  # health: allow F811 -- a pytest fixture
    tid = _parked_card(env)
    _switch_off()
    _comment(env, tid, "ruling")
    _home_moved(env, tid, actor=SENDER, previous=SENDER, to=OPERATOR)
    _hand_back(tid)
    assert _tick(env) == [] and _lines(env) == []
    get_default_hermes_root().joinpath(*oph.OFF).unlink()
    _parked(tid)
    _comment(env, tid, "after the switch came back")
    _tick(env)
    assert ["after the switch came back" in s["text"] for s in _lines(env)] == [True]


def test_the_gateway_of_another_profile_leaves_the_card_to_the_one_it_names(env, gate):  # health: allow F811 -- a pytest fixture
    """t_1ca9d727: ``hermes -p aegis gateway`` took "default" for its own bot, and 403'd on Apollo's channels."""
    env["runner"]._active_profile_name = lambda: "aegis"
    tid = _parked_card(env)
    _comment(env, tid, "ruling")
    assert _tick(env) == [] and _lines(env) == []
    _hand_back(tid)
    assert _tick(env) == [] and _lines(env) == []


def test_the_multiplexing_default_gateway_posts_the_line(env, gate):  # health: allow F811 -- a pytest fixture
    env["runner"].config = GatewayConfig(multiplex_profiles=True)
    tid = _parked_card(env)
    _comment(env, tid, "ruling")
    _tick(env)
    [line] = _lines(env)
    assert tid in line["text"] and line["chat_id"] == CHAT


def _refusing(env, monkeypatch, answer):  # health: allow F811 -- a pytest fixture
    tried = []

    async def send(*a, **k):
        tried.append(a)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(env["adapter"], "send", send)
    return tried


@pytest.mark.parametrize("answer", [
    SendResult(success=False, error="403 Forbidden (error code: 50001): Missing Access"),
    SendResult(success=False, error="404 Not Found (error code: 10003): Unknown Channel", error_kind="not_found"),
    RuntimeError("403 Forbidden (error code: 50001): Missing Access"),
])
def test_a_chat_that_refuses_the_bot_is_tried_once(env, gate, monkeypatch, caplog, answer):  # health: allow F811 -- a pytest fixture
    tid = _parked_card(env)
    tried = _refusing(env, monkeypatch, answer)
    _comment(env, tid, "ruling")
    _comment(env, tid, "second ruling")
    with caplog.at_level(logging.WARNING, logger=oph.logger.name):
        for _ in range(3):
            _tick(env)
    [warning] = [r.getMessage() for r in caplog.records if r.name == oph.logger.name]
    assert tid in warning and CHAT in warning and "error code: " in warning and "2 event(s)" in warning
    assert len(tried) == 1 and env["runner"]._kanban_owner_wake_state.pending == {}


def test_a_send_that_keeps_failing_is_tried_a_few_times_an_hour(env, gate, monkeypatch):  # health: allow F811 -- a pytest fixture
    tid = _parked_card(env)
    tried = _refusing(env, monkeypatch, SendResult(success=False, error="503 Service Unavailable"))
    _comment(env, tid, "ruling")
    start = time.time()

    async def an_hour():
        for at in range(0, 3600, 5):   # the notifier's interval
            await ow.tick(env["runner"], now=start + at, use_default_pr_health=False)

    asyncio.run(an_hour())
    assert 3 <= len(tried) <= 15


def test_a_timer_end_posted_as_a_line_leaves_a_receipt(env, gate, monkeypatch):  # health: allow F811 -- a pytest fixture
    """t_ab4a0ffa: this line is the only word the chat gets of the timer. A failed send is no receipt."""
    from tests.gateway.test_kanban_wake_rows import _event, _events, _rows

    tid = _parked_card(env, assignee="human:apollo")
    _event(tid, "schedule_elapsed")
    _comment(env, tid, "another line, no timer")
    send = env["adapter"].send

    async def refuse(*a, **k):
        raise RuntimeError("discord 503")

    monkeypatch.setattr(env["adapter"], "send", refuse)
    _tick(env)
    assert _rows() == []
    monkeypatch.setattr(env["adapter"], "send", send)
    _tick(env)
    assert len(_lines(env)) == 2
    (row,) = _rows()
    assert (row["card"], row["event"], row["kinds"], row["action"], row["chat"]) == (
        tid, _events(tid, "schedule_elapsed")[0], ["schedule_elapsed"], "delivered", f"discord:{CHAT}")


@pytest.mark.parametrize("fell_back, where", [(False, f"discord:{CHAT}:77"), (True, f"discord:{CHAT}")])
def test_a_timer_line_names_where_it_was_sent_and_loads_no_profile(env, tmp_path, monkeypatch, fell_back, where):  # health: allow F811 -- a pytest fixture
    """Prism b49bac82c5bb: the topic the line went to, not the row's. Prism e9147ea72cd4: the line is out, so a config
    outage of the profile that sent it (a ``SystemExit``) may not reach the gateway's loop: no scope is loaded."""
    from gateway import run as gateway_run
    from tests.gateway.test_kanban_wake_rows import _rows
    from hermes_cli.config_backend import ConfigBackendUnavailable

    monkeypatch.setattr(oph._fresh, "_LOGGED", {})
    sent, loaded = [], []

    async def send(chat_id, text, metadata=None):
        sent.append(metadata)
        return SendResult(success=True, raw_response={"thread_fallback": fell_back})

    def outage(home):
        loaded.append(home)
        raise ConfigBackendUnavailable("config backend down")

    monkeypatch.setattr(env["adapter"], "send", send)
    monkeypatch.setattr(gateway_run, "_load_profile_secret_scope", outage)
    runner = env["runner"]
    runner.config = GatewayConfig(multiplex_profiles=True)
    runner._resolve_profile_home_for_source = lambda source: tmp_path / source.profile
    sub = {"platform": "discord", "chat_id": CHAT, "thread_id": "", "delivery_metadata": {"thread_id": "77"},
           "notifier_profile": "other"}
    monkeypatch.setattr(oph, "_target", lambda *_: (env["adapter"], sub))
    item = {"event_id": 7, "kind": "schedule_elapsed", "trigger": "schedule_elapsed", "event_ts": 1}
    card = {"board": "default", "task_id": "t_0000abcd", "title": "t", "items": [item]}
    assert asyncio.run(oph.post_lines(runner, card, {"subs": [sub]}, time.time())) == []
    assert sent == [{"thread_id": "77"}] and loaded == []
    (row,) = _rows()
    assert (row["card"], row["event"], row["stage"], row["chat"], row["profile"]) == (
        "t_0000abcd", 7, "line", where, "other")

    def unwritable(*_):
        raise RuntimeError("no row")

    monkeypatch.setattr(oph._fresh, "log_line", unwritable)
    assert asyncio.run(oph.post_lines(runner, card, {"subs": [sub]}, time.time())) == [], "sent once, never again"
