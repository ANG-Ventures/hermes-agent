"""The CLI's session store is the gateway's, never a state.db writer in the CLI process.

Main acquired ``hermes_state_registry`` (a writer handle) at startup. Rewired, the gateway is the
single writer: ``_init_session_store`` builds a ``GatewaySessionStore`` and opens no SessionDB.
"""

from types import SimpleNamespace

from cli import HermesCLI


def test_cli_session_store_is_the_gateway_store_and_opens_no_writer(monkeypatch):
    import hermes_state_registry
    from hermes_cli.gateway_session_store import GatewaySessionStore

    constructed = []
    monkeypatch.setattr(hermes_state_registry, "_open_session_db", lambda path: constructed.append(path))
    cli = SimpleNamespace()
    HermesCLI._init_session_store(cli)
    assert isinstance(cli._session_db, GatewaySessionStore) and not cli._session_db_unavailable
    assert constructed == []


def test_kanban_worker_session_store_is_the_registry_handle_goals_reuse(monkeypatch):
    """Fork: a kanban worker writes its own transcript, through the one handle goals/loops/heartbeat acquire
    (a bare ``SessionDB()`` meant a second full open at startup)."""
    import hermes_cli.goals as goals
    import hermes_state_registry

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")
    monkeypatch.setattr(goals, "_DB_CACHE", {})
    constructed = []
    real_open = hermes_state_registry._open_session_db
    monkeypatch.setattr(hermes_state_registry, "_open_session_db",
                        lambda path: constructed.append(path) or real_open(path))
    cli = SimpleNamespace()
    try:
        HermesCLI._init_session_store(cli)
        assert cli._session_db is not None and not cli._session_db_unavailable
        assert goals._get_session_db() is cli._session_db
        assert len(constructed) == 1
    finally:
        hermes_state_registry.close_all()
