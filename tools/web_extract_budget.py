"""Daily URL budget for PAID web_extract, one count per host, with #alerts pages at 80 % and 100 %.

web_search has ``web.search_daily_budget`` (tools/web_search_budget.py); before this module nothing
counted extract, so one caller could drain the Firecrawl plan through web_extract alone (t_89784cea).

Scope: one count per HOST. The ledger is ``<hermes root>/state/web_extract_budget.json`` (the host's
root home, not a profile's), so every profile and worker on a host shares one budget, the same
layout the search guard uses (hermes-agent#1172). It is not one fleet-wide count: the true daily
ceiling is ``web.extract_daily_budget`` x the hosts that hold a paid extract key. A single fleet
count needs a counter every pool host can reach on every extract; not built here.

Admission (:func:`admit`) is one read-check-write under a thread lock plus an ``flock`` on
``web_extract_budget.json.lock``, so the gateway, subagents and CLI processes on a host never lose a
count or admit past the cap together. A batch is refused when it would pass the day's cap
(``web.extract_daily_budget``) or the caller's share of it (``web.extract_caller_share``).

What the agent sees after a refusal: every URL of the refused batch gets an error entry naming the
setting. ``_dispatch_extract`` then treats it as a failed batch: a configured keyed fallback that is
NOT billed (self-hosted, free tier) serves it; a billed fallback is refused by the same count; with
``web.keyless_rescue`` on, the keyless ring serves it. Website-policy-blocked URLs are never counted
and keep their policy refusal, so they are never handed to a fallback.

Billed: a vendor in ``web_search_budget.PAID_PROVIDERS`` on its keyed route. A ring vendor or Tavily
routed through its anonymous (keyless / free-tier) endpoint bills nothing and is not counted.

Caller: the delegate_task tree root when known, else the session id (``HERMES_SESSION_ID``), else
the kanban card (``HERMES_KANBAN_TASK``), else ``pid:<n>``. Counts per caller ride in the state file,
the log line and the page.

Pages: the fleet #alerts pager ``scripts/lib/episode_pager.py`` under the running root, keys
``web-extract-budget:80`` and ``web-extract-budget:100``, once per day each; both clear on the first
counted URL of the next day. A missing pager script (non-fleet install) is a logged no-op.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Iterator, Optional

from tools.web_search_budget import PAID_PROVIDERS

logger = logging.getLogger(__name__)

# Defaults and their reasons are written beside the config keys in hermes_cli/config_defaults.py.
DEFAULT_DAILY_BUDGET = 1000
DEFAULT_CALLER_SHARE = 0.3
PRODUCER = "web-extract-budget"
LEVELS = (80, 100)
_LOCK = threading.Lock()
# Vendors that can route an extract through an anonymous endpoint, and the key that makes it keyed.
_KEY_VARS = {"exa": "EXA_API_KEY", "parallel": "PARALLEL_API_KEY", "keenable": "KEENABLE_API_KEY",
             "tavily": "TAVILY_API_KEY"}


def _web_cfg() -> dict:
    try:
        from tools.web_tools import _load_web_config
        return _load_web_config() or {}
    except Exception:  # noqa: BLE001 — config problems must never break tools
        return {}


def _budget() -> int:
    try:
        return max(0, int(_web_cfg().get("extract_daily_budget", DEFAULT_DAILY_BUDGET)))
    except Exception:  # noqa: BLE001
        return DEFAULT_DAILY_BUDGET


def _caller_share() -> float:
    try:
        return float(_web_cfg().get("extract_caller_share", DEFAULT_CALLER_SHARE))
    except Exception:  # noqa: BLE001
        return DEFAULT_CALLER_SHARE


def _caller_cap(cap: int) -> int:
    """URLs one caller may send today; 0 = no per-caller cap (share <= 0 or >= 1)."""
    share = _caller_share()
    if cap <= 0 or share <= 0 or share >= 1:
        return 0
    return max(1, int(cap * share))


def _state_path() -> Path:
    from hermes_constants import get_default_hermes_root
    p = Path(get_default_hermes_root()) / "state" / "web_extract_budget.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def billed(provider_name: str) -> bool:
    """True when an extract through ``provider_name`` spends a paid plan (its keyed route)."""
    if provider_name not in PAID_PROVIDERS:
        return False
    try:
        if provider_name == "firecrawl":
            from plugins.web.firecrawl.provider import _use_keyless_ring
            return not _use_keyless_ring()
        if provider_name in _KEY_VARS:
            from agent.web_search_provider import get_provider_env
            from plugins.web.keyless_mcp import use_keyless
            return not use_keyless(provider_name, get_provider_env(_KEY_VARS[provider_name]) or "")
    except Exception:  # noqa: BLE001 — unknown route: count it (fail toward the cap)
        logger.debug("web_extract budget: route of %s unknown, counting it", provider_name, exc_info=True)
    return True


def _caller() -> str:
    tree = sid = ""
    try:
        from agent import delegation_context as _dc
        root = getattr(_dc, "delegation_root_session_id", None)  # hermes-agent#1172
        tree = root() if callable(root) else ""
    except Exception:  # noqa: BLE001
        pass
    try:
        from gateway.session_context import get_session_env
        sid = get_session_env("HERMES_SESSION_ID", "")
    except Exception:  # noqa: BLE001
        sid = os.getenv("HERMES_SESSION_ID", "")
    return tree or sid or os.getenv("HERMES_KANBAN_TASK", "") or f"pid:{os.getpid()}"


def _pager(verb: str, key: str, text: str) -> None:
    """Fire-and-forget ``episode_pager.py page|clear``; never raises, never blocks the tool call."""
    try:
        from hermes_constants import get_default_hermes_root
        script = get_default_hermes_root() / "scripts" / "lib" / "episode_pager.py"
        if not script.is_file():
            logger.warning("web_extract budget %s %s not sent: episode_pager.py not found", verb, key)
            return
        flag = "--text" if verb == "page" else "--resolve-text"
        subprocess.Popen(  # noqa: S603 — fixed argv, our own pager
            [sys.executable, str(script), verb, "--producer", PRODUCER, "--key", key, flag, text],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
    except Exception:  # noqa: BLE001
        logger.error("web_extract budget %s %s not dispatched", verb, key, exc_info=True)


@contextlib.contextmanager
def _locked() -> Iterator[None]:
    """Thread lock plus an exclusive ``flock``: separate processes on a host share the ledger."""
    with _LOCK:
        fh = None
        try:
            import fcntl
            fh = open(str(_state_path()) + ".lock", "a", encoding="utf-8")  # windows-footgun: ok — append-only lock handle for flock, never read or written
            fcntl.flock(fh, fcntl.LOCK_EX)
        except Exception:  # noqa: BLE001 — no fcntl (Windows) or unwritable: thread lock only
            if fh is not None:
                fh.close()
            fh = None
        try:
            yield
        finally:
            if fh is not None:
                fh.close()


def _load() -> dict:
    """Today's state. A file from an earlier day is returned as a fresh day carrying
    ``to_clear`` (that day's paged levels) so the next write sends their RESOLVED lines."""
    try:
        d = json.loads(_state_path().read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001 — missing/corrupt file = fresh day
        d = {}
    if d.get("day") == _today():
        d.setdefault("counts", {}); d.setdefault("callers", {}); d.setdefault("paged", [])
        return d
    stale = list(d.get("paged") or []) + list(d.get("to_clear") or [])
    return {"day": _today(), "counts": {}, "callers": {}, "paged": [], "to_clear": sorted(set(stale))}


def _save(d: dict) -> None:
    try:
        from utils import atomic_json_write
        atomic_json_write(_state_path(), d)
    except Exception as exc:  # noqa: BLE001
        logger.warning("web_extract_budget write failed: %s", exc)


def _top_callers(d: dict, n: int = 3) -> str:
    top = sorted(d["callers"].items(), key=lambda kv: -kv[1])[:n]
    return ", ".join(f"`{c}` {k}" for c, k in top) or "none"


def _page_levels(d: dict, used: int, cap: int, force_full: bool = False) -> None:
    """Page each level reached and not yet paged today. Caller holds the lock and saves ``d``."""
    for level in LEVELS:
        reached = used * 100 >= cap * level or (force_full and level == 100)
        if not reached or level in d["paged"]:
            continue
        d["paged"].append(level)
        what = "REFUSING paid extract for the rest of the UTC day" if level == 100 else \
            "paid extract still served"
        _pager("page", f"{PRODUCER}:{level}",
               f"🟠 **web_extract daily budget {level}%** · {used}/{cap} paid URLs today (UTC) on this host, "
               f"{what}. Top callers: {_top_callers(d)}. Knob: web.extract_daily_budget. "
               f"-# Clears on the first extract of the next UTC day.")


def _flush_clears(d: dict) -> None:
    for level in d.pop("to_clear", []) or []:
        _pager("clear", f"{PRODUCER}:{level}",
               f"✅ **web_extract daily budget {level}%** cleared: new UTC day {d['day']}")


def admit(provider_name: str, n_urls: int, caller: Optional[str] = None) -> Optional[str]:
    """Count ``n_urls`` billed extract URLs for the caller, or refuse the whole batch.

    Returns None when admitted (and counted) or when the route is not billed; else the refusal
    text. Check and count happen in one locked step, so concurrent processes cannot overrun."""
    if n_urls <= 0 or not billed(provider_name):
        return None
    cap = _budget()
    if cap <= 0:
        return None
    who = caller or _caller()
    ccap = _caller_cap(cap)
    with _locked():
        d = _load()
        _flush_clears(d)
        used = sum(d["counts"].values())
        mine = int(d["callers"].get(who, 0))
        if used + n_urls > cap:
            if 100 not in d["paged"]:
                _page_levels(d, used, cap, force_full=True)
            _save(d)
            msg = (f"web_extract daily budget reached ({used}/{cap} paid URLs today on this host, UTC; "
                   f"this call asked for {n_urls}); refusing '{provider_name}' to protect the paid plan — "
                   f"set web.extract_daily_budget to raise it")
        elif ccap and mine + n_urls > ccap:
            _save(d)
            msg = (f"web_extract per-caller share reached (caller `{who}` used {mine}/{ccap} of today's "
                   f"{cap} paid URLs; this call asked for {n_urls}); refusing '{provider_name}' for this "
                   f"caller until 00:00 UTC — the setting is web.extract_caller_share")
        else:
            d["counts"][provider_name] = d["counts"].get(provider_name, 0) + n_urls
            d["callers"][who] = mine + n_urls
            total = used + n_urls
            _page_levels(d, total, cap)
            _save(d)
            logger.info("web_extract budget: %d URL(s) via %s by %s (%d/%d today, caller %d/%s)",
                        n_urls, provider_name, who, total, cap, mine + n_urls, ccap or "-")
            return None
    logger.warning("%s [caller=%s]", msg, who)
    return msg
