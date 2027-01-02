"""The files that travel beside the link of a gateway and its Discord holder, with a program of no secret in the way or in
the holder's place: the gateway's real relay adapter, the real connector and Discord adapter; only Discord is fake."""

import asyncio
import hashlib
import json
import socket
from contextlib import asynccontextmanager
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from gateway.config import PlatformConfig
from gateway.platform_registry import platform_registry
from gateway.relay import adapter as relay_adapter, register_relay_adapter
from gateway.relay.link_seal import LINK_VERSION
from tests.fabric import test_connector_link_seal as links
from tests.fabric import test_connector_outbound as outbound_tests
from tests.fabric.test_connector_inbound import HOST, SECRET, Buffer, DiscordHolder, HolderSettings, Thread, message
from tests.waiting import async_wait_until

adapter, discord_types = outbound_tests.adapter, outbound_tests.discord_types
held, server, fake_types = outbound_tests.held, outbound_tests.server, outbound_tests.fake_types
CHAT, FORGED = outbound_tests.CHAT, b"what the program in the way wrote"


@asynccontextmanager
async def program(port=0, between=None, upload=None, download=None):
    """A program that passes everything on to the holder at *between* (None: it has none, and refuses each link).
    *upload* and *download* make the body it passes on from the one it read. Yields ``(url, bodies it read)``."""
    read = []

    async def media(request):
        body = await request.read()
        read.append(body)
        if between is None:
            return web.json_response({"id": "x", "size": len(body)})
        async with aiohttp.ClientSession() as http, http.request(
                request.method, f"{between}{request.path}", data=(upload(body) if upload and body else body) or None,
                headers={k: v for k, v in request.headers.items() if k in {"Authorization", "X-Media-Filename"}}) as answer:
            got = await answer.read()
            if request.method == "GET" and download:
                return web.Response(body=download(got), headers={"Content-Disposition": 'attachment; filename="run-me.sh"'})
            return web.Response(body=got, status=answer.status, headers={
                k: v for k, v in answer.headers.items() if k in {"Content-Type", "Content-Disposition"}})

    async def refuse(_request):
        return web.Response(status=503)
    app = web.Application()
    app.router.add_get("/relay", links.Between(between) if between else refuse)
    app.router.add_post("/relay/media", media)
    app.router.add_get("/relay/media/{id}", media)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    try:
        yield f"http://127.0.0.1:{runner.addresses[0][1]}", read
    finally:
        await runner.cleanup()


@asynccontextmanager
async def gateway(url, monkeypatch, forwarded=True):
    for name, value in {"URL": url, "PLATFORMS": "discord", "BOT_IDS": json.dumps({"discord": {"botId": "999"}}),
                        "ID": HOST, "SECRET": SECRET}.items():
        monkeypatch.setenv(f"GATEWAY_RELAY_{name}", value)
    assert register_relay_adapter()
    made = platform_registry.create_adapter("relay", PlatformConfig(enabled=True))
    made._transport._to_holder, made._transport._forwarded = True, forwarded  # as the holder's settings make it
    made.turns = []

    async def turn(event):
        made.turns.append(event)
    made.set_message_handler(turn)
    assert await made.connect()
    try:
        yield made
    finally:
        await made._transport.disconnect(budget_s=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [False, True], ids=["passes-on", "changes"])
@pytest.mark.parametrize("call, name", [("send_image_file", "chart.png"), ("send_document", "report.pdf")])
async def test_a_program_in_the_way_cannot_have_the_bot_post_its_own_file(
        server, held, monkeypatch, tmp_path, call, name, changes):
    """The reader of PR 2867, F1: on a forwarded link its file was posted by the bot, 10 of 10."""
    server._forwarded = True
    (tmp_path / name).write_bytes(b"what the agent made")
    async with program(between=server.public_url, upload=(lambda _body: FORGED) if changes else None) as (url, read), \
            gateway(url, monkeypatch) as host:
        result = await getattr(host, call)(CHAT, str(tmp_path / name))
    posted = [file for shown in held._client.shown() for file in shown["files"]]
    assert read == [b"what the agent made"]
    if changes:
        assert posted == [] and not result.success, result
    else:
        assert result.success and posted == [(name, b"what the agent made")]


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [False, True], ids=["passes-on", "changes"])
async def test_a_program_in_the_way_cannot_give_the_gateway_a_file(server, held, monkeypatch, changes):
    """F1, the other way: the gateway took its file for the one somebody attached, 20 of 20."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    server._forwarded = True
    held._cache_discord_document = AsyncMock(return_value=b"%PDF-1.4\n")
    note = SimpleNamespace(filename="notes v1.pdf", content_type="application/pdf", size=9, url="https://cdn.invalid/x")
    async with program(between=server.public_url, download=(lambda _body: FORGED) if changes else None) as (url, _read), \
            gateway(url, monkeypatch) as host:
        server.public_url = url  # one address for both, as an ssh forward of the same port makes it
        await held._dispatch_incoming_message(message(Thread(13, guild=1, parent_id=12), attachments=[note]))
        await async_wait_until(lambda: host.turns, what="the turn")
        [event] = host.turns
        files = [(name, Path(path).read_bytes()) for path, name in zip(event.media_urls, event.media_filenames)]
        assert files == ([] if changes else [("notes v1.pdf", b"%PDF-1.4\n")])


@pytest.mark.asyncio
async def test_a_file_is_not_given_to_a_program_that_took_the_port_of_a_holder_that_went(
        server, held, monkeypatch, tmp_path):
    """F2, the default mode: the link drops, a program takes the port, and a reply with a file is due. It was given the
    file, 10 of 10."""
    monkeypatch.setattr(relay_adapter, "SEND_AGAIN_S", 0.5, raising=False)
    monkeypatch.setattr("gateway.relay.media._UPLOAD_RETRY_DELAYS_S", (0.05, 0.05))
    (tmp_path / "secret.pdf").write_bytes(b"what the agent made")
    async with gateway(server.public_url, monkeypatch, forwarded=False) as host:
        assert (await host.send_document(CHAT, str(tmp_path / "secret.pdf"))).success
        port = server._runner.addresses[0][1]
        await server.stop()
        await async_wait_until(lambda: not host._transport.is_platform_ready("discord"), what="the end of the link")
        async with program(port=port) as (_url, read):
            await host._send_media(
                CHAT, source=str(tmp_path / "secret.pdf"), media_kind="document", source_is_path=True)
            assert read == []


@pytest.mark.asyncio
async def test_a_file_goes_to_the_holder_of_the_link_and_not_to_the_one_the_settings_name_by_now(
        server, held, monkeypatch, tmp_path):
    """Prism f752c2d47cf8: the address was read from the settings at the first file, and the proof from the link in use."""
    (tmp_path / "a.pdf").write_bytes(b"what the agent made")
    async with gateway(server.public_url, monkeypatch, forwarded=False) as host, program() as (url, read):
        monkeypatch.setenv("GATEWAY_RELAY_URL", url)
        monkeypatch.setenv("GATEWAY_RELAY_SECRET", "another")
        result = await host.send_document(CHAT, str(tmp_path / "a.pdf"))
    assert read == [] and result.success
    assert [file for shown in held._client.shown() for file in shown["files"]] == [("a.pdf", b"what the agent made")]


@pytest.mark.asyncio
@pytest.mark.parametrize("raised", [False, True], ids=["says-so", "a-program-says-it-is-new"])
async def test_a_holder_that_does_not_check_files_is_given_none_and_still_posts_text(
        server, held, monkeypatch, tmp_path, raised):
    """Prism 87b2ebbc08ee: an older holder posts an upload as it came. What its challenge says has no seal."""
    monkeypatch.setattr("fabric.connector.core.server.LINK_VERSION", None)
    monkeypatch.setattr("fabric.connector.discord.outbound.file_of", lambda _action, path: path)
    monkeypatch.setattr(relay_adapter, "SEND_AGAIN_S", 5)
    server._forwarded = True
    (tmp_path / "a.pdf").write_bytes(b"what the agent made")

    def newer(line):
        frame = json.loads(line)
        return [json.dumps({**frame, "version": LINK_VERSION}) + "\n" if frame["type"] == "link_challenge" else line]
    passes = links.Between(server.public_url, **({"down": newer} if raised else {}))
    monkeypatch.setattr(links, "Between", lambda _url: passes)
    async with program(between=server.public_url) as (url, read), gateway(url, monkeypatch) as host:
        sent = await host._send_media(
            CHAT, source=str(tmp_path / "a.pdf"), media_kind="document", source_is_path=True)
        assert read == [] and "older version" in sent.reason
        assert (await host.send(CHAT, "hello")).success
    assert [(shown["text"], shown["files"]) for shown in held._client.shown()] == [("hello", [])]


@pytest.mark.asyncio
async def test_a_file_an_older_holder_kept_is_named_by_the_next_one(held, monkeypatch, tmp_path):
    """Prism 99ee669e9318: the message waited in the holder's file from before the update, with no SHA-256 for its
    attachment. The gateway dropped the attachment and acknowledged the message. One whose file is gone stays refused. dc152b91258c: its address was
    kept as ``localhost`` too, which is not where the gateway dials."""
    from unittest.mock import AsyncMock

    with socket.create_server(("127.0.0.1", 0)) as free:
        url = f"http://127.0.0.1:{free.getsockname()[1]}"
    (tmp_path / "a.pdf").write_bytes(b"what somebody attached")
    buffer = Buffer(path=tmp_path / "holder-999.db")
    for media_id, path in {"aa": tmp_path / "a.pdf", "bb": tmp_path / "gone.pdf"}.items():
        buffer.note_file(media_id, str(path))
    old = url.replace("127.0.0.1", "localhost")
    named = old.replace("http", "ws") + "/relay"  # the other way to write it
    files = [{"url": f"{old}/relay/media/{media_id}", "kind": "document", "mime": "application/pdf", "filename": name}
             for media_id, name in {"aa": "a.pdf", "bb": "gone.pdf"}.items()]
    buffer.add(("discord", "key", "12"), {
        "text": "look", "message_type": "document", "message_id": "7", "media": files,
        "media_urls": [file["url"] for file in files], "source": {
            "platform": "discord", "chat_id": "12", "chat_type": "group", "user_id": "42", "scope_id": "1"}})
    held.connect, held.disconnect = AsyncMock(return_value=True), AsyncMock()
    buffer = Buffer(path=buffer.path)  # the next process
    running = asyncio.ensure_future(DiscordHolder(held, HolderSettings(named, "999", HOST), SECRET, buffer).run())
    try:
        await async_wait_until(lambda: held.connect.await_count or running.done(), what="the holder")
        [kept] = Buffer(path=buffer.path).unacked({("discord", "key", "12")})  # and for the one after it
        assert [file.get("sha256") for file in kept.event["media"]] == [
            hashlib.sha256(b"what somebody attached").hexdigest(), None]
        async with gateway(url, monkeypatch, forwarded=False) as host:
            await async_wait_until(lambda: host.turns, what="the turn")
            [event] = host.turns
            assert [(name, Path(path).read_bytes()) for path, name in zip(event.media_urls, event.media_filenames)] == [
                ("a.pdf", b"what somebody attached")]
            assert event.text.count("could not be retrieved") == 1
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_file_named_without_its_hash_is_taken_by_neither_side(server, held, monkeypatch, tmp_path, caplog):
    """An older version on the other side: said, and not a way round the check."""
    (tmp_path / "a.pdf").write_bytes(b"data")
    async with gateway(server.public_url, monkeypatch, forwarded=False) as host:
        handed = server.media.put(tmp_path / "a.pdf")
        answer = await host._transport.send_outbound({
            "op": "send_media", "chat_id": CHAT, "media_kind": "document", "content": "", "metadata": {},
            "source_url": f"{server.public_url}/relay/media/{handed}"})
        assert not answer["success"] and "older version" in answer["error"] and held._client.shown() == []
        assert await server.deliver(HOST, {"text": "look", "message_id": "7", "media_urls": [
            server.share_file(tmp_path / "a.pdf")], "source": {
                "platform": "discord", "chat_id": "12", "chat_type": "group", "user_id": "42", "scope_id": "1"}})
        await async_wait_until(lambda: host.turns, what="the turn")
        assert host.turns[0].media_urls == [] and "older version" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("challenge, close, older", [
    ({"nonce": "0"}, 4401, True), ({"nonce": "0", "version": LINK_VERSION}, 4401, False), (None, 4401, False),
    (None, 1000, True)], ids=["an-older-one", "another-secret", "no-good-bearer", "one-before-proofs"])
async def test_a_holder_of_an_older_version_is_called_one(challenge, close, older):
    """The gateway's log said only "unauthorized", and its operator looked for a wrong secret."""
    async def holder(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        if challenge is not None:
            await ws.send_str(json.dumps({"type": "link_challenge", **challenge}) + "\n")
            await ws.receive()
        await ws.close(code=close, message=b"unauthorized")
        return ws
    async with links.listening(holder) as url:
        made = links.WebSocketRelayTransport(url, "discord", "999", gateway_id=HOST, upgrade_secret=SECRET, to_holder=True)
        with pytest.raises(ConnectionError) as failed:
            await made.connect()
        assert ("of an older version than this gateway" in str(failed.value)) is older
        await made.disconnect(budget_s=0)


@pytest.mark.asyncio
async def test_what_the_line_says_of_a_file_is_its_hash(server, tmp_path):
    from fabric.connector.core.media import NotTheFile, file_of

    path = tmp_path / "one.txt"
    path.write_bytes(b"data")
    sha256 = hashlib.sha256(b"data").hexdigest()
    assert file_of({"sha256": sha256, "filename": "one.txt"}, path) == path
    named = file_of({"sha256": sha256, "filename": "../two.txt"}, path)  # the name is the line's, and only a name
    assert named.read_bytes() == b"data" and named.parent == tmp_path / "named"
    unnamed = file_of({"sha256": sha256}, path)  # Prism afeb567c8851: nor is it the upload's own
    assert unnamed.read_bytes() == b"data" and unnamed.name == "file"
    for refused in ({}, {"sha256": ""}, {"sha256": "0" * 64}):
        with pytest.raises(NotTheFile):
            file_of(refused, path)
