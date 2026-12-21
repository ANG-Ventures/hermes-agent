"""t_93adb918: every parse_verdict check names itself, and a failed verdict shows what the child said.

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


def test_child_said_counts_chars_and_cuts_the_first_line_to_80():
    msg = "Your request was not processed. Send it again with the full context so we can help."
    assert len(msg) == 83
    assert ah.child_said(ENTRY, msg) == (
        "child said 83 chars: Your request was not processed. Send it again with the full context so we can he...")
    assert ah.child_said(ENTRY, "short\nsecond line") == "child said 17 chars: short"
    assert ah.child_said(ENTRY, None) == "child said 0 chars"
    assert ah.child_said(ENTRY, "   \n  ") == "child said 6 chars"


def test_child_said_strips_control_characters_and_the_nonce():
    said = ah.child_said(ENTRY, f"a\x1b[31mb\u202ec\x00d <<<BOOMERANG-VERDICT nonce={NONCE}>>>\nrest")
    assert said.startswith("child said ") and NONCE not in said
    assert "\x1b" not in said and "\u202e" not in said and "\x00" not in said
    assert said.endswith(": abcd <<<BOOMERANG-VERDICT nonce=<nonce>>>>")


def test_child_said_redacts_credentials_before_the_cut():
    """Prism 17dda1ef865c: the excerpt reaches the notification chat, so a credential on the child's first line
    is redacted (forced, like the kanban notifier's review reasons) before the 80-char cut."""
    token = "ghp_" + "A1b2C3d4E5" * 3 + "F6g7H8"
    said = ah.child_said(ENTRY, f"GitHub token: {token}")
    assert token not in said and token[:20] not in said
    said = ah.child_said(ENTRY, "see https://alice:hunter2secret@example.com/x")
    assert "hunter2secret" not in said


def test_child_said_masks_cookie_header_values():
    """Prism 17dda1ef865c (round 2): an opaque session id in a plain ``Cookie:`` / ``Set-Cookie:`` header is not
    caught by redact_sensitive_text, so the excerpt masks the header value itself."""
    said = ah.child_said(ENTRY, "Cookie: sessionid=R7q2Q9k5m4V8s6W1")
    assert "R7q2Q9k5m4V8s6W1" not in said and said == "child said 34 chars: Cookie: ***"
    said = ah.child_said(ENTRY, "got set-cookie: sid=abcDEF123; Path=/ back")
    assert "abcDEF123" not in said and said.endswith("set-cookie: ***")


def test_child_said_masks_ansi_wrapped_and_json_cookie_headers():
    """Prism 17dda1ef865c (round 3): an ANSI colour sequence glued to ``Cookie`` and a JSON ``"Set-Cookie":``
    field (closing quote before the colon) both kept the session id in the excerpt."""
    said = ah.child_said(ENTRY, "\x1b[36mCookie: sessionid=R7q2Q9k5m4V8s6W1\x1b[0m")
    assert "R7q2Q9k5m4V8s6W1" not in said and said.endswith(": Cookie: ***")
    said = ah.child_said(ENTRY, '{"Set-Cookie":"sid=abcDEF123; Path=/"}')
    assert "abcDEF123" not in said and said.endswith('{"Set-Cookie":***')


def test_failure_reason_card_form_carries_no_child_text():
    """Prism 01a908bbf9b7: the card-comment form keeps the char count and drops the excerpt, since unanchored
    board readers (archive guard ``CLOSED: REJECTED``) act on quoted phrases in any comment."""
    result = ah.execute_verdict(dict(ENTRY), "The log quotes CLOSED: REJECTED", state=_NoState())
    assert ah.failure_reason(result, excerpt=False) == "no verdict block (child said 31 chars)"
    assert "CLOSED: REJECTED" in ah.failure_reason(result)


def test_execute_verdict_failure_carries_reason_and_child_said():
    msg = "Your request was not processed. Send it again with the full context so we can help."
    result = ah.execute_verdict(dict(ENTRY), msg, state=_NoState())
    assert result["ok"] is False and result["reason"] == "no verdict block"
    assert result["child_chars"] == 83
    assert ah.failure_reason(result) == (
        "no verdict block (child said 83 chars: "
        "Your request was not processed. Send it again with the full context so we can he...)")
    assert ah.failure_reason({"reason": "dispatch failed: x"}) == "dispatch failed: x"


class _NoState:
    def get_claim(self, key):
        return None
