"""t_0f870876: the wake-skipped log line names its real cause instead of "this chat's own session" for all.

Unit: one test per cause on ``wake_skip_cause``. Real notifier tick (fixtures of test_kanban_lifecycle_inbox):
the line carries the cause, and the wakes/posts of the tick are identical to the old line's tick.
"""
import logging

import pytest
from types import SimpleNamespace as Ev

from gateway import kanban_watchers as kw
from tests.gateway.test_kanban_lifecycle_inbox import SESSION_A, SUB_SESSION, _tick, env  # noqa: F401 (fixture)

OLD = "transition made by this chat's own session"


def _ev(i, kind="completed"):
    return Ev(id=i, kind=kind)


def test_own_session():
    assert kw.wake_skip_cause([_ev(1)], {1}, set(), {}) == "own-session"


def test_alerts_own():
    assert kw.wake_skip_cause([_ev(1)], {1}, {1}, {}) == "alerts-own"


def test_suppressed_carries_the_receipt_reason():
    assert kw.wake_skip_cause([_ev(1)], set(), set(), {1: "closer-on-owned-card"}) == \
        "suppressed:closer-on-owned-card"


def test_archived_only():
    assert kw.wake_skip_cause([_ev(1, "archived")], {1}, set(), {}) == "archived-only"


def test_mixed_causes_in_event_order_once_each():
    evs = [_ev(1), _ev(2, "blocked"), _ev(3, "archived"), _ev(4, "review_requested"), _ev(5)]
    assert kw.wake_skip_cause(evs, {1, 3, 5}, set(), {2: "self-session", 4: "self-session"}) == \
        "own-session,suppressed:self-session"


def _skip_lines(caplog):
    return [r.getMessage() for r in caplog.records if "wake skipped for" in r.getMessage()]


@pytest.mark.parametrize("card,cause", [
    (dict(home=SESSION_A, actor=SUB_SESSION), "own-session"),
    (dict(home=SUB_SESSION, actor=SUB_SESSION, kind="completed", payload={"summary": "x"}), "suppressed:self-session"),
    (dict(home=SUB_SESSION, actor=SUB_SESSION, kind="archived", payload={}), "archived-only"),
])
def test_real_tick_names_the_cause_and_skips_the_same_wakes(env, monkeypatch, caplog, card, cause):  # noqa: F811
    caplog.set_level(logging.INFO, logger=kw.logger.name)
    with monkeypatch.context() as m:   # main's line text, same tick
        m.setattr(kw, "wake_skip_cause", lambda *a: OLD)
        base_id, base, _ = _tick(env, monkeypatch, main=True, **card)
    old_lines = _skip_lines(caplog)
    caplog.clear()
    task_id, adapter, _ = _tick(env, monkeypatch, main=True, **card)
    assert old_lines == [l.replace(task_id, base_id).replace(cause, OLD) for l in _skip_lines(caplog)]
    assert _skip_lines(caplog) == [f"kanban notifier: wake skipped for {task_id} on telegram/apollo-chat: {cause}"]
    assert base.handled == adapter.handled == []
    assert [s["text"].replace(task_id, "T") for s in adapter.sent] == \
           [s["text"].replace(base_id, "T") for s in base.sent]
