"""A sudo stdin check that stops before reading the whole command is not a pass.

When the check runs out of its step budget and its fallback finds nothing, only a person may approve
the command: not the smart-approval guardian, not mode=off. Command strings are only passed to the
guards, never run.
"""
from unittest.mock import MagicMock

import pytest

from approval import context as approval_context
from approval import gate as approval
from approval import smart as approval_smart
from approval.detection import parser_budget, sudo_stdin
from approval.detection.patterns import detect_hardline_command, hardline_scan_incomplete
from approval.gate import check_all_command_guards

SESSION = "sudo-scan-incomplete"
ENV_SPLIT = r"env -S 'sudo\_-S\_id'"
ESCAPED = r"sudo \-S id"
UNREAD = pytest.mark.parametrize("command", [ENV_SPLIT, ESCAPED], ids=["env-split", "escaped"])


@pytest.fixture
def guardian(monkeypatch):
    """Interactive CLI with no SUDO_PASSWORD; the guardian would approve anything it is asked."""
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", False)
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")
    monkeypatch.setenv("HERMES_SESSION_KEY", SESSION)
    for name in ("SUDO_PASSWORD", "HERMES_GATEWAY_SESSION", "HERMES_EXEC_ASK", "HERMES_YOLO_MODE", "HERMES_CRON_SESSION"):
        monkeypatch.delenv(name, raising=False)
    mock = MagicMock(return_value="approve")
    monkeypatch.setattr(approval_smart, "_smart_approve", mock)
    monkeypatch.setattr(parser_budget, "_scans", {})
    token = approval_context.set_current_session_key(SESSION)
    approval.clear_session(SESSION)
    yield mock
    approval.clear_session(SESSION)
    approval_context.reset_current_session_key(token)


@pytest.fixture
def sudo_check_runs_out(monkeypatch):
    def _spent(_command):
        raise parser_budget.ParserBudgetExceeded

    monkeypatch.setattr(sudo_stdin, "_scan", _spent)


def _guard(monkeypatch, mode, command, answer="deny"):
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: mode)
    person = MagicMock(return_value=answer)
    return check_all_command_guards(command, "local", approval_callback=person), person


@UNREAD
@pytest.mark.parametrize("mode", ["manual", "smart"])
def test_a_person_decides_an_unfinished_sudo_check(mode, command, guardian, sudo_check_runs_out, monkeypatch):
    result, person = _guard(monkeypatch, mode, command)
    assert result["approved"] is False
    person.assert_called_once()
    assert person.call_args.kwargs.get("allow_session") is False
    guardian.assert_not_called()
    result, person = _guard(monkeypatch, mode, command, answer="once")
    assert result["approved"] is True and result.get("user_approved") is True


@UNREAD
def test_mode_off_refuses_an_unfinished_sudo_check(command, guardian, sudo_check_runs_out, monkeypatch):
    result, person = _guard(monkeypatch, "off", command)
    assert result["approved"] is False and "too long or complex" in result["message"]
    person.assert_not_called()
    guardian.assert_not_called()


def test_padding_that_only_the_sudo_check_cannot_finish_goes_to_a_person(guardian, monkeypatch):
    """The real budget: the hardline scan reads all of it, the sudo check runs out."""
    command = "\n".join(['v=$(grep -o "[^\\"]*" f)'] * 440 + [ENV_SPLIT])
    assert detect_hardline_command(command) == (False, None)
    assert parser_budget.recorded_scan(command) is True
    result, person = _guard(monkeypatch, "smart", command)
    assert parser_budget.recorded_scan(command, "sudo") is False
    assert result["approved"] is False
    person.assert_called_once()
    guardian.assert_not_called()


def test_a_configured_sudo_password_keeps_the_check_off(guardian, sudo_check_runs_out, monkeypatch):
    monkeypatch.setenv("SUDO_PASSWORD", "x")
    assert not hardline_scan_incomplete(ENV_SPLIT)


def test_a_finished_sudo_check_changes_nothing(guardian, monkeypatch):
    result, person = _guard(monkeypatch, "smart", 'echo "$(date)"')
    assert result["approved"] is True
    person.assert_not_called()
    guardian.assert_not_called()
