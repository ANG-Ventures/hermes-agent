"""A session host: its profile homes, the sync loop beside them, its lease client, the pull and its search tools."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any, Optional

import plugins.context_engine.lcm.engine as lcm_engine
from agent.context_engine.host import bind_engine_host
from agent.conversation_compression_archive import commit_compaction, held_archive_coverage
from fabric.contracts import wire
from fabric.lease import LeaseClient, http_post, lease_client
from fabric.receiver.service import call
from fabric.search import central_reads
from fabric.sync import SyncLoop, SyncState, pull_session, sender, single_writer
from fabric.sync.__main__ import _source, _tree, main as sync_main
from fabric.sync.loop import answering
from persistence.conversation.messages import NewMessage
from persistence.conversation.usage import TokenCounts
from persistence_assembly import open_persistence, profile_scope
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.tools import lcm_expand, lcm_grep
from tests.fixtures.storage_seed import seed_session
from tests.waiting import wait_until
from tools.session_search_tool import session_search

from .side import KEY_ID, SETTLE_S, Difference, Side, expect

_PUSH = re.compile(r"push session=(\S+) result=(\w+) rows=(\d+) bytes=(\d+) seconds=([\d.]+)")


class _Agent:
    """What ``bind_engine_host`` holds weakly; nothing here reads the owner."""

    context_compressor: Any


def _summary(text: str, *_args: Any, **_options: Any) -> tuple[str, int]:
    """In place of the model that writes LCM's summaries."""
    return "SUMMARY of " + " ".join(re.findall(r"topic-\w+", text)[:3]), 1


class Host(Side):
    """A session host: its profile homes, the sync loop beside them, its lease client and its search tools."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.stop, self.threads, self.engines, self.agents = threading.Event(), [], {}, []
        lcm_engine.summarize_with_escalation = _summary

    def start(self, name: str, homes: list[str], doors: dict[str, Any]) -> None:
        self.name, self.doors, self.key = name, doors, bytes.fromhex(doors["key"])
        self.homes = {home: self.root / home for home in homes}
        Path(os.environ["SSL_CERT_FILE"]).write_text(doors["cert"])
        keys = self.root / "keys.json"
        keys.write_text(json.dumps({KEY_ID: doors["key"]}))
        self.config = {"placement": {"sessions": "fabric"}, "fabric": {"central_copy": {
            "receiver": doors["receiver"], "copies": [doors["copy"]], "keys": str(keys)}}}
        self.sync = {"enabled": True, "host": name, "receiver": doors["receiver"], "keys": str(keys),
                     "state": str(self.root / "sync.db"), "homes": [str(path) for path in self.homes.values()],
                     "single_writer": True, "grants": str(self.root / "grants.json")}
        (self.root / "sync.json").write_text(json.dumps(self.sync))
        self.stores = {}
        for home, path in self.homes.items():
            path.mkdir(exist_ok=True)
            (path / "config.yaml").write_text(json.dumps(self.config))      # JSON is YAML
            self.stores[home] = open_persistence(profile_scope(home=path), eager=True)
            expect(sync_main(["prepare", "--home", str(path)]) == 0, f"{home} could not be prepared")
        self.coordinator = http_post(doors["coordinator"], doors["token"])
        lease = lease_client(self.config, name, self.coordinator, keys={KEY_ID: self.key},
                             grants_file=self.root / "grants.json")
        assert lease is not None
        self.lease: LeaseClient = lease
        self._thread(self._gateway)

    def _thread(self, target: Callable[[], None]) -> None:
        # health: allow HX012 -- a rig process has one home for its whole life
        self.threads.append(threading.Thread(target=target, daemon=True))
        self.threads[-1].start()

    def _gateway(self) -> None:
        """The gateway's part of the lease: say once a second which sessions run here."""
        while not self.stop.wait(1.0):
            self.lease.confirm({session: time.time_ns() // 1_000_000 for session in self.lease.sessions()})
            self.lease.tick()

    def close(self) -> None:
        self.stop.set()
        for thread in self.threads:
            thread.join(30)
        super().close()

    def ask(self, name: str, **args: Any) -> Any:
        """A call of the receiver's door."""
        return call(self.doors["receiver"], name, args, KEY_ID, self.key)

    # ---- conversations

    def engine(self, home: str) -> Any:
        if home not in self.engines:
            path = self.homes[home]
            config = LCMConfig(database_path=str(path / "lcm.db"), fresh_tail_count=4, leaf_chunk_tokens=300,
                               fresh_tail_token_budget_enabled=False)
            made = lcm_engine.LCMEngine(config=config, hermes_home=str(path))
            made.update_model(model="rig", context_length=200_000)
            agent = _Agent()
            agent.context_compressor = made
            bind_engine_host(agent, lambda _owner: None)
            self.agents.append(agent)
            self.engines[home] = made
        return self.engines[home]

    def talk(self, home: str, session: str, topic: str, turns: int = 6, pad: int = 400) -> None:
        store = self.stores[home]
        if store.sessions.get(session) is None:
            seed_session(store, session, "cli", system_prompt=f"the prompt of {session}")
        for turn in range(turns):
            words = f"topic-{topic} turn {turn}"
            tool = {"id": f"{topic}-{turn}", "type": "function",
                    "function": {"name": "terminal", "arguments": json.dumps({"command": f"echo {words}"})}}
            store.messages.append_batch(session, [NewMessage.from_live(message) for message in (
                {"role": "user", "content": f"{words}: what is the state, caf\u00e9?"},
                {"role": "assistant", "content": "", "tool_calls": [tool]},
                {"role": "tool", "tool_call_id": tool["id"], "tool_name": "terminal", "content": f"{words} " + "x" * pad},
                {"role": "assistant", "content": f"{words}: it is well."})])

    def edit(self, home: str, session: str) -> None:
        store = self.stores[home]
        row = store.messages.latest_row_id(session)
        expect(store.messages.set_user_message_content(session, row, "topic-edited after it was sent"), "no row was edited")

    def usage(self, home: str, session: str) -> None:
        self.stores[home].usage.record_auxiliary_usage(session, "title", model="rig", tokens=TokenCounts(input_tokens=7))

    def compact(self, home: str, session: str) -> None:
        """As the agent does it in place: LCM writes its nodes, then the store archives the rows they stand for."""
        store, engine = self.stores[home], self.engine(home)
        engine.on_session_start(session, platform="cli", context_length=200_000)
        live = [message.as_openai_message() for message in store.messages.read_conversation(session)]
        covered, unresolved = held_archive_coverage(live)
        compacted = engine.compress(live)
        expect(engine._last_compression_status == "compacted", f"LCM says {engine._last_compression_status}")
        tail = sum(bool(message.pop("_compaction_tail", None)) for message in compacted)
        commit_compaction(None, store, session, compacted, tail_count=tail, covered_ids=covered,
                          unresolved_held=unresolved)

    # ---- the sync loop

    def sync_up(self) -> None:
        """The loop as it ships: a process of its own, with the lease client's grants from its file."""
        self.spawn("sync", [sys.executable, "-m", "fabric.sync", "run", "--config", self.root / "sync.json"])

    def _grant(self, session: str) -> dict[str, Any]:
        """The lease's grant for a session held here; the others have one writer."""
        return self.lease.grant(session) or dict(single_writer(self.name, KEY_ID, self.key)(session))

    def pushes(self, session: str = "") -> list[list[Any]]:
        """[session, result, rows, bytes, seconds] of every push the loop here had an answer to."""
        return [[sid, result, int(rows), int(size), float(took)]
                for sid, result, rows, size, took in _PUSH.findall(self.log("sync")) if session in ("", sid)]

    # ---- the copy against the stores

    def _rows(self, home: str, sql: str, *args: Any) -> list[dict[str, Any]]:
        """Read past the store's own code and the loop's reader."""
        with closing(sqlite3.connect(f"file:{self.homes[home]}/state.db?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            return [wire.row_to_wire(dict(row)) for row in conn.execute(sql, args)]

    def _differs(self, home: str, session: str) -> tuple[str, int, int]:
        """What of *session*'s copy is not the store's ("" when it all is), its rows and its summary nodes."""
        copy = self.ask("session", session_id=session)
        rows = self._rows(home, "SELECT * FROM messages WHERE session_id = ? ORDER BY id", session)
        tree = _tree(self.homes[home], session)
        nodes = len(tree["nodes"]) if tree else 0
        if copy is None:
            return f"{session}: not in the central copy", len(rows), nodes
        names = ("messages", "nodes", "lifecycle", "files")
        parts = [("rows", copy["messages"], rows),
                 ("session row", [copy["session"]], self._rows(home, "SELECT * FROM sessions WHERE id = ?", session)),
                 ("usage", copy["usage"], self._rows(home, "SELECT * FROM session_model_usage WHERE session_id = ?", session)),
                 ("summary tree", [{name: copy["lcm"][name] for name in names}] if "lcm" in copy else [],
                  json.loads(json.dumps([{name: tree[name] for name in names}] if tree else [])))]
        for part, there, here in parts:
            if there != here:
                at = next((n for n, (one, other) in enumerate(zip(there, here)) if one != other), min(len(there), len(here)))
                columns = [name for name in here[at] if there[at].get(name) != here[at][name]] \
                    if at < min(len(there), len(here)) else []
                return (f"{session}: {part}: {len(there)} in the copy, {len(here)} in {self.name}/{home}; first difference "
                        f"at {at} {columns}"), len(rows), nodes
        return "", len(rows), nodes

    def settled(self, without: list[str]) -> dict[str, int]:
        """Wait until the copy of every session here, but those *without*, is the store's; the totals."""
        def total() -> Optional[dict[str, int]]:
            found = {"sessions": 0, "rows": 0, "nodes": 0}
            for home in self.homes:
                for row in self._rows(home, "SELECT id FROM sessions"):
                    if row["id"] not in without:
                        self.differs, rows, nodes = self._differs(home, row["id"])
                        if self.differs:
                            return None
                        for name, count in (("sessions", 1), ("rows", rows), ("nodes", nodes)):
                            found[name] += count
            return found
        try:
            return wait_until(lambda: self._quiet(total), SETTLE_S, 0.5, "the copy")
        except AssertionError:
            raise Difference(f"after {SETTLE_S:g} s: {self.differs}") from None

    def _quiet(self, read: Callable[[], Any]) -> Any:
        try:
            return read()
        except OSError as error:
            self.differs = f"the receiver: {error}"
            return None

    def history(self, home: str, session: str) -> list[list[Any]]:
        """[uid, role, content, tool calls] of every row, in the store's order. A summary heading's node number is
        left out: it is the number of one computer's ``lcm.db``, and a pull writes this computer's in its place."""
        rows = self._rows(
            home, "SELECT message_uid, role, content, tool_calls FROM messages WHERE session_id = ? ORDER BY id", session)
        return [[uid, role, re.sub(r"( Summary \(d\d+, node )\d+", r"\1#", content or ""), calls]
                for uid, role, content, calls in map(dict.values, rows)]

    # ---- the lease and the move

    def grant(self, session: str) -> dict[str, Any]:
        sent = self.lease.now()
        try:
            answer = self.coordinator("/session/grant", {"session_id": session, "host": self.name})
        except urllib.error.HTTPError as error:
            return json.loads(error.read())
        self.lease.adopt(answer["grant"], sent)
        return answer["grant"]

    def held(self, session: str) -> dict[str, Any]:
        """The grant as it was last renewed."""
        held = self.lease.grant(session)
        assert held is not None, f"{self.name} does not hold {session}"
        return held

    def give_back(self, session: str) -> bool:
        self.lease.ended(session)
        return self.lease.release(session)

    def pull(self, home: str, session: str) -> dict[str, Any]:
        """Import *session* from the central copy, as a session host does before it continues one; what the live
        text's summary nodes answer to ``lcm_expand`` here, by number."""
        reads = central_reads(self.config, self.doors["receiver"], [self.doors["copy"]], KEY_ID, self.key, lambda _s: False)
        assert reads is not None
        self.engine(home)               # LCM makes the tables
        pull_session(self.homes[home], reads.pull(session).value, profile_name="default")
        live = json.dumps([message.as_openai_message() for message in self.stores[home].messages.read_conversation(session)])
        engine = self.engine(home)
        engine.on_session_start(session, platform="cli", context_length=200_000)
        named = sorted(set(map(int, re.findall(r"node[ _](?:id=)?(\d+)", live))))
        return {str(node): json.loads(lcm_expand({"node_id": node}, engine=engine)).get("error", "") for node in named}

    def old_grant(self, session: str, grant: dict[str, Any]) -> dict[str, Any]:
        """Show the coordinator and the receiver a grant this computer held before the move."""
        post, shown = self.coordinator, {"v": wire.VERSION, "host": self.name, "grants": [grant]}
        answers = {"renew": post("/session/renew", shown)["answers"][0]["result"],
                   "release": post("/session/release", shown)["released"]}
        self.lease.adopt(grant, self.lease.now())       # as a computer that slept through the move still holds it
        self.lease.renew_once()
        answers["may_work"] = self.lease.may_work(session)
        state = SyncState(self.root / "old-grant.db")
        results: list[str] = []
        loop: Any = SyncLoop([_source(path) for path in self.homes.values()], state,
                             sender(self.doors["receiver"], KEY_ID, self.key),
                             lambda sid: grant if sid == session else self._grant(sid),
                             answers=answering(self.doors["receiver"], KEY_ID, self.key))
        send = loop._send

        def noted(name: str, args: Any, size: int) -> Any:
            answer = send(name, args, size)
            if name == "push" and args["session_id"] == session:
                results.append(answer["result"])
            return answer
        loop._send = noted
        for index in range(len(self.homes)):
            loop._behind[index, session] = None
        while loop._behind:
            loop._offer(next(iter(loop._behind)))
        loop.close()
        state.close()
        return {**answers, "pushes": results}

    # ---- the tools

    def find(self, query: str) -> dict[str, Any]:
        """What both tools answer in the first home: the sessions they name and what they say of the central copy."""
        home = next(iter(self.homes))
        answers = {"session_search": session_search(persistence=self.stores[home], query=query, limit=10),
                   "lcm_grep": lcm_grep({"query": query, "session_scope": "all", "limit": 50}, engine=self.engine(home))}
        found = {}
        for tool, text in answers.items():
            answer = json.loads(text)
            found[tool] = {"sessions": sorted({row["session_id"] for row in answer["results"]}),
                           "note": answer.get("central_copy", "")}
        return found
