"""Fleet skill-tier helpers for the curator (own-profile skills only).

The curator no longer moves, archives, splits or commits anything in the shared skills tree
(skills-shared/): Ace ruled on 2026-12-01 (Discord 1577551686237683752) that the automatic 120-day
archive is withdrawn and that ``<group>-aux`` is the last rung, which the weekly tier sweep owns.
What stays here is what the own-profile archive path reads on a fleet tree: the tier windows from
``scripts/lib/skill_tier.py``, the archive gate, and the one #logs line per archive batch.
"""

from __future__ import annotations

import contextlib
import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)


def _fleet_child_env(root: Path) -> Dict[str, str]:
    """Exact-inherit env for the fleet gate/mover scripts, pointed at *root*."""
    from hermes_constants import FLEET_HOME_ENV
    from tools.environments.local import build_subprocess_env

    return build_subprocess_env(scrub_secrets=False, inherit_profile_home=False,
                                extra={FLEET_HOME_ENV: str(root)})


def _shared_root() -> Path:
    from agent.skill_utils import get_shared_skills_root

    return get_shared_skills_root()


# The tier windows live in the fleet's scripts/lib/skill_tier.py, no copy here. On a fleet tree they set
# the curator's stale/archive windows for OWN-PROFILE skills; an own-profile archive also passes
# scripts/skill-archive-gate.py (no inbound pointer, pin or manifest listing). Nothing is ever deleted.
SKILL_TIER_LIB = ("scripts", "lib", "skill_tier.py")
ARCHIVE_GATE_SCRIPT = ("scripts", "skill-archive-gate.py")
NOTIFY_SCRIPT = ("scripts", "notify.py")
LOGS_CHANNEL = "1480525090331561984"  # fleet #logs (== cron/fork_ext/logs_digest_gate.LOGS_CHAT)


def _load_skill_tier(fleet_root: Path):
    """The fleet's ONE tier module (``<root>/scripts/lib/skill_tier.py``): both windows + the last-used reader."""
    import importlib.util

    path = fleet_root.joinpath(*SKILL_TIER_LIB)
    spec = importlib.util.spec_from_file_location("_fleet_skill_tier", path)
    if spec is None or spec.loader is None or not path.is_file():
        raise ImportError(f"no skill_tier module at {path}")
    mod = importlib.util.module_from_spec(spec)
    # Register before exec: a @dataclass in the module looks its own module up in sys.modules while the
    # class body runs, and an unregistered module raised AttributeError ('NoneType' ... '__dict__').
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(spec.name, None)  # Prism 4b41fb473877: no half-built module left behind
        raise
    return mod


def fleet_root() -> Path:
    return _shared_root().resolve().parent


def ladder_days(root: Optional[Path] = None) -> Tuple[float, float]:
    """(stale days, archive days) from the fleet tier module. Raises when it (or the archive constant)
    is missing: no window, no move."""
    tier = _load_skill_tier(root or fleet_root())
    return float(tier.DEFAULT_IDLE_DAYS), float(tier.DEFAULT_ARCHIVE_DAYS)


# --- archive gate + batch reporting -------------------------------------------------------------

_batch: Optional[Dict[str, Any]] = None


def archive_gate(names: Iterable[str], root: Optional[Path] = None) -> Dict[str, Tuple[bool, List[str]]]:
    """{name: (archivable, blockers)} from ``scripts/skill-archive-gate.py`` (inbound pointers, pins,
    manifests). Fail closed: a missing gate, a non-zero exit or unparseable output blocks every name.
    Inside an :func:`archive_batch` the answers are cached for the batch."""
    names = sorted({n for n in names if n})
    root = root or fleet_root()
    rkey = str(Path(root).resolve())  # Prism 12ed22fe3321: one fleet's verdict never answers another's
    cache = _batch["gate"] if _batch is not None else {}
    todo = [n for n in names if (rkey, n) not in cache]
    if todo:
        script = root.joinpath(*ARCHIVE_GATE_SCRIPT)
        res: Dict[str, Tuple[bool, List[str]]] = {}
        if not script.is_file():
            res = {n: (False, [f"archive gate {script} missing"]) for n in todo}
        else:
            try:
                p = subprocess.run([sys.executable, str(script), "--home", str(root), "--json", *todo],
                                   capture_output=True, text=True, encoding="utf-8", errors="replace",
                                   timeout=300, env=_fleet_child_env(root), stdin=subprocess.DEVNULL)
                doc = json.loads(p.stdout) if p.returncode == 0 else None
                skills = doc.get("skills") if isinstance(doc, dict) else None
                for n in todo:
                    r = (skills or {}).get(n)
                    if isinstance(r, dict) and r.get("archivable") is True:
                        res[n] = (True, [])
                    else:
                        why = (r or {}).get("blockers") if isinstance(r, dict) else None
                        res[n] = (False, list(why or [f"archive gate rc={p.returncode}: "
                                                      f"{(p.stderr or p.stdout).strip()[:200]}"]))
            except (OSError, ValueError, subprocess.TimeoutExpired) as e:
                res = {n: (False, [f"archive gate failed: {type(e).__name__}: {e}"]) for n in todo}
        cache.update({(rkey, n): v for n, v in res.items()})
    return {n: cache[(rkey, n)] for n in names}


@contextlib.contextmanager
def archive_batch(prefetch: Iterable[str] = ()):
    """One curator pass's archives: caches the gate (one scan for the batch) and posts ONE #logs line
    naming every skill archived inside it. Nested use joins the outer batch."""
    global _batch
    if _batch is not None:
        yield _batch
        return
    _batch = {"gate": {}, "archived": []}
    try:
        names = [n for n in prefetch if n]
        if names:
            with contextlib.suppress(Exception):
                archive_gate(names)
        yield _batch
    finally:
        batch, _batch = _batch, None
        if batch["archived"]:
            post_archive_logs(batch["archived"])


def post_archive_logs(moved: List[str], root: Optional[Path] = None) -> bool:
    """One #logs line naming what the curator archived (Ace 02:47 rule). Best-effort, never raises; the
    skill ledger and the .archive copy are the durable record."""
    if not moved:
        return False
    root = root or fleet_root()
    msg = ("curator archived %d skill(s), idle 120d+, unpointed, unpinned, unmanifested (restorable; nothing "
           "deleted): %s" % (len(moved), ", ".join(moved)))
    notify = root.joinpath(*NOTIFY_SCRIPT)
    if not notify.is_file():
        logger.warning("curator: no %s; #logs line not sent: %s", notify, msg)
        return False
    try:
        p = subprocess.run([sys.executable, str(notify), "--channel", "discord", "--target", LOGS_CHANNEL,
                            "--sev", "info", "--send", msg], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning("curator: #logs line not sent (%s): %s", e, msg)
        return False
    if p.returncode != 0:
        logger.warning("curator: #logs line not sent (notify rc=%s): %s", p.returncode, msg)
    return p.returncode == 0


def note_archived(label: str, root: Optional[Path] = None) -> None:
    """Record one archive for the batch's #logs line; outside a batch, post it alone."""
    if _batch is not None:
        _batch["archived"].append(label)
    else:
        post_archive_logs([label], root)


def local_archive_refusal(names: Iterable[str]) -> Optional[str]:
    """Why an OWN-PROFILE skill must not be archived now, else None. On a fleet tree (skill_tier present)
    the archive gate applies (no inbound pointer, pin or manifest listing); on a plain install there is no gate."""
    root = fleet_root()
    if not root.joinpath(*SKILL_TIER_LIB).is_file():
        return None
    blockers = [b for _ok, bs in archive_gate(names, root).values() for b in bs]
    return "; ".join(dict.fromkeys(blockers)) or None
