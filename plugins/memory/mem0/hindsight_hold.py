"""Hindsight maintenance window: hold every write, replay them in order (README "Maintenance window on Hindsight").

``window open --store hindsight`` writes <root>/state/hindsight-window.flag. While it is active, conclude, remember,
forget, restore and delete on ``backend: hindsight`` append the call to hindsight-window-journal.jsonl (mode 600,
fsynced) and answer "held". Never opened, a write pays one stat() of a missing file.

``close`` keeps the flag up until the journal is empty, so a write made during the replay queues behind the held ones.
The replay runs each call through the provider's own code, under the profile that made it. It stops at the first row
the store did not take: the window stays open and nothing passes that row. A row that can never land (HTTP 4xx,
unreadable) is moved to hindsight-window-rejected.jsonl instead. An unknown delete blocks replay until reconciled:
a later save may have reused the id.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import time
from collections import Counter
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from . import window

logger = logging.getLogger(__name__)

FLAG_NAME = "hindsight-window.flag"
JOURNAL_NAME = "hindsight-window-journal.jsonl"
REJECTED_NAME = "hindsight-window-rejected.jsonl"
REPLAY_LOCK_NAME = "hindsight-window-replay.lock"
DELETE_UNKNOWN = "delete outcome unknown: reconcile the held delete with the store and check for a later save before proceeding"


class Rejected(Exception):
    """This row can never land."""


class NotThisProfile(Exception):
    """The profile that made the call is not set up as it was then."""


class DeleteUnknown(Exception):
    """The held delete may have committed. Do not replay it automatically."""


class StoreError(Exception):
    """The error text of a tool reply."""


def flag_path() -> Path:
    return window.state_dir() / FLAG_NAME


def _journal() -> Path:
    return window.state_dir() / JOURNAL_NAME


def _replaying() -> Path:
    return window.state_dir() / (JOURNAL_NAME + window.REPLAYING_SUFFIX)


def _rejected() -> Path:
    return window.state_dir() / REJECTED_NAME


def active() -> bool:
    return window.flag_active(flag_path())[0]


def _lines(path: Path) -> List[str]:
    # split, not splitlines(): a fact may contain U+2028
    return [ln for ln in path.read_text(encoding="utf-8-sig").split("\n") if ln.strip()] if path.exists() else []


def held() -> List[str]:
    return _lines(_replaying()) + _lines(_journal())


def held_ids(tool: str, agent_id: str) -> int:
    """How many ids this agent's held calls of ``tool`` name: they count against its hourly cap."""
    n = 0
    for line in held():
        with contextlib.suppress(ValueError):
            e = json.loads(line)
            if (e["tool"], e["agent_id"]) == (tool, agent_id) and not e["args"].get("restore"):
                n += len(e["args"].get("memory_ids") or []) - int(bool(e.get("pending")))  # already charged in the ledger
    return n


def held_names() -> set:
    """Every memory id that a held call names."""
    out: set = set()
    for line in held():
        with contextlib.suppress(ValueError, KeyError, AttributeError):
            args = json.loads(line)["args"]
            out.update([*(args.get("memory_ids") or []), *filter(None, [args.get("memory_id")])])
    return out


# ---- hold -----------------------------------------------------------------------------------------
def hold(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The tool reply when the window is open, else None (the caller writes to the store)."""
    if not active():
        return None
    until = "it closes"
    try:
        with window._journal_lock():  # close() takes the flag away under this lock, and only with the journal empty
            on, data = window.flag_active(flag_path())
            if not on:
                return None
            until = (data or {}).get("expires_at", until)
            _append(_journal(), json.dumps({**entry, "ts": time.time()}, ensure_ascii=False))
    except Exception as e:
        logger.error("hindsight window: a write could NOT be held: %s", type(e).__name__)
        return {"error": f"Hindsight maintenance window until {until}, and the change could not be held "
                         f"({type(e).__name__}). It was NOT applied. Re-issue it after the window."}
    return {"result": f"held: Hindsight maintenance window until {until}. The change is saved on disk and is applied "
                      f"when the window closes. Do not re-issue it.", "held": True}


def _append(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (line + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        size = os.fstat(fd).st_size
        try:
            if os.write(fd, data) != len(data):
                raise OSError("short write")
            os.fsync(fd)
        except OSError:
            os.ftruncate(fd, size)  # half a line would swallow the next one
            raise
    finally:
        os.close(fd)


def _rewrite(path: Path, lines: List[str]) -> None:
    if not lines:
        path.unlink(missing_ok=True)
        return
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("".join(ln + "\n" for ln in lines))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---- replay ---------------------------------------------------------------------------------------
@contextlib.contextmanager
def _profile(home: str) -> Iterator[None]:
    """mem0.json, .env and the ledgers of ``home``, as in the session that made the call."""
    from agent.secret_scope import build_profile_secret_scope, reset_secret_scope, set_secret_scope
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    override = set_hermes_home_override(home)
    try:
        scope = set_secret_scope(build_profile_secret_scope(Path(home)), profile_home=home)
        try:
            yield
        finally:
            reset_secret_scope(scope)
    finally:
        reset_hermes_home_override(override)


def _parse(line: str) -> Dict[str, Any]:
    try:
        e = json.loads(line)
        if not (isinstance(e["args"], dict) and all(isinstance(e[k], str) for k in
                                                    ("tool", "home", "target", "user_id", "agent_id"))):
            raise ValueError
        float(e["ts"])
        return e
    except (ValueError, KeyError, TypeError):
        raise Rejected("unreadable") from None


def _provider(entry: Dict[str, Any]):
    """The provider that made the call, without a session. Inside _profile(entry["home"])."""
    from . import Mem0MemoryProvider, _load_config, _resolve_backend
    from .hindsight_backend import target
    if not os.path.isdir(entry["home"]):
        raise NotThisProfile("its profile home is gone")
    config = _load_config()
    if _resolve_backend(config)[0] != "hindsight" or target(config, entry["user_id"]) != entry["target"]:
        raise NotThisProfile("its profile no longer writes to the Hindsight bank the change was made for")
    p = Mem0MemoryProvider()
    p._config, p._backend, p._recall_backend, p._host = config, "hindsight", "hindsight", entry["target"]
    p._user_id, p._agent_id, p._replay_at = entry["user_id"], entry["agent_id"], float(entry["ts"])
    p._pin_user_id = p._truthy(config.get("pin_user_id", False))
    p._orig_lane, p._orig_sender_id = entry.get("lane"), entry.get("sender")
    p._destructive_enabled = True  # it was when the call was held
    for name in ("max_delete_per_hour", "max_forget_per_hour"):
        if config.get(name) is not None:
            p._destructive_cfg[name] = int(config[name])
    return p


def _narrow(args, left):
    args["memory_ids"] = left
    for field in ("versions", "linked_to"):
        if field in args:
            args[field] = {k: v for k, v in args[field].items() if k in left}


def _apply(entry: Dict[str, Any], save: Callable[[Dict[str, Any]], None]) -> str:
    """"", or why a stored correction left the old fact live for good. Raises when the row must stay or be set aside.
    ``save``: rewrites the row. An atomic delete counts as unknown on disk from before it is sent until its reply says
    otherwise, so a process that dies in between leaves no row that the next close would send again."""
    from .capture_drain import _classify_add_error
    tool, args = entry["tool"], entry["args"]
    errors: List[Exception] = []
    try:
        with _profile(entry["home"]):
            p = _provider(entry)
            if tool == "mem0_conclude":
                if not p._queued_conclude_landed(args):
                    p._land_queued_conclude(args)
                return ""
            once = tool in ("mem0_delete", "mem0_forget") and not args.get("restore") and p._deletes_atomically()
            if entry.get("delete_unknown"):
                if not once or not (pending := entry.get("pending")):
                    raise DeleteUnknown
                client = p._get_client()
                mark = {k: pending[k] for k in ("operation_key", "action", "generation")}
                try:
                    receipt = client.lookup(pending["id"], mark)
                except Exception:
                    raise DeleteUnknown from None
                result = client.finish(receipt, pending["document_id"], pending["lease"])
                client.record(p, pending, client.outcome(pending["id"], "deleted" if tool == "mem0_delete" else "forgotten", result))
                args["memory_ids"] = args["memory_ids"][1:]
                if not args["memory_ids"]:
                    return ""
                entry.pop("delete_unknown")
                entry.pop("pending")
                _narrow(args, args["memory_ids"])
                save(entry)
            if once:
                def checkpoint(record, left):
                    _narrow(args, left)
                    entry.update(delete_unknown=True, pending=record)
                    save(entry)
                p._mark_operation = checkpoint
            out = p.remember(**args) if tool == "mem0_remember" else json.loads(p.handle_tool_call(tool, args))
        if out.get("delete_unknown") or (entry.get("delete_unknown") and "results" not in out):
            raise DeleteUnknown
        if once and out.get("error") and "results" in out:
            _narrow(args, [r["id"] for r in out["results"] if r["outcome"] in ("fail", "skipped")])
            entry.pop("delete_unknown", None)
            entry.pop("pending", None)
            save(entry)
        if (why := str(out.get("not_retired") or "")).startswith("hiding it failed"):
            raise StoreError(why)  # the correction is stored, the old fact still live: the next run hides it
        if out.get("error"):  # one per id when there are ids: a row is rejected only if every failed id was
            errors = [StoreError(r["error"]) for r in out.get("results") or [] if r.get("error")] or [
                StoreError(out["error"])]
    except DeleteUnknown:
        raise
    except Exception as e:
        errors = [e]
    for e in errors:
        if _classify_add_error(e) != "deterministic_client_error":
            raise e
    if errors:
        raise Rejected("the store rejected it")
    return re.sub(r"^\d+ ", "several ", why)  # the count differs per row, the reason does not


def _why(e: Exception) -> str:
    """For the operator's terminal: the kind of failure only, since an error text may quote an id."""
    from .capture_drain import _status_from_msg
    text = str(e)
    if isinstance(e, NotThisProfile):
        return text
    if code := _status_from_msg(text.lower()):
        return f"HTTP {code}"
    for known in ("auth or route problem", "still being written", "refused", "timed out"):
        if known in text:
            return known
    return type(e).__name__


def _save(rest: List[str], entry: Dict[str, Any]) -> None:
    _rewrite(_replaying(), [json.dumps(entry, ensure_ascii=False), *rest])


def replay() -> Tuple[int, int, int, str, Counter]:
    """(applied, rejected, still held, why it stopped or "", corrections that retired nothing by reason). Safe to run
    again, and while the window is open."""
    applied = rejected = 0
    kept: Counter = Counter()
    with window._journal_lock(window.state_dir() / REPLAY_LOCK_NAME):
        while True:
            if not _replaying().exists():
                with window._journal_lock(), contextlib.suppress(FileNotFoundError):
                    os.rename(_journal(), _replaying())
            rows = _lines(_replaying())
            if not rows:
                _replaying().unlink(missing_ok=True)
                return applied, rejected, 0, "", kept
            for i, line in enumerate(rows):
                entry = None
                try:
                    entry = _parse(line)
                    if why := _apply(entry, partial(_save, rows[i + 1:])):
                        kept[why] += 1
                    applied += 1
                except DeleteUnknown:
                    # Keep the whole batch and its successors behind the same barrier on the next close.
                    _save(rows[i + 1:], {**entry, "delete_unknown": True})
                    return applied, rejected, len(held()), DELETE_UNKNOWN, kept
                except Rejected as e:
                    logger.error("hindsight window replay: a row was set aside in %s: %s", REJECTED_NAME, e)
                    _append(_rejected(), line if entry is None else json.dumps(entry, ensure_ascii=False))
                    rejected += 1
                except Exception as e:
                    return applied, rejected, len(held()), _why(e), kept
                _rewrite(_replaying(), rows[i + 1:])


def close() -> Tuple[int, int, int, str, Counter]:
    """Replay, then remove the flag at a moment when nothing is held."""
    window.pause_flag_path().unlink(missing_ok=True)  # a held forget may need a queued turn to finish first
    applied = rejected = 0
    kept: Counter = Counter()
    while True:
        a, r, left, why, k = replay()
        applied, rejected, kept = applied + a, rejected + r, kept + k
        if why:
            return applied, rejected, left, why, kept
        with window._journal_lock():
            if not held():
                flag_path().unlink(missing_ok=True)
                return applied, rejected, 0, "", kept


def dry_run() -> int:
    """What a replay would send, in order: one line per run of like rows. Contacts no store, prints no text or id."""
    runs: List[List[Any]] = []
    problems: Counter = Counter()
    for line in held():
        try:
            e = _parse(line)
            if e.get("delete_unknown"):
                problems[DELETE_UNKNOWN] += 1
            verb = e["tool"].removeprefix("mem0_") if not e["args"].get("restore") else "restore"
            ids = len(e["args"].get("memory_ids") or []) or int(bool(e["args"].get("memory_id")))
            key = (verb, e["agent_id"], e["target"].partition("#")[2])
            try:
                with _profile(e["home"]):
                    _provider(e)
            except Exception as ex:
                problems[_why(ex)] += 1
        except Rejected:
            key, ids = ("unreadable", "-", "-"), 0
            problems["unreadable: would be set aside"] += 1
        if runs and runs[-1][0] == key:
            runs[-1][1] += 1
            runs[-1][2] += ids
        else:
            runs.append([key, 1, ids])
    for (verb, agent, bank), rows, ids in runs:
        print(f"verb={verb} agent={agent} bank={bank} rows={rows} ids={ids}")
    for why, n in sorted(problems.items()):
        print(f"PROBLEM rows={n} {why}")
    print(f"held={sum(r[1] for r in runs)} dry run: nothing was sent or changed")
    return 1 if problems else 0
