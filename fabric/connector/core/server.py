"""The listening end of ``gateway.relay_url``: session hosts dial it, prove who they are and say hello.

It knows links, not chats. Which host gets which chat, the buffer and the acknowledgements plug in through
``handlers``, ``on_link_ready`` and ``on_link_down``; what a host asks the platform to do goes to ``outbound``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import ssl
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Optional

from aiohttp import WSMsgType, web

from gateway.relay.descriptor import CapabilityDescriptor
from gateway.relay.link_seal import FORWARDED, LINK_VERSION, PROOF_WAIT_S, LinkSeal, NotSealed, tcp_link
from hermes_cli.urllib_security import require_tls_or_loopback

from .auth import UNAUTHORIZED, LinkRefused, SecretsFor, link_seal, verify_token
from .contract import CONTRACT_VERSION, encode_frame
from .media import MediaShelf

logger = logging.getLogger(__name__)

#: Close code for a link whose secret is wrong, missing or revoked (contract section 6.1).
UNAUTHORIZED_CLOSE = 4401
#: Close code for a link whose bearer was good and that is not proven to be the gateway's own: its proof did not come
#: in time (a slow gateway, or an older one), was made for another connection, or a line came without the link's seal.
NOT_PROVEN_CLOSE, NOT_PROVEN = 4408, "no link_proof in time"
OTHER_LINK = "the proof is of another connection; is holder.forwarded the same on both sides?"
_HEARTBEAT_S = 60.0

Frame = dict[str, Any]


@dataclass(eq=False)
class Link:
    """One authenticated session host connection. ``fronts`` maps each platform it said hello for to the bot id."""

    gateway_id: str
    ws: web.WebSocketResponse
    #: Both ends proved themselves with it; it is on every line (``gateway.relay.link_seal``).
    seal: LinkSeal
    fronts: dict[str, str] = field(default_factory=dict)
    #: Counts the links this connector accepted: a link a newer one replaced has the lower number.
    generation: int = 0
    #: The address it dialled from, for the log.
    remote: str = ""

    @property
    def name(self) -> str:
        """Who this link is, for a log line about what it asked."""
        return f"{self.gateway_id}#{self.generation}@{self.remote or '?'}"

    async def send(self, frame: Mapping[str, Any]) -> bool:
        """Write one frame. True means written to the socket, not received: only an ack proves that."""
        line = encode_frame(frame)
        if self.ws.closed:
            return False
        try:
            await self.ws.send_str(self.seal.seal(line.rstrip()) + "\n")
        except (ConnectionError, RuntimeError):  # the socket closed under the write
            return False
        return True


async def ws_send(ws: web.WebSocketResponse, frame: Mapping[str, Any]) -> bool:
    """Write one frame of the login, which has no seal yet. False: the socket is closed."""
    try:
        await ws.send_str(encode_frame(frame))
    except (ConnectionError, RuntimeError):
        return False
    return True


FrameHandler = Callable[[Link, Frame], Awaitable[None]]
#: Carries out one ``outbound`` frame and returns the contract's result dict.
OutboundHandler = Callable[[Link, Frame], Awaitable[dict[str, Any]]]


class ConnectorServer:
    """Accepts session host links for the bots given to :meth:`front`.

    ``handlers`` maps a frame type to its coroutine; a type with no handler is ignored. ``going_idle`` has none
    here on purpose: its ack promises that later messages are buffered, so whoever buffers must send it.
    """

    def __init__(self, secrets_for: SecretsFor, *, public_url: Optional[str] = None, forwarded: bool = False) -> None:
        self._secrets_for = secrets_for
        self._forwarded = forwarded  # an ssh forward or a proxy carries every link
        #: Base URL session hosts dial (``gateway.relay_url``); media references are built on it.
        self.public_url = require_tls_or_loopback(public_url).rstrip("/") if public_url else ""
        self.media = MediaShelf()
        self.outbound: Optional[OutboundHandler] = None
        self.on_link_ready: Optional[Callable[[Link, str], Awaitable[None]]] = None
        #: Called with the older and the newer link when a gateway dialled while its earlier link was open.
        self.on_link_replaced: Optional[Callable[[Link, Link], None]] = None
        #: Also called for a link a newer one replaced; ``link_for`` then already names the newer one.
        self.on_link_down: Optional[Callable[[Link], Awaitable[None]]] = None
        self.handlers: dict[str, FrameHandler] = {"hello": self._on_hello, "outbound": self._on_outbound}
        self._fronted: dict[str, tuple[str, CapabilityDescriptor]] = {}
        self._links: dict[str, Link] = {}
        self._accepted = 0
        self._tasks: set[asyncio.Task[Any]] = set()
        self._runner: Optional[web.AppRunner] = None
        #: Further HTTP routes may be added before :meth:`start`.
        self.app = web.Application()
        self.app.router.add_get("/relay", self._relay)
        self.app.router.add_get("/relay/media/{media_id}", self._get_media)

    # -- lifecycle ----------------------------------------------------------------------------------------------------
    def front(self, bot_id: str, descriptor: CapabilityDescriptor) -> None:
        """Answer hellos for this bot with *descriptor*."""
        if descriptor.contract_version != CONTRACT_VERSION:
            raise ValueError(f"descriptor speaks contract {descriptor.contract_version}, this connector {CONTRACT_VERSION}")
        self._fronted[descriptor.platform] = (bot_id, descriptor)

    async def start(self, host: str, port: int, ssl_context: Optional[ssl.SSLContext] = None) -> None:
        """Listen. Plain HTTP is refused off loopback unless ``public_url`` names the TLS front door."""
        scheme = "https" if ssl_context else "http"
        if not self.public_url:
            require_tls_or_loopback(f"{scheme}://{host}")
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, host, port, ssl_context=ssl_context).start()
        if not self.public_url:
            self.public_url = f"{scheme}://{host}:{self._runner.addresses[0][1]}"

    async def stop(self) -> None:
        await asyncio.gather(*(link.ws.close(code=1001, message=b"connector stopping")
                               for link in list(self._links.values())))
        for task in list(self._tasks):
            task.cancel()
        if self._runner is not None:
            await self._runner.cleanup()

    # -- delivery -----------------------------------------------------------------------------------------------------
    def link_for(self, gateway_id: str) -> Optional[Link]:
        return self._links.get(gateway_id)

    def is_current(self, link: Link) -> bool:
        """False for a link that a newer one of its gateway replaced, or that closed."""
        return self._links.get(link.gateway_id) is link

    async def deliver(self, gateway_id: str, event: Mapping[str, Any], buffer_id: Optional[str] = None) -> bool:
        """Push one inbound event to a session host. False: no ready link for the event's platform, or it closed."""
        link = self._links.get(gateway_id)
        if link is None or event["source"]["platform"] not in link.fronts:
            return False
        return await link.send(self.inbound_frame(event, buffer_id))

    @staticmethod
    def inbound_frame(event: Mapping[str, Any], buffer_id: Optional[str] = None) -> Frame:
        """The frame that carries *event* to a session host."""
        frame: Frame = {"type": "inbound", "event": event}
        if buffer_id is not None:
            frame["bufferId"] = buffer_id
        return frame

    def share_file(self, path: str) -> str:
        """A URL on this connector where an authenticated session host can fetch *path*."""
        return f"{self.public_url}/relay/media/{self.media.put(path)}"

    # -- HTTP ---------------------------------------------------------------------------------------------------------
    def authenticate(self, request: web.Request) -> str:
        """The calling gateway's id; raises :class:`LinkRefused`."""
        return verify_token(request.headers.get("Authorization"), self._secrets_for)

    async def _get_media(self, request: web.Request) -> web.StreamResponse:
        try:
            self.authenticate(request)
        except LinkRefused as refused:
            return web.json_response({"error": str(refused)}, status=401)
        path = self.media.get(request.match_info["media_id"])
        return web.FileResponse(path) if path else web.json_response({"error": "no such media"}, status=404)

    async def _relay(self, request: web.Request) -> web.StreamResponse:
        ws = web.WebSocketResponse(heartbeat=_HEARTBEAT_S, compress=False)
        await ws.prepare(request)
        try:
            gateway_id = self.authenticate(request)
        except LinkRefused as refused:
            logger.warning("connector: link from %s refused: %s", request.remote, refused)
            await ws.close(code=UNAUTHORIZED_CLOSE, message=str(refused).encode())
            return ws
        # The bearer says nothing of who shows it: a process that caught it (the gateway dials whoever listens on
        # its port) opened a link with it. Both sides prove on this socket that they have the secret, before the
        # link counts for anything, the gateway's current link included.
        seal = await self._proven(request.remote, ws, gateway_id)
        if seal is None:
            return ws
        self._accepted += 1
        link = Link(gateway_id, ws, seal, generation=self._accepted, remote=str(request.remote or ""))
        older = self._links.get(gateway_id)
        self._links[gateway_id] = link
        if older is not None:  # the host dialled again; its old socket is dead or about to be
            if self.on_link_replaced is not None and not older.ws.closed:
                self.on_link_replaced(older, link)
            self.spawn(older.ws.close(message=b"replaced by a newer link"))
        try:
            async for message in ws:
                if message.type is WSMsgType.TEXT:
                    for line in filter(str.strip, message.data.split("\n")):
                        await self._on_line(link, seal.open(line))
        except NotSealed as forged:
            logger.warning("connector: link %s refused: %s. A program between the two, or one that passed the login "
                           "on, wrote it: nothing of it was taken", link.name, forged)
            await ws.close(code=NOT_PROVEN_CLOSE, message=str(forged).encode())
        finally:
            if self._links.get(gateway_id) is link:
                del self._links[gateway_id]
            if self.on_link_down is not None:
                await self.on_link_down(link)
        return ws

    async def _proven(self, remote: Optional[str], ws: web.WebSocketResponse, gateway_id: str) -> Optional[LinkSeal]:
        """This link's seal, once the caller has proved that it is *gateway_id* on this very connection, and this
        side has proved itself to it. None for any other caller: that is logged, and *ws* is closed."""
        nonce, seal = secrets.token_hex(16), None
        here = FORWARDED if self._forwarded else tcp_link(ws.get_extra_info("peername"), ws.get_extra_info("sockname"))
        answer = await self._answer_to_challenge(ws, nonce)
        if answer is None:
            code, why = NOT_PROVEN_CLOSE, NOT_PROVEN
            said = (f"it did not prove on the link in {PROOF_WAIT_S:.0f} s that it has the secret (a gateway of an "
                    "older version cannot)")
        elif (seal := link_seal(gateway_id, nonce, answer, self._secrets_for)) is None:
            code, why, said = UNAUTHORIZED_CLOSE, UNAUTHORIZED, "its proof is not of the secret"
        elif answer.get("link") != here:
            code, why = NOT_PROVEN_CLOSE, OTHER_LINK
            said = (f"the gateway made that proof for another connection ({answer.get('link')}, this one is {here}): a "
                    "program on the port the gateway dials passes its login on, or platforms.discord.holder.forwarded "
                    "is not the same on both sides")
        elif await ws_send(ws, {"type": "link_proven", "proof": seal.proof()}):
            return seal
        else:
            return None
        logger.warning("connector: link from %s as %s refused: its bearer was good, and %s", remote, gateway_id, said)
        await ws.close(code=code, message=why.encode())
        return None

    async def _answer_to_challenge(self, ws: web.WebSocketResponse, nonce: str) -> Optional[Frame]:
        """What the caller answers the challenge *nonce* with; None when that is no proof, or not in time."""
        if not await ws_send(ws, {"type": "link_challenge", "nonce": nonce, "version": LINK_VERSION}):
            return None
        try:
            async with asyncio.timeout(PROOF_WAIT_S):
                frame = json.loads((await ws.receive()).data)
        except (TimeoutError, ValueError, TypeError):
            return None
        return frame if isinstance(frame, dict) and frame.get("type") == "link_proof" else None

    # -- frames -------------------------------------------------------------------------------------------------------
    async def _on_line(self, link: Link, line: str) -> None:
        try:
            frame = json.loads(line)
            handler = self.handlers.get(frame["type"])
        except (ValueError, TypeError, KeyError):
            logger.warning("connector: malformed frame from %s skipped", link.gateway_id)
            return
        if handler is None:
            logger.debug("connector: no handler for %s frame from %s", frame["type"], link.gateway_id)
            return
        try:
            await handler(link, frame)
        except Exception:  # health: allow BLE001 -- one bad frame must not cost the host its link
            logger.exception("connector: %s frame from %s failed", frame["type"], link.gateway_id)

    async def _on_hello(self, link: Link, frame: Frame) -> None:
        platform, bot_id = str(frame.get("platform") or ""), str(frame.get("botId") or "")
        fronted_bot, descriptor = self._fronted.get(platform, (None, None))
        if descriptor is None or bot_id != fronted_bot:
            logger.warning("connector: %s asked for %s bot %r, which is not held here; check its "
                           "GATEWAY_RELAY_PLATFORMS and GATEWAY_RELAY_BOT_IDS", link.gateway_id, platform, bot_id)
            return
        if not await link.send({"type": "descriptor", "descriptor": json.loads(descriptor.to_json()),
                                "link_version": LINK_VERSION}):  # again, and under the seal: the challenge has none
            return
        link.fronts[platform] = bot_id
        if self.on_link_ready is not None:
            await self.on_link_ready(link, platform)

    async def _on_outbound(self, link: Link, frame: Frame) -> None:
        # Off the reader: a slow platform call must not hold back this host's other frames.
        self.spawn(self._answer(link, frame))

    async def _answer(self, link: Link, frame: Frame) -> None:
        platform = frame.get("platform")
        if platform and link.fronts.get(platform) != str(frame.get("botId") or ""):
            result: dict[str, Any] = {"success": False, "error": f"this link does not front that {platform} bot"}
        elif self.outbound is None:
            result = {"success": False, "error": "this connector does not send"}
        else:
            try:
                result = await self.outbound(link, frame)
            except Exception:  # health: allow BLE001 -- the host waits for an answer, whatever failed
                logger.exception("connector: outbound frame from %s failed", link.gateway_id)
                # The platform call may have landed before the failure, so the host must not simply resend.
                result = {"success": False, "error": "connector failed during the action", "ambiguous": True}
        await link.send({"type": "outbound_result", "requestId": frame.get("requestId"), "result": result})

    def spawn(self, work: Awaitable[Any]) -> asyncio.Future[Any]:
        """Run *work* beside the links; :meth:`stop` cancels what still runs."""
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task
