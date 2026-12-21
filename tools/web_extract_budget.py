"""Daily URL budget for PAID web_extract: one ledger and one cap per host (t_89784cea).

web_search has ``web.search_daily_budget`` (tools/web_search_budget.py); before this module nothing
counted extract, so one caller could drain the Firecrawl plan through web_extract alone.

The ledger is ``<hermes root>/state/web_extract_budget.json``, shared by every profile on the host,
read-modify-written by web_search_budget's ``_ledger`` (the repo's portable file lock plus an atomic
replace; one helper for both ledgers). The cap is ``web.extract_daily_budget`` in the ROOT
config.yaml only (default 1000; 0 disables). The count is per host: the true daily ceiling is the
cap times the number of hosts that hold a paid extract key.

Each ledger entry is a caller tree (web_search_budget.caller(): the root session of a delegate_task
tree, with its delegation id and card). One tree may spend ``CALLER_SHARE`` of the cap. Admission
(:func:`admit`) checks and counts a batch in one locked step, so concurrent processes cannot overrun.

The tool only counts and refuses. It has no per-tree stop like web_search's ``STOP_AFTER`` and keeps
no refusal tally: a refused batch goes to the fallbacks below. Paging at 80 % and at exhaustion lives in a hermes-home cron that
reads every host's ledgers.

After a refusal every URL of the batch gets an error entry naming the setting; ``_dispatch_extract``
then treats it as a failed batch: a keyed fallback that is not billed (self-hosted, free tier)
serves it, a billed fallback is refused by the same count, and with ``web.keyless_rescue`` on the
keyless ring serves it.

Billed: Firecrawl on its keyed route, a ring vendor (Exa, Parallel, Keenable, Tavily) on its keyed
route, or any other vendor in ``web_search_budget.PAID_PROVIDERS``. An anonymous (keyless / free
tier) route bills nothing and is not counted.
"""
from __future__ import annotations

import logging
from typing import Optional

from tools import web_search_budget as _wsb
from tools.web_search_budget import PAID_PROVIDERS

logger = logging.getLogger(__name__)

LEDGER = "web_extract_budget.json"
# 1000: Studio transcripts 2026-12-07..20 asked for 258-707 extract URLs a day (all profiles), so a
# normal day stays under the 80 % page; the 12-21 drain sent 4,002 URLs to Firecrawl by 15:20Z.
DEFAULT_DAILY_BUDGET = 1000
# Operator's choice (Apollo, 2026-12-21): one delegate_task tree may spend 30 % of the day's cap
# (300 of 1000). The largest normal tree in those 14 days asked for 209; the 12-21 runaway, 782.
CALLER_SHARE = 0.3
# Vendors that can route an extract through an anonymous endpoint, and the key that makes it keyed.
_KEY_VARS = {"exa": "EXA_API_KEY", "parallel": "PARALLEL_API_KEY", "keenable": "KEENABLE_API_KEY",
             "tavily": "TAVILY_API_KEY"}


def _budget() -> int:
    return _wsb.root_cap("extract_daily_budget", DEFAULT_DAILY_BUDGET)


def _caller_cap(cap: int) -> int:
    """URLs one caller tree may send today; 0 = no per-tree cap."""
    if cap <= 0 or CALLER_SHARE <= 0 or CALLER_SHARE >= 1:
        return 0
    return max(1, int(cap * CALLER_SHARE))


def billed(provider_name: str) -> bool:
    """True when an extract through ``provider_name`` spends a paid plan (its keyed route)."""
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
    return provider_name in PAID_PROVIDERS


def admit(provider_name: str, n_urls: int) -> Optional[str]:
    """Count ``n_urls`` billed extract URLs for the caller tree, or refuse the whole batch.

    Returns None when admitted (and counted) or when the route is not billed; else the refusal."""
    if n_urls <= 0 or not billed(provider_name):
        return None
    cap = _budget()
    if cap <= 0:
        return None
    who = _wsb.caller()
    ccap = _caller_cap(cap)
    try:
        with _wsb._ledger(LEDGER) as (_, d):
            used = sum(d["counts"].values())
            entry = _wsb._entry(d, who)
            mine = int(entry.get("count", 0))
            if used + n_urls > cap:
                why = f"this host's paid extract budget is spent ({used}/{cap} URLs today, web.extract_daily_budget)"
            elif ccap and mine + n_urls > ccap:
                why = (f"this caller tree used its share ({mine}/{ccap} URLs, CALLER_SHARE={CALLER_SHARE} "
                       f"of {cap})")
            else:
                d["counts"][provider_name] = d["counts"].get(provider_name, 0) + n_urls
                entry["count"] = mine + n_urls
                logger.info("web_extract budget: counted %d URL(s) via %s %d/%d [%s]",
                            n_urls, provider_name, used + n_urls, cap, who.label())
                return None
            msg = (f"web_extract refused '{provider_name}' for {n_urls} URL(s): {why}; resets {_wsb._reset_at()}; "
                   f"top caller trees: {_wsb._top3(d)}")
    except _wsb.LedgerUnreadable as exc:  # fail toward the cap; counted nowhere
        msg = f"web_extract refused '{provider_name}' for {n_urls} URL(s): {exc}; nothing counted"
    logger.warning("%s [%s]", msg, who.label())
    return msg
