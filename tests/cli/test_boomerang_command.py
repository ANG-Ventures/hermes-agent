"""Phase 3 of the /boomerang spec: the native CommandDef.

Verifies /boomerang resolves, surfaces in the gateway picker with an arg field,
and is not cli_only.
"""
from hermes_cli.commands import resolve_command


class TestBoomerangCommandDef:
    def test_boomerang_resolves(self):
        d = resolve_command("boomerang")
        assert d is not None
        assert d.name == "boomerang"

    def test_has_task_arg_hint_for_discord_picker(self):
        d = resolve_command("boomerang")
        assert d.args_hint == "<task>"

    def test_is_gateway_visible_not_cli_only(self):
        d = resolve_command("boomerang")
        assert not getattr(d, "cli_only", False)


# ── Boomerang v2 P4: entry-point mode flags (docs/boomerang-v2/README.md §1) ──

import asyncio

import pytest

from hermes_cli.boomerang_command import parse_boomerang_args


class TestBoomerangModeFlags:
    def test_default_is_fork(self):
        assert parse_boomerang_args("fix the flaky test") == ("fork", "fix the flaky test")

    def test_summary_flag_is_refused_with_one_line_naming_the_replacement(self):
        """t_cbd87e59 (ruled 2026-12-09 07:33): the history fold is deleted; --summary is refused."""
        with pytest.raises(ValueError) as exc:
            parse_boomerang_args("--summary fix it")
        msg = str(exc.value)
        assert "\n" not in msg and "removed" in msg and "/boomerang <task>" in msg

    def test_branch_is_fork_alias(self):
        assert parse_boomerang_args("--branch fix it") == parse_boomerang_args("--fork fix it") == ("fork", "fix it")

    def test_flag_only_after_leading_position_is_task_text(self):
        assert parse_boomerang_args("explain --summary flags") == ("fork", "explain --summary flags")

    @pytest.mark.parametrize("sep", ["\t", "\n", " \t"])
    def test_summary_flag_followed_by_any_whitespace_is_refused(self, sep):
        """r1 C (F85 finding 3): a tab or newline after --summary is refused like the space form."""
        with pytest.raises(ValueError):
            parse_boomerang_args(f"--summary{sep}fix it")

    def test_summary_flag_refused_anywhere_in_the_leading_flags(self):
        with pytest.raises(ValueError):
            parse_boomerang_args("--fork --summary x")

    def test_description_fits_platform_menu_cap(self):
        assert len(resolve_command("boomerang").description) <= 100


class _Event:
    def __init__(self, args):
        self._args = args
        self.text = f"/boomerang {args}"

    def get_command_args(self):
        return self._args


def _gateway_rewrite(args, monkeypatch):
    """Drive the real gateway handler (the inline seed is the only seed, t_c0d70ff1)."""
    from gateway.run_inbound import GatewayInboundMixin
    ev = _Event(args)
    handled, reply = asyncio.run(GatewayInboundMixin._hm_cmd_boomerang(None, ev, None, "k"))
    return handled, reply, ev.text


class TestGatewayBoomerangSeed:
    @pytest.mark.parametrize("args,mode", [
        ("do x", "fork"), ("--fork do x", "fork"), ("--branch do x", "fork"),
    ])
    def test_seed_carries_inherit_mode(self, args, mode, monkeypatch):
        handled, reply, text = _gateway_rewrite(args, monkeypatch)
        assert (handled, reply) == (False, None)
        assert f'inherit_mode="{mode}"' in text
        assert "do x" in text and "--" not in text.split("do x")[0]

    def test_flag_without_task_shows_usage(self, monkeypatch):
        handled, reply, _ = _gateway_rewrite("--fork", monkeypatch)
        assert handled and "--fork" in reply

    def test_gateway_refuses_summary_flag(self, monkeypatch):
        handled, reply, _ = _gateway_rewrite("--summary do x", monkeypatch)
        assert handled and "--summary was removed" in reply


# ── t_c0d70ff1 (main's ruling A+2, 2026-12-12 01:50): the inline seed is the only seed ──

from hermes_cli.boomerang_command import build_boomerang_seed

_FORK_REFUSED = ("If delegate_task returns a 'fork refused:' line, report that line and do not dispatch "
                 "this task again without inherit_context; still do anything else this turn asks.")
_GOAL = ("Pass the task as the goal word for word, with anything you worked out this turn; "
         "the fork cannot see this turn.")


class TestInlineSeedSentences:
    def test_seed_carries_the_fork_refused_sentence_word_for_word(self):
        assert _FORK_REFUSED in build_boomerang_seed("fork", "do x")

    def test_seed_carries_the_goal_sentence_word_for_word(self):
        assert _GOAL in build_boomerang_seed("fork", "do x")

    def test_seed_takes_no_skill_hook(self):
        import inspect
        assert list(inspect.signature(build_boomerang_seed).parameters) == ["mode", "task"]

    def test_gateway_seed_is_the_inline_seed(self, monkeypatch):
        _, _, text = _gateway_rewrite("do x", monkeypatch)
        assert text == build_boomerang_seed("fork", "do x")
