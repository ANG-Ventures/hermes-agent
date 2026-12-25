"""Linux/macOS ``hermes update`` pauses this install's gateways before the first checkout move.

One real HEAD install per file (``_git_world``: the real ``scripts/install.sh`` over real smart HTTP,
every command in a ``bwrap`` sandbox) is shared by its cells. A credential-free, platform-less (cron-only)
``hermes gateway run`` lives in the same PID namespace as the updater (``handoff._nshost``), as on a
user's machine. What is asserted is what the user sees: which gateway process serves the checkout
(its control-socket ``identify``: pid + ``code_sha``), the update's exit code and transcript, HEAD,
and the durable pause record ``update_pause_record`` keeps in the root hermes home.

(a) a real release: the gateway is gone BEFORE HEAD moves (a 0.1 s timeline of both), and exactly
    one gateway, a new process, serves the new commit once the update returns; the restart line is
    printed after the dependency sync and before the product builds.
(b) no-op update (already current): the same gateway process keeps serving; nothing is stopped.
(c) the fetch fails (origin unreachable): nothing is stopped.
(d) ``--no-gateway-restart``: nothing is stopped before the move (the user manages gateways).
(e) SIGKILL mid-stop: the gateway is SIGSTOPped so the updater blocks in its control-socket pause
    request with that request recorded; the whole update tree is SIGKILLed there. The
    next ``hermes`` launch must leave exactly one gateway serving: none lost, none duplicated.
(f) SIGKILL after the commit, before the restart: the release's dependency preparation holds while
    a toggle exists; the update tree is SIGKILLed once HEAD is the release and the gateway is
    paused. The next launch syncs the dependencies and restarts exactly the paused gateway on the
    new commit.
(g) the dependency sync fails after the commit (contract amendment A6): the release's dependency
    preparation raises while a toggle exists and changes ``uv.lock``'s bytes (the dependency stamp),
    so the venv is stale at the new HEAD. The update exits 0 with a ``dependencies`` follow-up, the
    failed sync is on record against the new inputs, and the paused gateway is restarted on the
    new commit (on the previous dependency generation) with a notice naming the remedy, instead of
    staying stopped until a later launch syncs (#145470). The record is discharged, and the next
    ``hermes`` launch keeps that gateway instead of starting a twin. (Cell (f) covers the hold
    while no sync has failed yet.)
(i) the checkout move itself fails before the commit point (the release adds a file under a
    directory the user cannot write): the paused gateway is restarted on the OLD code, and the
    update's exit code and receipt outcome equal those of the same failing update run with no
    gateway at all.
(h) the Desktop hand-off (``scripts/desktop-update/posix.sh``, what the Desktop app spawns before it
    quits) runs the same ``hermes update --gateway``: the gateway is paused and restarted on the new
    commit, and the hand-off's result file reports success.

One file per theme, because CI and the deploy grader time a file as a whole: ``test_hostile_pause`` (a)
builds the web UI; ``_unpaused`` (b, c, d), ``_killed`` (e, f), ``_failed`` (g, i) and ``_handoff`` (h)
install without frontends. This module is their shared rig.
"""

from __future__ import annotations

import contextlib
import json
import re
import signal
import threading
import time
from pathlib import Path
from typing import Iterator

import pytest

from tests.e2e.core.upgrade import _helpers as H
from tests.e2e.core.upgrade.git import _git_world as G
from tests.e2e.core.upgrade.handoff._nshost import NamespaceHost

pytestmark = [*G.PYTESTMARK, pytest.mark.slow_test(
    900, reason="real `hermes update` runs with gateways in the call: up to 389 s on a loaded 32-thread pool host; "
                "three cells stopped at the 60 s wall on ubuntu-latest (t_d337d4bc)")]

PAUSED = "⏸ Paused for the update"
RESTARTED = "▶ Restarted paused gateway(s)"
SLOW_DEPS = ".e2e-slow-deps-sync"
DEPS_STARTED = ".e2e-deps-sync-started"
UPDATE_TIMEOUT = 1500
_DEPS_MARK = "# e2e (test_hostile_pause): slow dependency sync toggle"
BREAK_DEPS = ".e2e-break-deps-sync"
DEPS_OWED = "dependencies not installed yet"  # update_completion._settle_after_commit
PREVIOUS_DEPS = "The dependency sync for this code failed"  # update_cmd_windows._resume_unless_torn
_BREAK_MARK = "# e2e (test_hostile_pause): failing dependency sync toggle"
_BREAK_DEPS = f"""    {_BREAK_MARK}
    if __import__("os").path.exists(__import__("os").path.join(__import__("os").path.expanduser("~"), "{BREAK_DEPS}")):
        raise RuntimeError("e2e: dependency sync fails on purpose ({BREAK_DEPS})")
"""
_SLOW_DEPS = f"""    {_DEPS_MARK}
    _e2e_home = __import__("os").path.expanduser("~")
    if __import__("os").path.exists(__import__("os").path.join(_e2e_home, "{SLOW_DEPS}")):
        open(__import__("os").path.join(_e2e_home, "{DEPS_STARTED}"), "w").write("started")
        while __import__("os").path.exists(__import__("os").path.join(_e2e_home, "{SLOW_DEPS}")):
            __import__("time").sleep(0.2)
"""


# -- helpers ---------------------------------------------------------------------------------------


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8-sig", errors="replace") if p.is_file() else ""


def _ref_head(w: G.World) -> str:
    """HEAD straight from the ref files (no git process, safe at 10 Hz)."""
    git = w.checkout / ".git"
    head = _read(git / "HEAD").strip()
    if not head.startswith("ref: "):
        return head
    ref = head[5:]
    loose = _read(git / ref).strip()
    if loose:
        return loose
    for line in _read(git / "packed-refs").splitlines():
        if line.endswith(" " + ref):
            return line.split()[0]
    return ""


def _identify(w: G.World) -> dict | None:
    from gateway.control_socket import identify_gateway

    with contextlib.suppress(Exception):
        return identify_gateway(w.sb.hermes_home, timeout=5.0)
    return None


def _serving(w: G.World, sha: str) -> dict | None:
    ident = _identify(w)
    return ident if ident and ident.get("code_sha") == sha else None


def _gateways(host: NamespaceHost) -> list[dict]:
    """``gateway run`` processes in the namespace, by the canonical matcher."""
    from gateway.status import looks_like_gateway_command_line

    return [p for p in host.procs() if p["state"] not in ("Z", "X")
            and looks_like_gateway_command_line(" ".join(p["cmdline"]))]


def _record(w: G.World) -> list[dict]:
    """Every paused-gateway record (live, orphaned, claimed) in the root hermes home."""
    found = []
    for p in sorted(w.sb.hermes_home.glob(".hermes-update-paused-gateways*.json")):
        with contextlib.suppress(OSError, ValueError):
            found.append({"path": p.name, **json.loads(p.read_text(encoding="utf-8-sig"))})
    return found


@contextlib.contextmanager
def _namespace(w: G.World) -> Iterator[NamespaceHost]:
    host = NamespaceHost(w.sb.root, w.sb.env)
    try:
        yield host
    finally:
        if not H.BWRAP_OK:  # CI, test-gate: no sandbox init to take this install's gateways along
            for p in _gateways(host):
                if p["env"].get("HERMES_HOME") == str(w.sb.hermes_home):
                    host.kill(p["pid"], signal.SIGKILL)  # windows-footgun: ok - linux-only (bwrap) module
        leaked = host.close()
        (w.sb.hermes_home / "gateway.pid").unlink(missing_ok=True)  # names a pid of the dead namespace
        assert not leaked, f"processes outlived the sandbox: {leaked}"


def _ns_cli(host: NamespaceHost, w: G.World, *args: str, timeout: float = 600):
    cp = host.run([w.sb.hermes, *args], timeout=timeout)
    w.transcripts.append(f"$ hermes {' '.join(args)} -> rc={cp.returncode}\n{(cp.stdout or '')[-6000:]}\n"
                         f"{(cp.stderr or '')[-3000:]}")
    return cp


def _start_gateway(host: NamespaceHost, w: G.World, tag: str) -> dict:
    host.spawn([w.sb.hermes, "gateway", "run"], log=w.sb.root / f"gateway-{tag}.log")
    sha = w.head()
    try:
        return H.wait_for(lambda: _serving(w, sha), timeout=240, interval=1.0, what="the gateway's identify")
    except AssertionError as exc:
        raise AssertionError(f"premise: the gateway never came up: {exc}\n{host.ps_text()}\n"
                             f"{_read(w.sb.root / f'gateway-{tag}.log')[-4000:]}") from None


def _kill_born_after(host: NamespaceHost, before: set[int], keep: set[int] | frozenset[int] = frozenset()) -> list[int]:
    killed: list[int] = []
    for _ in range(10):
        live = [p["pid"] for p in host.procs()
                if p["pid"] not in before and p["pid"] not in keep and p["state"] not in ("Z", "X")]
        if not live:
            break
        for pid in live:
            host.kill(pid, signal.SIGSTOP)
        for pid in live:
            host.kill(pid, signal.SIGKILL)  # windows-footgun: ok - linux-only (bwrap) module
            if pid not in killed:
                killed.append(pid)
        time.sleep(0.5)
    return killed


class _Timeline:
    """10 Hz samples of (gateway pid alive, HEAD) while the update runs."""

    def __init__(self, host: NamespaceHost, w: G.World, pid: int):
        self.host, self.w, self.pid = host, w, pid
        self.rows: list[tuple[float, bool, str]] = []
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        t0 = time.monotonic()
        while not self._stop.is_set():
            with contextlib.suppress(Exception):
                self.rows.append((time.monotonic() - t0, self.host.alive(self.pid), _ref_head(self.w)))
            time.sleep(0.1)

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._t.join(timeout=10)

    def first(self, pred) -> float | None:
        return next((t for t, alive, head in self.rows if pred(alive, head)), None)

    def text(self) -> str:
        out, last = [], None
        for t, alive, head in self.rows:
            state = (alive, head[:10])
            if state != last:
                out.append(f"  t={t:7.2f}s gateway_pid_alive={alive} HEAD={head[:10]}")
                last = state
        return "\n".join(out)


def _publish_release(w: G.World, tag: str) -> str:
    """A release that changes a docs file, plus a web build input where the install has the web UI."""
    files = {f"docs/e2e-hostile-pause-{tag}.txt": f"release {tag}\n"}
    if (w.checkout / "web").is_dir():
        files[f"web/e2e-hostile-pause-{tag}.txt"] = f"web input changed by release {tag}\n"
    return w.publish(f"release: e2e hostile pause {tag}", files)


def _publish_slow_deps_release(w: G.World, tag: str) -> str:
    text = w.git("show", "HEAD:pm/client.py") + "\n"
    if _DEPS_MARK not in text:
        m = re.search(r"^def ensure_tools_for_sync\(\) -> None:\n    \"\"\".*?\"\"\"\n", text, re.DOTALL | re.MULTILINE)
        assert m, "premise: pm/client.py has no ensure_tools_for_sync() with a docstring to inject after"
        text = text[:m.end()] + _SLOW_DEPS + text[m.end():]
    return w.publish(f"release: e2e hostile pause slow deps {tag}", {
        "pm/client.py": text, f"docs/e2e-hostile-pause-{tag}.txt": f"release {tag}\n"})


def _publish_broken_deps_release(w: G.World, tag: str) -> str:
    text = w.git("show", "HEAD:pm/client.py") + "\n"
    if _BREAK_MARK not in text:
        m = re.search(r"^def ensure_tools_for_sync\(\) -> None:\n    \"\"\".*?\"\"\"\n", text, re.DOTALL | re.MULTILINE)
        assert m, "premise: pm/client.py has no ensure_tools_for_sync() with a docstring to inject after"
        text = text[:m.end()] + _BREAK_DEPS + text[m.end():]
    # pm's dependency stamp hashes uv.lock's bytes: a trailing TOML comment makes the venv stale
    # at the new HEAD without changing what any dependency resolves to.
    lock = w.git("show", "HEAD:uv.lock") + f"\n# e2e hostile pause {tag}: dependency stamp moves\n"
    return w.publish(f"release: e2e hostile pause broken deps {tag}", {
        "pm/client.py": text, "uv.lock": lock, f"docs/e2e-hostile-pause-{tag}.txt": f"release {tag}\n"})


def _diag(w: G.World, host: NamespaceHost, cp=None, **extra) -> str:
    parts = [f"{k}={v}" for k, v in extra.items()]
    parts.append("pause records: " + json.dumps(_record(w), default=str)[:3000])
    parts.append("--- sandbox ---\n" + host.ps_text())
    text = "\n".join(parts) + "\n" + w.diag(cp)
    print(text[:12000])  # the cell's receipt: ``-rA`` shows it for passing cells too
    return text
