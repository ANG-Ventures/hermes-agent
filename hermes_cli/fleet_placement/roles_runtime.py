#!/usr/bin/env python3
# SCHEDULE: manual   (library: every reader and writer of fleet/fleet-roles.json and fleet/kanban-pool.json; operator CLI scripts/fleet-roles-state.py)
# help-flag-lint: n/a library with no __main__ block: running the file does nothing
"""roles_runtime -- the runtime half of fleet/fleet-roles.json, out of the tracked file (t_3c48b620).

    fleet/fleet-roles.json             tracked: which host has which roles. A person edits it, a PR reviews it.
    state/fleet-roles-runtime.json     what a drain, pause or resume writes: hosts.<h>.state and .last_change

    load(roles_path)          one document, the shape the file always had: the tracked rows with the runtime fields on
                              them. Raises OSError / ValueError when either file is present and unreadable: a drained
                              host is never read as active because its record is damaged. Its `lost` names the hosts
                              that only the state file knows: their row is missing from the tracked file, or no object.
                              A `state` that is no word (null, "", a list, or last_change alone) reads as draining; its
                              `unknown` names those hosts.
    store(roles_path, doc)    splits that document again. The caller holds the fleet-host lock around load + store (the
                              resume compare-and-set lives there); the state file has its own lock as well.

The state file is found from the roles file: <home>/fleet/fleet-roles.json -> <home>/state/. A release has `state` as a
link to the live one, so this also holds once fleet/ comes from a release.

MIXED VERSIONS, for one release:
  new writer, old reader   while the state file says `mirror: true` (how it is born), store() also leaves the fields in
                           the tracked file, where code from before this change looks. `fleet-roles-state.py mirror off`
                           ends that and leaves the tracked file as committed.
  old writer, new reader   load() still looks at the tracked fields. While the mirror is on, a tracked row that is not
                           active wins, whatever its time: a hand edit may keep the old stamp, a clock may step back.
                           A reset of the file to the commit needs no rule: committed rows hold no runtime fields. Were
                           they ever committed, the row that is not active would win there too. Otherwise the newer
                           last_change.at wins; when the times cannot settle it, the row that is not active wins.
  no state file            load() takes the tracked fields and says so once on stderr.
Delete `mirror`, `_pick` and the tracked fallback together, once the mirror has been off for one release: the card that
cuts fleet/ to the release (t_25558caa) does that.

THE WORKER POOL, fleet/kanban-pool.json (t_dbee58ca), has no runtime fields: a command and a PR change the same ones.
    fleet/kanban-pool.json             tracked: the reviewed pool. A PR changes it.
    state/kanban-pool-runtime.json     {"base", "now"}: the tracked pool a command read, and the pool as it left it

    load_pool(path), overlay_pool(path, tracked)    the pool every reader uses: what changed from base to now, put on the
                               tracked file as it is. FileNotFoundError: no tracked file. ValueError, also for a present
                               state file that is damaged: the pool is refused, a disabled host never reads as enabled.
    store_pool(path, doc)      write load_pool's document after a change. The caller holds the fleet-host lock.
No state file = mirror on: commands write the tracked file, as before this. `fleet-roles-state.py pool-mirror off` makes it.
Both changed the same value: the PR wins, except that a host a command removed stays out until `fleet-host add`, and a row
both added is enabled only when both say so. settle_pool(path): every 2 min (kanban-pool-refusal-watch) a PR is taken in.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

FIELDS = ("state", "last_change")
ROLES_NAME = "fleet-roles.json"
STATE_NAME = "fleet-roles-runtime.json"
POOL_STATE_NAME = "kanban-pool-runtime.json"
_SAID: set = set()


def state_path(roles_path, name: str = STATE_NAME) -> Path:
    return Path(os.path.abspath(roles_path)).parent.parent / "state" / name


def _rows(doc) -> dict:
    hosts = doc.get("hosts") if isinstance(doc, dict) else None
    return hosts if isinstance(hosts, dict) else {}


def _there(doc) -> dict:
    """The rows `doc` has. A null or a list in place of a row is a lost row, to a reader and to store()."""
    return {h: r for h, r in _rows(doc).items() if isinstance(r, dict)}


class Roles(dict):
    """load()'s document. `lost` = {host: state-file fields} of one and the same read as the rows, for each host the
    tracked file has no row for. Such a host is not active when its fields say so. A copy made with {**doc} or json
    drops `lost`: give the readers the document itself.
    A record nobody ended stays: a host in the state file alone is out until `fleet-host add` (f57dffbb3c41)."""
    lost: dict = {}
    unknown: dict = {}                 # {host: the value} where the fields that count have no word for a state


def _valid(doc, path, lost_ok=False) -> dict:
    """`doc`, or ValueError: read as "no hosts", a malformed document would delete every drain record."""
    hosts = doc.get("hosts") if isinstance(doc, dict) and doc.get("schema", 1) == 1 else None
    if not isinstance(hosts, dict) or not (lost_ok or len(_there(doc)) == len(hosts)):
        raise ValueError(f"{path}: not a fleet-roles document; nothing written")
    return doc


def _word(row: dict) -> bool:
    return isinstance(row.get("state"), str) and bool(row["state"])


def _raw(row) -> dict:
    return {k: row[k] for k in FIELDS if k in row} if isinstance(row, dict) else {}


def _fields(row) -> dict:
    """The runtime fields of `row`. Only the word "active" is active: a state that is no word is a drain (t_7d55d8dc)."""
    got = _raw(row)
    return {**got, "state": "draining"} if got and not _word(got) else got


def _out(row) -> bool:
    return _fields(row).get("state", "active") != "active"


def strip(doc: dict) -> dict:
    """The tracked half: `doc` without the runtime fields."""
    return {**doc, "hosts": {h: {k: v for k, v in r.items() if k not in FIELDS} if isinstance(r, dict) else r
                             for h, r in _rows(doc).items()}}


def read_state(roles_path) -> dict | None:
    """The state document, None when there is none. ValueError when it is not one."""
    p = state_path(roles_path)
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise ValueError(f"{p}: {exc}") from None      # the file to repair, which is not the tracked one
    if not isinstance(doc, dict) or doc.get("schema") != 1 or not isinstance(doc.get("mirror"), bool) \
            or not isinstance(doc.get("hosts"), dict) or not all(_fields(r) for r in doc["hosts"].values()):
        raise ValueError(f"{p}: not a fleet-roles state document")      # a row with no field is damage: none is written
    return doc


def _stamp(roles_path) -> tuple | None:
    try:
        st = state_path(roles_path).stat()
    except FileNotFoundError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def _at(fields: dict) -> float | None:
    try:
        d = datetime.fromisoformat(str(fields["last_change"]["at"]).replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError):
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def _pick(ours: dict, tracked: dict, mirror: bool) -> dict:
    """The fields that count for one host: `ours` from the state file, `tracked` from the tracked one."""
    if not tracked or tracked == ours:
        return ours
    if not ours:
        return tracked
    if mirror and _out(tracked):
        return tracked
    a, b = _at(ours), _at(tracked)
    if a is not None and b is not None and a != b:
        return ours if a > b else tracked
    return tracked if _out(tracked) else ours


def _join(tracked: dict, state: dict | None) -> dict:
    ours, mirror = _rows(state), state is None or state["mirror"]
    out, unknown = {}, {}
    for h, row in _rows(tracked).items():
        if isinstance(row, dict):
            got = _pick(_raw(ours.get(h)), _raw(row), mirror)
            if got and not _word(got):
                unknown[h] = got.get("state")
            row = {**{k: v for k, v in row.items() if k not in FIELDS}, **_fields(got)}
        out[h] = row
    doc = Roles({**tracked, "hosts": out})
    doc.lost = {h: _fields(r) for h, r in ours.items() if h not in _there(tracked)}
    doc.unknown = unknown
    return doc


def overlay(roles_path, tracked: dict) -> dict:
    """load() for a tracked document the caller already holds."""
    return _join(tracked, read_state(roles_path))


def load(roles_path) -> dict:
    for _ in range(50):                # both files of one moment: a write between the two reads starts them again
        stamp = _stamp(roles_path)
        state = read_state(roles_path)
        tracked = json.loads(Path(roles_path).read_text(encoding="utf-8"))
        if _stamp(roles_path) == stamp:
            break
    else:
        raise ValueError(f"{state_path(roles_path)} changed during each of 50 reads")
    if not isinstance(tracked, dict) or not isinstance(tracked.get("hosts"), dict):
        return tracked                 # not a roles document: the caller's validator names it, as before
    if state is None:
        n = sum(bool(_fields(r)) for r in _rows(tracked).values())
        if n and str(roles_path) not in _SAID:
            _SAID.add(str(roles_path))
            print(f"fleet-roles: no {state_path(roles_path)}; state of {n} host(s) read from the tracked {roles_path} "
                  "(run scripts/fleet-roles-state.py import)", file=sys.stderr)
    return _join(tracked, state)


def _lib(name: str):
    """A sibling module, imported when something is written: hermes-agent carries a copy of this file to read with."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.append(here)
    return importlib.import_module(name)


def _write(path: Path, doc: dict) -> None:
    try:
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        mode = 0o644
    _lib("write_if_changed").write_if_changed(
        path, json.dumps(doc, indent=2) + "\n", mode=mode, fsync=True,
        tmp=path.parent / f".{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp")


def _lock(roles_path):
    return _lib("file_lock").file_lock(state_path(roles_path).with_suffix(".lock"))


def _drains_first(doc: dict, now: dict, was: dict | None) -> dict:
    """The tracked file as it is, with only the not-active rows put in: those of `doc`, and for a host `doc` resumes its
    drain as it reads now, which a reset file or a lost row left in the state file alone."""
    read = _join({"hosts": {**strip(doc)["hosts"], **_there(now)}}, was)["hosts"]
    return {**now, "hosts": {**now["hosts"], **{h: r if _out(r) else read[h] for h, r in doc["hosts"].items()
                                                if _out(r) or _out(read[h])}}}


def store(roles_path, doc: dict, mirror: bool | None = None, write=_write) -> None:
    """Write `doc` (load()'s shape). `mirror` None keeps the switch as it is. `write(path, doc)` replaces the tracked file.
    A failure puts back what this call wrote, so a refused resume admits nobody.

    While the mirror is on, a kill or a failed rollback at any point leaves no reader, on old code or new, with a drained
    host active: drains go to the tracked file first, then the state file, then the rest of the tracked file. So a resume
    still reads as drained until its tracked row is written, the last step that matters, also when the tracked file did
    not have the drain (reset to the commit, or the row lost).

    A hand edit of the tracked file made during this call, without the fleet-host lock, can be lost (d22e864eb299)."""
    roles_path, sp = Path(roles_path), state_path(roles_path)
    _valid(doc, roles_path)

    def on_disk() -> dict | None:
        try:
            return _valid(json.loads(roles_path.read_text(encoding="utf-8")), roles_path, lost_ok=True)
        except (OSError, ValueError):
            return None
    with _lock(roles_path):
        was = read_state(roles_path)
        old = was or {"schema": 1, "mirror": True, "hosts": {}}
        now = on_disk()
        # Only a host this call removes loses its record: one the tracked file did not have was lost from it, not removed.
        kept = {h: r for h, r in old["hosts"].items() if h not in _there(now)}
        new = {**old, "mirror": old["mirror"] if mirror is None else mirror,
               "hosts": {**kept, **{h: _fields(r) for h, r in _rows(doc).items() if _fields(r)}}}
        tracked = doc if new["mirror"] else strip(doc)
        first = _drains_first(doc, now, was) if new["mirror"] and now else now
        tried = wrote_first = False
        try:
            if first != now:
                wrote_first = True
                write(roles_path, first)
            # A removed host keeps its state until its tracked row is gone: no reader sees the row without the drain.
            _write(sp, {**new, "hosts": {**old["hosts"], **new["hosts"]}})
            # On the medium before the tracked copy goes, also when the bytes were already there from an import.
            _lib("fsmini").fsync_dir(sp.parent, full=True)
            if on_disk() != tracked:
                tried = True
                write(roles_path, tracked)
        except BaseException:
            if not (tried and on_disk() == tracked):   # this call's write did land: the state file may hold the only record
                sp.unlink(missing_ok=True) if was is None else _write(sp, was)
                if wrote_first and on_disk() != now:
                    write(roles_path, now)
            raise
        _write(sp, new)


def import_tracked(roles_path, apply: bool = False) -> dict:
    """Copy the tracked file's runtime fields into the state file. {rows, with_fields, imported, not_active}: `imported`
    is what a dry run would write. A second run imports 0. The tracked file is not touched."""
    with _lock(roles_path) if apply else open(os.devnull):
        state = read_state(roles_path)
        tracked = _valid(json.loads(Path(roles_path).read_text(encoding="utf-8")), roles_path)["hosts"]
        have, mirror = _rows(state), state is None or state["mirror"]
        found = {h: _fields(r) for h, r in tracked.items() if _fields(r)}
        take = {h: f for h, f in found.items() if _pick(_fields(have.get(h)), f, mirror) != _fields(have.get(h))}
        if apply and (take or state is None):
            _write(state_path(roles_path), {**(state or {"schema": 1, "mirror": True}), "hosts": {**have, **take}})
    return {"rows": len(tracked), "with_fields": len(found), "imported": len(take),
            "not_active": sorted(h for h, f in found.items() if _out(f))}


# ── fleet/kanban-pool.json ────────────────────────────────────────────────────────────────────────
class Pool(dict):
    """load_pool()'s document. `tracked` is the file it was made from, the base of a later store_pool()."""
    tracked: dict | None = None


def _pool_shape(doc) -> bool:
    return isinstance(doc, dict) and isinstance(doc.get("hosts"), dict) and len(_there(doc)) == len(doc["hosts"])


def read_pool_state(pool_path) -> dict | None:
    """The state document, None when there is none (mirror on). ValueError when it is not one."""
    p = state_path(pool_path, POOL_STATE_NAME)
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise ValueError(f"{p}: {exc}") from None
    if not isinstance(doc, dict) or doc.get("schema") != 1 or not all(_pool_shape(doc.get(k)) for k in ("base", "now")):
        raise ValueError(f"{p}: not a kanban-pool state document")
    bad = [h for h, r in doc["now"]["hosts"].items() if not isinstance(r.get("enabled", False), bool)]
    if bad:                                     # "false" is true to a reader that only tests the value
        raise ValueError(f"{p}: enabled is not true or false for {', '.join(bad)}")
    return doc


def _merge_list(b: list, n: list, t: list) -> list:
    """`t` without what n took out of b, with what n added. The order is t's, or n's when only n changed it."""
    both = [x for x in b if x in n and x in t]
    moved = [[x for x in new if x in both] != both for new in (n, t)]
    first, then = (n, t) if moved == [True, False] else (t, n)
    keep = [x for x in t if x in n or x not in b] + [x for x in n if x not in b]
    return list(dict.fromkeys(x for x in (*first, *then) if x in keep))


def _merge(b: dict, n: dict, t: dict) -> dict:
    """Key by key: n's value where t still has b's, else t's."""
    out = {}
    for k in dict.fromkeys([*t, *n]):
        bv, nv, tv = ((d[k],) if k in d else None for d in (b, n, t))
        got = nv if tv == bv else tv
        if got and nv and bv and tv != bv and all(isinstance(v[0], list) for v in (bv, nv, tv)):
            got = (_merge_list(bv[0], nv[0], tv[0]),)
        if got:
            out[k] = got[0]
    return out


def _merge_row(b: dict | None, n: dict | None, t: dict | None) -> dict | None:
    if t == b or n == b:
        return n if t == b else t
    if n is None or t is None:                  # one side removed the host, the other changed its row
        return None
    row = _merge(b or {}, n, t)
    if b is None and False in (n.get("enabled"), t.get("enabled")):
        row["enabled"] = False
    return row


def _join_pool(tracked: dict, state: dict | None) -> dict:
    if not _pool_shape(tracked):
        return tracked                          # not a pool: the caller's validator names it, as before
    out = tracked
    if state is not None:
        b, n, hosts = state["base"], state["now"], tracked["hosts"]
        rows = {h: _merge_row(b["hosts"].get(h), n["hosts"].get(h), hosts.get(h)) for h in dict.fromkeys([*hosts, *n["hosts"]])}
        out = n if tracked == b else {**_merge(b, n, tracked), "hosts": {h: r for h, r in rows.items() if r is not None}}
    pool = Pool(json.loads(json.dumps(out)))    # its own copy: a writer changes it in place, `tracked` stays as read
    pool.tracked = tracked
    return pool


def overlay_pool(pool_path, tracked: dict) -> dict:
    """load_pool() for a tracked document the caller already holds."""
    state = read_pool_state(pool_path)
    if state is None and Path(pool_path).exists():      # `pool-mirror on` between the two reads: its pool is in there now
        tracked = json.loads(Path(pool_path).read_text(encoding="utf-8-sig"))
    try:
        return _join_pool(tracked, state)
    except TypeError as exc:                    # a list entry that is a list or a dict
        raise ValueError(f"{pool_path}: a list in the pool or its state file holds no plain values: {exc}") from None


def load_pool(pool_path) -> dict:
    return overlay_pool(pool_path, json.loads(Path(pool_path).read_text(encoding="utf-8")))


def _write_pool_state(pool_path, base: dict, now: dict) -> None:
    if not (_pool_shape(base) and _pool_shape(now)):
        raise ValueError(f"{pool_path}: not a kanban-pool document; nothing written")
    sp = state_path(pool_path, POOL_STATE_NAME)
    with _lib("file_lock").file_lock(sp.with_suffix(".lock")):
        _write(sp, {"schema": 1, "base": base, "now": now})
        _lib("fsmini").fsync_dir(sp.parent, full=True)


def store_pool(pool_path, doc: dict, was: dict | None = None) -> None:
    """Write `doc`, a load_pool() document after a change, or a plain copy of one with the document it was made from as
    `was`. A PR that lands between that read and this write is kept: base is the tracked file as it was read."""
    if read_pool_state(pool_path) is None:
        _write(Path(pool_path), doc)
        return
    base = getattr(doc, "tracked", None) or getattr(was, "tracked", None)
    if base is None:                            # a first pool: with a state file there, its tracked file must be too
        base = json.loads(Path(pool_path).read_text(encoding="utf-8"))
    _write_pool_state(pool_path, base, doc)


def settle_pool(pool_path) -> None:
    """Make the tracked file as it is now the base, when a PR changed it. Until then a second PR that sets a value back
    to what it was at the base reads as no change, and the command's value stays. The caller holds the fleet-host lock."""
    state = read_pool_state(pool_path)
    if state is not None:
        pool = load_pool(pool_path)
        if pool.tracked != state["base"]:
            _write_pool_state(pool_path, pool.tracked, pool)


def set_pool_mirror(pool_path, on: bool, committed: str | None = None) -> None:
    """off: what the tracked file has over the `committed` text goes to the state file, then that text comes back.
    on: the undo. A kill between the two steps leaves the same pool, and the same command finishes it."""
    pool_path = Path(pool_path)
    if on:
        _write(pool_path, load_pool(pool_path))
        state_path(pool_path, POOL_STATE_NAME).unlink(missing_ok=True)
        return
    text, base = pool_path.read_text(encoding="utf-8"), json.loads(committed)
    state = read_pool_state(pool_path)
    if state is None:
        _write_pool_state(pool_path, base, json.loads(text))
    elif json.loads(text) not in (base, state["now"]):  # `now`: an earlier run was killed before it restored the file
        raise ValueError(f"{pool_path} has changes that are neither committed nor in the state file; nothing written. "
                         "Run pool-mirror on first, or restore it from git")
    if text != committed:
        _lib("write_if_changed").write_if_changed(pool_path, committed.encode(), mode=pool_path.stat().st_mode & 0o777,
                                                  fsync=True)
