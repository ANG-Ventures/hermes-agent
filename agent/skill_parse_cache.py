"""Parsed SKILL.md frontmatter, kept per file for the skills index (``agent.prompt_builder``)."""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import logging
import os
import tempfile
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Optional

from agent import skill_utils
from agent.skill_utils import (
    SKILL_PROMPT_DESC_LIMIT, _CONDITION_KEYS, _SKILL_PROMPT_DESC_LIMIT_MAX, _hermes_metadata, clip_skill_description,
    extract_skill_description, parse_frontmatter,
)
from hermes_cli.stale_modules import drop_stale_root_modules

drop_stale_root_modules()  # see agent/prompt_builder.py: before ``utils`` is bound

from utils import file_cache_version
from utils.files import file_signature

logger = logging.getLogger(__name__)

# Reuse needs a signature that changes on EVERY write. POSIX ctime does (userland cannot set it); on
# Windows st_ctime is the creation time and st_ino may be 0, so an equal-length in-place rewrite that
# restores the mtime keeps the whole signature: there every file is hashed on every scan, as before.
_CTIME_IS_CHANGE_TIME = os.name != "nt"

# Parsed SKILL.md frontmatter keyed by (absolute path, file_signature). The rendered-index LRU (``agent.prompt_builder``) is keyed by
# every render input (tools, toolsets, platform, compact/promoted sets), so each new key (a delegate_task child's
# brief, a session with a different tool set) used to re-read and YAML-parse every SKILL.md in the external dirs:
# ~1,200 files, 0.6-2.5 s of CPU per miss (t_67b52d2f). A file's frontmatter depends only on its bytes, so a stat
# signature (plus a content digest on Windows, see _CTIME_IS_CHANGE_TIME) is the whole cache key; host gates (platform/environment/apps) are still evaluated on every call.
_SKILL_PARSE_CACHE_MAX = 8192
_SKILL_PARSE_CACHE: OrderedDict[str, tuple[tuple, dict, str]] = OrderedDict()
_SKILL_PARSE_CACHE_LOCK = threading.Lock()

# The same entries persisted in <profile home>/cache/skill_parse_cache.json, so a FRESH process (a detached delegation
# child, `python -m tools.delegate_detached`) does not re-parse ~1,200 files: 22 of 23 slow subagent prompt builds
# on the Studio 12-17 were such children, 0.6-3.2 s CPU each (t_1f142f7a). Loaded once per process per file; every
# entry is still checked against the file's current stat signature. Written whole by temp file + rename with no
# lock: concurrent writers never corrupt it, the last one wins, and an entry it lacks is parsed again.
# Under cache/ so a profile export never carries it (t_8b2b7312): it holds absolute paths of skills outside the profile.
_SKILL_PARSE_DISK_VERSION = 1
_SKILL_PARSE_DISK: dict[str, dict[str, tuple[tuple, dict, str]]] = {}
_SKILL_PARSE_DISK_NEW: dict[str, dict[str, tuple[tuple, dict, str]]] = {}  # parsed here, not yet written
_SKILL_PARSE_DISK_LOCK = threading.Lock()
# Bound by build_skills_system_prompt to the profile's cache file; None (any other caller) means memory only.
_SKILL_PARSE_DISK_TARGET: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "skill_parse_disk_target", default=None)


def _skill_parser_fingerprint() -> list:
    """Stat signatures of the parsing code: a deploy that changes how frontmatter parses voids the file."""
    return [list(file_signature(os.stat(skill_utils.__file__))), list(file_signature(os.stat(__file__)))]


# Taken once at import: the code this process runs. Stat'ing at write time would stamp an old-parser process's
# entries with a newer deploy's fingerprint, and new-code processes would accept them (Prism b04b6ae2e5ed).
try:
    _SKILL_PARSER_FINGERPRINT: Optional[list] = _skill_parser_fingerprint()
except OSError:  # no source file to stat (frozen build): memory cache only
    _SKILL_PARSER_FINGERPRINT = None


def _skill_index_frontmatter(frontmatter: dict) -> dict:
    """The frontmatter keys the skills index reads (_build_snapshot_entry, the platform/environment/apps gates and
    extract_skill_conditions, the redirect_to of a folded stub); the rest is never needed after the parse, so it is
    neither kept nor persisted."""
    out = {k: frontmatter[k] for k in ("name", "platforms", "environments", "requires_apps") if k in frontmatter}
    hermes = _hermes_metadata(frontmatter)
    conditions = {k: hermes[k] for k in (*_CONDITION_KEYS, "redirect_to") if k in hermes}
    if conditions:
        out["metadata"] = {"hermes": conditions}
    return out


def _read_skill_parse_disk(path: str) -> dict[str, tuple[tuple, dict, str]]:
    """Entries of the cache file at *path*; {} when it is missing, corrupt, another version or another parser."""
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        if (_SKILL_PARSER_FINGERPRINT is None or not isinstance(data, dict)
                or data.get("version") != _SKILL_PARSE_DISK_VERSION or data.get("parser") != _SKILL_PARSER_FINGERPRINT):
            return {}
        out = {}
        for key, val in (data.get("entries") or {}).items():
            if (isinstance(val, list) and len(val) == 3 and isinstance(val[0], list) and isinstance(val[1], dict)
                    and isinstance(val[2], str)):
                out[key] = (tuple(val[0]), val[1], val[2])
        return out
    except Exception as e:
        logger.debug("skill parse cache file %s unusable: %s", path, e)
        return {}


def _skill_parse_disk_entries(path: str) -> dict[str, tuple[tuple, dict, str]]:
    with _SKILL_PARSE_DISK_LOCK:
        entries = _SKILL_PARSE_DISK.get(path)
        if entries is None:
            entries = _SKILL_PARSE_DISK[path] = _read_skill_parse_disk(path)
            # The file's pre-t_8b2b7312 home was the profile root, where exports picked it up.
            with contextlib.suppress(OSError):
                os.unlink(os.path.join(os.path.dirname(os.path.dirname(path)), ".skill_parse_cache.json"))
        return entries


def _flush_skill_parse_disk(path: str) -> None:
    """Merge this process's new entries into the file at *path* (best-effort, never raises)."""
    with _SKILL_PARSE_DISK_LOCK:
        mine = _SKILL_PARSE_DISK_NEW.pop(path, None)
    if not mine or _SKILL_PARSER_FINGERPRINT is None:
        return
    try:
        merged = _read_skill_parse_disk(path)  # what is there now, including other processes' writes
        merged.update(mine)
        keys = list(merged)[-_SKILL_PARSE_CACHE_MAX:]
        payload = json.dumps({
            "version": _SKILL_PARSE_DISK_VERSION, "parser": _SKILL_PARSER_FINGERPRINT,
            "entries": {k: [list(merged[k][0]), merged[k][1], merged[k][2]] for k in keys},
        })
        # A bare os.replace swaps the directory entry itself: a symlink at *path* is replaced, never written through
        # (atomic_json_write follows it into its target, which could be any profile file).
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".skill_parse_cache.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    except Exception as e:
        logger.debug("Could not write skill parse cache %s: %s", path, e)


def _index_description(description: str, limit: Optional[int] = None) -> str:
    """*description* at the active profile's index width. The caches hold it at the widest one, so a changed
    ``skills.index_desc_limit`` (or another profile's) never gets text clipped for a different width."""
    return description if len(description) <= SKILL_PROMPT_DESC_LIMIT else clip_skill_description(description, limit)


def _parse_skill_frontmatter_cached(
    skill_file: Path, prepared: Optional[tuple[bytes, dict]] = None, signature: Optional[tuple] = None,
    limit: Optional[int] = None,
) -> tuple[dict, str]:
    """(index frontmatter, description) of *skill_file*, reused while its stat signature is unchanged. The
    frontmatter holds only the keys the skills index reads (_skill_index_frontmatter). Callers must treat the
    returned frontmatter as read-only (it is shared across builds). *prepared* is the boot warm-up's
    ``(content digest, header)`` for the file (warm_skill_headers): it saves the YAML parse on a cache miss.
    *signature*: the file's, when the caller's folder walk already took it; it saves the stat."""
    sig = None
    # Absolute but NOT normalised: abspath() would collapse "link/.." lexically while the kernel follows the
    # symlink first, so the key could name another profile's file. The same string is stat'ed and read.
    key = os.fspath(skill_file)
    if not os.path.isabs(key):
        key = os.path.join(os.getcwd(), key)
    skill_file = Path(key)
    try:
        # Without a change time (Windows) an in-place rewrite can keep the whole stat signature: key on content.
        sig = ((signature or file_signature(os.stat(key))) if _CTIME_IS_CHANGE_TIME
               else file_cache_version(key, os.stat(key), always_digest=True))
        with _SKILL_PARSE_CACHE_LOCK:
            hit = _SKILL_PARSE_CACHE.get(key)
            if hit is not None and hit[0] == sig:
                _SKILL_PARSE_CACHE.move_to_end(key)
                return hit[1], _index_description(hit[2], limit)
        disk_path = _SKILL_PARSE_DISK_TARGET.get()
        if disk_path is not None:
            # Served from this profile's file only, never promoted into the process-wide cache: another profile
            # that shares the skill dir must not get an entry it did not parse or read from its own file.
            hit = _skill_parse_disk_entries(disk_path).get(key)
            if hit is not None and hit[0] == sig:
                return hit[1], _index_description(hit[2], limit)
    except Exception as e:  # cache trouble never blocks the direct parse
        logger.debug("skill parse cache lookup failed for %s: %s", skill_file, e)
        sig = None
    raw = skill_file.read_text(encoding="utf-8-sig")
    if prepared is not None and prepared[0] == hashlib.sha256(raw.encode()).digest():
        frontmatter = prepared[1]
    else:
        frontmatter, _ = parse_frontmatter(raw)
    description = extract_skill_description(frontmatter, limit=_SKILL_PROMPT_DESC_LIMIT_MAX)
    frontmatter = _skill_index_frontmatter(frontmatter)
    if sig is not None:
        try:
            _store_skill_parse(key, (sig, frontmatter, description), _SKILL_PARSE_DISK_TARGET.get())
        except Exception as e:
            logger.debug("skill parse cache store failed for %s: %s", skill_file, e)
    return frontmatter, _index_description(description, limit)


def _store_skill_parse(key: str, entry: tuple[tuple, dict, str], disk_path: Optional[str]) -> None:
    with _SKILL_PARSE_CACHE_LOCK:
        _SKILL_PARSE_CACHE[key] = entry
        _SKILL_PARSE_CACHE.move_to_end(key)
        while len(_SKILL_PARSE_CACHE) > _SKILL_PARSE_CACHE_MAX:
            _SKILL_PARSE_CACHE.popitem(last=False)
    # Persist only what JSON gives back unchanged (a YAML date or set would not): those files stay parsed per process.
    if disk_path is not None and json.loads(json.dumps(entry[1])) == entry[1]:
        with _SKILL_PARSE_DISK_LOCK:
            _SKILL_PARSE_DISK_NEW.setdefault(disk_path, {})[key] = entry


def known_skill_parse(key: str, disk_path: str) -> Optional[tuple[tuple, dict, str]]:
    """The (signature, index frontmatter, description) held for the file *key*, which may have changed since."""
    with _SKILL_PARSE_CACHE_LOCK:
        hit = _SKILL_PARSE_CACHE.get(key)
    return hit if hit is not None else _skill_parse_disk_entries(disk_path).get(key)
