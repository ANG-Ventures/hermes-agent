"""What a profile export stages and scrubs from its staged copy, and the saved-gateways stores profiles never carry.

Split out of :mod:`hermes_cli.profiles` (its facade over the clone/export paths).
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Iterator

from agent.redact_partial_keys import _PRIVATE_KEY_ARMOR_RE
from hermes_cli.sqlite_safe_read import (
    SQLITE_SIDECARS, copy_plain_file, has_database_header, has_live_connection, process_holds_open_fd, read_header_bytes_preopen)

logger = logging.getLogger(__name__)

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


# One part of a private key: its armor lines and base64 lines, and nothing else. The prose beside a part is not one.
_KEY_PART_RE = re.compile(
    r"(?:\s*(?:-----(?:BEGIN|END) [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|[A-Za-z0-9+/=]{16,}+))+\s*")
# One line on the key's side of an armor line in the same text: a key line there can have any length.
_KEY_TEXT_LINE_RE = re.compile(r"[ \t]*[A-Za-z0-9+/=]*[ \t]*")
_KEY_LINE_RE = re.compile(r"[A-Za-z0-9+/=]{16,}")
_LONG_KEY_LINE_RE = re.compile(r"[A-Za-z0-9+/=]{40,}")  # in a field that holds ids, channels and paths
_FREE_TEXT = frozenset({"prompt", "manual_run_prompt", "name"})


def _dumped(node: Any) -> str:
    return json.dumps(node, indent=2, ensure_ascii=False)


def _in_split_secret(parts: list[Any], redact: Callable[[str], str]) -> list[int] | None:
    """Which of *parts* a secret match that runs over more than one of them touches; None when there is no such match."""
    dumped = [_dumped(part) for part in parts]
    # Not a JSON document, so no syntax is kept: plain matches. The redactor leaves out some of its passes for a text
    # with a URL anywhere in it, so a URL in one part must count for each part alone as it does for all together.
    head = "#://\n" if any("://" in text for text in dumped) else "#\n"

    def plain(text: str) -> str:
        return redact(head + text).removeprefix(head)

    ends = [f"\n#{n}\n" for n in range(len(parts))]  # own to each part, so a match that runs on takes it along
    alone = [plain(text) + end for text, end in zip(dumped, ends)]
    together = plain("".join(text + end for text, end in zip(dumped, ends)))
    if together == "".join(alone):
        return None
    touched, pos = [], 0
    for n, text in enumerate(alone):
        at = together.find(text, pos)
        if at < 0:
            touched.append(n)
        else:
            pos = at + len(text)
    return touched


def _without_key_parts(node: Any, field: str = "") -> Any:
    """*node* with each free text that is only a part of a private key masked. ValueError for a text that may hold a
    part and more: what of it is secret cannot be told."""
    if isinstance(node, dict):
        return {key: _without_key_parts(value, key) for key, value in node.items()}
    if isinstance(node, list):
        return [_without_key_parts(value, field) for value in node]
    if not isinstance(node, str):
        return node
    if field in _FREE_TEXT and _KEY_PART_RE.fullmatch(node):
        return "[REDACTED PRIVATE KEY]"
    if (_KEY_LINE_RE if field in _FREE_TEXT else _LONG_KEY_LINE_RE).search(node):
        raise ValueError(field)
    return node


def _open_ends(text: str) -> set[str]:
    """``BEGIN`` when a private key that begins in *text* does not end in it, ``END`` when one ends that did not begin."""
    found, inside = set(), False
    for mark in _PRIVATE_KEY_ARMOR_RE.finditer(text):
        if mark[1] == "END" and not inside:
            found.add("END")
        inside = mark[1] == "BEGIN"
    return found | {"BEGIN"} if inside else found


def _with_split_key_ends(entries: list[Any]) -> list[int]:
    """Which of *entries* hold the BEGIN or the END of a private key that is split over several of them, in any order."""
    ends = {n: found for n, entry in enumerate(entries) if (found := set().union(*map(_open_ends, _texts(entry))))}
    return list(ends) if len(ends) > 1 and {"BEGIN", "END"} <= set().union(*ends.values()) else []


def _only_key_text(text: str) -> bool:
    """Whether *text*, which has an armor line in it, holds nothing but key lines between a BEGIN (or its start) and an
    END (or its end): a word after an END or before a BEGIN is no part of the key."""
    marks = list(_PRIVATE_KEY_ARMOR_RE.finditer(text))
    inside, pos = marks[0][1] == "END", 0
    for kind, start, end in (*((mark[1], *mark.span()) for mark in marks), ("", len(text), len(text))):
        part = text[pos:start]
        if part.strip() and not (inside and (_KEY_PART_RE.fullmatch(part) or all(map(_KEY_TEXT_LINE_RE.fullmatch, part.splitlines())))):
            return False
        inside, pos = kind == "BEGIN", end
    return True


def _without_key_ends(node: Any) -> Any:
    """*node* with each text masked that holds the BEGIN or the END of a split private key and else only lines of it,
    however short. ValueError for a text with more in it: what of it is secret cannot be told."""
    if isinstance(node, dict):
        return {key: _without_key_ends(value) for key, value in node.items()}
    if isinstance(node, list):
        return [_without_key_ends(value) for value in node]
    if not isinstance(node, str) or not _open_ends(node):
        return node
    if _only_key_text(node):
        return "[REDACTED PRIVATE KEY]"
    raise ValueError("text beside a key")


def _mask_split_secret(jobs: list[Any], rows: list[Any], columns: list[str], header: Any, key_ends: list[int],
                       redact: Callable[[str], str]) -> tuple[list[Any], list[Any]]:
    """*jobs* and occurrence *rows* with a secret that is split over several of them (a private key in three prompts)
    masked in each, and nothing else of them changed. *key_ends*: ``_with_split_key_ends`` of them. ValueError that
    names the jobs when that cannot be done."""
    entries = [*jobs, *rows]

    def refusal(touched: list[int]) -> ValueError:
        ids = [str(entry.get("id") if isinstance(entry, dict) else entry[1]) for entry in (entries[n - 1] for n in touched if n)]
        named = ", ".join(dict.fromkeys(ids)) or "unknown"
        return ValueError(f"refusing export: a secret in cron/jobs.json is split over several jobs or queued runs, and "
                          f"it cannot be masked without losing part of job(s) {named}; take it out of their prompts "
                          "and export again")

    touched = _in_split_secret([header, *entries], redact)
    if touched is None and not key_ends:
        return jobs, rows
    unsafe = [0] if touched == [] else []
    for n in key_ends:
        try:
            entries[n] = _without_key_ends(entries[n])
        except ValueError:
            unsafe.append(n + 1)
    touched = [n for n in touched or [] if n not in unsafe]
    for n in touched:
        entry = entries[n - 1] if n else None
        try:
            if isinstance(entry, dict):
                entries[n - 1] = _without_key_parts(entry)
            elif isinstance(entry, list) and len(entry) == len(columns):
                entries[n - 1] = list(_without_key_parts(dict(zip(columns, entry))).values())
            else:
                unsafe.append(n)
        except ValueError:
            unsafe.append(n)
    if not unsafe:
        unsafe = _in_split_secret([header, *entries], redact)
    if unsafe is not None:
        raise refusal(unsafe)
    return entries[:len(jobs)], entries[len(jobs):]


def _kept_whole(node: Any, left: Any) -> bool:
    """Whether *left*, *node* with its secrets masked, still has every field and every list item of it."""
    if isinstance(node, dict):
        return isinstance(left, dict) and len(left) == len(node) and all(map(_kept_whole, node.values(), left.values()))
    if isinstance(node, list):
        return isinstance(left, list) and len(left) == len(node) and all(map(_kept_whole, node, left))
    return not isinstance(left, (dict, list))


def _texts(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, (dict, list)):
        for value in node.values() if isinstance(node, dict) else node:
            yield from _texts(value)


def _refuse_split_key(fields: dict[str, Any], what: str) -> None:
    """ValueError that names *what* and the fields when the BEGIN and the END of a private key are in different texts
    of *fields*, one entry of the cron ``jobs.json``, in either order. A short piece of the key may then stand alone in
    any other text of it, where it reads like a word: what would have to be masked cannot be told."""
    begins, ends = [], []  # (field, number of the text) of a BEGIN with no END after it, of an END with no BEGIN before it
    for at, (field, text) in enumerate((field, text) for field, value in fields.items() for text in _texts(value)):
        found = _open_ends(text)
        if "BEGIN" in found:
            begins.append((field, at))
        if "END" in found:
            ends.append((field, at))
    if begins and ends and len({*begins, *ends}) > 1:
        split = {field for field, _ in (*begins, *ends)}
        raise ValueError(f"refusing export: a private key in {what} in cron/jobs.json is split, and a piece of it cannot "
                         f"be told from other text; its BEGIN and END are in field(s) "
                         f"{', '.join(field for field in fields if field in split)}; take the key out and export again")


def _masked_entry(node: Any, what: str, redact: Callable[[str], str], columns: list[str] | None = None) -> Any:
    """*node*, one entry of the cron ``jobs.json`` (an occurrence: its values under *columns*), with its secrets masked
    and every field still there. ValueError that names *what* and the fields when that fails."""
    def masked(entry: Any) -> Any:
        try:
            left = json.loads(redact(_dumped(entry)))
        except ValueError:
            return None
        return left if _kept_whole(entry, left) else None

    if (left := masked(node)) is not None:
        return left
    fields = dict(zip(columns, node)) if columns and isinstance(node, list) and len(columns) == len(node) else node
    if not isinstance(fields, dict):
        raise ValueError(f"refusing export: {what} in cron/jobs.json cannot be masked without losing part of it")
    names = list(fields)
    touched = _in_split_secret([{name: fields[name]} for name in names], redact) or []
    lost = ({names[n] for n in (*touched[:1], *touched[-1:])}  # where the secret starts and ends
            or {name for name in names if masked({name: fields[name]}) is None})
    raise ValueError(f"refusing export: a secret in {what} in cron/jobs.json cannot be masked without losing part of "
                     f"its field(s) {', '.join(name for name in names if name in lost) or 'unknown'}; take it out of "
                     "them and export again")


def _cron_entries(doc: Any) -> tuple[list[Any], list[Any]] | None:
    """The jobs and the occurrence rows of a cron ``jobs.json``; None when *doc* is not one."""
    from cron.occurrence_store import SNAPSHOT_KEY

    if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), list):
        return None
    occurrences = doc.get(SNAPSHOT_KEY)
    rows = occurrences.get("rows") if isinstance(occurrences, dict) else None
    return doc["jobs"], rows if isinstance(rows, list) else []


def _redacted_cron_jobs(text: str, whole: str, redact: Callable[[str], str]) -> str:
    """*whole*, the cron ``jobs.json`` *text* redacted in one pass, when it is still JSON with every job, every
    occurrence and every field of them in it, and no private key is split over several of them. Else *text* with each
    of them redacted by itself: the redactor keeps the syntax of a document only up to a size, which a store with its
    occurrences can pass, and the mask of a secret that is split over several jobs takes those between its ends out of
    the file. Raises ValueError when that cannot be done, and for a private key that is split over the texts of one
    job or occurrence."""
    from cron.occurrence_store import SNAPSHOT_KEY

    try:
        doc = json.loads(text)
    except ValueError:
        return whole
    if (entries := _cron_entries(doc)) is None:
        return whole
    jobs, rows = entries
    columns = doc[SNAPSHOT_KEY].get("columns") or [] if rows else []
    job_names = [f"job {job.get('id', n) if isinstance(job, dict) else n}" for n, job in enumerate(jobs, 1)]
    row_names = [f"a queued run of job {row[1]}" if isinstance(row, list) and len(row) > 1 else f"queued run {n}"
                 for n, row in enumerate(rows, 1)]
    for entry, what in (*zip(jobs, job_names), *zip(rows, row_names)):
        if isinstance(entry, list) and len(entry) == len(columns):
            entry = dict(zip(columns, entry))
        if isinstance(entry, dict):
            _refuse_split_key(entry, what)
    key_ends = _with_split_key_ends([*jobs, *rows])
    try:
        if not key_ends and _kept_whole(doc, json.loads(whole)):
            return whole
    except ValueError:
        pass
    doc["jobs"] = []
    if rows:
        doc[SNAPSHOT_KEY]["rows"] = []
    jobs, rows = _mask_split_secret(jobs, rows, columns, doc, key_ends, redact)
    doc = _masked_entry(doc, "the header", redact)
    doc["jobs"] = [_masked_entry(job, what, redact) for job, what in zip(jobs, job_names)]
    if rows:
        doc[SNAPSHOT_KEY]["rows"] = [_masked_entry(row, what, redact, columns) for row, what in zip(rows, row_names)]
    return json.dumps(doc, indent=2)


def _refuse_unreadable_occurrences(text: str, redacted: str) -> None:
    """ValueError when the import would refuse the occurrences in *redacted*, a store's ``jobs.json`` *text* with its
    secrets masked. It names the jobs whose masks did that: one mask can make the ids of two jobs the same."""
    from cron.occurrence_store import SNAPSHOT_KEY, SnapshotRefused, read_snapshot

    try:
        doc, left = json.loads(text), json.loads(redacted)
    except ValueError:
        return  # not JSON before the masks either
    if _cron_entries(doc) is None or SNAPSHOT_KEY not in doc:
        return
    try:
        rows, _ = read_snapshot(doc[SNAPSHOT_KEY], doc["jobs"])
    except SnapshotRefused as exc:
        raise ValueError(f"refusing export: cron/jobs.json could not be imported: {exc}") from exc
    try:
        read_snapshot(left[SNAPSHOT_KEY], left["jobs"])
    except SnapshotRefused as exc:
        names = [str(job["id"]) for job, masked in zip(doc["jobs"], left["jobs"])
                 if isinstance(job, dict) and job.get("id") != masked.get("id")]
        prompt = doc[SNAPSHOT_KEY]["columns"].index("prompt")  # any text will do there
        names += [row.job_id for row, was, now in zip(rows, doc[SNAPSHOT_KEY]["rows"], left[SNAPSHOT_KEY]["rows"])
                  if was[:prompt] + was[prompt + 1:] != now[:prompt] + now[prompt + 1:]]
        raise ValueError(f"refusing export: with its secrets masked, cron/jobs.json could not be imported: {exc}; masked "
                         f"were fields of job(s) {', '.join(dict.fromkeys(names)) or 'unknown'}; create them again "
                         "(a new job gets a new id) and export again") from exc


def scrub_export_secrets(staged: Path, home: Path) -> None:
    """Force-redact secret-shaped strings in a staged export tree (same pass as ``hermes
    sessions export --redact``). Runs on the staged copy only; symlinks to text files are
    materialized when content changes so redaction never follows a link back into the source.
    Masked besides: the credentials of *home*, the exported profile, which need not be the running one."""
    from agent.redact import redact_sensitive_text
    from agent.redact_secret_sources import redact_secret_source_values
    from cron.store_pair import pair_home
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
        if path.name == "jobs.json" and path.parent.name == "cron":
            redacted = _redacted_cron_jobs(enveloped, redacted, redact)
            if pair_home(path.relative_to(staged).parts) is not None:  # a store: the import reads it
                _refuse_unreadable_occurrences(enveloped, redacted)
        if redacted == text:
            continue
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
    return store or has_live_connection(path) or has_database_header(path)


def _closed_wal_copy(source: Path, target: Path) -> bool:
    """Copy the bytes of a WAL-mode database that SQLite cannot open where it lies: its folder takes no new file,
    so no ``-shm`` can be made. Only when no process can be writing it: a WAL database (bytes 18 and 19 of the
    header) is written through its ``-wal`` alone, and there is none, nor a ``-journal``; and the main file is the
    same before and after the copy, so no checkpoint ran meanwhile. Any other database SQLite opens there itself,
    and one it cannot copy is refused."""
    def unwritten() -> tuple[int, int] | None:
        if (os.access(source.parent, os.W_OK) or has_live_connection(source) or process_holds_open_fd(source)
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


# A clone waits this long for a database that stays locked (a live browser's, one after the other), not the copy's 10 s.
_CLONE_LOCK_WAIT_SECONDS = 2.0


def copy_cloned_file(source: str, target: str) -> str:
    """``copytree``'s copy function for a profile clone: ``shutil.copy2``, but a SQLite database goes through the backup
    API, which a write during the copy cannot tear, and its ``-wal``, ``-shm`` and ``-journal`` are not copied beside it.
    One SQLite cannot copy (damaged, or locked for good by a running browser) is cloned as plain files with its
    sidecars, as they lie, and the log names it: it must not keep the rest of the profile from being cloned.
    ValueError for one this process itself holds open: closing a raw copy's descriptor would drop its locks in mid-write."""
    from hermes_cli.backup_sqlite import _safe_copy_db

    path, copy = Path(source), Path(target)
    if any(path.name.endswith(side) and _is_database(path.with_name(path.name.removesuffix(side)), False) for side in SQLITE_SIDECARS):
        return target  # part of that database: taken with it
    if not _is_database(path, False):
        return copy_plain_file(source, target)
    if _safe_copy_db(path, copy, timeout_seconds=_CLONE_LOCK_WAIT_SECONDS):
        shutil.copystat(source, target)
        return target
    if process_holds_open_fd(path):
        raise ValueError(f"cannot clone {source}: SQLite could not copy it (locked, or damaged), and this process has it "
                         "open, so it cannot be copied as a plain file either; try again when it is not being written")
    logger.warning("clone: %s was copied as plain files, without SQLite; if it was being written, the copy may be damaged", source)
    for side in SQLITE_SIDECARS:
        if not os.path.islink(f"{source}{side}"):  # the tree copy makes the link itself; written through, it leads anywhere
            with suppress(FileNotFoundError):
                shutil.copy2(f"{source}{side}", f"{target}{side}")
    return shutil.copy2(source, target)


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
    shutil.copytree(profile_dir, staged, symlinks=True, dirs_exist_ok=True, copy_function=copy_plain_file,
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
