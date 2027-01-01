"""The rig of the Discord holder tests: a REAL gateway and a REAL ``python -m fabric.connector`` with a home of
its own, the real adapter and discord.py against the Discord stand-in, and a forward that can stand between them.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from typing import Any

import hermes_yaml as yaml

from tests import rig_parent_watch
from tests.e2e.core.platforms._contract import merge
from tests.e2e.core.platforms._drv_discord import DiscordDriver
from tests.e2e.core.platforms._helpers import Director, GatewayUnderTest, hermetic_env
from tests.e2e.core.platforms._sdk import require_sdk
from tests.fakes.fake_llm_provider import FakeLLMServer
from tests.fakes.platforms._standin import wait_until
from tests.fakes.platforms.discord_standin import BOT_ID

SECRET = "holder-e2e-" + "s" * 32


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class _Forward:
    """A TCP forward from a port of its own to *port*, in the place of the ssh forward between the gateway's
    computer and the holder's. ``cut("refused")`` is the forward gone (ssh exited: its connections close, new ones
    are refused); ``cut("stalled")`` is the network under it gone dark (nothing closes, no byte arrives, a new
    connection opens and hears nothing). ``restore()`` lets what a stalled connection still held flow on."""

    def __init__(self, port: int) -> None:
        self._to, self.port = port, _free_port()
        self._lock, self._flowing = threading.Lock(), threading.Event()
        self._pairs: list[tuple[socket.socket, socket.socket]] = []
        self._listener: socket.socket | None = None
        self._flowing.set()
        self._listen()

    def _listen(self) -> None:
        self._listener = socket.create_server(("127.0.0.1", self.port), reuse_port=False)
        threading.Thread(target=self._accept, args=(self._listener,), daemon=True).start()

    def _accept(self, listener: socket.socket) -> None:
        while True:
            self._flowing.wait()
            try:
                near, _ = listener.accept()
            except OSError:
                return
            self._flowing.wait()                                 # a connection opened in the dark waits with it
            try:
                far = socket.create_connection(("127.0.0.1", self._to), timeout=5)
                far.settimeout(None)
            except OSError:
                near.close()
                continue
            with self._lock:
                self._pairs.append((near, far))
            for source, sink in ((near, far), (far, near)):
                threading.Thread(target=self._pump, args=(source, sink), daemon=True).start()

    def _pump(self, source: socket.socket, sink: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while data := source.recv(65536):
                self._flowing.wait()
                sink.sendall(data)
        for one in (source, sink):
            with contextlib.suppress(OSError):
                one.shutdown(socket.SHUT_RDWR)
            one.close()

    def cut(self, how: str) -> None:
        if how == "stalled":
            self._flowing.clear()
            return
        assert how == "refused", how
        with self._lock:
            pairs, self._pairs = self._pairs, []
        if self._listener is not None:
            # shutdown wakes the thread in accept(); close alone leaves the port listening until it returns
            with contextlib.suppress(OSError):
                self._listener.shutdown(socket.SHUT_RDWR)
            self._listener.close()
            self._listener = None
        for pair in pairs:
            for one in pair:
                with contextlib.suppress(OSError):
                    one.shutdown(socket.SHUT_RDWR)

    def restore(self) -> None:
        if self._listener is None:
            self._listen()
        self._flowing.set()

    def close(self) -> None:
        self.cut("refused")
        self._flowing.set()


class Rig:
    def __init__(self, root, config: dict | None = None, director: Director | None = None,
                 forward: bool = False) -> None:
        self.drv, self.director = DiscordDriver(), director or Director()
        self.drv.start()
        self.llm = FakeLLMServer(self.director)
        self.llm.start()
        port = _free_port()
        self.url = f"http://127.0.0.1:{port}"
        self.forward = _Forward(port) if forward else None

        def discord(url):
            return merge(self.drv.gateway_config(), {"platforms": {"discord": {
                "connection": "holder", "holder": {"url": url, "bot_id": BOT_ID, "gateway_id": "apollo",
                                                   "forwarded": forward}}}})
        dialed = f"http://127.0.0.1:{self.forward.port}" if self.forward else self.url
        env = {"HERMES_ALLOW_SHADOW_CWD": "1", "GATEWAY_RELAY_SECRET": SECRET, **self.drv.gateway_env()}
        self.gw = GatewayUnderTest(root / "gateway", llm_base_url=self.llm.base_url, env=env, config=merge(
            discord(dialed), {"streaming": {"enabled": False}, **(config or {})}),
            ready=lambda: self.status().get("gateway_connected", False))
        self.home, self.log_path, self._env = root / "holder", root / "holder.log", env
        (self.home / ".hermes").mkdir(parents=True)
        (self.home / ".hermes" / "config.yaml").write_text(yaml.safe_dump(discord(self.url)), encoding="utf-8")
        self.holder: Any = None

    def status(self) -> dict:
        try:
            with urllib.request.urlopen(f"{self.url}/fabric/holder", timeout=5) as answer:
                return json.load(answer)
        except OSError:
            return {}

    def start_holder(self) -> None:
        with open(self.log_path, "a", encoding="utf-8") as log:
            self.holder = subprocess.Popen(
                [sys.executable, "-m", "fabric.connector"], cwd=self.home, env=hermetic_env(self.home, dict(self._env)),
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        rig_parent_watch.track(self.holder.pid)
        wait_until(lambda: self.status().get("discord_ready") or self.holder.poll() is not None, "holder on Discord",
                   timeout=60, on_timeout=self.tail)
        assert self.holder.poll() is None, self.tail()

    def stop_holder(self, how: int = signal.SIGTERM) -> int:
        if self.holder.poll() is None:
            os.killpg(self.holder.pid, how)
        code = self.holder.wait(timeout=30)
        rig_parent_watch.untrack(self.holder.pid)
        return code

    def tail(self) -> str:
        return (f"--- Discord\n{self.drv.describe()}\n--- holder\n{self.log_path.read_text(errors='replace')[-6000:]}\n"
                f"{self.gw.tail()}")

    def answers(self, chat: str, token: str) -> int:
        return sum(f"reply to {token}" in shown.text for shown in self.drv.visible(chat))

    def wait_answer(self, chat: str, token: str) -> None:
        wait_until(lambda: self.answers(chat, token), f"the answer to {token}", timeout=90, on_timeout=self.tail)

    def close(self) -> None:
        self.gw.stop()
        if self.forward is not None:
            self.forward.close()
        if self.holder is not None:
            self.stop_holder(signal.SIGKILL)
        self.llm.stop()
        self.drv.stop()


@contextlib.contextmanager
def running(tmp_path, *, gateway_first: bool = False, **options):
    require_sdk("discord")
    r = Rig(tmp_path, **options)
    try:
        if gateway_first:
            linked, r.gw._ready = r.gw._ready, lambda: bool(r.gw.grep("relay adapter registered|relay error"))
            r.gw.start()
            r.gw._ready = linked
        else:
            r.start_holder()
            r.gw.start()
        yield r
    finally:
        r.close()


class Held(Director):
    """A director whose answer to a token in ``hold`` waits until the test lets it go."""

    def __init__(self) -> None:
        super().__init__()
        self.hold: dict[str, threading.Event] = {}

    def __call__(self, record: dict) -> Any:
        answer = super().__call__(record)
        for token, go in self.hold.items():
            if f"reply to {token}" == getattr(answer, "text", None):
                go.wait(300)
        return answer
