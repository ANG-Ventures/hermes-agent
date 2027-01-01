"""A command whose stdout reader went away (``hermes kanban show X | head``) stops without a traceback."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.closed_stdout import _reader_gone

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.platforms("linux", "macos")

CHILD = """
import os, sys
from hermes_cli.closed_stdout import ends_quietly_on_closed_stdout
@ends_quietly_on_closed_stdout
def main():
    {body}
main()
"""


def _run_unread(argv, *, stderr=subprocess.PIPE, **env):
    """Run with a stdout whose reader has already gone, the state ``head`` leaves behind. Buffered
    unless ``env`` says otherwise: an inherited PYTHONUNBUFFERED moves the failure into ``print``."""
    env = {"PYTHONUNBUFFERED": "", **env}
    reader, writer = os.pipe()
    os.close(reader)
    try:
        return subprocess.run([sys.executable, *argv], cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT), **env},
                              stdin=subprocess.DEVNULL, stdout=writer, stderr=stderr, text=True, timeout=60)
    finally:
        os.close(writer)


@pytest.mark.parametrize("lines, unbuffered", [(1, ""), (5000, ""), (1, "1")],
                         ids=["found-at-the-final-flush", "found-mid-print", "unbuffered"])
def test_kanban_show_with_no_reader_exits_as_for_sigpipe_without_a_traceback(tmp_path, lines, unbuffered):
    db = tmp_path / "kanban.db"
    with kbc.connect_closing(db_path=db) as conn:
        task = kb.create_task(conn, title="piped", body="a line of the card body\n" * lines)
    result = _run_unread(["-m", "hermes_cli.main", "kanban", "show", task],
                         HERMES_HOME=str(tmp_path), HERMES_KANBAN_DB=str(db), PYTHONUNBUFFERED=unbuffered)
    assert "Traceback" not in result.stderr and "BrokenPipeError" not in result.stderr
    assert result.returncode == 141


def test_version_is_covered_although_it_is_answered_before_main(tmp_path):
    result = _run_unread(["-m", "hermes_cli.main", "--version"], HERMES_HOME=str(tmp_path))
    assert (result.returncode, result.stderr) == (141, "")


@pytest.mark.parametrize("body, status", [
    ("print('x'); sys.exit(3)", 3),  # the command's own failure is kept
    ("print('x'); sys.exit(0)", 141),
    ("pass", 0),  # nothing was written, so nothing was lost
])
def test_the_status_of_a_command_that_ends_with_its_output_unread(body, status):
    result = _run_unread(["-c", CHILD.format(body=body)])
    assert (result.returncode, result.stderr) == (status, "")


def test_stderr_on_the_same_closed_pipe_does_not_change_the_status():
    result = _run_unread(["-c", CHILD.format(body="print('x', file=sys.stderr)")], stderr=subprocess.STDOUT)
    assert result.returncode == 141


def test_only_a_pipe_whose_reader_closed_counts_as_gone():
    reader, writer = os.pipe()
    with os.fdopen(writer, "w") as stream:
        try:
            assert not _reader_gone(stream)  # writable, which poll reports as an event too
        finally:
            os.close(reader)
        assert _reader_gone(stream)


def test_another_broken_pipe_is_still_reported_while_stdout_has_its_reader():
    body = "r, w = os.pipe(); os.close(r); os.write(w, b'x')"
    result = subprocess.run([sys.executable, "-c", CHILD.format(body=body)], cwd=ROOT, capture_output=True, text=True,
                            env={**os.environ, "PYTHONPATH": str(ROOT)}, stdin=subprocess.DEVNULL, timeout=60)
    assert result.returncode == 1 and "BrokenPipeError" in result.stderr
