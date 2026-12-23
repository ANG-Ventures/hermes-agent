"""Fork canary G22: the reply a person reads carries the runtime footer, with honest figures.

``tests/gateway/test_footer_consumer_*.py`` call ``_hmwa_runtime_footer_line`` directly, so they stay green when
the turn path (gateway/run_turn.py) stops calling it and every footer disappears. These run whole turns and read
the sent messages.

RED-proven 2026-12-22 (card t_a0af515e): the method returning "", its call in the turn removed, the raw
``last_prompt_tokens`` passed as the context figure, the message-count kwargs dropped, and the trailing footer
send of a streamed turn removed. Card t_dffa5ef9: the streamed body sent again with the footer, and a message count
that is always 0.
"""

import re

import pytest

from tests.fork_canaries._gateway_turn_rig import GatewayBoot

RAW_PRE_COMPACTION = 405_000


def _boot(monkeypatch, home, **agent_result):
    (home / "config.yaml").write_text(
        "display:\n  runtime_footer:\n    enabled: true\n    fields: [model, context_full, messages]\n"
        "compression:\n  enabled: true\n  hygiene_hard_message_limit: 400\n", encoding="utf-8")
    return GatewayBoot(monkeypatch, home, {
        "model": "canary-model", "provider": "canary", "context_length": 1_000_000,
        "last_prompt_tokens": RAW_PRE_COMPACTION, **agent_result})


def _message_count(footer):
    match = re.search(r"(?<!\d)(\d+)/400msgs", footer)
    return int(match[1]) if match else None


@pytest.mark.asyncio
async def test_reply_ends_with_the_post_compaction_figure_and_message_count(monkeypatch, tmp_path):
    boot = _boot(monkeypatch, tmp_path, context_tokens_display=95_100, context_tokens_estimated=True)
    await boot.deliver("hi", message_id="1")
    body, _, footer = boot.replies[-1].rpartition("\n\n")
    assert "answer to" in body and "canary-model" in footer, f"the reply lost its footer: {boot.replies}"
    assert "~95.1k/1M" in footer, f"not the post-compaction context figure: {footer!r}"
    assert _message_count(footer) == 0, f"the message count is missing: {footer!r}"

    # The count is taken before the turn's own rows are written, so the second reply counts the first exchange.
    await boot.deliver("again", message_id="2")
    footer = boot.replies[-1].rpartition("\n\n")[2]
    assert (_message_count(footer) or 0) >= 2, f"the message count does not follow the conversation: {footer!r}"


@pytest.mark.asyncio
async def test_unknown_context_is_left_out_not_shown_as_minus_one(monkeypatch, tmp_path):
    boot = _boot(monkeypatch, tmp_path, context_tokens_display=-1)
    await boot.deliver("hi", message_id="1")
    footer = boot.replies[-1].rpartition("\n\n")[2]
    assert "/400msgs" in footer, f"the reply lost its footer: {boot.replies}"
    assert "-1" not in footer and "405" not in footer and "/1M" not in footer, footer


@pytest.mark.asyncio
async def test_streamed_reply_gets_the_footer_as_its_own_message(monkeypatch, tmp_path):
    boot = _boot(monkeypatch, tmp_path, context_tokens_display=95_100, already_sent=True)
    await boot.deliver("hi", message_id="1")
    assert len(boot.replies) == 1 and "95.1k/1M" in boot.replies[0], (
        f"a streamed turn must send only the trailing footer: {boot.replies}")
    assert "answer to" not in boot.replies[0], f"the streamed reply was sent a second time: {boot.replies}"
