"""`mem0_gbrain.private_slug_prefixes` for the direct gbrain tools (t_a20680a3).

gbrain_search and gbrain_think are served outside this plugin (the gbrain MCP shim, the fleet-knowledge plugin) and
neither server is told which chat asks. The agent is the only layer that knows, so the filter sits here.

It is `tool_execution` middleware and not a `transform_tool_result` hook: for that hook the first plugin to return a
string wins, so another plugin's note on the same result would hand the model the unfiltered rows.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import weakref
from typing import Any, Callable, Dict, List, Tuple

from tools.registry import tool_error
from hermes_constants import get_hermes_home

from . import gbrain_recall

logger = logging.getLogger(__name__)

_TOOL = re.compile(r"(?:^|__)gbrain_(search|think)$")  # bare (fleet-knowledge) or mcp__<server>__ (the shim)
_ROW = re.compile(r"- \*\*(.+?)\*\*")  # a hit as rail_render.py prints it; its other lines are indented
_EMPTY = ("(no results)", "(empty result)")

_lock = threading.Lock()
# provider -> (profile home, (chat id, thread id))
_chats: "weakref.WeakKeyDictionary[Any, Tuple[str, Tuple[Any, ...]]]" = weakref.WeakKeyDictionary()
_installed: Dict[str, Tuple[Any, Callable[[], Any]]] = {}  # profile home -> (live registration, how to register again)


def track(provider: Any, *chat_ids: Any) -> None:
    """Remember the chat an initialized provider serves; its `_session_id` names the session."""
    with _lock:
        _chats[provider] = str(get_hermes_home()), tuple(i for i in chat_ids if i)


def forget(provider: Any) -> None:
    with _lock:
        _chats.pop(provider, None)


def _hidden(config: Dict[str, Any], session_id: str) -> Tuple[str, ...]:
    """Prefixes the session may not see. A session no provider serves with a chat id is on no list. When a session
    moved to another chat and the old provider still lives, both chats must be listed. ValueError when the setting
    cannot be read."""
    if config.get("_config_unreadable"):
        raise ValueError("mem0.json cannot be read")
    block, raw = gbrain_recall.gbrain_block(config)
    here = str(get_hermes_home())  # a session id is unique within one profile only
    with _lock:
        chats = [ids for p, (home, ids) in _chats.items()
                 if ids and home == here and session_id and p._session_id == session_id]
    try:
        return tuple({p for ids in chats or [()] for p in gbrain_recall.hidden_prefixes(raw, *ids)})
    except ValueError as e:
        raise ValueError(f"{block}.{e}") from e


def _names_hidden(text: str, hidden: Tuple[str, ...]) -> bool:
    """True when a slug under a hidden prefix stands anywhere in the JSON text, also right after an escaped line
    break or tab (the `n` of `\\n` is not part of a word) and in `_italics_`."""
    prefixes = "|".join(map(re.escape, hidden))
    return bool(re.search(rf"(?:(?<![^\W_]|[/-])|(?<=\\[nrt]))(?:{prefixes})", text, re.IGNORECASE))


def _visible_text(text: str, hidden: Tuple[str, ...]) -> Tuple[str, int]:
    """(the rendered hits without the hidden ones, how many were hidden)."""
    if text.strip() in _EMPTY:
        return text, 0
    hits: List[Tuple[str, List[str]]] = []
    for line in text.split("\n"):
        if m := _ROW.match(line):
            hits.append((m[1], [line]))
        elif hits and (not line.strip() or line[0].isspace()):
            hits[-1][1].append(line)
        elif line.strip():
            raise ValueError("search result is not in the known row format")
    kept = [lines for slug, lines in hits if slug != "?" and not slug.lower().startswith(hidden)]
    return "\n".join(line for lines in kept for line in lines) or _EMPTY[0], len(hits) - len(kept)


def _filter_search(doc: Dict[str, Any], hidden: Tuple[str, ...]) -> int:
    """Drop the hidden hits from a search reply in place; returns how many."""
    if "structuredContent" in doc:
        raise ValueError("search result carries a second copy of its rows")
    if isinstance(doc.get("results"), list):  # fleet-knowledge
        rows = doc["results"]
        doc["results"] = [r for r in rows if r.get("slug") and not str(r["slug"]).lower().startswith(hidden)]
        return len(rows) - len(doc["results"])
    doc["result"], dropped = _visible_text(doc["result"], hidden)  # the MCP shim
    return dropped


def filter_result(kind: str, result: Any, hidden: Tuple[str, ...]) -> Any:
    """The tool result a chat may read. Raises on a shape it does not know: the caller withholds it."""
    doc = json.loads(result)
    if kind == "think" or "error" in doc:
        # The answer is already written from its sources, so it is given whole or not at all.
        if not _names_hidden(json.dumps(doc, ensure_ascii=False), hidden):
            return result
        return tool_error("gbrain_think withheld: its sources include pages that are private to another chat. "
                          "Use gbrain_search, which leaves those pages out." if kind == "think" else
                          "gbrain_search failed; the error names pages that are private to another chat")
    dropped = _filter_search(doc, hidden)
    if not dropped:
        return result
    doc["private_pages_hidden"] = dropped
    return json.dumps(doc, ensure_ascii=False)


def register(ctx: Any, load_config: Callable[[], Dict[str, Any]]) -> None:
    """Put the filter on every tool call of this profile. Runs once per provider load."""

    def private_gbrain_pages(tool_name: str = "", session_id: str = "", next_call: Any = None, **_: Any) -> Any:
        tool = _TOOL.search(tool_name)
        if tool is None:
            return next_call()
        try:
            hidden = _hidden(load_config(), session_id)
        except Exception as e:  # health: allow BLE001 -- a filter that cannot be read must never pass for "no filter"
            logger.error("gbrain tool refused: %s", e)
            return tool_error(f"gbrain_{tool[1]} refused: the private-page filter cannot be read ({e})")
        result = next_call()
        if not hidden:
            return result
        try:
            return filter_result(tool[1], result, hidden)
        except Exception as e:  # health: allow BLE001 -- an escaping error would hand the model the unfiltered result
            logger.error("gbrain_%s result withheld: %s", tool[1], type(e).__name__)
            return tool_error(f"gbrain_{tool[1]} result withheld: private pages could not be filtered out of it")

    _install(lambda: ctx.register_middleware("tool_execution", private_gbrain_pages))


def _install(add: Callable[[], Any]) -> None:
    """The new registration goes in before the old one comes out: always one, never a moment with none."""
    home, fresh = str(get_hermes_home()), add()
    with _lock:
        old, _installed[home] = _installed.get(home), (fresh, add)
    if old is not None and old[0] is not None:
        old[0].dispose()


def ensure() -> None:
    """Each turn: put the filter back when a forced plugin reload dropped it. Agents built before the reload go on
    without loading the provider again."""
    with _lock:
        live = _installed.get(str(get_hermes_home()))
    if live is not None and (live[0] is None or not live[0].active):
        _install(live[1])
