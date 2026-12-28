"""The receiver's door: one HTTP listener in front of the central store, and the client that calls it.

Every call is ``POST /<name>`` with a JSON object and answers a JSON value. Each caller is read on a thread of
its own, so one that sends slowly, or nothing, delays no other. The store is reached under one lock, one call at a
time, whichever thread holds it: that is what keeps the store's one connection its one writer.

Every call, a read included, carries a credential in the ``wire.CALL_HEADER`` header: ``wire.sign_call`` over the
call's name, its body and the time, made with a key of the keyring the receiver checks grants against. A call
without one is answered 401 and reaches nothing in the store. The trusted computers hold the keys; the network the
door listens on also carries computers that are not trusted. The calls travel as plain HTTP: the credential says who
may call, it hides nothing from a computer that can read the wire.

The credential names the body's length and digest and is signed over both, so the door knows the caller from the
header alone. A call says how long its body is; one that does not, that names more than ``MAX_BODY_BYTES``, or whose
credential does not verify for that name and length, is refused before a byte of its body is read, and a caller the
door does not know by ``UNKNOWN_CALLER_S`` after it connected is cut off. Only a body whose header verified is read,
and it is checked against the signed digest before it reaches the store.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import socket
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from typing import Any

from fabric.contracts import wire

from .store import CentralStore

logger = logging.getLogger(__name__)

#: The longest body the door reads: 2 GiB. The largest whole session on the Studio is 495 MB of message columns
#: (measured 2026-12-25 over the default profile's store; the next is 375 MB). Four times that is the room left
#: for what JSON adds to it and for the summary tree a whole-session batch carries beside the rows.
MAX_BODY_BYTES = 2 * 1024 ** 3

#: How long a caller may take, from its connection, to send a header whose credential verifies. Then it is cut
#: off, whatever it has sent: a computer without a key costs the door one thread for these seconds and no more.
UNKNOWN_CALLER_S = 3.0

#: call name -> what it does with the store and the call's JSON object.
CALLS: dict[str, Callable[[CentralStore, Mapping[str, Any]], Any]] = {
    "push": lambda store, args: store.push(args),
    "position": lambda store, args: store.position(args["session_id"]),
    "session": lambda store, args: store.export_session(args["session_id"]),
    "manifest": lambda store, args: store.manifest(args["session_id"], args.get("epoch")),
    "tails": lambda store, args: store.tails(),
    "tail": lambda store, args: store.tail_rows(args["tail_id"]),
    "tail_tree": lambda store, args: store.tail_tree(args["tail_id"]),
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

    one_writer = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        timeout = 30    # between two reads from a caller whose header verified; it holds its own thread only

        def setup(self) -> None:
            super().setup()
            self._cut_off = threading.Timer(UNKNOWN_CALLER_S, self._hang_up)
            self._cut_off.daemon = True
            self._cut_off.start()

        def finish(self) -> None:
            self._cut_off.cancel()
            super().finish()

        def _hang_up(self) -> None:
            try:
                self.connection.shutdown(socket.SHUT_RDWR)      # ends whatever read this caller's thread waits in
            except OSError:
                pass                                            # it is gone already

        def do_POST(self) -> None:
            name = self.path.lstrip("/")
            call = CALLS.get(name)
            if call is None:
                return self._refuse_unread(404, f"no such call: {self.path}")
            length = self.headers.get("Content-Length", "")
            if not (length.isascii() and length.isdigit()):
                return self._refuse_unread(400, f"Content-Length: must be the body's length in bytes, not {length!r}")
            if len(length) > 19 or int(length) > MAX_BODY_BYTES:    # int() itself refuses thousands of digits
                return self._refuse_unread(413, f"Content-Length: at most {MAX_BODY_BYTES} bytes are read")
            credential = self.headers.get(wire.CALL_HEADER, "")
            refused = store.refuses_caller(credential, name, int(length))
            if refused:
                return self._refuse_unread(401, refused[0])
            self._cut_off.cancel()                                  # a caller with a key: its body is waited for
            try:
                body = self.rfile.read(int(length))
                refused = wire.verify_call_body(credential, body)
                if refused:
                    logger.warning("call %s from %s not let in: %s", name, self.client_address[0], refused[0])
                    return self._answer(401, {"error": refused[0]})
                args = json.loads(body)
                with one_writer:
                    answer = call(store, args)
            except (ValueError, KeyError, TypeError) as error:
                return self._answer(400, {"error": f"{type(error).__name__}: {error}"})
            if self.path == "/push" and answer["result"] not in ("applied", "repeat"):
                session = args.get("session_id") if isinstance(args, dict) else None
                logger.warning("push for session %s %s: %s", session, answer["result"], answer["reason"])
            return self._answer(200, answer)

        def _refuse_unread(self, status: int, why: str) -> None:
            """Answer a caller whose body is not read. What it is still sending is taken and thrown away until
            ``_cut_off`` ends it: closing on unread bytes would reset the connection under the answer."""
            logger.warning("call %s from %s not read: %s", self.path, self.client_address[0], why)
            self.close_connection = True
            try:
                self._answer(status, {"error": why})
                self.connection.shutdown(socket.SHUT_WR)
                while self.connection.recv(65536):
                    pass
            except OSError:
                pass                                            # cut off, or gone before the answer

        def _answer(self, status: int, value: Any) -> None:
            body = json.dumps(value).encode("ascii")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            """Four pushes a second is not worth a line each; what was not applied is logged above."""

    return ThreadingHTTPServer((host, port), Handler)


def call(url: str, name: str, args: Mapping[str, Any], key_id: str, key: bytes, *, timeout_s: float = 60.0) -> Any:
    """The receiver at *url*'s answer to call *name*, signed now with *key*, which the receiver's keyring names
    *key_id*. ``OSError`` when it cannot be reached or refuses the call, or the body is longer than it reads."""
    body = json.dumps(args).encode("ascii")
    if len(body) > MAX_BODY_BYTES:
        raise OSError(f"call {name}: its body is {len(body)} bytes, and at most {MAX_BODY_BYTES} bytes are read")
    credential = wire.sign_call(name, body, _now_ms(), key_id, key)
    request = urllib.request.Request(f"{url.rstrip('/')}/{name}", data=body, method="POST", headers={
        "Content-Type": "application/json", wire.CALL_HEADER: credential})
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        return json.loads(response.read())
