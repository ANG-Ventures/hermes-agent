"""Hand the saves still held for mem0 to Hindsight at the write flip (README "Order of the write flip").

    cd <hermes-agent checkout> && HERMES_HOME=<profile home> \\
        venv/bin/python -m plugins.memory.mem0.readdress [--dry-run]

Held = capture_queue.db rows addressed to a mem0 host, and the maintenance window's journal. Both files
belong to the machine, not to one profile: run it once per machine, after its last profile is on
``backend: hindsight`` (all with the same ``hindsight_host``). It contacts no store; the normal drain
worker sends the rows.

A turn goes to the bank of the profile that queued it; a save, forget, restore or delete to the bank of
the user it was made for. The writes in the journal keep their order.
Exit 0 = nothing is left for mem0, 1 = something is still held (the reasons are printed), 2 = refused.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import Mem0MemoryProvider, _iso_utc, _load_config, _resolve_backend, _url_origin, window
from .capture_pipeline import default_queue_path
from .capture_queue import _SCHEMA, CHANGE_KEY_PREFIX, KIND_CONCLUDE, CaptureQueue, conclude_idem_key
from .hindsight_backend import target as hindsight_target

_OPEN = "status IN ('pending','inflight')"
# Any mem0 host: unlike a Hindsight target it has no "#bank". ('' = any store: every worker takes those.)
_FOR_MEM0 = f"{_OPEN} AND target<>'' AND instr(target,'#')=0"


def _journal_files() -> List[Path]:
    path = window.journal_path()
    return [path.with_name(path.name + window.REPLAYING_SUFFIX), path]  # a crashed replay's rest first


def _journal_lines() -> List[str]:
    return [ln for f in _journal_files() if f.exists()
            for ln in f.read_text(encoding="utf-8-sig").split("\n") if ln.strip()]  # not splitlines(): U+2028


def _read_only() -> sqlite3.Connection:
    path = default_queue_path()
    if os.path.exists(path):
        conn = sqlite3.connect(f"{Path(path).as_uri()}?mode=ro", uri=True, timeout=10)
    else:
        conn = sqlite3.connect(":memory:")
        conn.executescript(_SCHEMA)
    conn.row_factory = sqlite3.Row
    return conn


def _counts(conn: sqlite3.Connection, journal: int) -> Dict[str, int]:
    one = lambda sql: conn.execute(f"SELECT COUNT(*) FROM capture_queue WHERE {sql}").fetchone()[0]
    return {"mem0_queue": one(_FOR_MEM0), "mem0_journal": journal,
            "hindsight_queue": one(f"{_OPEN} AND instr(target,'#')>0")}


def held_for_mem0() -> Tuple[int, int]:
    """(queue rows, journal entries) still addressed to mem0. Reads only."""
    with contextlib.closing(_read_only()) as conn:
        counts = _counts(conn, len(_journal_lines()))
    return counts["mem0_queue"], counts["mem0_journal"]


def _home_config(home: str) -> Dict[str, Any]:
    """mem0.json + .env of ``home``: MEM0_USER_ID lives in the profile's .env."""
    from agent.secret_scope import build_profile_secret_scope, reset_secret_scope, set_secret_scope
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    override = set_hermes_home_override(home)
    scope = set_secret_scope(build_profile_secret_scope(Path(home)), profile_home=home)
    try:
        return _load_config()
    finally:
        reset_secret_scope(scope)
        reset_hermes_home_override(override)


def _turn_target(payload: Dict[str, Any], own_home: str, configs: Dict[str, Dict[str, Any]]) -> str:
    """Raises ValueError (the reason the row stays) when the turn's bank is not certain."""
    home = os.path.realpath(payload.get("home") or own_home)
    if home not in configs:
        configs[home] = _home_config(home)
    config = configs[home]
    if home != own_home and _resolve_backend(config)[0] != "hindsight":
        raise ValueError("its profile is not on backend hindsight")
    user = str(config.get("user_id") or "").strip()
    if not (user and Mem0MemoryProvider._truthy(config.get("pin_user_id", False))):
        # The row does not say whose turn it was: another sender's bank must not get it.
        raise ValueError("its profile pins no user_id, so the turn's user is unknown")
    return hindsight_target(config, user)


def _save_target(config: Dict[str, Any], entry: Dict[str, Any]) -> str:
    user = str(entry.get("user_id") or "").strip()
    if not (user and (entry.get("text") or (entry.get("op") and entry.get("ids") and entry.get("key")))):
        raise ValueError("no user_id, or neither a text nor a change")
    return hindsight_target(config, user)


def readdress(*, dry_run: bool = False) -> int:
    from hermes_constants import get_hermes_home
    own_home = os.path.realpath(get_hermes_home())
    config = _home_config(own_home)
    backend, _, problem = _resolve_backend(config)
    if backend != "hindsight":
        print(f"{'the real run would refuse' if dry_run else 'refused'}: {own_home} is on backend mem0"
              + (f" ({problem})" if problem else ""))
        if not dry_run:
            return 2
    now = time.time()
    configs = {own_home: config}
    groups: collections.Counter = collections.Counter()
    held: collections.Counter = collections.Counter()
    moves: List[tuple] = []  # (old key or None, new key, kind, target, payload, created_at)
    stay: List[str] = []     # journal lines that cannot be moved

    def add(profile, source, old_key, new_key, kind, target, payload, created_at):
        host, _, bank = target.partition("#")
        groups[(profile, source, f"{_url_origin(host)}#{bank}")] += 1
        moves.append((old_key, new_key, kind, target, payload, created_at))

    # The journal lock keeps a save from being journaled between the read and the removal below.
    with contextlib.nullcontext() if dry_run else window._journal_lock():
        with contextlib.closing(_read_only() if dry_run else CaptureQueue(default_queue_path())._connect()) as conn:
            if not dry_run:
                conn.execute("PRAGMA synchronous=FULL")  # the journal is removed on the strength of this commit
                conn.execute("BEGIN IMMEDIATE")
            lines = _journal_lines()
            before = _counts(conn, len(lines))
            for row in conn.execute(f"SELECT * FROM capture_queue WHERE {_FOR_MEM0}").fetchall():
                try:
                    if row["status"] == "inflight" and (row["leased_until"] or 0) >= now:
                        raise ValueError("being sent to mem0 right now: run this again in 2 minutes")
                    payload = json.loads(row["payload"])
                    if row["kind"] == KIND_CONCLUDE:
                        target = _save_target(config, payload)
                        key = conclude_idem_key(payload["user_id"], payload.get("agent_id"), payload["text"], target)
                        meta = {"source_turn_at": _iso_utc(payload.get("queued_at") or row["created_at"]),
                                **(payload.get("metadata") or {})}
                        payload.update(host=target, metadata=meta)
                        profile = f"{payload.get('agent_id')}(agent_id)"
                    else:
                        target, key = _turn_target(payload, own_home, configs), row["idem_key"]
                        payload["provenance"] = {**(payload.get("provenance") or {})}
                        if not payload["provenance"].get("source_turn_at"):  # Hindsight ranks by date
                            payload["provenance"].update(source_turn_at=_iso_utc(row["created_at"]),
                                                         source_turn_at_defaulted=True)
                        profile = payload.get("profile") or "unknown"
                    add(profile, f"queue/{row['kind']}", row["idem_key"], key, row["kind"], target, payload,
                        row["created_at"])
                except ValueError as e:
                    held[f"queue/{row['kind']}: {e}"] += 1
            for line in lines:
                try:
                    entry = json.loads(line)
                    if not isinstance(entry, dict):
                        raise ValueError("not an object")
                    target, at = _save_target(config, entry), window._parse_ts(entry.get("ts"))
                    if entry.get("op"):  # its mem0 ids are the document ids in Hindsight
                        add(f"{entry.get('agent_id')}(agent_id)", "journal", None, CHANGE_KEY_PREFIX + entry["key"],
                            KIND_CONCLUDE, target, {**entry, "host": target, "queued_at": at}, at)
                        continue
                    payload = {"text": entry["text"], "user_id": entry["user_id"], "agent_id": entry.get("agent_id"),
                               "metadata": {"write_kind": "deliberate", "source_turn_at": _iso_utc(at),
                                            "dedup_hash": Mem0MemoryProvider._bgr_norm_hash(entry["text"]),
                                            **(entry.get("metadata") or {})},
                               "host": target, "queued_at": at}
                    key = conclude_idem_key(entry["user_id"], entry.get("agent_id"), entry["text"], target)
                    add(f"{entry.get('agent_id')}(agent_id)", "journal", None, key, KIND_CONCLUDE, target, payload, at)
                except ValueError:  # no line text in the output: it may be a private fact
                    held["journal: unreadable entry"] += 1
                    stay.append(line)

            for (profile, source, target), n in sorted(groups.items()):
                print(f"profile={profile} from={source} to={target} rows={n}")
            for why, n in sorted(held.items()):
                print(f"HELD rows={n} {why}")
            print("before: " + " ".join(f"{k}={v}" for k, v in before.items()))
            if dry_run:
                print("dry run: nothing was changed")
                return 0

            already = 0
            for old_key, key, kind, target, payload, created_at in moves:
                if old_key:
                    conn.execute("DELETE FROM capture_queue WHERE idem_key=?", (old_key,))
                # A key that exists is the same save for the same bank, queued or landed: one row is enough
                # (a dead one never landed: queue it again).
                # Attempts start over: they were spent on mem0.
                already += 1 - conn.execute(
                    "INSERT INTO capture_queue (idem_key,payload,status,next_attempt_at,kind,target,"
                    "created_at,updated_at) VALUES (?,?,'pending',?,?,?,?,?) ON CONFLICT(idem_key) DO UPDATE SET "
                    "status='pending', attempts=0, payload=excluded.payload, next_attempt_at=excluded.next_attempt_at, "
                    "last_error=NULL, updated_at=excluded.updated_at WHERE capture_queue.status='dead'",
                    (key, json.dumps(payload), now, kind, target, created_at, now)).rowcount
            after = _counts(conn, len(stay))
            conn.execute("COMMIT")
        # Only after the commit. A crash in between leaves entries whose rows exist: the next run skips them.
        leftover, journal = _journal_files()
        if stay:
            tmp = journal.with_name(journal.name + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write("".join(line + "\n" for line in stay).encode("utf-8"))
            os.replace(tmp, journal)
        else:
            journal.unlink(missing_ok=True)
        leftover.unlink(missing_ok=True)
    print(f"moved={len(moves) - already} already_there={already}")
    print("after:  " + " ".join(f"{k}={v}" for k, v in after.items()))
    return 1 if held else 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m plugins.memory.mem0.readdress",
                                 description="Re-address the saves held for mem0 to Hindsight.")
    ap.add_argument("--dry-run", action="store_true", help="print the counts, change nothing")
    return readdress(dry_run=ap.parse_args(argv).dry_run)


if __name__ == "__main__":
    sys.exit(main())
