"""What every command does when the reader of its stdout goes away (``hermes kanban show X | head``):
stop without a traceback, with the status a shell reports for a command SIGPIPE ended.

SIGPIPE itself stays ignored: at its default it would also kill a process whose gateway socket or
child's stdin closed, and skip ``atexit``."""

from __future__ import annotations

import functools
import os
import select
import sys

SIGPIPE_STATUS = 141  # 128 + SIGPIPE; the signal module has no SIGPIPE on Windows


def ends_quietly_on_closed_stdout(entry):
    """Wrap the CLI entry point."""
    @functools.wraps(entry)
    def run():
        try:
            result = entry()
        except BrokenPipeError:
            if not _reader_gone(sys.stdout):  # another pipe broke: a socket, a child's stdin
                raise
        except SystemExit as stop:
            if not _output_unread():
                raise
            if stop.code:  # the command's own failure says more than the closed pipe
                _mute()
                raise
        else:
            if not _output_unread():
                return result
        _mute()
        sys.exit(SIGPIPE_STATUS)
    return run


def _reader_gone(stream) -> bool:
    if stream is None or not hasattr(select, "poll"):  # no poll on Windows
        return False
    try:
        poller = select.poll()
        poller.register(stream.fileno(), select.POLLOUT)  # macOS reports nothing for an empty mask
        return any(events & (select.POLLERR | select.POLLHUP) for _, events in poller.poll(0))
    except (OSError, ValueError):  # closed, or not backed by a descriptor
        return False


def _output_unread() -> bool:
    """Short output is still buffered when the command returns: writing it is what finds the closed
    pipe. Any other failure is left for the interpreter's own flush to report."""
    try:
        if sys.stdout is not None:
            sys.stdout.flush()
    except BrokenPipeError:
        return _reader_gone(sys.stdout)
    except (OSError, ValueError):
        pass
    return False


def _mute() -> None:
    """Send what is still buffered to the null device, or the interpreter's flush at exit reports it
    and turns the status into 120. Stderr too when it shares the pipe (``2>&1 | head``)."""
    null = os.open(os.devnull, os.O_WRONLY)
    for stream in (sys.stdout, sys.stderr):
        if _reader_gone(stream):
            os.dup2(null, stream.fileno())
    os.close(null)
