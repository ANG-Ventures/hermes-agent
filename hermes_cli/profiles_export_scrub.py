"""What a profile export stages and scrubs from its staged copy, and the saved-gateways stores profiles never carry.

Split out of :mod:`hermes_cli.profiles` (its facade over the clone/export paths).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
from pathlib import Path
from typing import Any, Callable

from hermes_cli.sqlite_safe_read import SQLITE_SIDECARS, has_live_connection, read_header_bytes_preopen

# The machine's saved-gateways list and its OAuth sign-ins (``hermes_cli.gateway_connections``), with
# their ``.lock`` dir and ``.corrupt-<ms>`` sidecars: machine-wide root state every profile reads at the
# root, holding plaintext session tokens. A copy in a clone is dead weight, and an export must not ship it.
GATEWAY_CONNECTION_STORES = ("gateway-connections.json", "gateway-connection-tokens.json")
GATEWAY_CONNECTION_STORE_RE = re.compile(r"gateway-connections?(?:-tokens)?\.json(?:\..+)?")


# Text/config suffixes secret-scrubbed on export; binary DBs, images etc. are left alone.
_EXPORT_REDACT_SUFFIXES = frozenset({
    ".md", ".txt", ".yaml", ".yml", ".json", ".jsonl", ".toml", ".ini", ".cfg", ".conf", ".py", ".sh",
    ".bash", ".zsh", ".js", ".ts", ".tsx", ".jsx", ".css", ".html", ".xml", ".csv",
})
# ``Path(".cursorrules").suffix`` is "" — name-match; ``*.env.example`` uses endswith; a hand-named
# config copy (``config.yaml.bak-my-note``) holds config.yaml's secrets under a suffix of its own.
_EXPORT_REDACT_NAMES = frozenset({".cursorrules"})


def _should_redact_export_file(path: Path) -> bool:
    name = path.name
    return (
        name in _EXPORT_REDACT_NAMES
        or name.lower().endswith(".env.example")
        or name.lower().startswith("config.yaml.")
        or path.suffix.lower() in _EXPORT_REDACT_SUFFIXES
    )


def _masked_envelopes(node):
    """*node* with the value of every ``{"encoding", "value"}`` secret envelope masked."""
    if isinstance(node, list):
        return [_masked_envelopes(item) for item in node]
    if not isinstance(node, dict):
        return node
    if set(node) == {"encoding", "value"} and isinstance(node["value"], str) and node["value"]:
        return {"encoding": node["encoding"], "value": "***"}
    return {key: _masked_envelopes(value) for key, value in node.items()}


def _mask_secret_envelopes(text: str) -> str:
    """Hermes stores secrets as ``{"encoding": "plain", "value": ...}`` envelopes, whose key names
    no secret: the text redactor cannot see them, so JSON documents are masked structurally."""
    try:
        doc = json.loads(text)
    except ValueError:
        return text
    masked = _masked_envelopes(doc)
    return text if masked == doc else json.dumps(masked, indent=2)


def _redacted_cron_jobs(text: str, redact: Callable[[str], str]) -> str | None:
    """*text*, a cron ``jobs.json``, with each job and each occurrence redacted by itself: the redactor keeps the
    syntax of a document only up to a size, which a store with its occurrences can pass, and the archive must import.
    None when *text* is not such a file. ValueError when one entry alone cannot be masked and stay JSON, or when a
    match runs over more than one entry (the parts of a private key in three prompts), which no entry shows."""
    from cron.occurrence_store import SNAPSHOT_KEY

    def dumped(node: Any) -> str:
        return json.dumps(node, indent=2, ensure_ascii=False)

    def masked_as_text(part: str) -> str:
        return redact(f"#\n{part}").removeprefix("#\n")  # not a JSON document, so no syntax is kept: plain matches

    def masked(node: Any, what: str) -> Any:
        try:
            return json.loads(redact(dumped(node)))
        except ValueError as exc:
            raise ValueError(f"refusing export: {what} of cron/jobs.json is no longer valid JSON with its "
                             "secrets masked") from exc

    try:
        doc = json.loads(text)
    except ValueError:
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), list):
        return None
    jobs, occurrences = doc["jobs"], doc.get(SNAPSHOT_KEY)
    doc["jobs"] = []
    rows = occurrences["rows"] if isinstance(occurrences, dict) and isinstance(occurrences.get("rows"), list) else []
    if rows:
        occurrences["rows"] = []
    parts = [dumped(node) for node in (doc, *jobs, *rows)]
    if masked_as_text("\n".join(parts)) != "\n".join(map(masked_as_text, parts)):
        raise ValueError("refusing export: a secret in cron/jobs.json runs over more than one job or queued run, and "
                         "masking it would break the file; remove it from their prompts and export again")
    doc = masked(doc, "the header")
    doc["jobs"] = [masked(job, f"job {n}") for n, job in enumerate(jobs, 1)]
    if rows:
        doc[SNAPSHOT_KEY]["rows"] = [masked(row, f"occurrence {n}") for n, row in enumerate(rows, 1)]
    return json.dumps(doc, indent=2)


def _imports_whole(redacted: str, text: str) -> bool:
    """Whether *redacted*, the cron ``jobs.json`` *text* masked in one pass, can go into the archive: it is JSON and,
    when it carries occurrences, no mask took a job or an occurrence out of it, which the import refuses."""
    from cron.occurrence_store import SNAPSHOT_KEY

    def entries(doc: Any) -> tuple[int, int] | None:
        occurrences = doc.get(SNAPSHOT_KEY) if isinstance(doc, dict) else None
        return (len(doc["jobs"]), len(occurrences["rows"])) if occurrences else None

    try:
        after, before = json.loads(redacted), json.loads(text)
        return entries(before) in (None, entries(after))
    except (ValueError, KeyError, TypeError):
        return False


def scrub_export_secrets(staged: Path, home: Path) -> None:
    """Force-redact secret-shaped strings in a staged export tree (same pass as ``hermes
    sessions export --redact``). Runs on the staged copy only; symlinks to text files are
    materialized when content changes so redaction never follows a link back into the source.
    Masked besides: the credentials of *home*, the exported profile, which need not be the running one."""
    from agent.redact import redact_sensitive_text
    from agent.redact_secret_sources import redact_secret_source_values
    from hermes_constants import hermes_home_key

    source = hermes_home_key(home)

    def redact(part: str) -> str:
        return redact_sensitive_text(redact_secret_source_values(part, source), force=True)

    for path in staged.rglob("*"):
        try:
            is_link = path.is_symlink()
            if not path.is_file():  # broken links, symlinked dirs, non-files
                continue
        except OSError:
            continue
        if not _should_redact_export_file(path):
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (UnicodeDecodeError, OSError):
            continue
        enveloped = _mask_secret_envelopes(text)
        redacted = redact(enveloped)
        if redacted == text:
            continue
        if path.name == "jobs.json" and path.parent.name == "cron" and not _imports_whole(redacted, enveloped):
            by_entry = _redacted_cron_jobs(enveloped, redact)
            redacted = redacted if by_entry is None else by_entry
        if is_link:
            path.unlink()
        path.write_text(redacted, encoding="utf-8")


def _is_database(path: Path, store: bool) -> bool:
    """Whether *path* is a SQLite database of the profile's own: a regular file, not a link, that is the profile's
    *store* by its place (whatever its header says: a damaged one fails the export, it is not copied as a file),
    has SQLite's header, or is open in this process (whose locks a raw read of the header would drop)."""
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
    except OSError:
        return False
    return store or has_live_connection(path) or (read_header_bytes_preopen(path, length=16) or b"") == b"SQLite format 3\0"


def _closed_wal_copy(source: Path, target: Path) -> bool:
    """Copy the bytes of a WAL-mode database that SQLite cannot open where it lies: its folder takes no new file,
    so no ``-shm`` can be made. Only when no process can be writing it: a WAL database (bytes 18 and 19 of the
    header) is written through its ``-wal`` alone, and there is none, nor a ``-journal``; and the main file is the
    same before and after the copy, so no checkpoint ran meanwhile. Any other database SQLite opens there itself,
    and one it cannot copy is refused."""
    def unwritten() -> tuple[int, int] | None:
        if (os.access(source.parent, os.W_OK) or has_live_connection(source)
                or any(os.path.lexists(f"{source}{side}") for side in ("-wal", "-journal"))):
            return None
        info = source.stat()
        return info.st_size, info.st_mtime_ns

    try:
        before = unwritten()
        if before is None or (read_header_bytes_preopen(source, length=20) or b"")[18:20] != b"\x02\x02":
            return False
        shutil.copyfile(source, target)
        if unwritten() == before:
            shutil.copymode(source, target)  # as a tree copy gives it, whatever the umask
            return True
    except OSError:
        pass
    target.unlink(missing_ok=True)
    return False


def _snapshot_database(source: Path, target: Path) -> str | None:
    """Put the database *source* at *target* through SQLite's backup API and run the integrity check on the copy.
    None when the copy is there and sound, or when *source* is gone since its folder was listed (it is not in the
    profile any more); else why there is none, with nothing left at *target*."""
    from persistence.core.admin import AdminUnsupported
    from persistence_assembly import open_store_admin
    from hermes_cli.backup_integrity import DEFAULT_INTEGRITY_CHECK_MAX_BYTES, verify_sqlite_integrity  # heavy: not at CLI start
    from hermes_cli.backup_restore import _is_store_file
    from hermes_cli.backup_sqlite import _safe_copy_db

    store = open_store_admin(source, provider="sqlite") if _is_store_file(source) else None  # reads no configuration
    admin = None if isinstance(store, AdminUnsupported) else store
    copied = _safe_copy_db(source, target) if store is None else admin is not None and admin.backup_to(target)
    if not copied and not _closed_wal_copy(source, target):
        if not os.path.lexists(source):
            return None
        return f"{source}: no consistent copy could be taken (is it damaged, locked, or in a write that does not end?)"
    check = (admin.verify_file(target, max_bytes=DEFAULT_INTEGRITY_CHECK_MAX_BYTES) if admin is not None
             else verify_sqlite_integrity(target))
    for side in SQLITE_SIDECARS:  # what reading the copy made beside it
        target.with_name(target.name + side).unlink(missing_ok=True)
    if check["valid"] is True:
        return None
    target.unlink(missing_ok=True)
    return f"{source}: its copy fails the integrity check ({check['message']})"


def _snapshotting_databases(ignore, profile_dir: Path, staged: Path, refused: list[str], files):
    """*ignore* for the tree copy that also takes every SQLite database out of the raw copy, with its ``-wal``,
    ``-shm`` and ``-journal``, and stages it itself (``_snapshot_database``) when the walk reaches its folder; one
    with no sound copy is named in *refused*. A session's file goes through *files* (``SessionFiles``), which finds
    one that is moved meanwhile. The cron store's database is only left out: the capture of its
    pair copies it under the cron lock (``profiles._capture_cron_pair``)."""
    from cron.runtime_state import DB_NAME as CRON_DB_NAME
    from hermes_cli.backup_restore import _STORE_FILE_NAMES
    from hermes_cli.backup_session_files import in_a_shard, is_heating, whose_side

    def wrapped(directory: str, contents: list) -> set:
        ignored = set(ignore(directory, contents))
        folder = Path(directory)
        ignored.update(entry for entry in contents if files.left_to_second_look(folder / entry))
        databases: list[str] = []
        for entry in sorted((e for e in contents if e not in ignored), key=len):  # a database before its sidecars
            if any(entry == database + side for database in databases for side in SQLITE_SIDECARS):
                continue  # part of that database, never one of its own
            if is_heating((*folder.relative_to(profile_dir).parts, entry)) or _is_database(folder / entry, folder == profile_dir and entry in _STORE_FILE_NAMES):
                databases.append(entry)
        for entry in contents:  # a session's file that was listed and is gone, or its sidecar: it was being moved
            parts = (*folder.relative_to(profile_dir).parts, entry)
            owner = whose_side(folder / entry, parts) or (folder / entry if in_a_shard(parts) else None)
            if owner is not None and owner.name not in databases and not os.path.lexists(folder / entry):
                ignored.add(entry)
                if why := files.carry(owner):
                    refused.append(why)
        for entry in databases:
            ignored.update((entry, *(entry + side for side in SQLITE_SIDECARS if not (folder / (entry + side)).is_dir())))
            if folder == profile_dir / "cron" and entry == CRON_DB_NAME:
                continue
            if in_a_shard((*folder.relative_to(profile_dir).parts, entry)):
                if why := files.carry(folder / entry):
                    refused.append(why)
                continue
            target = staged / folder.relative_to(profile_dir) / entry
            target.parent.mkdir(parents=True, exist_ok=True)  # the walk makes the folder after this listing
            if why := _snapshot_database(folder / entry, target):
                refused.append(why)
        return ignored

    return wrapped


def stage_export_tree(profile_dir: Path, staged: Path, ignore) -> None:
    """:func:`_stage_tree` between two looks for session files behind a link: ValueError before anything is copied for
    a profile that keeps sessions in files and has ``sessions/``, a shard, a file or ``sessions/.trash`` behind one
    (``backup_links.linked_session_files``), and after the last file for a link put there meanwhile."""
    from hermes_cli.backup_links import linked_session_files  # heavy: not at CLI start

    if refusal := linked_session_files(profile_dir):
        raise ValueError(f"refusing export: {refusal}")
    _stage_tree(profile_dir, staged, ignore)
    if refusal := linked_session_files(profile_dir):
        raise ValueError(f"refusing export: {refusal}")


def _stage_tree(profile_dir: Path, staged: Path, ignore) -> None:
    """:func:`_stage_whole` as one run, then the session files that were moved while it ran: ValueError for one that is
    not found again. One that ``ignore`` names, or a folder it lies in, is left out as the walk leaves it out."""
    from hermes_cli.backup_restore import copy_out_run
    from hermes_cli.backup_session_files import SessionFiles

    def staged_at(path: Path) -> Path:
        return staged / path.relative_to(profile_dir)

    def left_out(path: Path) -> bool:
        parts = path.relative_to(profile_dir).parts
        return any(part in ignore(str(profile_dir.joinpath(*parts[:at])), [part]) for at, part in enumerate(parts))

    def take(path: Path) -> str | None:
        staged_at(path).parent.mkdir(parents=True, exist_ok=True)
        return _snapshot_database(path, staged_at(path))

    files = SessionFiles(profile_dir, take, lambda path: left_out(path) or staged_at(path).exists())
    with copy_out_run() as folded:
        _stage_whole(profile_dir, staged, ignore, files, folded)
        if faults := files.second_look():
            raise ValueError("refusing export: no archive was written, because a session file is not in it. "
                             + "; ".join(f"{fault.path}: {fault.why}" for fault in faults))


def _stage_whole(profile_dir: Path, staged: Path, ignore, files, folded: dict) -> None:
    """Copy a profile to ``staged`` for an archive, links kept, without what ``ignore`` names. Every SQLite
    database is copied with the backup API and checked (``_snapshotting_databases``), never as raw files: a writer may
    be running. The staged ``state.db`` is then asked once which sessions it says are in files of their
    own. None (every profile with no session in a file), or a copy that cannot be read that far (a rollback journal
    to play back, a folder that takes no ``-shm``): the staged tree is left as it is, with every file under
    ``sessions/``. Some: ``state.db`` is copied anew with the backup API in a folder of its own and brought to hold
    what the files it names hold (``backup_restore.whole_store_copy``, which only reads the profile); that copy
    takes the place of the staged one, and each staged file it is shown to hold (the file that was folded, or an
    earlier version of it: ``backup_restore.folded_into_copy``) is taken out of the staged tree. Every other file
    there stays, a session's file a restore or a heat replaced in the profile meanwhile among them. ValueError
    when a link to session files turns up in the staged tree (one put there while the tree was copied): nothing is
    folded or taken out through a link. ValueError too when the copy cannot be made whole:
    an archive whose ``state.db`` names a session's file it does not hold is not written."""
    from persistence.core.admin import AdminUnsupported
    from persistence.core.errors import CopyNotWhole, PersistenceError
    from persistence_assembly import open_store_admin
    from hermes_cli.backup_links import _linked_place  # heavy: not at CLI start
    from hermes_cli.backup_restore import (
        copy_not_kept, folded_into_copy, sessions_named_by, whole_store_copy)
    from hermes_cli.backup_integrity import verify_sqlite_integrity

    source, copy = profile_dir / "state.db", staged / "state.db"
    if (source.is_symlink() and "state.db" not in ignore(str(profile_dir), ["state.db"])
            and not source.resolve().is_relative_to(profile_dir.resolve())):
        # Refused, not written incomplete: the archive would hold the link and not the store, and
        # ``import_profile`` refuses a whole archive that has a link out of it, so nothing in it could be used.
        raise ValueError(f"refusing export: {source} is a symbolic link to {os.readlink(source)}, outside the "
                         "profile, so the archive would hold the link and not the conversations; put the store "
                         "itself at that place and run the export again")
    refused: list[str] = []
    shutil.copytree(profile_dir, staged, symlinks=True, dirs_exist_ok=True,
                    ignore=_snapshotting_databases(ignore, profile_dir, staged, refused, files))
    if refused:
        raise ValueError("refusing export: no archive was written, because a database in it would not be readable. "
                         + "; ".join(refused))
    if not copy.is_file() or copy.is_symlink():  # a link is archived as a link, with the files its store names
        return
    admin = open_store_admin(copy, read_only=False, provider="sqlite")  # reads no configuration
    if isinstance(admin, AdminUnsupported):
        return
    try:  # a read of the copy alone: nothing is fetched, and no link of the staged tree is gone through
        if not sessions_named_by(copy):
            return
    except (PersistenceError, OSError) as exc:
        if not isinstance(exc, CopyNotWhole) or exc.reason == "unread":
            return
    if link := _linked_place(staged):  # put in the profile after the look above, while the tree was copied
        raise ValueError(f"refusing export: {profile_dir / link.relative_to(staged)} is a symbolic link: session "
                         "files must live inside the home; links are not supported")

    def fresh_copy(dst: Path) -> bool:
        live = open_store_admin(source)
        return not isinstance(live, AdminUnsupported) and live.backup_to(dst)

    own = staged.with_name(f".{staged.name}.state")  # make_whole fetches beside the copy: not among the staged files
    own.mkdir()
    try:
        if not whole_store_copy(fresh_copy, source, own / "state.db"):
            raise ValueError(f"refusing export: the copy of {source} does not hold every message of the "
                             "sessions that are in files of their own (the reason is printed above)")
        if copy_not_kept(source, unless=lambda: verify_sqlite_integrity(own / "state.db")["valid"]):
            raise ValueError(f"refusing export: the copy of {source} fails the integrity check, and session files "
                             "were folded into it")
        for side in ("", "-wal", "-shm", "-journal"):
            copy.with_name(copy.name + side).unlink(missing_ok=True)
        shutil.move(own / "state.db", copy)
        for place in folded:  # only the very file that was folded, or an earlier version of it
            # noqa: root-equality  place is a session's file, sessions/<shard>/<id>.db: never the profile folder itself
            taken = staged / place.relative_to(profile_dir)
            if folded_into_copy(taken, place=place):
                for side in ("", "-wal", "-shm", "-journal"):
                    taken.with_name(taken.name + side).unlink(missing_ok=True)
    finally:
        shutil.rmtree(own, ignore_errors=True)
