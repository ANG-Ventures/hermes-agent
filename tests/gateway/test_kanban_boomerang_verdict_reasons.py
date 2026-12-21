"""t_93adb918: every parse_verdict check names itself, and a failed verdict shows how long the child's message was.

Before: seven checks all raised ``unparseable verdict`` and the owner's chat line carried only that, so finding
out that the child had sent 83 characters of an unrelated sentence took a read of the session store."""
from __future__ import annotations

import json

import pytest

from gateway import kanban_boomerang_wake as ah

NONCE = "ab12cd34ef56"
ENTRY = {"verdict_nonce": NONCE, "task_id": "t_00000001", "key": "k", "row": "completed"}


def _block(body, nonce=NONCE) -> str:
    raw = body if isinstance(body, str) else json.dumps(body)
    return f"<<<BOOMERANG-VERDICT nonce={nonce}>>>\n{raw}\n<<<END-VERDICT>>>"


_OK = {"action": "complete", "evidence": ["pytest: 1 passed"], "summary": "ok"}

CASES = [
    ("Outcome: done, no verdict.", "no verdict block"),
    (_block(_OK) + "\n" + _block(_OK), "2 verdict blocks"),
    ("<<<BOOMERANG-VERDICT nonce=" + NONCE + ">>>\n{}", "malformed verdict block"),
    (_block(_OK) + "\n<<<more>>>", "text after the verdict block"),
    (_block(_OK) + "\n```", "text after the verdict block"),
    (_block(_OK, nonce="ffff0000"), "nonce mismatch"),
    (_block("not json at all"), "verdict body is not JSON"),
    (_block([1, 2]), "verdict body is not a JSON object"),
    (_block({"action": "land_inherited"}), "unknown action"),
    (_block({"action": []}), "unknown action"),
    (_block({"action": "request_changes", "findings": 5}), "findings is not a list"),
    (_block({"action": "request_changes", "findings": ["  "]}), "send-back without findings"),
    (_block({"action": "comment_why_waits", "why_waits": {"pr_state": "open"}}), "why_waits incomplete"),
]


@pytest.mark.parametrize("final, reason", CASES)
def test_each_check_raises_its_own_fixed_reason(final, reason):
    with pytest.raises(ah.VerdictError) as exc:
        ah.parse_verdict(ENTRY, final)
    assert str(exc.value) == reason


def test_reasons_are_parser_strings_never_child_text_or_nonce():
    """The child controls the message, so none of it (nor the nonce) may reach the reason."""
    for final, _ in CASES:
        with pytest.raises(ah.VerdictError) as exc:
            ah.parse_verdict(ENTRY, final)
        assert NONCE not in str(exc.value) and "ffff0000" not in str(exc.value)
        assert str(exc.value) in ah.VERDICT_REASONS or str(exc.value).endswith(" verdict blocks")


def test_valid_verdict_still_parses():
    assert ah.parse_verdict(ENTRY, "Outcome: ok\n" + _block(_OK))["action"] == "complete"


SECRETS = [
    "Your request was not processed. Send it again with the full context so we can help.",
    "The log quotes CLOSED: REJECTED",
    "Cookie: sessionid=R7q2Q9k5m4V8s6W1",
    "\x1b[36mCookie: sessionid=R7q2Q9k5m4V8s6W1\x1b[0m",
    '{"Set-Cookie":"sid=abcDEF123; Path=/"}',
    f"<<<BOOMERANG-VERDICT nonce={NONCE}>>>",
]


@pytest.mark.parametrize("msg", SECRETS)
def test_failure_reason_carries_the_length_and_no_child_text(msg):
    """Operator ruling (Prism 17dda1ef865c / 01a908bbf9b7): the failure reason, which is the chat line and the card
    comment, carries the fixed check reason and the child's message LENGTH only. No child text, no nonce."""
    result = ah.execute_verdict(dict(ENTRY), msg, state=_NoState())
    assert result["ok"] is False and result["child_chars"] == len(msg)
    assert "child_said" not in result
    reason = ah.failure_reason(result)
    assert reason == f"{result['reason']} (child said {len(msg)} chars)"
    for word in ("processed", "REJECTED", "R7q2Q9k5m4V8s6W1", "abcDEF123", NONCE, "Cookie"):
        assert word not in reason


def test_execute_verdict_failure_names_the_check_and_the_length():
    msg = "Your request was not processed. Send it again with the full context so we can help."
    result = ah.execute_verdict(dict(ENTRY), msg, state=_NoState())
    assert result["reason"] == "no verdict block" and result["child_chars"] == 83
    assert ah.failure_reason(result) == "no verdict block (child said 83 chars)"
    assert ah.failure_reason({"reason": "dispatch failed: x"}) == "dispatch failed: x"
    assert ah.failure_reason(ah.execute_verdict(dict(ENTRY), None, state=_NoState())) == (
        "no verdict block (child said 0 chars)")


class _NoState:
    def get_claim(self, key):
        return None
