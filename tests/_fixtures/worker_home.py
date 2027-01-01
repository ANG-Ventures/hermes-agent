"""Which inherited HERMES_HOME is a pool worker's live home (used by tests/conftest.py at import)."""

from pathlib import Path

import hermes_state_roots
from hermes_constants import _expand_hermes_home


def inherited_home_path(value: str) -> Path:
    """An inherited HERMES_HOME as the runtime resolves it (strip, $VARS, ~), resolved.

    Same steps as ``hermes_constants.get_process_hermes_home``, so ``'$HOME/.hermes-worker'``
    or ``' ~/.hermes '`` is judged by the home the gateway would actually write to.
    """
    return _expand_hermes_home(value.strip()).resolve()


def pool_worker_root() -> Path:
    """``<account home>/.hermes-worker``, resolved: everything a pool worker keeps on its host."""
    try:
        home = hermes_state_roots.account_home()
    except Exception:
        home = None
    # No account home: never fall back to "custom", that would let tests write the worker home again.
    return ((home or Path.home()) / ".hermes-worker").resolve()


def is_pool_worker_home(value: str) -> bool:
    """True for a pool worker's live home: ``<account home>/.hermes-worker`` or any path under it.

    Pool-host workers run with HERMES_HOME set to that root (owner-worker-setup.sh) or to a
    per-run home inside it (``runs/<run>/profiles/<name>``), so pytest inherited it as a
    "custom" home and wrote the worker's real gateway_state.json (a CI host, t_207f9afc). It is a
    real home: sandbox it. It is still guarded as a pre-sandbox custom root in tests/conftest.py (kanban,
    state.db, file I/O).
    """
    if not value.strip():
        return False
    try:
        return inherited_home_path(value).is_relative_to(pool_worker_root())
    except Exception:
        return False
