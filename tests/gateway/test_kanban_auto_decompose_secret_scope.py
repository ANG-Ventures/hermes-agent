"""Auto-decompose tick under multiplex.

Regression for #107955 / #57837: the tick runs off-turn in a fresh Context, so
``get_secret`` fails closed unless the tick installs the launch profile's scope.
Drives the gateway's real ``_auto_decompose_tick`` closure (the only copy since S7 D4
deleted the dead ``_KanbanDispatcher.auto_decompose_tick``).
"""

from __future__ import annotations

import pytest

from agent import secret_scope as ss

from tests.gateway.test_kanban_auto_decompose_board_scope import _one_decompose_iteration, loop  # noqa: F401


@pytest.mark.asyncio
async def test_auto_decompose_tick_reads_launch_profile_secrets_under_multiplex(loop):  # noqa: F811
    (loop.home / ".env").write_text("ANTHROPIC_API_KEY=launch-profile-key\n", encoding="utf-8")
    ss.set_multiplex_active(True)
    try:
        await _one_decompose_iteration(loop)
    finally:
        ss.set_multiplex_active(False)

    assert loop.seen["secret"] == "launch-profile-key"
    assert ss.current_secret_scope() is None


@pytest.mark.asyncio
async def test_dispatch_tick_reads_launch_profile_secrets_under_multiplex(loop, monkeypatch):  # noqa: F811
    """Prism 2fdd805fd54e: the dispatch tick (where a Linear claim builds its transport) runs in a fresh Context
    too; it reads the launch profile's own .env under multiplex, never fails closed."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd

    from tui_gateway import launch_profile_policy as lpp

    def dispatch_once(conn, **kw):
        for key in ("LINEAR_SYNTHETIC_KEY", "LINEAR_SYNTHETIC_ENV_KEY"):
            try:
                loop.seen[key] = ss.get_secret(key)
            except Exception as exc:
                loop.seen[key] = exc
        return kb.DispatchResult()
    monkeypatch.setattr(kbd, "dispatch_once", dispatch_once)
    (loop.home / ".env").write_text("LINEAR_SYNTHETIC_KEY=launch-profile-key\n", encoding="utf-8")
    monkeypatch.setenv("LINEAR_SYNTHETIC_ENV_KEY", "service-env-key")  # 682a80ca3cc0: injected by the service only
    monkeypatch.setattr(lpp, "_snapshot", None)                         # frozen at this activation
    ss.set_multiplex_active(True)
    try:
        await _one_decompose_iteration(loop)
    finally:
        ss.set_multiplex_active(False)

    assert loop.seen["LINEAR_SYNTHETIC_KEY"] == "launch-profile-key"
    assert loop.seen["LINEAR_SYNTHETIC_ENV_KEY"] == "service-env-key"
    assert ss.current_secret_scope() is None
