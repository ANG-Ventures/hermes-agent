"""Inspect, repair or remove the wait rows of the selected board: python -m hermes_cli.kanban_wait_backfill.

--undo needs records.waits off first: while it is on or shadow the next tick writes the rows back. Alone it deletes the
open rows a tick or --apply wrote and keeps what live events and operators wrote. --undo --all is the rollback of a
rollout: it empties the table, history included, so that no old row decides anything when the switch leaves off again.

--undo-owners comes before the switch leaves on: with it on a card keeps its worker while CI runs, and without it such a
card would get a reviewer. It lists the review cards to hand to the review holder or the operator; --undo-owners-apply
moves them. Both need the dispatcher stopped."""
import argparse
import sys
from contextlib import nullcontext

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_waits as waits
from hermes_cli.kanban_identity import inherited_card


def _undo(conn, everything):
    where = '' if everything else " WHERE source='backfill' AND state='open'"
    counts = conn.execute(f'SELECT scope, source, count(*) FROM task_waits{where} GROUP BY 1, 2 ORDER BY 1, 2').fetchall()
    for scope, source, count in counts:
        print(f'{scope} {source}: {count}')
    count = conn.execute(f'DELETE FROM task_waits{where}').rowcount
    print(f"deleted {count} {'rows' if everything else 'backfill rows'}")


def _undo_owners(apply):
    from gateway.kanban_watchers_common import _acquire_singleton_lock, _release_singleton_lock

    # Held throughout: a dispatcher that starts meanwhile stands by.
    lock, state = _acquire_singleton_lock(kb.kanban_home() / 'kanban' / '.dispatcher.lock')
    if lock is None:
        print(f'refused: the dispatcher lock is {state}; stop the dispatcher first', file=sys.stderr)
        return 1
    try:
        with kb.connect_closing() as conn:
            moves = kb.undo_worker_review(conn, apply=apply)
    except (ValueError, kb.ForeignSessionMutationError) as exc:
        print(f'refused, nothing moved: {exc}', file=sys.stderr)
        return 1
    finally:
        _release_singleton_lock(lock)
    for task_id, owner, destination in moves:
        print(f'{task_id}: {owner} -> {destination}')
    print(f"{len(moves)} cards {'moved' if apply else 'to move'}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group()
    for name in ('apply', 'undo', 'check', 'undo-owners', 'undo-owners-apply'):
        group.add_argument('--' + name, action='store_true')
    parser.add_argument('--all', action='store_true', help='with --undo: every row, of every source and state')
    args = parser.parse_args(argv)
    if args.all and not args.undo:
        parser.error('--all goes with --undo')
    if args.apply and waits.mode() == 'off':
        parser.error('enable records.waits before --apply')
    if args.undo and waits.mode() != 'off':
        parser.error(f'records.waits is {waits.mode()}: set it to off before --undo')
    if (args.apply or args.undo or args.undo_owners or args.undo_owners_apply) and inherited_card():
        parser.error('only an operator may do this, not a card\'s worker')
    if args.undo_owners or args.undo_owners_apply:
        return _undo_owners(args.undo_owners_apply)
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
