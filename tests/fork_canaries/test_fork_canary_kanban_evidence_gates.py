"""Fork canary K07: what a refused or reversed kanban transition tells the person who typed it.

The database triggers and ``kanban_db`` checks behind these gates still refuse when a CLI call site is lost, but
the reader then gets one refusal for a whole batch, or no hint of what the verb takes. Already covered elsewhere:
``reopen --to review`` (``tests/hermes_cli/test_kanban_reopen_review_provenance.py``), ``schedule_task``'s own
check (``tests/hermes_cli/test_kanban_schedule_atomic.py``) and ``kanban block``'s close-on refusal
(``tests/hermes_cli/test_kanban_close_on_guard.py``).
RED-proven 2026-12-22 (card t_18be4f4b, lane 05).
"""
from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_close_on_guard as guard
from hermes_cli import kanban_db as kb


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_OWNER_PID"):
        monkeypatch.delenv(var, raising=False)
    kb.init_db()
    return root


def _cli(*argv) -> int:
    """The shell path: the real parser, then the real verb dispatch."""
    top = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(top.add_subparsers(dest="command"))
    return kc.kanban_command(top.parse_args(["kanban", "--board", "default", *argv]))


# Red if: _cmd_schedule stops checking the wake time per card: one bad card aborts the batch, so the card
# that names its event is never scheduled.
def test_schedule_refuses_the_card_with_no_wake_and_still_schedules_the_other(home, capsys):
    with kb.connect_closing() as conn:
        bare = kb.create_task(conn, title="bare", assignee="builder")
        gated = kb.create_task(conn, title="gated", assignee="builder", body="unblock_when: event:deploy-done")
    assert _cli("schedule", bare, "--ids", gated) == 1
    assert f"cannot schedule {bare}: needs --at, --now, --until or unblock_when: event:<name>" in capsys.readouterr().err
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, bare).status == "ready"
        assert kb.get_task(conn, gated).status == "scheduled"


# Red if: a lifecycle verb's usage error stops printing the verb's schema: the caller learns one missing
# field per attempt.
def test_usage_error_prints_the_whole_verb_schema_then_the_cause(home, capsys):
    with pytest.raises(SystemExit) as exc:
        _cli("complete", "--no-such-flag")
    assert exc.value.code == 2
    err = capsys.readouterr().err
    from hermes_cli.kanban_verb_input import schema_text
    assert schema_text("complete") in err
    assert err.rstrip().splitlines()[-1].startswith("hermes kanban complete: error: ")


# Red if: BOTH close-on checks on the schedule path are lost (_cmd_schedule's own and the one in
# kanban_db._validate_comment_args). Either one alone still refuses with this same text.
def test_schedule_reason_that_reads_as_a_close_gate_is_refused_before_the_park(home, capsys):
    lib = home / "scripts" / "lib"
    lib.mkdir(parents=True)
    (lib / "close_on.py").write_text(
        "import re\nLINE_RE = re.compile(r'^\\s*close-on:\\s*(?P<gate>.*)$', re.M)\n"
        "def parse_release(gate):\n    return {'kind': 'merged'} if gate.strip() == 'merged' else None\n")
    (lib / "our_authors.py").write_text("def is_machine(body):\n    return False\n")
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="builder")
    assert _cli("schedule", tid, "bare `close-on: merged` posted above", "--now") != 0
    assert guard.REFUSAL_HINT in capsys.readouterr().err
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == "ready"
        assert kb.list_comments(conn, tid) == []
