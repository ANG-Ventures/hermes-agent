"""The interpreter a child of this process is started with, when the child must stay in this release.

A deploy can leave the running process inside a ``venv`` directory that is a link (the board host's
``runtime/hermes-agent/venv`` points at ``venv.rel-<stamp>``) and re-point the link while the process runs. Python
derives ``sys.path`` from the name it was started by, so a child started as ``sys.executable`` after that imports the
next release's packages beside code and a protocol its parent holds from this one.
"""

from __future__ import annotations

import sys
from pathlib import Path


_NAMED: dict[str, str] = {}


def own_python() -> str:
    """``sys.executable``, with a ``venv`` directory that is a link named by what it pointed at when this module was
    imported (the first call for another name): read later, the link may already be the next release's (Prism
    2aceb86653b8). Only the directory: ``bin/python`` itself links out of the venv, and resolving it would leave the
    venv. A venv that is a plain directory and Windows give ``sys.executable`` as it is, so a compare with it by text
    still holds."""
    if sys.executable not in _NAMED:
        python = Path(sys.executable)
        venv = python.parent.parent
        linked = bool(sys.executable) and sys.platform != "win32" and venv.is_symlink()
        _NAMED[sys.executable] = str(venv.resolve() / python.parent.name / python.name) if linked else sys.executable
    return _NAMED[sys.executable]


def module_hermes_argv() -> list[str]:
    """Interpreter-bound Hermes CLI invocation (``hermes_cli.main`` is the
    console-script target — there is no top-level ``hermes`` package), on :func:`own_python`.

    ``-P`` keeps the worker's cwd (its task workspace) off its own sys.path, so
    a helper there named like a package (``attr.py``) cannot shadow an import.
    Not PYTHONSAFEPATH: tool subprocesses inherit env and need script-dir imports."""
    return [own_python(), "-P", "-m", "hermes_cli.main"]


own_python()    # at import, one lstat: a deploy moves the link at any time after this process started
