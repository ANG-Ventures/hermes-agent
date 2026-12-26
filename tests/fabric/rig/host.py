"""A session host: its profile homes, the sync loop beside them, its lease client, the pull and its search tools."""
from __future__ import annotations

import json
import logging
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
from fabric.sync import SyncLoop, SyncState, sender, single_writer
from fabric.sync.__main__ import _loop, _source, _tree, main as sync_main
from fabric.sync.state import Sent
from persistence.conversation.messages import NewMessage
from persistence.conversation.usage import TokenCounts
from persistence.sqlite.admin import SQLiteProfileRepairAdmin
from persistence_assembly import open_persistence, profile_scope
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.session_move import import_session_tree
from plugins.context_engine.lcm.tools import lcm_expand, lcm_grep
from tests.fixtures.storage_seed import seed_session
from tests.waiting import wait_until
from tools.session_search_tool import session_search

from .side import KEY_ID, PROBE, SETTLE_S, Difference, Side, expect

_PUSH = re.compile(r"push session=(\S+) result=(\w+) rows=(\d+) bytes=(\d+) seconds=([\d.]+)")


class TakeoverLoop(SyncLoop):
    """Stand-in for the step ``SyncLoop`` holds back: the first push of a session that was *imported* here from the
    copy at a position names that epoch and version as what its history was built on, and is one batch."""

    imported: dict[str, dict[str, Any]] = {}

    def _locate(self, source, session_id, lease, sent):
        base = self.imported.get(session_id)
        if base and base["epoch"] < lease["epoch"] and (sent is None or sent.epoch != lease["epoch"]):
            held = self._send("position", {"session_id": session_id}, 0)
            if held and held["epoch"] == base["epoch"]:
                return Sent(source.name, lease["epoch"], replaces=True)
        return super()._locate(source, session_id, lease, sent)

    def _batch(self, source, session_id, lease, sent, delta):
        batch, after, more = super()._batch(source, session_id, lease, sent, delta)
        base = self.imported.get(session_id)
        if base and base["epoch"] < batch["epoch"]:
            batch.update(base_epoch=base["epoch"], base_version=base["version"])
        return batch, after, more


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
        self.stops: list[list[str]] = []
        self.stop, self.threads, self.engines, self.agents = threading.Event(), [], {}, []
        self.imported: dict[str, dict[str, Any]] = {}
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
                     "single_writer": True}
        (self.root / "sync.json").write_text(json.dumps(self.sync))
        self.stores = {}
        for home, path in self.homes.items():
            path.mkdir(exist_ok=True)
            (path / "config.yaml").write_text(json.dumps(self.config))      # JSON is YAML
            self.stores[home] = open_persistence(profile_scope(home=path), eager=True)
            expect(sync_main(["prepare", "--home", str(path)]) == 0, f"{home} could not be prepared")
        lease = lease_client(self.config, name, http_post(doors["coordinator"]), keys={KEY_ID: self.key},
                             on_stop=lambda session, reason: self.stops.append([session, reason]))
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
        """The loop as it ships: a process of its own."""
        self.spawn("sync", [sys.executable, "-m", "fabric.sync", "run", "--config", self.root / "sync.json"])

    def sync_down(self) -> None:
        self.end("sync")

    def _grant(self, session: str) -> dict[str, Any]:
        """The lease's grant for a session held here; the others have one writer."""
        if session in self.lease.sessions():
            return self.lease._held[session].grant
        return dict(single_writer(self.name, KEY_ID, self.key)(session))

    def _made_loop(self, kind: type[SyncLoop], state: SyncState, leases: Any) -> SyncLoop:
        return kind([_source(path) for path in self.homes.values()], state,
                    sender(self.doors["receiver"], KEY_ID, self.key), leases)

    def takeover_up(self) -> None:
        """The loop in this process, where the grants are, with the stand-in for the first push of a moved session."""
        log = logging.FileHandler(self.root / "sync.log")
        logging.getLogger("fabric.sync").addHandler(log)
        logging.getLogger("fabric.sync").setLevel(logging.INFO)

        def run() -> None:
            state = SyncState(self.root / "sync.db")
            loop: Any = self._made_loop(TakeoverLoop, state, self._grant)
            loop.imported = self.imported
            while not self.stop.wait(0 if loop.behind else 1.0):
                loop.tick()
            loop.close()
            state.close()
        self._thread(run)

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
        """[uid, role, content, tool calls] of every row, in the store's order."""
        return [list(row.values()) for row in self._rows(
            home, "SELECT message_uid, role, content, tool_calls FROM messages WHERE session_id = ? ORDER BY id", session)]

    # ---- the lease and the move

    def grant(self, session: str) -> dict[str, Any]:
        sent = self.lease.now()
        try:
            answer = http_post(self.doors["coordinator"])("/session/grant", {"session_id": session, "host": self.name})
        except urllib.error.HTTPError as error:
            return json.loads(error.read())
        self.lease.adopt(answer["grant"], sent)
        return answer["grant"]

    def held(self, session: str) -> dict[str, Any]:
        """The grant as it was last renewed, and whether the session may work."""
        held = self.lease._held.get(session)
        return {"grant": held.grant if held else None, "may_work": self.lease.may_work(session), "stops": self.stops}

    def give_back(self, session: str) -> bool:
        self.lease.ended(session)
        return self.lease.release(session)

    def pull(self, home: str, session: str) -> None:
        """Import *session* from the central copy: the tree, then the rows."""
        reads = central_reads(self.config, self.doors["receiver"], [self.doors["copy"]], KEY_ID, self.key, lambda _s: False)
        assert reads is not None
        pulled = reads.pull(session).value
        self.imported[session] = pulled.pop("position")
        self.engine(home)               # LCM makes the tables
        database, files = self.homes[home] / "lcm.db", self.homes[home] / "lcm-large-outputs"
        import_session_tree(database, files, pulled["lcm"])
        payload = {**pulled, "messages": [wire.row_from_wire(row) for row in pulled["messages"]]}
        expect(self._admin(home).import_moved_session(payload, profile_name="default") == "imported",
               f"{session} was not imported into {self.name}/{home}")

    def _admin(self, home: str) -> SQLiteProfileRepairAdmin:
        return SQLiteProfileRepairAdmin(self.homes[home] / "state.db", read_only=False)

    def old_grant(self, session: str, grant: dict[str, Any]) -> dict[str, Any]:
        """Show the coordinator and the receiver a grant this computer held before the move."""
        post, shown = http_post(self.doors["coordinator"]), {"v": wire.VERSION, "host": self.name, "grants": [grant]}
        answers = {"renew": post("/session/renew", shown)["answers"][0]["result"],
                   "release": post("/session/release", shown)["released"]}
        self.lease.adopt(grant, self.lease.now())       # as a computer that slept through the move still holds it
        self.lease.renew_once()
        answers["may_work"] = self.lease.may_work(session)
        state = SyncState(self.root / "old-grant.db")
        results: list[str] = []
        loop: Any = self._made_loop(SyncLoop, state, lambda sid: grant if sid == session else self._grant(sid))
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

    # ---- where two parts do not fit: each answers what it saw, or None when the parts fit now

    def gap_grants(self) -> Optional[str]:
        try:
            loop, state = _loop({**self.sync, "single_writer": False, "state": str(self.root / "gap.db")},
                                list(self.homes.values()))
        except ValueError as error:
            return str(error)
        loop.close()
        state.close()
        return None

    def gap_run_files_a_tail(self) -> Optional[str]:
        """The shipped loop process meets a session that was moved here: it signs epoch 1 for it."""
        wait_until(lambda: self.pushes(PROBE), SETTLE_S, 0.5, "the loop's push of the moved session")
        return "tail" if self.pushes(PROBE)[-1][1] == "tail" else None

    def gap_held_back(self) -> Optional[str]:
        """The shipped loop, given the coordinator's grant for a session that was moved here."""
        state = SyncState(self.root / "gap.db")
        loop = self._made_loop(SyncLoop, state, self._grant)
        try:
            loop.drain()
            held = self.ask("position", session_id=PROBE)
            granted = self._grant(PROBE)["epoch"]
            return f"the copy stays at epoch {held['epoch']}, the grant is of epoch {granted}" \
                if held["epoch"] < granted else None
        finally:
            loop.close()
            state.close()

    def gap_node_numbers(self, home: str, session: str) -> Optional[str]:
        """The live text of a moved session tells the agent to expand its summary nodes by number."""
        live = json.dumps([message.as_openai_message() for message in self.stores[home].messages.read_conversation(session)])
        engine = self.engine(home)
        engine.on_session_start(session, platform="cli", context_length=200_000)
        named = sorted(set(map(int, re.findall(r"node[ _](?:id=)?(\d+)", live))))
        expect(named, "the live text of the moved session names no summary node")
        answers = [json.loads(lcm_expand({"node_id": node}, engine=engine)) for node in named]
        return next((answer["error"] for answer in answers if "error" in answer), None)

    def gap_present(self, home: str, session: str) -> Optional[str]:
        """The session comes back to a store that still has it from before the move."""
        pulled = self.ask("session", session_id=session)
        payload = {**pulled, "messages": [wire.row_from_wire(row) for row in pulled["messages"]]}
        said = self._admin(home).import_moved_session(payload, profile_name="default")
        rows = len(self.history(home, session))
        return f"answers {said!r} and leaves {rows} rows, the copy has {len(pulled['messages'])}" \
            if rows != len(pulled["messages"]) else None
