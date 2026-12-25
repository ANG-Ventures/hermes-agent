"""The receiver's door: one HTTP listener in front of the central store, and the client that calls it.

Every call is ``POST /<name>`` with a JSON object and answers a JSON value. The listener answers one call at a
time, which is what makes the store's one connection its one writer.

Every call, a read included, carries a credential in the ``wire.CALL_HEADER`` header: ``wire.sign_call`` over the
call's name, its body and the time, made with a key of the keyring the receiver checks grants against. A call
without one is answered 401 and reaches nothing in the store. The trusted computers hold the keys; the network the
door listens on also carries computers that are not trusted. The calls travel as plain HTTP: the credential says who
may call, it hides nothing from a computer that can read the wire.

The credential is made over the body, so the body is read before it can be checked. A call therefore says how long
its body is, and one that does not, or names more than ``MAX_BODY_BYTES``, is refused before a byte of it is read.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import time
import urllib.request
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from fabric.contracts import wire

from .store import CentralStore

logger = logging.getLogger(__name__)

#: The longest body the door reads: 2 GiB. The largest whole session on the Studio is 495 MB of message columns
#: (measured 2026-12-25 over the default profile's store; the next is 375 MB). Four times that is the room left
#: for what JSON adds to it and for the summary tree a whole-session batch carries beside the rows.
MAX_BODY_BYTES = 2 * 1024 ** 3

#: call name -> what it does with the store and the call's JSON object.
CALLS: dict[str, Callable[[CentralStore, Mapping[str, Any]], Any]] = {
    "push": lambda store, args: store.push(args),
    "position": lambda store, args: store.position(args["session_id"]),
    "session": lambda store, args: store.export_session(args["session_id"]),
    "manifest": lambda store, args: store.manifest(args["session_id"], args.get("epoch")),
    "tails": lambda store, args: store.tails(),
    "tail": lambda store, args: store.tail_rows(args["tail_id"]),
    "keep": lambda store, args: store.keep_tail(args["tail_id"]),
    "purge": lambda store, args: store.purge_tails(args["older_than_ms"]),
}


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def listen(store: CentralStore, host: str, port: int) -> HTTPServer:
    """A listener on *host*:*port* that answers CALLS from *store*; the caller runs ``serve_forever()``.
    ValueError for a *host* other than loopback when the store's keyring is empty."""
    if not _loopback(host) and not store.keyed:
        raise ValueError(f"{host} is not loopback, and with no key in the keyring no call can be checked")

    class Handler(BaseHTTPRequestHandler):
        timeout = 30    # a caller that stops sending must not hold the one writer

        def do_POST(self) -> None:
            name = self.path.lstrip("/")
            call = CALLS.get(name)
            if call is None:
                return self._answer(404, {"error": f"no such call: {self.path}"})
            length = self.headers.get("Content-Length", "")
            if not (length.isascii() and length.isdigit()):
                return self._refuse_unread(400, f"Content-Length: must be the body's length in bytes, not {length!r}")
            if int(length) > MAX_BODY_BYTES:
                return self._refuse_unread(413, f"Content-Length: at most {MAX_BODY_BYTES} bytes are read")
            try:
                body = self.rfile.read(int(length))
                refused = store.refuses_call(self.headers.get(wire.CALL_HEADER), name, body)
                if refused:
                    logger.warning("call %s from %s not let in: %s", name, self.client_address[0], refused[0])
                    return self._answer(401, {"error": refused[0]})
                args = json.loads(body)
                answer = call(store, args)
            except (ValueError, KeyError, TypeError) as error:
                return self._answer(400, {"error": f"{type(error).__name__}: {error}"})
            if self.path == "/push" and answer["result"] not in ("applied", "repeat"):
                session = args.get("session_id") if isinstance(args, dict) else None
                logger.warning("push for session %s %s: %s", session, answer["result"], answer["reason"])
            return self._answer(200, answer)

        def _refuse_unread(self, status: int, why: str) -> None:
            logger.warning("call %s from %s not read: %s", self.path, self.client_address[0], why)
            self.close_connection = True    # the body was not read: nothing more is taken from this caller
            self._answer(status, {"error": why})

        def _answer(self, status: int, value: Any) -> None:
            body = json.dumps(value).encode("ascii")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            """Four pushes a second is not worth a line each; what was not applied is logged above."""

    return HTTPServer((host, port), Handler)


def call(url: str, name: str, args: Mapping[str, Any], key_id: str, key: bytes, *, timeout_s: float = 60.0) -> Any:
    """The receiver at *url*'s answer to call *name*, signed now with *key*, which the receiver's keyring names
    *key_id*. ``OSError`` when it cannot be reached or refuses the call."""
    body = json.dumps(args).encode("ascii")
    credential = wire.sign_call(name, body, _now_ms(), key_id, key)
    request = urllib.request.Request(f"{url.rstrip('/')}/{name}", data=body, method="POST", headers={
        "Content-Type": "application/json", wire.CALL_HEADER: credential})
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        return json.loads(response.read())
