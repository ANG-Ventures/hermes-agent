"""Tests for the webhook adapter's ``deliver_only`` route mode.

``deliver_only`` lets external services (Supabase webhooks, monitoring
alerts, background jobs, other agents) push plain-text notifications to
a user's chat via the webhook adapter WITHOUT invoking the agent.  The
rendered prompt template becomes the literal message body.

Covers:
- Agent is NOT invoked (``handle_message`` never called)
- Rendered content is delivered to the target platform adapter
- HTTP returns 200 OK on success, 502 on delivery failure
- HMAC auth, rate limiting, and idempotency still apply
"""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.platforms.event import MessageEvent
from gateway.platforms.webhook import WebhookAdapter, _INSECURE_NO_AUTH


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_adapter(routes, **extra_kw) -> WebhookAdapter:
    extra = {"host": "127.0.0.1", "port": 0, "routes": routes}
    extra.update(extra_kw)
    config = PlatformConfig(enabled=True, extra=extra)
    return WebhookAdapter(config)


def _create_app(adapter: WebhookAdapter) -> web.Application:
    app = web.Application()
    app.router.add_get("/health", adapter._handle_health)
    app.router.add_post("/webhooks/{route_name}", adapter._handle_webhook)
    return app


def _wire_mock_target(adapter: WebhookAdapter, platform_name: str = "telegram"):
    """Attach a gateway_runner with a mocked target adapter."""
    mock_target = AsyncMock()
    mock_target.send = AsyncMock(return_value=SendResult(success=True))

    mock_runner = MagicMock()
    mock_runner.adapters = {Platform(platform_name): mock_target}
    mock_runner._authorization_adapter = lambda platform, profile=None: mock_runner.adapters.get(platform)
    mock_runner.config.get_home_channel.return_value = None

    adapter.gateway_runner = mock_runner
    return mock_target


# ===================================================================
# Core behaviour: agent bypass
# ===================================================================

class TestDeliverOnlyBypassesAgent:
    """The whole point of the feature — handle_message must not be called."""

    @pytest.mark.asyncio
    async def test_post_delivers_directly_without_agent(self):
        routes = {
            "match-alert": {
                "secret": _INSECURE_NO_AUTH,
                "deliver": "telegram",
                "deliver_only": True,
                "deliver_extra": {"chat_id": "12345"},
                "prompt": "{payload.user} matched with {payload.other}!",
            }
        }
        adapter = _make_adapter(routes)
        mock_target = _wire_mock_target(adapter)

        # Guard: handle_message must NOT be called in deliver_only mode
        handle_message_calls: list[MessageEvent] = []

        async def _capture(event):
            handle_message_calls.append(event)

        adapter.handle_message = _capture

        app = _create_app(adapter)
        body = json.dumps(
            {"payload": {"user": "alice", "other": "bob"}}
        ).encode()

        async with TestClient(TestServer(app)) as cli:
            resp = await cli.post(
                "/webhooks/match-alert",
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Delivery": "delivery-1",
                },
            )
            assert resp.status == 200
            data = await resp.json()
            assert data["status"] == "delivered"
            assert data["route"] == "match-alert"
            assert data["target"] == "telegram"

        # Let any background tasks settle before asserting no agent call
        await asyncio.sleep(0.05)

        # Agent was NOT invoked
        assert handle_message_calls == []

        # Target adapter.send() WAS called with the rendered template
        mock_target.send.assert_awaited_once()
        call_args = mock_target.send.await_args
        chat_id_arg, content_arg = call_args.args[0], call_args.args[1]
        assert chat_id_arg == "12345"
        assert content_arg == "alice matched with bob!"


# ===================================================================
# HTTP status codes
# ===================================================================

class TestDeliverOnlyStatusCodes:

    @pytest.mark.asyncio
    async def test_delivery_failure_returns_502(self):
        """If the target adapter returns SendResult(success=False), 502."""
        routes = {
            "r": {
                "secret": _INSECURE_NO_AUTH,
                "deliver": "telegram",
                "deliver_only": True,
                "deliver_extra": {"chat_id": "c-1"},
                "prompt": "hi",
            }
        }
        adapter = _make_adapter(routes)
        mock_target = _wire_mock_target(adapter)
        mock_target.send = AsyncMock(
            return_value=SendResult(success=False, error="rate limited by tg")
        )

        app = _create_app(adapter)
        async with TestClient(TestServer(app)) as cli:
            resp = await cli.post(
                "/webhooks/r",
                json={},
                headers={"X-GitHub-Delivery": "d-fail-1"},
            )
            assert resp.status == 502
            data = await resp.json()
            # Generic error — no adapter-level detail leaks
            assert "rate limited" not in json.dumps(data)


# ===================================================================
# Security + reliability invariants still hold
# ===================================================================

class TestDeliverOnlySecurityInvariants:

    @pytest.mark.asyncio
    async def test_hmac_still_enforced(self):
        """deliver_only does NOT bypass HMAC validation."""
        secret = "real-secret-123"
        routes = {
            "r": {
                "secret": secret,
                "deliver": "telegram",
                "deliver_only": True,
                "deliver_extra": {"chat_id": "c-1"},
                "prompt": "hi",
            }
        }
        adapter = _make_adapter(routes)
        mock_target = _wire_mock_target(adapter)

        app = _create_app(adapter)
        async with TestClient(TestServer(app)) as cli:
            # No signature header → reject
            resp = await cli.post(
                "/webhooks/r",
                json={},
                headers={"X-GitHub-Delivery": "d-noauth-1"},
            )
            assert resp.status == 404  # the uniform refusal: a bad signature does not confirm the route exists

        # Target never called
        mock_target.send.assert_not_awaited()


# ===================================================================
# Idempotency: only a confirmed send makes a delivery id a duplicate
# ===================================================================

import hashlib
import hmac

import gateway.platforms.webhook as webhook_mod


def _body(delivery_id: str) -> bytes:
    """One provider delivery: GitHub signs only the body, so the body is what makes it distinct."""
    return json.dumps({"n": 1, "delivery": delivery_id}).encode()


def _signed_id(delivery_id: str) -> str:
    """The replay identity of a signed GitHub delivery: the digest of its body, never the unsigned id header."""
    return "sha256:" + hashlib.sha256(_body(delivery_id)).hexdigest()


def _ident(delivery_id, route="r"):
    """The scoped key both stores use: (profile, route, delivery id)."""
    return webhook_mod._WebhookDeliveryIdentity.from_parts(None, route, delivery_id)


_SECRET = "deliver-only-secret"


def _signed_route() -> dict:
    return {"r": {"secret": _SECRET, "deliver": "telegram", "deliver_only": True,
                  "deliver_extra": {"chat_id": "c-1"}, "prompt": "hi {n}"}}


def _signed_headers(body: bytes, delivery_id: str, *, secret: str = _SECRET) -> dict:
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {"Content-Type": "application/json", "X-GitHub-Delivery": delivery_id, "X-Hub-Signature-256": sig}


async def _post(cli, delivery_id: str, *, secret: str = _SECRET):
    body = _body(delivery_id)
    resp = await cli.post("/webhooks/r", data=body, headers=_signed_headers(body, delivery_id, secret=secret))
    return resp.status, await resp.json()


class _GatedSend:
    """Target ``send`` whose calls block until released and then return the queued outcomes in order."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, *args, **kwargs):
        self.calls += 1
        self.started.set()
        await self.release.wait()
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


async def _until(predicate, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "condition never became true"
        await asyncio.sleep(0.005)


class TestDeliverOnlyIdempotency:

    @pytest.mark.asyncio
    async def test_failed_send_then_same_id_retries(self):
        """Operator repro: a signed request that 502s must not turn its retry into a 200 duplicate."""
        adapter = _make_adapter(_signed_route())
        target = _wire_mock_target(adapter)
        target.send = AsyncMock(side_effect=[SendResult(success=False, error="tg down"), SendResult(success=True)])
        async with TestClient(TestServer(_create_app(adapter))) as cli:
            assert (await _post(cli, "d-1"))[0] == 502
            status, data = await _post(cli, "d-1")
            assert (status, data["status"]) == (200, "delivered")
            status, data = await _post(cli, "d-1")
            assert (status, data["status"]) == (200, "duplicate")
        assert target.send.await_count == 2

    @pytest.mark.asyncio
    async def test_send_exception_then_same_id_retries(self):
        adapter = _make_adapter(_signed_route())
        target = _wire_mock_target(adapter)
        target.send = AsyncMock(side_effect=[RuntimeError("boom"), SendResult(success=True)])
        async with TestClient(TestServer(_create_app(adapter))) as cli:
            assert (await _post(cli, "d-exc"))[0] == 502
            assert (await _post(cli, "d-exc"))[0] == 200
        assert target.send.await_count == 2

    @pytest.mark.asyncio
    async def test_confirmed_success_then_same_id_does_not_resend(self):
        adapter = _make_adapter(_signed_route())
        target = _wire_mock_target(adapter)
        async with TestClient(TestServer(_create_app(adapter))) as cli:
            assert (await _post(cli, "d-ok"))[1]["status"] == "delivered"
            status, data = await _post(cli, "d-ok")
            assert (status, data["status"]) == (200, "duplicate")
        target.send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_two_routes_may_share_a_delivery_id(self):
        adapter = _make_adapter({**_signed_route(), "s": _signed_route()["r"]})
        target = _wire_mock_target(adapter)
        body = json.dumps({"n": 1}).encode()
        async with TestClient(TestServer(_create_app(adapter))) as cli:
            for route in ("r", "s"):
                resp = await cli.post(f"/webhooks/{route}", data=body, headers=_signed_headers(body, "d-shared"))
                assert (await resp.json())["status"] == "delivered", route
        assert target.send.await_count == 2

    @pytest.mark.asyncio
    async def test_concurrent_duplicate_waits_for_success_then_reports_duplicate(self):
        adapter = _make_adapter(_signed_route())
        target = _wire_mock_target(adapter)
        target.send = gated = _GatedSend(SendResult(success=True))
        async with TestClient(TestServer(_create_app(adapter))) as cli:
            first = asyncio.create_task(_post(cli, "d-cc"))
            await asyncio.wait_for(gated.started.wait(), 2)
            second = asyncio.create_task(_post(cli, "d-cc"))
            await asyncio.sleep(0.1)
            # No premature success: the duplicate is held while the first send is unconfirmed.
            assert not first.done() and not second.done()
            gated.release.set()
            assert (await first) == (200, {"status": "delivered", "route": "r", "target": "telegram",
                                           "delivery_id": _signed_id("d-cc")})
            status, data = await second
            assert (status, data["status"]) == (200, "duplicate")
        assert gated.calls == 1

    @pytest.mark.asyncio
    async def test_concurrent_duplicate_after_failure_sends_again(self):
        adapter = _make_adapter(_signed_route())
        target = _wire_mock_target(adapter)
        target.send = gated = _GatedSend(SendResult(success=False, error="tg down"), SendResult(success=True))
        async with TestClient(TestServer(_create_app(adapter))) as cli:
            first = asyncio.create_task(_post(cli, "d-cf"))
            await asyncio.wait_for(gated.started.wait(), 2)
            second = asyncio.create_task(_post(cli, "d-cf"))
            await asyncio.sleep(0.1)
            assert not second.done()
            gated.release.set()
            assert (await first)[0] == 502
            status, data = await second
            assert (status, data["status"]) == (200, "delivered")
        assert gated.calls == 2

    @pytest.mark.asyncio
    async def test_concurrent_duplicate_wait_is_bounded_and_never_success(self, monkeypatch):
        monkeypatch.setattr(webhook_mod, "_DELIVER_ONLY_WAIT_SECONDS", 0.05)
        adapter = _make_adapter(_signed_route())
        target = _wire_mock_target(adapter)
        target.send = gated = _GatedSend(SendResult(success=True))
        async with TestClient(TestServer(_create_app(adapter))) as cli:
            first = asyncio.create_task(_post(cli, "d-slow"))
            await asyncio.wait_for(gated.started.wait(), 2)
            status, data = await _post(cli, "d-slow")
            assert (status, data["status"]) == (409, "in_progress")
            gated.release.set()
            assert (await first)[0] == 200
        assert gated.calls == 1

    @pytest.mark.asyncio
    async def test_cancelled_send_releases_the_id(self):
        """A send cancelled mid-flight (adapter shutdown) is unconfirmed: 502, and the same id sends again."""
        adapter = _make_adapter(_signed_route())
        target = _wire_mock_target(adapter)
        target.send = gated = _GatedSend(SendResult(success=True), SendResult(success=True))
        async with TestClient(TestServer(_create_app(adapter))) as cli:
            first = asyncio.create_task(_post(cli, "d-cancel"))
            await asyncio.wait_for(gated.started.wait(), 2)
            adapter._deliver_only_in_flight[_ident(_signed_id("d-cancel"))].cancel()
            assert (await first)[0] == 502
            assert _ident(_signed_id("d-cancel")) not in adapter._deliver_only_in_flight
            gated.release.set()
            status, data = await _post(cli, "d-cancel")
            assert (status, data["status"]) == (200, "delivered")
        assert gated.calls == 2

    @pytest.mark.asyncio
    async def test_cancelled_request_does_not_cancel_or_forget_the_send(self):
        """The caller hanging up mid-send leaves the send running; its confirmed outcome still dedups."""
        adapter = _make_adapter(_signed_route())
        target = _wire_mock_target(adapter)
        target.send = gated = _GatedSend(SendResult(success=True))
        handler = asyncio.create_task(adapter._handle_deliver_only(
            "hi", {}, adapter._routes["r"], "r", "push", _signed_id("d-hangup")))
        await asyncio.wait_for(gated.started.wait(), 2)
        handler.cancel()
        with pytest.raises(asyncio.CancelledError):
            await handler
        send_task = adapter._deliver_only_in_flight[_ident(_signed_id("d-hangup"))]
        assert not send_task.done()
        gated.release.set()
        assert await send_task is True
        async with TestClient(TestServer(_create_app(adapter))) as cli:
            status, data = await _post(cli, "d-hangup")
            assert (status, data["status"]) == (200, "duplicate")
        assert gated.calls == 1

    @pytest.mark.asyncio
    async def test_confirmed_id_expires_after_ttl(self, monkeypatch):
        adapter = _make_adapter(_signed_route())
        target = _wire_mock_target(adapter)
        async with TestClient(TestServer(_create_app(adapter))) as cli:
            assert (await _post(cli, "d-ttl"))[0] == 200
            # Past the window for both stores: the in-memory id and the on-disk replay receipt.
            later = time.time() + adapter._idempotency_ttl + 1
            monkeypatch.setattr(webhook_mod, "time", SimpleNamespace(time=lambda: later, monotonic=time.monotonic))
            status, data = await _post(cli, "d-ttl")
            assert (status, data["status"]) == (200, "delivered")
        assert target.send.await_count == 2
        assert not adapter._deliver_only_in_flight

    @pytest.mark.asyncio
    async def test_retry_after_failure_still_needs_a_valid_signature(self):
        adapter = _make_adapter(_signed_route())
        target = _wire_mock_target(adapter)
        target.send = AsyncMock(side_effect=[SendResult(success=False, error="x"), SendResult(success=True)])
        async with TestClient(TestServer(_create_app(adapter))) as cli:
            assert (await _post(cli, "d-sig"))[0] == 502
            assert (await _post(cli, "d-sig", secret="wrong"))[0] == 404
            assert target.send.await_count == 1
            assert (await _post(cli, "d-sig"))[0] == 200
        assert target.send.await_count == 2

    @pytest.mark.asyncio
    async def test_send_cancelled_before_its_first_step_leaves_no_stale_entry(self):
        """A send task cancelled before it ever runs never enters its body; the id must still be released."""
        adapter = _make_adapter(_signed_route())
        target = _wire_mock_target(adapter)
        route = adapter._routes["r"]
        handler = asyncio.create_task(adapter._handle_deliver_only("m", {}, route, "r", "push", "d-pre"))
        await asyncio.sleep(0)  # handler has created the send task; the send's first step is still queued
        send = adapter._deliver_only_in_flight[_ident("d-pre")]
        assert not send.done()
        send.cancel()
        assert (await asyncio.wait_for(handler, 2)).status == 502
        assert _ident("d-pre") not in adapter._deliver_only_in_flight
        assert _ident("d-pre") not in adapter._seen_deliveries
        retry = await asyncio.wait_for(adapter._handle_deliver_only("m", {}, route, "r", "push", "d-pre"), 2)
        assert retry.status == 200
        target.send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_stale_done_entry_does_not_hang_a_same_id_request(self, monkeypatch):
        """A finished task left in the in-flight map (its done-callback not yet run) is settled, not spun on."""
        monkeypatch.setattr(webhook_mod, "_DELIVER_ONLY_WAIT_SECONDS", 0.1)
        adapter = _make_adapter(_signed_route())
        target = _wire_mock_target(adapter)
        stale = asyncio.get_running_loop().create_future()
        stale.cancel()  # done, never had a done-callback
        adapter._deliver_only_in_flight[_ident("d-stale")] = stale
        adapter._seen_deliveries[_ident("d-stale")] = 0.0
        resp = await asyncio.wait_for(
            adapter._handle_deliver_only("m", {}, adapter._routes["r"], "r", "push", "d-stale"), 2)
        assert resp.status == 200
        target.send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_late_settle_of_old_send_does_not_touch_replacement(self):
        """Settling an old task again after a replacement send owns the id changes nothing."""
        adapter = _make_adapter(_signed_route())
        target = _wire_mock_target(adapter)
        target.send = AsyncMock(side_effect=[SendResult(success=False, error="x")])
        route = adapter._routes["r"]
        first = asyncio.create_task(adapter._handle_deliver_only("m", {}, route, "r", "push", "d-id"))
        await asyncio.sleep(0)
        old = adapter._deliver_only_in_flight[_ident("d-id")]
        assert (await first).status == 502
        target.send = gated = _GatedSend(SendResult(success=True))
        second = asyncio.create_task(adapter._handle_deliver_only("m", {}, route, "r", "push", "d-id"))
        await asyncio.wait_for(gated.started.wait(), 2)
        replacement = adapter._deliver_only_in_flight[_ident("d-id")]
        assert replacement is not old
        adapter._deliver_only_settle(_ident("d-id"), old)  # late/duplicate settle of the failed send
        assert adapter._deliver_only_in_flight[_ident("d-id")] is replacement
        assert _ident("d-id") in adapter._seen_deliveries
        gated.release.set()
        assert (await second).status == 200
        assert _ident("d-id") in adapter._seen_deliveries and not adapter._deliver_only_in_flight
