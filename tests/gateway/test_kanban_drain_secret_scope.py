"""The 5 s kanban delegation drain opens the board under the served profile's own secrets (t_177f7a26).

Opening the board reads ``config.yaml`` for the journal mode. Under an empty secret scope on a multiplexing process
each ``${env:NAME}`` in it missed, so every pass logged "NAME is not set" for keys the profile's ``.env`` holds.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from agent import secret_scope as ss
from gateway.run_notifications import GatewayNotificationsMixin
from hermes_cli import kanban_db as kb
from hermes_cli.config import load_config_readonly
from hermes_cli.env_loader import load_hermes_dotenv
from hermes_cli.kanban_delegations_board import DELEGATIONS_BOARD

_CONFIG = "stt:\n  openai:\n    api_key: ${env:RIG_VOICE_KEY}\n"


def _profile(home: Path, key: str) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(_CONFIG, encoding="utf-8")
    (home / ".env").write_text(f"RIG_VOICE_KEY={key}\n", encoding="utf-8")
    return home


@pytest.mark.parametrize("served", ["launch", "secondary"])
def test_drain_resolves_the_served_profiles_config_refs(monkeypatch, tmp_path, caplog, served):
    """RED-PROVABLE: pass ``{}`` as the drain's secret scope again: every pass logs the ref as not set."""
    launch = _profile(tmp_path / ".hermes", "launch-key")
    secondary = _profile(launch / "profiles" / "beta", "beta-key")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(launch))
    monkeypatch.setenv("RIG_VOICE_KEY", "launch-key")  # restored after the test; load_hermes_dotenv republishes it
    load_hermes_dotenv()
    kb.create_board(DELEGATIONS_BOARD)
    home, key = {"launch": (launch, "launch-key"), "secondary": (secondary, "beta-key")}[served]

    seen: list[object] = []
    from tools import async_delegation_kanban as adk
    real = adk.drain_profile

    def _drain(profile_home, boot_id):
        counts = real(profile_home, boot_id)
        seen.append(load_config_readonly()["stt"]["openai"]["api_key"])
        return counts

    monkeypatch.setattr(adk, "drain_profile", _drain)

    class Gateway(GatewayNotificationsMixin):
        _served_profile_homes = {served: home}

        def _current_boot_id(self):
            return "200:2.0"

    ss.set_multiplex_active(True)
    try:
        with caplog.at_level(logging.WARNING):
            for _ in range(3):
                Gateway()._drain_kanban_delegation_cards()
    finally:
        ss.set_multiplex_active(False)

    assert [r.getMessage() for r in caplog.records if "is not set" in r.getMessage()] == []
    assert seen == [key] * 3
    assert ss.current_secret_scope() is None
