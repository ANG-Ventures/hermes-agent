"""The capped ping has one wording, owned by ``format_timed_out_notice``.

A capped run is booked ``timed_out``; it counts toward the consecutive-failure limit, and once that
trips the dispatcher blocks the card instead of retrying. Both timed_out renderers (the gateway's
inline notifier loop and ``_KanbanNotification``) say the dispatcher retries it until the
consecutive-failure limit is reached, and no locale carries a second capped wording.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from gateway.config import Platform
from gateway.kanban_notify_failures import format_timed_out_notice
from gateway.kanban_watchers_notifier import _KanbanNotification

_LOCALES = Path(__file__).resolve().parents[2] / "locales"
_SENTENCE = "the dispatcher retries it until the consecutive-failure limit is reached"


def test_no_locale_carries_a_capped_ping_key():
    files = [p for p in _LOCALES.glob("*.yaml") if not p.name.endswith(".tui.yaml")]
    assert files
    for path in files:
        ping = yaml.safe_load(path.read_text(encoding="utf-8"))["gateway"]["kanban"]["ping"]
        assert "capped" not in ping and "capped_generic" not in ping, path.name


@pytest.mark.parametrize("error", [
    "capped: run stopped at its iteration cap (300/300)",
    "capped: run stopped at its iteration cap",
])
def test_notifier_path_renders_the_same_capped_sentence(error):
    payload = {"error": error, "retry_status": "ready"}
    d = {
        "sub": {"task_id": "t_x", "platform": "telegram", "chat_id": "c1", "delivery_mode": "notify"},
        "task": SimpleNamespace(title="runs out of turns", assignee="worker"),
        "board": "b1",
        "events": [],
    }
    n = _KanbanNotification(object(), d, platform_cls=Platform, sub_fail_counts={})
    text = n.format_event(SimpleNamespace(id=1, kind="timed_out", payload=payload))
    assert _SENTENCE in text, text
    assert text == format_timed_out_notice(payload, task_id="t_x", board_tag="[b1] ", tag="@worker "), text
