"""A busy Linear board as separate processes (t_a7f3c5ae): the fake provider behind loopback HTTP in the test's own process,
a "gateway" with many claim threads, and ``linear-sync`` beside it. Synthetic and offline; the board file, its sync lock
and its checkpoint are the real ones.

Not a test file: it holds no tests. CI's test selection (scripts/ci/test_impact.py) follows the imports at the top of
helpers and of test files alike. Run as
``python -m tests.hermes_cli.linear_lock_load gateway|sync|workers URL ...`` it is one of the child processes.
"""
from __future__ import annotations

import contextlib
import http.server
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from hermes_cli import kanban_db as kb, kanban_linear_checkpoint as cp, kanban_linear_out as lo
from hermes_cli import kanban_linear_split_index as si, kanban_linear_transport as lt, linear_client as lc

REPO = Path(__file__).resolve().parents[2]
COMMENT_IDS = 10**18


class Provider(contextlib.AbstractContextManager):
    """``fake`` on 127.0.0.1. Each request takes ``latency`` seconds on top of the fake's own work, side by side."""

    def __init__(self, fake, latency: float) -> None:
        one = threading.Lock()
        self.arrived: list = []   # when each request came in, by the wall clock all processes share
        arrived = self.arrived

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                arrived.append(time.time())
                body = self.rfile.read(int(self.headers["Content-Length"]))
                time.sleep(latency)   # health: allow HX013 -- the provider's reply time is what holds the board lock
                with one:
                    status, headers, raw = fake.post(self.path, body, {}, 60)
                self.send_response(status)
                for name, value in {**headers, "Content-Length": str(len(raw))}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format, *args) -> None:   # noqa: A002
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/"

    def __enter__(self) -> "Provider":
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()

    def child(self, *argv) -> subprocess.Popen:
        return subprocess.Popen([sys.executable, "-m", "tests.hermes_cli.linear_lock_load", argv[0], self.url,
                                 *map(str, argv[1:])], cwd=REPO, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)


def seed_confirmed_comments(fake, per_card: int) -> None:
    """``per_card`` comments on every card of an enrolled board, as an earlier sync left them: on the board, in Linear, and
    confirmed. A real sync takes 4 ms for each, minutes for a whole board; the caller's cold rebuild says whether this is
    the same."""
    with contextlib.closing(kb.connect()) as conn:
        conn.create_function("hermes_linear_checkpoint_dirty", 2, lambda *_: 1)   # the next publish names the new content
        (enrollment, revision), cards = conn.execute("SELECT enrollment_id, revision FROM kanban_capture_meta").fetchone(), dict(
            conn.execute("SELECT key, remote_id FROM kanban_linear_out_sent WHERE kind = 'card' ORDER BY key").fetchall())
        with kb.write_txn(conn):
            cid = COMMENT_IDS
            for card, rid in cards.items():
                iid, index = lt.linear_id(rid), {}
                for _ in range(per_card):
                    cid += 1
                    key, by, body = str(cid), ("synthetic-lane-alpha", 1_790_000_000), "alpha comment"
                    remote = lo._derived_remote_id(enrollment, "comment", key)
                    there = lt.linear_id(remote)
                    index[key] = lt.comment_entry(there, body, by)
                    fake.comments[there] = {"id": there, "body": body, "issue": iid, "user": fake.issues[iid]["creator"]}
                    fake._by_issue.setdefault(iid, []).append(fake.comments[there])
                    conn.execute("INSERT INTO task_comments (id, task_id, author, body, created_at) VALUES (?, ?, ?, ?, ?)",
                                 (cid, card, by[0], body, by[1]))
                    conn.execute("INSERT INTO kanban_linear_out_sent (kind, key, remote_id) VALUES ('comment', ?, ?)", (key, remote))
                    conn.execute("INSERT INTO kanban_linear_out_confirmed (kind, key, generation) VALUES ('comment', ?, ?)",
                                 (key, revision))
                    cp.confirm(conn, "comment", key, revision, lt.comment_record(card, cid, there, body, by))
                (record,) = fake.issues[iid]["attachments"].values()
                record["metadata"]["comments"], parts = si.plan(index, [], set(), lambda _: True)
                assert not parts
            conn.execute("DELETE FROM kanban_capture_dirty WHERE kind = 'comment'")


# --- the child processes ----------------------------------------------------------------------------------------------
def _use(url: str) -> None:
    """Every transport of this process talks to the :class:`Provider` at ``url``."""
    real = lt.build
    lt.build = lambda e, **_kw: real(e, post=lambda _url, *request: lc.http_post(url, *request), token_source=lambda: "synthetic")


def gateway(threads: float, seconds: float, pause: float) -> dict:
    """``threads`` lanes for ``seconds``, a claim every ``pause`` seconds each: a lane comments on three cards of its own and
    claims a fourth it just wrote on. The seconds of each trip through the claim door, and what went wrong.

    The gateway has hundreds of other threads. One that always has Python work stands for them: whoever reads a row from
    SQLite gives up the interpreter and waits a switch interval to get it back, so reading a whole board takes minutes
    there and 0.2 s in a process of its own. The interval is a tenth of a millisecond here, 5 by default, to see the same
    in one minute."""
    with contextlib.closing(kb.connect()) as conn:
        cards = [i for i, in conn.execute("SELECT id FROM tasks WHERE status = 'ready' ORDER BY id")]
        kb.gated_claim(conn, cards.pop(), kb.claim_task)   # a gateway has long imported what a claim needs
    sys.setswitchinterval(0.0001)
    took: list = []
    refused: list = []
    stop, threads = threading.Event(), int(threads)

    def lane(n: int) -> None:
        mine = cards[n::threads]
        with contextlib.closing(kb.connect()) as conn:
            stop.wait(n * pause / threads)
            while not stop.is_set() and len(mine) > 3:
                claimed, *others = mine.pop(), *mine[-3:]
                for card in (*others, claimed):
                    kb.add_comment(conn, card, f"lane-{n}", "written under load")
                start = time.monotonic()
                try:
                    kb.gated_claim(conn, claimed, kb.claim_task)
                except lo.LinearOutRefused as exc:
                    refused.append(str(exc))
                took.append(time.monotonic() - start)
                stop.wait(max(0.0, pause - took[-1]))

    def rest_of_the_gateway() -> None:
        while not stop.is_set():
            pass

    lanes = [threading.Thread(target=lane, args=(n,)) for n in range(threads)]
    for t in [*lanes, threading.Thread(target=rest_of_the_gateway)]:
        t.start()
    stop.wait(seconds)
    stop.set()
    for t in lanes:
        t.join()
    return {"claims": took, "refused": refused}


def sync(every: float) -> dict:
    """``linear-sync`` every ``every`` seconds until stdin closes: seconds, exit code and output of each."""
    from tests.hermes_cli.test_kanban_linear_w5 import cli
    closed, runs = threading.Event(), []
    threading.Thread(target=lambda: (sys.stdin.read(), closed.set()), daemon=True).start()
    while not closed.is_set():
        start = time.monotonic()
        step = cli("linear-sync")
        runs.append({"seconds": time.monotonic() - start, **step})
        closed.wait(max(0.0, every - runs[-1]["seconds"]))
    return {"syncs": runs}


def workers(lanes: float, pause: float) -> dict:
    """``lanes`` threads that never stop until stdin closes: each makes a card, comments on it and on one that was there,
    retitles that one and claims it, all through the store verbs and the claim door a gateway uses. What was written, and
    when each claim began, ended and how it went."""
    with contextlib.closing(kb.connect()) as conn:
        cards = [i for i, in conn.execute("SELECT id FROM tasks WHERE status = 'ready' ORDER BY id")]
        with contextlib.suppress(lo.LinearOutRefused):   # a gateway has long imported what a claim needs
            kb.gated_claim(conn, cards.pop(), kb.claim_task)
    stop, lanes = threading.Event(), int(lanes)
    wrote: dict = {"cards": [], "comments": [], "titles": {}}
    claims: list = []
    broken: list = []

    def lane(n: int) -> None:
        mine = cards[n::lanes]
        with contextlib.closing(kb.connect()) as conn:
            while not stop.is_set() and mine:
                old = mine.pop()
                try:
                    new = kb.create_task(conn, title=f"made by lane {n}", assignee="lane")
                    wrote["cards"].append(new)
                    wrote["comments"] += [kb.add_comment(conn, card, f"lane-{n}", "written under load") for card in (new, old)]
                    kb.edit_task(conn, old, title=f"retitled by lane {n}")
                    wrote["titles"][old] = f"retitled by lane {n}"
                    start, how = time.time(), "claimed"
                    try:
                        how = how if kb.gated_claim(conn, old, kb.claim_task) else "none"
                    except lo.LinearOutRefused as exc:
                        how = exc.code
                    claims.append((start, time.time(), how))
                except Exception as exc:   # whatever a verb raised, a worker would have lost that write
                    broken.append(f"{type(exc).__name__}: {exc}")
                stop.wait(pause)

    threads = [threading.Thread(target=lane, args=(n,)) for n in range(lanes)]
    for t in threads:
        t.start()
    print("ready", flush=True)
    sys.stdin.read()
    stop.set()
    for t in threads:
        t.join()
    return {**wrote, "claims": claims, "broken": broken}


if __name__ == "__main__":
    _use(sys.argv[2])
    print(json.dumps({"gateway": gateway, "sync": sync, "workers": workers}[sys.argv[1]](*map(float, sys.argv[3:]))))
