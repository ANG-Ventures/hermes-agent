"""The provisional tool line: posted when a tool call starts, before its arguments exist (t_587d1453).

``display.tool_progress_early`` (default off). The line is one slot at the bottom of the tool-progress bubble, held like
the "still inside" line: the call's real line takes its place by editing the same message, so a call never shows twice. A
notice that no longer holds (the model attempt was retried or failed, the turn ended) removes the line, and the message
with it when nothing else is in there. That needs edit and delete, so a platform without both keeps today's lines.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Optional

from gateway.config import Platform
from gateway.display_config import display_scope
from gateway.platforms.base import BasePlatformAdapter

_EARLY = "__early__"


def is_early_item(raw: Any) -> bool:
    return isinstance(raw, tuple) and len(raw) == 2 and raw[0] == _EARLY


def _setting(ctx: Any) -> bool:
    platform_key = "cli" if ctx.source.platform == Platform.LOCAL else ctx.source.platform.value
    return ctx.resolve_display_setting(
        ctx.user_config, platform_key, "tool_progress_early", False, **display_scope(ctx.source)) is True


def callback_for(runner: Any) -> Optional[Callable[[Optional[str]], None]]:
    """``agent.early_tool_callback`` for this turn, or None when the setting is off or the bubble cannot take one back."""
    ctx = runner._ctx
    if not (ctx.progress_queue and ctx.tool_progress_enabled) or ctx._native_slack_task_cards or ctx.mute_notification_reply:
        return None
    if ctx.progress_grouping == "separate" or not _setting(ctx):
        return None
    adapter = type(runner._runner._delivery_adapter_for(ctx.source))
    if any(getattr(adapter, name, None) in (None, getattr(BasePlatformAdapter, name))
           for name in ("edit_message", "delete_message")):
        return None
    return lambda name: _on_tool_start(runner, name)


def _on_tool_start(runner: Any, name: Optional[str]) -> None:
    """Agent thread. ``None`` withdraws. A call whose real line would not be posted gets no early one either."""
    ctx = runner._ctx
    if name is None:
        ctx.progress_queue.put((_EARLY, None))
        return
    if (not ctx._run_still_current() or name == "clarify" or runner._agent_interrupted()
            or runner._skip_discord_voice_consult_text_progress()
            or (ctx.progress_mode == "new" and name == ctx.last_tool[0])
            or getattr(runner._stream_consumer(), "accepts_tool_progress", False) is True):
        return
    from agent.display import get_tool_emoji
    from agent.i18n import t
    ctx.progress_queue.put((_EARLY, t("gateway.progress.tool_pending", emoji=get_tool_emoji(name, default="⚙️"), tool=name)))


def drop(st: Any) -> bool:
    """Take the line out of the buffer; True when it was there."""
    line, st.early_line = st.early_line, None
    if line is not None and st.progress_lines and st.progress_lines[-1] == line:
        st.progress_lines.pop()
        return True
    return False


async def withdraw(runner: Any, st: Any) -> None:
    """The announced call is not coming: take its line off the screen."""
    if not drop(st):
        return
    if len(st.progress_lines) > len(runner._fresh_progress_lines(st)):
        st.flood_pending = st.flood_pending or time.monotonic() < st.flood_until   # the flush skips an open window
        await runner._flush_progress_edit(st)
        return
    st.flood_pending = False   # nothing but the header is left to send
    if st.progress_msg_id is not None and await st.adapter.delete_message(runner._ctx.source.chat_id, st.progress_msg_id):
        st.progress_msg_id = None
