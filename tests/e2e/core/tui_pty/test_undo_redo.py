"""Fork: half-turn ``/undo [N]`` and ``/redo`` in the real Ink TUI, whose rows the shared gateway owns.

One ``hermes --tui`` against a loopback model: three turns, ``/undo 3`` (an odd count, so the cut falls
between a prompt and its answer), ``/redo``, and the stored rows equal the start, on disk and on screen.
"""

from __future__ import annotations

import sys

import pytest

from tests.e2e.core.tui_pty._helpers import TmuxTui, require_tui
from tests.fakes.fake_llm_provider import FakeLLMServer, Text

pytestmark = [
    pytest.mark.skipif(not sys.platform.startswith("linux"), reason="tmux + /proc session scan"),
    pytest.mark.live_system_guard_bypass,
]


@pytest.mark.slow_test(240, reason="a cold gateway start, three turns and settled screens")
def test_half_turn_undo_then_redo_restores_the_stored_rows(tmp_path) -> None:
    require_tui()

    def rows() -> list[tuple]:
        return tui.db_rows("SELECT id, role, content, active, compacted FROM messages ORDER BY id")

    def live() -> list[str]:
        return [content for _sid, _role, content in tui.messages()]

    def run(command: str, needle: str) -> None:
        tui.submit(command)
        tui.wait_for(needle)
        tui.wait_quiet(1.0)

    with FakeLLMServer([Text(f"ans{n}") for n in (1, 2, 3)], aux=lambda _r: Text("aux")) as llm:
        # A hermetic home, but the checkout may be a worker's workspace, which the gateway start guard refuses.
        tui = TmuxTui(tmp_path / "t", llm.base_url, env_extra={"HERMES_ALLOW_SHADOW_CWD": "1"})
        try:
            tui.wait_ready()
            for n in (1, 2, 3):
                tui.submit(f"question{n}")
                tui.wait_replies(n)
                tui.wait_quiet(1.0)
            start = rows()
            assert live() == ["question1", "ans1", "question2", "ans2", "question3", "ans3"]

            run("/undo 3", "undid 3 messages")
            assert live() == ["question1", "ans1", "question2"]
            assert "ans2" not in tui.text() and "question2" in tui.text(), tui.dump()

            run("/redo", "redid 1 undo operation(s) (3 messages restored)")
            assert rows() == start
            assert "ans3" in tui.text(), tui.dump()

            run("/undo", "undid 1 message")
            assert live() == ["question1", "ans1", "question2", "ans2", "question3"]
        finally:
            tui.close()
