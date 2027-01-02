"""What a board's dispatcher reads that only the board's first home writes (t_91a5a276).

``hermes kanban coordinator move`` carries the boards and their attachments. The dispatcher places cards by more
than those, and the jobs that write the rest stay on the computer the board was first on (the Studio):

    fleet/fleet-roles.json               each pool host's roles               fleet-host, on a change
    state/fleet-roles-runtime.json       each pool host's state (drained?)    fleet-host / fleet-pause, on a change
    var/placement/host-inventory.json    cores and threads as discovered      placement-collector, each collection
    state/loop-host-readiness.txt        the pool hosts that run a loop       loop-host-readiness, about every 9 min
    state/fleet-pause/<host>/manifest.json, state/fwa/holds/<host>/*.json    the holds on a host, as fleet-pause writes them
    profiles/<worker>/                   what a loop is sent of a profile     the operator

They keep one writer. The first home sends them to the board's home: once in the move, before the new home is asked
whether it is fit, and then from its gateway on every dispatcher tick, over the route its own pointer names
(:func:`feed`, ``kanban_coordinator.READERS["home-files"]``). Only what changed is sent; every answered tick is the
proof that the rest still equals the first home's (:func:`take` stamps it in ``kanban/home-files.json``).

A home the board moved to places cards only while that stamp is fresh (:func:`fault`): without one, with a unit it
still waits for, or :data:`STALE_S` after the last, its pool reads as refused, the tick line and ``hermes kanban
coordinator status`` say why, and no card is placed. The same holds while such a home would book its placements
anywhere but in the allocator (``kanban.placement.allocd`` not ``on``): its own ledger files are read by nobody.

A profile is sent as a loop is sent it (``kanban_loop_stub.home_tar``) with its ``config.yaml`` and ``.env``, both
without their messaging-channel settings (``profile_channels``, as ``profile create --clone``): the home's gateway
must never answer as the first home's bots. Its memory settings go whole, for the key a loop is sent from them.
``auth.json`` is never sent (a copied login forks its grant). A profile directory the home made itself is not
written over, nor is a file it made in a directory that was sent. The ``default`` profile is the home's own root and is never sent.

What the home holds of a profile is the first home's only where the last send wrote it: ``.carried-files`` lists each
file with its digest. A file is taken back (the first home dropped it, or the whole profile) only when it is still
that file: one changed or made on the home, a link, and anything behind a link stay. In a move the files wait in
the move's staging directory (:func:`stage`) and are written when the home takes the board; a refused move removes
them, so it leaves no copy and no ``.env`` on the computer that did not become the home.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import logging
import os
import re
import shutil
import socket
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Optional

from hermes_cli.fleet_placement import roles_runtime

logger = logging.getLogger(__name__)

ROLES_STATE = "state/" + roles_runtime.STATE_NAME
FILES = ("fleet/fleet-roles.json", "var/placement/host-inventory.json", "state/loop-host-readiness.txt", ROLES_STATE)
HOLDS = ("state/fleet-pause/*/manifest.json", "state/fwa/holds/*/*.json")       # what kanban_pause_hold reads
_HOLD = re.compile(r"state/(?:fleet-pause/(?!\.)[^/]+/manifest|fwa/holds/(?!\.)[^/]+/(?!\.)[^/]+)\.json")
STAMP = "home-files.json"           # <root>/kanban/: what this home was sent, and when it was last confirmed
SENT = "home-files-sent.json"       # <root>/kanban/: this computer's last send to the board's home
STALE_S = 300.0                     # a home not confirmed for this long places nothing
STAGED = "home-files.json"          # in a move's staging directory: what the first home sent, until the board is taken
PROFILES_EVERY_S = 600.0            # a profile is read again this often; the files are read every tick
MARK = ".carried-from"              # in a profile directory this module wrote: the computer it came from
SENT_FILES = ".carried-files"       # there too: ``{file: sha256}`` of what the last send wrote
RETIRED = ".carried-retired"        # there too: the first home no longer sends this profile, so no card goes to it here
_PROFILE = "profile:"
_PROFILE_TEXT = ("config.yaml", ".env")

_feeding = threading.Lock()
_profiles_read: tuple[float, dict] = (float("-inf"), {})
_home_has: dict = {}                # unit -> the digest the home confirmed, as this process last heard
_said = ""                          # the last thing :func:`feed` logged about the home


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _profile_dir(name: str) -> Path:
    from hermes_cli.profiles import get_profile_dir
    return Path(get_profile_dir(name))


def _worker_profiles(root: Path) -> list[str]:
    """The profiles a pool host of this home's pool serves, that exist here."""
    from hermes_cli import kanban_worker_pool as kwp
    from hermes_cli.profiles import profile_exists
    pool = kwp.read_pool(root / "fleet")
    if pool.refused:        # no proof that a profile is gone: the send fails, and the home retires none
        raise OSError("; ".join(pool.warnings) or f"the pool is refused ({pool.refused})")
    return sorted(n for n in pool.profiles if n != "default" and profile_exists(n))


def _profile_unit(home: Path) -> dict:
    """One profile as a loop is sent it, with the two texts the dispatcher itself reads."""
    from hermes_cli.kanban_loop_stub import MEMORY, _memory_settings, home_tar
    from hermes_cli.profile_channels import strip_channel_settings
    with tempfile.TemporaryDirectory(prefix="kanban-home-files-") as tmp:
        for name in _PROFILE_TEXT:
            if (home / name).is_file():
                shutil.copy2(home / name, Path(tmp) / name)
        strip_channel_settings(Path(tmp), include_state=False, source_dir=home)
        texts = {name: base64.b64encode((Path(tmp) / name).read_bytes()).decode()
                 for name in _PROFILE_TEXT if (Path(tmp) / name).is_file()}
    if _memory_settings(home) is not None:      # whole: the loop is sent the store's key from it (``memory_env``)
        texts[MEMORY] = base64.b64encode((home / MEMORY).read_bytes()).decode()
    packed = home_tar(home)
    with tarfile.open(fileobj=io.BytesIO(packed), mode="r:gz") as tar:      # the gzip bytes carry the time it was made
        members = sorted((m.name, _sha(fh.read())) for m in tar if m.isfile() for fh in [tar.extractfile(m)] if fh)
    digest = _sha(json.dumps([sorted(texts.items()), members]).encode())
    return {"digest": digest, "texts": texts, "tar": base64.b64encode(packed).decode()}


def _units(root: Path, *, profiles: bool) -> dict:
    """``{unit: {"digest", ...content}}`` of this computer; a file that is not here has digest None."""
    global _profiles_read
    units: dict[str, dict] = {}
    for rel in FILES:
        try:
            data = (root / rel).read_bytes()
        except FileNotFoundError:       # any other failure to read is no proof that the file is gone: the send fails
            units[rel] = {"digest": None}
            continue
        units[rel] = {"digest": _sha(data), "b64": base64.b64encode(data).decode()}
    for path in (p for pattern in HOLDS for p in sorted(root.glob(pattern))):
        with contextlib.suppress(FileNotFoundError):        # lifted just now
            if _HOLD.fullmatch(rel := path.relative_to(root).as_posix()):
                data = path.read_bytes()
                units[rel] = {"digest": _sha(data), "b64": base64.b64encode(data).decode()}
    read_at, read = _profiles_read
    if profiles or time.monotonic() - read_at >= PROFILES_EVERY_S:
        read = {_PROFILE + name: _profile_unit(_profile_dir(name)) for name in _worker_profiles(root)}
        _profiles_read = (time.monotonic(), read)
    return {**units, **read}


def bundle(root: Path, have: Optional[dict] = None) -> dict:
    """What :func:`take` reads: every unit's digest, and the content of those ``have`` (the home's digests) lacks.
    ``have`` None reads the profiles again and sends everything."""
    units = _units(root, profiles=have is None)
    have = have or {}
    return {"from": socket.gethostname(), "digests": {unit: u["digest"] for unit, u in units.items()},
            "content": {unit: {k: v for k, v in u.items() if k != "digest"} for unit, u in units.items()
                        if u["digest"] is not None and have.get(unit) != u["digest"]}}


# -- the board's home ---------------------------------------------------------------------------------------------

def _write(path: Path, data: bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def _sent_files(sent: dict) -> dict:
    """``{name: (bytes, mode)}`` of one sent profile: the files of its tar and its texts."""
    from hermes_cli.kanban_loop_stub import MEMORY
    files: dict[str, tuple] = {}
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(sent["tar"])), mode="r:gz") as tar:
        for member in tar:
            fh = tar.extractfile(member) if member.isfile() else None
            if fh is not None and member.name not in (*_PROFILE_TEXT, MEMORY):
                files[member.name] = (fh.read(), member.mode & 0o755 | 0o600)   # never wider than the first home's
    for text in (*_PROFILE_TEXT, MEMORY):
        if text in sent["texts"]:
            files[text] = (base64.b64decode(sent["texts"][text]), 0o600)
    return files


def _behind_a_link(home: Path, name: str) -> str:
    """Why the file ``name`` of the profile directory ``home`` is neither written nor taken back, or "": it is not
    a path below ``home``, or it or a directory on the way is a link (a link was made on this computer)."""
    parts = Path(name).parts
    if not parts or Path(name).is_absolute() or ".." in parts:
        return f"{name!r} is not a path below {home}"
    path = home
    for part in parts:
        path = path / part
        if path.is_symlink():
            return f"{path} is a link on this computer; nothing is written or removed there or behind it"
    return ""


def _still_sent(home: Path, name: str, digest: str) -> bool:
    """Whether ``name`` is still the file the first home sent: a regular file, not a link, with that content."""
    path = home / name
    try:
        return (not _behind_a_link(home, name) and not path.is_symlink() and path.is_file()
                and _sha(path.read_bytes()) == digest)
    except OSError:
        return False


def _in_the_way(home: Path, name: str, gone: dict) -> str:
    """Why ``name`` cannot be written, or "": a file of this computer where a directory is needed, or a directory
    with files of this computer where the file goes. What the first home sent before and dropped (``gone``) is
    taken back first and is in nobody's way."""
    path = home
    for part in Path(name).parts[:-1]:
        path = path / part
        if path.exists() and not path.is_dir() and not _still_sent(home, str(path.relative_to(home)), gone.get(
                str(path.relative_to(home)), "")):
            return f"{path} is a file of this computer where the first home has a directory"
    target = home / name
    if target.is_dir() and not target.is_symlink():
        own = [f for f in target.rglob("*") if f.is_symlink() or not f.is_dir()
               if not _still_sent(home, str(f.relative_to(home)), gone.get(str(f.relative_to(home)), ""))]
        if own:
            return f"{target} is a directory with files of this computer ({own[0].name}) where the first home has a file"
    return ""


def _own_file(home: Path, name: str, before: dict) -> str:
    """Why ``name`` is not written, or "": a file is there that no send wrote (``before``), so this computer made it."""
    if name in before or not (home / name).is_file():
        return ""
    return f"{home / name} is a file this computer made itself; it is not written over. Move it away"


def _left(home: Path, names: dict) -> dict:
    """Those of ``names`` still in ``home``: sent once and changed here since, so not taken back. They stay on the
    list, and the first home may send that name again."""
    return {n: d for n, d in names.items() if (home / n).is_file()}


def _take_profile(root: Path, name: str, sent: dict, sender: str, *, dry: bool = False) -> str:
    """Write one sent profile under ``root``; returns why it was not written, or "". ``dry``: only the answer."""
    home = root / "profiles" / _profile_dir(name).name      # the name as a checked profile id, under this home
    if home.is_symlink() or (home.exists() and not (home / MARK).is_file()):
        return f"{home} is a profile of this computer's own (no {MARK}); it is not written over"
    try:
        files = _sent_files(sent)
        before = _carried(home)
        gone = {n: d for n, d in before.items() if n not in files}
        why = next(filter(None, (_behind_a_link(home, n) or _in_the_way(home, n, gone) or _own_file(home, n, before)
                                 for n in files)), "")
        if why or dry:
            return why
        if not home.exists():       # with its mark, or not at all: a directory without one reads as this computer's own
            made = home.with_name(f".{home.name}.carried")
            _write(made / MARK, (sender + "\n").encode())
            os.rename(made, home)
        new = {n: _sha(data) for n, (data, _mode) in sorted(files.items())}
        # the list first: a send that dies half way finds its own files again, and takes none of them for this computer's
        _write(home / SENT_FILES, json.dumps({**before, **new}).encode())
        _take_back(home, gone)      # the first home no longer has them: a loop sent from here must not get them
        for n, (data, mode) in files.items():
            _write(home / n, data, mode)
        _write(home / SENT_FILES, json.dumps({**_left(home, gone), **new}).encode())
        (home / RETIRED).unlink(missing_ok=True)
    except (OSError, tarfile.TarError) as exc:
        return f"{home}: {type(exc).__name__}: {exc}"
    return ""


def _carried(home: Path) -> dict:
    """``{file: sha256}`` of what the last send wrote into the profile directory ``home``."""
    try:
        names = json.loads((home / SENT_FILES).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return {n: d for n, d in names.items() if isinstance(n, str) and isinstance(d, str)} if isinstance(names, dict) else {}


def _take_back(home: Path, names: dict) -> None:
    """Remove from ``home`` the files of ``names`` (``{file: sha256}``) that are still what the first home sent,
    and the directories that leaves empty. A file changed or made here, a link, and what a link leads to stay."""
    for name, digest in names.items():
        if not _still_sent(home, name, digest):
            continue
        (home / name).unlink()
        for folder in (home / name).parents:
            if folder == home or folder.is_symlink() or any(folder.iterdir()):
                break
            folder.rmdir()


def _retire_profile(root: Path, name: str) -> None:
    """The first home no longer sends this profile: take back what it sent, so this home's pool does not offer it
    (a pool profile is a directory with a ``config.yaml``). What this computer put there itself stays, a changed
    ``config.yaml`` too, so the directory is marked :data:`RETIRED` for the pool. The mark stays: the directory is still one this module wrote, and the profile is taken again when it is sent again."""
    home = root / "profiles" / _profile_dir(name).name
    if (home / MARK).is_file() and not home.is_symlink():
        _take_back(home, _carried(home))
        _write(home / RETIRED, b"")         # whatever is left here: a changed `.env` alone makes a profile too
        _write(home / SENT_FILES, json.dumps(_left(home, _carried(home))).encode())


def retired(home: Path) -> bool:
    """Whether the profile directory ``home`` is one the first home sent once and no longer sends."""
    return (home / RETIRED).is_file() and (home / MARK).is_file()


def retired_names(profiles_dir: Path) -> set[str]:
    """The profiles below ``profiles_dir`` that are :func:`retired`, in lower case as the pool's deny-list is."""
    return {mark.parent.name.lower() for mark in Path(profiles_dir).glob(f"*/{RETIRED}") if retired(mark.parent)}


def give_back(root: Path, *, keep: bool = False) -> list[str]:
    """The board left this home: take back every profile the first home sent, so none of its ``.env`` stays on a
    computer that is no longer the board's home. Returns each ``.env`` that is still there: changed on this
    computer, so it was not removed. ``keep``: remove nothing, only name them."""
    homes = [mark.parent for mark in sorted((root / "profiles").glob(f"*/{MARK}")) if not mark.parent.is_symlink()]
    for home in () if keep else homes:
        _retire_profile(root, home.name)
    stamp = {} if keep else read_stamp(root)
    if any(unit.startswith(_PROFILE) for unit in stamp.get("units") or {}):
        stamp["units"] = {unit: d for unit, d in stamp["units"].items() if not unit.startswith(_PROFILE)}
        _write(root / "kanban" / STAMP, (json.dumps(stamp, indent=2) + "\n").encode())
    return [str(home / ".env") for home in homes if (home / ".env").is_file()]


def _pool_rows(root: Path, sent: dict) -> dict:
    """``{host: row}`` as this home's pool would read them once ``sent`` is written: the state file over the tracked
    roles, without the rows it drops. ValueError when it would refuse the files."""
    from hermes_cli import kanban_worker_pool as kwp
    texts = {unit: base64.b64decode(sent["content"][unit]["b64"])
             for unit in (FILES[0], ROLES_STATE) if unit in sent["content"]}
    if FILES[0] not in texts and (root / FILES[0]).is_file():
        here = (root / FILES[0]).read_bytes()
        if _sha(here) == sent["digests"].get(FILES[0]):     # changed on this home, it says nothing of the first one
            texts[FILES[0]] = here
    with tempfile.TemporaryDirectory(prefix="kanban-home-files-") as tmp:
        for unit, data in texts.items():
            _write(Path(tmp) / unit, data)
        try:
            tracked = json.loads(texts.get(FILES[0], b'{"schema": 1, "hosts": {}}').decode("utf-8-sig"))
            doc = roles_runtime.overlay(Path(tmp) / FILES[0], tracked)
            kwp.parse_roles({**doc, "hosts": {}})
        except ValueError as exc:
            raise ValueError(f"the first home's file is damaged: {str(exc).replace(tmp + os.sep, '')}") from None
    rows = {}           # a host in the state file alone has no tracked row to judge its record by: it proves nothing
    no_word = getattr(doc, "unknown", {})       # these read as draining, but nobody there ordered a drain
    for host, row in doc["hosts"].items():
        if host in no_word:
            continue
        try:
            kwp.parse_roles({**doc, "hosts": {host: row}})
        except kwp.PoolError:
            continue
        rows[host] = row
    return rows


def _drops_a_drain(root: Path, sent: dict) -> str:
    """Why this home's drain state (``ROLES_STATE``) is neither replaced nor removed, or "": it holds a drain that no
    send wrote and that the pool would not read from the first home's files. With the mirror off it is the only copy of that record."""
    path, digest, content = root / ROLES_STATE, sent["digests"].get(ROLES_STATE), sent["content"].get(ROLES_STATE)
    if ROLES_STATE not in sent["digests"] or (digest is not None and content is None):
        return ""                       # nothing would be written
    try:
        if _sha(path.read_bytes()) in (digest, (read_stamp(root).get("units") or {}).get(ROLES_STATE)):
            return ""                   # still what the first home sent
        own = (roles_runtime.read_state(root / FILES[0]) or {"hosts": {}})["hosts"]
        drained = {h: r for h, r in own.items() if r.get("state") != "active"}      # [], null or none: a drain too
        theirs = _pool_rows(root, sent) if drained else {}
        lost = sorted(h for h, r in drained.items() for t in [theirs.get(h) or {}]
                      if (t.get("state") or "active") == "active" and roles_runtime._pick(r, t, False) == r)
    except FileNotFoundError:
        return ""
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return f"{path} cannot be compared with what was sent, so it is not written over: {type(exc).__name__}: {exc}"
    named = [h if own[h].get("state") == "draining" else f"{h} (its state is {own[h].get('state')!r})" for h in lost]
    return (f"{path} has a drain of {', '.join(named)} that the first home does not know; it is not written over. Drain "
            "the host on the first home as well, or move this file away") if lost else ""


@contextlib.contextmanager
def _roles_state_lock(root: Path) -> Iterator[None]:
    """The lock that every writer of ``ROLES_STATE`` holds (hermes-home ``roles_runtime.store``: a drain, a resume)."""
    path = roles_runtime.state_path(root / FILES[0]).with_suffix(".lock")
    try:
        import fcntl
    except ImportError:                 # native Windows: no fleet-host runs there
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)                    # releases it


def _own_hold(root: Path, unit: str, sent: dict) -> str:
    """Why the hold ``unit`` is not written over, or "": the file there is not what the last send wrote, so it was made or
    changed here."""
    path = root / unit
    if not _HOLD.fullmatch(unit) or unit not in sent["content"] or not path.is_file() \
            or _sha(path.read_bytes()) in (sent["digests"][unit], (read_stamp(root).get("units") or {}).get(unit)):
        return ""
    return f"{path} is a hold made or changed on this computer; it is not written over. Lift it here, or move the file away"


def _lift_holds(root: Path, held: dict, now: dict) -> None:
    """Remove the holds of ``held`` that the first home no longer has (``now``: its units); one changed here stays."""
    for unit in (u for u in held if u not in now and _HOLD.fullmatch(u)):
        with contextlib.suppress(FileNotFoundError):
            if _sha((root / unit).read_bytes()) == held[unit]:
                (root / unit).unlink()


def _take_file(root: Path, unit: str, sent: dict, held: dict) -> str:
    """Write or remove one of :data:`FILES`, or a hold, as it was sent; returns why not, or "". The drain state is judged and
    written under its lock, so a drain made meanwhile is either seen here or written after this."""
    path, digest, content = root / unit, sent["digests"][unit], sent["content"].get(unit)
    with _roles_state_lock(root) if unit == ROLES_STATE else contextlib.nullcontext():
        kept = _drops_a_drain(root, sent) if unit == ROLES_STATE else _own_hold(root, unit, sent)
        if kept:
            return kept
        if digest is None:
            path.unlink(missing_ok=True)        # the first home has none: an old copy is not its answer
        elif content is not None:
            _write(path, base64.b64decode(content["b64"]))
        elif held.get(unit) != digest:
            return "not sent"
        elif not path.is_file():
            del held[unit]                      # so the next send brings it again
            return "it was sent before and is gone from this computer"
    return ""


def check(root: Path, sent: dict) -> dict:
    """What :func:`take` would not write of ``sent`` on this home, with why; nothing is written."""
    files = {unit: f"{root / unit} is a directory where the first home has a file" for unit in sent["digests"]
             if (unit in FILES or _HOLD.fullmatch(unit)) and (root / unit).is_dir()}
    holds = {unit: _own_hold(root, unit, sent) for unit in sent["digests"]}
    profiles = {unit: _take_profile(root, unit[len(_PROFILE):], content, "", dry=True)
                for unit, content in sent["content"].items() if unit.startswith(_PROFILE)}
    return {unit: why for unit, why in {**holds, ROLES_STATE: _drops_a_drain(root, sent), **profiles, **files}.items() if why}


def staged_path(root: Path, token: str) -> Path:
    if not token or Path(token).name != token:
        raise ValueError(f"{token!r} is not a move's token")
    return root / "kanban" / "coordinator-move" / f"in-{token}" / STAGED


def stage(root: Path, token: str, sent: dict) -> dict:
    """On the computer a move would make the board's home: keep ``sent`` in the move's staging directory, readable
    by this user only (it holds each profile's ``.env``). Nothing of this computer is written over or removed: that
    is :func:`take`, when the board is taken. ``want``: what :func:`take` would then refuse."""
    path = staged_path(root, token)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    _write(path, json.dumps(sent).encode(), 0o600)
    return {"units": {}, "want": check(root, sent)}


def staged(root: Path, token: str) -> Optional[dict]:
    """What the move ``token`` staged here, or None."""
    try:
        return json.loads(staged_path(root, token).read_text(encoding="utf-8-sig")) if token else None
    except FileNotFoundError:
        return None


def take(root: Path, sent: dict, *, at: Optional[float] = None) -> dict:
    """On the board's home (or the computer about to be it): write what was sent and stamp what is confirmed.
    ``want``: the units this home lacks and was not sent, with why; the sender sends them with its next call.
    ``at``: when ``sent`` was read on the first home, for what waited in a move's staging directory (default: now)."""
    stamp = read_stamp(root)
    held, want = dict(stamp.get("units") or {}), {}
    for unit, digest in sent["digests"].items():
        content = sent["content"].get(unit)
        if unit in FILES or _HOLD.fullmatch(unit):
            why = _take_file(root, unit, sent, held)
        elif digest is None or not unit.startswith(_PROFILE):
            continue
        elif content is None:
            why = "" if held.get(unit) == digest else "not sent"
        else:
            why = _take_profile(root, unit[len(_PROFILE):], content, str(sent.get("from") or ""))
        if why:
            want[unit] = why
        else:
            held[unit] = digest
    for unit in held:
        if unit.startswith(_PROFILE) and unit not in sent["digests"]:
            _retire_profile(root, unit[len(_PROFILE):])
    _lift_holds(root, held, sent["digests"])
    held = {unit: digest for unit, digest in held.items() if sent["digests"].get(unit)}
    stamp = {"from": sent.get("from") or "", "at": time.time() if at is None else at, "units": held, "want": want}
    _write(root / "kanban" / STAMP, (json.dumps(stamp, indent=2) + "\n").encode())
    return {"units": held, "want": want}


def read_stamp(root: Path) -> dict:
    try:
        doc = json.loads((root / "kanban" / STAMP).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _books_in_allocd() -> str:
    """Why this home's placements would not be the allocator's rows, or ""."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_headroom as kh
    try:
        cfg = kb._board_home_kanban_cfg()
        mode = kh.allocd_mode(cfg)
    except (OSError, ValueError, RuntimeError) as exc:      # an unreadable config is not `on`
        return f"kanban.placement.allocd cannot be read ({type(exc).__name__}: {exc})"
    if mode != kh.ALLOCD_ON:
        return (f"kanban.placement.allocd is {mode}, so placements would be booked in this computer's own ledger "
                "files, which no other consumer reads; set it to on")
    placement = cfg.get("placement")
    if isinstance(placement, dict) and placement.get("read_signal", True) is False:
        return ("kanban.placement.read_signal is false, so a take has no host table and is booked nowhere; "
                "set it to true")
    if kh.load_table(kh.ledger_root()) is None:
        return f"{kh.table_path(kh.ledger_root())} is absent or refused, so a take has no host table and is booked nowhere"
    return ""


def _inventory_elsewhere(root: Path) -> str:
    """Why the host inventory the first home sends is not the one placement reads on this home, or ""."""
    from hermes_cli import kanban_headroom as kh
    from hermes_cli.fleet_placement import placement
    read, sent = placement.inventory_path(kh.table_path(kh.ledger_root())), root / FILES[1]
    if read is None or Path(read).resolve() == sent.resolve():
        return ""
    return (f"placement reads the host inventory at {read}, and the first home's is written to {sent}; point "
            "ALLOCATION_HOME and PLACEMENT_INVENTORY at this kanban home, or unset them")


def fault(root: Path) -> str:
    """Why the dispatcher of the kanban home ``root`` places nothing, or "" when it may: always "" on the board's
    first home and on a computer that does not have the board."""
    from hermes_cli.kanban_coordinator import guest_home
    try:
        guest = guest_home(root)
    except (OSError, ValueError):
        return ""                   # the pointer cannot be read: the dispatcher starts nothing and says so itself
    if not guest:
        return ""
    stamp = read_stamp(root)
    if not stamp:
        return f"{guest}, and it was never sent the files its dispatcher reads (kanban/{STAMP} is absent)"
    age = time.time() - float(stamp.get("at") or 0)
    sender = stamp.get("from") or "the first home"
    if stamp.get("want"):
        return (f"{guest}, and it waits for {sender} to send " +
                "; ".join(f"{unit} ({why})" for unit, why in sorted(stamp["want"].items())))
    if (stamp.get("units") or {}).get(ROLES_STATE) and not (root / ROLES_STATE).is_file():
        return f"{guest}, and {root / ROLES_STATE}, which says what hosts are drained, is gone; {sender} sends it again"
    if abs(age) > STALE_S:       # a stamp from a clock since set back is no fresher than one that old
        at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(stamp.get("at") or 0)))    # no age: one log line
        return (f"{guest}, and {sender} last confirmed the files its dispatcher reads at {at}, over "
                f"{STALE_S:.0f} s ago (kanban/{STAMP})")
    book = _books_in_allocd() or _inventory_elsewhere(root)
    return f"{guest}, and {book}" if book else ""


def taken(sent: dict) -> dict:
    """``kanban_coordinator.READERS["home-files"]``: :func:`take` on this computer's kanban home, when the board
    moved here from the sender. Any other computer a route happens to end on (a second ``--reach`` alias, a home
    with a board of its own) writes nothing."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_coordinator import guest_home, read_pointer, same_host
    root, sender = kb.kanban_home(), str(sent.get("from") or "")
    if not guest_home(root) or not same_host(read_pointer(root).origin, sender, root):
        raise RuntimeError(f"{socket.gethostname()} does not hold a board that moved here from {sender or 'the sender'}; "
                           "nothing was written")
    return take(root, sent)


def report(root: Path, pointer: Any = None, first: bool = False) -> dict:
    """For ``coordinator status``: the home's stamp with its age and fault, this computer's last send, and why a
    computer that is the one that sends, or was (``first``: the board's first home by its own record), is not
    sending."""
    from hermes_cli.kanban_coordinator import AWAY
    stamp, out = read_stamp(root), {}
    if stamp:
        out["received"] = {"from": stamp.get("from"), "age_s": round(time.time() - float(stamp.get("at") or 0), 1),
                           "units": sorted(stamp.get("units") or {}), "want": stamp.get("want") or {}}
    try:
        sent = json.loads((root / "kanban" / SENT).read_text(encoding="utf-8-sig"))
        out["sent"] = {**{k: v for k, v in sent.items() if k != "at"},
                       "age_s": round(time.time() - float(sent.get("at") or 0), 1)}
    except (OSError, ValueError):
        pass
    if pointer is not None and pointer.state == AWAY and pointer.origin:
        age = out.get("sent", {}).get("age_s")
        if feeds(pointer, root) and (age is None or age > STALE_S):
            out["sends_nothing"] = (f"this computer's gateway sends {pointer.home} the files its dispatcher reads, and "
                                    f"its last send is {'none' if age is None else f'{age:.0f} s old'}: {pointer.home} "
                                    "places no card until that gateway runs")
        elif first and not feeds(pointer, root):
            out["sends_nothing"] = (
                f"this computer was the board's first home and sends {pointer.home} nothing: " + (
                    f"its host name {socket.gethostname()} is not the board's first home {pointer.origin} by the "
                    "fleet's host registry (config/fleet-hosts.json)" if pointer.ssh else "it has no route to it"))
    why = fault(root)
    return {**out, **({"fault": why} if why else {})}


# -- the first home, while the board is away ----------------------------------------------------------------------

def feeds(pointer: Any, root: Path) -> bool:
    """Whether this computer is the one that sends: the board is away, reachable, and was first here."""
    from hermes_cli.kanban_coordinator import AWAY, same_host
    return bool(pointer is not None and pointer.state == AWAY and pointer.ssh and pointer.origin
                and same_host(pointer.origin, socket.gethostname(), root))


def feed(pointer: Any, root: Path) -> None:
    """One send to the board's home; a second caller while one runs returns at once. Never raises: what went wrong
    is logged once per text, written to ``kanban/home-files-sent.json``, and tried again on the next tick."""
    global _home_has, _said
    if not _feeding.acquire(blocking=False):
        return
    try:
        from hermes_cli.kanban_coordinator import at_home
        try:
            got = at_home("home-files", pointer, sent=bundle(root, _home_has))
            _home_has = got["units"]            # what it lacks or wants is not in there, and is sent again
            result = {"to": pointer.home, "units": sorted(got["units"]), "want": got["want"]}
        except (RuntimeError, OSError, ValueError, KeyError, tarfile.TarError) as exc:
            # the home did not answer, or a profile here cannot be read: the home goes stale and says so
            _home_has = {}
            result = {"to": pointer.home, "error": f"{type(exc).__name__}: {exc}"}
        said = result.get("error") or (result["want"] and f"it waits for {result['want']}") or ""
        if said != _said:
            (logger.warning if said else logger.info)(
                "kanban home files: %s", f"not sent to {pointer.home}: {said}" if said
                else f"{pointer.home} has what its dispatcher reads")
        _said = said
        _write(root / "kanban" / SENT, (json.dumps({**result, "at": time.time()}) + "\n").encode())
    finally:
        _feeding.release()


def feed_soon(pointer: Any, root: Path) -> None:
    """:func:`feed` on a thread of its own, when this computer is the one that sends (a dispatcher tick calls it)."""
    if feeds(pointer, root):
        from agent.memory_provider import spawn_context_thread
        spawn_context_thread(feed, args=(pointer, root), name="kanban-home-files").start()
