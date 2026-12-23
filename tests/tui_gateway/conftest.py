"""tui_gateway test fixtures.

Several files here import ``tui_gateway.server`` inside a ``patch.dict("sys.modules", {"hermes_constants":
MagicMock(...)})`` window so the module binds a fixed home. The server's import graph reaches
``agent.process_bootstrap`` → ``hermes_bootstrap``, which is process boot: PM dependency activation reads
the real install root through ``hermes_constants`` and exits the process when that is a MagicMock.
Importing it once here, before any window opens, keeps boot out of the mocked import.

The SQLite backend is loaded whole here for the same window: ``patch.dict`` restores ``sys.modules`` on exit,
dropping every module first imported inside it. When the store's repository modules (``register_repository`` at
import) and the registry in ``persistence.sqlite._backend`` land in different generations, the next import of a
dropped repository module (``hosted_rooms`` imports ``hosted_room_attachments`` lazily) registers into a registry
that still holds it: ``sqlite repository 'hosted_room_attachments' already registered`` in a later file of the
same pooled worker.

Shared isolation for the ``tui_gateway.server`` RPC method table
--------------------------------------------------------------

``tui_gateway/server.py`` builds its route table ONCE, at import time, via the
``@method("route")`` decorator writing into the module-level ``_methods`` dict.
Production never mutates ``_methods`` again after import — every runtime lookup
(``handle_request``, ``dispatch``, ``tui_gateway/compute_host.py``) is
read-only. The dict is effectively immutable module state for the life of the
process.

Several tests in this directory install fake handlers into that table to drive
``dispatch()``'s pool-vs-inline routing (``session.compress``,
``complete.path``/``complete.slash`` in ``test_protocol.py``;
``session.list``/``pet.info``/``prompt.submit`` in
``test_inline_rpc_gil_starvation.py``). Because the table is module state and
the per-file ``server`` fixtures deliberately do NOT reload the module (a
reload re-registers the module's atexit hooks and races the stderr buffer at
interpreter shutdown), an unscoped stub LEAKS for the rest of the pytest
process: every later test that exercises the real route gets the stub.

That is a pure test-isolation defect — ``server.py`` itself has no cross-file
state leak here — but it is invisible until a later file happens to depend on a
clobbered route, at which point it surfaces only under full-directory ordering.

Two layers of defence:

1. Every stubbing site uses ``monkeypatch.setitem(server._methods, ...)``, so
   the stub is unwound by pytest at test teardown by construction.
2. This autouse belt-and-braces fixture snapshots the table around each test
   and repairs it if anything still escapes.

The fixture must NOT import ``tui_gateway.server`` itself. Several ``server``
fixtures here import it under ``patch.dict("sys.modules", {...})`` that stubs
``hermes_constants``/``hermes_state``; an eager conftest import would win the
race and change what the whole directory sees (it makes
``agent.pet.store.pets_dir()`` bind a real ``get_hermes_home``, etc.). Read
``sys.modules`` instead and no-op until something else has done the import.
"""

import sys

import pytest

import hermes_bootstrap
import persistence.sqlite

import sys
import threading
import uuid
import time

from types import SimpleNamespace

import pytest

from tests.waiting import DEFAULT_TIMEOUT

# The package's first public-name read imports every repository module.
_SQLITE_BACKEND = persistence.sqlite.SQLiteBackend


_PRISTINE: dict = {}


@pytest.fixture(autouse=True)
def _restore_server_method_table():
    """Repair ``tui_gateway.server._methods`` if a test leaked a stub route."""

    def _table():
        module = sys.modules.get("tui_gateway.server")
        return getattr(module, "_methods", None) if module is not None else None

    table = _table()
    if table is not None and not _PRISTINE:
        _PRISTINE.update(table)
    try:
        yield
    finally:
        table = _table()
        if table is not None and not _PRISTINE:
            _PRISTINE.update(table)
        elif table is not None and table != _PRISTINE:
            table.clear()
            table.update(_PRISTINE)


_TURN_WORKER_PREFIXES = ("prompt-submit-", "prompt-turn-")


@pytest.fixture(autouse=True)
def _reopen_full_duplex_mic():
    """A test that drives ``_shutdown_sessions`` closes the one-way full-duplex mic fence; lower it after."""
    yield
    if (srv := sys.modules.get("tui_gateway.server")) is not None:
        srv._fd_closed = False


@pytest.fixture(autouse=True)
def _join_leaked_turn_workers(monkeypatch):
    """Join the turn workers a test's prompt.submit started, before its patches undo.

    prompt.submit returns while its worker (``prompt-submit-<sid>``, which then
    starts ``prompt-turn-<sid>``) is still running. Unjoined, a worker finishes
    in a LATER test and emits message.start/complete through that test's
    patched ``_emit`` (seen as a stray ``row-id-trunc-sid`` message.complete in
    test_notification_poller_live_loop_requeues_foreign_completion_for_owner
    under load). Depending on ``monkeypatch`` makes this teardown run first, so
    the worker ends against the fakes of the test that started it.
    """
    # A worker wedged by an earlier test is that test's failure, not every later test's.
    inherited = set(threading.enumerate())
    yield

    def own_workers():
        return [
            t
            for t in threading.enumerate()
            if t not in inherited and t.name.startswith(_TURN_WORKER_PREFIXES) and t.is_alive()
        ]

    deadline = time.monotonic() + DEFAULT_TIMEOUT
    while workers := own_workers():
        for thread in workers:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if time.monotonic() >= deadline and (still := own_workers()):
            pytest.fail(f"turn workers still running at teardown: {[t.name for t in still]}")


@pytest.fixture
def reload_session(monkeypatch):
    """A TUI session whose agent started before the fake MCP server was configured (``reload_mcp_fixtures``)."""
    from run_agent import AIAgent
    from tests.tools.mcp.fixtures.fake_mcp_server import RunningFakeHttpMcpServer
    from tests.tools.mcp.fixtures.runtime import reset_mcp_state
    from tests.tui_gateway.reload_mcp_fixtures import RecordingWorker, write_config
    from hermes_constants import get_hermes_home
    from tui_gateway import server

    # The gateway binds its launch home at import; this test's isolated home is the launch home here.
    monkeypatch.setattr(server, "_hermes_home", get_hermes_home())
    with reset_mcp_state(), RunningFakeHttpMcpServer() as srv:
        write_config(servers={})
        sid = f"sid-{uuid.uuid4().hex[:8]}"
        agent = AIAgent(
            model="test-model", api_key="test-key", base_url="https://example.invalid/v1", quiet_mode=True,
            skip_context_files=True, skip_memory=True, skip_background_review=True, save_trajectories=False,
            platform="tui", session_id=sid,
        )
        worker = RecordingWorker()
        monkeypatch.setitem(server._sessions, sid, {
            "agent": agent, "session_key": sid, "history": [], "history_lock": threading.Lock(),
            "running": False, "slash_worker": worker})
        yield SimpleNamespace(sid=sid, agent=agent, worker=worker, srv=srv,
                              servers={"fake": {"url": srv.url, "trust": "full"}})
        agent.close()
