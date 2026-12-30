"""Inspect or repair park and review waits on the selected board: python -m hermes_cli.kanban_wait_backfill."""
import argparse
from contextlib import nullcontext

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_waits as waits


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    for name in ('apply', 'undo', 'check'):
        group.add_argument('--' + name, action='store_true')
    args = parser.parse_args(argv)
    if args.apply and waits.mode() == 'off':
        parser.error('enable records.waits before --apply')
    read_only = not (args.apply or args.undo)
    with kb.connect_closing(readonly=read_only) as conn, (nullcontext() if read_only else kb.write_txn(conn)):
        if args.undo:
            count = conn.execute("DELETE FROM task_waits WHERE source='backfill' AND state='open'").rowcount
            print(f'deleted {count} backfill rows')
            return 0
        cards = waits.reconcile(conn, apply=args.apply)
        for card in cards:
            print(card)
        label = 'repaired' if args.apply else 'need repair'
        print(f'{len(cards)} cards {label}')
        return int(args.check and bool(cards))


if __name__ == '__main__':
    raise SystemExit(main())
