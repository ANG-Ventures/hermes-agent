"""Telegram transport: a single cut handshake must not demote the sticky path (t_0a7ef6ca).

The live gateway logged "Sticky Telegram path <ip> failed; re-walking ..." 85-347 times a day, each
with two or three WARNING lines, while the same address answered again within a second. Two causes:

* the getUpdates pool kept no idle connection (``max_keepalive_connections=0``), so every long-poll
  cycle opened a fresh TCP + TLS handshake and every handshake the peer cut became a path failure;
* the transport demoted the sticky path on the first ``ConnectError`` and logged every attempt.

Contracts asserted here:
1. a handshake cut once, then success: one same-address retry, the path stays sticky, ONE INFO line;
2. repeated cuts on one address: the transport re-walks to the next address, ONE line;
3. every path failing: ONE WARNING line, the last error raised;
4. recovery slower than 2 s: the one line is a WARNING;
5. a ConnectTimeout is not retried on the same address (it already cost connect_timeout);
6. the fallback-branch getUpdates pool reuses its connection across polls (1 connection for N polls)
   and still never reuses a connection the server closed (#87057).
"""

import asyncio
import logging

import httpx
import pytest

import plugins.platforms.telegram.telegram_network as tnet

_A = "149.154.166.110"
_B = "149.154.167.220"
_LOGGER = tnet.logger.name


class _ScriptedTransport(httpx.AsyncBaseTransport):
    """Per-host list of actions consumed in order; the last action repeats."""

    def __init__(self, calls, script):
        self.calls = calls
        self.script = script

    async def handle_async_request(self, request):
        host = request.url.host
        self.calls.append(host)
        actions = self.script.get(host, ["ok"])
        action = actions.pop(0) if len(actions) > 1 else actions[0]
        if action == "cut":
            raise httpx.ConnectError("")  # what httpx reports when the peer closes mid-handshake
        if action == "timeout":
            raise httpx.ConnectTimeout("")
        return httpx.Response(200, request=request, text="ok")

    async def aclose(self):
        pass


def _transport(monkeypatch, script):
    for key in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy",
                "TELEGRAM_PROXY", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
    calls: list = []
    monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", lambda **kw: _ScriptedTransport(calls, script))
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
async def test_slow_recovery_logs_warning(monkeypatch, caplog):
    transport, _calls = _transport(monkeypatch, {_A: ["ok", "timeout", "ok"]})
    await transport.handle_async_request(_req())
    ticks = [100.0]  # first read when the attempt starts, every later read 11 s on
    monkeypatch.setattr(tnet, "_monotonic", lambda: ticks.pop(0) if ticks else 111.0)
    caplog.clear()
    caplog.set_level(logging.DEBUG, logger=_LOGGER)

    await transport.handle_async_request(_req())

    records = _records(caplog)
    assert len(records) == 1, [r.getMessage() for r in records]
    assert records[0].levelno == logging.WARNING
    assert "11.0" in records[0].getMessage()


@pytest.mark.asyncio
async def test_connect_timeout_is_not_retried_on_the_same_address(monkeypatch):
    transport, calls = _transport(monkeypatch, {_A: ["timeout"]})
    resp = await transport.handle_async_request(_req())
    assert resp.status_code == 200
    assert calls == [_A, _B]
    assert transport._sticky_ip == _B


# --- real-socket pool behaviour of the fallback-branch getUpdates limits ---------------------------


async def _counting_server(close_after_response: bool):
    accepted = []

    async def handle(reader, writer):
        accepted.append(writer)
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                if not head:
                    break
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                await writer.drain()
                if close_after_response:
                    writer.close()  # server-side close with no Connection: close header
                    return
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1], accepted


def _fallback_updates_limits(monkeypatch):
    from tests.gateway.test_telegram_closewait_limits import _drive_connect

    instances = _drive_connect(monkeypatch, proxy_url=None, fallback_ips=[_B])
    try:
        return instances[1].kwargs["httpx_kwargs"]["transport"]._transport_kwargs["limits"]
    finally:
        for inst in instances:
            asyncio.run(inst.kwargs["httpx_kwargs"]["transport"].aclose())


def _poll(limits, close_after_response, polls=5):
    async def run():
        server, port, accepted = await _counting_server(close_after_response)
        async with server:
            async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(limits=limits)) as client:
                for _ in range(polls):
                    resp = await client.get(f"http://127.0.0.1:{port}/botTOKEN/getUpdates")
                    assert resp.status_code == 200
                    await asyncio.sleep(0.05)  # lets a server FIN arrive before the next poll
        return len(accepted)

    return asyncio.run(run())


def test_fallback_updates_pool_reuses_its_connection_across_polls(monkeypatch):
    limits = _fallback_updates_limits(monkeypatch)
    assert _poll(limits, close_after_response=False) == 1


def test_fallback_updates_pool_never_reuses_a_server_closed_connection(monkeypatch):
    """#87057: a socket the server closed between polls is dropped, not reused (no error raised)."""
    limits = _fallback_updates_limits(monkeypatch)
    assert _poll(limits, close_after_response=True) == 5
