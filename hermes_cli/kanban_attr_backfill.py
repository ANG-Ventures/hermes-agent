"""Reconcile open cards only. Dry run by default; --undo removes the D2 body projection only."""
import argparse
import re
from contextlib import closing
from pathlib import Path

from hermes_cli import kanban_db as kb, kanban_db_attrs as attrs, record_switch


def reconcile(conn, *, apply=False, undo=False):
    changed = []
    cards = conn.execute("SELECT id, CAST(body AS BLOB) FROM tasks WHERE status NOT IN ('done','archived') ORDER BY id").fetchall()
    for tid, body in cards:
        if undo:
            if not any(r.source == "body" for r in attrs.read_attrs(conn, tid)):
                continue
            wanted = []
        else:
            actual, wanted = attrs.projection(conn, tid, kb._lossy_text(body))
            if actual == wanted:
                continue
        changed.append(tid)
        if apply or undo:
            attrs.replace_body(conn, tid, wanted)
    return len(cards), changed


def _rewrite(body, wanted):
    from hermes_cli import kanban_host_capabilities as caps, kanban_worker_pool as pool

    # A pin may follow a sentence on the same line. Keep that sentence,
    # including punctuation, and never eat the newline of surrounding prose.
    cfg, hosts, aliases = attrs.pin_registry()
    kept = []
    fence = None
    for line in body.splitlines(keepends=True):
        if fence:
            kept.append(line)
            if fence.fullmatch(line):
                fence = None
            continue
        if opening := re.match(r"^ {0,3}(`{3,}|~{3,})", line):
            marker = opening[1]
            fence = re.compile(r" {0,3}" + marker + marker[0] + r"*\s*")
            kept.append(line)
            continue
        declaration = caps.REQUIRES_RE.match(line) or pool.REACH_LINE_RE.match(line)
        if declaration:
            # Keep trailing explanations even when the requirement was removed.
            note = caps._REQUIRES_NOTE_RE.search(declaration[1])
            if note and declaration[1][:note.start()].strip():
                kept.append(line[declaration.start(1) + note.start():])
            continue
        pin = pool.PIN_LINE_RE.search(line)
        if pin and pool.resolve_pin(line, hosts, aliases)[0]:
            start = len(line[:pin.start(1)].rstrip(" \t")) - len("host:")
            if line[:start].strip():
                kept.append(line[:start] + line[len(line.rstrip("\r\n")):])
            continue
        kept.append(line)
    declarations = attrs.placement_lines(wanted, include_host=False)
    text = (declarations + "\n" if declarations else "") + "".join(kept)
    if not wanted.host:
        return text
    from hermes_cli import kanban_placement_block, kanban_studio_capability

    reasons = None
    if wanted.host == pool.PIN_STUDIO:
        reasons = kanban_studio_capability.create_reasons(caps.load_map(kb.kanban_home() / "fleet"))
    # Rollback must never invent a Studio capability to justify a pin.
    return kanban_placement_block.pin_body(text, wanted.host, reason="", studio_reasons=reasons,
                                           pool=cfg, strict=True)


def _differences(conn):
    cards = conn.execute("SELECT id, body FROM tasks WHERE status NOT IN ('done','archived')").fetchall()
    batch = attrs.batch_requirements(conn, (tid for tid, _ in cards))
    for tid, body in cards:
        if attrs.from_attrs(attrs.board_attrs(body)) != batch[tid]:
            yield tid, body, batch[tid]


def _to_body(paths, apply):
    remaining = 0
    for path in paths:
        with closing(kb.connect(path) if apply else kb.connect_readonly(path)) as conn:
            with kb.write_txn(conn) if apply else conn:
                if not apply:
                    conn.execute("BEGIN")
                changes = list(_differences(conn))
                for tid, body, wanted in changes:
                    print(path, tid)
                    if not apply:
                        continue
                    if not conn.execute(
                        "SELECT 1 FROM task_attrs WHERE task_id=? AND name IN ('host','requires','reach') LIMIT 1",
                        (tid,),
                    ).fetchone():
                        print(tid, "no placement history; keep dispatch paused")
                        continue
                    new = _rewrite(body or "", wanted)
                    # Legacy declarations cannot encode arbitrary soft words. Never
                    # promote them to hard, or claim rollback succeeded if lossy.
                    if new is None or attrs.from_attrs(attrs.board_attrs(new)) != wanted:
                        print(tid, "not representable; keep dispatch paused")
                        continue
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
    with closing(kb.connect(args.db) if writing else kb.connect_readonly(args.db)) as conn:
        if writing:
            with kb.write_txn(conn):
                total, ids = reconcile(conn, apply=args.apply, undo=args.undo)
        else:
            conn.execute("BEGIN")
            total, ids = reconcile(conn)
    for tid in ids:
        print(tid)
    print(f"open={total} {'changed' if writing else 'different'}={len(ids)}")
    return int(args.check and bool(ids))


if __name__ == "__main__":
    raise SystemExit(main())
