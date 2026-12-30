"""A launchd job that loads a gateway job again when the update that unloaded it is killed.

``hermes update`` boots the gateway job out so KeepAlive cannot serve the update from a half-moved tree. From
there until the restart nothing but the updater would load it again: a killed update left the gateway down until
someone typed a ``hermes`` command. So a guard is loaded BEFORE the bootout, as a job of its own that launchd
runs and restarts. It waits for the update to end. If the gateway job is not loaded then, it bootstraps it; if it
is, the guard does nothing. Either way it removes itself. An update that restarts the gateway disarms it first.

The guard is ``/bin/sh`` and ``launchctl`` only: a killed update can leave the checkout and its Python half-written.
Its plist is outside ``~/Library/LaunchAgents``: after a logout or a reboot launchd loads the gateway itself.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
from contextlib import suppress
from pathlib import Path

# Never ``ai.hermes.*``: every fleet scan reads that prefix as an installed service (gateway_launchd_runtime).
LABEL_PREFIX = "com.nousresearch.hermes.update-guard."
POLL_S = 5
#: A completion child can outlive a killed updater and still restart the gateway itself. It gets this long.
CHILD_GRACE_S = 45
_LOAD_ATTEMPTS = 60

# $1 domain, $2 gateway label, $3 gateway plist, $4 owners file, $5 own label, $6 own plist, $7 log.
# The owners file has one ``pid|start time`` line per process: the updater first, then its completion child.
_SCRIPT = """
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] update guard for $2: $1" >> "$3"; }
alive() { set -- "$2" $(LC_ALL=C TZ=UTC ps -o lstart= -p "$1" 2>/dev/null); want=$1; shift; [ -n "$want" ] && [ "$*" = "$want" ]; }
waited=0
while [ -f "$4" ]; do
  first= rest=
  while IFS='|' read -r pid born; do
    if alive "$pid" "$born"; then state=1; else state=; fi
    if [ -z "$seen" ]; then first=$state; seen=1; else rest=$rest$state; fi
  done < "$4"
  seen=
  if [ -z "$first" ]; then
    if [ -z "$rest" ] || [ "$waited" -ge @GRACE@ ]; then break; fi
    waited=$((waited + @POLL@))
  fi
  sleep @POLL@
done
if [ -f "$4" ]; then
  tries=0
  until launchctl print "$1/$2" >/dev/null 2>&1; do
    if [ "$tries" -ge @ATTEMPTS@ ]; then log "FAILED: the gateway job could not be loaded" "$2" "$7"; break; fi
    if [ "$tries" -eq 0 ]; then log "the update ended with the gateway job unloaded; loading it" "$2" "$7"; fi
    launchctl bootstrap "$1" "$3" >> "$7" 2>&1
    tries=$((tries + 1))
    sleep 1
    launchctl print "$1/$2" >/dev/null 2>&1 || sleep @POLL@
  done
  rm -f "$4" "$6"
fi
launchctl bootout "$1/$5"
"""


class GuardError(RuntimeError):
    """launchd did not take the guard, so the gateway job must stay loaded."""


#: This process's guards: gateway label -> owners file.
_armed: dict[str, Path] = {}


def _directory() -> Path:
    from hermes_constants import get_default_hermes_root
    return get_default_hermes_root() / "update-guard"


def _born(pid: int) -> str:
    """*pid*'s start time as the guard's own ``ps`` prints it; ``""`` when it cannot be read."""
    with suppress(OSError, subprocess.TimeoutExpired):
        shown = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=10, check=False, stdin=subprocess.DEVNULL,
                               env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
        return " ".join((shown.stdout or "").split())
    return ""


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=30, check=False, stdin=subprocess.DEVNULL)


def _script() -> str:
    return (_SCRIPT.replace("@GRACE@", str(CHILD_GRACE_S)).replace("@POLL@", str(POLL_S))
            .replace("@ATTEMPTS@", str(_LOAD_ATTEMPTS)))


def _guards(label: str) -> list[Path]:
    return sorted(_directory().glob(f"{label}.*.plist"))


def _remove(plist: Path) -> None:
    """Delete one guard's files, then unload it. The files first: a guard without its owners file loads nothing."""
    own_label, domain = LABEL_PREFIX + plist.stem, None
    with suppress(OSError, ValueError, KeyError, IndexError, plistlib.InvalidFileException):
        domain = plistlib.loads(plist.read_bytes())["ProgramArguments"][4]
    for path in (plist.with_suffix(".owners"), plist):
        with suppress(OSError):
            path.unlink()
    if domain:
        with suppress(OSError, subprocess.TimeoutExpired):
            _launchctl("bootout", f"{domain}/{own_label}")


def arm(label: str, domain: str, plist: str | Path) -> None:
    """Load the guard for gateway job *label*, owned by this process. Raises :class:`GuardError` when launchd does
    not take it. A guard a killed update left for the same job is replaced after the new one is loaded."""
    if label in _armed and _armed[label].exists():
        return
    from hermes_constants import get_default_hermes_root
    born = _born(os.getpid())
    if not born:
        raise GuardError("this process's start time could not be read")
    own = _directory() / f"{label}.{os.getpid()}.plist"
    owners, own_label = own.with_suffix(".owners"), LABEL_PREFIX + own.stem
    log = get_default_hermes_root() / "logs" / "launchd-reload.log"
    earlier = [guard for guard in _guards(label) if guard != own]
    try:
        own.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        log.parent.mkdir(parents=True, exist_ok=True)
        owners.write_text(f"{os.getpid()}|{born}\n", encoding="utf-8")
        own.write_bytes(plistlib.dumps({
            "Label": own_label, "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 5,
            "ProgramArguments": ["/bin/sh", "-c", _script(), "hermes-update-guard", domain, label, str(plist),
                                 str(owners), own_label, str(own), str(log)],
        }))
        own.chmod(0o600)  # launchd refuses a definition others can write
        loaded = _launchctl("bootstrap", domain, str(own))
    except (OSError, subprocess.TimeoutExpired) as exc:
        _remove(own)
        raise GuardError(str(exc)) from exc
    if loaded.returncode != 0:
        _remove(own)
        raise GuardError((loaded.stderr or "").strip() or f"launchctl bootstrap exited {loaded.returncode}")
    _armed[label] = owners
    for guard in earlier:
        _remove(guard)


def add_owner(pid: int) -> None:
    """Name the completion child: it can outlive a killed updater and restart the gateway itself."""
    for owners in _armed.values():
        with suppress(OSError), owners.open("a", encoding="utf-8") as handle:
            handle.write(f"{pid}|{_born(pid)}\n")


def disarm(label: str) -> None:
    """The gateway job is loaded again, or was unloaded on purpose: no guard may load it from here on."""
    _armed.pop(label, None)
    for guard in _guards(label):
        _remove(guard)
