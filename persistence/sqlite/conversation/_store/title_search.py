"""Fork: rank stored sessions by title, channel/thread name and platform (the dashboard search's title lane).

Upstream's ``SessionQuery.search_text`` matches one phrase against titles and ids, newest first. This lane also reads
``display_name`` (the gateway's presentation path, e.g. ``"Daemonarchy / #general / My Thread"``) and the platform, and ranks,
so ``"general discord"`` surfaces that channel's sessions although no title mentions it.
"""
from __future__ import annotations

from typing import Any

from hermes_state_ext import (
    _session_title_search_like, _session_title_search_platform_sources, _session_title_search_score,
)

from ..._holder import StoreHolder
from .sessions import _delegate_from_json
from .sql_common import _LISTABLE_CHILD_SQL


def search_session_ids_by_title(holder: StoreHolder, query: str, *, limit: int = 20,
                                include_archived: bool = True) -> list[str]:
    """Ids of the surfaced sessions matching *query*, best first.

    Per-token with partial credit: a token counts when it hits the title, the display path or the platform
    name/alias. More matched tokens rank first; ties break on where the best match landed (whole-phrase title
    exact > prefix > substring > token in title > token in the display path > platform only), then recency.
    Only listable rows (no sub-agent runs or compression continuations: the sidebar's visibility contract).
    A plain ``LIKE`` scan is deliberate: ``sessions`` is tens of thousands of rows at most.
    """
    needle = (query or "").strip().lower()
    if not needle or limit <= 0:
        return []
    tokens = needle.split()
    matches: list[str] = []
    params: list[Any] = []
    for token in tokens:
        for column in ("s.title", "s.display_name"):
            matches.append(f"LOWER(COALESCE({column}, '')) LIKE ? ESCAPE '\\'")
            params.append(_session_title_search_like(token))
    if platforms := _session_title_search_platform_sources(tokens):
        matches.append(f"s.source IN ({','.join('?' for _ in platforms)})")
        params.extend(platforms)
    where = [
        f"({' OR '.join(matches)})",
        # Findable rows carry human-facing text: a title or a display path.
        "(COALESCE(TRIM(s.title), '') != '' OR COALESCE(TRIM(s.display_name), '') != '')",
        _LISTABLE_CHILD_SQL,
        f"{_delegate_from_json('s.model_config')} IS NULL",
    ]
    if not include_archived:
        where.append("s.archived = 0")
    with holder._read_ctx() as conn:
        rows = conn.execute(
            f"SELECT s.id, s.title, s.display_name, s.source FROM sessions s WHERE {' AND '.join(where)} "
            "ORDER BY s.started_at DESC LIMIT ?",
            [*params, max(limit * 8, 80)],
        ).fetchall()
    scored = [(_session_title_search_score(row, tokens, needle), row["id"]) for row in rows]  # stable: newest first
    return [sid for score, sid in sorted(scored, key=lambda item: item[0]) if score[0] != 0][:limit]
