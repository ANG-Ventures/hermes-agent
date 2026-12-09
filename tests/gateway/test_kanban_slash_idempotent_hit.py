"""/kanban create that hits an idempotency key subscribes nobody (t_043d310e, Prism 9c5b923d6e77).

The CLI still prints ``Created <id>`` for a reused card (parsers of idempotent retries read it), so
the slash handler must read the CLI's idempotent-hit line and skip the chat's auto-subscription.
"""
import asyncio
from types import SimpleNamespace

from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from hermes_cli import kanban as kc


def _run(monkeypatch, output: str) -> list:
    runner = GatewayRunner.__new__(GatewayRunner)

    async def entry_for(_key):
        return SimpleNamespace(session_id="20261209_000000_caller")

    runner.session_store = object()
    runner._async_session_store = SimpleNamespace(_store=runner.session_store, entry_for=entry_for)
    runner._session_key_for_source = lambda source: "k"
    subs = []

    async def fake_sub(event, task_id, board):
        subs.append(task_id)
        return True

    runner._kanban_auto_subscribe = fake_sub
    monkeypatch.setattr(kc, "run_slash", lambda text, **kw: output)
    source = SessionSource(platform=Platform.DISCORD, chat_id="c", chat_type="group", profile="default")
    asyncio.run(runner._handle_kanban_command(
        MessageEvent(text="/kanban create card --assignee w --idempotency-key k", source=source)))
    return subs


def test_new_card_subscribes_the_chat(monkeypatch):
    assert _run(monkeypatch, "Created t_0000aaaa  (ready, assignee=w)\n") == ["t_0000aaaa"]


def test_idempotent_hit_subscribes_nobody(monkeypatch):
    out = (f"Created t_0000aaaa  (ready, assignee=w)\n"
           f"{kc.IDEMPOTENT_HIT_PREFIX} t_0000aaaa: the idempotency key matched; nothing new was created\n")
    assert _run(monkeypatch, out) == []
