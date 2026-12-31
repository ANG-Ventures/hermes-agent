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

import asyncio
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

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
from plugins.platforms.discord.adapter_clarify_card import card_body, small
from gateway.config import PlatformConfig
from gateway.platforms.base import utf16_len
from tests.waiting import async_wait_until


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
        # 78 chars + single-char ellipsis in the body, plus "A. " prefix.
        # Uses U+2026 (…) instead of "..." to fit the 80-char Discord cap.
        first_label = view.children[0].label
        assert first_label.startswith("A. ")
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
        body = first_label[len("A. "):].rstrip("\u2026")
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
    """Verify send_clarify posts the question once, as text, with its buttons."""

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
        channel.send.assert_called_once()
        kwargs = channel.send.call_args.kwargs
        assert set(kwargs) == {"content", "view"}
        assert kwargs["content"] == "\u2753 **Pick a color**"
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
        assert [(b.label, b.custom_id) for b in kwargs["view"].children] == [
            ("A. red", "clarify:cidM:0"), ("B. green", "clarify:cidM:1"), ("C. blue", "clarify:cidM:2"),
            ("\u270f\ufe0f Other (type answer)", "clarify:cidM:other"), ("Skip", "clarify:cidM:skip")]

    @pytest.mark.asyncio
    async def test_open_question_is_one_bold_line_a_small_hint_and_skip(self):
        """The exact card hermes-home ``fleet/restart-approval.py`` reads the owner's reply to (CARD_RX there)."""
        adapter = _make_adapter()
        channel = MagicMock(send=AsyncMock(return_value=MagicMock(id=222)))
        adapter._client.get_channel = MagicMock(return_value=channel)

        result = await adapter.send_clarify(
            chat_id="9001", question="Reboot ace-media now?", choices=None, clarify_id="cidOE", session_key="sk-OE")

        assert result.success is True
        kwargs = channel.send.call_args.kwargs
        assert set(kwargs) == {"content", "view"}
        assert kwargs["content"] == "\u2753 **Reboot ace-media now?**\n-# Reply in this channel with your answer."
        assert [(b.label, b.custom_id) for b in kwargs["view"].children] == [("Skip", "clarify:cidOE:skip")]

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
        choice_labels = [b.label for b in view.children[:-2]]  # exclude Other and Skip
        # Only the well-formed dict survives.
        assert len(choice_labels) == 1, (
            f"Expected 1 choice, got {len(choice_labels)}: {choice_labels!r}"
        )
        assert "real choice" in choice_labels[0]
        for label in choice_labels:
            assert "only_name_here" not in label, f"name leaked: {label!r}"
            assert "only_value_here" not in label, f"value leaked: {label!r}"


@pytest.mark.asyncio
async def test_a_multi_select_card_keeps_its_numbers():
    from approval import clarify_gateway as cm

    adapter = _make_adapter()
    channel = MagicMock(send=AsyncMock(return_value=MagicMock(id=1)))
    adapter._client.get_channel = MagicMock(return_value=channel)
    cm.register("cidMu", "sk-Mu", "Which?", ["red", "x" * 60], multi_select=True)
    await adapter.send_clarify("9001", "Which?", ["red", "x" * 60], "cidMu", "sk-Mu")
    sent = channel.send.call_args.kwargs
    assert sent["view"].children[0].label == "1. red" and "\n1. red\n2. xxx" in sent["content"]
    cm.clear_session("sk-Mu")


@pytest.mark.asyncio
async def test_many_long_choices_fit_content_and_render_literally():
    """A dozen long options (#78115): the lettered list lands in content within Discord's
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
    assert r"A. Option 1: refactor the \*auth\*" in content and " *auth* " not in content
    assert [ln.split(". ", 1)[0] for ln in content.splitlines() if ". Option" in ln] == list("ABCDEFGHIJKL")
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


@pytest.mark.parametrize(("question", "body"), [
    ("Two backups in `/srv/old`.\n\nWhich one may I delete?", "Two backups in `/srv/old`.\n\n\u2753 **Which one may I delete?**"),
    ("Which one?\n- old?\n- new?", "\u2753 **Which one?**\n- old?\n- new?"),
    ("Name the branch", "\u2753 **Name the branch**"),
    ("Is *this* it?", "\u2753 Is *this* it?"),  # its own markup would end the bold early
    ("```\nrm -r x?\n```\nRun it?", "```\nrm -r x?\n```\n\u2753 **Run it?**"),
    ("```\nls\n```", "\u2753\n```\nls\n```"),
    ("> Context\n> Which environment?", "\u2753\n> Context\n> Which environment?"),  # Markdown of a whole line
    ("- old?\n- new?", "\u2753\n- old?\n- new?"),
    ("1. old?\n2. new?", "\u2753\n1. old?\n2. new?"),
    ("## Pick\n- a", "\u2753\n## Pick\n- a"),
    ("**Which one?**", "\u2753 **Which one?**"),  # markup inside a line needs no line of its own
    ("-5 or 5?", "\u2753 -5 or 5?"),
    ("Why " + "x" * 300 + "?", "\u2753 Why " + "x" * 300 + "?"),
])
def test_only_the_question_line_is_marked(question, body):
    assert card_body(question, []) == body


def test_a_long_question_leaves_room_for_the_line_under_it():
    body = card_body("word " * 1000, ["y" * 900, "z" * 900])
    assert "[truncated]" in body and "A. y" in body and "B. z" in body
    assert len(small(body, "u" * 900)) <= 2000


def test_the_message_limit_counts_utf16_units():
    for body in (card_body("\U0001f600" * 1100, []), card_body("Which?", ["\U0001f600" * 600, "\U0001f680" * 600])):
        assert utf16_len(small(body, "\U0001f600" * 900)) <= 2000


class TestSkipButton:
    def setup_method(self):
        _clear_clarify_state()

    @staticmethod
    def _open_card(clarify_id):
        from approval import clarify_gateway as cm
        entry = cm.register(clarify_id, "sk-S", "Reboot ace-media now?", None)
        view = _discord_adapter.ClarifyChoiceView([], clarify_id, {"42"}, body="\u2753 **Reboot ace-media now?**")
        view._message = SimpleNamespace(edit=AsyncMock())
        return entry, view

    @pytest.mark.asyncio
    async def test_skip_is_the_typed_skip_and_says_who(self):
        from approval import clarify_gateway as cm
        entry, view = self._open_card("cidSk")
        interaction = _make_interaction(user_id="42", display_name="Ace")
        await view.children[0].callback(interaction)
        assert entry.response == cm.SKIPPED
        edit = interaction.response.edit_message.await_args.kwargs
        assert edit["content"] == "\u2753 **Reboot ace-media now?**\n-# Skipped by Ace"
        assert view.children[0].disabled and view.resolved

    @pytest.mark.asyncio
    async def test_a_stranger_cannot_skip(self):
        entry, view = self._open_card("cidSs")
        interaction = _make_interaction(user_id="43")
        await view.children[0].callback(interaction)
        assert entry.response is None
        assert interaction.response.send_message.await_args.kwargs["ephemeral"] is True
        interaction.response.edit_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_card_answered_by_reply_is_never_edited(self):
        """The host-reboot gate refuses the owner's yes when the card he replied to was edited afterwards."""
        from approval import clarify_gateway as cm
        entry, view = self._open_card("cidSr")
        assert cm.attempt_text_response("cidSr", "yes") == cm.TEXT_RESOLVED
        interaction = _make_interaction(user_id="42")
        await view.children[0].callback(interaction)
        await view.retire("answered: yes")
        assert entry.response == "yes"
        assert interaction.response.send_message.await_args.kwargs["ephemeral"] is True
        interaction.response.edit_message.assert_not_called()
        view._message.edit.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_buttons_have_no_timer_of_their_own(self, monkeypatch):
        """discord.py drops a view whose timer fired: a tap on it goes nowhere while the agent still waits."""
        from approval import clarify_gateway as cm
        for configured in (3600, 0):
            monkeypatch.setattr(cm, "get_clarify_timeout", lambda value=configured: value)
            assert self._open_card(f"cidT{configured}")[1].timeout is None

    @pytest.mark.asyncio
    async def test_an_answered_open_card_tells_a_late_tap_so_then_lets_go(self, monkeypatch):
        from approval import clarify_gateway as cm
        monkeypatch.setattr(cm, "get_clarify_timeout", lambda: 0.05)
        _entry, view = self._open_card("cidSl")
        assert cm.attempt_text_response("cidSl", "yes") == cm.TEXT_RESOLVED
        await view.retire("answered: yes")
        assert not view.is_finished()
        await async_wait_until(view.is_finished, timeout=20)


@pytest.mark.asyncio
async def test_the_pick_replaces_nothing_but_the_last_line():
    from approval import clarify_gateway as cm
    _clear_clarify_state()
    entry = cm.register("cidP", "sk-P", "Which?", ["red", "blue"])
    view = _discord_adapter.ClarifyChoiceView(["red", "blue"], "cidP", {"42"}, body=card_body("Which?", ["red", "blue"]))
    interaction = _make_interaction(user_id="42", display_name="Ace")
    await view.children[1].callback(interaction)
    assert entry.response == "blue"
    edit = interaction.response.edit_message.await_args.kwargs
    assert edit["content"] == "\u2753 **Which?**\n-# Answered by Ace: blue"
    assert all(button.disabled for button in edit["view"].children)


@pytest.mark.asyncio
async def test_the_last_line_shows_name_and_choice_as_typed():
    from approval import clarify_gateway as cm
    _clear_clarify_state()
    cm.register("cidE", "sk-E", "Which?", ["~~keep backups~~"])
    view = _discord_adapter.ClarifyChoiceView(["~~keep backups~~"], "cidE", {"42"}, body="b")
    interaction = _make_interaction(user_id="42", display_name="a_b_c")
    await view.children[0].callback(interaction)
    assert interaction.response.edit_message.await_args.kwargs["content"] == \
        "b\n-# Answered by a\\_b\\_c: \\~\\~keep backups\\~\\~"


class TestCardLivesAsLongAsTheWait:
    """The turn runner, the clarify wait and the adapter together; only the clock and Discord are fake."""

    @pytest_asyncio.fixture
    async def ask(self, monkeypatch):
        from approval import clarify_gateway as cm
        from gateway.run_turn_runner import TurnRunner
        _clear_clarify_state()
        clock = SimpleNamespace(now=1000.0)
        monkeypatch.setattr(cm, "time", SimpleNamespace(monotonic=lambda: clock.now, time=time.time))
        adapter = _make_adapter(allowed_users={"42"})
        message = MagicMock(id=5, edit=AsyncMock())
        channel = MagicMock(send=AsyncMock(return_value=message))
        adapter._client.get_channel = MagicMock(return_value=channel)

        async def start(choices):
            loop = asyncio.get_running_loop()
            runner = object.__new__(TurnRunner)
            runner._approval_owner = None
            runner._ctx = SimpleNamespace(
                _status_adapter=adapter, _status_chat_id="9001", _status_thread_metadata={},
                session_key="sk-W", stream_consumer_holder=[None])
            runner._schedule = lambda coro, _label: asyncio.run_coroutine_threadsafe(coro, loop)
            runner._close_native_stream_boundary = lambda *a, **k: None
            question = {"qid": "q0", "question": "Which?", "choices": choices, "multi_select": False}
            turn = asyncio.create_task(asyncio.to_thread(runner._clarify_callback_sync, [question]))
            await async_wait_until(lambda: any(entry.wait_window for entry in cm._entries.values()), timeout=20)
            entry = cm.get_pending_for_session("sk-W", include_choice_prompts=True)
            view = channel.send.await_args.kwargs["view"]
            posted = clock.now

            async def wait(seconds):
                """Let time pass."""
                clock.now = posted + seconds
            return SimpleNamespace(turn=turn, view=view, entry=entry, wait=wait, message=message, adapter=adapter,
                                   skip=view.children[-1])
        yield start
        cm.clear_session("sk-W")  # a failed test must not leave its turn waiting

    @staticmethod
    async def _settled(card):
        reply = await asyncio.wait_for(card.turn, 20)
        await async_wait_until(lambda: card.view.resolved, timeout=20)
        return reply

    @pytest.mark.asyncio
    async def test_skip_works_until_the_wait_ends_and_both_end_together(self, ask):
        from approval import clarify_gateway as cm
        card = await ask(["a", "b"])
        await card.wait(301)
        assert cm.get_pending(card.entry.clarify_id) is card.entry
        assert not any(button.disabled for button in card.view.children)
        card.message.edit.assert_not_called()

        await card.wait(cm.DEFAULT_CLARIFY_TIMEOUT)
        assert (await self._settled(card))["outcome"] == "timed_out"
        assert cm.get_pending(card.entry.clarify_id) is None
        assert all(button.disabled for button in card.view.children) and card.view.is_finished()
        card.message.edit.assert_awaited_once()
        assert "expired" in card.message.edit.await_args.kwargs["content"]

    @pytest.mark.asyncio
    async def test_other_leaves_skip_while_typed_text_is_awaited(self, ask):
        card = await ask(["a", "b"])
        await card.view.children[2].callback(_make_interaction())
        assert card.entry.awaiting_text
        assert [button.disabled for button in card.view.children] == [True, True, True, False]
        await card.wait(301)
        interaction = _make_interaction(display_name="Ace")
        await card.skip.callback(interaction)
        assert await self._settled(card) == {"answers": {"q0": None}, "outcome": "submitted"}
        assert interaction.response.edit_message.await_args.kwargs["content"].endswith("-# Skipped by Ace")
        assert card.view.is_finished()

    @pytest.mark.asyncio
    async def test_a_tap_after_the_wait_ended_never_says_answered(self, ask):
        from approval import clarify_gateway as cm
        card = await ask(["a", "b"])
        cm.clear_session("sk-W")
        interaction = _make_interaction()
        await card.view.children[0].callback(interaction)
        interaction.response.edit_message.assert_awaited_once()
        assert "expired" in interaction.response.edit_message.await_args.kwargs["content"]
        await self._settled(card)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("choices", [["a", "b"], None])
    async def test_a_typed_answer_releases_the_view(self, ask, monkeypatch, choices):
        """With no wait limit too. Only a card with choices is edited: the reboot gate refuses an edited open card."""
        from approval import clarify_gateway as cm
        monkeypatch.setattr(cm, "get_clarify_timeout", lambda: 0)
        card = await ask(choices)
        assert card.view.timeout is None
        cm.attempt_text_response(card.entry.clarify_id, "a")
        await card.adapter.retire_clarify_card(card.entry.clarify_id, "answered: a")
        await self._settled(card)
        assert card.view.is_finished()
        assert card.message.edit.await_count == (1 if choices else 0)

    @pytest.mark.asyncio
    async def test_an_answer_in_another_viewer_ends_the_card(self, ask):
        from approval import clarify_gateway as cm
        card = await ask(["a", "b"])
        assert cm.resolve_gateway_clarify(card.entry.clarify_id, "b")
        assert (await self._settled(card))["answers"] == {"q0": "b"}
        await async_wait_until(lambda: card.message.edit.await_count, timeout=20)
        assert card.view.is_finished()
        assert card.message.edit.await_args.kwargs["content"].endswith("answered: b")

    @pytest.mark.asyncio
    async def test_a_question_that_ends_before_its_view_exists(self):
        """The retire call found no card yet; the card that is posted late must not look open."""
        adapter = _make_adapter(allowed_users={"42"})
        await adapter.retire_clarify_card("cidV", "expired")
        message = MagicMock(id=5, edit=AsyncMock())
        channel = MagicMock(send=AsyncMock(return_value=message))
        adapter._client.get_channel = MagicMock(return_value=channel)
        await adapter.send_clarify(chat_id="9001", question="Which?", choices=["a"], clarify_id="cidV", session_key="s")
        assert channel.send.await_args.kwargs["view"].is_finished()
        assert "expired" in message.edit.await_args.kwargs["content"]

    @pytest.mark.asyncio
    async def test_a_question_that_ends_before_its_card_is_posted(self):
        adapter = _make_adapter(allowed_users={"42"})
        message = MagicMock(id=5, edit=AsyncMock())

        async def send(**_kwargs):
            await adapter.retire_clarify_card("cidQ", "cancelled")
            return message

        adapter._client.get_channel = MagicMock(return_value=MagicMock(send=send))
        await adapter.send_clarify(chat_id="9001", question="Which?", choices=["a"], clarify_id="cidQ", session_key="s")
        assert message.edit.await_args.kwargs["content"].endswith("-# cancelled")
