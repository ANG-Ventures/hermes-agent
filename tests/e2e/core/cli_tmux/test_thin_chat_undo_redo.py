"""Fork: half-turn ``/undo N`` and ``/redo`` in the thin gateway chat client (``hermes chat --safe-mode``).

The same contract as ``test_classic_cli_undo_redo.py``, through the client that holds no stored rows: three
turns, ``/undo 3`` (the cut falls between a prompt and its answer), ``/redo``, the stored rows equal the start.
``/undo`` asks main's confirmation before it removes anything.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import pytest

from tests.e2e.core.cli_tmux._classic import ClassicHome, Pane, last_user, require_tmux
from tests.e2e.core.cli_tmux.test_classic_cli_undo_redo import _live, _rows
from tests.fakes.fake_llm_provider import MODEL_ID, FakeLLMServer, Text

# Process discovery and cleanup read /proc.
pytestmark = pytest.mark.platforms("linux")


THREE_TURNS = ["Q1", "ans-Q1", "Q2", "ans-Q2", "Q3", "ans-Q3"]


@contextmanager
def _three_turns(tmp_path: Path):
    """``(home, run)`` of a thin client after three turns; ``run(text, needle)`` sends a line and awaits its output."""
    require_tmux()
    # A hermetic home, but the checkout may be a worker's workspace, which the gateway start guard refuses.
    ch = ClassicHome(tmp_path / "run", {"HERMES_ALLOW_SHADOW_CWD": "1"})
    pane = Pane(ch)

    def run(text: str, needle: str) -> None:
        pane.keys("C-u")  # /undo leaves the surviving prompt in the composer
        pane.submit(text)
        assert pane.wait([needle]), f"{text}: no {needle!r}; screen:\n{pane.screen()}\n{ch.diagnostics()}"
        pane.settle()

    with FakeLLMServer(lambda r: Text("ans-" + last_user(r["body"])), aux=lambda _r: Text("aux")) as llm:
        ch.write(llm.base_url)
        try:
            pane.launch("chat", "--safe-mode", "--provider", "custom", "--model", MODEL_ID,
                        "--base-url", llm.base_url, "--api-key", "sk-fake-e2e")
            assert pane.ready(), f"{pane.screen()}\n{ch.diagnostics()}"
            for ask in ("Q1", "Q2", "Q3"):
                run(ask, f"ans-{ask}")
            assert _live(ch) == THREE_TURNS
            yield ch, run
        finally:
            pane.kill()
            ch.reap()


@pytest.mark.slow_test(240, reason="a cold gateway start, three turns and settled screens")
def test_half_turn_undo_then_redo_restores_the_stored_rows(tmp_path: Path) -> None:
    with _three_turns(tmp_path) as (ch, run):
        start = _rows(ch)
        run("/undo 3 --yes", "Undid 3 half-turn(s) (3 message(s))")  # the inline skip token: no question
        assert _live(ch) == ["Q1", "ans-Q1", "Q2"]
        run("/redo", "Redid 1 undo operation(s) (3 message(s) restored)")
        assert _rows(ch) == start


@pytest.mark.slow_test(240, reason="a cold gateway start, three turns and settled screens")
def test_undo_asks_first_and_removes_rows_only_on_yes(tmp_path: Path) -> None:
    with _three_turns(tmp_path) as (ch, run):
        start = _rows(ch)
        run("/undo", "/undo \u2014 destroys conversation state")
        assert _rows(ch) == start, "/undo removed rows before it was confirmed"
        run("no", "/undo cancelled. Conversation unchanged.")
        assert _rows(ch) == start
        run("/undo", "/undo \u2014 destroys conversation state")
        run("yes", "Undid 1 turn (2 message(s))")
        assert _live(ch) == THREE_TURNS[:4]
