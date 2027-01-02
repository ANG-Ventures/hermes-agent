"""Post-commit work of the session delete, prune and archive verbs, and the automatic archive and prune passes, over the persistence contracts.

A delete or prune verb returns the ids it removed; its caller runs ``after_sessions_removed`` right after the verb commits: the ``on_session_delete`` plugin hook and the context engine, the chat's files, then the message rows the verb left in the store, then retired-media collection. A process that dies before the hooks leaves the delete to ``finish_deletes``. An archive that hid rows runs ``emit_session_deleted`` with ``reason="archive"``. The plugin dispatch, the media release and the spillover reference scan are application services, imported where they run.
"""

from __future__ import annotations

import json
import logging
import os
import time
from contextlib import contextmanager, suppress
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, Collection, Iterator, Mapping, Optional, Sequence

from hermes_startup_watchdog import report_startup_progress
from persistence.core.admin import AdminUnsupported, StoreAdmin
from persistence.core.artifacts import SessionArtifacts
from persistence.core.errors import STORE_FAILURES
from persistence.core.identity import SessionId
from persistence.housekeeping.maintenance import AUTO_PRUNE_STALE_OPEN_SOURCES, PruneCriteria

# caplog tests pin the "hermes_state" logger name.
logger = logging.getLogger("hermes_state")

#: The automatic VACUUM runs only when more than this fraction of the store's pages is free.
AUTO_VACUUM_MIN_FREELIST_RATIO = 0.25

#: Seconds the call that deletes a chat stays to take its message rows out of the store. The gateway's tick does the rest.
CALLER_ROWS_BUDGET_S = 2.0

#: Seconds one gateway tick spends on the message rows a deleted chat left behind; half of it is spent waiting.
ROWS_BUDGET_S = 10.0

#: Seconds a delete itself spends on finding out which files other chats name, in a store that cannot tell yet. The
#: gateway's tick does the rest, and the files wait for it.
CALLER_ARCHIVES_BUDGET_S = 1.0

#: Seconds one gateway tick spends on the words deleted chats left in the search index; half of it is spent waiting.
INDEX_SCRUB_BUDGET_S = 10.0

#: Seconds a delete itself spends on what the context engine set aside of the chat; only a very long chat needs more.
CONTEXT_FORGET_BUDGET_S = 2.0

#: A chat stays on the list of what the context engine owes until a look this many seconds after the first clean one is
#: clean too. The job that moves old messages to ``lcm-archive.db`` reads up to 2,000, then writes them there 0.5 s later,
#: or after the 30 s it waits for a lock: a chat deleted in between is written back after the delete looked.
CONTEXT_FORGET_CONFIRM_S = 120.0

#: Delegation snapshots removed in one write of ``state.db``, which other chats wait for.
_SNAPSHOTS_A_WRITE = 50

#: ``state_meta`` key: for each token of ``context_forget_due``, when the engine first held nothing of the chat, or why it still does.
CONTEXT_FORGET_PROGRESS = "context.forget.progress.v1"

#: What the engine's store still has of a chat when a look at it ran out of time.
_A_LOT = "there is a lot of it"

#: ``state_meta`` key: the weekly look for deleted chats that the context engine's store still holds and nobody is to
#: clear. ``{"began": when, "after": the id it is at, until it is done}``.
CONTEXT_SWEEP = "context.sweep.v1"
CONTEXT_SWEEP_EVERY_S = 7 * 86400.0


@contextmanager
def _bound_to_profile_of(store_home) -> Iterator[tuple[str, Optional[str]]]:
    """Run under the profile home *store_home*, so a process touching another profile's store reaches THAT profile's plugins and config -> ``(home, profile name)``."""
    from hermes_constants import (
        get_hermes_home, profile_name_for_home, reset_hermes_home_override, set_hermes_home_override,
    )
    home = os.path.abspath(os.fspath(store_home))
    profile = profile_name_for_home(home)
    rebind = profile is not None and os.path.realpath(home) != os.path.realpath(get_hermes_home())
    # health: allow HX016 -- main's on_session_delete dispatch binds the store's whole profile, as it does at the pin
    token = set_hermes_home_override(home) if rebind else None
    try:
        yield home, profile
    finally:
        if token is not None:
            reset_hermes_home_override(token)


def emit_session_deleted(store_home, deleted_ids, *, reason, primary=None, sessions_dir=None, store=None) -> bool:
    """Fire ``on_session_delete`` after a committed delete or deliberate archive.

    Call right after the write commits (before follow-up cleanup that can raise), with the ids it removed or, for ``reason="archive"``, hid. *primary* is the session the caller asked for; without it the first id stands in (bulk sweeps). ``deleted_ids`` rides along when more than one row went. Dispatch runs under the store's own profile home *store_home*. *store* is where the delete noted what the context engine owes; without it nothing takes that note back. Late-bound and fail-open: never breaks the delete. False when the API server's stores may still hold a deleted chat's text.
    """
    ids = sorted({sid for sid in (deleted_ids or ()) if isinstance(sid, str) and sid})
    if not ids:
        return True
    forgotten = reason != "delete"
    try:
        from hermes_cli.lifecycle import invoke_hook

        with _bound_to_profile_of(store_home) as (home, profile):
            payload: dict = {"session_id": primary if primary in ids else ids[0], "reason": reason, "profile": profile}
            if len(ids) > 1:
                payload["deleted_ids"] = list(ids)  # a callback may edit its list; the engine cleanup below reads ours
            if sessions_dir is not None:
                payload["sessions_dir"] = str(sessions_dir)
            if reason == "delete":  # before the hooks: a process that only deletes loads every plugin for those, a second or more
                _forget_in_context_engine(store, home, ids, budget_s=CONTEXT_FORGET_BUDGET_S)
                forgotten = _forget_in_api_stores(home)
            invoke_hook("on_session_delete", **payload)
    except Exception:
        logger.warning("on_session_delete dispatch failed", exc_info=True)
    return forgotten


def _forget_in_context_engine(store, store_home: str, ids: Sequence[str] = (), *, budget_s: float) -> None:
    """A chat the user deleted also leaves the context engine's own store. The other reasons keep it there: an archived chat can come back, a repaired one lives on in another profile, and a retention prune only trims ``state.db``.

    The delete's own transaction noted its chats in *store*. The note goes when the engine has dropped them and, ``CONTEXT_FORGET_CONFIRM_S`` later, still holds nothing; until then ``finish_deletes`` comes back, without *ids*. Runs under the store's profile."""
    due: Mapping[SessionId, str] = {}
    try:
        if store is not None:
            due = store.maintenance.context_forget_due()

        def still_deleted(session_ids: Collection[str], home: Optional[str] = None) -> set[str]:
            if home is not None:
                return set(session_ids) - _chats_of(home, session_ids)
            return set(session_ids) - (set() if store is None else store.maintenance.came_back(session_ids))

        if owed := sorted({*ids, *due}):
            from plugins.context_engine import forget_sessions
            left = None
            try:
                done = forget_sessions(owed, budget_s, still_deleted, store_home)
                if done is None and due:  # the store is not this home's own, so there is nothing to come back for
                    store.maintenance.settle_context_forget(due)
                    due = {}
                elif done is False:
                    left = _A_LOT
                    logger.info("the context engine is still dropping the text of %d deleted session(s)", len(owed))
            except Exception as exc:
                left = str(exc) or repr(exc)
                raise
            finally:
                if due:
                    _note_progress(store, due, left)
    except Exception as exc:  # health: allow BLE001 -- cleanup after a committed delete never fails it
        logger.log(logging.WARNING if ids else logging.INFO,
                   "the context engine still holds the text of %d deleted session(s): %s", len({*ids, *due}), exc)


def _chats_of(home: str, session_ids: Collection[str]) -> set[str]:
    """Which of *session_ids* another home has a chat of. None when it is not there any more, or never had a chat."""
    from persistence_assembly import open_persistence_reader, profile_scope, store_location
    path = store_location(profile_scope(home=Path(home)))
    if not session_ids or path is None or not path.exists():
        return set()
    try:
        with open_persistence_reader(Path(home), patience_s=1.0, record_init_error=False) as other:
            return {sid for sid in session_ids if other.sessions.list_row(SessionId(sid)) is not None}
    except Exception as exc:
        raise RuntimeError(f"the chats of {home}, which uses the same file, could not be read ({exc})") from exc


def _progress(store) -> dict[str, float | str]:
    return json.loads(store.state_meta.get(CONTEXT_FORGET_PROGRESS) or "{}")


def _note_progress(store, due: Mapping[SessionId, str], left: Optional[str]) -> None:
    """After a look at the chats in *due*: *left* says why the engine still holds text of them, None that it does not."""
    before, now = _progress(store), time.time()
    after: dict[str, float | str] = {}
    confirmed = {}
    for session_id, token in due.items():
        clean_since = before.get(token)
        if left is not None:
            after[token] = left
        elif not isinstance(clean_since, float) or clean_since > now:
            after[token] = now
        elif now - clean_since < CONTEXT_FORGET_CONFIRM_S:
            after[token] = clean_since
        else:
            confirmed[session_id] = token
    if confirmed:
        store.maintenance.settle_context_forget(confirmed)
    if after != before:
        store.state_meta.set(CONTEXT_FORGET_PROGRESS, json.dumps(after))


def context_text_left(store) -> Optional[str]:
    """Why the context engine still holds text of a chat the user deleted; None when the last look found none."""
    if not (due := store.maintenance.context_forget_due()):
        return None
    progress = _progress(store)
    return next((why for token in due.values() if isinstance(why := progress.get(token, "it was not looked at yet"), str)), None)


def weekly_context_cleanup(store, *, budget_s: float = INDEX_SCRUB_BUDGET_S) -> None:
    """What the context engine's store gets once a week, a step at a time, apart from the deletes: the chats go that a user
    deleted and that no list names, because an older release deleted them or their note was lost, and then the words of
    all deleted chats leave its search index. The first goes the way of a delete, so ``finish_deletes`` runs before this.
    A few reads when nothing is due. Not for a store whose home cannot be bound (a copy outside ``profiles/``): the
    engine's store in reach is another home's, where a chat deleted in the copy may live."""
    from hermes_constants import get_hermes_home
    from plugins.context_engine import clear_index
    try:
        with _bound_to_profile_of(store.scope.profile_dir) as (home, _profile):
            if os.path.realpath(home) != os.path.realpath(get_hermes_home()):
                return
            progress = _progress(store)
            if any(progress.get(token, _A_LOT) == _A_LOT for token in store.maintenance.context_forget_due().values()):
                return  # rows are still going, and their words would be left for next week's pass
            if not _owe_missed_chats(store):
                clear_index(budget_s)
    except Exception as exc:  # health: allow BLE001 -- maintenance: the next call goes on where this one stopped
        logger.info("the context engine's store may still hold words of deleted sessions: %s", exc)


def _owe_missed_chats(store) -> bool:
    """The next chat of the weekly look goes on the list of what the engine is to forget -> whether there was one. One a
    tick: the summaries of all chats on the list go in one write, and those of 5 large chats held it for 1.1 s."""
    sweep, now = json.loads(store.state_meta.get(CONTEXT_SWEEP) or "{}"), time.time()
    if "after" not in sweep:
        if 0 <= now - sweep.get("began", 0.0) < CONTEXT_SWEEP_EVERY_S:
            return False
        sweep = {"began": now, "after": ""}
    from plugins.context_engine import held_sessions
    listed = store.maintenance.context_forget_due()
    if deleted := [sid for sid in store.maintenance.deleted_chats() if sid > sweep["after"] and sid not in listed]:
        deleted = sorted(held_sessions(deleted))[:1]
    if deleted:
        logger.info("the context engine still had text of session %s, deleted earlier; it goes now", deleted[0])
        store.maintenance.owe_context_forget(deleted)
        sweep["after"] = deleted[-1]
    else:
        del sweep["after"]
    store.state_meta.set(CONTEXT_SWEEP, json.dumps(sweep))
    return bool(deleted)


def _forget_in_api_stores(store_home: str | Path) -> bool:
    """The chats the user deleted also take their answers out of the API server's stores. A store this misses refuses
    them itself, and drops them when it is next asked for one or opened. False when it missed one."""
    from gateway.platforms.api_server_response_store import forget_deleted_sessions
    from gateway.platforms.api_server_run_idempotency import forget_deleted_runs
    done = True
    for name, forget in (("response_store.db", forget_deleted_sessions), ("runs_idempotency.db", forget_deleted_runs)):
        try:
            forget(Path(store_home))
        except Exception as exc:  # health: allow BLE001 -- cleanup after a committed delete never fails it
            logger.warning("%s still holds the text of deleted sessions: %s", name, exc)
            done = False
    return done


def _scrub_wal(store, *, settle: bool) -> None:
    """The text a user's delete removed also leaves ``state.db-wal``, last: the cleanup before it writes too, and what
    a crash before this point left undone is found by its mark (``finish_deletes``). Without *settle* the mark stays."""
    try:
        if not store.maintenance.scrub_wal(settle=settle):
            logger.warning("state.db-wal still holds the text of deleted sessions: another connection is using the "
                           "store. The gateway tries again every minute")
    except Exception as exc:  # health: allow BLE001 -- cleanup after a committed delete never fails it
        logger.warning("state.db-wal still holds the text of the deleted session(s): %s", exc)


def finish_deletes(store, *, index_budget_s: float = INDEX_SCRUB_BUDGET_S, rows_budget_s: float = ROWS_BUDGET_S) -> Optional[bool]:
    """Run the hooks of a delete, of any process, that died before it did, and take the text of deleted chats out of the
    API server's stores and ``state.db-wal`` when it did not get to that or was stopped by a reader or a lock, out of the
    context engine's store (for *index_budget_s* seconds too), and the message rows a large chat left behind; then their
    words out of the search index, which no delete does itself -> whether the index is done, None when it is large and
    waits for its weekly pass. It also reads what an older store's messages name of archived files and retained inputs,
    once, and removes those that waited for it. A read each when nothing is due. Raises, at the end, what keeps a chat's rows or files there."""
    finish_hooks(store)
    _finish_due(store)
    with _bound_to_profile_of(store.scope.profile_dir) as (home, _profile):
        _forget_in_context_engine(store, home, budget_s=index_budget_s)
    failure = None
    try:
        waiting = store.admissions.history_mentions(()) is None  # then so do the images and documents of deleted chats
        store.maintenance.index_archives(budget_s=index_budget_s)
        (collect_retired_media if waiting else collect_retired_spillover)(store, store.scope.profile_dir)
    except Exception as exc:  # health: allow BLE001 -- the files stay, and that holds up nothing else
        failure = exc
    try:
        rows_gone = store.maintenance.drop_deleted_rows(budget_s=rows_budget_s)
    except Exception as exc:  # health: allow BLE001 -- raised below: it holds up neither the other chats nor the index
        rows_gone, failure = True, exc
    if rows_gone is False:
        return False  # the index pass would start over once the last row is gone
    if rows_gone:  # the last row that pointed at a file is gone too
        collect_retired_media(store, store.scope.profile_dir)
    done: Optional[bool] = False
    try:
        done = store.maintenance.scrub_index(budget_s=index_budget_s)
    finally:
        if done is False:  # also when the disk filled up: what the pass wrote to the log is given back
            store.maintenance.scrub_wal(settle=False)
    if done is not False:
        _finish_due(store)
    if failure is not None:
        raise failure
    return done


def finish_archives(store, *, budget_s: float) -> int:
    """Remove the files of deleted chats that wait until it is known which files the other chats name; what is left to
    read for that is read for about *budget_s* seconds -> ``waiting_archives`` after it. What was read stays read."""
    store.maintenance.index_archives(budget_s=budget_s)
    collect_retired_media(store, store.scope.profile_dir)
    return waiting_archives(store)


def waiting_archives(store) -> int:
    """How many files of deleted chats are still to be checked and removed, whoever noted them, older releases included.
    An image or a document that another chat holds stays noted: it counts only while that is not known."""
    from session_rules.media import PRUNED_SUBDIR, SPILLOVER_SUBDIR
    home = Path(store.scope.profile_dir)
    waiting = [Path(reference["path"]) for _key, reference in store.admissions.retired_candidates("media")]
    if waiting and store.admissions.history_mentions(()) is not None:
        waiting = []
    waiting += [home / (ref if ref.startswith(PRUNED_SUBDIR + "/") else f"{SPILLOVER_SUBDIR}/{ref}")
                for _key, ref in store.admissions.retired_candidates("spillover")]
    return sum(path.exists() for path in waiting)


def finish_hooks(store) -> None:
    """Do for each delete that nobody has reported done what its caller does right after the commit (``_tell``). A caller
    that is at it in this moment does it too: a hook may run twice, as its documentation says."""
    owed = store.maintenance.owed_deletes()
    if not owed:
        return
    from gateway.config import gateway_sessions_dir
    home = store.scope.profile_dir
    for delete in owed:
        gone = [sid for sid in delete.session_ids if store.sessions.get(sid) is None]  # a pruned id can be used again
        _tell(store, home, gone, reason=delete.reason, primary=delete.primary, sessions_dir=gateway_sessions_dir(home),
              settles=delete.session_ids)


def _finish_due(store) -> None:
    if store.maintenance.scrub_due():
        store.maintenance.scrub_wal(settle=_forget_in_api_stores(store.scope.profile_dir))


def spawn_tree_folder(session_id: str) -> str:
    """The folder under ``spawn-trees/`` that keeps the delegation snapshots the TUI saved for a chat."""
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in session_id) or "unknown"


def _remove_spawn_trees(store, store_home: str | Path, session_ids: Sequence[SessionId]) -> None:
    """The snapshots hold what the chat's subagents were asked and answered. Two ids can share a folder (``a.b`` and
    ``a_b``), so each snapshot says itself whose it is, and only the deleted chat's own go: one that cannot be read
    stays, and so does the folder while anything is in it. A symlink on the way may lead to another profile's snapshots,
    of a chat with the same id: nothing behind one is touched. Reading them can take seconds, so that is done before the
    write that keeps the id free while files go."""
    for session_id in session_ids:
        folder = Path(store_home) / "spawn-trees" / spawn_tree_folder(session_id)
        if not folder.is_dir():
            continue
        theirs: list[Path] = []
        try:
            if folder.resolve() != Path(store_home).resolve() / "spawn-trees" / folder.name:
                logger.warning("the delegation snapshots of the deleted session %s stay: %s is behind a symbolic link",
                               session_id, folder)
                continue
            for snapshot in folder.glob("*.json"):
                try:
                    if json.loads(snapshot.read_text(encoding="utf-8"))["session_id"] == session_id:
                        theirs.append(snapshot)
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    logger.warning("%s stays: it could not be read, and may be of the deleted session %s: %s",
                                   snapshot, session_id, exc)
        except OSError as exc:
            logger.warning("the delegation snapshots of the deleted session %s were not all removed: %s", session_id, exc)
            continue
        theirs.append(folder / "_index.jsonl")  # it quotes the goals; the list reads what it no longer names
        for at in range(0, len(theirs), _SNAPSHOTS_A_WRITE):
            store.maintenance.while_gone([session_id], partial(_unlink_snapshots, folder, theirs[at:at + _SNAPSHOTS_A_WRITE]))


def _unlink_snapshots(folder: Path, files: Sequence[Path], gone: Sequence[SessionId]) -> None:
    for file in files:
        try:
            file.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("%s of the deleted session %s could not be removed: %s", file, gone[0], exc)
    with suppress(OSError):  # not empty: another chat's are in it too, or the next write takes the rest
        folder.rmdir()


def remove_session_files(sessions_dir: Optional[Path], session_ids: Sequence[str]) -> None:
    """Remove each id's ``<id>.json``/``.jsonl``, the legacy ``session_<id>.json`` snapshot, and gateway ``request_dump_<id>_*.json``, listing the directory once for the whole batch; OSError is swallowed so a filesystem hiccup never blocks a store operation. Every historical writer name is swept because a deleted session's snapshot can carry plaintext secrets."""
    if sessions_dir is not None:
        SessionArtifacts(Path(sessions_dir)).remove_for(SessionId(sid) for sid in session_ids)


def _session_file_door(store):
    """The door to *store*'s session files (``sqlite-sessions``), or None on a backend that has none."""
    from persistence_assembly import open_profile_repair
    door = open_profile_repair(store.scope, read_only=False)
    return None if isinstance(door, AdminUnsupported) else door


def remove_session_stores(store, session_ids: Sequence[str]) -> None:
    """Move the SQLite file of each deleted session (``sessions/<2 hex>/<id>.db``, the session's whole transcript) to ``sessions/.trash``, where nothing deletes it but `hermes sessions purge`. A failure is logged and never blocks a store operation: the sweep comes back to the file."""
    try:
        if (door := _session_file_door(store)) is not None:
            door.remove_session_files(session_ids)
    except Exception as exc:  # health: allow BLE001 -- cleanup after a committed delete never fails it
        logger.warning("the session files of %d deleted session(s) were not moved to the trash: %s", len(session_ids), exc)


def session_gone(store, gone, *, primary: Optional[str] = None) -> None:
    """What the canonical ``session.mutate`` owes after a commit that made sessions go (``MutationOutcome.gone``): the plugin hook, and for a delete the SQLite file of each deleted session, which would otherwise stay readable in its shard. The retired media is the caller's, after its projections."""
    if gone.reason != "delete":
        emit_session_deleted(store.scope.profile_dir, gone.session_ids, reason=gone.reason, primary=primary)
        return
    forgotten = _tell(store, store.scope.profile_dir, gone.session_ids, reason=gone.reason, primary=primary)
    try:
        _take_rows_out(store)
    finally:
        _scrub_wal(store, settle=forgotten)


def _tell(store, store_home, ids: Sequence[str], *, reason: str, primary: Optional[str] = None,
          sessions_dir: Optional[Path] = None, settles: Optional[Sequence[str]] = None) -> bool:
    """All that is outside the store and still holds a deleted chat, before the chat's rows go, which can take minutes:
    the plugin hook and the context engine, the transcript files under *sessions_dir*, the chat's own SQLite file,
    its delegation snapshots, and the archives and media only its messages still point at. The id may be in use again by now, so files go only while the store keeps it free. Then the store is told that it is done -> ``emit_session_deleted``."""
    forgotten = emit_session_deleted(store_home, ids, reason=reason, primary=primary, sessions_dir=sessions_dir, store=store)

    if ids:
        remove_session_stores(store, ids)
        try:
            store.maintenance.while_gone(ids, lambda gone: remove_session_files(sessions_dir, gone))
            if reason == "delete":
                _remove_spawn_trees(store, store_home, [SessionId(sid) for sid in ids])
            if store.maintenance.retire_archives(ids):
                collect_retired_media(store, store_home)
        except Exception as exc:  # health: allow BLE001 -- the delete has committed, and its note stays for the next tick
            logger.warning("the files of %d deleted session(s) were not all removed: %s", len(ids), exc)
            return forgotten
    if (settles := ids if settles is None else settles):
        try:
            store.maintenance.settle_deletes(settles)
        except Exception as exc:  # health: allow BLE001 -- the delete has committed, and the next tick does this again
            logger.warning("the delete of %d session(s) could not be noted as finished: %s", len(settles), exc)
    return forgotten


def _take_rows_out(store) -> None:
    """The delete has committed, so nothing here fails it: what is left goes in the next ticks, which say what stops them."""
    try:
        store.maintenance.drop_deleted_rows(budget_s=CALLER_ROWS_BUDGET_S)
    except Exception as exc:  # health: allow BLE001 -- see above
        logger.debug("the messages of deleted sessions are not all out of the store yet: %s", exc)


#: Above this many bytes of set-aside session files and staging files, each maintenance pass (one a day) logs one WARNING.
SET_ASIDE_WARN_BYTES = 1 << 30


def sweep_session_stores(store) -> None:
    """The one caller of the session-file sweep: each automatic maintenance pass sets aside the files no session names. Nothing deletes a set-aside file but `hermes sessions purge`, so the pass says, once, what is waiting when it passes ``SET_ASIDE_WARN_BYTES``."""
    try:
        if (door := _session_file_door(store)) is None:
            return
        if any((done := door.sweep_session_files()).values()):
            logger.info("state.db auto-maintenance: session files: %d set aside in sessions/.trash, %d empty staging file(s) deleted, %d kept in their shards (they hold messages state.db lacks)", done["trashed"], done["deleted"], done["kept"])
        held = door.kept_session_files()
        waiting = held["bytes"] + held["staging_bytes"]
        if held["kept"] or waiting > SET_ASIDE_WARN_BYTES:
            logger.warning("state.db auto-maintenance: session files nothing deletes: %d kept in the shards, %d set aside (%.1f MB), %d staging file(s) of killed heats (%.1f MB). `hermes sessions status` lists them; `hermes sessions purge` deletes the set-aside ones whose messages are all held elsewhere", held["kept"], held["files"], held["bytes"] / 1e6, held["staging"], held["staging_bytes"] / 1e6)
    except Exception as exc:  # health: allow BLE001 -- a failing sweep never blocks the pass
        logger.warning("the session-file sweep failed: %s", exc)


def collect_retired_spillover(store, store_home) -> None:
    """Unlink retired archives (spillover, and the proactive prune's originals) no surviving message references (a branch or compression sibling sharing the pointer keeps it until it dies too), then drop the collected candidates. A candidate is a spillover basename or a ``cache/pruned/<name>`` reference. Not known for a directory: keep its files and candidates, and ``finish_deletes`` comes back to them."""
    from session_rules.media import PRUNED_SUBDIR, SPILLOVER_SUBDIR
    from tools.results import referenced_spillover_names
    by_dir: dict[str, list[tuple[str, str]]] = {}
    if not (candidates := store.admissions.retired_candidates("spillover")):
        return
    try:
        store.maintenance.index_archives(budget_s=CALLER_ARCHIVES_BUDGET_S)  # at once in a store that is through with it
    except STORE_FAILURES as exc:  # the tick says so (``finish_deletes``)
        logger.debug("what other chats name of the retired archives is not known: %s", exc)
        return
    key_ref = dict(candidates)
    for key, ref in candidates:
        subdir, name = (PRUNED_SUBDIR, ref[len(PRUNED_SUBDIR) + 1:]) if ref.startswith(PRUNED_SUBDIR + "/") else (SPILLOVER_SUBDIR, ref)
        by_dir.setdefault(subdir, []).append((key, name))
    done = []
    for subdir, rows in by_dir.items():
        archive_dir = Path(store_home) / subdir
        if (referenced := referenced_spillover_names(archive_dir, [name for _key, name in rows])) is None:
            continue
        for key, name in rows:
            try:
                if name not in referenced:
                    # Asked again for this one file: a chat may have come to name it since. An index lookup.
                    if (named := store.messages.archives_named([key_ref[key]])) is None:
                        continue
                    if not named:
                        (archive_dir / name).unlink(missing_ok=True)
            except OSError:
                continue  # stays a candidate for the next delete/prune pass
            done.append(key)
    if done:
        store.admissions.drop_retired_candidates(done)


def collect_retired_media(store, store_home) -> None:
    """Release retired media candidates no admission or retained transcript row owns, and drop the candidates whose file is gone; not known who does: all stay, and ``finish_deletes`` comes back to them; spillover candidates first. Synchronous store reads and writes: async callers run it off the event loop."""
    from gateway.session_ingress_media import release_unheld_media
    collect_retired_spillover(store, store_home)
    rows = store.admissions.retired_candidates("media")
    if rows:
        store.maintenance.index_archives(budget_s=CALLER_ARCHIVES_BUDGET_S)  # at once in a store that is through with it
        with _bound_to_profile_of(store_home):  # only files of the bound profile are released, and a tick has none bound
            release_unheld_media(store, [reference for _key, reference in rows])
        gone = [key for key, reference in rows if not Path(reference["path"]).exists()]
        if gone:
            store.admissions.drop_retired_candidates(gone)


def after_sessions_removed(store, store_home, removed_ids: Sequence[str], *, reason: str, primary: Optional[str] = None,
                           sessions_dir: Optional[Path] = None) -> None:
    """The work a delete or prune runs after its write commits, in order: the plugin hook over *removed_ids*, the transcript files of every removed id under *sessions_dir* and its SQLite file of its own, if it has one (``_tell``), the messages the verb left in the store, then retired-media collection (also when nothing was removed)."""
    forgotten = _tell(store, store_home, removed_ids, reason=reason, primary=primary, sessions_dir=sessions_dir)
    try:
        if removed_ids:
            _take_rows_out(store)
        collect_retired_media(store, store_home)
    finally:
        if removed_ids and reason == "delete":
            _scrub_wal(store, settle=forgotten)


def _finish_prune(store, store_home, sessions_dir, ids):
    try:
        after_sessions_removed(store, store_home, ids, reason="prune", sessions_dir=sessions_dir)
    except Exception as exc:
        exc.__dict__["committed_ids"] = ids
        raise


def prune_with_cleanup(store, store_home, sessions_dir, *args, **kwargs):
    """Finish committed batches even when a later write fails; retry cannot rediscover them."""
    try:
        outcome = store.maintenance.prune_sessions(*args, **kwargs)
    except BaseException as exc:
        if committed := getattr(exc, "committed_ids", ()):
            try:
                _finish_prune(store, store_home, sessions_dir, committed)
            except Exception as cleanup_error:  # health: allow BLE001 -- preserve the original prune error
                logger.warning("Cleanup after partial session prune failed: %s", cleanup_error)
        raise
    _finish_prune(store, store_home, sessions_dir, outcome.deleted_ids)
    return outcome


def archive_sessions(store, store_home, older_than_days: Optional[float] = None, source: Optional[str] = None, *,
                     criteria: PruneCriteria = PruneCriteria()) -> int:
    """Bulk soft-hide with the prune filter surface, archiving each match's lineage as a unit; idempotent. Returns the matches. Unarchived rows only unless ``criteria.archived`` says otherwise. A lineage is matched through its TIP only: an old compression ancestor never qualifies on its own age, or the fan-out would hide an open, recently active continuation."""
    criteria = replace(criteria, archived=False if criteria.archived is None else criteria.archived, lineage_tips_only=True)
    rows = store.maintenance.list_prune_candidates(older_than_days, source, criteria=criteria)
    for row in rows:
        change = store.sessions.set_archived(row.session_id, True)
        emit_session_deleted(store_home, change.archived_ids, reason="archive", primary=row.session_id)
    return len(rows)


def run_auto_archive(store, idle_days: float = 3, min_interval_hours: int = 24, exclude_pinned: bool = True) -> dict[str, Any]:
    """Idempotent, non-destructive auto-archive of sessions idle for ``idle_days``; the ``last_auto_archive`` state key gates runs within ``min_interval_hours``. Never raises."""
    result: dict[str, Any] = {"skipped": False, "archived": 0}
    try:
        now = time.time()
        try:
            last = float(store.state_meta.get("last_auto_archive") or 0.0)
        except (TypeError, ValueError):
            last = 0.0  # corrupt meta; treat as no prior run
        if last and now - last < min_interval_hours * 3600:
            result["skipped"] = True
            return result
        # Startup-watchdog lease: the archive sweep is I/O-bound (near-zero CPU),
        # which the watchdog's CPU fallback misreads as a parked deadlock.
        # No-op when the watchdog is not armed; never raises.
        report_startup_progress(900.0, phase="state_db_auto_archive")
        ids = () if idle_days is None else store.maintenance.list_idle_archive_candidates(idle_days, exclude_pinned=exclude_pinned)
        for session_id in ids:
            # Sweep provenance: a later compression/resume of this lineage un-hides it.
            store.maintenance.auto_archive_lineage(session_id)
        archived = result["archived"] = len(ids)
        # Record even a zero-archive run so we don't re-sweep every call.
        store.state_meta.set("last_auto_archive", str(now))
        if archived > 0:
            logger.info(
                "state.db auto-archive: archived %d session(s) idle >= %s days", archived, idle_days,
            )
    except Exception as exc:  # health: allow BLE001 -- the automatic archive never raises; the error rides in the result
        logger.warning("state.db auto-archive failed: %s", exc)
        result["error"] = str(exc)
    return result


def _seconds_since(now: float, raw) -> Optional[float]:
    """Age of a state key timestamp; None when unset or corrupt (= no prior run)."""
    try:
        return now - float(raw) if raw else None
    except (TypeError, ValueError):
        return None


def run_auto_prune_and_vacuum(
    store, admin: StoreAdmin | AdminUnsupported | None, *, store_home, media_root: str, retention_days: int = 90, min_interval_hours: int = 24, vacuum: bool = True,
    sessions_dir: Optional[Path] = None, min_vacuum_interval_days: int = 30,
    min_vacuum_freelist_ratio: float = AUTO_VACUUM_MIN_FREELIST_RATIO,
) -> dict[str, Any]:
    """Idempotent startup auto-maintenance (never raises): prune inactive sessions, reap stale open state-owned rows, optional VACUUM.

    Only a completed regular prune stamps ``last_auto_prune`` to start the ``min_interval_hours`` throttle. Stale-open reconciliation: cron, kanban, subagent and one-shot CLI rows never set ``ended_at`` when their process dies and prune only deletes ended rows, so after pruning, open rows from ``AUTO_PRUNE_STALE_OPEN_SOURCES`` older than ``retention_days`` are closed (``startup_orphan_reap``); they stay resumable and age from their close. Untitled, message-less open rows of the fire-driven subset ``STALE_OPEN_EMPTY_SOURCES`` hold nothing to resume, so they are deleted outright once ``STALE_OPEN_EMPTY_MIN_AGE`` old and equally idle (``reaped_open_empty``) instead of waiting out the sweep. Transcript files of pruned sessions under *sessions_dir* are removed in the same sweep. Messaging and UI sources are never touched here.

    *admin* is the store's physical admin handle, or ``AdminUnsupported`` (or None) when the backend has none. With it, the pass holds the auto-maintenance lock (held elsewhere: skipped) and may VACUUM: only when rows were freed, ``min_vacuum_interval_days`` passed since ``last_vacuum``, no other holder blocks it and the freelist ratio is above ``min_vacuum_freelist_ratio``. Without it, the lock and VACUUM steps are skipped. Returns ``{"skipped", "pruned", "reaped_open_empty", "closed", "vacuumed"}`` plus ``"freelist_ratio"`` when a VACUUM was considered, ``"vacuum_skipped_holders"`` when holders blocked it and ``"error"`` on failure.
    """
    result: dict[str, Any] = {"skipped": False, "pruned": 0, "reaped_open_empty": 0, "closed": 0, "vacuumed": False}
    if retention_days is None or retention_days < 0:
        # A negative retention would build a future cutoff and match every ended
        # session; auto_prune=false is the disable switch, not a negative bound.
        logger.warning(
            "state.db auto-maintenance skipped: sessions.retention_days=%r is outside the allowed "
            "range (a whole number of days >= 0); set sessions.auto_prune: false to disable pruning",
            retention_days)
        result["skipped"] = True
        return result
    if isinstance(admin, AdminUnsupported):
        admin = None
    maintenance_lock = None
    if admin is not None:
        maintenance_lock = admin.try_acquire_auto_maintenance_lock()
        if maintenance_lock is None:
            result["skipped"] = True
            return result
    try:
        now = time.time()
        since_prune = _seconds_since(now, store.state_meta.get("last_auto_prune"))
        if since_prune is not None and since_prune < min_interval_hours * 3600:
            result["skipped"] = True
            return result
        # Prune first: orphans closed below get a full retention window.
        # Startup-watchdog leases: each long step is I/O-bound (near-zero CPU), which the
        # watchdog's CPU fallback misreads as a parked deadlock; the lease is renewed per step.
        report_startup_progress(900.0, phase="state_db_auto_prune")
        try:
            outcome = prune_with_cleanup(store, store_home, sessions_dir, older_than_days=retention_days,
                                         exclude_active_write_guards=True, media_root=media_root)
        except Exception as exc:
            result["pruned"] = len(getattr(exc, "committed_ids", ()))
            raise
        result["pruned"] = pruned = outcome.count
        # Stale open-empty reconciliation before the orphan sweep: an empty row of a fire-driven
        # source holds nothing to resume, so it is deleted outright (past STALE_OPEN_EMPTY_MIN_AGE,
        # under the write guards) instead of waiting out the sweep's retention-day window while its
        # open row keeps weighing on every live-session iteration. Isolated like the VACUUM step:
        # a failing reap must not starve the sweep or the throttle stamp below it.
        report_startup_progress(900.0, phase="state_db_auto_open_empty_reap")
        try:
            reaped = store.maintenance.prune_stale_open_empty_sessions(media_root=media_root)
        except Exception as exc:  # health: allow BLE001 -- a failing reap never blocks the sweep
            reaped = getattr(exc, "committed_ids", ())
            logger.warning("state.db stale open-empty reap failed: %s", exc)
        if reaped:
            logger.info("state.db auto-maintenance: deleted %d stale open empty session(s)", len(reaped))
            try:
                _finish_prune(store, store_home, sessions_dir, reaped)
            except Exception as exc:  # health: allow BLE001 -- cleanup must not block the orphan sweep
                logger.warning("state.db stale open-empty reap failed: %s", exc)
        result["reaped_open_empty"] = reaped_count = len(reaped)
        report_startup_progress(900.0, phase="state_db_auto_sweep")
        closed = store.maintenance.sweep_orphaned_sessions(
            max_idle_seconds=float(retention_days) * 86400.0,
            sources=AUTO_PRUNE_STALE_OPEN_SOURCES, exclude_pinned=True,
            respect_gateway_heartbeats=False,  # state-owned lifecycles, not gateway heartbeats
        )
        result["closed"] = len(closed)
        sweep_session_stores(store)
        # VACUUM only if rows were freed, the time throttle passed AND the
        # freelist ratio passed: it holds an exclusive lock for a full rewrite.
        since_vacuum = _seconds_since(now, store.state_meta.get("last_vacuum"))
        vacuum_due = since_vacuum is None or since_vacuum >= min_vacuum_interval_days * 86400
        if admin is not None and vacuum and pruned + reaped_count > 0 and vacuum_due:
            result["freelist_ratio"] = ratio = admin.freelist_ratio()
            # VACUUM retires the store generation another writer still holds, which every agent
            # then refuses turns in: automatic maintenance only ever SKIPS while a holder exists.
            holders = admin.vacuum_blockers()
            if holders:
                result["vacuum_skipped_holders"] = len(holders)
                logger.debug(
                    "state.db auto-maintenance: skipping VACUUM, %d other process(es) hold the "
                    "store or a WAL sidecar (%s)",
                    len(holders), ", ".join(f"{pid}:{target}" for pid, target in holders[:3]))
            elif ratio is None or ratio > min_vacuum_freelist_ratio:
                try:
                    # VACUUM rewrites every page with ~zero CPU: renew the lease here so
                    # a multi-minute rewrite on a large store never outlives the clamp.
                    report_startup_progress(900.0, phase="state_db_auto_vacuum")
                    admin.vacuum()
                    result["vacuumed"] = True
                    store.state_meta.set("last_vacuum", str(now))
                except Exception as exc:  # health: allow BLE001 -- a failed VACUUM leaves the prune result standing
                    logger.warning("state.db VACUUM failed: %s", exc)
            else:
                logger.debug("state.db auto-maintenance: skipping VACUUM, only "
                             "%.1f%% of pages reclaimable (threshold %.0f%%)",
                             ratio * 100.0, min_vacuum_freelist_ratio * 100.0)
        # Throttle completed passes, including empty ones, but not a deferred batch or cleanup.
        if not outcome.incomplete:
            store.state_meta.set("last_auto_prune", str(now))
        if closed or pruned > 0 or reaped_count > 0:
            logger.info("state.db auto-maintenance: closed %d stale open session(s), "
                        "pruned %d session(s) inactive for %d days%s",
                        len(closed), pruned, retention_days, " + VACUUM" if result["vacuumed"] else "")
    except Exception as exc:  # health: allow BLE001 -- maintenance never blocks startup; the error rides in the result
        # Maintenance must never block startup.
        logger.warning("state.db auto-maintenance failed: %s", exc)
        result["error"] = str(exc)
    finally:
        if maintenance_lock is not None:
            admin.release_auto_maintenance_lock(maintenance_lock)
    return result
