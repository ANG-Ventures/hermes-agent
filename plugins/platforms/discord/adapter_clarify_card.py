"""The Discord card of a blocking ``clarify`` question: its text and its buttons.

The question line is the card's only heading, bold, with the reply hint in small print under it. There is no embed:
the card said "needs your input" twice, once in the text and once as the embed's title. How the question ended takes
the place of the hint. ``build_clarify_choice_view`` is called from ``adapter._define_discord_view_classes``, because
discord.py can be installed lazily after the adapter module is imported.

hermes-home ``fleet/restart-approval.py`` takes the owner's Discord reply to "Reboot <host> now?" as his approval. It
reads this card back from Discord, matches the text of an open question and its Skip button exactly, and refuses a card
that was edited. A change to ``card_body``, ``small`` or the open card's button needs a change there first, and an open
card is edited only by a tap on Skip.
"""
import logging
import re
from pathlib import Path
from typing import Any, Optional

from agent.i18n import t
from gateway.approval_actor import clarify_refusal
from gateway.platforms.base import _prefix_within_utf16_limit, utf16_len
from gateway.platforms.helpers import numbered_clarify_choices
from plugins.platforms.discord import ask_buttons
from plugins.platforms.discord.adapter_config_readers import _read_discord_prompt_timeout

logger = logging.getLogger(__name__)

_MESSAGE_LIMIT = 2000
_LABEL_LIMIT = 80
_ELLIPSIS = "\u2026"
MAX_CHOICES = 23  # 5 rows of 5 buttons, less Other and Skip
_FOOTER_ROOM = 200  # kept free under the body for the hint, or for how the question ended
_BOLD_LIMIT = 200  # a whole paragraph in bold is harder to read, not easier
_NOT_A_PLAIN_LINE = re.compile(r"\s*(?:[-+*>#|]|\d+[.)]\s)|\s{4}")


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


def _question_line(lines: list[str]) -> int:
    """The line that asks: the last plain one that ends in a question mark, else the first."""
    asks, fenced = 0, False
    for i, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and line.rstrip().endswith(("?", "\uff1f", "\u061f")) and not _NOT_A_PLAIN_LINE.match(line):
            asks = i
    return asks


def card_body(question: str, choices: list[str]) -> str:
    """The question as asked, its question line marked and bold, then the choices in full when a button cuts them."""
    # Button labels clip past ~40 columns on mobile with no tooltip (#78115). Capped at half the
    # content so the question keeps the rest; every option keeps its line so each button has one to match.
    numbered = numbered_clarify_choices(choices, max_label_cols=40, max_chars=_MESSAGE_LIMIT // 2,
                                        escape=lambda s: re.sub(r"([\\*_~`|<>\[\]])", r"\\\1", s)) if choices else None
    tail = f"\n\n{numbered}" if numbered else ""
    room = _MESSAGE_LIMIT - _FOOTER_ROOM - len(tail) - len("\u2753 ****")
    text = str(question or "").strip()
    if len(text) > room:
        marker = "\n" + t("platform.discord.prompt.truncated_marker")
        text = text[: max(0, room - len(marker))] + marker
    lines = text.split("\n")
    at = _question_line(lines)
    line = lines[at].strip()
    plain = line and "*" not in line and len(line) <= _BOLD_LIMIT and not _NOT_A_PLAIN_LINE.match(line)
    if line.startswith("```"):
        lines.insert(at, "\u2753")  # a fence opens only at the start of its line
    else:
        lines[at] = f"\u2753 **{line}**" if plain else f"\u2753 {line}"
    return "\n".join(lines) + tail


def small(body: str, line: str) -> str:
    """``body`` with ``line`` in Discord's small print under it, within the message limit."""
    line = " ".join(line.split())
    room = _MESSAGE_LIMIT - len(body) - len("\n-# ")
    return f"{body}\n-# {line if len(line) <= room else line[:room - 1] + _ELLIPSIS}"


def build_clarify_choice_view(discord, base, *, unauthorized):
    """Return the ``ClarifyChoiceView`` class on ``base`` (the adapter's shared ``_HermesView``)."""
    class ClarifyChoiceView(base):
        """One button per choice, ``✏️ Other`` and Skip; an open question has Skip alone. A choice or Skip resolves
        the gateway clarify entry at once; ``Other`` flips to text-capture (next message answers).
        Single-use: after the first valid click all buttons disable."""

        def __init__(self, choices: list[str], clarify_id: str, allowed_user_ids: set, allowed_role_ids: Optional[set] = None,
                     asks_dir: Optional[Path] = None, body: str = ""):
            self.choices = list(choices)[:MAX_CHOICES]
            super().__init__(allowed_user_ids, allowed_role_ids,
                             timeout=_read_discord_prompt_timeout() if self.choices else _open_question_timeout())
            self.clarify_id = clarify_id
            self.asks_dir = asks_dir  # where the adapter keeps its questions; who tapped is saved beside them
            self.body = body  # the card's text without its last line, which every edit writes anew
            for index, choice in enumerate(self.choices):
                self._add_button(self._button_label(index, choice), str(index), self._make_choice_callback(index, choice),
                                 discord.ButtonStyle.primary)
            if self.choices:
                self._add_button(t("platform.discord.prompt.other"), "other", self._on_other)
            self._add_button(t("platform.discord.prompt.clarify_skip"), "skip", self._on_skip)

        def _add_button(self, label: str, name: str, callback, style=discord.ButtonStyle.secondary) -> None:
            button = discord.ui.Button(label=_prefix_within_utf16_limit(label, _LABEL_LIMIT), style=style,
                                       custom_id=f"clarify:{self.clarify_id}:{name}")
            button.callback = callback
            self.add_item(button)

        @staticmethod
        def _button_label(index: int, choice: str) -> str:
            """``"N. <choice>"`` within Discord's 80-char (UTF-16) label cap.
            Mobile wraps early, so long choices cut at a word boundary in the trailing half, else a
            soft boundary (``- , . )``, inclusive), else hard."""
            prefix = f"{index + 1}. "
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

        async def _finish(self, interaction: discord.Interaction, key: str, **said: str) -> None:
            """Disable the buttons and say how it ended in place of the hint; fall back to a bare defer."""
            self.resolved = True
            self._disable_all()
            user = getattr(getattr(interaction, "user", None), "display_name", "user")
            try:
                await interaction.response.edit_message(content=small(self.body, t(key, user=user, **said)), view=self)
            except Exception:
                logger.debug("Discord clarify edit_message failed for %s", self.clarify_id, exc_info=True)
                try:
                    await interaction.response.defer()
                except Exception:
                    pass
            finally:
                self.stop()  # answered (or handed to typed text): release the view and its timeout

        async def on_timeout(self) -> None:
            if self.resolved:
                return
            self.resolved = True
            if not self.choices:
                return  # a late reply to an open question still counts, and an edited card would void it
            self._disable_all()
            if self._message:
                try:
                    await self._message.edit(
                        content=small(self.body, t("platform.discord.prompt.expired_footer")), view=self)
                except Exception:
                    logger.debug("[Discord] Could not stamp prompt card", exc_info=True)  # deleted / too old

        async def _resolve_choice(self, interaction: discord.Interaction, index: int, choice: str) -> None:
            """Resolve the clarify with a chosen option."""
            if not await self._may_answer(interaction):
                return
            await self._finish(interaction, "platform.discord.prompt.answered_by", choice=choice)
            # Round-trip the canonical choice text from the entry, not the button label.
            resolved_text: Optional[str] = None
            try:
                from approval.clarify_gateway import get_pending
                entry = get_pending(self.clarify_id)
                if entry and entry.choices and 0 <= index < len(entry.choices):
                    resolved_text = entry.choices[index]
            except Exception:
                resolved_text = None
            if resolved_text is None:
                resolved_text = choice
            elif entry and self.asks_dir:  # before the waiting agent gets the answer
                await ask_buttons.record_tap(
                    self.asks_dir, interaction, ref=self.clarify_id, ask_id=self.clarify_id, number=1,
                    question=entry.question, choice=resolved_text, choice_index=index, session_key=entry.session_key)
            resolved = False
            try:
                from approval.clarify_gateway import resolve_gateway_clarify
                resolved = resolve_gateway_clarify(self.clarify_id, resolved_text)
                logger.info(
                    "Discord clarify button resolved (id=%s, choice_index=%d, user=%s, ok=%s)",
                    self.clarify_id, index, getattr(getattr(interaction, "user", None), "id", "?"), resolved,
                )
                logger.debug("Discord clarify choice text (id=%s): %.100r", self.clarify_id, resolved_text)
            except Exception as exc:
                logger.error("Discord clarify resolve_gateway_clarify failed (id=%s): %s", self.clarify_id, exc)
            if not resolved and self.asks_dir:
                await ask_buttons.void_tap(self.asks_dir, self.clarify_id)

        async def _on_skip(self, interaction: discord.Interaction) -> None:
            """The same as typing "skip". The card changes only when that took: a question he answered by a reply keeps
            the text he replied to."""
            if not await self._may_answer(interaction):
                return
            from approval.clarify_gateway import SKIPPED, resolve_gateway_clarify
            if not resolve_gateway_clarify(self.clarify_id, SKIPPED):
                await interaction.response.send_message(
                    t("platform.discord.prompt.clarify_already_answered"), ephemeral=True)
                return
            logger.info("Discord clarify skipped (id=%s)", self.clarify_id)
            await self._finish(interaction, "platform.discord.prompt.clarify_skipped")

        async def _on_other(self, interaction: discord.Interaction) -> None:
            """Flip the clarify entry into text-capture mode."""
            if not await self._may_answer(interaction):
                return
            # Don't pop: the gateway text-intercept needs the entry until the user types.
            try:
                from approval.clarify_gateway import mark_awaiting_text
                mark_awaiting_text(self.clarify_id)
            except Exception as exc:
                logger.warning("Discord clarify mark_awaiting_text failed (id=%s): %s", self.clarify_id, exc)
            await self._finish(interaction, "platform.discord.prompt.awaiting_typed")

    return ClarifyChoiceView


def _open_question_timeout() -> Optional[float]:
    """Skip works as long as the agent waits for the answer (None: no limit)."""
    from approval.clarify_gateway import get_clarify_timeout
    seconds = get_clarify_timeout()
    return seconds if seconds > 0 else None
