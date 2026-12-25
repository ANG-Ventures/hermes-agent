"""The receiver's door: one HTTP listener in front of the central store, and the client that calls it.

Every call is ``POST /<name>`` with a JSON object and answers a JSON value. The listener answers one call at a
time, which is what makes the store's one connection its one writer.
"""
from __future__ import annotations

import json
import logging
import urllib.request
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from .store import CentralStore

logger = logging.getLogger(__name__)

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


def listen(store: CentralStore, host: str, port: int) -> HTTPServer:
    """A listener on *host*:*port* that answers CALLS from *store*; the caller runs ``serve_forever()``."""

    class Handler(BaseHTTPRequestHandler):
        timeout = 30    # a caller that stops sending must not hold the one writer

        def do_POST(self) -> None:
            call = CALLS.get(self.path.lstrip("/"))
            if call is None:
                return self._answer(404, {"error": f"no such call: {self.path}"})
            try:
                args = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                answer = call(store, args)
            except (ValueError, KeyError, TypeError) as error:
                return self._answer(400, {"error": f"{type(error).__name__}: {error}"})
            if self.path == "/push" and answer["result"] not in ("applied", "repeat"):
                session = args.get("session_id") if isinstance(args, dict) else None
                logger.warning("push for session %s %s: %s", session, answer["result"], answer["reason"])
            return self._answer(200, answer)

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


def call(url: str, name: str, args: Mapping[str, Any], *, timeout_s: float = 60.0) -> Any:
    """The receiver at *url*'s answer to call *name*. ``OSError`` when it cannot be reached or refuses the call."""
    request = urllib.request.Request(f"{url.rstrip('/')}/{name}", data=json.dumps(args).encode("ascii"),
                                     headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        return json.loads(response.read())
