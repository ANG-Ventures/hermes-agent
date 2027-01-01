"""The one switch of the Linear backend: ``linear-off``, ``linear-on``, ``linear-status`` and the kill file (t_b4a40ad9).

Two files under ``kanban_home()`` decide, and ``config.yaml`` is never written: a board's entry stays there and is not
looked at while the board is off.

* :func:`kill_path`, ``linear.off``: while it exists, whatever it holds (``touch`` is enough), every board is off.
* :func:`record_path`, ``state/linear-off.json``: the boards that are off, each with its whole config entry as it was.

A board that is off is one no process treats as a Linear board, from the next time it asks: both files are looked at each
time, so a gateway needs no restart. Three places ask, and nothing else has to:

* the config readers (``kanban_db.linear_backend_boards``, ``kanban_backend_setting._board_owner_kanban_section``) see
  ``hermes`` for it;
* ``kanban_linear_out.linear_settings`` says "not a Linear board" for its file, also while the file is still enrolled. So
  a card that was pending or held is claimable, as on SQLite;
* every request asks again right before it is sent (``kanban_linear_request``; for the kill file also
  ``linear_client``), so a sync or a claim already under way sends nothing more. A request that was sent before is not
  taken back: what became of it is unknown, as after an outage, and the next enrolment reads it back.

``linear-off`` first writes the files, then takes each board's Linear tables out of use, in one call and with nothing to
name: it waits for the board's running ``linear-sync`` to end (:func:`kanban_linear_rebuild.run_lock`; that one can send
nothing any more and no new one starts), then for the batch in flight (the board sync lock), and does the rest in ONE
``BEGIN IMMEDIATE`` transaction. A worker's write is before it or after it, never between a check and the change, so there
is nothing to try again. When that step fails the board is off all the same; running the verb again finishes it.

``linear-on`` takes boards out of the record, and the kill file away last. The next ``linear-sync`` enrols the board again
over the id map that was kept, so every card keeps its issue, and as ``reenrol_continues`` does (:func:`continues`): a card
closed while the board was off closes its issue, and the checkpoint can be confirmed again.

A record that cannot be read counts as every board off, and ``linear-sync`` then fails instead of saying nothing.
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

HERMES, LINEAR = "hermes", "linear"
_EMPTY: dict = {"boards": {}, "continue": []}


def _home() -> Path:
    from hermes_cli.kanban_db import kanban_home
    return kanban_home()


def kill_path() -> Path:
    return _home() / "linear.off"


def record_path() -> Path:
    return _home() / "state" / "linear-off.json"


def _signature(path: Path) -> Optional[tuple]:
    """None: no such file. ``()``: it cannot be looked at."""
    from utils import file_signature
    try:
        return file_signature(os.stat(path))
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return ()


def _record() -> Optional[dict]:
    """The record; None when there is one that cannot be read."""
    try:
        rec = json.loads(record_path().read_text(encoding="utf-8-sig"))
        boards, resumed = rec["boards"], rec["continue"]
    except (FileNotFoundError, NotADirectoryError):
        return _EMPTY
    except (OSError, ValueError, KeyError, TypeError):
        return None
    good = isinstance(boards, dict) and isinstance(resumed, list) and all(isinstance(b, dict) for b in boards.values())
    return rec if good else None


# --- what everybody else asks -----------------------------------------------------------------------------------------

def killed() -> bool:
    """The kill file is there, or cannot be looked at."""
    return _signature(kill_path()) is not None


def reason(board: Optional[str]) -> str:
    """Why ``board`` is off, '' when it is on."""
    if killed():
        return f"Linear is switched off for every board ({kill_path()} exists)"
    rec = _record()
    if rec is None:
        return f"{record_path()} cannot be read, so every board counts as switched off"
    return f"Linear is switched off for board {board}" if board in rec["boards"] else ""


def off(board: Optional[str]) -> bool:
    return bool(reason(board))


def off_for(board: Optional[str], team_id: str, namespace: str) -> bool:
    """:func:`off` for a transport. One that was not told its ``board`` is off with any board that writes to its place."""
    if board is not None:
        return off(board)
    rec = _record()
    return killed() or rec is None or any(
        isinstance(e := b.get("entry"), dict) and (e.get("team_id"), e.get("namespace")) == (team_id, namespace)
        for b in rec["boards"].values())


def as_seen(section: dict) -> dict:
    """The board owner's ``kanban`` section with ``hermes`` in place of ``linear`` for every board that is off."""
    backend = section.get("backend")
    boards = backend.get("boards") if isinstance(backend, dict) else None
    gone = {b: HERMES for b, v in boards.items() if v == LINEAR and off(b)} if isinstance(boards, dict) else {}
    return {**section, "backend": {**(backend or {}), "boards": {**(boards or {}), **gone}}} if gone else section


def version() -> tuple:
    """Changes whenever a board may have gone off or on (``linear-watch`` reads its boards again then)."""
    return _signature(kill_path()), _signature(record_path())


def continues(board: str, settings: Optional[dict] = None) -> bool:
    """The next enrolment of ``board`` goes on with what the earlier one left in Linear: ``linear-on`` put it back, or its
    ``settings`` say ``reenrol_continues``."""
    from hermes_cli.kanban_backend_setting import REENROL_KEY
    return bool((settings or {}).get(REENROL_KEY)) or board in (_record() or _EMPTY)["continue"]


def claim(conn: sqlite3.Connection, task_id: str, claim_: Callable, **kw: Any) -> Any:
    """``kanban_linear_out.gated_claim``, except that a refusal or an error because the board went off while the claim was
    judged (its tables may be gone by now) is no answer: the claim is then the one of a board on SQLite."""
    from hermes_cli import kanban_linear_out as lo
    board = (lo._owner_row(conn) or ("", ""))[1]
    try:
        return lo.gated_claim(conn, task_id, claim_, **kw)
    except (RuntimeError, sqlite3.OperationalError):
        if not off(board):
            raise
    return claim_(conn, task_id, **kw)


def sync_refused(board: str, args: Any, what: str = "nothing sent, nothing read") -> Optional[int]:
    """The exit code of ``linear-sync`` for a board that is off, said why; None: it is on. An ordinary sync has nothing to
    do and that is no failure, what an operator asked for by name did not run."""
    if not (why := reason(board)):
        return None
    asked = any(getattr(args, name, False) for name in ("rebuild", "dry_run", "checkpoint_bootstrap", "attribution_upgrade"))
    print(f"linear-sync: {why}; {what}", file=sys.stderr if asked else sys.stdout)
    return 2 if asked or _record() is None else 0


def sync_run(conn: sqlite3.Connection, board: str, args: Any, run: Callable[[], int]) -> int:
    """``run``, one ``linear-sync`` of ``board``, under the lock ``linear-off`` waits for."""
    from hermes_cli import kanban_linear_rebuild as klr
    with klr.run_lock(conn, shared=True):
        return run() if (rc := sync_refused(board, args)) is None else rc


def still_enrolled(conn: sqlite3.Connection, board: str, dry_run: bool) -> Any:
    """The capture enrollment of ``board``, enrolled a moment ago, by the same check as before on the file as it is now
    (the scratch copy of a ``dry_run`` is by design not the board's own); ``LinearOutRefused`` when it went off since."""
    from hermes_cli import kanban_db_capture as cap, kanban_linear_out as lo
    found = cap.enrollment(conn) if dry_run else (lo.linear_settings(conn) or (None, None, None))[2]
    if found is None:
        raise lo.LinearOutRefused("linear_switched_off", reason(board) or f"board {board} is not enrolled for Linear any more")
    return found


def sync_ended(args: Any, rc: int) -> int:
    """The exit code of a ``linear-sync`` that ended with ``rc``: one that the switch overtook, wherever it was, is
    no failure of a board that is on. The line names ``rc``: what the sync said before may be about something else."""
    from hermes_cli.kanban_db import get_current_board
    late = sync_refused(get_current_board(), args, f"the sync under way ended with exit {rc}") if rc else None
    return rc if late is None else late


def confirmed(board: str, witness: dict) -> dict:
    """Keep when ``board`` last had a confirmed checkpoint: a claim that sends ends the checkpoint itself. A sync that had
    nothing to publish got the ``witness`` that was there, so the time is the witness's own and not that of this sync."""
    from hermes_cli import kanban_linear_checkpoint as cp
    if witness["state"] == "clean":
        path = _confirmed_path(board)
        with contextlib.suppress(OSError, cp.CheckpointError):
            if at := (witness.get(cp.AS_OF) or {}).get("at") or cp.published_at(board, witness):
                path.parent.mkdir(parents=True, exist_ok=True)
                _write(path, {"generation": witness["generation"], "at": at})
    return witness


def _confirmed_path(board: str) -> Path:
    return _home() / "state" / "linear-confirmed" / f"{board}.json"


# --- the verbs --------------------------------------------------------------------------------------------------------

def _write(path: Path, obj: dict) -> None:
    from hermes_cli.kanban_linear_token import replace_private
    replace_private(path, obj)


@contextlib.contextmanager
def _changing() -> Iterator[None]:
    """One ``linear-off`` or ``linear-on`` at a time."""
    from hermes_cli.kanban_linear_rebuild import board_sync_lock
    record_path().parent.mkdir(parents=True, exist_ok=True)
    with board_sync_lock(str(record_path())):
        yield


def _kill(by: str) -> None:
    if not killed():
        _write(kill_path(), {"by": by, "at": int(time.time())})


def _say(line: str) -> None:
    print(line, flush=True)   # a board may take a while: the ones before it are known to be done


def _start(verb: str, args: Any) -> tuple[list[str], str]:
    """``(the boards named, refusal)``. Only the operator throws the switch."""
    from hermes_cli import kanban as kc, kanban_board_select as kbsel, kanban_db as kb
    if refusal := kc._web_chat_child_refusal(verb):
        return [], refusal
    if (token := kb._operator_token_state()) != "ok":
        return [], (f"kanban: {verb}: refused: only the operator switches Linear ({kb.OPERATOR_TOKEN_ENV} "
                    f"{token.replace('_', ' ')}); nothing changed")
    kb._assert_live_board_tree_write_allowed(_home())
    try:
        named = [kbsel.resolve_selector(b) for b in [*(args.switch_boards or ()), getattr(args, "board", None)] if b is not None]
    except (ValueError, kbsel.BoardNotFound) as exc:
        return [], f"kanban: {verb}: refused: {exc}; nothing changed"
    if None in named:   # a blank name is not "every board"
        return [], f"kanban: {verb}: refused: --board needs a board; nothing changed"
    return list(dict.fromkeys(b for b in named if b)), ""


def _written() -> dict[str, Any]:
    """``{board: its kanban.linear entry}`` of every board the owner's config writes ``linear``, switched off or not."""
    from hermes_cli import kanban_backend_setting as kbs
    section = kbs.owner_section_as_written()
    backend = section.get("backend")
    boards = backend.get("boards") if isinstance(backend, dict) else None
    return {b: kbs.linear_board_entry(section, b) for b, v in sorted(boards.items(), key=lambda kv: str(kv[0]))
            if isinstance(b, str) and v == LINEAR} if isinstance(boards, dict) else {}


def verb_off(args: Any) -> int:
    """Exit 0: every board is off and on SQLite only; 2: refused, nothing changed; 3: off, but some board's Linear tables
    are still in place."""
    from hermes_cli import kanban as kc
    named, refusal = _start("linear-off", args)
    if refusal:
        return kc._err(refusal, 2)
    by = (os.environ.get("USER") or "operator").strip()
    if not named:
        _kill(by)   # before anything that can wait or fail
        _say(f"kill file: {kill_path()}: from now on nothing is sent to Linear or read from it")
    with _changing():
        if (rec := _record()) is None:
            return kc._err(f"kanban: linear-off: {reason('')}; repair or remove it, then run this again", 2)
        written = _written()
        if strangers := [b for b in named if b not in written and b not in rec["boards"]]:
            return kc._err(f"kanban: linear-off: refused: not a Linear board: {', '.join(strangers)}; nothing changed", 2)
        if not named:
            _kill(by)   # a linear-on that was still at work may have taken it away
        targets = named or sorted({*written, *rec["boards"]})
        new = {b: {"entry": written[b], "off_at": int(time.time()), "by": by} for b in targets if b not in rec["boards"]}
        if new:   # all of them at once, before the first one is waited for
            _write(record_path(), {**rec, "boards": {**rec["boards"], **new}})
        done = [_unenrol(board) for board in targets]
    return 0 if all(done) else 3


def _unenrol(board: str) -> bool:
    """Take the Linear tables of ``board``, which is off, out of use; False when that did not work."""
    from hermes_cli import kanban_db_capture as cap, kanban_db_connect as kbc, kanban_linear_out as lo
    from hermes_cli import kanban_linear_rebuild as klr
    path, start = lo._board_file(board), time.monotonic()
    if not path or not os.path.exists(path):
        _say(f"{board}: off; it has no board file")
        return True
    try:
        with contextlib.closing(kbc.connect(Path(path))) as conn, klr.run_lock(conn):
            if cap.enrollment(conn) is None:
                _say(f"{board}: off; on SQLite only already")
                return True
            told = _counts(conn)
            klr.unenrol(conn, let_go=True)
    except (RuntimeError, ValueError, sqlite3.Error, OSError) as exc:
        _say(f"{board}: off, nothing is sent and its cards are claimable, but its Linear tables are still in place: "
             f"{type(exc).__name__}: {exc}; run linear-off again")
        return False
    rec = _record() or _EMPTY
    _write(record_path(), {**rec, "boards": {**rec["boards"], board: {**rec["boards"].get(board, {}), "let_go": told}}})
    _say(f"{board}: off; let go {_told(told)}; {time.monotonic() - start:.1f} s")
    return True


def verb_on(args: Any) -> int:
    """Exit 0: the boards asked for are on; 2: refused, or a board stays off (said which and why)."""
    from hermes_cli import kanban as kc
    named, refusal = _start("linear-on", args)
    if refusal:
        return kc._err(refusal, 2)
    with _changing():
        if (rec := _record()) is None:
            return kc._err(f"kanban: linear-on: {reason('')}; repair or remove it, then run this again", 2)
        written, was = _written(), rec["boards"]
        if strangers := [b for b in named if b not in written and b not in was]:
            return kc._err(f"kanban: linear-on: refused: not a Linear board: {', '.join(strangers)}; nothing changed", 2)
        targets = named or sorted({*written, *was})
        stay = {b: why for b in targets if b in was
                and (why := _changed_since(was[b].get("entry"), written.get(b)) or _enrol_refusal(b))}
        back = [b for b in targets if b in was and b not in stay]
        left = {b: e for b, e in was.items() if b not in back}
        if named and killed():   # the kill file held the others too: they stay off without it
            by = (os.environ.get("USER") or "operator").strip()
            left = {**{b: {"entry": e, "off_at": int(time.time()), "by": by} for b, e in written.items()
                       if b not in targets and b not in was}, **left}
        if left != was:
            _write(record_path(), {"boards": left, "continue": sorted({*rec["continue"], *back})})
        for board in targets:
            _say(f"{board}: stays off: {stay[board]}" if board in stay else
                 f"{board}: on; the next linear-sync goes on with the issues it has" if board in back else
                 f"{board}: on already" if not killed() else f"{board}: on")
        if killed():   # last: until here every board was off
            kill_path().unlink(missing_ok=True)
            _say("kill file: removed" + (f"; still off: {', '.join(sorted(left))}" if left else ""))
    return 2 if stay else 0


def _changed_since(entry: Any, now: Any) -> str:
    """Why the board may not simply go on: its config entry is gone, or names another place in Linear, where every card
    would get a second issue. Any other key may have changed; the config is what counts then."""
    from hermes_cli.kanban_backend_setting import LINEAR_KEYS
    if not isinstance(now, dict):
        return (f"config.yaml has no kanban.backend.boards / kanban.linear.boards entry for it any more; the one it had is in "
                f"{record_path()}")
    moved = [k for k in LINEAR_KEYS if isinstance(entry, dict) and entry.get(k) != now.get(k)]
    return f"its {', '.join(moved)} in config.yaml changed since; the entry it had is in {record_path()}" if moved else ""


def _enrol_refusal(board: str) -> str:
    """Why the next ``linear-sync`` would refuse to enrol the board again, by the check that enrolment makes itself: a card
    or comment that has its Linear id may have been deleted while the board was off."""
    from hermes_cli import kanban_comment_archive as ca, kanban_db_capture as cap, kanban_db_connect as kbc
    from hermes_cli import kanban_linear_out as lo
    path = lo._board_file(board)
    if not path or not os.path.exists(path):
        return ""
    try:
        with contextlib.closing(kbc.connect(Path(path), readonly=True)) as conn:
            again = cap.enrollment(conn) is None and lo._unenrolled_boards(conn)
            return ca.enrol_refusal(conn, board) if again else ""
    except (RuntimeError, ValueError, sqlite3.Error, OSError) as exc:
        return f"its board file cannot be read: {type(exc).__name__}: {exc}"


# --- linear-status ----------------------------------------------------------------------------------------------------

def _counts(conn: sqlite3.Connection) -> Optional[dict]:
    """How many cards wait for Linear and how many are held; None when the tables do not say."""
    from hermes_cli import kanban_linear_out as lo, kanban_linear_rebuild as klr
    try:
        cards = {card for touched in klr.unconfirmed(conn).values() for card in touched}
        cards |= {r[0] for r in conn.execute("SELECT key FROM kanban_linear_out_conflict WHERE kind = 'card'")}
        held = {card for card in cards if lo.conflict_hold(conn, card)}
    except (RuntimeError, ValueError, sqlite3.Error):
        return None
    return {"pending": len(cards - held), "held": len(held)}


def _told(counts: Optional[dict]) -> str:
    return f"pending={counts['pending']} held={counts['held']}" if counts else "pending=? held=?"


def _row(board: str, was: dict) -> dict:
    from hermes_cli import kanban_db_capture as cap, kanban_db_connect as kbc, kanban_linear_out as lo
    row: dict = {"board": board, "on": not off(board), "enrolled": None, "pending": None, "held": None, "confirmed": None,
                 "off_at": was.get("off_at"), "by": was.get("by"), "let_go": was.get("let_go")}
    with contextlib.suppress(OSError, ValueError):
        row["confirmed"] = json.loads(_confirmed_path(board).read_text(encoding="utf-8-sig"))
    path = lo._board_file(board)
    if path and os.path.exists(path):
        with contextlib.suppress(OSError, RuntimeError, sqlite3.Error), \
                contextlib.closing(kbc.connect(Path(path), readonly=True)) as conn:
            row["enrolled"] = cap.enrollment(conn) is not None
            row.update((_counts(conn) or {}) if row["enrolled"] else {})
    return row


def _line(row: dict) -> str:
    from hermes_cli.kanban_linear_say import utc
    words = [f"{row['board']}: {'on' if row['on'] else 'off'}"]
    if row["off_at"]:
        words[0] += f" since {utc(row['off_at'])} by {row['by']}"
    if row["enrolled"]:
        words.append(_told(row if row["pending"] is not None else None)
                     + ("" if row["on"] else ", none of it stops a claim; its Linear tables are still in place"))
    elif row["enrolled"] is None:
        words.append("no readable board file")
    else:
        words.append("not enrolled yet, the next linear-sync does that" if row["on"] else "on SQLite only")
    if row["let_go"]:
        words.append(f"let go {_told(row['let_go'])}")
    last = row["confirmed"]
    words.append(f"last confirmed checkpoint {utc(last['at'])} generation={last['generation']}" if last
                 else "no confirmed checkpoint known")
    return "; ".join(words)


def verb_status(args: Any) -> int:
    """Read only, no request."""
    from hermes_cli import kanban as kc
    rec = _record()
    try:
        written = _written()
    except Exception as exc:  # health: allow BLE001 -- whatever a config backend raises; its text may quote the file
        return kc._err(f"kanban: linear-status: the board owner's config cannot be read ({type(exc).__name__})", 2)
    was = (rec or _EMPTY)["boards"]
    rows = [_row(board, was.get(board, {})) for board in sorted({*written, *was})]
    if getattr(args, "json", False):
        _say(json.dumps({"kill_file": str(kill_path()) if killed() else None, "record_readable": rec is not None,
                         "boards": rows}, indent=2))
        return 0
    if killed() or rec is None:
        _say(reason(""))
    for row in rows:
        _say(_line(row))
    if not rows:
        _say("no board is written linear in the board owner's config")
    return 0
