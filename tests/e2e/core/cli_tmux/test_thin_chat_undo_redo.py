"""Fork: half-turn ``/undo N`` and ``/redo`` in the thin gateway chat client (``hermes chat --safe-mode``).

The same contract as ``test_classic_cli_undo_redo.py``, through the client that holds no stored rows: three
turns, ``/undo 3`` (the cut falls between a prompt and its answer), ``/redo``, the stored rows equal the start.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.e2e.core.cli_tmux._classic import ClassicHome, Pane, last_user, require_tmux
from tests.e2e.core.cli_tmux.test_classic_cli_undo_redo import _live, _rows
from tests.fakes.fake_llm_provider import MODEL_ID, FakeLLMServer, Text

# Process discovery and cleanup read /proc.
pytestmark = pytest.mark.platforms("linux")


@pytest.mark.slow_test(240, reason="a cold gateway start, three turns and settled screens")
def test_half_turn_undo_then_redo_restores_the_stored_rows(tmp_path: Path) -> None:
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
            start = _rows(ch)
            assert _live(ch) == ["Q1", "ans-Q1", "Q2", "ans-Q2", "Q3", "ans-Q3"]

            run("/undo 3", "Undid 3 half-turn(s) (3 message(s))")
            assert _live(ch) == ["Q1", "ans-Q1", "Q2"]
            run("/redo", "Redid 1 undo operation(s) (3 message(s) restored)")
            assert _rows(ch) == start
        finally:
            pane.kill()
            ch.reap()
