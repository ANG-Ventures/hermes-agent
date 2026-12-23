"""Raw access to the profile's delegation ledger, for tests that seed or read ``async_delegations`` rows directly."""

import sqlite3
from contextlib import contextmanager

from agent.subagents import background
from hermes_constants import get_hermes_home


def ledger_path():
    return get_hermes_home() / "state.db"


@contextmanager
def ledger_transaction():
    """A connection to the bound profile's ``state.db`` (created through its store when missing); commits on success."""
    with background._ledger() as store:
        store.ready()
    conn = sqlite3.connect(ledger_path(), timeout=10)
    try:
        with conn:
            yield conn
    finally:
        conn.close()
