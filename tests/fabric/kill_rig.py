"""A kill rig for a chat turn on a pool computer: real processes, a real ``kill -9`` of the gateway.

``python -m tests.fabric.kill_rig drive --root DIR --runs 50 --then redeliver|next|batch|voice`` runs, per run and in a
directory of its own:

1. a gateway process that sends message A to its pinned computer and is killed (SIGKILL, by itself, from a timer)
   a random time after the send. The session process on the far end of its pipe ends with it;
2. a second gateway process on the same home, the restart. ``--then redeliver``: the platform delivers A again
   (the same message id), as it does for a message the gateway never answered. ``--then next``: the user sends B.

``--then batch`` (Prism 6bbdd43a4b42) is three gateway processes: the first is killed between the send of A and
A's row, so A still waits; the second sends B with it (the batch [A, B]) and is killed after both rows are
written, and B began, before they are released from the waiting file; to the third the platform delivers B again. The
count is of B.

``--then voice`` (Prism 9a590d41b3f1) is ``redeliver`` for a voice note with no caption, by the gateway's two paths to
a turn: in one process the note waited behind a running turn (``_run_agent_queued_followup``), in the other it did not
(``_handle_message_with_agent``); which comes first changes with the run. What is heard in the note and the path it is
kept under differ between the two.

``--kill host`` kills the session process instead (the gateway lives, and answers that the turn gave no reply);
the second step is then a new gateway process with the same message id.

``--slow-record-ms N`` holds the first gateway's write of the sent message's row (``fabric_turn._write_held``) for
N ms, as a transcript whose disk or lock is slow does: the kill then lands between the send and the row, the
window in which the message still waits on disk and the restart sends it again with B.

``--slow-begin-ms N`` holds the session process for N ms between the arrival of a turn and its begin, as a pull of a long
conversation does: the kill then lands after the row and before the begin, and only the restart can have A run.

``--refuse-record`` has the first gateway's database refuse every row, as a locked one does in the end: the row of A is
in the store's retry queue, in memory, when the kill lands. Known limit 1 of ``test_accepted_input_rows.py``: where A
had begun, its waiting line is gone too, and the gateway's record never has it. The last number counts those runs.

Real: ``fabric_turn.run_off_host``, ``SessionHosts`` and its connection (a pipe to a child process in place of
ssh), ``SessionHost`` with its link, lease client, holder link and ``arrive``, the gateway's session store.
Faked: the coordinator (``coordinator_fake``'s grant rule, its row in a file), the central copy (it holds
nothing), and the agent: its turn appends one line to ``tools.jsonl`` (the tool call), writes its rows and answers
after ``TURN_S``. The count is read from that file: how often a turn that holds A's text ran. Each line also
holds what the provider would be asked for that turn (``asked``): the turn's message after the agent's own repair
of the rows it sends (``session_rules.turns.repair_message_sequence``, which joins user rows that follow one
another). A message is asked twice when a later turn's request holds it again (Prism 9fa4183fdb50).

``--then next`` goes on with a third gateway process that sends C, and each line also holds the user rows of the
whole request (``said``): A is joined when one of them holds A's text and more (Prism 4983f52458a9: the row
that closes the killed turn has to be there on every later read, not only on the first). ``--tool``: the agent
writes the row of a tool call before its turn takes its time and the call's result after, as the real one
does, so a kill leaves a call with no result.
"""
import argparse
import asyncio
import json
import os
import random
import signal
import sqlite3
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
C = "message C: and the last one is DAMSON"
VOICE = "voice note: the code word is ELDER"
TOOL = "KILL_RIG_TOOL_CALL"   # set by ``--tool`` for the processes of a run
SLOW_BEGIN = "KILL_RIG_SLOW_BEGIN_MS"   # by ``--slow-begin-ms``
REFUSE = "KILL_RIG_REFUSE_RECORD"   # by ``--refuse-record``


def _grant(session_id):
    from fabric.contracts import wire
    return lambda host, epoch: wire.sign_grant(
        {"session_id": session_id, "host": host, "epoch": epoch, "hold_reason": "", "coordinator_epoch": 1,
         "expires_at_ms": int(time.time() * 1000) + 3_600_000, "held_until_ms": 0}, "k1", KEY)


class _Now:
    def __getitem__(self, _index):
        return time.monotonic()


async def _voice_note(root: Path, path: str) -> dict:
    """What the gateway's turn path hands to ``run_off_host`` for the voice note mV (*path*: waited, idle)."""
    import pytest
    from gateway import inbound_record
    from gateway.platforms.event import MessageEvent, MessageType
    from gateway.run import GatewayRunner
    from tests.fabric.test_session_host import ALICE
    from tests.gateway.test_placed_turn_words import _as_follow_up, _handed_over
    clip = root / f"voice-{uuid.uuid4().hex}.ogg"
    clip.write_bytes(b"OggS the same note")
    event = MessageEvent(text="", source=ALICE, message_id="mV", media_urls=[str(clip)], media_types=["audio/ogg"],
                         message_type=MessageType.VOICE)
    if path == "waited":    # one that is read back from the durable queue has no such note
        event.record_said("", [str(clip)])
    heard = f"{VOICE}, as heard {path}"

    async def transcribe(_runner, event, **_more):
        inbound_record.heard(event, [{"path": str(clip), "transcript": heard}])
        return heard

    async def follow_up(_runner, event):
        return await transcribe(_runner, event)
    with pytest.MonkeyPatch.context() as patch:
        if path == "waited":
            handed = await _as_follow_up(patch, event, prepare=follow_up)
        else:
            patch.setattr(GatewayRunner, "_prepare_inbound_message_text",
                          lambda self, *, event, **_more: transcribe(self, event))
            handed = await _handed_over(root, patch, event=event)
    return {name: handed[name] for name in ("message", "inbound_message_id", "persist")}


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
        if message.get("op") == "turn" and kill_after_ms >= 0 and kill != "release":
            pid = os.getpid() if kill == "gateway" else int((root / "host.pid").read_text())
            threading.Timer(kill_after_ms / 1000, os.kill, (pid, signal.SIGKILL)).start()
    stub._Process.send = send
    write = fabric_turn._write_held

    def slow(*args):
        time.sleep(slow_record_ms / 1000)   # health: allow HX013 -- the delay is the fault the rig injects
        return write(*args)
    fabric_turn._write_held = slow
    release = fabric_turn.release

    def killed_at_release(*args):
        if kill == "release" and kill_after_ms >= 0:    # the rows are written; the waiting file still names them
            time.sleep(kill_after_ms / 1000)    # health: allow HX013 -- the delay is the fault the rig injects
            os.kill(os.getpid(), signal.SIGKILL)
        return release(*args)
    fabric_turn.release = killed_at_release

    def refused(*_args):
        raise sqlite3.OperationalError("database is locked")
    if os.environ.get(REFUSE) and kill_after_ms >= 0:
        SessionStore._append_transcript_message = refused

    async def run():
        turn = (await _voice_note(root, text) if message_id == "mV" else
                {"message": text, "inbound_message_id": message_id})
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
            scheduled_heartbeat=False, **turn, source=ALICE,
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
    begin = far.turn

    def slow(message):
        time.sleep(float(os.environ.get(SLOW_BEGIN) or 0) / 1000)   # health: allow HX013 -- the delay is the fault the rig injects
        begin(message)
    far.turn = slow

    def run(user_message, conversation_history):
        from session_rules.turns import repair_message_sequence
        request = [dict(row) for row in conversation_history] + [{"role": "user", "content": user_message}]
        repair_message_sequence(None, request)
        # The real agent's hook, where it fires: the request is built and goes out next.
        far.fence.before_model_call(session_id=next(iter(far.fence.agents)))
        held = os.open(root / "tools.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        os.write(held, (json.dumps({"boot": start["boot"], "text": user_message, "asked": request[-1]["content"],
                                    "said": [row["content"] for row in request if row["role"] == "user"]})
                        + "\n").encode())
        os.fsync(held)
        os.close(held)
        session_id = next(iter(far.fence.agents))
        if not conversation_history:
            seed_session(far_store(), session_id, "cli", system_prompt="sys")
        seed_messages(far_store(), session_id, {"role": "user", "content": user_message})
        if os.environ.get(TOOL):
            seed_messages(far_store(), session_id, {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call-1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]})
        time.sleep(TURN_S)  # health: allow HX013 -- a turn takes time: the kill lands in it
        if os.environ.get(TOOL):
            seed_messages(far_store(), session_id, {"role": "tool", "tool_call_id": "call-1", "content": "read"})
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
    # The caller's own entries stay: where the dependencies come by PYTHONPATH, a child without them cannot start.
    path = os.pathsep.join(filter(None, [os.getcwd(), os.environ.get("PYTHONPATH")]))
    env = {**os.environ, "HERMES_HOME": str(root / "gw"), "PYTHONPATH": path}
    with open(root / "stderr.log", "ab") as errors:
        return subprocess.run([sys.executable, "-m", "tests.fabric.kill_rig", *args], env=env, stdout=subprocess.PIPE,
                              stderr=errors, timeout=300)


def one(root: Path, then: str, max_delay_ms: float, seed: int, slow_record_ms: float, kill: str) -> dict:
    root.mkdir(parents=True)
    (root / "gw").mkdir()
    (root / "far").mkdir()
    (root / "keys.json").write_text(json.dumps({"k1": KEY.hex()}))
    delay = random.Random(seed).uniform(0, max_delay_ms)
    counted = {"batch": B, "voice": VOICE}.get(then, A)
    first, second = (A, "mA"), (B, "mB")
    if then == "redeliver":
        second = first
    elif then == "voice":
        first, second = [(path, "mV") for path in (("waited", "idle") if seed % 2 else ("idle", "waited"))]
    # batch: A must still wait when B is sent, so the first gateway dies between A's send and A's row
    killed = _role(root, "gateway", str(root), *first, str(delay), str(500.0 if then == "batch" else slow_record_ms), kill)
    assert killed.returncode == (-signal.SIGKILL if kill == "gateway" else 0), (killed.returncode, killed.stdout)
    _far_process_gone(root)
    if then == "batch":
        killed = _role(root, "gateway", str(root), B, "mB", str(delay), "0", "release")
        assert killed.returncode == -signal.SIGKILL, (killed.returncode, killed.stdout)
        _far_process_gone(root)
    ran_first = _runs(root, counted)
    again = _role(root, "gateway", str(root), *second, "-1", "0", kill)
    # Prism 2050fec56d25: a restart that failed before it sent anything is no trial, not "ran once"
    valid = again.returncode == 0 and bool(again.stdout.strip())
    said = json.loads(again.stdout.splitlines()[-1]) if valid else {"reply": f"(no result, rc {again.returncode})"}
    if then == "next" and valid:
        third = _role(root, "gateway", str(root), C, "mC", "-1", "0", kill)
        valid = third.returncode == 0 and bool(third.stdout.strip())
    return {"delay_ms": round(delay, 1), "ran_before_restart": ran_first, "ran": _runs(root, counted),
            "asked": _runs(root, A, "asked"), "joined": _joined(root, A), "valid": valid, **said}


def _far_process_gone(root: Path) -> None:
    """The far process of the killed gateway is gone."""
    pid = root / "host.pid"
    deadline = time.monotonic() + 30
    while pid.exists() and time.monotonic() < deadline:
        try:
            os.kill(int(pid.read_text()), 0)
        except (ProcessLookupError, ValueError):
            break
        time.sleep(0.05)    # health: allow HX013 -- another process's exit: nothing here to wait on


def _runs(root: Path, text: str, what: str = "text") -> int:
    """How many turns on the pool computer held *text* in their message (*what* ``asked``: in what the provider
    would be asked for them)."""
    try:
        lines = (root / "tools.jsonl").read_text().splitlines()
    except FileNotFoundError:
        return 0
    return sum(text in json.loads(line)[what] for line in lines)


def _joined(root: Path, text: str) -> int:
    """How many turns' requests held *text* in a user row that held more than it and was no turn's own
    message (a message that never began is sent with the next one, as one turn)."""
    try:
        turns = [json.loads(line) for line in (root / "tools.jsonl").read_text().splitlines()]
    except FileNotFoundError:
        return 0
    sent = {turn["text"] for turn in turns}
    return sum(any(text in said and said not in sent for said in turn["said"]) for turn in turns)


def drive(root: Path, runs: int, then: str, max_delay_ms: float, workers: int, slow_record_ms: float,
          kill: str) -> None:
    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(lambda index: one(root / f"{then}-{index:03d}", then, max_delay_ms, index,
                                                  slow_record_ms, kill), range(runs)))
    name, counted = {"batch": ("B", B), "voice": ("the note", VOICE)}.get(then, ("A", A))
    for index, result in enumerate(results):
        print(f"run {index:03d} delay={result['delay_ms']:>6} ms  {name} ran {result['ran_before_restart']} -> "
              f"{result['ran']}  A asked in {result['asked']} turn(s)  reply={result['reply'][:70]!r}")
    valid = [result for result in results if result["valid"]]
    lost = sum(result["ran"] > 0 and not any(counted in row for row in result["record"]) for result in valid)
    twice = sum(result["ran"] >= 2 for result in valid)
    never = sum(result["ran"] == 0 for result in valid)
    print(f"kill {kill}, then {then}: {runs} runs, {len(valid)} valid, pid {os.getpid()}: {name} ran twice in {twice}, "
          f"once in {len(valid) - twice - never}, never in {never}; {name} had run before the restart in "
          f"{sum(r['ran_before_restart'] > 0 for r in valid)}; the provider was asked A in two turns or more in "
          f"{sum(r['asked'] >= 2 for r in valid)}; A was joined to another message in a request in "
          f"{sum(r['joined'] > 0 for r in valid)}; {name} ran and is not in the gateway's record in {lost}")


if __name__ == "__main__":
    if sys.argv[1] == "gateway":
        gateway(Path(sys.argv[2]), sys.argv[3], sys.argv[4], float(sys.argv[5]), float(sys.argv[6]), sys.argv[7])
    elif sys.argv[1] == "host":
        host(Path(sys.argv[2]))
    else:
        parser = argparse.ArgumentParser(prog="python -m tests.fabric.kill_rig drive")
        parser.add_argument("--root", required=True, type=Path)
        parser.add_argument("--runs", type=int, default=50)
        parser.add_argument("--then", choices=("redeliver", "next", "batch", "voice"), default="redeliver")
        parser.add_argument("--max-delay-ms", type=float, default=150.0)
        parser.add_argument("--workers", type=int, default=4)
        parser.add_argument("--slow-record-ms", type=float, default=0.0)
        parser.add_argument("--slow-begin-ms", type=float, default=0.0)
        parser.add_argument("--kill", choices=("gateway", "host"), default="gateway")
        parser.add_argument("--tool", action="store_true")
        parser.add_argument("--refuse-record", action="store_true")
        args = parser.parse_args(sys.argv[2:])
        if args.tool:
            os.environ[TOOL] = "1"
        if args.refuse_record:
            os.environ[REFUSE] = "1"
        os.environ[SLOW_BEGIN] = str(args.slow_begin_ms)
        drive(args.root, args.runs, args.then, args.max_delay_ms, args.workers, args.slow_record_ms, args.kill)
