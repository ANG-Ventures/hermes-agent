"""t_2600c6bf: a wake folded into a digest keeps its PR and its reason, and its delivery is in the release log.

Replays 2026-12-28 23:38 PT: the operator-read hold on hermes-home#21825 reached its session as one line of an 18-card
``[wake digest]``. The line was cut inside the card title, and ``logs/kanban-wake-releases`` got no row for it.
"""
from __future__ import annotations

import json

import pytest

from gateway import kanban_wake_freshness as fresh
from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.run_busy import digest_released_wakes
from gateway.session import SessionSource
from gateway.wake_kind import KANBAN
from tests.gateway.test_kanban_owner_wake import _card, _event, _tick, env  # noqa: F401
from tests.gateway.test_wake_budget_and_digest import _busy, _queued, _route

PR = "ANG-Ventures/hermes-home#21825"
TITLE = "Ontology wave 3: leftovers of 12-28: undo-check runs on no schedule, 5 release tests fail on macOS, " + "x" * 80
WHY = (f"[operator-read-hold] {PR} (card t_a368c4e5) is held (hold d909c654) at head 3eee397491b9: operator-read: card "
       "t_54ed0087 says `operator-read: required`; only an operator APPROVE at the exact head lands it.")
HOLD = {"by": "card-mechanical-wake", "source": "operator-read-hold", "episode": f"operator-read-hold:{PR}:d909c654",
        "pr": PR, "text": f"{WHY} The PR only names that card. Read the PR and approve it at its live head."}


@pytest.fixture(autouse=True)
def _fresh_memo(monkeypatch):
    monkeypatch.setattr(fresh, "_RELEASED", {})
    monkeypatch.setattr(fresh, "_LOGGED", {})


def _wake(env, *payloads):  # health: allow F811 -- a pytest fixture
    """The turn the owner-wake sender really builds for a card with these mechanical wakes."""
    tid = _card(env, title=TITLE)
    for payload in payloads:
        _event(tid, "mechanical_wake", payload)
    before = len(env["adapter"].handled)
    (event,) = _tick(env)[before:]
    return tid, event


def _plain(card, text, **meta):
    source = SessionSource(platform=Platform.DISCORD, chat_id="c", user_id="u", chat_type="group")
    return MessageEvent(text=text, source=source, internal=True, wake_kind=KANBAN, metadata={"card_id": card, **meta})


def _fold(*events):
    for event in events[1:]:   # one destination: the digest folds only wakes of the same binding
        event.source = events[0].source
        event.metadata.update({k: v for k, v in events[0].metadata.items() if k.startswith("gateway_session")})
    (digest,) = digest_released_wakes(list(events))
    return digest


def _line(digest, card):
    (line,) = [ln for ln in digest.text.splitlines() if ln.startswith(f"- {card} (")]
    return line


def _rows():
    return [json.loads(line) for p in sorted(fresh.release_log_dir().glob("*.jsonl")) for line in p.read_text().splitlines()]


def test_a_hold_in_a_digest_shows_its_pr_and_its_whole_first_sentence(env):  # health: allow F811 -- a pytest fixture
    tid, hold = _wake(env, HOLD)
    assert _line(_fold(hold, _plain("t_0000000b", "[kanban] b")), tid) == f"- {tid} (handback): {PR}: {WHY}"


@pytest.mark.parametrize("payload,start", [
    ({"pr": 2310, "repo": "o/skills", "text": "It merged. Close it."}, "o/skills#2310: It merged."),
    ({"pr": "https://github.com/o/lab/pull/1099", "text": "It is held."}, "o/lab#1099: It is held."),
    ({"episode": "prism-sendback:o/agent#2167 at 00da", "text": "Sent back."}, "o/agent#2167: Sent back."),
    ({"text": "The cut failed: rc=1\nIt carries your PR o/router#1258."}, "names o/router#1258: The cut failed: rc=1"),
    ({"text": "The job finished: rc=0. Last log line: ok"}, "The job finished: rc=0."),
])
def test_the_pr_is_read_from_every_shape_a_producer_writes(env, payload, start):  # health: allow F811 -- a pytest fixture
    tid, wake = _wake(env, {"by": "card-mechanical-wake", "source": "s", **payload})
    assert _line(_fold(wake, _plain("t_0000000b", "[kanban] b")), tid) == f"- {tid} (handback): {start}"


def test_a_line_stays_bounded_and_names_every_pr_before_the_cut(env):  # health: allow F811 -- a pytest fixture
    tid, wake = _wake(env, *({**HOLD, "pr": f"o/r#{n}", "text": "word " * 250} for n in (1, 2)))
    line = _line(_fold(wake, _plain("t_0000000b", "[kanban] b")), tid)
    assert line.startswith(f"- {tid} (handback): o/r#1, o/r#2: word ") and line.endswith("…") and len(line) < 640


def test_a_delivered_digest_logs_one_row_for_each_card(env):  # health: allow F811 -- a pytest fixture
    tid, hold = _wake(env, HOLD)
    wake_id = hold.metadata[fresh.META_KEY][0]["wake_id"]
    several = _plain("", "two cards", **{fresh.META_KEY: [
        fresh.card_entry(None, t, ["blocked"], 1, "x") for t in ("t_0000000c", "t_0000000d")]})
    digest = _fold(hold, _plain("t_0000000b", "[kanban] b", wake_sub="handback"), several)
    text = digest.text
    assert fresh.filter_event(digest) is False and fresh.filter_event(digest) is False   # both release points check it
    assert digest.text == text
    rows = {r["card"]: r for r in _rows()}
    assert len(_rows()) == 4 and set(rows) == {tid, "t_0000000b", "t_0000000c", "t_0000000d"}
    assert all(r["action"] == "delivered" and r["digest"] is True and "merged" not in r for r in rows.values())
    assert rows[tid]["wake_id"] == wake_id and rows[tid]["kinds"] == ["mechanical_wake"]
    assert rows[tid]["session_id"] == env["owner"].session_id


def test_two_digests_released_together_keep_every_row_and_every_read():
    """The release log counts a wake with a delegation as its read delivered, so the digest holds that read whole."""
    read = "[boomerang-wake] child surfaced t_0000000c\nfinding 1"
    entry = fresh.card_entry(None, "t_0000000c", ["review_deadman"], 1, read, delegation_id="del-1")
    first = _fold(_plain("t_0000000a", "a"), _plain("t_0000000b", "b"))
    second = _fold(_plain("t_0000000c", read, wake_sub="deadman", **{fresh.META_KEY: [entry]}), _plain("t_0000000d", "d"))
    (digest,) = digest_released_wakes([first, second])
    assert read in digest.text
    assert [c["task_id"] for c in digest.metadata[fresh.META_KEY]] == [f"t_0000000{x}" for x in "abcd"]


@pytest.mark.asyncio
async def test_a_newer_wake_for_a_card_in_the_queued_digest_replaces_its_line_and_its_row():
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    runner._BUSY_QUEUE_MAX_SYSTEM = 1
    try:
        for card, text in (("t_0000000a", "a"), ("t_0000000b", "old"), ("t_0000000b", "new")):
            wake = _plain(card, text, **{fresh.META_KEY: [fresh.card_entry(None, card, ["blocked"], 1, text)]})
            wake.source = source
            runner._queue_or_replace_pending_event(key, wake)
        digest = _queued(runner, adapter, key)[-1]
        assert digest.text.endswith("- t_0000000b (kanban, kanban): new")
        assert [c["wake_id"] for c in digest.metadata[fresh.META_KEY]] == [wake.metadata[fresh.META_KEY][0]["wake_id"]]
    finally:
        release.set()
        await adapter.disconnect()
