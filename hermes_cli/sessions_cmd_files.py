"""``hermes sessions prepare | heat | fold | release | status | purge``: a session's own SQLite file, by
hand (``sqlite-sessions``).

No turn makes or uses a session file yet. These four commands are the only way one comes to be and goes away
(``prepare`` and ``heat`` need the provider; ``fold`` and ``release``, the ways back, run under any):
``prepare`` makes the directories once, ``heat`` moves a session out of ``state.db`` into its file, ``fold`` checks it
back in, and ``release`` gives a session whose file is gone or empty back to ``state.db`` with what ``state.db`` holds,
saying what is lost before it does; with ``--discard-file`` also one whose file is there and will not fold. Each
prints one line per session: id, rows, seconds, result. Nothing deletes a session file that holds messages on its
own: it is set aside in ``sessions/.trash``. ``status`` says how much is waiting there and what keeps a backup,
an import or a restore from running, and ``purge`` lists each set-aside file and deletes those whose messages are
all held elsewhere.
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING, Callable, Iterable

if TYPE_CHECKING:
    from persistence.core.admin import SessionFileMove

PROVIDER = "sqlite-sessions"
#: The two ways back to state.db, which a profile needs most after its provider was set back with a session still
#: in its file: they run under any provider.
_ANY_PROVIDER = frozenset({"fold", "release", "status", "purge"})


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
    if args.all and (left := admin.session_files_in_the_way()):
        # A backup, an import and a restore refuse on these and name this command: it says what is left and why.
        # The exit status stays the folds' own.
        print(f"⚠ {len(left)} thing(s) still keep a backup, an import or a restore from running on this home:")
        for line in left:
            print(f"  {line}")
        print("  A file listed here holds messages nothing else holds, or was not shown to hold none. `hermes "
              "sessions purge --dry-run` says why each set-aside file is there; such a file goes only when it is "
              "removed by hand.")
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


def _status(admin, args) -> int:
    from hermes_cli.sizefmt import format_bytes

    held = admin.kept_session_files()
    print(f"sessions in a file of their own: {len(admin.sessions_in_files())}")
    print(f"set aside in sessions/.trash: {held['files']} file(s), {format_bytes(held['bytes'])} "
          "(`hermes sessions purge --dry-run` lists each and why it is there)")
    print(f"kept in their shards with messages state.db lacks: {held['kept']}")
    print(f"staging files left by killed heats: {held['staging']}, {format_bytes(held['staging_bytes'])}")
    left = admin.session_files_in_the_way()
    print("backup, import, snapshot and restore: " + (
        "run on this home" if not left else f"REFUSED on this home, {len(left)} reason(s); `hermes sessions fold "
                                            "--all` is the way out and lists what it leaves"))
    for line in left:
        print(f"  {line}")
    return 0


def _purge(admin, args) -> int:
    from gateway.runtime_ownership import OwnershipConflict, exclusive_maintenance
    from hermes_cli.sizefmt import format_bytes
    from hermes_constants import get_hermes_home

    if args.dry_run:
        listed = admin.purge_session_files(dry_run=True)
    else:
        # The reservation an import and a restore hold: neither replaces state.db between a file's compare and
        # its unlink, and no gateway starts on the home meanwhile.
        home = get_hermes_home()
        try:
            with exclusive_maintenance([home.absolute(), home.resolve()]):
                listed = admin.purge_session_files()
        except OwnershipConflict as exc:
            print(f"✗ Nothing was deleted: {exc}")
            return 1
    verb = "would delete" if args.dry_run else "deleted"
    for entry in listed:
        print(f"{entry['path']}\t{format_bytes(entry['bytes'])}\tthere because {entry['why']}\t"
              + (verb if entry["deleted"] else f"KEPT: {entry['kept']}"))
    gone = [entry for entry in listed if entry["deleted"]]
    print(f"{len(listed)} file(s) set aside: {verb} {len(gone)} ({format_bytes(sum(entry['bytes'] for entry in gone))}), "
          f"kept {len(listed) - len(gone)}. A kept file holds messages nothing else holds, or was not shown to hold "
          "none: it is a SQLite database, and only removing it by hand deletes it.")
    return 0


_ACTIONS = {"prepare": _prepare, "heat": _heat, "fold": _fold, "release": _release, "status": _status,
            "purge": _purge}


def cmd_session_files(args) -> int:
    from persistence import PersistenceError
    from persistence.core.admin import AdminUnsupported
    from persistence_assembly import open_profile_repair, persistence_provider, profile_scope

    scope = profile_scope()
    if args.sessions_action not in _ANY_PROVIDER and (provider := persistence_provider(scope)) != PROVIDER:
        print(f"✗ `hermes sessions {args.sessions_action}` needs `persistence.provider: {PROVIDER}` in this profile's "
              f"config.yaml (it is {provider}).")
        return 1
    admin = open_profile_repair(scope, read_only=False)
    if isinstance(admin, AdminUnsupported):
        print(f"✗ This profile's store ({admin.backend_kind}) has no session files.")
        return 1
    try:
        return _ACTIONS[args.sessions_action](admin, args)
    except PersistenceError as exc:
        print(f"✗ {exc}")
        return 1
