"""``terminal.command_wrapper``: an operator's own program in front of every host command a model starts.

Argv contract: ``<wrapper...> <kind> <text> <argv...>``. ``kind`` is ``login`` (the session's first shell), ``command``,
``background`` (pipe or PTY) or ``kernel`` (the execute_code interpreter); ``text`` is the command as the model wrote it, at
most :data:`TEXT_LIMIT` characters and empty when there is none. The wrapper must end by exec'ing ``argv`` in place: pid, process
group, environment and inherited descriptors stay the command's. What it does before that (a sandbox, a record) is its own.

Off by default. A wrapper that is missing or not executable is skipped with one warning, so a deploy that is replacing it
never stops the terminal: this is a hook for a second line of defence, not the approval gate.

A ``${VAR}`` in the administrator's (managed) value reads the process environment, whichever profile runs the command, so a
profile can neither lose that wrapper nor name another program. In a user's value it reads that profile's own.
"""
from __future__ import annotations

import contextvars
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

from hermes_cli.config_effective import load_user_config_effective
from hermes_cli.managed_scope import apply_managed_overlay

logger = logging.getLogger(__name__)

TEXT_LIMIT = 4096
Kind = Literal["login", "command", "background", "kernel"]
_text: ContextVar[str] = ContextVar("hermes_wrapped_command_text", default="")
_warned: set[str] = set()


@contextmanager
def command_text(text: str) -> Iterator[None]:
    """Name the model's command for the shell started inside: the spawn itself only sees the composed script."""
    token = _text.set(text)
    try:
        yield
    finally:
        _text.reset(token)


def wrapper_prefix(kind: Kind, text: str | None = None) -> list[str]:
    """argv prefix for a host command that starts now; ``[]`` without a usable ``terminal.command_wrapper``."""
    try:
        terminal = contextvars.Context().run(apply_managed_overlay, {}).get("terminal")  # no profile scope bound
        if not isinstance(terminal, dict) or "command_wrapper" not in terminal:
            # not load_config(): that also creates the home's folders, and a command must not do that
            terminal = load_user_config_effective(allow_backup=False).get("terminal")
    except Exception as exc:  # as the other terminal settings: an unreadable config never stops a command
        return _skip("config", f"could not be read ({exc})")
    words = terminal.get("command_wrapper") if isinstance(terminal, dict) else None
    if not words:
        return []
    if not isinstance(words, list) or not all(isinstance(w, str) and w for w in words):
        return _skip(repr(words), "is not a list of words")
    program = os.path.expanduser(words[0])
    if not (os.path.isabs(program) and os.path.isfile(program) and os.access(program, os.X_OK)):
        return _skip(program, "is not an executable file with an absolute path")
    shown = (_text.get() if text is None else text).replace("\0", "")
    return [program, *words[1:], kind, shown[:TEXT_LIMIT]]


def _skip(what: str, why: str) -> list[str]:
    if what not in _warned:
        _warned.add(what)
        logger.warning("terminal.command_wrapper %s %s: commands run without it", what, why)
    return []
