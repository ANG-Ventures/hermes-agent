"""One process per computer, told what to do over its stdin, and the driver's link to it. The driver imports this file,
so it imports nothing of the agent: that would read the config of whoever starts the rig."""
from __future__ import annotations

import contextlib
import importlib
import json
import logging
import os
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[3]
KEY_ID, FIRST_HOME = "rig", "home-1"
MOVED, PROBE = "moved-session", "probe-session"
BIG = 3_000_000         # the push that is cut in the middle; no other one is near it
SETTLE_S = 90.0         # the loop waits 15 s after a receiver that did not answer


class Difference(Exception):
    """The run shows something the parts promise not to do."""


def expect(holds: Any, what: Any) -> None:
    if not holds:
        raise Difference(what)


class Side:
    def __init__(self, root: Path) -> None:
        self.root, self.children = root, {}

    def spawn(self, name: str, argv: list[Any], **options: Any) -> subprocess.Popen:
        with open(self.root / f"{name}.log", "ab") as log:
            child = subprocess.Popen([str(part) for part in argv], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                     **{"cwd": REPO, **options})
        self.children[name] = child
        return child

    def log(self, name: str) -> str:
        path = self.root / f"{name}.log"
        return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""

    def end(self, name: str, how: int = signal.SIGTERM) -> None:
        child = self.children.pop(name, None)
        if child is not None:
            child.send_signal(how)
            child.wait(30)

    def close(self) -> None:
        for name in list(self.children):
            self.end(name, signal.SIGKILL)


class Link:
    """A side in a process of its own, here or behind ssh."""

    def __init__(self, kind: str, where: str, scratch: str) -> None:
        host, _, checkout = where.partition(":")
        root = f"{scratch}/fab-int1-{secrets.token_hex(4)}"
        tree, python = (checkout, f"{checkout}/.venv/bin/python") if host else (str(REPO), sys.executable)
        env = {"HOME": root, "HERMES_HOME": f"{root}/{FIRST_HOME}", "SSL_CERT_FILE": f"{root}/ca.pem", "PYTHONPATH": tree,
               "HERMES_DISABLE_LAZY_INSTALLS": "1", "PYTHONDONTWRITEBYTECODE": "1", "TZ": "UTC", "PATH": "/usr/local/bin:/usr/bin:/bin",
               "LANG": "C.UTF-8"}
        argv = ["env", "-i", "-C", tree, *(f"{name}={value}" for name, value in env.items()), python, "-m",
                "tests.fabric.rig.side", kind, root]
        self.kind = kind
        self.process = subprocess.Popen(["ssh", host, shlex.join(argv)] if host else argv, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, text=True)
        self.computer = self._read()

    def _read(self) -> Any:
        assert self.process.stdout is not None
        line = self.process.stdout.readline()
        expect(line, f"the side {self.kind} ended")
        answer = json.loads(line)
        expect("error" not in answer, answer.get("error"))
        return answer["value"]

    def __getattr__(self, name: str) -> Callable[..., Any]:
        def told(*args: Any, **options: Any) -> Any:
            assert self.process.stdin is not None
            self.process.stdin.write(json.dumps([name, args, options]) + "\n")
            self.process.stdin.flush()
            return self._read()
        return told

    def end(self) -> None:
        assert self.process.stdin is not None
        with contextlib.suppress(OSError):
            self.process.stdin.close()
        self.process.wait(120)


def serve_side(kind: str, root: Path) -> int:
    """Answer the driver until it hangs up; then nothing of this side is left."""
    answers = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)               # whatever a tool prints is not an answer
    root.mkdir(parents=True, mode=0o700)        # it is removed below, so it must be new
    logging.basicConfig(filename=root / "side.log", level=logging.WARNING)
    side: Any = getattr(importlib.import_module(f"tests.fabric.rig.{kind}"), kind.capitalize())(root)

    def answer(value: dict[str, Any]) -> None:
        answers.write(json.dumps(value) + "\n")
        answers.flush()
    try:
        answer({"value": socket.gethostname()})
        for line in sys.stdin:
            name, args, options = json.loads(line)
            try:
                answer({"value": getattr(side, name)(*args, **options)})
            except Difference as error:
                answer({"error": str(error)})
            except Exception:  # health: allow BLE001 -- the driver prints it as the run's failure
                answer({"error": f"{name}: {traceback.format_exc()}"})
    finally:
        side.close()
        shutil.rmtree(root)
    return 0


if __name__ == "__main__":
    from tests.fabric.rig.side import serve_side as serve     # one Difference, the one the other files raise
    sys.exit(serve(sys.argv[1], Path(sys.argv[2])))
