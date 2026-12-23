"""Tests for slash command prefix matching in HermesCLI.process_command."""
from unittest.mock import MagicMock, patch

import pytest

from cli import HermesCLI
from hermes_cli.commands import COMMAND_REGISTRY


def _make_cli():
    cli_obj = HermesCLI.__new__(HermesCLI)
    cli_obj.config = {}
    cli_obj.console = MagicMock()
    cli_obj.agent = None
    cli_obj.conversation_history = []
    cli_obj.session_id = None
    cli_obj._pending_input = MagicMock()
    return cli_obj


_MESSAGING_ONLY = [f"/{name}" for cmd in COMMAND_REGISTRY if cmd.gateway_only for name in (cmd.name, *cmd.aliases)]


@pytest.mark.parametrize("typed", _MESSAGING_ONLY)
def test_messaging_only_command_says_where_it_runs(typed):
    """A real command the CLI has no handler for is named as a messaging-chat command, not answered
    with a near-miss for a different one (/pause -> "Did you mean /paste?", /restart -> /retry)."""
    cli_obj = _make_cli()
    printed = []
    import cli as cli_mod
    with patch.object(cli_mod, '_cprint', side_effect=printed.append):
        assert cli_obj.process_command(typed) is True
    text = " ".join(printed)
    assert f"{typed} runs in messaging chats" in text, text
    assert "Did you mean" not in text and "Unknown command" not in text, text


class TestSlashCommandPrefixMatching:
    def test_unique_prefix_dispatches_command(self):
        """A prefix matching exactly one built-in dispatches it.

        Parity note (2026-08-08): this used ``/con``, which stopped being unique
        when upstream added ``/context`` alongside ``/config``. ``config`` is NOT
        a prefix of ``context``, so they are unrelated siblings and the CLI
        correctly stays AMBIGUOUS — the same rule that keeps /re from silently
        picking /redo over /reset. Asserting /con still dispatches would demand
        the CLI guess between two unrelated commands. ``/conf`` is the unique
        prefix now, and it exercises the same dispatch path.
        """
        cli_obj = _make_cli()
        with patch.object(cli_obj, 'show_config') as mock_config:
            cli_obj.process_command("/conf")
        mock_config.assert_called_once()

    def test_con_prefix_is_ambiguous_between_config_and_context(self):
        """Regression guard for the /con collision itself."""
        cli_obj = _make_cli()
        with patch("cli._cprint") as mock_cprint:
            cli_obj.process_command("/con")
            printed = " ".join(str(c) for c in mock_cprint.call_args_list)
        assert "Ambiguous" in printed or "Did you mean" in printed

    def test_shortest_match_preferred_over_longer_skill(self):
        """/qui should dispatch to /quit (5 chars) not report ambiguous with /quint-pipeline (15 chars)."""
        cli_obj = _make_cli()
        fake_skill = {"/quint-pipeline": {"name": "Quint Pipeline", "description": "test"}}

        import cli as cli_mod
        with patch.object(cli_mod, '_skill_commands', fake_skill):
            # /quit is caught by the exact "/quit" branch → process_command returns False
            result = cli_obj.process_command("/qui")

        # Returns False because /quit was dispatched (exits chat loop)
        assert result is False
        printed = " ".join(str(c) for c in cli_obj.console.print.call_args_list)
        assert "Ambiguous" not in printed

    def test_tied_shortest_matches_still_ambiguous(self):
        """/re matches many unrelated commands — no single base, stays ambiguous.

        Regression guard (undo/redo half-turn branch): adding /redo made it the
        unique *shortest* /re* command (5 chars). The old "unique shortest match"
        heuristic then silently resolved /re → /redo, swallowing the ambiguity.
        /redo/reset/retry are unrelated siblings (none is a prefix of the others),
        so the prefix must stay ambiguous rather than fire redo on a bare /re.
        """
        cli_obj = _make_cli()
        printed = []
        import cli as cli_mod
        with patch.object(cli_mod, '_cprint', side_effect=lambda t: printed.append(t)):
            cli_obj.process_command("/re")
        combined = " ".join(printed)
        assert "Ambiguous" in combined or "Did you mean" in combined

    def test_shortest_builtin_wins_only_when_prefix_of_siblings(self):
        """/sta → /status: shortest IS a prefix of /statusbar, so it resolves.

        Companion to the /re ambiguity guard: when the shortest built-in match is
        itself a prefix of every other built-in match (the others are extensions of
        one base command), resolve to that base instead of reporting ambiguity.
        """
        cli_obj = _make_cli()
        with patch.object(cli_obj, "_show_session_status") as mock_status:
            result = cli_obj.process_command("/sta")
        assert result is True
        mock_status.assert_called_once_with()

    def test_exact_typed_name_dispatches_over_longer_match(self):
        """/help typed with /help-extra skill installed → exact match wins."""
        cli_obj = _make_cli()
        fake_skill = {"/help-extra": {"name": "Help Extra", "description": ""}}
        import cli as cli_mod
        with patch.object(cli_mod, '_skill_commands', fake_skill), \
             patch.object(cli_obj, 'show_help') as mock_help:
            cli_obj.process_command("/help")
        mock_help.assert_called_once()
        printed = " ".join(str(c) for c in cli_obj.console.print.call_args_list)
        assert "Ambiguous" not in printed
