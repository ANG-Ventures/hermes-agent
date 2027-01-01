"""A kill rig for a chat turn on a pool computer: real processes, a real ``kill -9`` of the gateway.

``python -m tests.fabric.kill_rig drive --root DIR --runs 50 --then redeliver|next`` runs, per run and in a
directory of its own:

1. a gateway process that sends message A to its pinned computer and is killed (SIGKILL, by itself, from a timer)
   a random time after the send. The session process on the far end of its pipe ends with it;
2. a second gateway process on the same home, the restart. ``--then redeliver``: the platform delivers A again
   (the same message id), as it does for a message the gateway never answered. ``--then next``: the user sends B.

``--kill host`` kills the session process instead (the gateway lives, and answers that the turn gave no reply);
the second step is then a new gateway process with the same message id.

``--slow-record-ms N`` holds the first gateway's write of the sent message's row (``fabric_turn._write_held``) for
N ms, as a transcript whose disk or lock is slow does: the kill then lands between the send and the row, the
window in which the message still waits on disk and the restart sends it again with B.

Real: ``fabric_turn.run_off_host``, ``SessionHosts`` and its connection (a pipe to a child process in place of
ssh), ``SessionHost`` with its link, lease client, holder link and ``arrive``, the gateway's session store.
Faked: the coordinator (``coordinator_fake``'s grant rule, its row in a file), the central copy (it holds
nothing), and the agent: its turn appends one line to ``tools.jsonl`` (the tool call), writes its rows and answers
after ``TURN_S``. The count is read from that file: how often a turn that holds A's text ran.
"""
import argparse
import asyncio
import json
import os
import random
import signal
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

KEY = b"k" * 32
HOST = "host-b"
TURN_S = 0.3
A, B = "message A: the code word is BANANA", "message B: and the other one is CHERRY"


def _grant(session_id):
    from fabric.contracts import wire
    return lambda host, epoch: wire.sign_grant(
        {"session_id": session_id, "host": host, "epoch": epoch, "hold_reason": "", "coordinator_epoch": 1,
         "expires_at_ms": int(time.time() * 1000) + 3_600_000, "held_until_ms": 0}, "k1", KEY)


class _Now:
    def __getitem__(self, _index):
        return time.monotonic()


def gateway(root: Path, text: str, message_id: str, kill_after_ms: float, slow_record_ms: float, kill: str) -> None:
    """One gateway process: a turn of *text* on ``HOST``. *kill_after_ms* >= 0: it is killed that long after the
    turn was sent. Its result is one JSON line on stdout."""
    import gateway.run
    from fabric.session import stub
    from gateway import fabric_turn, host_pin
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from tests.fabric.coordinator_fake import Coordinator
    from tests.fabric.test_session_host import ALICE, Runner
    home = root / "gw"
    config = {"placement": {"sessions": "fabric"},
              "fabric": {"coordinator": {"url": "http://127.0.0.1:9"}, "central_copy": {"keys": str(root / "keys.json")}}}
    gateway.run._load_gateway_config = lambda: config
    gateway.run._get_channel_override = lambda found, *_a, **_k: found
    sent = stub._Process.send

    def send(self, message):
        sent(self, message)
        if message.get("op") == "turn" and kill_after_ms >= 0:
            pid = os.getpid() if kill == "gateway" else int((root / "host.pid").read_text())
            threading.Timer(kill_after_ms / 1000, os.kill, (pid, signal.SIGKILL)).start()
    stub._Process.send = send
    write = fabric_turn._write_held

    def slow(*args):
        time.sleep(slow_record_ms / 1000)   # health: allow HX013 -- the delay is the fault the rig injects
        return write(*args)
    fabric_turn._write_held = slow

    async def run():
        store = SessionStore(home / "sessions", GatewayConfig())
        entry = store.get_or_create_session(ALICE)
        host_pin.set_session_pin(store, entry.session_key, HOST)
        coord, row = Coordinator(_Now(), _grant(entry.session_id)), root / "coordinator.json"
        if row.exists():
            coord.row = {**json.loads(row.read_text()), "at": time.monotonic()}

        def post(path, body):
            try:
                return coord.post(path, body)
            finally:
                if coord.row:
                    row.write_text(json.dumps(coord.row))
        stub.http_post = lambda *_a: post
        hosts = stub.SessionHosts(
            asyncio.get_running_loop(),
            ssh_argv=lambda _host, _commit: [sys.executable, "-m", "tests.fabric.kill_rig", "host", str(root)])
        hosts._holder(config)._started -= 60
        hosts._started -= 60    # as a gateway that has run for a minute: its word on a chat with no lease counts
        result = await fabric_turn.run_off_host(
            Runner(store, hosts), history=store.load_transcript(entry.session_id), event_message_id=None,
            scheduled_heartbeat=False, message=text, inbound_message_id=message_id, source=ALICE,
            session_id=entry.session_id, session_key=entry.session_key, run_generation=1, context_prompt="")
        print(json.dumps({"reply": result["final_response"], "failed": bool(result.get("failed")),
                          "record": [r["content"] for r in store.load_transcript(entry.session_id)
                                     if r.get("role") == "user"]}), flush=True)
    asyncio.run(run())
    os._exit(0)     # the far process ends with the pipe


def host(root: Path) -> None:
    """The session process: ``fabric.session.host.main`` without the home it unpacks and the gate it registers."""
    from fabric.session import host as session_host
    from tests.fixtures.storage_seed import seed_messages, seed_session
    link = session_host.SessionLink(os.dup(0), os.dup(1), lambda message: far.on_message(message))
    with open(os.devnull, "rb") as null:
        os.dup2(null.fileno(), 0)
    os.dup2(2, 1)
    start = link.read_start()
    start["boot"] = uuid.uuid4().hex
    fabric = root / "far"
    home = fabric / "homes" / start["profile"]
    session_host.prepare(home)
    if not (fabric / "sync.json").exists():
        (fabric / "sync.json").write_text(json.dumps({
            "host": HOST, "receiver": "http://127.0.0.1:9", "keys": str(root / "keys.json"),
            "grants": str(fabric / "grants"), "homes": [str(home)], "state": str(fabric / "loop.db")}))
    (root / "host.pid").write_text(str(os.getpid()))
    link.watch(lambda: os._exit(0))     # the gateway is gone: so is this process (``end_process_group``)
    far = session_host.SessionHost(link, start, fabric)
    far.lease._post = lambda path, body: {"v": 1, "coordinator_epoch": 1, "answers": [
        {"session_id": held["session_id"], "result": "renewed", "grant": held} for held in body.get("grants") or ()]}
    far._central = lambda name, _session_id: [] if name == "tails" else None

    def run(user_message, conversation_history):
        held = os.open(root / "tools.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        os.write(held, (json.dumps({"boot": start["boot"], "text": user_message}) + "\n").encode())
        os.fsync(held)
        os.close(held)
        session_id = next(iter(far.fence.agents))
        if not conversation_history:
            seed_session(far_store(), session_id, "cli", system_prompt="sys")
        seed_messages(far_store(), session_id, {"role": "user", "content": user_message})
        time.sleep(TURN_S)  # health: allow HX013 -- a turn takes time: the kill lands in it
        answer = f"{HOST} answers: {user_message}"
        seed_messages(far_store(), session_id, {"role": "assistant", "content": answer})
        return {"final_response": answer, "completed": True}

    def far_store():
        from persistence_assembly import open_persistence, profile_scope
        return open_persistence(profile_scope(home=home))
    far._agent = lambda *_a: SimpleNamespace(run_conversation=run, close=lambda: None, interrupt=lambda *_a, **_k: None)
    link.request("hello", home=str(home), host=far.name, boot=start["boot"])
    threading.Thread(target=far.lease_loop, daemon=True).start()
    far.serve()


def _role(root: Path, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "HERMES_HOME": str(root / "gw"), "PYTHONPATH": os.getcwd()}
    with open(root / "stderr.log", "ab") as errors:
        return subprocess.run([sys.executable, "-m", "tests.fabric.kill_rig", *args], env=env, stdout=subprocess.PIPE,
                              stderr=errors, timeout=300)


def one(root: Path, then: str, max_delay_ms: float, seed: int, slow_record_ms: float, kill: str) -> dict:
    root.mkdir(parents=True)
    (root / "gw").mkdir()
    (root / "far").mkdir()
    (root / "keys.json").write_text(json.dumps({"k1": KEY.hex()}))
    delay = random.Random(seed).uniform(0, max_delay_ms)
    killed = _role(root, "gateway", str(root), A, "mA", str(delay), str(slow_record_ms), kill)
    assert killed.returncode == (-signal.SIGKILL if kill == "gateway" else 0), (killed.returncode, killed.stdout)
    pid = root / "host.pid"
    deadline = time.monotonic() + 30
    while pid.exists() and time.monotonic() < deadline:     # the far process of the killed gateway is gone
        try:
            os.kill(int(pid.read_text()), 0)
        except (ProcessLookupError, ValueError):
            break
        time.sleep(0.05)
    ran_first = _runs(root)
    again = _role(root, "gateway", str(root), *((A, "mA") if then == "redeliver" else (B, "mB")), "-1", "0", kill)
    said = json.loads(again.stdout.splitlines()[-1]) if again.stdout.strip() else {"reply": "(no result)", "failed": True}
    return {"delay_ms": round(delay, 1), "a_ran_before_restart": ran_first, "a_ran": _runs(root), **said}


def _runs(root: Path) -> int:
    """How many turns that hold A's text ran on the pool computer."""
    try:
        lines = (root / "tools.jsonl").read_text().splitlines()
    except FileNotFoundError:
        return 0
    return sum(A in json.loads(line)["text"] for line in lines)


def drive(root: Path, runs: int, then: str, max_delay_ms: float, workers: int, slow_record_ms: float,
          kill: str) -> None:
    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(lambda index: one(root / f"{then}-{index:03d}", then, max_delay_ms, index,
                                                  slow_record_ms, kill), range(runs)))
    for index, result in enumerate(results):
        print(f"run {index:03d} delay={result['delay_ms']:>6} ms  A ran {result['a_ran_before_restart']} -> "
              f"{result['a_ran']}  reply={result['reply'][:70]!r}")
    twice = sum(result["a_ran"] >= 2 for result in results)
    never = sum(result["a_ran"] == 0 for result in results)
    print(f"kill {kill}, then {then}: {runs} runs, pid {os.getpid()}: A ran twice in {twice}, once in {runs - twice - never}, "
          f"never in {never}; A had run before the restart in {sum(r['a_ran_before_restart'] > 0 for r in results)}")


if __name__ == "__main__":
    if sys.argv[1] == "gateway":
        gateway(Path(sys.argv[2]), sys.argv[3], sys.argv[4], float(sys.argv[5]), float(sys.argv[6]), sys.argv[7])
    elif sys.argv[1] == "host":
        host(Path(sys.argv[2]))
    else:
        parser = argparse.ArgumentParser(prog="python -m tests.fabric.kill_rig drive")
        parser.add_argument("--root", required=True, type=Path)
        parser.add_argument("--runs", type=int, default=50)
        parser.add_argument("--then", choices=("redeliver", "next"), default="redeliver")
        parser.add_argument("--max-delay-ms", type=float, default=150.0)
        parser.add_argument("--workers", type=int, default=4)
        parser.add_argument("--slow-record-ms", type=float, default=0.0)
        parser.add_argument("--kill", choices=("gateway", "host"), default="gateway")
        args = parser.parse_args(sys.argv[2:])
        drive(args.root, args.runs, args.then, args.max_delay_ms, args.workers, args.slow_record_ms, args.kill)
