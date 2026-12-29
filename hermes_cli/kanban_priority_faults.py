"""Fleet-priority FAULT TAXONOMY for the kanban door (Apollo ruling 2026-11-05 19:30, card t_0c5ef02e).

1. REGISTRY absent or unreadable (fleet/admission-priority.json): spawn-only, i.e. today's behaviour, but loud: a
   warning every tick and ONE page while door config exists on the box, cleared when the file is back. On a machine
   with no door config an absent registry is normal and is logged once per process (say_absent).
2. CONFIG fault in fcfs/classes (host table missing or without the host, typed auth/invalid with the pair token
   present, owner token, root provisioning): refuse every start, the card that hit it is blocked kind=capability,
   and the door is LATCHED (no further door calls) until the token, table or registry changes. ONE page.
   2h. HOST hold (t_6ff42ed1): ONE host's kanban@<host> pair token missing/empty/unreadable/malformed holds that
   host only (host_hold): no placement and no door call there, the card returns without penalty, every other host
   starts. check_credentials() names it once. Minting the token releases it on the next read.
3. TRANSPORT fault in fcfs/classes (allocd unreachable, timeout, 5xx, malformed reply): refuse new starts, the unit
   keeps its id, no latch. Retry on a capped backoff (doubling from the tick interval to at most 5 min); ONE page
   past 10 min, cleared on the first success.
4. ORDER refusals (queued_behind, capacity, not_enqueued): normal; no state here.

State is one small JSON file under the fleet root (var/kanban/door-faults.json), so a gateway restart neither
re-pages nor forgets a latch. Existing runs are never touched by anything here.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import time
from pathlib import Path

_log = logging.getLogger(__name__)

STATE_REL = Path("var") / "kanban" / "door-faults.json"
TOKENS_REL = Path("var") / "alloc" / "tokens"
TRANSPORT_MAX_BACKOFF_S = 300.0
TRANSPORT_PAGE_AFTER_S = 600.0


def _now() -> float:
    return time.time()


def _root() -> Path:
    from hermes_cli.fleet_placement import placement
    return Path(placement.fleet_root())


#: Same value and root rule as admission_demand.PRIORITY_REL / _root() (pinned by
#: test_registry_path_matches_the_vendored_library). Computed here so the fault-state and registry-read path never
#: imports the vendored admission_demand, whose module top imports POSIX-only fcntl/pwd (Prism 3e3d55eb04a0).
PRIORITY_REL = Path("fleet") / "admission-priority.json"
#: admission_demand._NONCE, the root's generation file (same no-import rule; pinned by
#: test_a_root_generation_repair_clears_the_latch).
ROOT_GENERATION_REL = ".placement-root-generation"


def _registry_path() -> Path:
    # The package's own root rule (bound onto admission_demand._root on first use); fleet_placement/__init__ has
    # no POSIX-only imports, so this path is safe on native Windows.
    from hermes_cli import fleet_placement
    return Path(fleet_placement._demand_root()) / PRIORITY_REL


def _table_path() -> Path:
    from hermes_cli.fleet_placement import placement
    return _root() / placement.TABLE_REL


def registry_state() -> str:
    """``ok`` | ``missing`` | ``unreadable``: our own existence/parse check, never the shared loader's defaults."""
    try:
        doc = json.loads(_registry_path().read_bytes())
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError):
        return "unreadable"
    return "ok" if isinstance(doc, dict) else "unreadable"


#: credentials the door path reads besides the kanban@<host> pair tokens: ``kanban`` authenticates the
#: existing-owner reservation upgrade (authorize_start existing_consumer), ``asap-operator`` the urgency verb.
_OTHER_TOKENS = ("kanban", "asap-operator")
#: what the fcfs flip demands of the OTHER door on this root (t_dd8c53c4, P7 re-flip 2026-11-14 21:1x): scripts/test-gate
#: on the Studio upgrades its capacity lease with existing_consumer=test-gate, and `test-gate --local` on a host the
#: table excludes sends the local-venue capability. Checked, never part of this door's latch fingerprint.
_FCFS_PEER_TOKENS = ("test-gate", "test-gate-local-venue")


def _kanban_tokens():
    d = _root() / TOKENS_REL
    try:
        return sorted(p for p in d.iterdir() if p.name.startswith("kanban@"))
    except OSError:
        return []


def _door_credentials():
    """EVERY credential file the door path reads (round 5, Prism d5a47f67cca8): repairing any of them must clear a
    latch it caused. Absent files are listed too, so creating one changes the fingerprint."""
    d = _root() / TOKENS_REL
    return [*_kanban_tokens(), *(d / name for name in _OTHER_TOKENS)]


#: alloc_client's refusal text for a missing pair token (one host's credential: never a fleet latch, t_6ff42ed1)
_TOKENLESS = "provisioned demand publisher token required"
#: alloc_client._token()'s path-specific refusal for one host's pair token (protected marker present, empty,
#: malformed, unreadable): also that host's hold, never a fleet latch (Prism 83af11610b2b). Never matches the
#: owner token ``tokens/kanban:`` or a root fault.
_PAIR_REFUSAL = re.compile(r"/kanban@[^/\s:]+: (missing for a protected consumer|empty|malformed|unreadable)")
#: what a missing kanban@<host> pair token costs (t_6ff42ed1: it used to latch the whole door)
_PAIR_EFFECT = "holds only that host: no kanban placement or door call there until it is minted; other hosts start"
#: what a missing credential costs, for the page (t_793ef0f6)
_CREDENTIAL_EFFECT = {
    "kanban": "the first reservation upgrade (authorize_start existing_consumer=kanban) latches the door",
    "asap-operator": "ASAP marks are refused and ignored (mark_asap_if_set); starts are unaffected",
    "test-gate": "every Studio test-gate run whose lease allocd placed refuses rc 78 at the door upgrade",
    "test-gate-local-venue": "`test-gate --local` on the Studio refuses rc 78 at the door",
}


def _mint_command(name: str) -> str:
    if name.startswith("kanban@"):
        return (f"python3 scripts/allocd.py --mint-demand kanban {name.split('@', 1)[1]} "
                "(on the Studio; copy the token + protected marker to that client)")
    return f"python3 scripts/allocd.py --mint {name} (on the Studio, in the fleet root)"


def _credential_problem(p: Path):
    """None when ``p`` holds a usable token, else ``missing`` | ``empty`` | ``unreadable`` | ``malformed``. Reads the
    file the way alloc_client._token does, but never records the protected marker and never returns the value."""
    try:
        tok = p.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError):
        return "unreadable"
    if not tok:
        return "empty"
    # alloc_client has only stdlib imports at module top (admission_demand loads lazily), so this is safe on Windows
    from hermes_cli.fleet_placement import alloc_client
    return None if alloc_client._TOKEN_SHAPE.fullmatch(tok) else "malformed"


def _expected_pair_tokens():
    """kanban@<host> for every host the door can authorize a kanban start on: the table's hosts that pass the
    operator policy for consumer kanban (canonical_host resolves them; policy_refusal is the eligibility rule). An
    unreadable table yields none here: that is a class-2 config fault the start path already latches on."""
    from hermes_cli.fleet_placement import placement
    try:
        table = placement.load_hosts()
    except Exception:
        return []
    d = _root() / TOKENS_REL
    return [d / f"kanban@{hid}" for hid, spec in sorted(table.hosts.items())
            if placement.policy_refusal(spec, "kanban", None) is None]


def credential_problems() -> dict:
    """{path: problem} for every credential an fcfs start on this root reads: this door's, its expected pairs, and
    the test-gate door's (_FCFS_PEER_TOKENS). Reads only; no page, no state."""
    d = _root() / TOKENS_REL
    bad = {}
    for p in sorted(set(_door_credentials()) | set(_expected_pair_tokens()) | {d / n for n in _FCFS_PEER_TOKENS}):
        problem = _credential_problem(p)
        if problem:
            bad[str(p)] = problem
    return bad


def host_hold(host_id):
    """Why ``host_id`` takes no kanban door work, or None (t_6ff42ed1). A ``kanban@<host>`` pair token is a per-host
    credential: missing / empty / unreadable / malformed holds that host only (no placement, no door call there),
    and check_credentials() names it once. It is never a fleet-wide latch: the 2026-12-11 latch held 78 cards for
    50 min because eight new hosts had no pair token. Read live each call, so minting the token releases the host."""
    if not host_id or "/" in str(host_id):
        return None
    p = _root() / TOKENS_REL / f"kanban@{host_id}"
    problem = _credential_problem(p)
    return f"door credential {problem}: {p.name} ({_PAIR_EFFECT})" if problem else None


def preflight() -> int:
    """The P7 pre-flip check (t_dd8c53c4): run it in spawn-only BEFORE setting priority_mode fcfs. Prints each bad
    credential with its effect and mint command, never a value; no page, no state. 0 green, 1 a credential is bad."""
    d = _root() / TOKENS_REL
    names = sorted({p.name for p in (*_door_credentials(), *_expected_pair_tokens())} | set(_FCFS_PEER_TOKENS))
    bad = credential_problems()
    for path, problem in sorted(bad.items()):
        name = Path(path).name
        effect = _CREDENTIAL_EFFECT.get(name, _PAIR_EFFECT)
        print(f"{problem} {path}: {effect}; mint: {_mint_command(name)}")
    verdict = "RED %d of %d" % (len(bad), len(names)) if bad else "GREEN %d of %d" % (len(names), len(names))
    print(f"fcfs preflight: {verdict} credentials under {d}")
    return 1 if bad else 0


def check_credentials() -> dict:
    """Once per tick while the door is armed (fcfs/classes): every _door_credentials() file must exist and hold a
    token BEFORE a start needs it (t_793ef0f6: an unminted var/alloc/tokens/kanban latched the board 15 min on
    2026-11-14). Logs each problem every tick; per tick at most ONE warn page (every newly bad file, each mint
    command once) and ONE info record to #logs (every file that is back). Returns {path: problem} for the bad files."""
    bad = credential_problems()
    if not bad and not (_root() / STATE_REL).exists():
        return bad                        # steady state: no lock, no write
    with _state() as doc:
        paged = doc.get("credentials_paged")
        paged = dict(paged) if isinstance(paged, dict) else {}
        for path, problem in sorted(bad.items()):
            name = Path(path).name
            effect = _CREDENTIAL_EFFECT.get(name, _PAIR_EFFECT)
            _log.warning("kanban door: credential %s %s; %s; mint: %s", path, problem, effect, _mint_command(name))
        # ONE fault page and ONE recovery record per tick, however many files changed (t_5dd25015: eight hosts
        # recovering at once sent the owner eight "is back" pages). A path is recorded as paged only once the batched
        # page went out, and dropped only once the batched record did: a failed send retries next tick (Prism
        # a492fc587bb2).
        new_bad = {path: problem for path, problem in sorted(bad.items()) if path not in paged}
        if new_bad and _page(_credentials_bad_text(new_bad)):
            for path in new_bad:
                paged[path] = _now()
        back = []
        for path in sorted(set(paged) - set(bad)):
            if not Path(path).exists():
                # an extra pair file of a host the door does not use, removed: nothing is back, nothing to page
                paged.pop(path)
                _log.warning("kanban door: credential %s removed (host not in the door's table); page dropped", path)
                continue
            _log.warning("kanban door: credential %s is back", path)
            back.append(path)
        if back and _page(_credentials_back_text(back), "info"):
            for path in back:
                paged.pop(path)
        if paged:
            doc["credentials_paged"] = paged
        else:
            doc.pop("credentials_paged", None)
    return bad


def _credential_label(path: str) -> str:
    name = Path(path).name
    return name.split("@", 1)[1] if name.startswith("kanban@") else name


def _credentials_bad_text(bad: dict) -> str:
    """One warn page for every credential that went bad this tick: a line per path, then each distinct effect and
    mint command once (pair tokens share one form; a single pair keeps its concrete host)."""
    lines = [f"kanban door credentials bad ({len(bad)}):"]
    lines += [f"credential {problem}: {path}" for path, problem in sorted(bad.items())]
    names = [Path(path).name for path in sorted(bad)]
    pairs = [n for n in names if n.startswith("kanban@")]
    if pairs:
        mint = _mint_command(pairs[0] if len(pairs) == 1 else "kanban@<host>")
        lines.append(f"{_PAIR_EFFECT}. Mint: {mint}")
    for name in names:
        if not name.startswith("kanban@"):
            lines.append(f"{name}: {_CREDENTIAL_EFFECT.get(name, _PAIR_EFFECT)}. Mint: {_mint_command(name)}")
    return "\n".join(lines)


def _credentials_back_text(back) -> str:
    return f"kanban door credentials back ({len(back)}): " + ", ".join(_credential_label(p) for p in sorted(back))


def door_config_present() -> bool:
    """Any door config on this box: the host table or a kanban pair token. A table we may not look at (a permission
    error) counts as present: it is a fault to report, not a machine without a fleet."""
    try:
        _table_path().stat()
    except (FileNotFoundError, NotADirectoryError):
        return bool(_kanban_tokens())
    except OSError:
        return True
    return True


_absence_said: set = set()


def say_absent(path: Path) -> bool:
    """Whether to log that the fleet file ``path``, which the caller found missing, is missing. A box with door
    config is part of a fleet and needs the file: every time. A machine with none never gets one: once per process."""
    if door_config_present():
        return True
    first = path not in _absence_said
    _absence_said.add(path)
    return first


def fingerprint() -> str:
    """Changes when any door credential, the host table or the registry changes (path, mtime, size, mode, owner,
    ctime): a permission-only repair (chmod 000 -> 600) moves mode and ctime only (Prism 917208e77049)."""
    h = hashlib.sha256()
    # Root provisioning (#9789) gates every token read, so repairing it must clear the latch it caused
    # (Prism f6e8a5c31293): the receipt env value, the receipt file it names, and the root's generation file.
    receipt = (os.environ.get("PLACEMENT_ROOT_RECEIPT") or "").strip()
    h.update(f"receipt-env:{receipt};".encode())
    for p in (_registry_path(), _table_path(), *_door_credentials(), *((Path(receipt),) if receipt else ()),
              _root() / ROOT_GENERATION_REL):
        try:
            st = p.stat()
            h.update(f"{p}:{st.st_mtime_ns}:{st.st_size}:{st.st_mode}:{st.st_uid}:{st.st_ctime_ns};".encode())
        except OSError:
            h.update(f"{p}:-;".encode())
    return h.hexdigest()


def _lock(fh, *, lock: bool = True) -> None:
    """Exclusive whole-file lock/unlock: flock on POSIX, an msvcrt byte lock on native Windows (Prism df51bfc576d9:
    a POSIX-only lock made every state operation raise there)."""
    if os.name == "nt":
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK if lock else msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX if lock else fcntl.LOCK_UN)


@contextlib.contextmanager
def _state():
    """Read-modify-write of the state file under a flock; atomic replace on write."""
    path = _root() / STATE_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + ".lock", "a+b") as lock:  # windows-footgun: ok (binary lock file, never read)
        _lock(lock)
        try:
            try:
                doc = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(doc, dict):
                    doc = {}
            except (OSError, ValueError):
                doc = {}
            before = json.dumps(doc, sort_keys=True)
            yield doc
            if json.dumps(doc, sort_keys=True) != before:
                fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".door-faults.")
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(doc, fh, sort_keys=True)
                os.replace(tmp, path)
        finally:
            _lock(lock, lock=False)


def _page(text: str, sev: str = "warn") -> bool:
    """Out-of-agent page through the fleet notifier (no-op where none is installed, e.g. a test home). ``sev`` is
    the notifier severity: ``warn`` pages the owner, ``info`` is a record to #logs."""
    from hermes_cli import kanban_budget
    script = kanban_budget._notify_script_path()
    if script is None:
        _log.warning("kanban door page (no notifier): %s", text)
        return False
    return kanban_budget._run_notify([sys.executable, script, "--sev", sev, "--send", text])


def tick_interval() -> float:
    try:
        from hermes_cli import kanban_db_dispatch as kbd
        value = float((kbd._root_kanban_cfg() or {}).get("dispatch_interval_seconds", 60) or 60)
    except Exception:
        value = 60.0
    return value if value > 0 else 60.0


# -- class 1 -------------------------------------------------------------------------------------------------------

def check_registry() -> str:
    """Once per tick. Returns the registry state; logs (say_absent: every tick on a fleet box) and pages once while
    it is absent/unreadable."""
    state = registry_state()
    if state == "ok" and not (_root() / STATE_REL).exists():
        return state                      # steady state: no lock, no write
    with _state() as doc:
        if state != "ok":
            if state == "unreadable" or say_absent(_registry_path()):
                _log.warning("kanban door: priority registry %s (%s); running spawn-only", state, _registry_path())
            if not doc.get("registry_paged") and door_config_present():
                _page(f"kanban door: priority registry {state} ({_registry_path()}); running spawn-only")
                doc["registry_paged"] = _now()
        elif doc.pop("registry_paged", None) is not None:
            _log.warning("kanban door: priority registry is back; page cleared")
            _page("kanban door: priority registry is back; the spawn-only fallback page is cleared")
    return state


# -- class 2 -------------------------------------------------------------------------------------------------------

def latch(reason: str) -> None:
    """Latch the door after a config fault; page once per latch."""
    with _state() as doc:
        if doc.get("config"):
            return
        doc["config"] = {"reason": str(reason)[:300], "fingerprint": fingerprint(), "at": _now()}
        _log.error("kanban door: config fault, door LATCHED (no door calls) until token/table/registry change: %s",
                   reason)
        _page(f"kanban door config fault: {str(reason)[:200]}; every kanban start refused until the pair token, "
              "host table or priority registry changes")


def claim_block(task_id: str) -> bool:
    """True for the FIRST card that meets this latch: it is the one blocked kind=capability (the publish pass can
    latch before any start). Later cards are held without a block; the dispatcher stops claiming next tick."""
    with _state() as doc:
        cfg = doc.get("config")
        if not cfg or cfg.get("blocked"):
            return False
        cfg["blocked"] = str(task_id)
        return True


def latched():
    """The latch reason, or None. A changed token/table/registry clears the latch (the next start retries)."""
    with _state() as doc:
        cfg = doc.get("config")
        if not cfg:
            return None
        if cfg.get("fingerprint") != fingerprint():
            doc.pop("config", None)
            _log.warning("kanban door: config changed; latch cleared (%s)", cfg.get("reason"))
            return None
        reason = str(cfg.get("reason") or "")
        if _TOKENLESS in reason or _PAIR_REFUSAL.search(reason):
            # t_6ff42ed1: a latch recorded for a missing pair token (by a build before host_hold, or a race with a
            # token removed after the hold check) is that host's hold, never the fleet's: retire it; the next door
            # call re-checks every host and holds only the one whose token is bad.
            doc.pop("config", None)
            _log.warning("kanban door: pair-token latch retired; the host without a token is held instead (%s)",
                         cfg.get("reason"))
            return None
        return cfg.get("reason") or "config fault"


# -- class 3 -------------------------------------------------------------------------------------------------------

# Transport health is tracked PER VERB (round 3, t_0c5ef02e): ``authorize`` is the start boundary (enqueue,
# authorize_start and its lost-reply lookup), ``publish`` the waiting publisher. Only the verb's own answer clears
# its history: a healthy publish or lookup proves nothing about authorize_start (reader repro: authorize 503 for
# 732 s while publish/lookup answered gave twelve 60 s retries and no page). Any verb in backoff holds starts;
# one page per outage across verbs, one clear when the last verb recovers.
VERBS = ("authorize", "publish")


def _transport(doc) -> dict:
    t = doc.get("transport")
    return t if isinstance(t, dict) and all(isinstance(v, dict) for v in t.values()) else {}


def note_transport(err: str, verb: str = "authorize") -> None:
    if verb not in VERBS:
        raise ValueError(f"unknown door verb {verb!r}")
    now = _now()
    with _state() as doc:
        verbs = _transport(doc)
        prev = verbs.get(verb)
        interval = tick_interval() if not prev else min(TRANSPORT_MAX_BACKOFF_S, float(prev["interval"]) * 2)
        # `paged` is read from the EXISTING record before it is replaced (round 4): overwriting first dropped it, so
        # a single-verb outage re-paged on every retry past 10 min.
        t = {"since": now if not prev else prev["since"], "interval": interval, "next_at": now + interval,
             "error": str(err)[:300], "paged": bool(prev and prev.get("paged"))}
        verbs[verb] = t
        paged = any(v.get("paged") for v in verbs.values())
        if not paged and now - t["since"] > TRANSPORT_PAGE_AFTER_S:
            _page(f"kanban door: allocd {verb} unreachable for {int(now - t['since'])} s; kanban starts held: {err}")
            paged = True
        t["paged"] = paged
        doc["transport"] = verbs


def note_success(verb: str = "authorize") -> None:
    if verb not in VERBS:
        raise ValueError(f"unknown door verb {verb!r}")
    with _state() as doc:
        verbs = _transport(doc)
        t = verbs.pop(verb, None)
        if t is None:
            return
        if verbs:
            if t.get("paged"):
                for v in verbs.values():
                    v["paged"] = True             # the outage page is still open on the other verb
            doc["transport"] = verbs
            return
        doc.pop("transport", None)
        if t.get("paged"):
            _page("kanban door: allocd reachable again; kanban starts resumed")


def backoff_remaining():
    with _state() as doc:
        verbs = _transport(doc)
    if not verbs:
        return None
    left = max(float(v["next_at"]) for v in verbs.values()) - _now()
    return left if left > 0 else None


def hold_reason():
    """Why a door-mode tick must not start anything, or None."""
    reason = latched()
    if reason:
        return f"door latched: {reason}"
    left = backoff_remaining()
    if left:
        return f"door transport backoff {int(left)} s"
    return None


if __name__ == "__main__":
    raise SystemExit(preflight())
