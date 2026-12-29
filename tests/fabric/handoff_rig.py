"""Two pool computers, a gateway and the central copy, for the hand-over tests: the real ``SessionHosts``, the real
``SessionHost`` with its lease client and holder link, the real sync loop, ``arrive`` and pull, and the real
receiver over loopback HTTP. Faked: ssh (a direct call), the clock, the coordinator (``Coordinator``, the grant
rule on the test's clock) and the model (an agent that writes its rows and answers).

After the probe stack of the sixth independent read of hermes-agent#1772 (card t_985ae043)."""
import asyncio
import json
import threading
from types import SimpleNamespace

from fabric.receiver import CentralStore, listen
from fabric.session import host as session_host
from fabric.session import stub
from fabric.sync.__main__ import _loop
from gateway import host_pin
from persistence_assembly import open_persistence, profile_scope
from tests.fabric.test_session_host import CHAT, KEY, SID, Rig
from tests.fixtures.storage_seed import seed_messages, seed_session


class Stack(Rig):
    """The gateway (its home is ``home``), the coordinator and the central copy."""

    def __init__(self, tmp_path, monkeypatch):
        self.root, self.computers = tmp_path, {}
        self.home = tmp_path / "gw"
        self.home.mkdir()
        super().__init__(self.home, monkeypatch)
        self.central = CentralStore(tmp_path / "central.db", {"k1": KEY})
        self.server = listen(self.central, "127.0.0.1", 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        (tmp_path / "keys.json").write_text(json.dumps({"k1": KEY.hex()}))
        self.config["fabric"]["central_copy"] = {"receiver": self.url, "keys": str(tmp_path / "keys.json")}

    def restarted(self, hosts):
        super().restarted(hosts)

        async def start(_home, _profile, host, *_a):
            found = hosts._processes.get((str(self.home), host))
            if found is None:
                computer = self.computers.get(host)
                if computer is None or not computer.up:
                    raise stub.HostUnavailable(f"The session process on {host} did not start. Nothing ran.")
                found = hosts._processes[str(self.home), host] = computer.process()
            return found
        hosts._process = start

    async def say(self, pin, text, session_id=SID, delivered=True, **more):
        """One message of the chat, pinned to *pin* ("" for none). *delivered*: the owner got the reply and
        what it carried, as the gateway's send of it says (``gateway.fabric_turn``)."""
        if pin:
            host_pin.set_session_pin(self.store, self.key, pin)
        else:
            host_pin.clear(self.store, self.key)
        more.setdefault("has_history", True)
        result = await self.hosts.run(self.config, self.store, self.key, home=self.home, profile="default",
                                      session_id=session_id, message=text, chat=CHAT, pin=pin, wait_s=0.0, **more)
        if delivered and result is not None and result.get("owed") and result["final_response"]:
            stub.said(self.home, session_id, result["owed"])
        return result

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.central.close()


class Computer:
    """One pool computer: its home, its sync loop, and the session processes started on it. ``up``: its network."""

    def __init__(self, stack, name):
        self.stack, self.name, self.up, self.procs = stack, name, True, []
        self.fabric = stack.root / name / "fabric"
        self.home = self.fabric / "homes" / "default"
        session_host.prepare(self.home)
        (self.fabric / "keys.json").write_text(json.dumps({"k1": KEY.hex()}))
        self.sync = {"host": name, "receiver": stack.url, "keys": str(self.fabric / "keys.json"),
                     "grants": str(self.fabric / "grants"), "homes": [str(self.home)],
                     "state": str(self.fabric / "loop.db")}
        (self.fabric / "sync.json").write_text(json.dumps(self.sync))
        self.loop, self.state = _loop(self.sync, [self.home])
        self.loop._clock = lambda: stack.now[0]
        self.loop._sweep_at = self.loop._retry_at = stack.now[0]
        stack.computers[name] = self

    def process(self, connect=False):
        """A session process here; *connect*: the gateway has its connection already."""
        one = Process(self)
        self.procs.append(one)
        if connect:
            self.stack.hosts._processes[str(self.stack.home), self.name] = one
        return one

    def copy_now(self):
        """The sync loop here: one sweep, and everything it finds is sent."""
        if self.up:
            assert self.loop.drain()

    def store(self):
        return open_persistence(profile_scope(home=self.home))

    def rows(self):
        return [row.as_openai_message()["content"] for row in self.store().messages.read_conversation(SID)]


class Process:
    """The real ``SessionHost`` behind the gateway's connection object. Its asks go through
    ``SessionHosts._answer``, as the connection's reader does."""
    alive, refusal = True, ""

    def __init__(self, computer):
        self.computer, self.host, self.sent, self.reads = computer, computer.name, [], []
        self.boot = f"boot-{computer.name}-{len(computer.procs)}"
        self.silent = False         # the turn ends with no answer, as one the owner stopped
        stack = computer.stack
        far = self.far = session_host.SessionHost(
            SimpleNamespace(request=self.request, closed=False),
            {"profile": "default", "coordinator": {"url": "http://127.0.0.1:9"}, "boot": self.boot}, computer.fabric)
        clock = lambda: stack.now[0]
        far.lease._clock, far.lease._renewed_at = clock, clock()
        far.holder._clock, far.holder._answered_at = clock, clock()
        far.lease._post = self.post
        far._agent = lambda *_a: SimpleNamespace(run_conversation=self.run, close=lambda: None,
                                                 interrupt=lambda *_a, **_k: None)

    def cut(self):
        """The connection to the gateway is gone, both ways."""
        self.far.link.closed, self.alive = True, False
        for key, found in list(self.computer.stack.hosts._processes.items()):
            if found is self:
                del self.computer.stack.hosts._processes[key]

    def post(self, path, body):
        """The coordinator's renew and release, on ``Coordinator``'s row."""
        if not self.computer.up:
            raise ConnectionError("no coordinator")
        row = self.computer.stack.coord.row
        if path == "/session/renew":
            answers = []
            for held in body["grants"]:
                if (row["host"], row["epoch"]) == (held["host"], held["epoch"]) and not row.get("released"):
                    row["at"] = self.computer.stack.now[0]
                    answers.append({"session_id": held["session_id"], "result": "renewed", "grant": held})
                else:
                    answers.append({"session_id": held["session_id"], "result": "moved", "epoch": row["epoch"]})
            return {"v": 1, "coordinator_epoch": 1, "answers": answers}
        if path == "/session/release":
            row["released"] = True
            return {"released": [held["session_id"] for held in body["grants"]]}
        return {}

    def request(self, op, **fields):
        if self.far.link.closed or not self.computer.up:
            raise session_host.LinkClosed(op)
        return self.computer.stack.hosts._answer(self, json.loads(json.dumps({"op": op, **fields})))

    def send(self, message):
        self.sent.append(message)
        if self.far.link.closed:
            raise OSError("closed")
        if self.computer.up:        # a cut network: the bytes go nowhere and nobody is told
            self.far.on_message(json.loads(json.dumps(message)))

    def run(self, user_message, conversation_history):
        self.far.fence.before_model_call(session_id=SID)    # the real agent's hook before its first model call
        if not self.far.lease.may_work(SID):
            return {"interrupted": True}
        self.reads.append([row["content"] for row in conversation_history])
        store = self.computer.store()
        if not self.computer.rows() and not self.reads[-1]:
            seed_session(store, SID, "cli", system_prompt="sys")
        seed_messages(store, SID, {"role": "user", "content": user_message})
        if self.silent:
            return {"interrupted": True}
        answer = f"{self.host} answers: {user_message}"
        seed_messages(store, SID, {"role": "assistant", "content": answer})
        return {"final_response": answer, "completed": True}

    async def seconds(self, count):
        """*count* seconds of the far process's two loops."""
        for second in range(count):
            self.computer.stack.now[0] += 1
            await asyncio.to_thread(self.far.lease_tick)
            await asyncio.to_thread(self.far.tick, second % 5 == 0)
