"""Exact values of the credential files in a Hermes home and its fleet root (docs/secret-masking-by-value.md).

Gives ``agent.redact_secret_sources`` the values a process can read for itself: ``.env``, ``auth.json``, ``mem0.json`` and
``config.yaml`` of the current profile and its fleet root, read on the first masking call and again when a file changes.

* A strong value is masked anywhere, for the home that holds it and, when the root holds it, for every profile.
* A weak one (short, or lower-case words) is masked only as a whole token, only for the home that holds it.
* A replaced value stays masked for the life of the process: during a rotation both may be valid.
* ``<fleet root>/state/secret-guard-off`` turns it off, like the op-cache mask (``agent.secret_served``).

Four fixed names in two directories, never a listing: any read or stat of a trap credential pages the owner, so every
path and link is compared with the trap registry before it is touched, by its real path and by every path this process
has named a home or fleet root by. Memory only; a log line names a file, no value.

Known limit: every user's home counts as ``~``, so a trap in one user's home also leaves the file at the same place in
another's (root's, say) unread and its values unmasked. That way round no trap is opened.
"""

from __future__ import annotations

import json
import logging
import os
import posixpath
import re
import stat
import threading
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent import redact_digests
from agent.safe_worker_policy import _current_policy
from agent.secret_served import _AFTER, _BEFORE, _BOUNDED_UNDER, guard_off

logger = logging.getLogger(__name__)

FILES = (".env", "auth.json", "mem0.json", "config.yaml")
_RECHECK_S = 1.0
# Bounded: the loading thread can wait for a log handler whose holder is masking its line, that is, waiting for the load.
_FIRST_LOAD_WAIT_S = 5.0
_LOWER_WORDS_RE = re.compile(r"[a-z_-]+")
# Under a credential's name, but not the credential: a reference to it, a mask, or the path of a key file.
_REFERENCE_RE = re.compile(
    r"\$\{\w+\}$|op://|«redacted|os\.(?:getenv|environ)|process\.env|~/|[A-Za-z]:[\\/]"
    r"|/(?:Users|home|root|etc|opt|srv|var|usr|run|tmp|mnt|media|data|app|private|Volumes)/")

_TRAP_REGISTRY = ("fleet", "credential-canaries.json")
_USER_HOME_RE = re.compile(r"^(?:~[\w.-]*|\$HOME|\$\{HOME\}|/root|/home/[^/]+|/Users/[^/]+|/srv/ci/home/[^/]+)(?=/|$)")
_PATH_WORD_RE = re.compile(r"(?:~[\w.-]*|\$HOME|\$\{HOME\}|/)[^\s'\"`;|&<>(),]*")


@dataclass
class _Held:
    """What one directory's files have held so far. The sets only grow, so their sizes tell a new state."""
    signatures: dict[str, tuple] = field(default_factory=dict)
    strong: set[str] = field(default_factory=set)
    weak: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class HomeValues:
    strong: tuple[str, ...] = ()              # longest first
    weak: re.Pattern[str] | None = None
    sizes: tuple[int, ...] = ()


_NONE = HomeValues()
_HELD: dict[str, _Held] = {}                  # directory -> its values
_VIEWS: dict[str, HomeValues] = {}            # home key -> what is masked for it
_DUE: dict[str, float] = {}                   # home key -> monotonic time of the next look at its files
_ROOTS: dict[str, Path] = {}                  # home key -> its fleet root
_GIVEN: dict[str, dict[str, str]] = {}        # home key -> credentials its process was started with, not yet judged
_NAMED: dict[str, str] = {}                   # a home or fleet root as this process names it -> its real path
_FAILED: set[str] = set()                     # names already reported as not read
_LOAD = threading.Lock()
_LOCAL = threading.local()                    # busy: this thread is loading, a line it logs uses what is held


def home_file_values(home: str) -> HomeValues:
    """The values to mask for the home key *home*; looks at the files at most once a second. Never raises."""
    root = _ROOTS.get(home) or _ROOTS.setdefault(home, _fleet_root(home))
    if guard_off(root):
        return _NONE
    if time.monotonic() >= _DUE.get(home, 0.0) and not getattr(_LOCAL, "busy", False):
        _refresh(home, str(root))
    return _VIEWS.get(home, _NONE)


def whole_tokens(weak: Iterable[str]) -> re.Pattern[str] | None:
    """Finds the weak values, each as a whole token; None when there are none."""
    either = "|".join(map(re.escape, sorted(weak, key=len, reverse=True)))
    return re.compile(f"{_BEFORE}(?:{either}){_AFTER}") if either else None


def read_credentials(home: str) -> tuple[set[str], set[str], list[str]]:
    """``(strong, weak, not read)``: the values the files of *home* and of its fleet root hold now, and each file that is
    there and was not read whole, a trap among them and a ``.env`` with a line that gave no value. For a check that must know when it is blind, where the mask keeps what it
    holds: read afresh, and whatever the mask's switch says."""
    root, held, unread = str(_fleet_root(home)), _Held(), []
    _note_names()
    traps = _trap_paths(Path(root))
    for directory in dict.fromkeys((home, root)):
        for name in FILES:
            path = os.path.join(directory, name)
            try:
                if _is_trap(path, traps) or not stat.S_ISREG(os.stat(path).st_mode):
                    unread.append(path)
                else:
                    _hold(held, _credentials(name, Path(path)))
                    if name == ".env" and _skipped_a_line(Path(path)):
                        unread.append(path)
            except FileNotFoundError:
                continue
            except ImportError:
                raise
            except Exception:  # health: allow BLE001 -- unreadable, half-written or malformed: the caller is told
                unread.append(path)
    return held.strong, held.weak, unread


def masks_for_loop(home: str) -> dict | None:
    """What a loop on another host needs to mask the values of *home*: their digests, also of a value the loop gets as a
    variable, whose name there need not say it is a credential. None when the mask is off here (the switch file), and
    then it is off there."""
    view = home_file_values(home)
    return redact_digests.make_digests(view.strong) if view.sizes else None


def take_masks(home: str, digests: dict | None, given: dict[str, str]) -> None:
    """The loop's side of ``masks_for_loop``: mask those values, and the credentials among the variables *given* to it.
    They are judged at the first masking call: ``agent.redact`` must not be imported before the loop's setup."""
    if digests is not None:
        redact_digests.hold_digests(home, digests)
        _GIVEN[home] = given


def _fleet_root(home: str) -> Path:
    """From the home as this process names it: the key is resolved, and a linked profile resolves out of its root."""
    from hermes_constants import fleet_home_for, get_process_hermes_home, get_hermes_home, hermes_home_key

    names = [named for named in (get_hermes_home(), get_process_hermes_home()) if hermes_home_key(named) == home]
    roots = [fleet_home_for(named) for named in (*names, home)]
    return next((root for root in roots if hermes_home_key(root) != home), roots[0])


def _note_names() -> None:
    """The key is resolved, and the trap registry can name a linked home by its link: keep the names in use."""
    from hermes_constants import fleet_home_for, get_process_hermes_home, get_hermes_home

    for named in (get_hermes_home(), get_process_hermes_home()):
        if str(named) not in _NAMED:
            _NAMED.update((str(path), os.path.realpath(path)) for path in (fleet_home_for(named), named))


def _refresh(home: str, root: str) -> None:
    if not _LOAD.acquire(timeout=0 if home in _VIEWS else _FIRST_LOAD_WAIT_S):
        return
    _LOCAL.busy = True
    failed, wait = [], _RECHECK_S
    try:
        if time.monotonic() < _DUE.get(home, 0.0):  # loaded while this thread waited
            return
        _note_names()
        traps = _trap_paths(Path(root))
        for directory in dict.fromkeys((home, root)):
            failed += _read_directory(directory, _HELD.setdefault(directory, _Held()), traps)
        own, shared = _HELD[home], _HELD[root]
        if home in _GIVEN:
            _hold(own, list(_GIVEN[home].items()))
            del _GIVEN[home]
        sizes = (len(own.strong), len(own.weak), len(shared.strong))
        if _VIEWS.get(home, _NONE).sizes != sizes:
            _VIEWS[home] = HomeValues(tuple(sorted(own.strong | shared.strong, key=len, reverse=True)),
                                      whole_tokens(own.weak), sizes)
    except ImportError:  # a line logged while hermes_cli is still being imported: ask again soon
        wait = _RECHECK_S / 20
    except Exception as exc:  # health: allow BLE001 -- a masking call must not fail; what is held stays masked
        failed.append(type(exc).__name__)
    finally:
        _DUE[home] = max(_DUE.get(home, 0.0), time.monotonic() + wait)
        _LOCAL.busy = False
        _LOAD.release()
        for name in set(failed) - _FAILED:  # after the release: a log handler can be waiting for this load
            _FAILED.add(name)
            logger.warning("home-file mask: %s not read, the values already held stay masked", name)


def _read_directory(directory: str, held: _Held, traps: frozenset[str]) -> list[str]:
    """Add what *directory*'s changed files hold to *held*; the names that could not be read."""
    failed, policy = [], _current_policy()
    for name in FILES:
        if name == "config.yaml" and policy is not None and policy.ignore_user_config:
            continue
        path = os.path.join(directory, name)
        try:
            if _is_trap(path, traps):
                continue
            st = os.stat(path)
            signature = (st.st_mtime_ns, st.st_size, st.st_ino)
            if held.signatures.get(name) == signature or not stat.S_ISREG(st.st_mode):  # a FIFO blocks its reader
                continue
            _hold(held, _credentials(name, Path(path)))
        except FileNotFoundError:
            continue
        except ImportError:
            raise
        except Exception as exc:  # health: allow BLE001 -- unreadable, half-written or malformed: keep what is held
            failed.append(name)
            if isinstance(exc, OSError):  # looked at again next time, a malformed one once it changes
                continue
        held.signatures[name] = signature
    return failed


def _hold(held: _Held, items: list[tuple[str, str]]) -> None:
    from agent.redact_secret_sources import _MIN_VALUE_CHARS, _Applied, _exact_forms  # it imports this module

    for item in items:
        for form in _exact_forms(_Applied(dict([item]), _MIN_VALUE_CHARS)):
            weak = len(form) < _BOUNDED_UNDER or _LOWER_WORDS_RE.fullmatch(form)
            (held.weak if weak else held.strong).add(form)


def _credentials(name: str, path: Path) -> list[tuple[str, str]]:
    """(variable name, value) of every credential in a file. A JSON or YAML value has passed the key rule already and
    gets a plain secret name, so only the value's own floor (length, a single word, a host) is left to judge."""
    from hermes_cli.config import _is_secret_config_key
    from hermes_cli.config_backend import FileBackend  # this file, whatever backend serves the settings
    from hermes_cli.dotenv_parser import decode_dotenv_bytes, parse_dotenv_text

    if name == ".env":
        items = parse_dotenv_text(decode_dotenv_bytes(path.read_bytes()))
    else:
        document = FileBackend.read_path(path) if name == "config.yaml" else json.loads(path.read_text(encoding="utf-8-sig"))
        items = [("API_TOKEN", value) for key, value in _leaves(document) if _is_secret_config_key(key)]
    return [(key, value) for key, value in items if value and not _REFERENCE_RE.match(value)]


def _skipped_a_line(path: Path) -> bool:
    """Whether the parser passed over a line of this ``.env``: one it could not read (an unclosed quote), which it only
    logs, or one without ``=``, the rest of a value that was cut in two."""
    from hermes_cli.dotenv_parser import decode_dotenv_bytes, parse_dotenv_bindings_text

    return any(b.error or b.key is not None and b.value is None
               for b in parse_dotenv_bindings_text(decode_dotenv_bytes(path.read_bytes())))


def _leaves(node: Any, key: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(node, dict):
        for name, child in node.items():
            yield from _leaves(child, str(name))
    elif isinstance(node, list):
        for child in node:
            yield from _leaves(child, key)
    elif isinstance(node, str):
        yield key, node


def _trap_paths(root: Path) -> frozenset[str]:
    """Every path the fleet's trap registry names (hermes-home ``hooks/gate_decoy.py`` reads the same fields). No
    registry: no traps. One that cannot be read raises, and then no file is opened."""
    try:
        data = json.loads(root.joinpath(*_TRAP_REGISTRY).read_bytes())
    except FileNotFoundError:
        return frozenset()
    rows = [*data.get("audit", ()), *data.get("canaries", ())]
    words = [word for row in rows for word in (row.get("path") or "", *_PATH_WORD_RE.findall(row.get("location") or ""))]
    return frozenset(_canonical(word) for word in words if "/" in word.strip("/"))


def _canonical(path: str) -> str:
    return posixpath.normpath(_USER_HOME_RE.sub("~", path.strip()))


def _is_trap(path: str, traps: frozenset[str]) -> bool:
    """Whether *path*, or a link it goes through, is a trap. Each step is compared before the next one is read."""
    for _ in range(16 if traps else 0):
        real = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))  # through linked folders
        names = [name + real[len(home):] for name, home in _NAMED.items() if real.startswith(os.path.join(home, ""))]
        if not traps.isdisjoint(map(_canonical, (path, real, *names))):
            return True
        if not os.path.islink(real):
            return False
        path = os.path.join(os.path.dirname(real), os.readlink(real))
    return bool(traps)
