"""``kanban_identity``: a stated kanban caller identity on a throwaway board (t_f4c584e2).

``hermes kanban create`` refuses a scripted, sessionless create (``kanban: refused create
(script): no home session``; ``kanban_db.create_task(require_home=True)``). Whether a test's
spawned CLI hits that refusal must not depend on the shell running the suite: an agent or
worker shell carries ``HERMES_SESSION_ID``, CI and the off-box lane do not (hermes-agent#1825
read 5/5 locally, 2/5 off-box). This fixture states the identity explicitly instead.

It arms the guard (drops the suite-compat ``HERMES_KANBAN_ALLOW_UNHOMED_CREATE`` escape), sets
``HERMES_SESSION_ID`` (the identity ``--session`` defaults to, per the guard's own message),
and initialises the board in the per-test ``HERMES_HOME``. ``env`` is a copy of the
resulting process env for ``subprocess.run(..., env=...)``.
``scripts/check_kanban_test_identity.py`` fails a test that spawns ``kanban
create|promote|claim`` without this fixture or an explicit ``--parent/--session/--home/--unhomed``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import pytest

KANBAN_TEST_SESSION_ID = "20261010_000000_kanbantest"


@dataclass
class KanbanIdentity:
    home: Path
    session_id: str
    env: dict[str, str] = field(default_factory=dict)


@pytest.fixture
def kanban_identity(monkeypatch) -> KanbanIdentity:
    monkeypatch.delenv("HERMES_KANBAN_ALLOW_UNHOMED_CREATE", raising=False)
    monkeypatch.setenv("HERMES_SESSION_ID", KANBAN_TEST_SESSION_ID)
    from hermes_cli import kanban_db as kb

    kb.init_db()
    return KanbanIdentity(
        home=Path(os.environ["HERMES_HOME"]),
        session_id=KANBAN_TEST_SESSION_ID,
        env=dict(os.environ),
    )


@pytest.fixture
def kanban_pins(monkeypatch) -> None:
    """Opt out of the autouse kanban sandbox for a test of ``HERMES_KANBAN_*`` pin behaviour.

    ``tests/conftest.py`` sets ``HERMES_KANBAN_SANDBOX=1`` for every test (t_65791cd2), which
    ignores every path pin. A test that pins a DB on purpose requests this fixture; the
    live-root refusal (``PYTEST_CURRENT_TEST``) still stops any pin that reaches the real board.
    """
    monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — the opt-out fixture itself


@pytest.fixture
def execution_from_env(monkeypatch) -> None:
    """The process is what ``HERMES_KANBAN_*`` says at each question, as if it had been started with it.

    A real process enters its execution once, at boot, from the variables it was started with. A test that plays a
    worker sets those variables later, in the running test process, so the boot is repeated at each question. Work
    entered on top (a delegate child, a cron job, a turn) is left as it was entered.
    """
    from agent import execution

    entered = execution.current

    def current() -> execution.Execution:
        return entered() if execution._ENTERED.get() else execution.from_process_env()

    monkeypatch.setattr(execution, "current", current)


@pytest.fixture(autouse=True)
def isolate_process_execution(monkeypatch) -> None:
    """Put back what this process is. A test that runs a worker's entry point enters that card for the process's
    whole life, and the next test would run under it."""
    from agent import execution

    monkeypatch.setattr(execution, "_PROCESS", execution._PROCESS)
