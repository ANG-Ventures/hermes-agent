"""The central computer: the receiver with search, a fallback copy, the coordinator, and the TLS front before them."""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import shutil
import signal
import socket
import socketserver
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from tests.waiting import wait_until

from .side import BIG, KEY_ID, SETTLE_S, Side, expect


def _free_port() -> int:
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# ---- the front: TLS on the network, the plain door behind it on loopback

def certificate(where: Path, address: str) -> Path:
    """A certificate for *address*, good for a day, with its key beside it in key.pem."""
    cert = where / "cert.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-days", "1", "-subj", "/CN=fabric-rig", "-addext", f"subjectAltName=IP:{address}", "-keyout",
                    cert.with_name("key.pem"), "-out", cert], check=True, capture_output=True, timeout=60)
    return cert


class Front(socketserver.ThreadingTCPServer):
    """Passes each HTTP call to 127.0.0.1:*port*; with a *token*, only one that shows it, for a door that checks no
    credential itself. ``cut`` set to "request" passes half of the next big push on, and "answer" passes pushes on and
    withholds the first answer that says "applied"; both then call ``on_cut`` and hang up."""

    daemon_threads, allow_reuse_address = True, True

    def __init__(self, address: str, port: int, cert: Path, on_cut: Callable[[], None] = lambda: None,
                 token: str = "") -> None:
        super().__init__((address, 0), _Relay)
        self.port, self.on_cut, self.cut, self.was_cut = port, on_cut, "", threading.Event()
        self.credential = f"Bearer {token}".encode() if token else b""
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(cert, cert.with_name("key.pem"))
        self.url = f"https://{address}:{self.server_address[1]}"
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A caller or a door that is gone is what the rig is about."""


def _applied(answer: bytes) -> bool:
    head, _, body = answer.partition(b"\r\n\r\n")
    return head.split(b" ", 2)[1] == b"200" and json.loads(body)["result"] == "applied"


class _Relay(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        front: Any = self.server
        with front.tls.wrap_socket(self.request, server_side=True) as caller, caller.makefile("rb") as sent:
            head = b""
            while not head.endswith(b"\r\n\r\n"):
                line = sent.readline()
                if not line:
                    return
                head += line
            length = int(re.search(rb"(?i)content-length: (\d+)", head)[1])
            shown = re.search(rb"(?i)\r\nauthorization: ([^\r]*)\r\n", head)
            if front.credential and not (shown and hmac.compare_digest(shown[1], front.credential)):
                sent.read(min(length, 1 << 16))         # closing on unread bytes would reset the connection
                return caller.sendall(b"HTTP/1.0 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
            push = head.startswith(b"POST /push ")
            half = push and front.cut == "request" and length > BIG // 2
            with socket.create_connection(("127.0.0.1", front.port), timeout=60) as door:
                door.sendall(head + sent.read(length // 2 if half else length))
                if half:
                    return self.hang_up(front)
                answer = b"".join(iter(lambda: door.recv(1 << 16), b""))
            if push and front.cut == "answer" and _applied(answer):
                return self.hang_up(front)
            caller.sendall(answer)

    @staticmethod
    def hang_up(front: Any) -> None:
        front.cut = ""
        front.on_cut()
        front.was_cut.set()


class Central(Side):
    """The receiver, a fallback copy of its store, and the coordinator."""

    def start(self, address: str, hermes_home: str) -> dict[str, Any]:
        cert = certificate(self.root, address)
        self.port, coordinator, copy = _free_port(), _free_port(), _free_port()
        key = self._start_coordinator(Path(hermes_home), coordinator)
        (self.root / "keys.json").write_text(json.dumps({KEY_ID: key}))
        self.receiver_up()
        self.front = Front(address, self.port, cert, lambda: self.end("receiver", signal.SIGKILL))
        self.copy_port, token = copy, secrets.token_hex(16)
        return {"receiver": self.front.url, "copy": Front(address, copy, cert).url, "key": key,
                "coordinator": Front(address, coordinator, cert, token=token).url, "token": token, "cert": cert.read_text()}

    def _start_coordinator(self, tree: Path, port: int) -> str:
        """allocd itself over a fleet root of its own, with session leases switched on. Its signing key, in hex."""
        base = self.root / "coordinator"
        fleet, receipt = base / "root", base / "receipt"
        base.mkdir()
        env = {**os.environ, "HOME": str(fleet), "ALLOCATION_HOME": str(fleet), "PLACEMENT_ROOT_RECEIPT": str(receipt),
               "FLEET_PAUSE_HOME": str(fleet), "EPISODE_PAGER_STATE_DIR": str(fleet / "pager"),
               "FLEET_DRILL": "t_14ebdae0"}
        allocd = [sys.executable, tree / "scripts/allocd.py", "--home", fleet]

        def once(*args: Any) -> None:
            done = subprocess.run([*map(str, allocd), *map(str, args)], env=env, capture_output=True, text=True, timeout=60,
                                  check=False)
            expect(done.returncode == 0, f"allocd {args[0]}: {done.stderr}")
        once("--provision-root", "--durable-anchor", base, "--root-receipt", receipt)
        (fleet / "config").mkdir(exist_ok=True)
        shutil.copy(tree / "config/fleet-hosts.json", fleet / "config")
        once("--mint-grant-key", KEY_ID)
        leases = fleet / "var/alloc/fabric"
        (leases / "session-leases-on.json").write_text(json.dumps({"sign_with": KEY_ID}))
        self.spawn("coordinator", [*allocd, "--port", port], env=env)
        wait_until(lambda: "allocd pid" in self.log("coordinator"), 30, 0.05, "the coordinator")
        return (leases / "grant-keys" / KEY_ID).read_text().strip()

    def _serve(self, name: str, port: int, *args: Any) -> None:
        self.spawn(name, [sys.executable, "-m", "fabric.search", *args, "--keys", self.root / "keys.json", "--listen", port])

        def listens() -> bool:
            with closing(socket.socket()) as probe:
                return probe.connect_ex(("127.0.0.1", port)) == 0
        wait_until(listens, 60, 0.05, name)

    def receiver_up(self) -> None:
        self._serve("receiver", self.port, "serve", "--store", self.root / "central.db")

    def copy_up(self) -> None:
        """A page-level copy as it stands now, as the process that keeps a fallback leaves it, and its door."""
        store, as_of = self.root / "copy.db", self.root / "as-of.json"
        as_of.write_text(json.dumps({"as_of_ms": time.time_ns() // 1_000_000}))
        with closing(sqlite3.connect(self.root / "central.db")) as live, closing(sqlite3.connect(store)) as copy:
            live.backup(copy)
        store.chmod(0o444)
        self._serve("copy", self.copy_port, "copy", "--store", store, "--as-of", as_of)

    def cut_next(self, where: str) -> None:
        self.front.was_cut.clear()
        self.front.cut = where

    def cut_done(self) -> None:
        expect(self.front.was_cut.wait(SETTLE_S), "no push came to be cut")

    def stored(self, session: str, text: str) -> int:
        """How many rows of *session* with *text* the store has on disk; for when the receiver is down."""
        with closing(sqlite3.connect(f"file:{self.root}/central.db?mode=ro", uri=True)) as store:
            return store.execute("SELECT COUNT(*) FROM copy_rows WHERE session_id = ? AND tail_id = 0 "
                                 "AND instr(row, ?)", (session, text)).fetchone()[0]
