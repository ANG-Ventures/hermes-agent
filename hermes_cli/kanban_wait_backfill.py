"""Inspect, repair or remove the wait rows of the selected board: python -m hermes_cli.kanban_wait_backfill.

--undo needs records.waits off first: while it is on or shadow the next tick writes the rows back. Alone it deletes the
open rows a tick or --apply wrote and keeps what live events and operators wrote. --undo --all is the rollback of a
rollout: it empties the table, history included, so that no old row decides anything when the switch leaves off again."""
import argparse
from contextlib import nullcontext

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_waits as waits


def _undo(conn, everything):
    where = '' if everything else " WHERE source='backfill' AND state='open'"
    counts = conn.execute(f'SELECT scope, source, count(*) FROM task_waits{where} GROUP BY 1, 2 ORDER BY 1, 2').fetchall()
    for scope, source, count in counts:
        print(f'{scope} {source}: {count}')
    count = conn.execute(f'DELETE FROM task_waits{where}').rowcount
    print(f"deleted {count} {'rows' if everything else 'backfill rows'}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group()
    for name in ('apply', 'undo', 'check'):
        group.add_argument('--' + name, action='store_true')
    parser.add_argument('--all', action='store_true', help='with --undo: every row, of every source and state')
    args = parser.parse_args(argv)
    if args.all and not args.undo:
        parser.error('--all goes with --undo')
    if args.apply and waits.mode() == 'off':
        parser.error('enable records.waits before --apply')
    if args.undo and waits.mode() != 'off':
        parser.error(f'records.waits is {waits.mode()}: set it to off before --undo')
    read_only = not (args.apply or args.undo)
    with kb.connect_closing(readonly=read_only) as conn, (nullcontext() if read_only else kb.write_txn(conn)):
        if args.undo:
            _undo(conn, args.all)
            return 0
        cards = waits.reconcile(conn, apply=args.apply)
        for card in cards:
            print(card)
        label = 'repaired' if args.apply else 'need repair'
        print(f'{len(cards)} cards {label}')
        return int(args.check and bool(cards))


if __name__ == '__main__':
    raise SystemExit(main())
