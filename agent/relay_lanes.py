"""Which provider names are Claude relay-backed lanes (t_d780729d).

Every Claude lane reaches the same subscriptions through a relay that already
knows each seat's state (Ace 2026-11-12 11:35: "a unified system that they all
report to and update"). What the harness learns about a seat's remaining usage
on one lane name therefore must not be kept as that lane's own verdict: a
stored per-lane "exhausted" disagrees with every other lane name of the same
pool the moment the relay rotates. Per-lane facts stay instrumentation (turns
db, logs); a routing decision on these lanes comes from the relay's answer.

The names follow the lane grammar (hermes-home ``lane-names.json``, v2):
``claude-<a|b|c|d>[t|h|s|a]<p|l><x|r>[f|s][-N]``. An ``r`` face is a pooled
relay door (no ``-N``); an ``x`` face with ``-N`` is a pin onto one seat.
"""

from __future__ import annotations

import re
from typing import Optional, Tuple

_LANE_RE = re.compile(r"^claude-([abcd])([thsa]?)([pl])([xr])([fs]?)(?:-(\d+))?$")
# The pins whose -N names the sub that serves them, so the name alone attributes a call (modes per
# family). Family c (the CLI front) names no sub by its N. Mirrors hermes-home
# scripts/subs_data/registry.py _PINNED_LANE_RE (t_f2fc31f6: claude-dtlx-N went live 2026-10-02
# and recorded NULL under the old [ab]px form).
SEAT_PIN_RE = re.compile(r"^claude-(?:a|b[thsa]?|d[ths]?)[pl]x[fs]?-\d+$")
# Pooled faces whose spelling predates the grammar.
_LEGACY_POOLED = frozenset({"claude-bpr-tui"})


def _parse(provider: Optional[str]):
    return _LANE_RE.fullmatch(str(provider or "").strip().lower())


def is_relay_pooled(provider: Optional[str]) -> bool:
    """A pooled relay door (``claude-apr``, ``claude-alr``, ``claude-dtlr`` ...)."""
    p = str(provider or "").strip().lower()
    if p in _LEGACY_POOLED:
        return True
    m = _parse(p)
    return bool(m) and m.group(4) == "r" and m.group(6) is None


def is_relay_pinned(provider: Optional[str]) -> bool:
    """A pin onto one seat of the relay's pool (``claude-apx-7``, ``claude-bpx-12``)."""
    m = _parse(provider)
    return bool(m) and m.group(4) == "x" and m.group(6) is not None


def box_pin(provider: Optional[str]) -> Optional[Tuple[str, int]]:
    """``("b", 16)`` for ``claude-bpx-16``: a plain apx / bpx / cpx pin, served by box N itself.
    None for every other pin (``claude-alx-26``, ``claude-dtlx-7``) and for pooled doors."""
    m = _parse(provider)
    if not m or m.group(6) is None or m.group(1) not in "abc" or m.group(2, 3, 4, 5) != ("", "p", "x", ""):
        return None
    return m.group(1), int(m.group(6))


def is_relay_backed(provider: Optional[str]) -> bool:
    """Any Claude lane whose seat state the relay owns: pooled door or seat pin."""
    return is_relay_pooled(provider) or is_relay_pinned(provider)


_TABLE_MEMO: dict = {}


def _lane_table() -> Optional[dict]:
    """``$HERMES_HOME/plugins/model-providers/lane-names.json`` (hermes-home), memoised on mtime; None
    when absent or unreadable."""
    import json

    try:
        from hermes_constants import get_hermes_home

        path = get_hermes_home() / "plugins" / "model-providers" / "lane-names.json"
        stamp = (str(path), path.stat().st_mtime_ns)
    except Exception:
        return None
    if _TABLE_MEMO.get("stamp") != stamp:
        try:
            table = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            table = None
        _TABLE_MEMO.update(stamp=stamp, table=table if isinstance(table, dict) else None)
    return _TABLE_MEMO["table"]


def is_subscription_lane(provider: Optional[str]) -> bool:
    """A lane-name-table lane billed by a subscription seat: its family has no ``kind: api``.

    Subscription lanes meter 5m and 1h cache writes the same (Ace 2026-10-16); an ``api`` family
    (``e``: claude-elr/epr/elx-N, metered API credit) pays per token. Anything the table does not
    name (no table, a non-grammar provider such as ``anthropic`` or ``openrouter``) is False:
    unknown billing is treated as per-token."""
    table = _lane_table()
    name = str(provider or "").strip().lower()
    if not table or not name:
        return False
    try:
        for alias in table.get("aliases") or ():
            if alias.get("old") == name:
                name = str(alias.get("new") or "")
                break
        else:
            for alias in table.get("alias_templates") or ():
                head, sep, tail = str(alias.get("old") or "").partition("{n}")
                m = re.fullmatch(re.escape(head) + r"(\d+)" + re.escape(tail), name) if sep else None
                if m:
                    name = str(alias.get("new") or "").replace("{n}", m.group(1))
                    break
        families = table.get("families") or {}
        cls = lambda d: "[" + "".join(sorted(d)) + "]" if d else "(?!)"  # noqa: E731
        m = re.fullmatch(
            re.escape(str(table.get("prefix") or "")) + f"({cls(families)}){cls(table.get('modes') or {})}?"
            + f"{cls(table.get('hosts') or {})}{cls(table.get('faces') or {})}"
            + f"{cls(table.get('harnesses') or {})}?(?:-\\d+)?", name)
        if not m:
            return False
        return (families.get(m.group(1)) or {}).get("kind") != "api"
    except Exception:
        return False
