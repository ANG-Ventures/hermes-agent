"""The control-socket ``wake`` answer says ``diverted: true`` only for the request it diverted (t_f428d1c8).

A wake into a session whose Discord home is deleted runs no turn (gateway/dead_home_wake.py). Before
this, ``_deliver_control_wake`` answered ``{"delivered": true}`` either way, so a caller settled a
diversion as a delivered turn. The record line is appended BEFORE the inbox item is filed, and a
failed inbox runs the turn, so the record file cannot tell the two apart. The answer reads the
request's own event: ``diverted: true`` is added (``delivered`` stays ``true`` for old clients) only
when the adapter accepted that event as diverted. Every other answer is unchanged.

All cases go through the real unix control socket, the runner handler and the real Discord adapter
``handle_message`` + ``dead_home_wake.divert``, in a tmp HERMES_HOME. Only the inbox call is faked.
"""

from __future__ import annotations

import asyncio
import sys
import threading

import pytest

from gateway.config import Platform
from gateway.control_socket import GatewayControlServer, wake_gateway_session
from tests.gateway.test_control_socket_wake import RaisingAdapter, _runner, store  # noqa: F401 (fixture)
from tests.gateway.test_discord_dead_home_wake import DEAD, LIVE, _adapter, _records
from gateway import dead_home_wake as dhw

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="unix socket transport")

LEGACY_KEYS = {"delivered", "error", "chat_type", "user_id"}


def _over_socket(tmp_path, runner, calls):
    """Run every ``calls`` kwargs dict as a concurrent client request; answers in call order."""

    async def scenario():
        loop = asyncio.get_running_loop()

        def handler(params):
            return asyncio.run_coroutine_threadsafe(runner._deliver_control_wake(params), loop).result(timeout=20)

        gw = tmp_path / "gw"
        gw.mkdir(exist_ok=True)
        server = GatewayControlServer(home=gw, request_handlers={"wake": handler})
        assert await server.start()
        try:
            return await asyncio.gather(*(
                loop.run_in_executor(None, lambda kw=kw: wake_gateway_session(
                    gw, platform="discord", chat_type="group", timeout=20, **kw))
                for kw in calls))
        finally:
            await server.stop()

    return asyncio.run(scenario())


def _rig(monkeypatch, tmp_path, store):
    # Made up front: the server's bind runs under umask 0o177 (process-wide), and the dead-channel
    # cache's background writer would otherwise sometimes create gateway/ inside that window as 0600.
    (tmp_path / "gateway").mkdir(mode=0o755)
    adapter, sent, turns, filed = _adapter(monkeypatch, tmp_path)
    return _runner(store, adapter), sent, turns, filed


def test_confirmed_diversion_answers_diverted_and_keeps_delivered(monkeypatch, tmp_path, store):
    runner, sent, turns, filed = _rig(monkeypatch, tmp_path, store)
    [res] = _over_socket(tmp_path, runner, [dict(chat_id=DEAD, text="wake a")])
    assert res["delivered"] is True and res["diverted"] is True, res
    assert turns == [] and sent == [] and len(filed) == 1
    assert [r["channel"] for r in _records(tmp_path)] == [DEAD]


def test_ordinary_turn_answer_is_unchanged(monkeypatch, tmp_path, store):
    runner, sent, turns, filed = _rig(monkeypatch, tmp_path, store)
    [res] = _over_socket(tmp_path, runner, [dict(chat_id=LIVE, text="wake b")])
    assert res["delivered"] is True and set(res) == LEGACY_KEYS, res
    assert [t.text for t in turns] == ["wake b"] and filed == []


@pytest.mark.parametrize("inbox", ["none", "raise"])
def test_record_written_then_inbox_failed_runs_turn_and_is_not_diverted(monkeypatch, tmp_path, store, inbox):
    """The record line exists, yet the turn ran: the answer must stay a normal delivery."""
    runner, sent, turns, _ = _rig(monkeypatch, tmp_path, store)

    def _fail(chan, key, now=None):
        if inbox == "raise":
            raise OSError("inbox down")
        return None

    monkeypatch.setattr(dhw, "file_channel_item", _fail)
    [res] = _over_socket(tmp_path, runner, [dict(chat_id=DEAD, text="wake c")])
    assert res["delivered"] is True and set(res) == LEGACY_KEYS, res
    assert [t.text for t in turns] == ["wake c"]
    assert [r["channel"] for r in _records(tmp_path)] == [DEAD]  # appended before the inbox failed


def test_simultaneous_same_channel_calls_each_get_their_own_outcome(monkeypatch, tmp_path, store):
    """Two wakes into the same dead channel at once; the first inbox call fails. Only the request
    whose event was diverted says so; the other ran its turn next to a record and says nothing."""
    runner, sent, turns, _ = _rig(monkeypatch, tmp_path, store)
    lock, seen = threading.Lock(), []
    barrier = threading.Barrier(2, timeout=10)

    def _inbox(chan, key, now=None):
        barrier.wait()  # both requests have appended their record before either inbox returns
        with lock:
            seen.append(chan)
            return None if len(seen) == 1 else "item-2"

    monkeypatch.setattr(dhw, "file_channel_item", _inbox)
    res = _over_socket(tmp_path, runner, [dict(chat_id=DEAD, text="wake d1"), dict(chat_id=DEAD, text="wake d2")])
    ran = [t.text for t in turns]
    assert len(ran) == 1 and len(_records(tmp_path)) == 2, (ran, res)
    by_text = dict(zip(["wake d1", "wake d2"], res))
    assert by_text[ran[0]]["delivered"] is True and set(by_text[ran[0]]) == LEGACY_KEYS
    other = by_text[({"wake d1", "wake d2"} - {ran[0]}).pop()]
    assert other["delivered"] is True and other["diverted"] is True


def test_refusals_and_errors_are_unchanged(monkeypatch, tmp_path, store):
    runner, sent, turns, filed = _rig(monkeypatch, tmp_path, store)
    [refused] = _over_socket(tmp_path, runner, [dict(chat_id=DEAD, text="   ")])
    assert refused == {"delivered": False, "error": "platform, chat_id and text are required"}
    (tmp_path / "e").mkdir()
    [err] = _over_socket(tmp_path / "e", _runner(store, RaisingAdapter()), [dict(chat_id=DEAD, text="wake e")])
    assert err["delivered"] is False and "adapter refused" in err["error"] and "diverted" not in err
    assert turns == [] and filed == [] and _records(tmp_path) == []
