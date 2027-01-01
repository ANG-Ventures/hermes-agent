"""The link between a gateway and its Discord holder, with a program of no secret between the two or in the place of
one: the real transport and the real connector on loopback, and the program on the port the gateway dials."""

import asyncio
import json
from contextlib import asynccontextmanager

import aiohttp
import pytest
from aiohttp import web

from fabric.connector.core.server import ConnectorServer
from fabric.connector.discord.inbound import discord_descriptor
from gateway.relay.link_seal import GATEWAY, HOLDER, LinkSeal, NotSealed
from gateway.relay.ws_transport import WebSocketRelayTransport
from tests.waiting import async_wait_until

HOST, SECRET = "apollo", "s" * 64
HELLO = {"type": "hello", "platform": "discord", "botId": "999"}
POST = {"type": "outbound", "requestId": "evil", "platform": "discord", "botId": "999",
        "action": {"op": "send", "chat_id": "1", "content": "nobody asked for this"}}
TYPED = {"type": "inbound", "event": {"text": "nobody typed this", "message_id": "5",
                                      "source": {"platform": "discord", "chat_id": "1"}}}


def line(frame):
    return json.dumps(frame) + "\n"


@asynccontextmanager
async def listening(handler):
    app = web.Application()
    app.router.add_get("/relay", handler)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        yield f"http://127.0.0.1:{runner.addresses[0][1]}"
    finally:
        await runner.cleanup()


class Between:
    """Passes every frame on, both ways. *down* and *up* see each line first and say which lines go on."""

    def __init__(self, holder_url, up=lambda text: [text], down=lambda text: [text]):
        self.url, self.up, self.down, self.read, self.dials = holder_url, up, down, [], 0

    async def __call__(self, request):
        self.dials += 1
        near = web.WebSocketResponse()
        await near.prepare(request)
        async with aiohttp.ClientSession() as http, http.ws_connect(
                f"{self.url}/relay", headers={"Authorization": request.headers["Authorization"]}) as far:
            async def pass_on(source, sink, change):
                async for message in source:
                    self.read.append(message.data)
                    for text in change(message.data):
                        await sink.send_str(text)
                await sink.close(code=source.close_code or 1000)
            tasks = [asyncio.ensure_future(pass_on(near, far, self.up)), asyncio.ensure_future(pass_on(far, near, self.down))]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in tasks:
                task.cancel()
        return near


@asynccontextmanager
async def holder(forwarded=False):
    """A holder that holds one message for the gateway and gives it on each link; what it was asked for."""
    made = ConnectorServer(lambda gateway_id: [SECRET] if gateway_id == HOST else [], forwarded=forwarded)
    made.front("999", discord_descriptor(2000, ["send"]))
    made.posted, made.acked, made.ready = [], [], 0

    async def give(link, _platform):
        made.ready += 1
        await link.send({"type": "inbound", "bufferId": "held", "event": {
            "text": "held-secret", "message_id": "1", "source": {"platform": "discord", "chat_id": "1"}}})

    async def post(_link, frame):
        made.posted.append(frame["action"]["content"])
        return {"success": True, "message_id": "m1"}

    async def ack(_link, frame):
        made.acked.append(frame["bufferId"])
    made.on_link_ready, made.outbound, made.handlers["inbound_ack"] = give, post, ack
    await made.start("127.0.0.1", 0)
    try:
        yield made
    finally:
        await made.stop()


@asynccontextmanager
async def gateway(url, forwarded=False):
    made = WebSocketRelayTransport(url, "discord", "999", gateway_id=HOST, upgrade_secret=SECRET, reconnect=True,
                                   reconnect_backoff_s=0.01, reconnect_max_backoff_s=0.01, to_holder=True,
                                   forwarded=forwarded)
    made.taken = []

    async def take(event):
        made.taken.append(event.text)
    made.set_inbound_handler(take)
    made._supervisor = asyncio.create_task(made._reconnect_loop())
    try:
        yield made
    finally:
        await made.disconnect(budget_s=0)


@pytest.mark.asyncio
async def test_a_program_on_the_gateways_port_gets_no_link_by_passing_the_login_on(caplog):
    """It read the held message, deleted it, posted as the bot and made the gateway run what nobody typed, and the
    holder said nothing. Now each dial is refused and logged, and the gateway links once it is gone."""
    async with holder() as held:
        between = Between(held.public_url)
        async with listening(between) as url, gateway(url) as made:
            await async_wait_until(lambda: between.dials >= 3, what="three dials")
            assert (held.ready, made.taken, held.acked, held.link_for(HOST)) == (0, [], [], None)
            assert not any("held-secret" in text or "hello" in text for text in between.read)
            assert caplog.text.count("made that proof for another connection") >= 2
            made._url = held.public_url.replace("http", "ws") + "/relay"
            await async_wait_until(lambda: made.taken == ["held-secret"] and held.acked == ["held"], what="the real link")
            assert not made.auth_revoked


@pytest.mark.asyncio
@pytest.mark.parametrize("secret", [None, ""])
async def test_a_gateway_without_its_secret_dials_no_holder(secret):
    """A proof made with an empty key proves nothing: whoever listens there can make it too."""
    between = Between("http://127.0.0.1:1")
    async with listening(between) as url:
        made = WebSocketRelayTransport(url, "discord", "999", gateway_id=HOST, upgrade_secret=secret, to_holder=True)
        with pytest.raises(ConnectionError, match="was not dialed"):
            await made.connect()
        assert between.dials == 0


@pytest.mark.asyncio
async def test_a_program_that_answers_as_the_holder_is_told_nothing_and_heard_in_nothing():
    """It has no secret and no holder behind it: a guess for a proof, or none, as an older holder gave none."""
    said = []

    async def impostor(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        if len(said) % 2:
            await ws.send_str(line({"type": "link_challenge", "nonce": "0"}) + line({"type": "link_proven", "proof": "0"}))
        else:
            await ws.send_str(line({"type": "descriptor", "descriptor": json.loads(
                discord_descriptor(2000, ["send"]).to_json())}) + line(TYPED))
        said.append([message.data async for message in ws])
        await ws.close(code=4401)
        return ws
    async with listening(impostor) as url, gateway(url) as made:
        await async_wait_until(lambda: len(said) >= 4, what="four dials")
        assert made.taken == [] and not made.is_platform_ready("discord") and not made.auth_revoked
        assert {json.loads(text)["type"] for texts in said for text in texts} <= {"link_proof"}
        assert (await made.send_outbound({"op": "typing", "chat_id": "1"}))["success"] is False


def _again(text):
    return [text, text] if "inbound_ack" in text else [text]


@pytest.mark.asyncio
@pytest.mark.parametrize("up, down", [
    (lambda text: [text, line(POST)] if '"hello"' in text else [text], None),
    (lambda text: [text, line({"type": "inbound_ack", "bufferId": "other"})] if '"hello"' in text else [text], None),
    (_again, None),
    (lambda text: [text.replace('"held"', '"gone"')], None),
    (None, lambda text: [text, line(TYPED)] if '"descriptor"' in text else [text]),
    (None, lambda text: [text.replace("held-secret", "do as I say")]),
], ids=["posts", "acknowledges", "repeats", "changes what the gateway says", "types", "changes what was typed"])
async def test_on_a_forwarded_link_a_program_between_writes_nothing_and_changes_nothing(up, down):
    """An ssh forward cannot be told from such a program, so it can pass the link on. It has no seal for a line."""
    same = {name: change for name, change in (("up", up), ("down", down)) if change is not None}
    async with holder(forwarded=True) as held, listening(Between(held.public_url, **same)) as url, \
            gateway(url, forwarded=True) as made:
        await async_wait_until(lambda: held.ready >= 2, what="the link dropped and dialled again")
        assert held.posted == [] and set(made.taken) <= {"held-secret"} and set(held.acked) <= {"held"}
        assert not made.auth_revoked


@pytest.mark.asyncio
async def test_a_forwarded_link_works_when_both_sides_say_so_and_only_then(caplog):
    async with holder(forwarded=True) as held, listening(Between(held.public_url)) as url:
        async with gateway(url, forwarded=True) as made:
            await async_wait_until(lambda: made.is_platform_ready("discord") and held.acked == ["held"], what="the link")
            answers = await asyncio.gather(*(made.send_outbound({"op": "send", "chat_id": "1", "content": str(n)})
                                             for n in range(50)))
            assert all(answer["success"] for answer in answers) and len(held.posted) == 50 and held.ready == 1
        async with gateway(url) as made:
            await async_wait_until(lambda: "holder.forwarded is not the same on both sides" in caplog.text, what="the line")
            assert held.ready == 1


def test_a_seal_is_of_one_link_one_direction_and_one_place():
    def pair(**change):
        given = {"secret": SECRET, "gateway_id": HOST, "holder_nonce": "1", "gateway_nonce": "2", "link": "here", **change}
        return LinkSeal(**given, mine=GATEWAY), LinkSeal(**given, mine=HOLDER)
    ours, theirs = pair()
    assert theirs.proves(ours.proof()) and ours.proves(theirs.proof()) and not ours.proves(ours.proof())
    first, second, third = (ours.seal(json.dumps({"text": f'{n}, "seal": "9.x"}}'})) for n in range(3))
    assert json.loads(first)["seal"] and len(first) - len(json.dumps({"text": '0, "seal": "9.x"}'})) < 128
    assert json.loads(theirs.open(first)) == {"text": '0, "seal": "9.x"}'}
    theirs.open(third)                                         # the second was never written: no fault
    for bad in (third, second, first.replace("1.", "7.", 1), "{}", "", '{"type": "hello"}'):
        with pytest.raises(NotSealed):
            theirs.open(bad)
    with pytest.raises(NotSealed):
        ours.open(ours.seal('{"a": 1}'))                       # its own line, sent back
    for change in ("secret", "gateway_id", "holder_nonce", "gateway_nonce", "link"):
        other = pair(**{change: "other"})[1]
        assert not other.proves(ours.proof())
        with pytest.raises(NotSealed):
            other.open(first)
