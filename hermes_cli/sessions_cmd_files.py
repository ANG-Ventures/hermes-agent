"""``hermes sessions prepare | heat | fold | release | restore-file | status | purge``: a session's own SQLite file,
by hand (``sqlite-sessions``).

The turns of a session that is in a file go there (``persistence/sqlite/_session_router.py``); nothing heats a
session by itself yet. These commands are the only way a file comes to be and goes away
(``prepare`` and ``heat`` need the provider; the others, the ways back, run under any):
``prepare`` makes the directories once, ``heat`` moves a session out of ``state.db`` into its file, ``fold`` checks it
back in, and ``release`` gives a session whose file is gone or empty back to ``state.db`` with what ``state.db`` holds,
saying what is lost before it does; with ``--discard-file`` also one whose file is there and will not fold. Each
prints one line per session: id, rows, seconds, result. Nothing deletes a session file that holds messages on its
own: it is set aside in ``sessions/.trash``. ``status`` says how much is waiting there, and ``purge`` lists each
set-aside file and deletes those whose messages are all held elsewhere. Session files are for a lab home only: no
backup, snapshot, import, restore or update guard knows them, so the provider and every heat refuse unless the
environment says so (``persistence.core.admin.require_session_files_lab``), and ``status`` says the same whenever
a session is in a file. ``heat``, ``fold`` and ``purge`` hold the home's maintenance reservation (the one an import
holds), so each runs alone and with the gateway stopped.
"""
from __future__ import annotations

import time
from contextlib import nullcontext
from typing import TYPE_CHECKING, Callable, Iterable

if TYPE_CHECKING:
    from persistence.core.admin import SessionFileMove

PROVIDER = "sqlite-sessions"
#: The ways back to state.db run under any provider: a profile needs them most after its provider was set back by
#: hand with a session still in its file.
_ANY_PROVIDER = frozenset({"fold", "release", "restore-file", "status", "purge"})
#: These hold the home's maintenance reservation while they run (``purge --dry-run`` does not).
_RESERVED = frozenset({"heat", "fold", "restore-file", "purge"})


def _line(session_id: str, rows: object, seconds: float, result: str) -> None:
    print(f"{session_id}\t{rows} rows\t{seconds:.3f}s\t{result}")


def _each(session_ids: Iterable[str], move: Callable[[str], "SessionFileMove"], *, fold: bool = False) -> int:
    """Run ``move`` on each session and print its line; 1 when any was refused, busy or (``fold``) found damaged."""
    from persistence import PersistenceError
    from persistence.core.errors import SessionFileDamaged

    failed = 0
    for session_id in session_ids:
        try:
            done = move(session_id)
        except SessionFileDamaged as exc:
            if not fold:
                raise
            # Not a refusal: the fold gave the session back to state.db and moved the file aside before it raised.
            _line(session_id, 0, 0.0, f"damaged: {exc}. Its file was moved to sessions/.trash and is kept there; "
                                      "state.db holds the session again, with what state.db held")
            failed = 1
            continue
        except PersistenceError as exc:
            _line(session_id, 0, 0.0, f"refused: {exc}")
            failed = 1
            continue
        _line(session_id, done.rows, done.seconds, done.status)
        failed |= done.status == "busy"
    return failed


def _prepare(admin, args) -> int:
    from hermes_cli.resource_limits import apply_nofile_soft_limit

    apply_nofile_soft_limit()  # a Mac gives a shell 256 open files, fewer than prepare asks for
    made = admin.prepare_session_files()
    limit, used = admin.session_file_descriptors()
    print(f"✓ session file directories ready ({made} made); descriptors: limit {limit}, open {used}")
    return 0


def _heat(admin, args) -> int:
    return _each([args.session_id], admin.heat_session)


def _fold(admin, args) -> int:
    from persistence.core.admin import AdminUnsupported
    from persistence_assembly import open_store_admin, profile_scope

    if bool(args.session_id) == bool(args.all):
        print("✗ Name one session, or pass --all.")
        return 1
    store = open_store_admin(profile_scope(), read_only=True)
    if args.offline and not isinstance(store, AdminUnsupported) and (holders := store.foreign_holders()):
        print("✗ --offline is for a home whose processes are stopped; these still hold state.db: "
              + ", ".join(f"pid {pid}" if pid > 0 else "an unreadable holder scan" for pid, _ in holders))
        return 1
    session_ids = admin.sessions_in_files() if args.all else [args.session_id]
    failed = _each(session_ids, lambda session_id: admin.fold_session(session_id, offline=args.offline), fold=True)
    return failed


def _release(admin, args) -> int:
    # Every refusal comes here, before the loss line.
    held = admin.release_session_file(args.session_id, dry_run=True, discard_file=args.discard_file)
    after = "since it was heated" if held.version is None else f"after its version {held.version}"
    if held.file_rows is None:
        lost = "and how many cannot be read without the file."
    else:
        lost = (f"its file holds {held.file_rows} message rows: {held.only_in_file} only the file has (lost to state.db; "
                f"the file is kept in sessions/.trash as *.released) and {held.only_in_store} only state.db has (kept).")
    print(f"{held.session_id}: a release gives it back to state.db WITHOUT its file. state.db holds {held.rows} "
          f"message rows (highest id {held.last_id}); every row the file was given {after} is lost, {lost}")
    if not args.accept_loss:
        print("✗ Nothing was changed. Pass --accept-loss to release it.")
        return 1
    started = time.monotonic()
    done = admin.release_session_file(args.session_id, discard_file=args.discard_file)
    _line(done.session_id, done.rows, time.monotonic() - started, "released")
    return 0


def _restore_file(admin, args) -> int:
    """``restore-file``: with no argument the carried files whose session state.db lacks; else bring one back."""
    if args.which is None:
        found = admin.carried_session_files()
        for path, session_id in found:
            print(f"{session_id}\t{path}")
        print(f"{len(found)} carried session file(s) whose session state.db does not hold."
              + (" `hermes sessions restore-file <session id or path>` restores one." if found else ""))
        return 0
    done = admin.restore_session_file(args.which)
    when = ("" if done.first is None or done.last is None else
            f", from {time.strftime('%Y-%m-%d %H:%M', time.localtime(done.first))} "
            f"to {time.strftime('%Y-%m-%d %H:%M', time.localtime(done.last))}")
    print(f"✓ restored session {done.session_id} ({done.title or 'no title'}): {done.messages} message(s){when}, "
          f"{done.attempts} tool attempt(s), {done.usage} usage row(s)")
    print(f"  from {done.path}")
    print("  The messages kept their ids." if done.kept_ids else
          "  Another session has some of the message ids, so the messages got new ones. `hermes sessions purge` compares "
          "by id and will keep the file.")
    return 0


def _status(admin, args) -> int:
    from persistence.core.admin import SESSION_FILES_LAB_ONLY
    from hermes_cli.sizefmt import format_bytes

    held, named = admin.kept_session_files(), len(admin.sessions_in_files())
    print(f"sessions in a file of their own: {named}")
    print(f"set aside in sessions/.trash: {held['files']} file(s), {format_bytes(held['bytes'])} "
          "(`hermes sessions purge --dry-run` lists each and why it is there)")
    print(f"kept in their shards with messages state.db lacks: {held['kept']}")
    print(f"staging files left by killed heats: {held['staging']}, {format_bytes(held['staging_bytes'])}")
    if named:
        print(f"⚠ {SESSION_FILES_LAB_ONLY}")
    return 0


def _purge(admin, args) -> int:
    from hermes_cli.sizefmt import format_bytes

    listed = admin.purge_session_files(dry_run=args.dry_run)
    verb = "would delete" if args.dry_run else "deleted"
    for entry in listed:
        print(f"{entry['path']}\t{format_bytes(entry['bytes'])}\tthere because {entry['why']}\t"
              + (verb if entry["deleted"] else f"KEPT: {entry['kept']}"))
    gone = [entry for entry in listed if entry["deleted"]]
    print(f"{len(listed)} file(s) set aside: {verb} {len(gone)} ({format_bytes(sum(entry['bytes'] for entry in gone))}), "
          f"kept {len(listed) - len(gone)}. A kept file holds messages nothing else holds, or was not shown to hold "
          "none: it is a SQLite database, and only removing it by hand deletes it.")
    return 0


_ACTIONS = {"prepare": _prepare, "heat": _heat, "fold": _fold, "release": _release, "restore-file": _restore_file, "status": _status,
            "purge": _purge}


def cmd_session_files(args) -> int:
    from gateway.runtime_ownership import OwnershipConflict, exclusive_maintenance
    from persistence import PersistenceError
    from persistence.core.admin import AdminUnsupported
    from persistence_assembly import open_profile_repair, persistence_provider, profile_scope
    from hermes_constants import get_hermes_home

    scope = profile_scope()
    if args.sessions_action not in _ANY_PROVIDER and (provider := persistence_provider(scope)) != PROVIDER:
        print(f"✗ `hermes sessions {args.sessions_action}` needs `persistence.provider: {PROVIDER}` in this profile's "
              f"config.yaml (it is {provider}).")
        return 1
    home = get_hermes_home()
    reserved = args.sessions_action in _RESERVED and not getattr(args, "dry_run", False)
    try:
        admin = open_profile_repair(scope, read_only=False)  # refused (``lab``) on the provider outside a lab home
        if isinstance(admin, AdminUnsupported):
            print(f"✗ This profile's store ({admin.backend_kind}) has no session files.")
            return 1
        with exclusive_maintenance([home.absolute(), home.resolve()]) if reserved else nullcontext():
            return _ACTIONS[args.sessions_action](admin, args)
    except OwnershipConflict as exc:
        print(f"✗ Nothing was changed: {exc}")
        return 1
    except PersistenceError as exc:
        print(f"✗ {exc}")
        return 1
