"""The configuration guide's loop-cap paragraph matches the guard: only another over-cap call ends the
turn; delegate_task control calls (list/steer/stop) spawn nothing and stay available (Prism f72b25a6c9e9)."""
from pathlib import Path

from agent.tool_guardrails import _subagent_spawn_count

_DOC = Path(__file__).resolve().parents[2] / "apps/docs/content/en/user-guide/configuration.mdx"


def test_doc_distinguishes_repeat_spawn_from_control_call():
    text = _DOC.read_text(encoding="utf-8")
    assert "calls the capped tool again" not in text
    assert "If the agent makes another over-cap call after it has seen that refusal" in text
    assert "control calls (`list`, `steer`, `stop`) spawn nothing, so they are not capped" in text
    for action in ("list", "steer", "stop"):
        assert _subagent_spawn_count({"action": action}) == 0
