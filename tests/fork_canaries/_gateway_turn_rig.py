"""Real ``GatewayRunner`` + real ``SessionStore``/``state.db`` + real ``BasePlatformAdapter`` in a temp home.

Only the model call (``_run_agent``) and the platform wire (``_Adapter.send``) are stand-ins, so a canary built
on this sees exactly what a person in the chat sees: the messages sent and the turns that ran.
"""

import asyncio

from gateway import run as gateway_run
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, MessageEvent, MessageType, SendResult
from gateway.session import SessionSource

CHAT = "4242"


class _Adapter(BasePlatformAdapter):
    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token="***", typing_indicator=False), Platform.TELEGRAM)
        self.sent = []

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        self.sent.append((str(chat_id), str(content)))
        return SendResult(success=True, message_id=f"out-{len(self.sent)}")

    async def send_typing(self, chat_id, metadata=None) -> None:
        return None

    async def stop_typing(self, chat_id) -> None:
        return None

    async def get_chat_info(self, chat_id: str):
        return {"id": chat_id}


class GatewayBoot:
    """One gateway process lifetime over ``home``; build a second one on the same home for "after a restart"."""

    def __init__(self, monkeypatch, home, agent_result=None):
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "u1")
        monkeypatch.setenv("TELEGRAM_HOME_CHANNEL", CHAT)  # else a one-time "no home channel" notice is sent
        monkeypatch.setattr(gateway_run, "_hermes_home", home)
        # A class attribute built from the launch home at import: a custom HERMES_HOME would be read here.
        monkeypatch.setattr(gateway_run.GatewayRunner, "_VOICE_MODE_PATH", home / "gateway_voice_mode.json", raising=False)
        monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "fake"})
        monkeypatch.setattr("agent.model_metadata.get_model_context_length", lambda *a, **k: 1_000_000)
        self.adapter = _Adapter()
        self.runner = gateway_run.GatewayRunner(GatewayConfig(
            platforms={Platform.TELEGRAM: self.adapter.config}, sessions_dir=home / "sessions"))
        self.runner._running = True
        self.runner.adapters = {Platform.TELEGRAM: self.adapter}
        self.turns = []

        async def model_call(message, **kwargs):
            self.turns.append(message)
            reply = f"answer to {message}"
            # agent_persisted=False: this runtime flushes no transcript rows itself, so the gateway writes them.
            return {"final_response": reply, "agent_persisted": False, "api_calls": 1, "history_offset": 0, "last_prompt_tokens": 0,
                    "messages": [{"role": "user", "content": message}, {"role": "assistant", "content": reply}],
                    **(agent_result or {})}

        self.runner._run_agent = model_call
        self.adapter.set_message_handler(self.runner._handle_message)

    @property
    def replies(self):
        return [text for _chat, text in self.adapter.sent]

    async def deliver(self, text, *, message_id, update_id=None, timeout=8):
        """One inbound message through the adapter, until its session task is done."""
        await self.adapter.handle_message(MessageEvent(
            text=text, message_type=MessageType.TEXT, message_id=message_id, platform_update_id=update_id,
            source=SessionSource(platform=Platform.TELEGRAM, chat_id=CHAT, chat_type="dm", user_id="u1")))
        while pending := [t for t in self.adapter._session_tasks.values() if not t.done()]:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout)
