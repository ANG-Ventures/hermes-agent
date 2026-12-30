"""``hermes sessions import-unit``: a background unit's own store that the gateway left (``delegation.unit_store``)."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Optional


def cmd_import_unit(args) -> int:
    from persistence_assembly import profile_scope
    from tools.delegation_unit_store import (
        import_pending, left_note, only_leftovers, reopen_leftover, unit_store_dir, waits_for_import)

    home = profile_scope().profile_dir
    if args.list or not args.attempt:
        return _list(home)
    directory = unit_store_dir(home, args.attempt)
    if import_pending(home, {"attempt_id": args.attempt}) and not args.set_aside:
        print(f"✗ {directory.name} was not left: the gateway imports it when the unit has ended. To give up on it: --set-aside.")
        return 1
    leftover = None
    if only_leftovers(directory):
        leftover = _leftovers(home, directory, args)
        if isinstance(leftover, int):
            return leftover
    elif not waits_for_import(directory) and not left_note(directory).exists():
        print(f"✗ No background unit's store at {directory}.")
        return 1
    if (why := _may_be_written(home, directory, leftover or directory)) and not args.force:
        print(f"✗ {directory} was not touched: {why}. Stop the unit first, then run this again. --force goes "
              "on anyway, unless a process has the store open.")
        return 1
    if _is_held(directory, args):  # also when the unit's own process has ended: another one may have the store open
        return 1
    if why:
        print(f"! {why[0].upper()}{why[1:]}. Going on because of --force: what a running unit writes from now on is "
              "refused or lost.")
    if args.set_aside:
        return _set_aside(home, directory, args.yes, leftover)
    if leftover is not None:
        try:
            reopen_leftover(directory, leftover)
        except OSError as exc:
            print(f"✗ {leftover} was not touched; run this again: {exc}")
            return 1
    return _import(home, directory, args.even_if_held)


def _leftovers(home: Path, directory: Path, args) -> int | Path:
    """Delete what a finished import left. A path: that leftover holds what the session store does not, so it is a store
    to import (or to set aside) again; it is not touched here."""
    from tools.delegation_unit_store import HOME_STORE_FAILURES, delete_imported, leftover_to_import, refused_leftovers

    if refused := refused_leftovers(directory):
        print(f"✗ Nothing of {directory.name} was read or changed: {refused}.")
        return 1
    if _is_held(directory, args):
        return 1
    try:
        found = leftover_to_import(home, directory)
    except (*HOME_STORE_FAILURES, OSError) as exc:
        print(f"✗ What is left of {directory.name} was not touched; run this again: {exc}")
        return 1
    if found is not None:
        print(f"! {directory.name} was imported, but its files were written afterwards: {found[1]}.")
        return found[0]
    if args.set_aside:
        print(f"✗ Nothing to set aside: the sessions of {directory.name} are in the session store. Its leftover files "
              "were not touched; without --set-aside this deletes them.")
        return 1
    if why := delete_imported(home, directory, even_if_held=args.even_if_held):
        print(f"✗ The sessions of {directory.name} are in the session store, but what is left of it stays: {why}")
        return 1
    print(f"✓ The sessions of {directory.name} were in the session store; its leftover files are deleted.")
    return 0


def _is_held(directory: Path, args) -> bool:
    """A process has the store open and --even-if-held was not given; says who it is either way."""
    from tools.delegation_unit_store import store_holders

    holders = store_holders(directory)
    if holders and not args.even_if_held:
        print(f"✗ {directory} was not touched{', though --force was given' if args.force else ''}: {'; '.join(holders)}. "
              "What such a process writes after this is acknowledged to it and lost with the store. Stop it first, then "
              f"run this again. {'--force ' if args.force else ''}--even-if-held goes on anyway.")
        return True
    for holder in holders:
        print(f"! Going on because of --even-if-held: {holder}.")
    return False


def _set_aside(home: Path, directory: Path, yes: bool, leftover: Optional[Path]) -> int:
    from hermes_cli.sessions_cmd import _confirm_or_exit_code
    from tools.delegation_unit_store import HOME_STORE_FAILURES, RenameLockHeld, set_aside, stays_out

    try:
        lines = stays_out(home, leftover or directory)
    except HOME_STORE_FAILURES as exc:
        print(f"✗ The session store cannot be read, so nothing says what it lacks; nothing was changed, run this again: {exc}")
        return 1
    print(f"Setting {directory.name} aside gives up on what the session store does not have of it:")
    for line in lines or ["the unit's store holds no session of its own"]:
        print(f"  {line}")
    print("What stays out begins at the first difference named here and is kept only in the files set aside.")
    if not yes and (code := _confirm_or_exit_code("Set it aside? [y/N] ")) is not None:
        return code
    try:
        kept = set_aside(directory, leftover)
    except FileNotFoundError:
        print("✗ The gateway has just moved it; nothing was set aside. See --list.")
        return 1
    except RenameLockHeld as exc:
        print(f"✗ Nothing was set aside: {exc}. Run this again when that process has let go of it or is stopped.")
        return 1
    print(f"✓ Set aside, not imported: {kept}. Nothing reads it any more; delete it when you do not need it.")
    return 0


def _may_be_written(home: Path, directory: Path, store: Path) -> str:
    """Why nothing proves that the unit's process has ended; "" when that is proven. *store*: where its files are."""
    from tools.async_delegation_kanban import cards_of_unit, runner_gone
    from tools.delegation_unit_store import card_of_store, proves_owner

    if not proves_owner(store):
        return "it belongs to another user, so the unit ran as that user and this one cannot tell whether it has ended"
    cards = sorted((cards_of_unit(home, directory) | {card_of_store(store)}) - {""})
    if not cards:
        return "neither the store nor the registry names its card, so nothing proves that its process has ended"
    if not all(runner_gone(card, store) for card in cards):
        return f"a process of card {', '.join(cards)} may still write it"
    return ""


def _import(home: Path, directory: Path, even_if_held: bool) -> int:
    from tools.delegation_unit_store import (
        HOME_STORE_FAILURES, RENAMES_HELD, import_unit_store, left_note, why_kept, why_left, why_waiting)

    try:
        done = import_unit_store(home, directory, even_if_held=even_if_held)
    except (*HOME_STORE_FAILURES, OSError) as exc:
        print(f"✗ The session store is busy or unusable; nothing was lost, run this again: {exc}")
        return 1
    if not done:
        why = why_waiting(directory)  # setting it aside is a rename too, so it is no way past that lock
        print(f"✗ Not imported yet: {why}. Nothing was lost; run this again when that has ended."
              + ("" if why.startswith(RENAMES_HELD) else " --set-aside --even-if-held gives up on the store."))
        return 1
    if left_note(directory).exists():
        print(f"✗ Not imported, still in {directory.parent}: {why_left(directory)}")
        return 1
    if kept := why_kept(directory):  # written during the import, or held since
        print(f"✗ {directory.name} was imported, but its files stay: {kept}. Run this again.")
        return 1
    print(f"✓ The sessions of {directory.name} are in the session store.")
    return 0


def _list(home: Path) -> int:
    from tools.async_delegation_kanban import dropped_results
    from tools.delegation_unit_store import unit_stores

    stores, dropped = unit_stores(home), dropped_results(home)
    for name, state in stores.items():
        print(f"{name}  {state}")
    for delegation_id, at in dropped.items():
        print(f"{delegation_id}  result dropped {time.strftime('%Y-%m-%d %H:%M', time.localtime(at))}: it had waited more than 48 hours")
    if not stores and not dropped:
        print("No background unit's store is waiting, and no result was dropped.")
    return 0


def add_import_unit_parser(sessions_subparsers) -> None:
    parser = sessions_subparsers.add_parser(
        "import-unit", help="Import a background unit's transcripts that the gateway could not import",
        description="With `delegation.unit_store: own` a background unit writes its own session store, and the gateway "
            "imports it when the unit has ended; with `home` it leaves such stores alone. A store it could not import "
            "stays in delegation-units/, with the reason in delegation-units/<attempt>.left. Run this when the cause is gone; sessions that are "
            "already in the session store are not imported twice. It refuses while nothing proves that the unit's "
            "process has ended, and always for a unit that ran as another user (under sudo, for one); --force goes on "
            "then. It also refuses, with --force and with --set-aside too, while any process has the unit's store open.")
    parser.add_argument("attempt", nargs="?", help="The name of the unit's directory under delegation-units/")
    parser.add_argument("--list", action="store_true",
                        help="List the stores that are not imported and the results that were dropped after 48 hours")
    parser.add_argument("--set-aside", action="store_true",
                        help="Give up on importing it: keep the files under another name that nothing reads. Shows first what the "
                             "session store lacks, and asks")
    parser.add_argument("--yes", "-y", action="store_true", help="With --set-aside: do not ask")
    parser.add_argument("--force", action="store_true",
                        help="Go on although nothing proves that the unit's process has ended; what it writes afterwards "
                             "can be lost. Still refuses while a process has the unit's store open or holds its write "
                             "lock, and names it")
    parser.add_argument("--even-if-held", action="store_true",
                        help="Go on although a process has the unit's store open or holds its write lock. "
                             "What that process writes afterwards is acknowledged to it and lost")
