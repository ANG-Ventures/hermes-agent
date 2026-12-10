"""Pending facts: a fact-only boomerang wake rides the home session's next turn (t_ea7c2b64).

Design note t_571f4d02 sections 1, 2, 4 and 5. Rows ``review_deadman`` (tier 1) and ``review_park_return`` in mode
``fact`` (``kanban.boomerang_wake_rows.<row>``) start no child and get no turn of their own: the chat line is posted at
once and the fact is written here, ONE row per card. The home session sees it as ONE ``[pending facts]`` note at the
END of its next own user row (the ``sidecar_notes`` channel: API copy only, ``content`` stays the person's text), or in
ONE digest turn when a row is still pending ``kanban.pending_facts.bound_minutes`` after it was written.

State: ``<HERMES_HOME>/state/pending-facts.json`` (write-temp + ``os.replace`` under a process lock; one gateway
process owns a home, as for ``kanban_boomerang_wake.json``). A row is removed only when (a) a persisted user row of a
turn carries its note in ``api_content``, or (b) the digest turn's own user row is persisted. A failed, cancelled or
unadmitted turn releases it. A claim names the boot that made it; another boot's claim is void, so a restart delivers
a row again: at worst a fact is seen twice, never zero times.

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
from typing import Any, Optional

logger = logging.getLogger(__name__)

FILENAME = "pending-facts.json"
NOTE_HEAD = "[pending facts]"
DIGEST_HEAD = "[pending facts digest]"
#: Default of ``kanban.pending_facts.bound_minutes`` (the reason is beside the key in config_defaults).
BOUND_MINUTES = 30
#: A claim made in THIS boot whose turn never settled (a digest dropped by /new or /stop, a turn cancelled before its
#: release ran) is void after this many bounds, so the row is sent again rather than held until a restart.
DIGEST_CLAIM_TTL_BOUNDS = 2
#: A row whose home cannot be resolved this many ticks pages #alerts once (notice_stuck_handbacks' rule).
NOTICE_AFTER_ATTEMPTS = 12

#: This process's boot. A claim made by another boot is void (the process that made it is gone).
BOOT_ID = uuid.uuid4().hex

_LOCK = threading.Lock()


def path() -> Path:
    from hermes_constants import get_hermes_home

    return get_hermes_home() / "state" / FILENAME


def bound_minutes() -> float:
    """``kanban.pending_facts.bound_minutes``, read every tick (no restart); a bad value is the default."""
    try:
        from hermes_cli.config import load_config_readonly

        pf = ((load_config_readonly() or {}).get("kanban") or {}).get("pending_facts") or {}
        value = float(pf.get("bound_minutes", BOUND_MINUTES))
        return value if value > 0 else float(BOUND_MINUTES)
    except Exception:
        return float(BOUND_MINUTES)


# --- file I/O (caller holds _LOCK) --------------------------------------------------------

def _read() -> dict:
    try:
        raw = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    rows = raw.get("rows") if isinstance(raw, dict) else None
    return {str(k): v for k, v in rows.items() if isinstance(v, dict)} if isinstance(rows, dict) else {}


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


def _claimed(row: dict, now: float, ttl_s: float) -> bool:
    """A live claim: made by this boot and not past its TTL (a turn or digest that never settled, e.g. one
    dropped by /new or cancelled before its release ran, gives its rows back)."""
    c = row.get("claim")
    if not isinstance(c, dict) or c.get("boot") != BOOT_ID:
        return False
    return now - float(c.get("at") or 0) <= ttl_s


def row_key(board: Optional[str], task_id: str) -> str:
    return f"{board or 'default'}|{task_id}"


# --- write side -----------------------------------------------------------------------------

def add(*, board: Optional[str], task_id: str, row: str, event_id: int, kind: str, text: str, home_sid: str,
        route: dict, status: Any = None, session_key: Optional[str] = None, now: Optional[float] = None) -> dict:
    """Write (or refresh) the ONE pending row of a card. A newer page replaces the text and keeps the first
    ``written_at`` (a repeating page never pushes the bound out) and the rows' kinds. Returns the row."""
    now = _time.time() if now is None else now
    key = row_key(board, task_id)
    with _LOCK:
        rows = _read()
        old = rows.get(key) or {}
        rows[key] = {
            "key": key, "board": board, "task_id": task_id, "row": row, "event_id": int(event_id),
            "kind": kind, "text": str(text or "").strip(), "home_sid": home_sid or "", "route": dict(route or {}),
            "status": status, "session_key": session_key or old.get("session_key"),
            "rows": sorted(set(old.get("rows") or []) | {row}),
            "written_at": float(old.get("written_at") or now), "updated_at": now,
            "rev": int(old.get("rev") or 0) + 1, "attempts": int(old.get("attempts") or 0),
            # a claim on the replaced text stays, but its rev no longer matches: committing it keeps this row
            "claim": old.get("claim"),
        }
        _write(rows)
        return dict(rows[key])


def pending(session_key: Optional[str] = None) -> list:
    """Every pending row (or one session's), oldest first. Read-only."""
    with _LOCK:
        rows = list(_read().values())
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


def _drop_moved(rows: dict, picked: list) -> list:
    """Re-read each picked row; drop a moved card from ``rows`` with ONE log line. Returns the rows still owed."""
    kept = []
    for r in picked:
        try:
            why = fresh_fn(r)
        except Exception as exc:   # unreadable board: deliver (a fact is never lost to a read error)
            logger.debug("kanban pending-facts: freshness of %s unread (%s); delivering", r.get("task_id"), exc)
            why = None
        if why:
            logger.info("kanban pending-facts: %s %s dropped at render: %s", r.get("task_id"), r.get("row"), why)
            rows.pop(r["key"], None)
            continue
        kept.append(r)
    return kept


# --- the turn path (sidecar note) ------------------------------------------------------------

def stage_for_turn(session_key: str, *, multimodal: bool = False, now: Optional[float] = None) -> Optional[dict]:
    """Claim this session's unclaimed rows for the turn being prepared; returns ``{"note", "claims"}`` or None.

    A multimodal (photo) turn takes none: its note would become a durable text PART of the person's stored message,
    so those rows wait for the next text turn or the digest."""
    if not session_key or multimodal or not path().exists():
        return None
    now = _time.time() if now is None else now
    ttl = DIGEST_CLAIM_TTL_BOUNDS * bound_minutes() * 60
    with _LOCK:
        rows = _read()
        picked = [r for r in rows.values() if r.get("session_key") == session_key and not _claimed(r, now, ttl)]
        if not picked:
            return None
        kept = _drop_moved(rows, sorted(picked, key=lambda r: float(r.get("written_at") or 0)))
        if not kept:
            _write(rows)
            return None
        note = f"{NOTE_HEAD} {len(kept)}:\n" + "\n".join(_render_lines(kept, now))
        token = uuid.uuid4().hex[:12]
        for r in kept:
            rows[r["key"]]["claim"] = {"boot": BOOT_ID, "by": "turn", "token": token, "at": now, "rev": r.get("rev")}
        _write(rows)
    return {"note": note, "token": token, "claims": {r["key"]: r.get("rev") for r in kept}}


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
    if not path().exists():
        return 0
    rows_in = [r for r in (persisted_user_rows or ()) if isinstance(r, dict)]
    removed = 0
    with _LOCK:
        rows = _read()
        changed = False
        if staged:
            carried = not failed and any(_row_carries(r, staged["note"]) for r in rows_in)
            for key, rev in (staged.get("claims") or {}).items():
                row = rows.get(key)
                c = (row or {}).get("claim") or {}
                if row is None or c.get("token") != staged.get("token"):
                    continue
                if carried and row.get("rev") == rev:
                    rows.pop(key)
                    removed += 1
                else:
                    row["claim"] = None   # owed again: the next turn or the digest
                changed = True
        if not failed:
            texts = [_content_text(r) for r in rows_in]
            for key, row in list(rows.items()):
                c = row.get("claim") or {}
                if c.get("by") != "digest" or c.get("boot") != BOOT_ID:
                    continue
                mark = f"{DIGEST_HEAD} {c.get('token')}"
                if any(mark in t for t in texts) and row.get("rev") == c.get("rev"):
                    rows.pop(key)
                    removed += 1
                    changed = True
        if changed:
            _write(rows)
    if removed:
        logger.info("kanban pending-facts: %d row(s) of %s delivered in a persisted user row", removed, session_key)
    return removed


def release(staged: Optional[dict]) -> None:
    """Drop a sidecar claim this turn still holds (an early return or exception before ``settle_turn``)."""
    if not staged:
        return
    with _LOCK:
        rows = _read()
        changed = False
        for key in staged.get("claims") or {}:
            row = rows.get(key)
            if row and (row.get("claim") or {}).get("token") == staged.get("token"):
                row["claim"] = None
                changed = True
        if changed:
            _write(rows)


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
    """Blocking (worker thread). Give each unassigned row its home session key; an operator home with no live
    session settles (dropped: its chat line was posted), a chat home retries each tick and pages #alerts once after
    NOTICE_AFTER_ATTEMPTS. Returns ``{session_key: home entry}`` for every session with rows."""
    homes: dict = {}
    notice = []
    with _LOCK:
        rows = _read()
        changed = False
        for key, row in list(rows.items()):
            try:
                home, permanent = _resolve(runner, row)
            except Exception as exc:
                logger.debug("kanban pending-facts: home of %s unread (%s)", row.get("task_id"), exc)
                home, permanent = None, False
            if home is None:
                if permanent:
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

        cards = " ".join(str(r.get("task_id")) for r in notice[:12])
        text = (f"⚠️ pending facts: {len(notice)} fact(s) with no live home session after {NOTICE_AFTER_ATTEMPTS}+ "
                f"ticks (the chat line was posted; the session has not seen them): {cards}")
        logger.warning("kanban pending-facts: %s", text)
        try:
            _bw.post_alerts(text)
        except Exception as exc:
            logger.warning("kanban pending-facts: stuck notice not posted: %s", exc)
    return homes


def _claim_digest(session_key: str, now: float, bound_s: float) -> Optional[tuple]:
    """Blocking. When a row of this session is past the bound, claim EVERY unclaimed row of it in one write
    (a second tick or a staging turn skips claimed rows) and return ``(token, text, keys)``."""
    ttl = DIGEST_CLAIM_TTL_BOUNDS * bound_s
    with _LOCK:
        rows = _read()
        mine = [r for r in rows.values() if r.get("session_key") == session_key and not _claimed(r, now, ttl)]
        if not any(now - float(r.get("written_at") or now) >= bound_s for r in mine):
            return None
        kept = _drop_moved(rows, sorted(mine, key=lambda r: float(r.get("written_at") or 0)))
        if not kept:
            _write(rows)
            return None
        token = uuid.uuid4().hex[:12]
        for r in kept:
            rows[r["key"]]["claim"] = {"boot": BOOT_ID, "by": "digest", "token": token, "at": now,
                                       "rev": r.get("rev")}
        _write(rows)
    text = (f"{DIGEST_HEAD} {token}\n{len(kept)} fact(s) waited {int(bound_s // 60)}+ min for a turn of yours; no "
            "child ran and nothing is asked of a child. Read them; act only if one needs you:\n"
            + "\n".join(_render_lines(kept, now)))
    return token, text, [r["key"] for r in kept]


def _release_digest(token: str) -> None:
    with _LOCK:
        rows = _read()
        changed = False
        for row in rows.values():
            if (row.get("claim") or {}).get("token") == token:
                row["claim"] = None
                changed = True
        if changed:
            _write(rows)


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
