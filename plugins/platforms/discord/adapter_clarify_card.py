"""The Discord card of a blocking ``clarify`` question: its text and its buttons.

The question line is the card's only heading, bold, with the reply hint in small print under it. There is no embed:
the card said "needs your input" twice, once in the text and once as the embed's title. How the question ended takes
the place of the hint. ``build_clarify_choice_view`` is called from ``adapter._define_discord_view_classes``, because
discord.py can be installed lazily after the adapter module is imported.

hermes-home ``fleet/restart-approval.py`` takes the owner's Discord reply to "Reboot <host> now?" as his approval. It
reads this card back from Discord, matches the text of an open question and its Skip button exactly, and refuses a card
that was edited. A change to ``card_body``, ``small`` or the open card's button needs a change there first, and an open
card is edited only by a tap on Skip.

A card lives as long as the agent waits: a tap or ``DiscordAdapter.retire_clarify_card`` ends it, never a timer of
its own, because discord.py stops answering the buttons of a view whose timer fired.
"""
import asyncio
import logging
import re
from pathlib import Path
from typing import Any, Callable, Optional

from agent.i18n import t
from approval import clarify_gateway
from gateway import ask_taps
from gateway.approval_actor import clarify_refusal
from gateway.platforms.base import _prefix_within_utf16_limit, utf16_len
from gateway.platforms.helpers import numbered_clarify_choices
from plugins.platforms.discord import ask_buttons

logger = logging.getLogger(__name__)

_MESSAGE_LIMIT = 2000
_LABEL_LIMIT = 80
_ELLIPSIS = "\u2026"
MAX_CHOICES = 23  # 5 rows of 5 buttons, less Other and Skip
_FOOTER_ROOM = 200  # kept free under the body for the hint, or for how the question ended
_BOLD_LIMIT = 200  # a whole paragraph in bold is harder to read, not easier
_NOT_A_PLAIN_LINE = re.compile(r"\s*(?:[-+*>#|]|\d+[.)]\s)|\s{4}")
_BLOCK_START = re.compile(r"```|(?:[-+*]|>(?:>>)?|#{1,3}|-#|\d+[.)])\s")  # Markdown only at the start of a line


def choice_text(choice: Any) -> str:
    """The text of one choice. Dict choices (LLMs emit ``[{"description": ...}]``) are unwrapped."""
    if choice is None:
        return ""
    if isinstance(choice, dict):
        # 'name'/'value' excluded: Discord-component-shaped fields would leak raw enum values.
        values = (choice.get(key) for key in ("label", "description", "text", "title"))
        return next((v.strip() for v in values if isinstance(v, str) and v.strip()), "")
    if isinstance(choice, (list, tuple)):
        return " ".join(choice_text(x) for x in choice).strip()
    return str(choice).strip()


def literal(text: str) -> str:
    """``text`` with Discord's inline markup escaped, so it reads as typed."""
    return re.sub(r"([\\*_~`|<>\[\]])", r"\\\1", text)


def _question_line(lines: list[str]) -> int:
    """The line that asks: the last plain one that ends in a question mark, else the first."""
    asks, fenced = 0, False
    for i, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and line.rstrip().endswith(("?", "\uff1f", "\u061f")) and not _NOT_A_PLAIN_LINE.match(line):
            asks = i
    return asks


def option_marks(clarify_id: str) -> Callable[[int], str]:
    """How this question's card names its options: by letter, a multi-select one by number."""
    multi = getattr(clarify_gateway.get_pending(clarify_id), "multi_select", False)
    return lambda index: clarify_gateway.option_mark(index, multi)


def card_body(question: str, choices: list[str], mark: Callable[[int], str] = clarify_gateway.option_mark) -> str:
    """The question as asked, its question line marked and bold, then the choices in full when a button cuts them."""
    # Button labels clip past ~40 columns on mobile with no tooltip (#78115). Capped at half the
    # content so the question keeps the rest; every option keeps its line so each button has one to match.
    numbered = numbered_clarify_choices(choices, max_label_cols=40, max_chars=_MESSAGE_LIMIT // 2,
                                        len_fn=utf16_len, escape=literal, option_name=mark) if choices else None
    tail = f"\n\n{numbered}" if numbered else ""
    room = _MESSAGE_LIMIT - _FOOTER_ROOM - utf16_len(tail) - len("\u2753 ****")
    text = str(question or "").strip()
    if utf16_len(text) > room:  # Discord counts UTF-16 units
        marker = "\n" + t("platform.discord.prompt.truncated_marker")
        text = _prefix_within_utf16_limit(text, max(0, room - utf16_len(marker))) + marker
    lines = text.split("\n")
    at = _question_line(lines)
    line = lines[at].strip()
    plain = line and "*" not in line and len(line) <= _BOLD_LIMIT and not _NOT_A_PLAIN_LINE.match(line)
    if _BLOCK_START.match(line):
        lines.insert(at, "\u2753")
    else:
        lines[at] = f"\u2753 **{line}**" if plain else f"\u2753 {line}"
    return "\n".join(lines) + tail


def small(body: str, line: str) -> str:
    """``body`` with ``line`` in Discord's small print under it, within the message limit."""
    line = " ".join(line.split())
    room = _MESSAGE_LIMIT - utf16_len(body) - len("\n-# ")
    return f"{body}\n-# {line if utf16_len(line) <= room else _prefix_within_utf16_limit(line, room - 1) + _ELLIPSIS}"


def build_clarify_choice_view(discord, base, *, unauthorized):
    """Return the ``ClarifyChoiceView`` class on ``base`` (the adapter's shared ``_HermesView``)."""
    class ClarifyChoiceView(base):
        """One button per choice, ``✏️ Other`` and Skip; an open question has Skip alone. A choice or Skip resolves
        the gateway clarify entry at once; ``Other`` flips to text-capture (next message answers) and
        leaves Skip. Single-use: after the first answer all buttons disable."""

        def __init__(self, choices: list[str], clarify_id: str, allowed_user_ids: set, allowed_role_ids: Optional[set] = None,
                     asks_dir: Optional[Path] = None, body: str = ""):
            self.choices = list(choices)[:MAX_CHOICES]
            super().__init__(allowed_user_ids, allowed_role_ids, timeout=None)
            self.clarify_id = clarify_id
            self.asks_dir = asks_dir  # where the adapter keeps its questions; who tapped is saved beside them
            self.body = body  # the card's text without its last line, which every edit writes anew
            self.pending_retire: Optional[str] = None  # how it ended, when that came before the card was sent
            mark = option_marks(clarify_id)
            for index, choice in enumerate(self.choices):
                label = self._button_label(mark(index), choice)
                self._add_button(label, str(index), self._make_choice_callback(index, choice), discord.ButtonStyle.primary)
            if self.choices:
                self._add_button(t("platform.discord.prompt.other"), "other", self._on_other)
            self._skip = self._add_button(t("platform.discord.prompt.clarify_skip"), "skip", self._on_skip)

        def _add_button(self, label: str, name: str, callback, style=discord.ButtonStyle.secondary):
            button = discord.ui.Button(label=_prefix_within_utf16_limit(label, _LABEL_LIMIT), style=style,
                                       custom_id=f"clarify:{self.clarify_id}:{name}")
            button.callback = callback
            self.add_item(button)
            return button

        @staticmethod
        def _button_label(mark: str, choice: str) -> str:
            """``"A. <choice>"`` within Discord's 80-char (UTF-16) label cap.
            Mobile wraps early, so long choices cut at a word boundary in the trailing half, else a
            soft boundary (``- , . )``, inclusive), else hard."""
            prefix = f"{mark}. "
            budget = _LABEL_LIMIT - utf16_len(prefix)
            if utf16_len(choice) <= budget:
                return f"{prefix}{choice}"
            truncated = _prefix_within_utf16_limit(choice, max(0, budget - utf16_len(_ELLIPSIS))).rstrip()
            cut_at = -1
            space = truncated.rfind(" ")
            if space >= len(truncated) // 2:
                cut_at = space
            if cut_at < 0:
                latest_soft = max((truncated.rfind(s) for s in ("-", ",", ".", ")")), default=-1)
                if latest_soft >= len(truncated) // 2:
                    cut_at = latest_soft + 1
            if cut_at > 0:
                truncated = truncated[:cut_at]
            return f"{prefix}{truncated.rstrip() + _ELLIPSIS}"

        def _make_choice_callback(self, index: int, choice: str):
            async def _callback(interaction: discord.Interaction):
                await self._resolve_choice(interaction, index, choice)
            return _callback

        async def _may_answer(self, interaction: discord.Interaction) -> bool:
            return await self._gate(
                interaction, resolved_msg=t("platform.discord.prompt.clarify_already_answered"), unauth_msg=unauthorized(),
                refusal=lambda uid: clarify_refusal(self.clarify_id, uid, extra=self.answer_extra))

        async def _show(self, interaction: discord.Interaction, key: str, **said: str) -> None:
            """Say how it stands in place of the hint; fall back to a bare defer."""
            said["user"] = getattr(getattr(interaction, "user", None), "display_name", "user")
            line = t(key, **{name: literal(value) for name, value in said.items()})
            try:
                await interaction.response.edit_message(content=small(self.body, line), view=self)
            except Exception:
                logger.debug("Discord clarify edit_message failed for %s", self.clarify_id, exc_info=True)
                try:
                    await interaction.response.defer()
                except Exception:
                    logger.debug("Discord clarify defer failed for %s", self.clarify_id, exc_info=True)

        async def _finish(self, interaction: discord.Interaction, key: str, **said: str) -> None:
            """Disable the buttons, say how it ended and release the view."""
            self.resolved = True
            self._disable_all()
            try:
                await self._show(interaction, key, **said)
            finally:
                self.stop()

        async def retire(self, notice: str) -> None:
            """The wait ended without a tap here (typed answer, timeout, cancelled): say so with ``notice``."""
            if self.resolved:
                return  # a tap ended it, or is about to, and writes the card
            if self._message is None:
                self.pending_retire = self.pending_retire or notice
                return
            self.resolved = True
            if not self.choices:  # an edited card would void the owner's reply to it
                if (linger := _wait_timeout()) is None:
                    self.stop()
                else:  # it stays a while, to tell a late tap it was answered
                    asyncio.get_running_loop().call_later(linger, self.stop)
                return
            self.stop()
            self._disable_all()
            try:
                await self._message.edit(content=small(self.body, literal(notice)), view=self)
            except Exception:
                logger.debug("[Discord] Could not stamp prompt card", exc_info=True)  # deleted / too old

        async def sent(self) -> None:
            """The card is up; the question may have ended meanwhile, even before this view existed to be retired."""
            if self.pending_retire or clarify_gateway.get_pending(self.clarify_id) is None:
                await self.retire(self.pending_retire or t("platform.discord.prompt.expired_footer"))

        async def _resolve_choice(self, interaction: discord.Interaction, index: int, choice: str) -> None:
            """Resolve the clarify with a chosen option."""
            if not await self._may_answer(interaction):
                return
            self.resolved = True  # a second tap must not answer too
            shown = choice
            # Round-trip the canonical choice text from the entry, not the button label.
            entry = clarify_gateway.get_pending(self.clarify_id)
            if entry and entry.choices and index < len(entry.choices):
                choice = entry.choices[index]
                if self.asks_dir:  # before the waiting agent gets the answer
                    await ask_taps.record_tap(self.asks_dir, ask_buttons.tap_record(
                        interaction, ref=self.clarify_id, ask_id=self.clarify_id, number=1,
                        question=entry.question, choice=choice, choice_index=index, session_key=entry.session_key))
            resolved = clarify_gateway.resolve_gateway_clarify(self.clarify_id, choice)
            logger.info("Discord clarify button resolved (id=%s, choice_index=%d, user=%s, ok=%s)",
                        self.clarify_id, index, getattr(getattr(interaction, "user", None), "id", "?"), resolved)
            logger.debug("Discord clarify choice text (id=%s): %.100r", self.clarify_id, choice)
            if resolved:
                await self._finish(interaction, "platform.discord.prompt.answered_by", choice=shown)
                return
            await self._finish(interaction, "platform.discord.prompt.expired_footer")
            if self.asks_dir:
                await ask_taps.void_tap(self.asks_dir, self.clarify_id)

        async def _on_skip(self, interaction: discord.Interaction) -> None:
            """The same as typing "skip". The card changes only when that took: a question he answered by a reply keeps
            the text he replied to."""
            if not await self._may_answer(interaction):
                return
            if not clarify_gateway.resolve_gateway_clarify(self.clarify_id, clarify_gateway.SKIPPED):
                if self.choices:
                    await self._finish(interaction, "platform.discord.prompt.expired_footer")
                    return
                await self.retire("")
                await interaction.response.send_message(
                    t("platform.discord.prompt.clarify_already_answered"), ephemeral=True)
                return
            logger.info("Discord clarify skipped (id=%s)", self.clarify_id)
            await self._finish(interaction, "platform.discord.prompt.clarify_skipped")

        async def _on_other(self, interaction: discord.Interaction) -> None:
            """Flip the clarify entry into text-capture mode; Skip still works while he types."""
            if not await self._may_answer(interaction):
                return
            # Don't pop: the gateway text-intercept needs the entry until the user types.
            if clarify_gateway.get_pending(self.clarify_id) is None:
                await self._finish(interaction, "platform.discord.prompt.expired_footer")
                return
            clarify_gateway.mark_awaiting_text(self.clarify_id)
            self._disable_all()
            self._skip.disabled = False
            await self._show(interaction, "platform.discord.prompt.awaiting_typed")

    return ClarifyChoiceView


def _wait_timeout() -> Optional[float]:
    """How long the agent waits for an answer (None: no limit)."""
    seconds = clarify_gateway.get_clarify_timeout()
    return seconds if seconds > 0 else None
