"""Fork canary: ``/model <effort>`` changes reasoning effort, not the model (Ace 2026-12-07).

Ace: "Can we make it so /m high or /m low ... low, medium, med, high, xhigh, max ... actually don't change
your model but change the model's reasoning effort levels. It's just a common typo I make."

A bare effort word (or synonym like ``med``) as the WHOLE /model argument, optionally plus ``--global``,
is rewritten to ``/reasoning <level>`` on every surface: gateway (one shared entry covers idle, busy and
Discord interaction passthrough), CLI ``process_command`` and the TUI ``slash.exec`` + live mirror.
A real model id, or an effort word with any other argument, stays a model switch.
"""

from types import SimpleNamespace

import pytest

from gateway.config import Platform
from gateway.platforms.base import MessageEvent, MessageType
from gateway.session import SessionSource
from hermes_constants import (
    effort_level_from_model_args, parse_reasoning_effort, rewrite_model_effort_command,
)


@pytest.mark.parametrize("args, level", [
    ("high", "high"), ("LOW", "low"), ("med", "medium"), ("medium", "medium"), ("mid", "medium"),
    ("xhigh", "xhigh"), ("x-high", "xhigh"), ("max", "max"), ("minimal", "minimal"), ("min", "minimal"),
    ("ultra", "ultra"), ("none", "none"), ("  high  ", "high"), ("high --global", "high --global"),
    # One-letter forms (Ace 2026-12-18: "/r m ... /m h ... xh to xhigh and l to low and n to none").
    ("m", "medium"), ("h", "high"), ("xh", "xhigh"), ("l", "low"), ("n", "none"), ("H", "high"),
    ("mx", "max"), ("MX", "max"),
    ("m --global", "medium --global"),
])
def test_effort_words_become_reasoning_levels(args, level):
    assert effort_level_from_model_args(args) == level


# Red if: a real model switch is ever captured by the rewrite.
@pytest.mark.parametrize("args", [
    "", "opus", "claude-opus-5-5", "gpt-6-astra", "high opus", "opus high", "high --provider x",
    "maxwell", "highest", "show", "off", "--global", "x", "hi", "o3", "h opus", "m --provider x",
])
def test_model_switches_are_untouched(args):
    assert effort_level_from_model_args(args) is None


@pytest.mark.parametrize("cmd, out", [
    ("/m high", "/reasoning high"), ("/model med", "/reasoning medium"), ("/M Max", "/reasoning max"),
    ("/model@apollo_bot low", "/reasoning low"), ("/m xhigh --global", "/reasoning xhigh --global"),
    ("/m h", "/reasoning high"), ("/m mx", "/reasoning max"), ("/m xh", "/reasoning xhigh"), ("/model n", "/reasoning none"),
    ("/m opus", "/m opus"), ("/r high", "/r high"), ("/max", "/max"), ("hello high", "hello high"),
])
def test_whole_command_rewrite(cmd, out):
    assert rewrite_model_effort_command(cmd) == out


def test_reasoning_accepts_med():
    assert parse_reasoning_effort("med") == {"enabled": True, "effort": "medium"}
    assert parse_reasoning_effort("hgih") is None  # still strict on typos


# Red if: "/r m" stops parsing (Discord answered "Unknown argument: `m`", 2026-12-18).
@pytest.mark.parametrize("word, parsed", [
    ("m", {"enabled": True, "effort": "medium"}), ("h", {"enabled": True, "effort": "high"}),
    ("xh", {"enabled": True, "effort": "xhigh"}), ("l", {"enabled": True, "effort": "low"}),
    ("n", {"enabled": False}), ("mx", {"enabled": True, "effort": "max"}),
])
def test_reasoning_accepts_one_letter_levels(word, parsed):
    assert parse_reasoning_effort(word) == parsed


# Red if: the gateway /reasoning handler echoes or saves the shorthand instead of the level word.
@pytest.mark.parametrize("typed, level", [("m", "medium"), ("XH", "xhigh"), ("n", "none")])
def test_gateway_reasoning_reply_and_global_save_use_the_full_word(typed, level):
    from gateway.run import GatewayRunner
    saved, overrides = [], []
    runner = object.__new__(GatewayRunner)
    runner._save_gateway_config_key = lambda key, value: saved.append((key, value)) or True
    runner._set_reasoning_override = lambda key, parsed: overrides.append(parsed)
    reply = runner._apply_reasoning_selection("sk", "discord", typed)
    assert f"`{level}`" in reply and overrides == [parse_reasoning_effort(level)] and saved == []
    runner._apply_reasoning_selection("sk", "discord", typed, persist_global=True)
    assert saved == [("agent.reasoning_effort", level)]


def _event(text):
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=SessionSource(
        platform=Platform.DISCORD, chat_id="c1", user_id="u1"), message_id="m1")


# Red if: the gateway entry stops rewriting (Discord/Telegram /m high switches model again).
def test_gateway_entry_rewrites_event():
    from gateway.run import GatewayRunner
    ev = _event("/m high")
    GatewayRunner._hm_model_effort_typo(ev)
    assert ev.text == "/reasoning high" and ev.get_command() == "reasoning"
    ev = _event("/m opus")
    GatewayRunner._hm_model_effort_typo(ev)
    assert ev.text == "/m opus"


@pytest.mark.asyncio
async def test_gateway_entry_is_wired_into_handle_message():
    """_handle_message rewrites the event before the estop gate (and everything after it) sees it."""
    from gateway.run import GatewayRunner

    class _Seen(Exception):
        pass

    runner = object.__new__(GatewayRunner)
    ev = _event("/m high")

    async def _admit(event):
        return event, event.source, True  # internal: skips the metrics hook

    def _gate(event, source, is_internal):
        raise _Seen(event.text)

    runner._hm_admit_event = _admit
    runner._hm_estop_gate = _gate
    with pytest.raises(_Seen) as seen:
        await runner._handle_message(ev)
    assert str(seen.value) == "/reasoning high"


# Red if: CLI /m high reaches the model switcher.
def test_cli_process_command_redirects_to_reasoning():
    import cli
    seen = []
    fake = SimpleNamespace(
        _slash_handler=lambda name: {"reasoning": ("_r", True), "model": ("_m", True)}.get(name),
        _r=lambda c: seen.append(("reasoning", c)), _m=lambda c: seen.append(("model", c)),
        _pending_resume_sessions=None,
    )
    fake.process_command = lambda c, redispatch=False: cli.HermesCLI.process_command(fake, c, redispatch=redispatch)
    cli.HermesCLI.process_command(fake, "/m high")
    cli.HermesCLI.process_command(fake, "/m opus")
    assert seen == [("reasoning", "/reasoning high"), ("model", "/m opus")]
