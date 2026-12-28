"""``hermes sessions prepare | heat | fold | release``: a session's own SQLite file, by hand (``sqlite-sessions``).

No turn makes or uses a session file yet. These four commands are the only way one comes to be and goes away
(``prepare`` and ``heat`` need the provider; ``fold`` and ``release``, the ways back, run under any):
``prepare`` makes the directories once, ``heat`` moves a session out of ``state.db`` into its file, ``fold`` checks it
back in, and ``release`` gives a session whose file is gone or empty back to ``state.db`` with what ``state.db`` holds,
saying what is lost before it does; with ``--discard-file`` also one whose file is there and will not fold. Each
prints one line per session: id, rows, seconds, result.
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING, Callable, Iterable

if TYPE_CHECKING:
    from persistence.core.admin import SessionFileMove

PROVIDER = "sqlite-sessions"
#: The two ways back to state.db, which a profile needs most after its provider was set back with a session still
#: in its file: they run under any provider.
_ANY_PROVIDER = frozenset({"fold", "release"})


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
    return _each(session_ids, lambda session_id: admin.fold_session(session_id, offline=args.offline), fold=True)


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


_ACTIONS = {"prepare": _prepare, "heat": _heat, "fold": _fold, "release": _release}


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
