"""What a profile export stages and scrubs from its staged copy, and the saved-gateways stores profiles never carry.

Split out of :mod:`hermes_cli.profiles` (its facade over the clone/export paths).
"""
from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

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


def scrub_export_secrets(staged: Path) -> None:
    """Force-redact secret-shaped strings in a staged export tree (same pass as ``hermes
    sessions export --redact``). Runs on the staged copy only; symlinks to text files are
    materialized when content changes so redaction never follows a link back into the source."""
    from agent.redact import redact_sensitive_text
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
        redacted = redact_sensitive_text(_mask_secret_envelopes(text), force=True)
        if redacted == text:
            continue
        if is_link:
            path.unlink()
        path.write_text(redacted, encoding="utf-8")


def stage_export_tree(profile_dir: Path, staged: Path, ignore) -> None:
    """Copy a profile to ``staged`` for an archive, links kept, without what ``ignore`` names: byte for byte, as
    before session files. The staged ``state.db`` is then asked once which sessions it says are in files of their
    own. None (every profile with no session in a file), or a copy that cannot be read that far (a rollback journal
    to play back, a folder that takes no ``-shm``): the staged tree is left as it is, with every file under
    ``sessions/``. Some: ``state.db`` is copied anew with the backup API in a folder of its own and brought to hold
    what the files it names hold (``backup_restore.whole_store_copy``, which only reads the profile); that copy
    takes the place of the staged one, and the files folded into it are taken out of the staged tree. Every other
    file there stays. ValueError when the copy cannot be made whole: an archive whose ``state.db`` names a session's
    file it does not hold is not written."""
    from persistence.core.admin import AdminUnsupported
    from persistence.core.errors import CopyNotWhole, PersistenceError
    from persistence_assembly import open_store_admin
    from hermes_cli.backup_restore import copy_out_run, whole_store_copy  # heavy: not at CLI start

    source, copy = profile_dir / "state.db", staged / "state.db"
    if (source.is_symlink() and "state.db" not in ignore(str(profile_dir), ["state.db"])
            and not source.resolve().is_relative_to(profile_dir.resolve())):
        # Refused, not written incomplete: the archive would hold the link and not the store, and
        # ``import_profile`` refuses a whole archive that has a link out of it, so nothing in it could be used.
        raise ValueError(f"refusing export: {source} is a symbolic link to {os.readlink(source)}, outside the "
                         "profile, so the archive would hold the link and not the conversations; put the store "
                         "itself at that place and run the export again")
    shutil.copytree(profile_dir, staged, symlinks=True, ignore=ignore)
    if not copy.is_file() or copy.is_symlink():  # a link is archived as a link, with the files its store names
        return
    admin = open_store_admin(copy, read_only=False, provider="sqlite")  # reads no configuration
    if isinstance(admin, AdminUnsupported):
        return
    try:
        admin.make_whole(lambda session_id, dest: False)  # fetches nothing: only asks whether the copy names any
        return
    except (PersistenceError, OSError) as exc:
        if not isinstance(exc, CopyNotWhole) or exc.reason == "unread":
            return

    def fresh_copy(dst: Path) -> bool:
        live = open_store_admin(source)
        return not isinstance(live, AdminUnsupported) and live.backup_to(dst)

    own = staged.with_name(f".{staged.name}.state")  # make_whole fetches beside the copy: not among the staged files
    own.mkdir()
    try:
        with copy_out_run() as folded:
            if not whole_store_copy(fresh_copy, source, own / "state.db"):
                raise ValueError(f"refusing export: the copy of {source} does not hold every message of the "
                                 "sessions that are in files of their own (the reason is printed above)")
            for side in ("", "-wal", "-shm", "-journal"):
                copy.with_name(copy.name + side).unlink(missing_ok=True)
            shutil.move(own / "state.db", copy)
            for shard in (staged / "sessions").glob("[0-9a-f][0-9a-f]"):
                for name in (f"{session_id}.db{side}" for _home, session_id in folded for side in ("", "-wal", "-shm", "-journal")):
                    (shard / name).unlink(missing_ok=True)
    finally:
        shutil.rmtree(own, ignore_errors=True)
