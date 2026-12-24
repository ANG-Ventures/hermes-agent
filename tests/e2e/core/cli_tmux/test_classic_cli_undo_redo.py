"""Fork: half-turn ``/undo N`` and ``/redo`` in the real classic CLI, whose rows the shared gateway owns.

One ``hermes`` in tmux against a loopback model (zero spend): three turns, ``/undo 3`` (an odd count, so the
cut falls between a prompt and its answer), ``/redo``, and the stored rows equal the start. The next turn
then proves the gateway's agent runs on the restored transcript.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from tests.e2e.core.cli_tmux._classic import ClassicHome, Pane, last_user, require_tmux, text_of
from tests.fakes.fake_llm_provider import FakeLLMServer, Text

# Process discovery and cleanup read /proc.
pytestmark = pytest.mark.platforms("linux")


def _rows(ch: ClassicHome) -> list[tuple]:
    db = sqlite3.connect(f"file:{ch.hermes_home / 'state.db'}?mode=ro", uri=True)
    try:
        return db.execute("SELECT id, role, content, active, compacted FROM messages ORDER BY id").fetchall()
    finally:
        db.close()


def _live(ch: ClassicHome) -> list[str]:
    return [content for _id, _role, content, active, _compacted in _rows(ch) if active]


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
        config = ch.hermes_home / "config.yaml"
        config.write_text(config.read_text(encoding="utf-8").replace(
            "approvals:\n", "approvals:\n  destructive_slash_confirm: false\n"), encoding="utf-8")
        try:
            pane.launch()
            assert pane.ready(), f"{pane.screen()}\n{ch.diagnostics()}"
            for ask in ("Q1", "Q2", "Q3"):
                run(ask, f"ans-{ask}")
            start = _rows(ch)
            assert _live(ch) == ["Q1", "ans-Q1", "Q2", "ans-Q2", "Q3", "ans-Q3"]

            run("/undo 3", "Undid 3 half-turn(s) (3 message(s))")
            assert _live(ch) == ["Q1", "ans-Q1", "Q2"]
            run("/redo", "Redid 1 undo operation(s) (3 message(s) restored)")
            assert _rows(ch) == start

            run("Q4", "ans-Q4")
            sent = [text_of(m["content"]) for m in llm.main_requests()[-1]["messages"] if m["role"] != "system"]
            assert [text for text in sent if text in {"Q2", "ans-Q2", "Q3", "ans-Q3"}] == ["Q2", "ans-Q2", "Q3", "ans-Q3"]
        finally:
            pane.kill()
            ch.reap()
