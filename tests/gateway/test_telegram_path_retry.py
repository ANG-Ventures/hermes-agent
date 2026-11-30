"""Telegram transport: a single cut handshake must not demote the sticky path (t_0a7ef6ca).

The live gateway logged "Sticky Telegram path <ip> failed; re-walking ..." 85-347 times a day, each
with two or three WARNING lines, while the same address answered again within a second. Two causes:

* the getUpdates pool keeps no idle connection (``max_keepalive_connections=0``, the #87057 rule), so every
  long-poll cycle opens a fresh TCP + TLS handshake and every handshake the peer cut became a path failure;
* the transport demoted the sticky path on the first ``ConnectError`` and logged every attempt.

Contracts asserted here:
1. a handshake cut once, then success: one same-address retry, the path stays sticky, ONE INFO line;
2. repeated cuts on one address: the transport re-walks to the next address, ONE line;
3. every path failing: ONE WARNING line, the last error raised;
4. recovery time runs from the start of the first failed attempt to the start of the attempt that
   succeeded: a long-poll response held past 2 s stays INFO, a connect timeout costing 2 s+ is a WARNING;
5. a ConnectTimeout is not retried on the same address (it already cost connect_timeout);
6. a sticky path whose attempts all fail is cleared, so the next request re-walks IPv4 first (#87015);
7. a cut handshake followed by a non-connect error still writes the one WARNING line before raising.
"""

import asyncio
import logging

import httpx
import pytest

import plugins.platforms.telegram.telegram_network as tnet

_A = "149.154.166.110"
_B = "149.154.167.220"
_LOGGER = tnet.logger.name


class _Clock:
    """Fake ``_monotonic``: only the scripted transport moves it."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class _ScriptedTransport(httpx.AsyncBaseTransport):
    """Per-host list of actions consumed in order; the last action repeats.

    An action is a name or ``(name, seconds)``: the fake clock advances that long before the action
    completes (a held long-poll response, or a connect timeout's own cost).
    """

    def __init__(self, calls, script, clock):
        self.calls = calls
        self.script = script
        self.clock = clock

    async def handle_async_request(self, request):
        host = request.url.host
        self.calls.append(host)
        actions = self.script.get(host, ["ok"])
        action = actions.pop(0) if len(actions) > 1 else actions[0]
        if isinstance(action, tuple):
            action, seconds = action
            self.clock.now += seconds
        if action == "cut":
            raise httpx.ConnectError("")  # what httpx reports when the peer closes mid-handshake
        if action == "timeout":
            raise httpx.ConnectTimeout("")
        if action == "read_timeout":
            raise httpx.ReadTimeout("")
        return httpx.Response(200, request=request, text="ok")

    async def aclose(self):
        pass


def _transport(monkeypatch, script):
    for key in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy",
                "TELEGRAM_PROXY", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
    calls: list = []
    clock = _Clock()
    monkeypatch.setattr(tnet, "_monotonic", clock)
    monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", lambda **kw: _ScriptedTransport(calls, script, clock))
    return tnet.TelegramFallbackTransport([_A, _B]), calls


def _req():
    return httpx.Request("POST", "https://api.telegram.org/botTOKEN/getUpdates")


def _records(caplog):
    return [r for r in caplog.records if r.name == _LOGGER and r.levelno >= logging.INFO]


@pytest.mark.asyncio
async def test_cut_once_then_success_keeps_path_and_logs_one_info(monkeypatch, caplog):
    transport, calls = _transport(monkeypatch, {_A: ["ok", "cut", "ok"]})
    await transport.handle_async_request(_req())  # establishes the sticky path
    assert transport._sticky_ip == _A
    calls.clear()
    caplog.clear()
    caplog.set_level(logging.DEBUG, logger=_LOGGER)

    resp = await transport.handle_async_request(_req())

    assert resp.status_code == 200
    assert calls == [_A, _A], "one same-address retry, no re-walk"
    assert transport._sticky_ip == _A
    records = _records(caplog)
    assert len(records) == 1, [r.getMessage() for r in records]
    assert records[0].levelno == logging.INFO
    assert _A in records[0].getMessage()


@pytest.mark.asyncio
async def test_three_cuts_in_a_row_rewalks_with_one_line(monkeypatch, caplog):
    transport, calls = _transport(monkeypatch, {_A: ["ok", "cut", "cut", "cut", "ok"]})
    await transport.handle_async_request(_req())
    calls.clear()
    caplog.clear()
    caplog.set_level(logging.DEBUG, logger=_LOGGER)

    resp = await transport.handle_async_request(_req())

    assert resp.status_code == 200
    assert calls == [_A, _A, _B], "two attempts on the sticky address, then the next literal"
    assert transport._sticky_ip == _B
    records = _records(caplog)
    assert len(records) == 1, [r.getMessage() for r in records]
    msg = records[0].getMessage()
    assert _A in msg and _B in msg


@pytest.mark.asyncio
async def test_every_path_failing_logs_one_warning(monkeypatch, caplog):
    transport, calls = _transport(
        monkeypatch, {_A: ["cut"], _B: ["cut"], "api.telegram.org": ["cut"]})
    caplog.set_level(logging.DEBUG, logger=_LOGGER)

    with pytest.raises(httpx.ConnectError):
        await transport.handle_async_request(_req())

    assert calls == [_A, _A, _B, _B, "api.telegram.org", "api.telegram.org"]
    records = _records(caplog)
    assert len(records) == 1, [r.getMessage() for r in records]
    assert records[0].levelno == logging.WARNING


@pytest.mark.asyncio
async def test_long_poll_hold_after_a_cut_still_logs_info(monkeypatch, caplog):
    """The retry connects at once; the response is held past the quiet line (a long poll). INFO."""
    transport, calls = _transport(monkeypatch, {_A: ["ok", "cut", ("ok", 5.0)]})
    await transport.handle_async_request(_req())
    calls.clear()
    caplog.clear()
    caplog.set_level(logging.DEBUG, logger=_LOGGER)

    await transport.handle_async_request(_req())

    assert calls == [_A, _A]
    records = _records(caplog)
    assert len(records) == 1, [r.getMessage() for r in records]
    assert records[0].levelno == logging.INFO, records[0].getMessage()
    assert "in 0.0s" in records[0].getMessage()


@pytest.mark.asyncio
async def test_slow_connect_timeout_then_fast_path_logs_warning(monkeypatch, caplog):
    """A connect timeout that cost 3 s, the next path answers at once: the failure cost 3 s. WARNING."""
    transport, calls = _transport(monkeypatch, {_A: ["ok", ("timeout", 3.0), "ok"]})
    await transport.handle_async_request(_req())
    calls.clear()
    caplog.clear()
    caplog.set_level(logging.DEBUG, logger=_LOGGER)

    await transport.handle_async_request(_req())

    assert calls == [_A, _B]
    records = _records(caplog)
    assert len(records) == 1, [r.getMessage() for r in records]
    assert records[0].levelno == logging.WARNING, records[0].getMessage()
    assert "in 3.0s" in records[0].getMessage()


@pytest.mark.asyncio
async def test_sticky_hostname_cleared_when_every_path_fails(monkeypatch):
    """#87015: after every path fails, the next request starts with the IPv4 literals, hostname last."""
    host = "api.telegram.org"
    transport, calls = _transport(monkeypatch, {_A: ["cut"], _B: ["cut"], host: ["ok", "cut"]})
    transport._sticky_ip = None  # the hostname is sticky
    await transport.handle_async_request(_req())
    assert transport._sticky_ip is None

    with pytest.raises(httpx.ConnectError):
        await transport.handle_async_request(_req())

    assert transport._attempt_order() == [_A, _B, None]


@pytest.mark.asyncio
async def test_cut_then_read_timeout_logs_one_warning_before_raising(monkeypatch, caplog):
    transport, calls = _transport(monkeypatch, {_A: ["ok", "cut", "read_timeout"]})
    await transport.handle_async_request(_req())
    calls.clear()
    caplog.clear()
    caplog.set_level(logging.DEBUG, logger=_LOGGER)

    with pytest.raises(httpx.ReadTimeout):
        await transport.handle_async_request(_req())

    assert calls == [_A, _A]
    records = _records(caplog)
    assert len(records) == 1, [r.getMessage() for r in records]
    assert records[0].levelno == logging.WARNING
    msg = records[0].getMessage()
    assert _A in msg and "ConnectError" in msg and "ReadTimeout" in msg, msg


@pytest.mark.asyncio
async def test_connect_timeout_is_not_retried_on_the_same_address(monkeypatch):
    transport, calls = _transport(monkeypatch, {_A: ["timeout"]})
    resp = await transport.handle_async_request(_req())
    assert resp.status_code == 200
    assert calls == [_A, _B]
    assert transport._sticky_ip == _B
