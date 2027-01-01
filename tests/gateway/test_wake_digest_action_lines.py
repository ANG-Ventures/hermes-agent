"""t_2600c6bf: a mechanical wake folded into a digest keeps its PR and the first sentence of its reason.

Replays 2026-12-28 23:38 PT: the operator-read hold on hermes-home#21825 reached its session as one line of an 18-card
``[wake digest]``. The line was cut inside the card title.
"""
from __future__ import annotations

import asyncio

import pytest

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


def test_one_long_reason_does_not_push_the_next_one_past_the_cut(env):  # health: allow F811 -- a pytest fixture
    tid, wake = _wake(env, {**HOLD, "text": "word " * 250}, {**HOLD, "text": "Second reason."})
    line = _line(_fold(wake, _plain("t_0000000b", "[kanban] b")), tid)
    assert line.endswith("…; then Second reason.") and len(line) < 640


@pytest.mark.asyncio
async def test_a_hold_for_a_card_already_in_the_queued_digest_shows_its_pr_too(env):  # health: allow F811 -- a pytest fixture
    tid, hold = await asyncio.to_thread(_wake, env, HOLD)   # the tick runs its own event loop
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    runner._BUSY_QUEUE_MAX_SYSTEM = 1
    try:
        for wake in (_plain("t_0000000a", "a"), _plain(tid, "old"), _plain(tid, hold.text, **{
                k: v for k, v in hold.metadata.items() if not k.startswith("gateway_session")})):
            wake.source = source
            runner._queue_or_replace_pending_event(key, wake)
        line = _line(_queued(runner, adapter, key)[-1], tid)   # the built line leads, the wake's own words follow it
        assert line.startswith(f"- {tid} (kanban, handback): {PR}: {WHY} · ") and line.endswith("more on the card")
    finally:
        release.set()
        await adapter.disconnect()
