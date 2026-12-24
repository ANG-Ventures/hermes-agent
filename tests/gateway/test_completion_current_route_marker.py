"""A chat's current session stays its own completion target although ``_delegate_from`` rode in on
gateway recovery (t_b9d81184): no subagent created the row, so it is no stale capture."""
import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("keyed", [True, False])
async def test_current_route_with_an_inherited_delegate_marker_is_delivered(tmp_path, monkeypatch, keyed):
    from gateway.config import GatewayConfig, Platform
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource
    from hermes_state import SessionDB

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner = GatewayRunner(GatewayConfig())
    entry = runner.session_store.get_or_create_session(
        SessionSource(platform=Platform.TELEGRAM, chat_id="123", chat_type="dm"))
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db.create_session(entry.session_id, source="telegram", session_key=entry.session_key,
                          model_config={"_delegate_from": "old-subagent-ancestor"})
        key = entry.session_key if keyed else ""
        assert await runner._classify_completion_target(entry.session_id, key) == "deliver"
    finally:
        db.close()
