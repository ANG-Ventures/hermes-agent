"""Reader probe 10 for 3136 (delta 2): a profile renamed while the gateway is stopped. The profile's folder moves with its
state.db and the CLI's own function re-keys both stores. Then a start that cannot read state.db, where the owner types /yolo off
in the same chat. 'control' says nothing there: its ON must be found again, or the case proves nothing."""
import os
from unittest.mock import patch

import pytest

from agent.i18n import t
from approval.gate import clear_session, is_session_yolo_enabled
from approval.yolo import restore_gateway_yolo
from gateway.config import Platform
from tests.gateway.test_routing_single_store import _file, _routes, open_store  # noqa: F401
from tests.gateway.test_zz_probe4 import down
from tests.gateway.test_zz_probe6 import names, new
from tests.gateway.test_zz_probe8 import rig  # noqa: F401

NEW = "agent:new:telegram:dm:1"


def turn(r):
    """Are approvals skipped in the chat's next real turn?"""
    s = r.runner.session_store
    e = s.get_or_create_session(r.source())
    clear_session(e.session_key)
    restore_gateway_yolo(e.session_key, e.yolo)
    on = is_session_yolo_enabled(e.session_key)
    clear_session(e.session_key)
    return e.session_key, on


def rename(r, live):
    s = r.runner.session_store
    s.flush()
    if live:
        s._routing_persistence.profile_identity.rekey_profile("old", "new")
        s.rekey_profile_routing("old", "new")
        s.flush()
    s.close_all_db_handles()
    os.rename(r.home / "profiles" / "old", r.home / "profiles" / "new")
    import hermes_cli.profile_identity as pi
    with patch("hermes_constants.get_default_hermes_root", return_value=r.home):
        assert pi._migrate_profile_identity("old", "new", False) or True
    r.serve("new")
    r.runner.session_store = r.open(multiplex_profiles=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("bot", ["own", "route"])
@pytest.mark.parametrize("live", [True, False], ids=["renamed live", "renamed while stopped"])
@pytest.mark.parametrize("act", ["control", "/yolo off", "a message, then /yolo off", "a message, then /new"])
@pytest.mark.parametrize("fault", ["readable start", "unread start", "unread start, file deleted", "unread start, same process reads it later"])
async def test_safe_same_chat(rig, monkeypatch, bot, live, act, fault):
    r = rig(Platform.TELEGRAM, bot)
    r.runner.session_store.get_or_create_session(r.source())
    await r.say("/yolo on")
    assert turn(r)[1] is True
    rename(r, live)
    s, said = r.runner.session_store, None

    async def owner():
        nonlocal said
        if "message" in act:
            s.get_or_create_session(r.source())
        print("STATUS BEFORE", await r.say("/yolo status"))
        if act.endswith("off"):
            said = await r.say("/yolo off")
        elif act.endswith("/new"):
            new(s, NEW)
        print("SAID", said, "| STATUS", await r.say("/yolo status"))
    if fault == "readable start":
        await owner()
    else:
        with down(monkeypatch, s, "full"):
            await owner()
    got = []
    if "same process" in fault:
        s._state.routing_db_retry_at = 0.0
        got.append(("same process", turn(r)))
    if "deleted" in fault:
        _file(s).unlink(missing_ok=True)
    for _ in range(2):
        r.restart()
        s = r.runner.session_store
        _routes(s)
        loaded = {k: e.yolo for k, e in s._entries.items()}
        status = await r.say("/yolo status")
        got.append((loaded, status == t("gateway.yolo.status_on"), turn(r)))
    print("AFTER", got, names(s))
    on = [g for g in got if g[-1][1] is True]
    if act == "control":
        assert on, "the ON did not survive the rename: this rig proves nothing"
        return
    assert not on, ("WRONGLY ON", said)
