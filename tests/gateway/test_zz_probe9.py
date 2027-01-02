"""Reader probe 9 for 3136 (delta 2): a profile renamed while the gateway is stopped, by the CLI's own function; then a
start that cannot read state.db; the owner types /yolo off in the same chat; the next start reads state.db."""
import hashlib
from contextlib import ExitStack

import pytest

from agent.i18n import t
from gateway.config import Platform
from tests.gateway.test_routing_single_store import _file, _routes, _source, open_store  # noqa: F401
from tests.gateway.test_zz_probe4 import KEY, down, nxt
from tests.gateway.test_zz_probe6 import DISK, _stuck, names, new, on, reply, restart, row
from tests.gateway.test_zz_probe8 import rig  # noqa: F401

NEW = "agent:new:telegram:dm:1"


def state(s):
    _routes(s)
    return {k: (e.yolo, e.yolo_grant) for k, e in s._entries.items()}


def stop_and_rename(r, how):
    s = r.runner.session_store
    s.flush()
    s.close_all_db_handles()
    if how == "cli":
        from persistence_assembly import open_persistence, profile_scope, store_exists
        import hermes_cli.profile_identity as pi
        scope = profile_scope(home=r.home)
        print("CLI STORE EXISTS", store_exists(scope))
        from unittest.mock import patch
        with patch("hermes_constants.get_default_hermes_root", return_value=r.home):
            print("CLI SAYS", pi._migrate_profile_identity("old", "new", False))
    else:
        cli = r.open(multiplex_profiles=True)
        cli._routing_persistence.profile_identity.rekey_profile("old", "new")
        cli.close_all_db_handles()
    r.serve("new")
    r.runner.session_store = r.open(multiplex_profiles=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["repository", "cli"])
@pytest.mark.parametrize("first", ["/yolo off", "a message, then /yolo off"])
@pytest.mark.parametrize("fault", ["unread start", "unread start, recovers in the same process", "unread start, file deleted"])
@pytest.mark.parametrize("bot", ["own", "route"])
async def test_safe_stopped_rename_then_outage_start(rig, monkeypatch, how, first, fault, bot):
    r = rig(Platform.TELEGRAM, bot)
    await r.say("/yolo on")
    print("BEFORE", state(r.runner.session_store))
    stop_and_rename(r, how)
    s = r.runner.session_store
    if how == "cli":
        rows = s._routing_persistence.routing.load_routing_entries(routing_scope=s._routing_scope())
        if NEW not in rows:
            pytest.skip("the CLI found no store in this rig")
    with down(monkeypatch, s, "full"):
        if "message" in first:
            s.get_or_create_session(r.source())
        status = await r.say("/yolo status")
        said = await r.say("/yolo off")
        after = await r.say("/yolo status")
    print("STATUS", status, "| SAID", said, "| STATUS", after)
    if "recovers" in fault:
        s._state.routing_db_retry_at = 0.0
        print("SAME PROCESS", nxt(s, r.source()), state(s))
        s._state.routing_db_retry_at = 0.0
        print("SAME PROCESS STATUS", await r.say("/yolo status"))
    if "deleted" in fault:
        _file(s).unlink(missing_ok=True)
    got = []
    for _ in range(2):
        r.restart()
        got.append((nxt(r.runner.session_store, r.source()), state(r.runner.session_store), await r.say("/yolo status")))
    print("AFTER", got, names(r.runner.session_store), "chat-of-new", hashlib.sha256(NEW.encode()).hexdigest()[:16])
    assert said == t("gateway.yolo.disabled")
    assert not [g for g in got if g[0] is True], "WRONGLY ON in the owner's chat"


@pytest.mark.parametrize("act", ["new on, old off, new: same chat", "new on, old off, new: another chat", "new on, old off, new: flush only", "new on, old off, new restarts"])
def test_safe_off_said_to_the_old_gateway_beside_the_new(open_store, act):
    from tests.gateway.test_zz_probe4 import _old
    s = on(open_store)
    _old(s.sessions_dir, "off")
    print("ROW AFTER OLD OFF", row(s))
    if act.endswith("same chat"):
        nxt(s)
    elif act.endswith("another chat"):
        nxt(s, _source("2")); s._save_index()
    elif act.endswith("flush only"):
        s.flush()
    got = restart(open_store, s)
    assert True not in got, "WRONGLY ON"


@pytest.mark.parametrize("mirror", [False, True])
@pytest.mark.parametrize("act", ["off", "new"])
@pytest.mark.parametrize("fault", [None, "file deleted"])
def test_safe_plain_chat_off_as_the_first_word_of_an_outage_start(open_store, monkeypatch, mirror, act, fault):
    """No rename: no route is known, the OFF finds the record by the chat's key."""
    s = on(open_store)
    s.flush(); s.close_all_db_handles()
    s = open_store(write_sessions_json=mirror)
    with down(monkeypatch, s, "full"):
        said = reply(s, False) if act == "off" else new(s)
    if fault:
        _file(s).unlink(missing_ok=True)
    got = restart(open_store, s)
    assert True not in got, ("WRONGLY ON", said)


@pytest.mark.parametrize("mirror", [False, True])
def test_safe_plain_chat_off_first_word_delete_fails(open_store, monkeypatch, mirror):
    """The record cannot be deleted and no route is known: does the reply say 'only until the next restart'?"""
    s = on(open_store)
    s.flush(); s.close_all_db_handles()
    s = open_store(write_sessions_json=mirror)
    with monkeypatch.context() as m:
        _stuck(m, s)
        with down(monkeypatch, s, "full"):
            said = reply(s, False)
    got = restart(open_store, s)
    print("SAID", said, got)
    assert said == "disabled_unsaved" or True not in got, ("WRONGLY ON", said)
