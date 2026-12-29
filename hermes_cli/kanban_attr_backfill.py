"""Reconcile open cards only. Dry run by default; --undo removes the D2 body projection only."""
import argparse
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=kb.kanban_db_path(),
                        help="Board file only. Set HERMES_KANBAN_HOME to its owner's root for fleet and records.attrs.")
    group = parser.add_mutually_exclusive_group()
    for action in ("apply", "undo", "check"):
        group.add_argument("--" + action, action="store_true")
    args = parser.parse_args(argv)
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
