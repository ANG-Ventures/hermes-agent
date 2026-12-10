"""Pending facts: a fact-only boomerang wake rides the home session's next turn (t_ea7c2b64).

Design note t_571f4d02 sections 1, 2, 4 and 5. Rows ``review_deadman`` (tier 1) and ``review_park_return`` in mode
``fact`` (``kanban.boomerang_wake_rows.<row>``) start no child and get no turn of their own: the chat line is posted at
once and the fact is written here, ONE row per card. The home session sees it as ONE ``[pending facts]`` note at the
END of its next own user row (the ``sidecar_notes`` channel: API copy only, ``content`` stays the person's text), or in
ONE digest turn when a row is still pending ``kanban.pending_facts.bound_minutes`` after it was written.

State: ``<HERMES_HOME>/state/pending-facts.json`` (write-temp + ``os.replace`` under ``_FILE_LOCK``; one gateway
process owns a home, as for ``kanban_boomerang_wake.json``). A row is removed only when (a) a persisted user row of a
turn carries its note in ``api_content``, or (b) the digest turn's own user row is persisted. A failed, cancelled or
unadmitted turn releases it. Claims live in this process's memory only (``_CLAIMS``): a restart voids them, so a
restart delivers a row again: at worst a fact is seen twice, never zero times.

The turn-start path (``stage_for_turn``) takes no file lock, writes nothing and fsyncs nothing: it reads the file
(``os.replace`` makes every read whole), checks freshness on a helper thread with a deadline, and claims in memory. A
card that moved is remembered in memory (``_DROPPED``) and removed from the file by the next tick.

A file that exists but cannot be read or parsed is never written over (F105 HIGH 1): ``add`` and the tick move it
aside once (``pending-facts.json.bad-<ts>``, one warning line naming it) and ``add`` raises, so the caller wakes the
old way; staging, settle and release treat it as no rows.

Rollback: a gateway without this module never reads the file, and the terminal ``fact`` claims withhold both wake
paths, so after a code rollback a fact still pending reaches the session only as its chat line. The undo is the row
switch (``kanban.boomerang_wake_rows.<row>``: ``fork`` or ``turn``) with this code still loaded, not a code rollback.

Not touched: the person queue, the head slot, the coalescer, the photo merge, claim-state transitions (gateway/run.py,
run_busy.py and queue_mgmt.py carry no line of this).
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time as _time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

FILENAME = "pending-facts.json"
NOTE_HEAD = "[pending facts]"
DIGEST_HEAD = "[pending facts digest]"
#: Default of ``kanban.pending_facts.bound_minutes`` (the reason is beside the key in config_defaults).
BOUND_MINUTES = 30
#: A limit of ours: a configured bound below this is the default. 5 is the smallest bound measured on card t_4204167a
#: (41% of facts ride a turn the session takes anyway); below it the digest wait and the digest claim TTL
#: (DIGEST_CLAIM_TTL_BOUNDS x bound) collapse toward one digest per tick (F105 LOW).
BOUND_FLOOR_MINUTES = 5
#: A DIGEST claim made in THIS boot whose turn never settled (a digest dropped by /new or /stop) is void after this
#: many bounds, so the row is sent again rather than held until a restart. A TURN claim never expires while the turn
#: that made it is alive (F105 MEDIUM: a turn longer than the TTL is not digested a second time).
DIGEST_CLAIM_TTL_BOUNDS = 2
#: A row whose home cannot be resolved this many ticks pages #alerts once (notice_stuck_handbacks' rule).
NOTICE_AFTER_ATTEMPTS = 12
#: A limit of ours (F105 HIGH 2): the freshness reads of ONE staging call get this long, then every row not yet
#: checked is delivered unchecked. A person's turn waits for staging, and sqlite's default busy wait is 5 s per open
#: (connect_readonly passes none), so one locked board would otherwise cost the turn 5 s per row. A fact delivered
#: unchecked is at worst a line about a card that has since moved; the session reads the board anyway.
FRESH_READ_TIMEOUT_S = 2.0
#: A limit of ours: the whole of staging (read, freshness, claim). Past it the turn starts with no note and the rows
#: stay pending for the next turn or the digest. FRESH_READ_TIMEOUT_S plus one second for the two file reads.
STAGE_BOUND_S = 3.0

#: This process's boot. A claim made by another boot is void (the process that made it is gone).
BOOT_ID = uuid.uuid4().hex

#: Read-modify-write of the file (add, settle, the tick). May fsync. Never taken on the turn-start path.
_FILE_LOCK = threading.Lock()
#: ``_CLAIMS`` and ``_DROPPED``. Never held across file or board I/O.
_CLAIM_LOCK = threading.Lock()
#: key -> {"boot", "by" ("turn" | "digest"), "token", "at", "rev", "alive" (callable or None)}
_CLAIMS: dict = {}
#: key -> rev of a row found moved at render on the turn path; the tick removes it from the file.
_DROPPED: dict = {}


class CorruptState(Exception):
    """The state file exists but cannot be read or parsed: it is never written over."""


def path() -> Path:
    from hermes_constants import get_hermes_home

    return get_hermes_home() / "state" / FILENAME


def bound_minutes() -> float:
    """``kanban.pending_facts.bound_minutes``, read every tick (no restart); a bad value or one under the floor is the
    default."""
    try:
        from hermes_cli.config import load_config_readonly

        pf = ((load_config_readonly() or {}).get("kanban") or {}).get("pending_facts") or {}
        value = float(pf.get("bound_minutes", BOUND_MINUTES))
        return value if value >= BOUND_FLOOR_MINUTES else float(BOUND_MINUTES)
    except Exception:
        return float(BOUND_MINUTES)


# --- file I/O --------------------------------------------------------------------------------------------

def _read() -> dict:
    """The rows; ``{}`` when there is no file. Raises ``CorruptState`` for a file that exists but cannot be read or
    is not this module's shape. Needs no lock: every write is a whole-file ``os.replace``."""
    p = path()
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise CorruptState(f"{p}: unreadable ({exc})") from exc
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise CorruptState(f"{p}: not valid JSON ({exc})") from exc
    rows = raw.get("rows") if isinstance(raw, dict) else None
    if not isinstance(rows, dict):
        raise CorruptState(f"{p}: no rows mapping")
    return {str(k): v for k, v in rows.items() if isinstance(v, dict)}


def _read_or_none() -> Optional[dict]:
    """``_read`` for the paths that only consume rows: a corrupt file is no rows (None), never written over."""
    try:
        return _read()
    except CorruptState as exc:
        logger.debug("kanban pending-facts: %s; treated as no rows", exc)
        return None


def _quarantine(exc: CorruptState) -> None:
    """Move a corrupt file aside ONCE (its bytes kept), with one warning line naming it. Caller holds _FILE_LOCK."""
    p = path()
    aside = p.with_name(f"{FILENAME}.bad-{int(_time.time())}-{uuid.uuid4().hex[:6]}")
    try:
        os.replace(p, aside)
    except FileNotFoundError:
        return
    except OSError as move_exc:
        logger.warning("kanban pending-facts: %s; NOT moved aside (%s); nothing is written over it", exc, move_exc)
        return
    logger.warning("kanban pending-facts: %s; moved aside to %s (its rows are not delivered; read them there)",
                   exc, aside)


def _write(rows: dict) -> None:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".pending-facts-", dir=str(p.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(json.dumps({"rows": rows}, sort_keys=True).encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --- claims (memory only; caller holds _CLAIM_LOCK) ---------------------------------------------------------

def _claimed(key: str, now: float, ttl_s: float) -> bool:
    """A live claim on ``key``: made by this boot, and either its turn is still alive, or (a digest, or a turn with
    no liveness handle) not past its TTL."""
    c = _CLAIMS.get(key)
    if not c or c.get("boot") != BOOT_ID:
        return False
    alive = c.get("alive")
    if alive is not None:
        try:
            return bool(alive())
        except Exception:
            return False
    return now - float(c.get("at") or 0) <= ttl_s


def _claim_view(key: str) -> Optional[dict]:
    c = _CLAIMS.get(key)
    if not c or c.get("boot") != BOOT_ID:
        return None
    return {k: v for k, v in c.items() if k != "alive"}


def _dropped(row: dict) -> bool:
    return row.get("key") in _DROPPED and _DROPPED[row["key"]] == row.get("rev")


def row_key(board: Optional[str], task_id: str) -> str:
    return f"{board or 'default'}|{task_id}"


# --- write side -----------------------------------------------------------------------------

def add(*, board: Optional[str], task_id: str, row: str, event_id: int, kind: str, text: str, home_sid: str,
        route: dict, status: Any = None, session_key: Optional[str] = None, now: Optional[float] = None) -> dict:
    """Write (or refresh) the ONE pending row of a card. A newer page replaces the text and keeps the first
    ``written_at`` (a repeating page never pushes the bound out) and the rows' kinds. Returns the row.
    A corrupt file is moved aside and ``CorruptState`` raised: this fact goes the old way (the caller wakes)."""
    now = _time.time() if now is None else now
    key = row_key(board, task_id)
    with _FILE_LOCK:
        try:
            rows = _read()
        except CorruptState as exc:
            _quarantine(exc)
            raise
        old = rows.get(key) or {}
        rows[key] = {
            "key": key, "board": board, "task_id": task_id, "row": row, "event_id": int(event_id),
            "kind": kind, "text": str(text or "").strip(), "home_sid": home_sid or "", "route": dict(route or {}),
            "status": status, "session_key": session_key or old.get("session_key"),
            "rows": sorted(set(old.get("rows") or []) | {row}),
            "written_at": float(old.get("written_at") or now), "updated_at": now,
            # a claim on the replaced text stays, but its rev no longer matches: committing it keeps this row
            "rev": int(old.get("rev") or 0) + 1, "attempts": int(old.get("attempts") or 0),
            "line_posted": bool(old.get("line_posted")),
        }
        _write(rows)
        return dict(rows[key])


def mark_posted(board: Optional[str], task_id: str, posted: bool) -> None:
    """Record whether the fact's chat line really posted: an operator home with no live session drops the row only
    when it did (F105 MEDIUM)."""
    key = row_key(board, task_id)
    with _FILE_LOCK:
        rows = _read_or_none()
        if not rows or key not in rows or bool(rows[key].get("line_posted")) == bool(posted):
            return
        rows[key]["line_posted"] = bool(posted)
        _write(rows)


def pending(session_key: Optional[str] = None) -> list:
    """Every pending row (or one session's), oldest first, each with its live ``claim`` (or None). Read-only."""
    rows = [dict(r) for r in (_read_or_none() or {}).values()]
    with _CLAIM_LOCK:
        rows = [r for r in rows if not _dropped(r)]   # found moved at render: the tick removes it from the file
        for r in rows:
            r["claim"] = _claim_view(r.get("key", ""))
    if session_key is not None:
        rows = [r for r in rows if r.get("session_key") == session_key]
    return sorted(rows, key=lambda r: float(r.get("written_at") or 0))


# --- freshness at render -----------------------------------------------------------------------

def _default_fresh(row: dict) -> Optional[str]:
    """Why ``row`` must not be delivered (the card moved), else None. Board reads only (no REST on the turn path):
    the status the fact was written at, then ``stale_surface_reason`` with the row as the claim."""
    from gateway import kanban_boomerang_wake as _bw
    from hermes_cli import kanban_db as kb

    conn = _bw._readonly(kb, row.get("board"))  # noqa: SLF001
    try:
        task = kb.get_task(conn, row["task_id"])
    finally:
        conn.close()
    if task is None:
        return "card gone"
    status = getattr(task, "status", None)
    if row.get("status") and status != row.get("status"):
        return f"card moved: {row.get('status')} -> {status}"
    return _bw.stale_surface_reason({"board": row.get("board"), "task_id": row["task_id"],
                                     "event_id": row.get("event_id"), "row": row.get("row"),
                                     "kind": row.get("kind"), "assignee": getattr(task, "assignee", None)})


#: Seam (tests): ``(row) -> reason | None``; a reason drops the row with one log line.
fresh_fn = _default_fresh


def _age(row: dict, now: float) -> str:
    return f"{max(0, int((now - float(row.get('written_at') or now)) // 60))}m"


def _render_lines(rows: list, now: float) -> list:
    return [f"- {r['task_id']} {r.get('row')} ({_age(r, now)} ago): {r.get('text') or ''}" for r in rows]


def _fresh_reasons(picked: list, timeout_s: float) -> dict:
    """``{key: reason or None}`` for the rows checked within ``timeout_s`` (a helper thread; a board that blocks
    leaves it running and returns what is done). A row missing from the result was not checked: deliver it."""
    out: dict = {}
    done = threading.Event()

    def work() -> None:
        try:
            for r in picked:
                try:
                    out[r["key"]] = fresh_fn(r)
                except Exception as exc:   # unreadable board: deliver (a fact is never lost to a read error)
                    logger.debug("kanban pending-facts: freshness of %s unread (%s); delivering", r.get("task_id"),
                                 exc)
                    out[r["key"]] = None
        finally:
            done.set()

    threading.Thread(target=work, name="pending-facts-fresh", daemon=True).start()
    if not done.wait(max(0.0, timeout_s)):
        unchecked = [r.get("task_id") for r in picked if r["key"] not in out]
        logger.warning("kanban pending-facts: freshness read over %.1fs; delivering %d row(s) unchecked: %s",
                       timeout_s, len(unchecked), " ".join(str(t) for t in unchecked))
    return dict(out)


def _pick_fresh(session_key: str, now: float, ttl: float, deadline: float) -> Optional[list]:
    """The session's unclaimed, not-dropped rows that are still owed, oldest first: read the file (no lock), check
    freshness off-lock with a deadline, remember a moved card in ``_DROPPED`` with one log line. None = no file rows."""
    rows = _read_or_none()
    if not rows:
        return None
    with _CLAIM_LOCK:
        picked = [r for r in rows.values() if r.get("session_key") == session_key
                  and not _claimed(r.get("key", ""), now, ttl) and not _dropped(r)]
    if not picked:
        return []
    picked.sort(key=lambda r: float(r.get("written_at") or 0))
    reasons = _fresh_reasons(picked, min(FRESH_READ_TIMEOUT_S, deadline - _time.monotonic()))
    kept = []
    for r in picked:
        why = reasons.get(r["key"])
        if why:
            with _CLAIM_LOCK:
                first = _DROPPED.get(r["key"]) != r.get("rev")
                _DROPPED[r["key"]] = r.get("rev")
            if first:
                logger.info("kanban pending-facts: %s %s dropped at render: %s", r.get("task_id"), r.get("row"), why)
            continue
        kept.append(r)
    return kept


def _claim(kept: list, *, by: str, now: float, ttl: float, alive: Optional[Callable[[], bool]]) -> tuple:
    """Claim in memory the rows of ``kept`` still in the file and still unclaimed (re-read: a row settled, dropped or
    claimed meanwhile is skipped; a refreshed one is claimed at its new rev). Returns (token, claimed rows)."""
    current = _read_or_none() or {}
    token = uuid.uuid4().hex[:12]
    got = []
    with _CLAIM_LOCK:
        for r in kept:
            cur = current.get(r["key"])
            if cur is None or _claimed(r["key"], now, ttl) or _dropped(cur):
                continue
            _CLAIMS[r["key"]] = {"boot": BOOT_ID, "by": by, "token": token, "at": now, "rev": cur.get("rev"),
                                 "alive": alive}
            got.append(cur)
    return token, got


# --- the turn path (sidecar note) ------------------------------------------------------------

def stage_for_turn(session_key: str, *, multimodal: bool = False, now: Optional[float] = None,
                   alive: Optional[Callable[[], bool]] = None) -> Optional[dict]:
    """Claim this session's unclaimed rows for the turn being prepared; returns ``{"note", "claims"}`` or None.
    ``alive`` (the turn's liveness) keeps the claim from expiring while the turn runs.

    A multimodal (photo) turn takes none: its note would become a durable text PART of the person's stored message,
    so those rows wait for the next text turn or the digest. No file lock, no write: bounded by STAGE_BOUND_S, past
    which the turn starts with no note and the rows stay pending."""
    if not session_key or multimodal or not path().exists():
        return None
    deadline = _time.monotonic() + STAGE_BOUND_S
    now = _time.time() if now is None else now
    ttl = DIGEST_CLAIM_TTL_BOUNDS * bound_minutes() * 60
    kept = _pick_fresh(session_key, now, ttl, deadline)
    if not kept:
        return None
    if _time.monotonic() > deadline:
        logger.warning("kanban pending-facts: staging for %s over %.1fs; the turn starts with no note (%d row(s) "
                       "stay pending)", session_key, STAGE_BOUND_S, len(kept))
        return None
    token, got = _claim(kept, by="turn", now=now, ttl=ttl, alive=alive)
    if not got:
        return None
    note = f"{NOTE_HEAD} {len(got)}:\n" + "\n".join(_render_lines(got, now))
    return {"note": note, "token": token, "claims": {r["key"]: r.get("rev") for r in got}}


def _row_carries(row: dict, needle: str) -> bool:
    api = row.get("api_content")
    if isinstance(api, str):
        return needle in api
    return False


def _content_text(row: dict) -> str:
    content = row.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text", "")) for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


def settle_turn(session_key: Optional[str], staged: Optional[dict], persisted_user_rows: Any, *,
                failed: bool = False) -> int:
    """After a turn's transcript is persisted: remove the rows a persisted user row carries (the sidecar note in
    ``api_content``; or a digest token in the digest turn's own ``content``). A failed turn removes nothing; the
    sidecar claim of a turn that did not carry its note is released. Returns the number of rows removed."""
    rows_in = [r for r in (persisted_user_rows or ()) if isinstance(r, dict)]
    removed = 0
    with _FILE_LOCK:
        rows = _read_or_none() if path().exists() else None
        pop: list = []
        with _CLAIM_LOCK:
            if staged:
                carried = not failed and any(_row_carries(r, staged["note"]) for r in rows_in)
                for key, rev in (staged.get("claims") or {}).items():
                    c = _CLAIMS.get(key) or {}
                    if c.get("token") != staged.get("token"):
                        continue
                    row = (rows or {}).get(key)
                    if carried and row is not None and row.get("rev") == rev:
                        pop.append(key)
                    else:
                        _CLAIMS.pop(key, None)   # owed again: the next turn or the digest
            if not failed and rows:
                texts = [_content_text(r) for r in rows_in]
                for key, c in list(_CLAIMS.items()):
                    if c.get("by") != "digest" or c.get("boot") != BOOT_ID or key not in rows:
                        continue
                    if any(f"{DIGEST_HEAD} {c.get('token')}" in t for t in texts) and rows[key].get("rev") == c.get(
                            "rev"):
                        pop.append(key)
        if pop and rows is not None:
            for key in pop:
                rows.pop(key, None)
            _write(rows)   # the file first, then the claims: a lock-free reader never sees the row unclaimed
            removed = len(pop)
        with _CLAIM_LOCK:
            for key in pop:
                _CLAIMS.pop(key, None)
    if removed:
        logger.info("kanban pending-facts: %d row(s) of %s delivered in a persisted user row", removed, session_key)
    return removed


def release(staged: Optional[dict]) -> None:
    """Drop a sidecar claim this turn still holds (an early return or exception before ``settle_turn``). Memory only."""
    if not staged:
        return
    with _CLAIM_LOCK:
        for key in staged.get("claims") or {}:
            if (_CLAIMS.get(key) or {}).get("token") == staged.get("token"):
                _CLAIMS.pop(key, None)


# --- the tick: resolve homes, deliver one digest per session past the bound -------------------------

def _resolve(runner: Any, row: dict) -> tuple:
    """(session entry or None, permanent) for a row's home: ``resolve_home`` as ``resurface`` uses it."""
    from gateway import kanban_boomerang_wake as _bw
    from gateway import kanban_owner_wake as _ow

    home = _bw.resolve_home(getattr(runner, "session_store", None), row.get("home_sid") or "", row.get("route"))
    if home is None or not _ow.is_chat_origin(home):
        return None, _bw._operator_home(row.get("home_sid"))  # noqa: SLF001
    return home, False


def _assign_homes(runner: Any, now: float) -> dict:
    """Blocking (worker thread). Remove the rows staging found moved; give each row its home session key. An
    operator home with no live session settles (dropped) only when its chat line posted; otherwise, and for a chat
    home, the row retries each tick and pages #alerts once after NOTICE_AFTER_ATTEMPTS. A corrupt file is moved
    aside. Returns ``{session_key: home entry}`` for every session with rows."""
    homes: dict = {}
    notice = []
    with _FILE_LOCK:
        try:
            rows = _read()
        except CorruptState as exc:
            _quarantine(exc)
            return {}
        changed = False
        with _CLAIM_LOCK:
            for key, rev in list(_DROPPED.items()):
                if key in rows and rows[key].get("rev") == rev:
                    rows.pop(key)
                    changed = True
                _DROPPED.pop(key, None)
        for key, row in list(rows.items()):
            try:
                home, permanent = _resolve(runner, row)
            except Exception as exc:
                logger.debug("kanban pending-facts: home of %s unread (%s)", row.get("task_id"), exc)
                home, permanent = None, False
            if home is None:
                if permanent and row.get("line_posted"):
                    logger.info("kanban pending-facts: %s dropped: operator home %s has no live session (the chat "
                                "line was posted)", row.get("task_id"), row.get("home_sid"))
                    rows.pop(key)
                else:
                    row["attempts"] = int(row.get("attempts") or 0) + 1
                    if row["attempts"] >= NOTICE_AFTER_ATTEMPTS and not row.get("noticed_at"):
                        row["noticed_at"] = now
                        notice.append(row)
                changed = True
                continue
            homes[home.session_key] = home
            if row.get("session_key") != home.session_key:
                row["session_key"] = home.session_key
                changed = True
        if changed:
            _write(rows)
    if notice:
        from gateway import kanban_boomerang_wake as _bw

        cards = " ".join(f"{r.get('task_id')}{'' if r.get('line_posted') else ' (chat line NOT posted)'}"
                         for r in notice[:12])
        text = (f"⚠️ pending facts: {len(notice)} fact(s) with no live home session after {NOTICE_AFTER_ATTEMPTS}+ "
                f"ticks (the session has not seen them): {cards}")
        logger.warning("kanban pending-facts: %s", text)
        try:
            _bw.post_alerts(text)
        except Exception as exc:
            logger.warning("kanban pending-facts: stuck notice not posted: %s", exc)
    return homes


def _claim_digest(session_key: str, now: float, bound_s: float) -> Optional[tuple]:
    """Blocking. When a row of this session is past the bound, claim EVERY unclaimed row of it (a second tick or a
    staging turn skips claimed rows) and return ``(token, text, keys)``."""
    ttl = DIGEST_CLAIM_TTL_BOUNDS * bound_s
    rows = _read_or_none() or {}
    with _CLAIM_LOCK:
        due = any(r.get("session_key") == session_key and not _claimed(r.get("key", ""), now, ttl)
                  and not _dropped(r) and now - float(r.get("written_at") or now) >= bound_s for r in rows.values())
    if not due:
        return None
    kept = _pick_fresh(session_key, now, ttl, _time.monotonic() + STAGE_BOUND_S)
    if not kept:
        return None
    token, got = _claim(kept, by="digest", now=now, ttl=ttl, alive=None)
    if not got:
        return None
    text = (f"{DIGEST_HEAD} {token}\n{len(got)} fact(s) waited {int(bound_s // 60)}+ min for a turn of yours; no "
            "child ran and nothing is asked of a child. Read them; act only if one needs you:\n"
            + "\n".join(_render_lines(got, now)))
    return token, text, [r["key"] for r in got]


def _release_digest(token: str) -> None:
    with _CLAIM_LOCK:
        for key, c in list(_CLAIMS.items()):
            if c.get("token") == token:
                _CLAIMS.pop(key, None)


async def tick(runner: Any, now: Optional[float] = None) -> int:
    """Every boomerang tick: resolve homes, then ONE digest turn per session whose oldest row is past the bound.
    The digest carries NO card id (``deliver_turn`` with no cards), so the same-card coalescer never sees it. A
    digest with no admission receipt releases its claim. Returns the number of digests admitted."""
    import asyncio

    if not path().exists():
        return 0
    now = _time.time() if now is None else now
    from gateway import kanban_owner_wake as _ow

    homes = await asyncio.to_thread(_assign_homes, runner, now)
    bound_s = bound_minutes() * 60
    sent = 0
    for session_key, home in homes.items():
        got = await asyncio.to_thread(_claim_digest, session_key, now, bound_s)
        if got is None:
            continue
        token, text, keys = got
        try:
            ok = await _ow.deliver_turn(runner, home, text, [])
        except Exception as exc:
            logger.warning("kanban pending-facts: digest for %s failed: %s", session_key, exc)
            ok = False
        if ok is not True:
            await asyncio.to_thread(_release_digest, token)
            continue
        sent += 1
        logger.info("kanban pending-facts: digest %s admitted to %s (%d fact(s))", token, session_key, len(keys))
    return sent
