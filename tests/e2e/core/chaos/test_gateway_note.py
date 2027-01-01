"""A script's ``note`` reaches the model on a later turn, starts none, and never changes history already sent.

Real ``python -m gateway.run``, its real control socket, the chaos fake platform and the scripted fake provider. Every
claim is read from the provider's request bodies and ``state.db``. Run directly
(``python -m tests.e2e.core.chaos.test_gateway_note <dir>``) for the requests and the prefix comparison as text.
"""

from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from gateway.control_socket import query_gateway_control
from tests.e2e.core.chaos._gateway_fake_platform import PLATFORM_NAME
from tests.e2e.core.chaos._gateway_harness import GatewayProc
from tests.e2e.core.chaos._helpers import new_tag
from tests.fakes.fake_llm_provider import FakeLLMServer, Text

CONFIG = "display:\n  busy_input_mode: queue\ngateway:\n  control_note: true\n"
SLOW = ("4", "7")


def _asked(record: dict[str, Any]) -> str:
    users = [str(m["content"]) for m in record.get("body", record)["messages"] if m["role"] == "user"]
    return users[-1].rsplit("question ", 1)[-1].split()[0]


def responder(record: dict[str, Any]):
    n = _asked(record)
    return Text(f"reply {n}", chunk_chars=1, delay_per_chunk=0.5 if n in SLOW else 0.0)


class Chat:
    def __init__(self, root: Path, srv: FakeLLMServer):
        self.gw = GatewayProc(root, srv.base_url, new_tag(), extra_config=CONFIG,
                              cfg={"stale_timeout": 60, "request_timeout": 60})
        self.srv = srv
        self.gw.start()

    def note(self, text: str) -> dict | None:
        return query_gateway_control(self.gw.hermes_home, "note", timeout=25, params={
            "platform": PLATFORM_NAME, "chat_id": "chaos-chat", "chat_type": "dm", "user_id": "chaos-user", "text": text})

    def begin(self, n: int) -> None:
        """Ask, and return once the model has the request: the turn is running."""
        before = len(self.srv.main_requests())
        self.gw.send_user(f"question {n}")
        self.srv.wait_for_requests(before + 1, timeout=60)

    def answered(self, n: int, since: int = 0) -> None:
        assert self.gw.wait_for(lambda e: e.ev == "send" and f"reply {n}" in e.data["text"], 90, f"reply {n}",
                                since=since), self.gw.log_tail()

    def ask(self, n: int) -> None:
        self.begin(n)
        self.answered(n)

    def rows(self) -> list[tuple[str, str]]:
        with sqlite3.connect(f"file:{self.gw.state_db}?mode=ro", uri=True) as conn:
            return [(r, c or "") for r, c in conn.execute("SELECT role, content FROM messages ORDER BY id")]

    def landed(self, text: str) -> list[tuple[str, str]]:
        deadline = time.monotonic() + 30
        while ("user", text) not in self.rows():
            assert time.monotonic() < deadline, f"{text!r} is not in the record: {self.rows()}\n{self.gw.log_tail()}"
            time.sleep(0.1)
        return self.rows()


def _bodies(srv: FakeLLMServer) -> list[dict]:
    return [r.get("body", r) for r in srv.main_requests()]


def _prefix_kept(bodies: list[dict]) -> list[bool]:
    return [b["messages"][:len(a["messages"])] == a["messages"] and a.get("tools") == b.get("tools")
            for a, b in zip(bodies, bodies[1:])]


def run(root: Path) -> dict[str, Any]:
    with FakeLLMServer(responder) as srv:
        chat = Chat(root, srv)
        try:
            chat.ask(1)
            chat.ask(2)
            answers = [chat.note("[job ok] IDLE")]
            chat.landed("[job ok] IDLE")
            turns_after_note = len(_bodies(srv))
            chat.ask(3)

            chat.begin(4)                       # slow: the note and the next message both arrive during it
            answers.append(chat.note("[job ok] MID"))
            during = chat.rows()
            chat.gw.send_user("question 5")     # queued behind the running turn
            chat.answered(5)
            after = chat.landed("[job ok] MID")
            chat.ask(6)
            log = (chat.gw.hermes_home / "logs" / "agent.log").read_text(errors="replace")
        finally:
            chat.gw.stop()
        return {"answers": answers, "turns_after_note": turns_after_note, "during": during, "after": after,
                "bodies": _bodies(srv), "log": log}


@pytest.mark.slow_test(240, reason="boots a real gateway and streams a slow reply")
def test_a_note_is_read_later_and_keeps_the_sent_prefix(tmp_path):
    seen = run(tmp_path)
    bodies = seen["bodies"]
    assert seen["answers"] == [{"written": True}] * 2
    assert seen["turns_after_note"] == 2 and len(bodies) == 6           # a note starts no turn
    assert "[job ok] IDLE" in str(bodies[2]["messages"][-1]["content"])
    assert "[job ok] MID" not in str(seen["during"])                    # it waited for the running turn
    texts = [text for _role, text in seen["after"]]
    assert texts.index("[job ok] MID") > texts.index("reply 5") > texts.index("reply 4")
    assert "[job ok] MID" not in str(bodies[4]) and "[job ok] MID" in str(bodies[5]["messages"][-1]["content"])
    assert _prefix_kept(bodies) == [True] * 5
    assert texts.count("[job ok] IDLE") == texts.count("[job ok] MID") == 1


@pytest.mark.slow_test(300, reason="boots a real gateway twice")
def test_a_note_saved_before_a_crash_is_written_once_after_it(tmp_path):
    with FakeLLMServer(responder) as srv:
        first = Chat(tmp_path, srv)
        try:
            first.ask(1)
            first.begin(7)
            assert first.note("[job ok] SAVED") == {"written": True}
            assert "[job ok] SAVED" not in str(first.rows())
            first.gw.proc.kill()
            first.gw.proc.wait(timeout=30)
        finally:
            first.gw.stop()
        second = Chat(tmp_path, srv)
        try:
            second.landed("[job ok] SAVED")
            second.ask(8)
            assert [text for _role, text in second.rows()].count("[job ok] SAVED") == 1
        finally:
            second.gw.stop()


if __name__ == "__main__":
    out = run(Path(sys.argv[1]))
    for i, body in enumerate(out["bodies"], 1):
        print(f"request {i}:", [(m["role"], str(m["content"])[:40]) for m in body["messages"]])
    print("prefix kept, request n -> n+1:", _prefix_kept(out["bodies"]))
    print("record while turn 4 ran:", [t[:20] for _r, t in out["during"]][-2:])
    print("record after:", [t[:20] for _r, t in out["after"]])
    print("answers:", out["answers"])
    print("\n".join(line[:200] for line in out["log"].splitlines()
                    if any(w in line.lower() for w in ("control note", "cross-process", "invalidat", "rebuild"))))
