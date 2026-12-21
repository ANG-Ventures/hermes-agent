"""Daily spend guard for PAID web search (one count per host: every profile on it shares it).

Firecrawl/Tavily/Exa bill per call; one runaway day (2026-09-08: ~3,190 web calls from a
5-deep delegate tree in 32 min) emptied a monthly pool. This module counts paid-provider
search calls per UTC day in ``<hermes root>/state/web_search_budget.json`` (the host's root home,
not a profile's, so the Studio's default, athena and daedalus profiles share one 300; before
t_be4fe022 each profile had its own) and refuses the
primary once ``web.search_daily_budget`` is reached, so the keyed fallback chain (and
eventually the keyless ring) serves the rest of the day instead of the paid pool going to zero.

Config: ``web.search_daily_budget`` (int, default 300; 0 disables). The cap applies to
providers in ``PAID_PROVIDERS``; free/self-hosted ones (searxng, ddgs, brave-free) are uncounted.

Per caller (t_be4fe022, 2026-12-21: one six-subagent delegation spent the day and then retried
1,155 times against the refusal, and no log line named it):

- every counted search and every refusal is logged with the caller's session id, delegation-tree
  root and kanban card;
- ``web.search_caller_share`` caps what one session, and one delegate_task tree, may spend;
- after ``web.search_refusal_stop`` refused calls in a row a caller gets one terminal error until
  the UTC reset (:func:`stopped`), and web_search runs no keyless rescue for it;
- the day's count crossing 80% and reaching the cap each page #alerts once through
  ``scripts/lib/episode_pager.py`` (one episode per UTC day, naming the top three callers);
- a web_extract of a search-engine results page is billed as ``SERP_EXTRACT``.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger(__name__)

DEFAULT_DAILY_BUDGET = 300
# Defaults and their reasons live beside the config keys in hermes_cli/config_defaults.py.
DEFAULT_CALLER_SHARE = 0.4
DEFAULT_REFUSAL_STOP = 5
PAGE_FRACTION = 0.8
PAID_PROVIDERS = frozenset({"firecrawl", "tavily", "exa", "parallel", "perplexity", "xai", "brave", "serper", "linkup"})
SERP_EXTRACT = "serp_extract"
COUNTED = PAID_PROVIDERS | {SERP_EXTRACT}
PAGER_PRODUCER = "web-search-budget"
_LOCK = threading.Lock()
# Per web_search call: did the budget refuse it, did it count a paid search (see call_scope).
_CALL: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("web_search_budget_call", default=None)


@dataclass(frozen=True)
class Caller:
    session: str
    tree: str
    card: str

    def label(self) -> str:
        return f"session={self.session or '?'} tree={self.tree or '?'} card={self.card or '-'}"


def caller() -> Caller:
    """Who is searching: session id, delegate_task tree root (own session when not delegated), card."""
    session = tree = ""
    try:
        from gateway.session_context import resolve_current_session_id
        session = resolve_current_session_id() or ""
    except Exception:  # noqa: BLE001
        pass
    try:
        from agent.delegation_context import delegation_root_session_id
        tree = delegation_root_session_id()
    except Exception:  # noqa: BLE001
        pass
    card = (os.environ.get("HERMES_KANBAN_TASK") or "").strip()
    return Caller(session=session, tree=tree or session, card=card)


def _web_cfg() -> dict:
    try:
        from tools.web_tools import _load_web_config
        return _load_web_config() or {}
    except Exception:  # noqa: BLE001 — config problems must never break tools
        return {}


def _budget() -> int:
    try:
        return max(0, int(_web_cfg().get("search_daily_budget", DEFAULT_DAILY_BUDGET)))
    except Exception:  # noqa: BLE001
        return DEFAULT_DAILY_BUDGET


def _caller_share() -> float:
    try:
        return float(_web_cfg().get("search_caller_share", DEFAULT_CALLER_SHARE))
    except Exception:  # noqa: BLE001
        return DEFAULT_CALLER_SHARE


def _refusal_stop() -> int:
    try:
        return max(0, int(_web_cfg().get("search_refusal_stop", DEFAULT_REFUSAL_STOP)))
    except Exception:  # noqa: BLE001
        return DEFAULT_REFUSAL_STOP


def _caller_cap(cap: int) -> int:
    """Searches one caller may spend today; 0 = no per-caller cap."""
    share = _caller_share()
    if cap <= 0 or share <= 0 or share >= 1:
        return 0
    return max(1, int(cap * share))


def _state_path() -> Path:
    from hermes_constants import get_default_hermes_root
    p = Path(get_default_hermes_root()) / "state" / "web_search_budget.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _reset_at() -> str:
    """The next UTC midnight as ``00:00 UTC (HH:MM local)``."""
    nxt = (int(time.time()) // 86400 + 1) * 86400
    return f"00:00 UTC ({time.strftime('%H:%M %Z', time.localtime(nxt)).strip()})"


def _read_raw() -> dict:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001 — missing/corrupt file = fresh day
        return {}


def _load() -> dict:
    d = _read_raw()
    if d.get("day") != _today():
        d = {"day": _today(), "counts": {}}
    d.setdefault("counts", {})
    d.setdefault("callers", {})
    d.setdefault("paged", [])
    return d


def _save(d: dict) -> None:
    try:
        from utils import atomic_json_write
        atomic_json_write(_state_path(), d)
    except Exception as exc:  # noqa: BLE001
        logger.debug("web_search_budget write failed: %s", exc)


@contextlib.contextmanager
def _locked() -> Iterator[None]:
    """Thread lock plus a best-effort flock: gateways and workers share the state file."""
    with _LOCK:
        fh = None
        try:
            import fcntl
            lock_path = str(_state_path()) + ".lock"
            fh = open(lock_path, "ab")  # flock only: binary, nothing is read or written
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


def _entry(d: dict, who: Caller) -> dict:
    e = d["callers"].setdefault(who.tree or "?", {"count": 0, "refused": 0, "streak": 0, "sessions": {}, "card": ""})
    if who.card and not e.get("card"):
        e["card"] = who.card
    return e


def _over_share(d: dict, who: Caller, cap: int) -> Optional[str]:
    ccap = _caller_cap(cap)
    if not ccap:
        return None
    e = d["callers"].get(who.tree or "?") or {}
    tree_used = int(e.get("count", 0))
    if tree_used >= ccap:  # a session's count is part of its tree's, so the tree check covers both
        scope = "delegation tree" if who.tree != who.session else "session"
        return f"this {scope} used {tree_used}/{ccap}"
    return None


def budget_exceeded(provider_name: str, who: Optional[Caller] = None) -> Optional[str]:
    """Return a refusal message if ``provider_name`` is counted and today's count has reached the
    budget, or the caller has reached its share; else None. Does not increment."""
    if provider_name not in COUNTED:
        return None
    cap = _budget()
    if cap <= 0:
        return None
    who = who or caller()
    with _locked():
        d = _load()
        used = sum(d["counts"].values())
        share = None if used >= cap else _over_share(d, who, cap)
    if used >= cap:
        msg = (f"web_search daily budget reached ({used}/{cap} paid searches today, UTC); refusing "
               f"'{provider_name}' to protect the paid pool — set web.search_daily_budget to raise it")
        _maybe_page()
    elif share:
        msg = (f"web_search per-caller share reached ({share} of today's {cap} paid searches); refusing "
               f"'{provider_name}' for this caller until {_reset_at()} — the setting is "
               f"web.search_caller_share={_caller_share()}")
    else:
        return None
    logger.warning("%s [%s]", msg, who.label())
    call = _CALL.get()
    if call is not None:
        call["refused"] = True
    return msg


def record_call(provider_name: str, who: Optional[Caller] = None) -> int:
    """Count one paid search for the caller; returns today's total paid count."""
    if provider_name not in COUNTED:
        return 0
    who = who or caller()
    previous = None
    with _locked():
        raw = _read_raw()
        if raw.get("day") and raw.get("day") != _today() and raw.get("paged"):
            previous = raw["day"]
        d = _load()
        d["counts"][provider_name] = d["counts"].get(provider_name, 0) + 1
        e = _entry(d, who)
        e["count"] = int(e.get("count", 0)) + 1
        e["streak"] = 0
        sessions = e.setdefault("sessions", {})
        sessions[who.session or "?"] = int(sessions.get(who.session or "?", 0)) + 1
        total = sum(d["counts"].values())
        _save(d)
    call = _CALL.get()
    if call is not None:
        call["counted"] = True
    cap = _budget()
    logger.info("web_search budget: counted %s %d/%d [%s]", provider_name, total, cap, who.label())
    if previous:
        _dispatch_pager(["clear", "--producer", PAGER_PRODUCER, "--key", previous,
                         "--resolve-text", f"✅ **web_search budget** {previous}: new UTC day, budget reset"])
    if cap:
        _maybe_page()
    return total


def stopped(who: Optional[Caller] = None) -> Optional[str]:
    """The terminal error for a caller refused ``web.search_refusal_stop`` times in a row today."""
    k = _refusal_stop()
    if k <= 0 or _budget() <= 0:
        return None
    who = who or caller()
    with _locked():
        e = _load()["callers"].get(who.tree or "?") or {}
    streak = int(e.get("streak", 0))
    if streak < k:
        return None
    return (f"web_search budget spent until {_reset_at()}: stop searching and report what was not "
            f"searched. This caller was refused {streak} times in a row (web.search_refusal_stop={k}); "
            f"no search will run for it until the reset.")


@contextlib.contextmanager
def call_scope(who: Optional[Caller] = None) -> Iterator[dict]:
    """Wrap one web_search call. The caller sets ``state['served_by_rescue']``/``['success']``; a call
    the budget refused that ended without a paid search and without a keyed provider's answer extends
    the caller's refusal streak."""
    who = who or caller()
    state = {"refused": False, "counted": False, "success": False, "served_by_rescue": False}
    token = _CALL.set(state)
    try:
        yield state
    finally:
        _CALL.reset(token)
        unserved = state["refused"] and not state["counted"] and (state["served_by_rescue"] or not state["success"])
        e = None
        if unserved or state["success"]:
            with _locked():
                d = _load()
                e = _entry(d, who)
                if unserved:
                    e["refused"] = int(e.get("refused", 0)) + 1
                    e["streak"] = int(e.get("streak", 0)) + 1
                    _save(d)
                elif e.get("streak"):  # answered by a vendor (free tier, keyed fallback): not "in a row"
                    e["streak"] = 0
                    _save(d)
            k = _refusal_stop()
            if unserved and k and e["streak"] == k:
                logger.warning("web_search refusal stop: %d refused calls in a row, terminal error until %s [%s]",
                               k, _reset_at(), who.label())


# ── search-engine result pages fetched through web_extract ───────────────────

def is_serp_url(url: str) -> bool:
    """True for a google / bing / duckduckgo / brave search results URL."""
    text = str(url).strip()
    if not re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*://", text):  # schemeless "google.com/search?q=..."
        text = "https://" + text
    try:
        u = urlparse(text)
    except Exception:  # noqa: BLE001
        return False
    host = (u.hostname or "").lower()
    path = u.path or "/"
    query = parse_qs(u.query)
    labels = host.split(".")
    if "google" in labels[:-1] and (path.startswith("/search") or (path in ("/", "/webhp") and "q" in query)):
        return True
    if (host == "bing.com" or host.endswith(".bing.com")) and path.rstrip("/").endswith("/search"):
        return True  # /search, /news/search, /images/search, /videos/search
    if host == "duckduckgo.com" or host.endswith(".duckduckgo.com"):
        return path.startswith(("/html", "/lite")) or "q" in query
    if host == "search.brave.com" and (path.startswith(("/search", "/news", "/images", "/videos")) or "q" in query):
        return True
    return False


# ── #alerts at 80% and at exhaustion ─────────────────────────────────────────

def _maybe_page() -> None:
    cap = _budget()
    if cap <= 0:
        return
    if _pager_script() is None:  # leave the level unpaged, so the next count retries the page
        logger.warning("web_search budget page skipped: episode_pager.py not found")
        return
    with _locked():
        d = _load()
        used = sum(d["counts"].values())
        level = None
        claimed: list = []
        if used >= cap and "100" not in d["paged"]:
            level = "100"
            claimed = [x for x in ("80", "100") if x not in d["paged"]]
        elif used >= int(cap * PAGE_FRACTION + 0.999999) and "80" not in d["paged"]:
            level = "80"
            claimed = ["80"]
        if level is None:
            return
        d["paged"] += claimed  # in-flight claim: no concurrent duplicate; released if the send fails
        _save(d)
    text = _page_text(d, used, cap, level)
    args = ["page", "--producer", PAGER_PRODUCER, "--key", d["day"], "--text", text,
            "--resolve-text", f"✅ **web_search budget** {d['day']}: new UTC day, budget reset"]
    if level == "100":
        args += ["--remind-h", "0"]  # same day's episode: send the exhaustion as its update
    _dispatch_pager(args, release=claimed)


def _title(session_id: str) -> str:
    try:
        from hermes_constants import get_hermes_home
        from hermes_state import SessionDB
        db = SessionDB(db_path=Path(get_hermes_home()) / "state.db", read_only=True)
        try:
            return str(db.get_session_title(session_id) or "")
        finally:
            db.close()
    except Exception:  # noqa: BLE001
        return ""


def top_callers(d: dict, n: int = 3) -> list:
    rows = sorted(d.get("callers", {}).items(), key=lambda kv: (-int(kv[1].get("count", 0)),
                                                                -int(kv[1].get("refused", 0))))
    return rows[:n]


def _page_text(d: dict, used: int, cap: int, level: str) -> str:
    head = ("🔴 **web_search budget spent**" if level == "100"
            else f"🟠 **web_search budget at {int(PAGE_FRACTION * 100)}%**")
    lines = [f"{head} · {used}/{cap} paid searches today (UTC {d['day']}); resets {_reset_at()}",
             "top callers (delegation tree root):"]
    for i, (tree, e) in enumerate(top_callers(d), 1):
        title = _title(tree) or "untitled"
        card = f" · card `{e['card']}`" if e.get("card") else ""
        lines.append(f"{i}. `{tree}` \"{title[:60]}\"{card}: {e.get('count', 0)} searches, "
                     f"{e.get('refused', 0)} refused, {len(e.get('sessions') or {})} session(s)")
    lines.append(f"-# web.search_daily_budget={cap}, web.search_caller_share={_caller_share()}, "
                 f"web.search_refusal_stop={_refusal_stop()}. One episode per UTC day.")
    return "\n".join(lines)


def _pager_script() -> Optional[Path]:
    try:
        from hermes_constants import get_default_hermes_root
        path = get_default_hermes_root() / "scripts" / "lib" / "episode_pager.py"
        return path if path.is_file() else None
    except Exception:  # noqa: BLE001
        return None


def _release_claim(day: str, levels: list) -> None:
    """A page that was not delivered is not paged: the next count or refusal retries it."""
    with _locked():
        d = _load()
        if d["day"] != day:
            return
        d["paged"] = [x for x in d["paged"] if x not in levels]
        _save(d)


def _dispatch_pager(args: list, release: Optional[list] = None) -> None:
    """Run episode_pager.py in a daemon thread (bounded); a missing script is a logged no-op.
    ``release``: the levels claimed for this page, unclaimed when the pager fails or times out."""
    script = _pager_script()
    if script is None:
        logger.warning("web_search budget page skipped: episode_pager.py not found (%s %s)", args[0], args[4])
        return

    def run() -> None:
        try:
            out = subprocess.run([sys.executable, str(script), *args], stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
            logger.info("web_search budget pager %s %s: rc=%s %s", args[0], args[4], out.returncode,
                        (out.stdout or out.stderr or "").strip()[:200])
            ok = out.returncode == 0
        except Exception:  # noqa: BLE001
            logger.error("web_search budget pager %s failed", args[0], exc_info=True)
            ok = False
        if not ok and release:
            _release_claim(args[4], release)

    threading.Thread(target=run, name="web-search-budget-pager", daemon=True).start()
