"""The SQLite backend of the contract suites, registered once per SQLite provider name (``SQLITE_BACKENDS``) when the ``persistence.sqlite`` package is importable in this tree. ``sqlite-sessions`` runs with every session in ``state.db``, ``sqlite-sessions-hot`` with every session in a file of its own when a verb starts; there a test fails when a statement was sent to a file that does not own its table or column."""

from __future__ import annotations

import importlib.util
import os
import tempfile
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterator, Sequence
from unittest import mock

from persistence import ProfileScope

# The registered names; a suite that reaches into the SQLite backend's modules asks ``backend_name in SQLITE_BACKENDS``.
# ``sqlite-sessions-hot`` moves every session before every verb, which makes a suite some ten times slower, so it runs on
# request: it is the gate of a change to what a session's file is sent (``persistence/sqlite/_session_router.py``).
HOT_SESSIONS = os.environ.get("HERMES_CONTRACT_HOT_SESSIONS") == "1"
SQLITE_BACKENDS = ("sqlite", "sqlite-sessions", *(("sqlite-sessions-hot",) if HOT_SESSIONS else ()))

if TYPE_CHECKING:
    from tests.contracts._sqlite_seams import ContractSQLiteBackend


def _sqlite_backend_available() -> bool:
    """Whether the SQLite backend package is importable in this tree."""
    try:
        return importlib.util.find_spec("persistence.sqlite") is not None
    except ImportError:
        return False


@contextmanager
def _open_sqlite_backend(scopes: Sequence[ProfileScope], provider: str = "sqlite") -> Iterator[ContractSQLiteBackend]:
    """The SQLite backend over the test scopes, each a profile home under a folder of its own inside the test's HERMES_HOME, so every factory call starts from empty stores; that folder is HERMES_HOME while the backend is open; a profile a suite names beyond the two is served on first open under the same folder, and every handle carries the seeding seams of ``tests/contracts/_sqlite_seams.py``. A ``provider`` other than ``sqlite`` is written to each profile's ``config.yaml`` and must assemble the class those seams extend."""
    from hermes_constants import get_hermes_home
    import persistence_assembly
    from persistence.sqlite import _registry
    from persistence.sqlite._session_router import MISROUTED
    from tests.contracts._sqlite_seams import ContractSQLiteBackend

    hot = provider == "sqlite-sessions-hot"
    provider = provider.removesuffix("-hot")
    root = Path(tempfile.mkdtemp(prefix="sqlite-backend-", dir=get_hermes_home()))
    stores = {}
    # A contract home is a lab home: ``sqlite-sessions`` is refused anywhere else (``require_session_files_lab``).
    lab = mock.patch.dict(os.environ, {"HERMES_SESSION_FILES_LAB": "1"})
    lab.start()
    for scope in scopes:
        home = root / "profiles" / scope.name
        home.mkdir(parents=True, exist_ok=True)
        stores[scope.hermes_home_key] = home / "state.db"
        if provider != "sqlite":
            (home / "config.yaml").write_text(f"persistence:\n  provider: {provider}\n", encoding="utf-8")
            configured = persistence_assembly._provider_for_home(home)
            assembled = persistence_assembly._assemble(configured, {})
            assembled.close()
            assert configured == provider and type(assembled) in ContractSQLiteBackend.__mro__
    # The backend's folder is the Hermes root while it is open: the store derives its owner profile from its path under that root, as the reference derives it from its own.
    previous = os.environ.get("HERMES_HOME")
    os.environ["HERMES_HOME"] = str(root)
    backend = ContractSQLiteBackend(stores, root=root, session_files=provider == "sqlite-sessions", every_session_hot=hot)
    MISROUTED.clear()
    try:
        yield backend
        assert MISROUTED == [], "a session's file was sent what it does not own"
    finally:
        backend.close()
        _registry.close_all()
        lab.stop()
        if previous is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = previous


def register(register_backend: Callable[..., None], scopes: Sequence[ProfileScope]) -> None:
    """Register each of ``SQLITE_BACKENDS`` over ``scopes`` when the backend package is importable."""
    if _sqlite_backend_available():
        for provider in SQLITE_BACKENDS:
            register_backend(provider, partial(_open_sqlite_backend, tuple(scopes), provider))
