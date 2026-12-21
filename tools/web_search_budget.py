"""Daily spend guard for PAID web search: one ledger and one cap per host (t_be4fe022).

Counts paid-provider searches per UTC day in ``<hermes root>/state/web_search_budget.json``,
shared by every profile on the host, and refuses paid providers once the cap is reached, so the
keyed fallbacks (then the keyless ring) serve the rest of the day. The cap is
``web.search_daily_budget`` in the ROOT config.yaml only (default 300; 0 disables). The count is
per host: the true daily ceiling is the cap times the number of hosts that run paid searches.

Each entry is a caller tree (the root session of a delegate_task tree, with its delegation id and
card). One tree may spend ``CALLER_SHARE`` of the cap. After ``STOP_AFTER`` web_search calls in one
tree that returned nothing after a budget refusal (every hop refused or failed, keyless rescue
included; one count per call), web_search returns a hard error until the UTC reset and runs nothing.
A call the keyless path served does not count, so free search keeps serving a spent paid budget.
Paging at 80% and at exhaustion lives in a hermes-home cron that reads every host's ledger.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

from agent.delegation_context import delegation_root_session_id
from gateway.session_context import resolve_current_session_id

logger = logging.getLogger(__name__)

DEFAULT_DAILY_BUDGET = 300
# Operator's choice (Apollo, 2026-12-21): one delegate_task tree may spend at most 40% of the
# day's cap (120 of 300). The largest normal tree in 14 days of Studio web_search calls used 110.
CALLER_SHARE = 0.4
# Operator's choice (Apollo, 2026-12-21): after 3 calls in one tree that returned nothing after a
# budget refusal, the tool stops that tree for the rest of the UTC day (12-21: one tree retried
# 1,155 times after the refusal).
STOP_AFTER = 3
PAID_PROVIDERS = frozenset({"firecrawl", "tavily", "exa", "parallel", "perplexity", "xai", "brave", "serper", "linkup"})
_LOCK = threading.Lock()
# Set by call_scope() for one web_search call; budget_exceeded() marks it refused.
_CALL: contextvars.ContextVar[Optional["_Call"]] = contextvars.ContextVar("web_search_budget_call", default=None)


@dataclass(frozen=True)
class Caller:
    tree: str        # session id of the agent that started the delegate_task tree (own id if none)
    delegation: str  # the delegated child's session id, "" outside a delegation
    card: str

    def label(self) -> str:
        return f"tree={self.tree or '?'} delegation={self.delegation or '-'} card={self.card or '-'}"


def caller() -> Caller:
    import os
    session = resolve_current_session_id() or ""
    root = delegation_root_session_id()
    return Caller(tree=root or session, delegation=session if root and root != session else "",
                  card=(os.environ.get("HERMES_KANBAN_TASK") or "").strip())


def _root() -> Path:
    from hermes_constants import get_default_hermes_root
    return Path(get_default_hermes_root())


def root_cap(key: str, default: int) -> int:
    """``web.<key>`` from the host's ROOT config.yaml only (never a profile's); shared with
    tools/web_extract_budget.py so both caps come from one place."""
    try:
        from hermes_cli.config import read_host_root_config
        cfg = read_host_root_config()
        return max(0, int((cfg.get("web") or {}).get(key, default)))
    except Exception:  # noqa: BLE001 — config problems must never break tools
        return default


def _budget() -> int:
    """The host's cap, from the ROOT config.yaml only (never a profile's)."""
    return root_cap("search_daily_budget", DEFAULT_DAILY_BUDGET)


def _caller_cap(cap: int) -> int:
    """Searches one tree may spend today; 0 = no per-tree cap."""
    if cap <= 0 or CALLER_SHARE <= 0 or CALLER_SHARE >= 1:
        return 0
    return max(1, int(cap * CALLER_SHARE))


def _state_path(home: Optional[Path] = None, name: str = "web_search_budget.json") -> Path:
    p = (home or _root()) / "state" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _reset_at() -> str:
    """The next UTC midnight as ``00:00 UTC (HH:MM local)``."""
    nxt = (int(time.time()) // 86400 + 1) * 86400
    return f"00:00 UTC ({time.strftime('%H:%M %Z', time.localtime(nxt)).strip()})"


class LedgerUnreadable(OSError):
    """The ledger exists but a read failed (not missing, not corrupt); it is left untouched and a
    billed call is refused, counted nowhere (Prism b5ffed065e56)."""


@contextlib.contextmanager
def _ledger(name: str = "web_search_budget.json") -> Iterator[tuple[Path, dict]]:
    """Read-modify-write of the host ledger under the portable cross-process file lock
    (fcntl / msvcrt). If that lock cannot be had, fail closed to this profile's own ledger
    (the pre-t_be4fe022 behaviour) rather than write the shared file unlocked. Rolls over on
    the UTC date. Write back by mutating the yielded dict; it is saved atomically on exit."""
    from utils import atomic_json_write
    from hermes_cli.active_sessions import _FileLock

    with _LOCK:
        path = _state_path(name=name)
        lock: contextlib.AbstractContextManager = _FileLock(path.with_name(path.name + ".lock"))
        try:
            lock.__enter__()
        except Exception:  # noqa: BLE001
            logger.warning("web_search budget: host ledger lock unavailable; using this profile's ledger")
            from hermes_constants import get_hermes_home
            path, lock = _state_path(Path(get_hermes_home()), name), contextlib.nullcontext()
        try:
            try:
                d = json.loads(path.read_text(encoding="utf-8-sig"))
            except (FileNotFoundError, ValueError):  # missing/corrupt file = fresh day
                d = {}
            except OSError as exc:  # transient read error: never start a fresh day over today's counts
                raise LedgerUnreadable(f"budget unreadable ({path.name}: {exc})") from exc
            if d.get("day") != _today():
                d = {"day": _today(), "counts": {}, "callers": {}}
            d.setdefault("counts", {})
            d.setdefault("callers", {})
            before = json.dumps(d, sort_keys=True)
            yield path, d
            if json.dumps(d, sort_keys=True) != before:
                try:
                    atomic_json_write(path, d)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("web_search_budget write failed: %s", exc)
        finally:
            lock.__exit__(None, None, None)


def _entry(d: dict, who: Caller) -> dict:
    e = d["callers"].setdefault(who.tree or "?", {"count": 0, "empty_after_refusal": 0, "delegation": "", "card": ""})
    if who.delegation and not e.get("delegation"):
        e["delegation"] = who.delegation
    if who.card and not e.get("card"):
        e["card"] = who.card
    return e


def _top3(d: dict) -> str:
    rows = sorted(d["callers"].items(), key=lambda kv: -int(kv[1].get("count", 0)))[:3]
    return ", ".join(f"{tree} {e.get('count', 0)}" for tree, e in rows) or "none"


def budget_exceeded(provider_name: str, who: Caller) -> Optional[str]:
    """A one-line refusal if ``provider_name`` is paid and the host's day cap, or the caller tree's
    share, is reached; else None. Marks the current call_scope() refused."""
    if provider_name not in PAID_PROVIDERS:
        return None
    cap = _budget()
    if cap <= 0:
        return None
    try:
        with _ledger() as (_, d):
            used = sum(d["counts"].values())
            tree_used = int((d["callers"].get(who.tree or "?") or {}).get("count", 0))
            ccap = _caller_cap(cap)
            if used >= cap:
                why = f"this host's paid search budget is spent ({used}/{cap} today)"
            elif ccap and tree_used >= ccap:
                why = (f"this caller tree used its share ({tree_used}/{ccap}, CALLER_SHARE={CALLER_SHARE} "
                       f"of {cap})")
            else:
                return None
            msg = (f"web_search refused '{provider_name}': {why}; resets {_reset_at()}; "
                   f"top caller trees: {_top3(d)}")
    except LedgerUnreadable as exc:  # fail toward the cap
        msg = f"web_search refused '{provider_name}': {exc}; nothing counted"
    logger.warning("%s [%s]", msg, who.label())
    call = _CALL.get()
    if call is not None:
        call.refused = True
    return msg


def record_call(provider_name: str, who: Caller) -> int:
    """Count one paid search for the caller tree; returns the host's paid count today."""
    if provider_name not in PAID_PROVIDERS:
        return 0
    try:
        with _ledger() as (_, d):
            d["counts"][provider_name] = d["counts"].get(provider_name, 0) + 1
            _entry(d, who)["count"] += 1
            total = sum(d["counts"].values())
    except LedgerUnreadable as exc:
        logger.warning("web_search budget: %s; %s not counted [%s]", exc, provider_name, who.label())
        return 0
    logger.info("web_search budget: counted %s %d/%d [%s]", provider_name, total, _budget(), who.label())
    return total


def record_empty_after_refusal(who: Caller) -> int:
    """Count one web_search call that returned nothing after a budget refusal; returns the tree's count."""
    try:
        with _ledger() as (_, d):
            e = _entry(d, who)
            e["empty_after_refusal"] = int(e.get("empty_after_refusal", 0)) + 1
            n = e["empty_after_refusal"]
    except LedgerUnreadable as exc:
        logger.warning("web_search budget: %s; empty call not counted [%s]", exc, who.label())
        return 0
    logger.warning("web_search budget: call returned nothing after a refusal (%d/%d) [%s]", n, STOP_AFTER, who.label())
    return n


@dataclass
class _Call:
    refused: bool = False
    result: Optional[dict] = None


@contextlib.contextmanager
def call_scope(who: Caller) -> Iterator[_Call]:
    """One web_search call. Set ``.result``; if any paid hop was refused and the call did not
    succeed (or raised), it counts once toward the tree's stop."""
    call = _Call()
    token = _CALL.set(call)
    try:
        yield call
    finally:
        _CALL.reset(token)
        if call.refused and not (call.result or {}).get("success"):
            record_empty_after_refusal(who)


def stopped(who: Caller) -> Optional[str]:
    """The hard error for a tree with ``STOP_AFTER`` empty refused calls today; None otherwise."""
    if _budget() <= 0:
        return None
    try:
        with _ledger() as (_, d):
            empty = int((d["callers"].get(who.tree or "?") or {}).get("empty_after_refusal", 0))
    except LedgerUnreadable:  # budget_exceeded refuses the paid hops; no stop on an unread count
        return None
    if empty < STOP_AFTER:
        return None
    return (f"STOP: do not call web_search again today. The paid search budget for this task is spent "
            f"until {_reset_at()} ({empty} calls returned nothing after a refusal, STOP_AFTER={STOP_AFTER}); every further call "
            f"fails. Finish with what you have, plan any remaining searches for after the reset, and "
            f"report what was not searched.")
