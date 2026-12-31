"""A handback says so when another model than the expected one did the work (t_ac8c514d)."""
from __future__ import annotations

import json
import time

import pytest

from agent.error_classifier import FailoverReason
from agent.fallback_notice import fallback_reason_text
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_superseded_open
from hermes_cli.kanban_ran_on import ran_on_line

T0 = 1798700000
OPUS, SOL, ASTRA = "claude-opus-5-6", "gpt-6.2-sol", "gpt-6.3-astra"


def _at(minutes):
    return time.strftime("%H:%M", time.localtime(T0 + 60 * minutes))


def _hop(minutes, source, target, reason="timeout", **extra):
    return minutes, {"stage": "runtime", "from_provider": "p1", "from_model": source, "to_provider": "p2",
                     "to_model": target, "reason": reason, **extra}


@pytest.fixture
def claimed(tmp_path, monkeypatch):
    """``claimed(*hops)`` -> (conn, task id, run id) of a running card whose run recorded ``hops``."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "board.db"))
    monkeypatch.setattr(kb, "configured_review_policy", lambda: "all")
    kb.init_db()
    with kb.connect_closing() as conn:
        def make(*hops):
            tid = kb.create_task(conn, title="t", assignee="worker")
            run_id = kb.claim_task(conn, tid).current_run_id
            with kb.write_txn(conn):
                for minutes, payload in hops:
                    kb._append_event(conn, tid, "worker_route_substituted", payload, run_id=run_id)
                    conn.execute("UPDATE task_events SET created_at = ? WHERE id = last_insert_rowid()",
                                 (T0 + 60 * minutes,))
            return conn, tid, run_id
        yield make


def _complete(conn, tid, run_id):
    assert kb.complete_task(conn, tid, summary="shipped it\nfriction: none", metadata={"tests_run": 1},
                            expected_run_id=run_id)
    return "completed"


def _review(conn, tid, run_id):
    assert kb.request_review(conn, tid, summary="shipped it\nfriction: none", reviewer="human",
                             expected_run_id=run_id)
    return "review_requested"


CASES = [
    pytest.param([], None, id="no event"),
    pytest.param([_hop(0, OPUS, OPUS), _hop(1, OPUS, OPUS, "overloaded")], None, id="provider only"),
    pytest.param([_hop(0, OPUS, SOL, "content_policy_blocked")],
                 f"Ran on {SOL} instead of {OPUS} from {_at(0)}: content policy blocked the request",
                 id="one model change"),
    pytest.param([_hop(0, OPUS, OPUS, "timeout"), _hop(5, OPUS, SOL, "billing"), _hop(9, SOL, ASTRA, "overloaded")],
                 f"Ran on {ASTRA} instead of {OPUS} from {_at(5)}: billing or quota exhausted",
                 id="several hops"),
    pytest.param([_hop(0, OPUS, SOL, "billing"), _hop(7, SOL, OPUS, "overloaded")],
                 f"Ran on {SOL} instead of {OPUS} from {_at(0)} to {_at(7)}: billing or quota exhausted",
                 id="back on the expected model"),
]


def _park(conn, tid, run_id):
    """A completion whose closed PR has an open superseder goes to review through its own path."""
    target = {"closed": "o/r#1", "successor": "o/r#2", "token": "CLOSED: SUPERSEDED-BY #2"}
    assert kanban_superseded_open.park(conn, tid, [target], expected_run_id=run_id, summary="shipped it",
                                       metadata={}, own_prs=["o/r#1"])


def test_a_card_parked_on_a_superseding_pr_says_it_too(claimed):
    conn, tid, run_id = claimed(_hop(0, OPUS, SOL, "billing"))
    line = f"Ran on {SOL} instead of {OPUS} from {_at(0)}: billing or quota exhausted"
    _park(conn, tid, run_id)
    assert kb.get_run(conn, run_id).summary.endswith(f"shipped it\n{line}")
    [event] = [e for e in kb.list_events(conn, tid) if e.kind == "review_requested"]
    assert event.payload["ran_on"] == line


@pytest.mark.parametrize("hand_back", [_complete, _review])
@pytest.mark.parametrize("hops, line", CASES)
def test_the_handback_ends_with_the_line_only_when_the_model_changed(claimed, hand_back, hops, line):
    conn, tid, run_id = claimed(*hops)
    kind = hand_back(conn, tid, run_id)
    written = "shipped it\nfriction: none"
    assert kb.get_run(conn, run_id).summary == (f"{written}\n{line}" if line else written)
    payload = json.loads(conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = ?", (tid, kind)).fetchone()[0])
    assert payload["summary"] == "shipped it"
    assert payload.get("ran_on") == line


def test_an_earlier_run_of_the_card_is_not_this_runs_model(claimed):
    conn, _, first = claimed(_hop(0, OPUS, SOL))
    assert ran_on_line(conn, first) and ran_on_line(conn, first + 1) is None


@pytest.mark.parametrize("source, target, changed", [
    ("gpt-5.4", "openai/gpt-5.4", False),              # Codex -> OpenRouter
    ("anthropic/claude-opus-4.6", "claude-opus-4-6", False),
    ("gpt-5.4", "openai/gpt-5.4-mini", True),
    ("org-a/house-model", "org-b/house-model", True),  # unknown ids: the namespace is part of the name
    ("custommodel", "CustomModel", True),
])
def test_another_spelling_of_the_same_model_is_no_change(claimed, source, target, changed):
    conn, _, run_id = claimed(_hop(0, source, target))
    assert bool(ran_on_line(conn, run_id)) is changed


@pytest.mark.parametrize("extra, words", [
    ({"cause": "rate_limit"}, "rate limit"), ({}, "provider failure")])
def test_a_start_up_fallback_gives_the_cause_not_the_raw_error(claimed, extra, words):
    conn, _, run_id = claimed(_hop(0, OPUS, SOL, "Codex credential is in cooldown.", stage="auth", **extra))
    assert ran_on_line(conn, run_id).endswith(f": {words}")


def test_an_unreadable_event_does_not_stop_the_handback(claimed):
    conn, tid, run_id = claimed(_hop(0, OPUS, SOL), _hop(1, OPUS, SOL))
    conn.execute("UPDATE task_events SET payload = '[1]' WHERE kind = 'worker_route_substituted'")
    conn.commit()
    _complete(conn, tid, run_id)
    assert kb.get_run(conn, run_id).summary == "shipped it\nfriction: none"


@pytest.mark.parametrize("reason", list(FailoverReason))
def test_every_reason_has_words_of_its_own(reason):
    from agent.fallback_notice import _FALLBACK_REASON_LABELS

    assert reason in _FALLBACK_REASON_LABELS
    assert "_" not in fallback_reason_text(reason).replace("base_url", "")
