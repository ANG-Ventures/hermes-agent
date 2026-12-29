"""Tests for Discord clarify button rendering and resolution.

Mirrors test_telegram_clarify_buttons.py for the Discord ``send_clarify``
override and the ``ClarifyChoiceView`` callbacks. Discord uses ``discord.ui.View``
button callbacks (closures) rather than a string-prefixed callback_query
dispatcher like Telegram — the auth + resolution path is the same:

  · numeric choice → resolve_gateway_clarify(clarify_id, choice_text)
  · "Other" button → mark_awaiting_text(clarify_id) so the text-intercept
    captures the next user message in this session
  · already-resolved or unauthorized → ephemeral "this prompt..." reply
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

# Repo root importable
_repo = str(Path(__file__).resolve().parents[2])
if _repo not in sys.path:
    sys.path.insert(0, _repo)

# Triggers the shared discord mock from tests/gateway/conftest.py before
# importing the production module.
import plugins.platforms.discord.adapter as _discord_adapter
from plugins.platforms.discord.adapter import (
    ClarifyChoiceView,
    DiscordAdapter,
)
from gateway.config import PlatformConfig
from gateway.platforms.base import utf16_len


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_adapter(*, allowed_users=None, allowed_roles=None):
    config = PlatformConfig(enabled=True, token="test-token", extra={})
    adapter = DiscordAdapter(config)
    adapter._client = MagicMock()
    adapter._allowed_user_ids = set(allowed_users or [])
    adapter._allowed_role_ids = set(allowed_roles or [])
    return adapter


def _clear_clarify_state():
    from approval import clarify_gateway as cm
    with cm._lock:
        cm._entries.clear()
        cm._session_index.clear()


def _make_interaction(*, user_id="42", display_name="Tester", roles=None,
                      include_message=True):
    """Build a mock discord.Interaction with response.edit_message /
    send_message / defer all coroutine-callable."""
    user = SimpleNamespace(
        id=user_id,
        display_name=display_name,
        roles=[SimpleNamespace(id=r) for r in (roles or [])],
    )
    response = SimpleNamespace(
        edit_message=AsyncMock(),
        send_message=AsyncMock(),
        defer=AsyncMock(),
    )
    if include_message:
        embed = MagicMock()
        embed.color = None
        embed.set_footer = MagicMock()
        message = SimpleNamespace(id=123456, embeds=[embed])
    else:
        message = None
    return SimpleNamespace(user=user, response=response, message=message, id=777, channel_id=9001,
                           created_at=datetime(2026, 12, 29, tzinfo=timezone.utc))


# ===========================================================================
# ClarifyChoiceView construction
# ===========================================================================

class TestClarifyChoiceViewConstruction:
    """The view should build numeric buttons plus an Other button."""


    def test_truncates_long_choice_label(self):
        long_choice = "x" * 200
        view = ClarifyChoiceView(
            choices=[long_choice],
            clarify_id="cidZ",
            allowed_user_ids=set(),
        )
        # 78 chars + single-char ellipsis in the body, plus "1. " prefix.
        # Uses U+2026 (…) instead of "..." to fit the 80-char Discord cap.
        first_label = view.children[0].label
        assert first_label.startswith("1. ")
        assert first_label.endswith("\u2026")
        # Final label total <= 80 (Discord cap on button labels)
        assert len(first_label) <= 80


    def test_truncates_long_no_space_choice_on_soft_boundary(self):
        # A long choice with soft boundaries (commas, hyphens) but no spaces
        # should still cut on a soft boundary, not mid-word. We use an input
        # where position 76 is NOT a soft boundary — the test only passes
        # if the renderer actively searches backward for a soft char
        # rather than blindly cutting at the budget limit.
        long_choice = "a" * 30 + "-" + "b" * 30 + "-" + "c" * 30 + "-" + "d" * 30
        # 30a-30b-30c-30d = 30 + 1 + 30 + 1 + 30 + 1 + 30 = 123 chars
        # Position 76 is 'b' (a mid-word alpha). The renderer must look back
        # for a '-' to cut on.
        view = ClarifyChoiceView(
            choices=[long_choice],
            clarify_id="cidSB",
            allowed_user_ids=set(),
        )
        first_label = view.children[0].label
        assert first_label.endswith("\u2026")
        assert len(first_label) <= 80
        body = first_label[len("1. "):].rstrip("\u2026")
        last_char = body[-1]
        assert last_char in {"-", ",", ".", ")", " "}, (
            f"Label cuts mid-word at {last_char!r}: {first_label!r}"
        )


# ===========================================================================
# Choice callback → resolve_gateway_clarify
# ===========================================================================

class TestClarifyChoiceResolve:
    """Clicking a numeric button should resolve the clarify entry."""

    def setup_method(self):
        _clear_clarify_state()


    @pytest.mark.asyncio
    async def test_unauthorized_user_rejected(self):
        from approval import clarify_gateway as cm
        cm.register("cidC", "sk-C", "Pick", ["x"])

        # Allowlist set, user not in it
        view = ClarifyChoiceView(
            choices=["x"],
            clarify_id="cidC",
            allowed_user_ids={"99999"},  # not 42
        )

        interaction = _make_interaction(user_id="42")
        await view._resolve_choice(interaction, index=0, choice="x")

        # Ephemeral rejection, no resolution, no edit
        interaction.response.send_message.assert_called_once()
        kwargs = interaction.response.send_message.call_args.kwargs
        assert kwargs.get("ephemeral") is True
        interaction.response.edit_message.assert_not_called()
        with cm._lock:
            entry = cm._entries.get("cidC")
        assert entry is not None
        assert not entry.event.is_set()


    @pytest.mark.asyncio
    async def test_who_tapped_is_saved_before_the_waiting_agent_gets_the_answer(self, monkeypatch):
        """Through the card ``send_clarify`` posts. An answer nobody waits for any more leaves no record."""
        from approval import clarify_gateway as cm

        adapter = _make_adapter(allowed_users={"42"})
        channel = MagicMock(send=AsyncMock(return_value=MagicMock(id=123456)))
        adapter._client.get_channel = MagicMock(return_value=channel)
        answers = adapter._asks_dir.parent / "ask-answers"
        seen = []
        resolve = cm.resolve_gateway_clarify

        async def tap(clarify_id, outcome):
            def spy(*args):
                seen.append(json.loads((answers / f"{clarify_id}.json").read_text()))
                return outcome(*args)

            monkeypatch.setattr(cm, "resolve_gateway_clarify", spy)
            entry = cm.register(clarify_id, "sk-T", "Restart?", ["Yes", "No"])
            await adapter.send_clarify(chat_id="9001", question="Restart?", choices=["Yes", "No"],
                                       clarify_id=clarify_id, session_key="sk-T")
            await channel.send.await_args.kwargs["view"]._resolve_choice(_make_interaction(user_id="42"), 1, "No")
            return entry

        entry = await tap("cidT", resolve)
        assert entry.response == "No"
        assert seen == [{
            "platform": "discord", "ref": "cidT", "ask_id": "cidT", "question_number": 1, "question": "Restart?",
            "choice": "No", "choice_index": 1, "tapped_by": "42", "tapped_at": 1798502400.0, "interaction_id": "777",
            "channel_id": "9001", "message_id": "123456", "session_key": "sk-T"}]
        await tap("cidU", lambda *_args: False)  # timed out as he tapped
        assert len(seen) == 2 and [path.stem for path in answers.glob("*.json")] == ["cidT"]


# ===========================================================================
# "Other" button → mark_awaiting_text
# ===========================================================================

class TestClarifyOtherButton:
    """Clicking Other should flip the entry into text-capture mode."""

    def setup_method(self):
        _clear_clarify_state()


    @pytest.mark.asyncio
    async def test_other_unauthorized_user_rejected(self):
        from approval import clarify_gateway as cm
        cm.register("cidE", "sk-E", "Pick", ["x"])

        view = ClarifyChoiceView(
            choices=["x"],
            clarify_id="cidE",
            allowed_user_ids={"99999"},
        )

        interaction = _make_interaction(user_id="42")
        await view._on_other(interaction)

        # Rejected; entry NOT awaiting text
        interaction.response.send_message.assert_called_once()
        pending = cm.get_pending_for_session("sk-E")
        assert pending is None or pending.awaiting_text is False


# ===========================================================================
# DiscordAdapter.send_clarify integration
# ===========================================================================

class TestDiscordSendClarify:
    """Verify send_clarify renders an embed and (optionally) attaches the view."""

    def setup_method(self):
        _clear_clarify_state()

    @pytest.mark.asyncio
    async def test_multi_choice_attaches_view(self):
        adapter = _make_adapter(allowed_users={"42"})
        channel = MagicMock()
        sent_msg = MagicMock()
        sent_msg.id = 123456
        channel.send = AsyncMock(return_value=sent_msg)
        adapter._client.get_channel = MagicMock(return_value=channel)

        result = await adapter.send_clarify(
            chat_id="9001",
            question="Pick a color",
            choices=["red", "green", "blue"],
            clarify_id="cidM",
            session_key="sk-M",
        )

        assert result.success is True
        assert result.message_id == "123456"
        # Verify channel.send was called with embed + view kwargs
        channel.send.assert_called_once()
        kwargs = channel.send.call_args.kwargs
        assert "embed" in kwargs
        assert "view" in kwargs
        # Resolve ClarifyChoiceView via the LIVE module attribute, not the
        # import-time-bound name. `send_clarify` builds the view via a bare-name
        # reference (adapter.py: `view = ClarifyChoiceView(...)`), which resolves
        # at call time against the module's __globals__ — so if any test triggers
        # `_define_discord_view_classes()` (which rebinds the global to a fresh
        # class object), production builds the NEW class while an import-time
        # binding here would still point at the OLD one (identical repr, different
        # identity → isinstance False). Reading the live module attr guarantees
        # consumer and production reference the same class object, immune to any
        # leaker. (See the matching leaker-restore fixture in
        # test_discord_lazy_install_views.py.)
        assert isinstance(kwargs["view"], _discord_adapter.ClarifyChoiceView)
        # 3 choice buttons + 1 Other
        assert len(kwargs["view"].children) == 4

    @pytest.mark.asyncio
    async def test_open_ended_omits_view(self):
        adapter = _make_adapter()
        channel = MagicMock()
        sent_msg = MagicMock()
        sent_msg.id = 222
        channel.send = AsyncMock(return_value=sent_msg)
        adapter._client.get_channel = MagicMock(return_value=channel)

        result = await adapter.send_clarify(
            chat_id="9001",
            question="What is your name?",
            choices=None,
            clarify_id="cidOE",
            session_key="sk-OE",
        )

        assert result.success is True
        channel.send.assert_called_once()
        kwargs = channel.send.call_args.kwargs
        # Open-ended path renders embed but no view (text-capture handles reply)
        assert "embed" in kwargs
        assert "view" not in kwargs


    @pytest.mark.asyncio
    async def test_unwrap_does_not_pick_value_or_name_alone(self):
        # 'name' and 'value' are Discord-component-shaped fields that could
        # accidentally appear in dicts not intended as choices (e.g., a
        # developer-error in the gateway wiring). The renderer should not
        # surface them as button labels — only the well-known LLM tool-call
        # keys (label, description, text, title) should win.
        adapter = _make_adapter()
        channel = MagicMock()
        sent_msg = MagicMock()
        sent_msg.id = 888
        channel.send = AsyncMock(return_value=sent_msg)
        adapter._client.get_channel = MagicMock(return_value=channel)

        await adapter.send_clarify(
            chat_id="9001",
            question="?",
            choices=[
                {"name": "only_name_here"},   # should be filtered out
                {"value": "only_value_here"},  # should be filtered out
                {"description": "real choice"},
            ],
            clarify_id="cidNV",
            session_key="sk-NV",
        )
        kwargs = channel.send.call_args.kwargs
        view = kwargs["view"]
        choice_labels = [b.label for b in view.children[:-1]]  # exclude Other
        # Only the well-formed dict survives.
        assert len(choice_labels) == 1, (
            f"Expected 1 choice, got {len(choice_labels)}: {choice_labels!r}"
        )
        assert "real choice" in choice_labels[0]
        for label in choice_labels:
            assert "only_name_here" not in label, f"name leaked: {label!r}"
            assert "only_value_here" not in label, f"value leaked: {label!r}"


@pytest.mark.asyncio
async def test_many_long_choices_fit_content_and_render_literally():
    """A dozen long options (#78115): the numbered list lands in content within Discord's
    2000-char cap, keeps a line for every button, and escapes markdown so each option reads as typed."""
    adapter = _make_adapter()
    channel = MagicMock()
    channel.send = AsyncMock(return_value=MagicMock(id=1))
    adapter._client.get_channel = MagicMock(return_value=channel)
    choices = [f"Option {i}: refactor the *auth* module and keep __init__ exports stable " + "x" * 40
               for i in range(1, 13)]

    result = await adapter.send_clarify(
        chat_id="9001", question="Which plan?", choices=choices, clarify_id="cidL", session_key="sk-L")

    assert result.success is True
    content = channel.send.call_args.kwargs["content"]
    assert len(content) <= 2000
    assert "Which plan?" in content
    assert r"1. Option 1: refactor the \*auth\*" in content and " *auth* " not in content
    listed = [ln for ln in content.splitlines() if ln[:1].isdigit()]
    assert [ln.split(". ", 1)[0] for ln in listed] == [str(n) for n in range(1, 13)]
    # Options sharing a long opening still read differently once shortened (their ends survive).
    same_start = ["Refactor the auth module, keep exports stable and migrate callers " * 4 + f"then ship to {env}"
                  for env in ("staging", "canary", "prod", "nowhere")]
    await adapter.send_clarify(
        chat_id="9001", question="Rollout?", choices=same_start, clarify_id="cidS", session_key="sk-S")
    content = channel.send.call_args.kwargs["content"]
    assert all(f"ship to {env}" in content for env in ("staging", "canary", "prod", "nowhere"))
    # ...and options sharing both a long opening and a long ending keep their differing middle.
    same_ends = [same_start[0] + f" TARGET={env} " + same_start[0] for env in ("staging", "canary", "prod", "sandbox")]
    await adapter.send_clarify(
        chat_id="9001", question="Where?", choices=same_ends, clarify_id="cidM", session_key="sk-M")
    content = channel.send.call_args.kwargs["content"]
    assert len(content) <= 2000 and all(f"TARGET={env}" in content for env in ("staging", "canary", "prod", "sandbox"))

