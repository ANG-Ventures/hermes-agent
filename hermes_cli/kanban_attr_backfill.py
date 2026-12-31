"""Reconcile open cards only. Dry run by default; --undo removes the D2 body projection only.

--check exits 1 until every open card has the rows its text asks for. It also names a card whose row was taken out with
``hermes kanban attr rm`` while its text still has the line, and --apply writes that row again: take out the line."""
import argparse
import re
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from hermes_cli import kanban_db as kb, kanban_db_attrs as attrs, kanban_host_capabilities as caps
from hermes_cli import kanban_worker_pool as pool, record_switch
from hermes_cli.config_backend import config_exists


def _wrong_home(db):
    """Why this home may not judge the board's rows, or None. Its config and its fleet files decide what they are."""
    home = kb.kanban_home()
    owner = next((p for p in db.resolve().parents if config_exists(p / "config.yaml")), None)
    if owner and home.resolve() != owner:
        return f"{db} belongs to {owner}, not to {home}: run this in the board owner's home"
    if not pool.known_host_ids(home / "fleet"):
        return (f"{home / 'fleet' / pool.ROLES_FILE} names no host, so host and reach rows would be wrong: "
                "run this in the board owner's home")
    return None


def _whole(conn, tid, body):
    """The card's text, or None: retention moved it to the archive and it cannot be read there."""
    if not attrs.archive_stub(body):
        return body or ""
    task = kb.get_task(conn, tid)
    return task.body if task and task.body != body else None


def reconcile(conn, *, apply=False, undo=False):
    """``(open cards, ids that differ, {card: repo words that are no owner/name})``."""
    changed, words, rows = [], {}, attrs.read_attrs
    if not (apply or undo or conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_attrs'").fetchone()):
        print("this board has no task_attrs table yet; --apply adds it")
        rows = lambda *_: ()  # noqa: E731
    cards = conn.execute("SELECT id, CAST(body AS BLOB) FROM tasks WHERE status NOT IN ('done','archived') ORDER BY id").fetchall()
    for tid, body in cards:
        if undo:
            if not any(r.source == "body" for r in attrs.read_attrs(conn, tid)):
                continue
            wanted = []
        else:
            text = _whole(conn, tid, kb._lossy_text(body))
            if text is None:   # a stub declares nothing: its rows may be right, and nothing here can tell
                print(tid, "archived text not readable; rows left as they are")
                changed += [] if apply else [tid]
                continue
            actual, wanted = attrs.project(rows(conn, tid), text)
            if odd := [value for name, value, _ in wanted if name == "repo" and not attrs.is_repo(value)]:
                words[tid] = odd
            if actual == wanted:
                continue
        changed.append(tid)
        if apply or undo:
            attrs.replace_body(conn, tid, wanted)
    return len(cards), changed, words


def _declared(line, words, hosts, aliases):
    """The placement name ``line`` declares, as the legacy parser reads it, or None: a line it ignores is prose."""
    if caps.declared_words(line):
        return "requires"
    if pool.declared_reach(line, words):
        return "reach"
    return "host" if pool.resolve_pin(line, hosts, aliases)[0] else None


def _prose_of(line, name, words):
    """What stays of a declaration line once its declaration goes: a sentence before the pin, words the parser
    ignores, a trailing note."""
    end = line[len(line.rstrip("\r\n")):]
    pin = pool.PIN_LINE_RE.search(line)
    if name == "host" and pin:
        before = line[:len(line[:pin.start(1)].rstrip(" \t")) - len("host:")]
        return before + end if before.strip() else ""
    declared = (caps.REQUIRES_RE if name == "requires" else pool.REACH_LINE_RE).match(line)
    said = declared[1] if declared else ""
    note = caps._REQUIRES_NOTE_RE.search(said)
    note = note if note and said[:note.start()].strip() else None
    left = said[note.start():] + end if note else ""
    if name == "reach":
        ignored = [w for w in re.split(r"[,\s]+", said[:note.start()] if note else said)
                   if w and not pool.declared_reach(f"reach: {w}", words)]
        if ignored:
            left = f"reach: {', '.join(ignored)}" + (left or end)
    return left


def _walk(body, words, hosts, aliases):
    """``(line, placement name it declares, place in a code block: "open", "in" or None)``. The parser takes the
    first pin it knows, quoted or not, so a later host line declares nothing: it is the author's text."""
    fence, pinned = None, False
    for line in re.findall(r"[^\n]*\n|[^\n]+", body):   # the parser's lines: no other separator ends one
        name = _declared(line, words, hosts, aliases)
        if name == "host":
            name, pinned = None if pinned else name, True
        opening = None if fence else re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        yield line, name, "open" if opening else "in" if fence else None
        if opening:
            fence = re.compile(r" {0,3}" + opening[1] + opening[1][0] + r"*\s*")
        elif fence and fence.fullmatch(line):
            fence = None


def _changed(body, wanted):
    said = attrs.from_attrs(attrs.board_attrs(body))
    return {name for name, a, b in zip(attrs.PLACEMENT, _answer(said), _answer(wanted)) if a != b}


def _outside(body, changed):
    """The text around the declarations of ``changed``: a rollback must hand it back byte for byte."""
    cfg, hosts, aliases = attrs.pin_registry()
    words = (*cfg.reach_aliases, *cfg.hosts)
    return "".join(line if block or name not in changed else _prose_of(line, name, words)
                   for line, name, block in _walk(body, words, hosts, aliases)).rstrip("\n")


def _rewrite(body, wanted):
    """``body`` with the declarations that differ from ``wanted`` replaced where they stood; nothing else moves."""
    changed = _changed(body, wanted)
    cfg, hosts, aliases = attrs.pin_registry()
    words = (*cfg.reach_aliases, *cfg.hosts)
    kept, at, opened = [], {}, 0
    for line, name, block in _walk(body, words, hosts, aliases):
        if block == "open":
            opened = len(kept)
        elif block and name:   # the parser reads a quoted example too: leave it, and say the new pin above it
            at.setdefault(name, opened)
        elif name in changed:
            at.setdefault(name, len(kept))
            kept += [text for text in (_prose_of(line, name, words),) if text]
            continue
        kept.append(line)
    top = next((i for i, line in enumerate(kept) if not pool._HEADER_LINE_RE.match(line)), len(kept))
    new = {"host": (wanted.host,) if wanted.host else (),
           "requires": wanted.hard + (("none",) if wanted.none_declared else ()), "reach": wanted.reach}
    for where, _, name in sorted(((at.get(n, top), i, n) for i, n in enumerate(attrs.PLACEMENT)
                                  if n in changed and new[n]), reverse=True):
        if where and not kept[where - 1].endswith("\n"):
            kept[where - 1] += "\n"
        kept.insert(where, f"{name}: {', '.join(new[name])}\n")
    text = "".join(kept)
    if wanted.host != pool.PIN_STUDIO:
        return text
    from hermes_cli import kanban_placement_block, kanban_studio_capability

    reasons = kanban_studio_capability.create_reasons(caps.load_map(kb.kanban_home() / "fleet"))
    # Rollback must never invent a Studio capability to justify a pin.
    return kanban_placement_block.pin_body(text, wanted.host, reason="", studio_reasons=reasons,
                                           pool=cfg, strict=True)


def _answer(req):
    """What placement reads, in PLACEMENT's order. The order words were declared in is not part of it."""
    return req.host, (set(req.hard), set(req.soft), req.none_declared), set(req.reach)


def _only_rows_hold(req, hosts, aliases):
    """An explicit pin no registry knows waits as a row; with no registry the same words in a body are prose."""
    return bool(req.host and not req.host_from_body and not hosts
                and not pool.effective_pin(None, hosts, aliases, requirements=req)[0])


def _differences(conn):
    cards = conn.execute("SELECT id, body FROM tasks WHERE status NOT IN ('done','archived')").fetchall()
    batch = attrs.batch_requirements(conn, (tid for tid, _ in cards))
    _, hosts, aliases = attrs.pin_registry()
    for tid, body in cards:
        wanted = batch[tid]
        if wanted.host:   # by the name the router resolves: a pin given by alias is the same pin
            wanted = replace(wanted, host=pool.effective_pin(None, hosts, aliases, requirements=wanted)[0] or wanted.host)
        # The router reads the stored text, every other reader the whole one: neither may say anything else, and nobody
        # can tell for one that cannot be read.
        texts = {body or "", _whole(conn, tid, body)}
        if (None in texts or any(_answer(attrs.from_attrs(attrs.board_attrs(text))) != _answer(wanted) for text in texts)
                or _only_rows_hold(wanted, hosts, aliases)):
            yield tid, body, wanted


def _keep_unrecorded(ever, body, wanted):
    """``(wanted, kept)``: a body declaration no row ever recorded was not cleared by anybody, so it stays."""
    said = attrs.from_attrs(attrs.board_attrs(body))
    hard = tuple(w for w in said.hard if ("requires", w) not in ever)
    reach = tuple(h for h in said.reach if ("reach", h) not in ever)
    none = said.none_declared and ("requires", "none") not in ever
    host = said.host if said.host and all(name != "host" for name, _ in ever) else None
    kept = [f"pin {host}"] * bool(host) + [f"requires: {w}" for w in hard + ("none",) * none] \
        + [f"reach: {h}" for h in reach]
    return replace(wanted, hard=wanted.hard + hard, reach=wanted.reach + reach, host=host or wanted.host,
                   host_from_body=bool(host) or wanted.host_from_body,
                   none_declared=wanted.none_declared or none), kept


def _restored(tid, ever, body, wanted):
    """The text that says what the card's rows say, or None: it already does, or no text can."""
    wanted, kept = _keep_unrecorded(ever, body, wanted)
    if kept:
        print(tid, f"never recorded, left in the body ({'; '.join(kept)}); keep dispatch paused")
    if _answer(attrs.from_attrs(attrs.board_attrs(body))) == _answer(wanted) and kept:
        return None
    _, hosts, aliases = attrs.pin_registry()
    new = None if _only_rows_hold(wanted, hosts, aliases) else _rewrite(body or "", wanted)
    # Legacy declarations cannot encode arbitrary soft words. Never
    # promote them to hard, or claim rollback succeeded if lossy.
    changed = _changed(body, wanted)
    if (new is None or _answer(attrs.from_attrs(attrs.board_attrs(new))) != _answer(wanted)
            or _outside(new, changed) != _outside(body or "", changed)):
        print(tid, "not representable; keep dispatch paused")
        return None
    return new


def _to_body(paths, apply):
    remaining = 0
    for path in paths:
        with closing(kb.connect(path) if apply else kb.connect_readonly(path)) as conn:
            with kb.write_txn(conn) if apply else conn:
                if not apply:
                    conn.row_factory = sqlite3.Row   # as in main(): get_task reads by name
                    conn.execute("BEGIN")
                changes = list(_differences(conn))
                for tid, body, wanted in changes:
                    print(path, tid)
                    if not apply:
                        continue
                    task = kb.get_task(conn, tid)
                    whole = task.body if task else body
                    if whole == body and attrs.archive_stub(body):
                        print(tid, "archived text not readable; keep dispatch paused")
                        continue
                    ever = {tuple(row) for row in conn.execute(
                        "SELECT DISTINCT name, value FROM task_attrs WHERE task_id=? "
                        "AND name IN ('host','requires','reach')", (tid,))}
                    new = _restored(tid, ever, whole, wanted)
                    if new is not None:
                        conn.execute("UPDATE tasks SET body=? WHERE id=? AND body IS ? "
                                     "AND status NOT IN ('done','archived')", (new, tid, body))
                remaining += len(list(_differences(conn))) if apply else len(changes)
    print(f"different={remaining}")
    return remaining


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path,
                        help="Board file only. Set HERMES_KANBAN_HOME to its owner's root for fleet and records.attrs.")
    group = parser.add_mutually_exclusive_group()
    for action in ("apply", "undo", "check"):
        group.add_argument("--" + action, action="store_true")
    parser.add_argument("--to-body", action="store_true", help="Restore placement lines on all live boards or --db")
    args = parser.parse_args(argv)
    if args.to_body:
        if args.undo or (args.apply and record_switch.mode("attrs") == "off"):
            parser.error("restore bodies before disabling attributes; --undo is a separate operation")
        paths = [args.db] if args.db else [
            kb._board_db_path_ignoring_pin(b["slug"]) for b in kb.list_boards(include_archived=False)
        ]
        if not paths or not all(p.is_file() for p in paths):
            parser.error("expected existing boards")
        return int(bool(_to_body(paths, args.apply)) and (args.apply or args.check))
    args.db = args.db or kb.kanban_db_path()
    writing = args.apply or args.undo
    if writing and not args.db.is_file():
        parser.error("expected an existing board")
    if args.undo and record_switch.mode("attrs") != "off":
        parser.error("set records.attrs to off before --undo")
    if args.apply and record_switch.mode("attrs") == "off":
        parser.error("set records.attrs to shadow or 'on' before --apply")
    if (writing or args.check) and args.db.is_file() and (why := _wrong_home(args.db)):
        parser.error(why)
    with closing(kb.connect(args.db) if writing else kb.connect_readonly(args.db)) as conn:
        if writing:
            with kb.write_txn(conn):
                total, ids, _ = reconcile(conn, apply=args.apply, undo=args.undo)
        else:
            conn.row_factory = sqlite3.Row   # get_task reads by name; a read-only board connection has no factory
            conn.execute("BEGIN")
            total, ids, words = reconcile(conn)
    for tid in ids:
        print(tid)
    if not writing:
        print(f"repo words that are not owner/name: {sum(map(len, words.values()))} on {len(words)} cards")
    print(f"open={total} {'changed' if writing else 'different'}={len(ids)}")
    return int(args.check and bool(ids))


if __name__ == "__main__":
    raise SystemExit(main())
