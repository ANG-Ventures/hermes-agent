"""Hindsight side of the mem0 plugin (mem0.json ``backend`` / ``recall_backend``; README "Backends").

Never imported while both are ``mem0``. ``HindsightClient`` has the ``_DirectRestMem0Client`` interface
over Hindsight v1.3.2 plus our ``POST /ext/fleet/recall`` route (mem0-selfhost-deploy ``hindsight/``),
so the provider's recall, capture queue, forget and delete code runs unchanged against it.

A memory's id is its Hindsight document id. A row imported from mem0 keeps its mem0 id as document id, so an
id from before the switch needs no map. With mem0.json ``hindsight_curate`` a search also names each fact it
found, ``fact:<uuid>``, and forget, restore and delete take either kind of id: one captured turn is one
document with several facts.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import sqlite3
import time
import urllib.error
import urllib.parse
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from tools.context import is_interrupted

from . import (_FORGOTTEN_PREFIX, Mem0MemoryProvider, _DirectRestMem0Client, _error_fields, is_read_only,
               register_credential_redaction_value)
from .capture_pipeline import default_queue_path
from .capture_scrub import scan as secret_scan
from .capture_queue import KIND_CONCLUDE, conclude_idem_key, held_by_delete
from .turn_search import TurnEnded

logger = logging.getLogger(__name__)

# A captured turn's retain runs the extraction before it answers (measured p50 6.9 s with our hooks).
# Below the drain worker's 120 s lease, so a slow retain is not leased twice.
_RETAIN_TIMEOUT_S = 100.0
_PAGE = 1000            # Hindsight trims a list page to 1,000 rows
_PROFILE_LIMIT = 20     # mem0's own default page for GET /memories
_RECALL_TRY_S = 4.0     # recall_backend: Hindsight's share of a search before mem0 is asked instead
_ROUTE_TOP_K = 10       # above it the recall route is told how many documents are wanted; at most _ROUTE_TOP_K_MAX
_ROUTE_TOP_K_MAX = 50
_MAX_TOKENS = 4096      # of fact text in one answer, for up to 20 documents; more documents get more
_FILTER_TAGS = ("agent_id", "write_kind")   # the metadata that every write and every imported row also has as a tag
_FACTS_PER_ROW = 3      # recall returns facts; one row per document joins at most this many
_NAMED_CAP = 50         # more facts or documents than this holding a text: it names none of them
_SELECT_MAX = 10_000    # POST /ext/fleet/select names at most this many
_SELECT_LIMITS = re.compile(r"text must be (\d+) to (\d+) storable characters")   # its 400: it alone decides how long a filter is
_SELECT_TIMEOUT_S = 120.0   # it reads every text of the bank once
_DELETE_WAIT_S = 30.0   # one tool call waits this long for writes of the memories it deletes (a retain takes 7 s at p50)
_DELETE_POLL_S = 0.5
_DELETE_CALL_S = 300.0  # one tool call starts no delete after this; the tools are given 420 s
_QUEUED_HERE = "queued on this machine"   # the state of a save that no worker has sent to the store yet
_HOLD_S = 300.0         # the queue drops the write that a delete held when no answer came in this time; longer than any one request to the store
_RETIRE_MAX = 500       # POST /ext/fleet/retire takes at most this many facts
_RETIRE_TIMEOUT_S = 120.0   # it moves them one after the other
# Words that it refuses as a ``note``: read again without its typed row, they would mean something else.
_NOT_A_NOTE = re.compile(r"superseded_by:|.*\[(?:SCRUBBED|secret-scrubbed)\]", re.S)
_RETIRED_BY = re.compile(r"[\w.:+-]{1,100}")   # what it takes as a name; it refuses the whole request for any other
_FACT = "fact:"         # what the id of one fact starts with (hindsight/ext/fleet_curate.py's own form)
_WHOLE = "whole:"       # and a document id, only in a correction: all of that memory is replaced


# the 409 of a retain whose document lost a fact (hindsight/ext/fleet_tables.py, CLOSED)
_LOST_A_FACT = re.compile(r"document .+ lost a fact to a delete and takes no new text; delete the document to write it again", re.S)
NOT_FOUND = "no live stored fact has that text"  # find_superseded
SEVERAL = ("that text holds several facts: call again with the same fact and, as supersedes, "
           "the id in live_facts of the one that is wrong")   # also printed by a window's close, so never with a text
ONE_SAVE = ("that memory is stored as one text, which may say more than your fact corrects. Both stay, and yours is marked as "
            "its correction. Only if nothing else in the old text is still true, call again with the same fact and, as "
            "supersedes, the id in old_save")


def _bank(config: Dict[str, Any], user_id: str) -> str:
    """The bank IS the user scope: another user_id is another bank, never a filter to forget.
    `hindsight_bank` renames the bank of the one user mem0.json pins; unpinned, one fixed bank would
    show each gateway sender the others' memories."""
    pinned = (Mem0MemoryProvider._truthy(config.get("pin_user_id", False))
              and user_id == str(config.get("user_id") or "").strip())
    return str((pinned and config.get("hindsight_bank")) or user_id).strip()


def target(config: Dict[str, Any], user_id: str) -> str:
    """host#bank: what a row in the shared capture queue is leased for, and part of its key."""
    return f"{str(config.get('hindsight_host') or '').strip().rstrip('/')}#{_bank(config, user_id)}"


def curates(config: Dict[str, Any]) -> bool:
    """mem0.json ``hindsight_curate`` (default off): needs an app with POST /ext/fleet/memory-delete."""
    return config.get("hindsight_curate") is True


class Closed(RuntimeError):
    """The store refused a retain: a fact of its document was deleted, and that document takes no text any more."""


def _way_out(saves: str, doc: str) -> str:
    """What the agent that reads a refusal can do about the open save of ``doc`` behind it. ``saves``: its state, or several.
    Nothing sends a captured turn while capture is off, so waiting may not end one that is queued here."""
    here = saves == _QUEUED_HERE
    if not here and "failed" not in saves and "cancelled" not in saves:
        return "that save ends by itself: ask again later"
    return (("" if here else "that save does not end by itself: ")
            + f"memory_delete by id {doc} alone (no delete_linked, no confirm_token) drops it and deletes the WHOLE saved turn, every fact "
            "in it, not only the one asked for; use it only if all of it should go, otherwise leave it"
            + (" and ask again later" if here else ""))


class KeptLive(RuntimeError):
    """A memory that ``delete_linked`` added is live, or a save of it is on its way: it is left alone."""

    kept = rejected = True

    def __init__(self, saves: str = "", doc: str = ""):
        super().__init__(f"left alone: a save of it is {saves}; {_way_out(saves, doc)}" if saves else "left alone: it is live, so nothing replaced it for good")


class Changed(RuntimeError):
    """The store found another version of the memory than the one that was confirmed, or a save of it is open (``saves``: its
    state). The message is a 4xx: asking again is no use."""

    rejected = True
    shown = 500   # how much of the message a reply shows: the way out comes last

    def __init__(self, saves: str = "", doc: str = ""):
        super().__init__("refused (HTTP 409): " + (f"a save of this memory is {saves}" if saves else
                         "this memory changed since the delete was confirmed") + ", so it was not deleted"
                         + (f"; {_way_out(saves, doc)}" if saves else ""))


class FactGone(RuntimeError):
    """A ``fact:`` id that names nothing any more. Not a success: a document that is written anew gives its facts new ids."""

    gone = not_applied = True   # for the tools' replies

    def __init__(self):
        super().__init__("this fact id does not exist any more and nothing was changed: search again")


class LookupFailed(RuntimeError):
    """A batch lookup was sent and the store did not answer it, or answered with a server error. Not a refusal."""


class NotApplied(RuntimeError):
    """A delete that changed nothing; the message says why."""

    not_applied = True   # for save_text.write_failure_text


class RecallBreaker:
    """The provider's circuit breaker with a count of its own."""

    _consecutive_failures = 0
    _breaker_open_until = 0.0
    _is_breaker_open = Mem0MemoryProvider._is_breaker_open
    _record_success = Mem0MemoryProvider._record_success
    _record_failure = Mem0MemoryProvider._record_failure


def _fact_rows(facts: Iterable[dict], limit: int = 0, per_row: int = 0, named: bool = False) -> List[dict]:
    """Facts -> one mem0-shaped row per document, in fact order; a document's facts are joined, and
    ``named`` also lists them one by one with their own ids. A fact with ``saved_text`` is shown as the text of its whole
    document (fleet_saved_text), so what the reader sees has the document's id."""
    rows: Dict[str, dict] = {}
    for f in facts:
        doc = f.get("document_id") or f.get("id")
        row = rows.get(doc)
        if row is None:
            if limit and len(rows) >= limit:
                continue
            row = rows[doc] = {
                "id": doc, "created_at": f.get("mentioned_at"), "metadata": f.get("metadata") or {},
                "score": (f.get("scores") or {}).get("final") or 0, "_facts": []}
        if not per_row or len(row["_facts"]) < per_row:
            row["_facts"].append({"id": doc if f.get("saved_text") else f"{_FACT}{f.get('id')}", "memory": f.get("text") or ""})
    for row in rows.values():
        kept = row.pop("_facts")
        row["memory"] = " ".join(f["memory"] for f in kept if f["memory"])
        if named:
            row["facts"] = kept
    return list(rows.values())


def _newer_first(rows: List[dict]) -> List[dict]:
    """A correction goes right before the memory it corrects, when that one is live too and was ranked higher; what corrects
    the correction goes before both. The link is the old memory's id, or its text in a row saved without that id."""
    out: List[dict] = []
    placed = set()

    def place(row: dict) -> None:
        if row["id"] in placed:
            return
        placed.add(row["id"])
        for new in rows:
            meta = new["metadata"]
            if meta.get("supersedes_id") == row["id"] or meta.get("supersedes") and meta["supersedes"] == row["memory"][:500]:
                place(new)
        out.append(row)
    for row in rows:
        place(row)
    return out


def _is_joined(text: str, facts: List[dict]) -> bool:
    """``text`` is two or more of ``facts`` joined, in any order, and nothing else."""
    used = 0
    for t in sorted((" ".join(f["text"].split()) for f in facts), key=len, reverse=True):
        if t and t in text:
            text, used = text.replace(t, " ", 1), used + 1
    return used > 1 and not text.strip()


class HindsightClient(_DirectRestMem0Client):
    _LABEL = "Hindsight"

    def __init__(self, config: Dict[str, Any], *, user_id: str, agent_id: str, key_file: Optional[Path] = None):
        """``key_file``: the profile's mem0.json, read again on a 401 while ``hindsight_key_refresh`` is on."""
        super().__init__(str(config.get("hindsight_host") or ""), "", agent_id, user_id,
                         ca_bundle=str(config.get("ca_bundle") or ""))
        self.read_only = is_read_only(config)
        self._key = str(config.get("hindsight_api_key") or "").strip()
        self.bank = _bank(config, user_id)
        self._target = target(config, user_id)
        self._bank_path = f"/v1/default/banks/{urllib.parse.quote(self.bank, safe='')}"
        self._curate = curates(config)
        self._atomic = config.get("hindsight_atomic_delete") is True
        self._corrects = Mem0MemoryProvider._truthy(config.get("supersedes_retires", False))
        self._key_file = key_file if Mem0MemoryProvider._truthy(config.get("hindsight_key_refresh", False)) else None

    def _rotated_key(self, sent: str) -> str:
        """The key mem0.json has now, "" when it is the one just refused, or belongs to another host or bank than this
        client's: a key never goes to an address it was not written for."""
        try:
            now = json.loads(self._key_file.read_text(encoding="utf-8-sig"))
            key = str(now.get("hindsight_api_key") or "").strip()
            if not key or key == sent or target(now, self._user_id) != self._target:
                return ""
            # Masked for the profile that owns the file. A save thread has no profile bound, so in a gateway that serves
            # several this would otherwise mask the key for the profile the process was started as.
            home = self._key_file.parent   # ty: ignore[missing-union-attribute]
            own = set_hermes_home_override(home)  # health: allow HX016 -- one in-memory registration, which reads the home and nothing else of the profile
            try:
                register_credential_redaction_value("mem0.hindsight_api_key", key)
            finally:
                reset_hermes_home_override(own)
        except Exception:   # not there, or half written: the 401 stands, and the next one reads again
            return ""
        return key

    # ---- transport ---------------------------------------------------------
    def _request(self, method, path, *, body=None, params=None, headers=None, missing_ok=False, busy_ok=False,
                 doc="", atomic=False, **extra):
        headers = {"X-Fleet-Caller": self._agent_id, **(headers or {})}

        def send(key):
            return self._request_once(method, path, body=body, params=params, follow_redirects=False,
                                      headers={**headers, **({"Authorization": f"Bearer {key}"} if key else {})}, **extra)
        try:
            sent = self._key
            try:
                return send(sent)
            except urllib.error.HTTPError as e:
                # Refused before anything was done, so sending it again saves nothing twice. Once: a second 401 is the answer.
                if (atomic and body.get("action") != "inspect") or e.code != 401 or self._key_file is None or not (key := self._rotated_key(sent)):
                    raise
                logger.warning("hindsight: HTTP 401 and mem0.json has another key; retrying once with it")
                self._key = key
            return send(key)
        except urllib.error.HTTPError as e:
            if atomic:  # distinguish a definite Busy from a refusal or a lost reply; no legacy retry
                raise
            if e.code == 404 and path == "/ext/fleet/profile" and self._detail(e) == "Not Found":
                return {"enabled": False}  # previous server, before the profile route
            if e.code == 404 and missing_ok and self._object_missing(e):
                return None
            reason = self._answer(e).get("reason") if e.code == 409 else None
            if isinstance(reason, str) and (why := {"live": KeptLive, "changed": Changed}.get(reason)):
                raise why(str(self._answer(e).get("saves") or ""), doc) from None
            if e.code == 409 and busy_ok:   # /ext/fleet/memory-delete: a worker is writing it, nothing was changed
                return False
            if e.code == 503 and busy_ok and self._detail(e).startswith("not applied"):   # its own word, not a proxy's
                raise NotApplied("not applied: Hindsight's database refused (503)") from None
            if e.code == 409 and _LOST_A_FACT.fullmatch(self._detail(e)):
                raise Closed("HTTP 409") from None
            if e.code == 400 and path == "/ext/fleet/select" and (limits := _SELECT_LIMITS.fullmatch(self._detail(e))):
                refusal = Mem0MemoryProvider.FilterRefused("refused: a filter is a text of {} to {} characters.".format(*limits.groups()))
                refusal.rejected = True   # ty: ignore[unresolved-attribute]
                raise refusal from None
            if e.code in (401, 403, 404):
                # A wrong key, bank or route is ours to fix, not a verdict on the payload. Worded
                # without "HTTP <code>" and "refused": the drain gives up on a row for either.
                error = RuntimeError(f"Hindsight {method} not accepted: auth or route problem ({e.code})")
                error.no_route = e.code == 404   # ty: ignore[unresolved-attribute]
                error.no_bank = self._detail(e) == f"Bank '{self.bank}' not found"   # ty: ignore[unresolved-attribute]
                error.missing = e.code == 404 and self._object_missing(e)   # ty: ignore[unresolved-attribute]
            else:   # No response body: a 422 echoes the text it rejected.
                error = RuntimeError(f"Hindsight {method} failed: HTTP {e.code} {e.reason}")
                if e.code == 503 and all(isinstance(self._answer(e).get(k), list) for k in ("changed", "unknown")):   # /ext/fleet/retire
                    error.moved = {k: self._answer(e)[k] for k in ("changed", "unknown")}   # ty: ignore[unresolved-attribute]
                # A version of the route from before ``note``: it did nothing.
                error.no_route = e.code == 400 and self._detail(e).endswith(" that this route does not read")   # ty: ignore[unresolved-attribute]
            error.rejected = 300 <= e.code < 500 and e.code != 408   # answered, and nothing was done
            e.close()   # the error keeps it, and an unread body would keep its socket open
            error.http = e   # ty: ignore[unresolved-attribute]
            raise error from None

    def _pages_credential(self):
        """Hindsight serves mem0's ``GET /pages`` to its admin key only, the key whose no-log header it honours.
        404 while the app's switch for it is off."""
        return self._key, {"Authorization": f"Bearer {self._key}"}

    @staticmethod
    def _object_missing(error: urllib.error.HTTPError) -> bool:
        """True for v1.3.2's own "no such document / memory unit" 404. An unknown route or bank, or a
        proxy, answers 404 too, and reading that as "already gone" would leave the fact live."""
        return HindsightClient._detail(error).startswith(("Document ", "Memory unit "))

    @staticmethod
    def _answer(error: urllib.error.HTTPError) -> dict:
        """The JSON object of a refusal, {} when it is none. Its body can be read once only."""
        if not hasattr(error, "answer"):
            try:
                error.answer = json.loads(error.read())
            except Exception:
                error.answer = None
        return error.answer if isinstance(error.answer, dict) else {}

    @staticmethod
    def _detail(error: urllib.error.HTTPError) -> str:
        return str(HindsightClient._answer(error).get("detail") or "")

    def _doc_path(self, doc: str) -> str:
        return f"{self._bank_path}/documents/{urllib.parse.quote(doc, safe='')}"

    def _facts(self, *, cap: int = 0, page: int = _PAGE, **params) -> Tuple[List[dict], bool]:
        """(facts, complete) from the list route, paged to the end or to ``cap`` facts."""
        out: List[dict] = []
        while True:
            got = self._request("GET", f"{self._bank_path}/memories/list",
                                params={**params, "limit": page, "offset": len(out)})
            items = got.get("items") or []
            out += items
            if not items or len(out) >= int(got.get("total") or 0):
                break
            if cap and len(out) >= cap:
                return self._raw(out), False
        return self._raw(out), True

    @staticmethod
    def _raw(facts: List[dict]) -> List[dict]:
        """Without observations: they are derived, carry no document and cannot be curated."""
        return [f for f in facts if f.get("fact_type") != "observation"]

    # ---- reads -------------------------------------------------------------
    def search(self, query=None, filters=None, rerank=None, top_k=None, keyword_search=None,
               reference_date=None, rerank_deadline_ms=None, no_recall_log=False, deadline=None,
               temporal_window=None, rerank_off=False, keyword_off=False, answer_by=None, shown=None, **kwargs):
        """``POST /ext/fleet/recall``. ``rerank`` and ``keyword_search`` are mem0's flags and are not
        sent: the provider clears ``rerank`` for a literal query, which this route handles itself.
        ``rerank_off`` / ``keyword_off`` leave that leg out of this one search; the store's other legs still
        answer it (its ``skip_legs``).
        ``filters``: agent_id and write_kind; any other key raises, a dropped filter would widen the answer.
        ``rerank_deadline_ms`` bounds the whole exchange, since it cannot bound the rerank alone.
        ``reference_date``: the user's own time with its UTC offset; Hindsight reads "yesterday" and "last week" from
        that day. Without it the day is the UTC one.
        ``answer_by`` (time.monotonic()): when the caller stops waiting. The store is told, and may then answer
        from keywords in time (its ``fleet_late_keywords_ms``); such an answer has ``late``.
        ``shown``: how many of the documents an agent will see (None = ``top_k``, 0 = no recall: the duplicate lookup of a save). The store's
        recall log can then hold those alone (its ``FLEET_LOG_SHOWN``), and not every fact it returned."""
        body: Dict[str, Any] = {"bank_id": self.bank, "query": query or "",
                                "types": ["world", "experience"], "budget": "mid",
                                "max_tokens": _MAX_TOKENS, "include": {"entities": None}}
        wanted = {k: v for k, v in (filters or {}).items() if v and k != "user_id"}  # user_id is the bank
        if unknown := sorted(set(wanted) - set(_FILTER_TAGS)):
            raise ValueError(f"Hindsight search cannot filter by {unknown}")
        if wanted:
            body.update(tags=[f"{k}:{wanted[k]}" for k in _FILTER_TAGS if k in wanted], tags_match="all_strict")
        if (n := min(int(top_k or 0), _ROUTE_TOP_K_MAX)) > _ROUTE_TOP_K:
            body.update(top_k=n, max_tokens=_MAX_TOKENS * max(20, n) // 20)
        if skip := [leg for leg, off in (("rerank", rerank_off), ("keyword", keyword_off)) if off]:
            body["skip_legs"] = skip
        if reference_date:
            body["query_timestamp"] = str(reference_date)
        if temporal_window is not None:
            body["temporal_window"] = {"start": temporal_window[0].isoformat(),
                                       "end": temporal_window[1].isoformat()}
        if rerank_deadline_ms:
            own = time.monotonic() + float(rerank_deadline_ms) / 1000.0
            deadline = own if deadline is None else min(deadline, own)
        headers = {"X-Mem0-No-Recall-Log": "1"} if no_recall_log else {}
        if top_k or shown is not None:
            headers["X-Fleet-Shown"] = f"{int(top_k if shown is None else shown)},{_FACTS_PER_ROW}"
        if answer_by is not None:
            headers["X-Fleet-Answer-Within-Ms"] = str(max(0, int((answer_by - time.monotonic()) * 1000)))
        response = self._request("POST", "/ext/fleet/recall", body=body, deadline=deadline, headers=headers)
        late = (response.get("fleet") or {}).get("late")
        rows = _fact_rows(response.get("results") or [], int(top_k or 0), _FACTS_PER_ROW, named=self._curate)
        return {"results": _newer_first(rows) if self._corrects else rows, **({"late": str(late)} if late else {})}

    def search_meta_filtered(self, query, meta_filters, top_k=5):
        """The two metadata lookups the plugin makes: one row per live fact, id = document id.
        A bank that does not exist yet holds none: the first write creates it, so the queue's look before a
        write must not wait for it."""
        filters = dict(meta_filters or {})
        try:
            if set(filters) == {"capture_idem"}:
                facts, _ = self._facts(document_id=filters["capture_idem"])
            elif set(filters) == {"dedup_hash"}:
                facts, _ = self._facts(tags=f"dedup_hash:{filters['dedup_hash']}", tags_match="any_strict")
            else:
                raise ValueError(f"unsupported metadata lookup: {sorted(filters)}")
        except RuntimeError as e:
            if not getattr(e, "no_bank", False):
                raise
            facts = []
        return {"results": [_fact_rows([f])[0] for f in facts[:top_k]]}

    def _profile(self, **params):
        """One page of whole live documents. Only the store can decide which originals are safe."""
        page = self._request("GET", "/ext/fleet/profile", params={"bank_id": self.bank, **params})
        return None if page.get("enabled") is False else _fact_rows(page["items"])

    def get_all(self, filters=None, limit=None, offset=None, **kwargs):
        params = {"limit": int(limit or _PROFILE_LIMIT), "offset": int(offset or 0)}
        agent = (filters or {}).get("agent_id")
        rows = self._profile(**params, agent_id=agent)
        if rows is not None:
            return {"results": rows}
        if agent:
            params.update(tags=f"agent_id:{agent}", tags_match="any_strict")
        page = self._request("GET", f"{self._bank_path}/memories/list", params=params)
        return {"results": _fact_rows(self._raw(page.get("items") or []))}

    def list_scope(self, cap: int) -> Tuple[List[dict], bool]:
        """(one row per document of the bank, True), or (the rows read, False) when it could not be
        read whole. Forgotten and superseded facts count (their text is still stored); a document
        without facts is a row with no text."""
        facts, complete = self._facts(cap=cap)
        hidden, hidden_complete = self._facts(cap=cap, state="invalidated")
        rows = {r["id"]: r for r in _fact_rows(facts + hidden)}
        docs: Dict[str, None] = {}
        params: Dict[str, Any] = {"limit": _PAGE}
        while True:
            page = self._request("GET", f"{self._bank_path}/documents", params=params)
            docs.update(dict.fromkeys(d["id"] for d in page.get("items") or []))
            if not page.get("next_cursor") or len(docs) > cap:
                break
            params["cursor"] = page["next_cursor"]
        for doc in docs:
            rows.setdefault(doc, {"id": doc, "memory": "", "metadata": {}})
        whole = not page.get("next_cursor") and len(docs) >= int(page.get("total") or 0)
        return list(rows.values()), complete and hidden_complete and whole

    def _lookup(self, path: str, body: dict, deadline: float) -> Any:
        """One selection read of a batch: it ends after ``_SELECT_TIMEOUT_S``, or with the batch if that is earlier."""
        now = time.monotonic()
        if is_interrupted() or now >= deadline:
            raise TimeoutError
        try:
            return self._request("POST", path, body=body, timeout=_SELECT_TIMEOUT_S, deadline=min(deadline, now + _SELECT_TIMEOUT_S))
        except Exception as e:
            if getattr(e, "rejected", False):
                raise
            raise LookupFailed(path) from e

    def select(self, text: str, limit: int, *, deadline: Optional[float] = None) -> Optional[dict]:
        """``total`` facts in the bank, the ``count`` that hold ``text`` (forgotten and superseded ones too),
        and the ``ids`` of the first ``limit``: the store searches, nothing is read here. ``text`` is sent as given: the caller
        trimmed it. None: switched off."""
        if not (self._curate or self._atomic):
            return None
        if not text:
            raise Mem0MemoryProvider.FilterRefused("refused: this filter names every memory. Whole-store/mass deletion is an "
                                                   "operator-CLI action, not an agent tool.")
        body = {"bank_id": self.bank, "text": text, "limit": min(limit, _SELECT_MAX)}
        if deadline is not None:
            return self._lookup("/ext/fleet/select", body, deadline)
        return self._request("POST", "/ext/fleet/select", timeout=_SELECT_TIMEOUT_S, body=body)

    def get(self, memory_id):
        """The document as one row, {} when there is none. Forgotten = its facts are all invalidated."""
        doc = str(memory_id)
        if self._is_fact(doc):
            return self._get_fact(doc)
        rows = self._profile(document_id=doc)
        if rows:
            return rows[0]
        facts = self._facts(document_id=doc)[0] if rows is None else []
        forgotten = False
        if not facts:
            facts, _ = self._facts(document_id=doc, state="invalidated")
            forgotten = any(self._forgotten_fact(f) for f in facts)
        if not facts:
            # No text: all this document has is the raw turn.
            return {"id": memory_id, "memory": "", "metadata": {}} if self.document_exists(doc) else {}
        row = _fact_rows(facts)[0]
        meta = dict(row["metadata"])
        if forgotten:
            meta.update(forgotten=True, original_text=row["memory"])
        return {**row, "id": memory_id, "metadata": meta}

    def _is_fact(self, memory_id: Any) -> bool:
        return self._curate and str(memory_id).startswith(_FACT)

    def _fact(self, memory_id: str) -> Optional[dict]:
        """The stored fact a ``fact:`` id names, live or not; None when there is none."""
        try:
            fact = str(uuid.UUID(str(memory_id)[len(_FACT):]))
        except ValueError:
            return None
        got = self._request("GET", f"{self._bank_path}/memories/{fact}", missing_ok=True)
        return got if got and got.get("type") != "observation" else None

    def _get_fact(self, memory_id: str) -> dict:
        f = self._fact(memory_id)
        if not f:
            return {}
        meta = dict(f.get("metadata") or {})
        if f.get("state") == "invalidated" and self._forgotten_fact(f):
            meta.update(forgotten=True, original_text=f.get("text") or "")
        return {"id": memory_id, "document_id": f.get("document_id"), "memory": f.get("text") or "",
                "created_at": f.get("mentioned_at"), "metadata": meta}

    @staticmethod
    def _forgotten_fact(fact: dict) -> bool:
        return str(fact.get("invalidation_reason") or "").startswith(_FORGOTTEN_PREFIX)

    def _saved_text(self, doc: str) -> str:
        return str((self._request("GET", self._doc_path(doc), missing_ok=True) or {}).get("original_text") or "")

    def document_exists(self, doc: str) -> bool:
        return self._request("GET", self._doc_path(doc), missing_ok=True) is not None

    # ---- writes ------------------------------------------------------------
    def add(self, messages, *, user_id=None, agent_id=None, metadata=None, wait=False, **kwargs):
        """Retain one item. A captured turn (``capture_idem``) waits for the extraction, so its facts
        can be scrubbed at once; a deliberate save is acknowledged and extracted by Hindsight's own
        worker, unless ``wait``. ``infer``/``prompt``/``model`` are mem0's: the bank config decides extraction."""
        meta = dict(metadata or {})
        agent = agent_id or self._agent_id
        turn = meta.get("capture_idem")
        wait = bool(turn or wait)
        if turn:
            # The one system message is the attribution line (attribution.py): it opens the text as it is.
            content = "\n\n".join(m["content"] if m["role"] == "system" else f"{m['role']}: {m['content']}"
                                  for m in messages if m.get("content"))
        else:
            content = "\n".join(m["content"] for m in messages)
        # A document id is the key the same write has in the capture queue: a retry replaces the
        # document, never adds a second one, and _drop_queued finds the row by the id.
        doc = turn or conclude_idem_key(user_id or self._user_id, agent, content, self._target)
        tags = [f"write_kind:{meta.get('write_kind') or 'auto'}", f"agent_id:{agent}"]
        if meta.get("dedup_hash"):
            tags.append(f"dedup_hash:{meta['dedup_hash']}")
        meta["agent_id"] = agent
        item = {"content": content, "document_id": doc, "tags": tags,
                "metadata": {k: v if isinstance(v, str) else json.dumps(v)
                             for k, v in meta.items() if v is not None}}
        if meta.get("source_turn_at"):
            item["timestamp"] = meta["source_turn_at"]
        try:
            self._request("POST", f"{self._bank_path}/memories", body={"items": [item], "async": not wait},
                          timeout=_RETAIN_TIMEOUT_S if wait else 30)
        except Closed as e:
            if not turn:
                raise RuntimeError(f"nothing was stored ({e}): a fact of this memory was deleted. Until all of it is deleted the "
                                   f"store takes no text under this id, the old or a new one, and that does not expire. The way "
                                   f"out: memory_delete memory_id={doc}, then save it again. Without that tool, ask the operator "
                                   f"to delete memory {doc}.") from None
            # A turn sent again: what was left of it when the fact went is stored, and nothing more may be.
        if not wait:
            return {"results": [{"id": doc, "event": "ADD"}]}
        facts, _ = self._facts(document_id=doc)
        return {"results": [{"id": doc, "event": "ADD"} for _ in facts]}

    def _reads(self, path, body) -> bool:
        return path == "/ext/fleet/memory-change" and (body or {}).get("action") == "history"

    def history(self, memory_id) -> dict:
        """Every edit, forget and delete by key of this memory and of what it was edited from and into, with their texts."""
        return self._request("POST", "/ext/fleet/memory-change", body={"bank_id": self.bank, "id": str(memory_id), "action": "history"})

    def update(self, memory_id, text=None, metadata=None, timestamp=None, **kwargs):
        """Forget, restore, or erase a scrubbed secret: the only updates the plugin makes."""
        meta = metadata or {}
        if meta.get("capture_scrubbed"):
            # Invalidating would keep the secret in the archive and in the document's own text.
            if self._is_fact(memory_id):
                return self.delete(memory_id)
            self._delete_document(memory_id)
            return self._none_kept(memory_id)
        # A fact id: that fact alone, and only from the state a document's facts are read in below.
        one = self._fact(memory_id) if self._is_fact(memory_id) else None
        if one is None and self._is_fact(memory_id):
            raise FactGone

        def facts_in(state: str) -> List[dict]:
            if one is not None:
                return [one] if one.get("state", "valid") == state else []
            return self._facts(document_id=memory_id, **({} if state == "valid" else {"state": state}))[0]
        dropped, facts, changed, moved = False, [], [], None
        try:
            if meta.get("forgotten") is True:
                # Also when nothing is live: a save that still waits would land later.
                dropped = self._drop_queued(one["document_id"] if one else memory_id, erase=False)
                facts = facts_in("valid")
                change = {"state": "invalidated", "reason": text or _FORGOTTEN_PREFIX}
                moved = self._hide(facts, note=change["reason"].removeprefix(_FORGOTTEN_PREFIX).strip())
            elif meta.get("forgotten") is False:
                # Only what a forget hid: a fact Hindsight superseded stays superseded. The route takes a whole document.
                change = {"state": "valid"}
                if one is None:
                    moved = self._retire_route(str(memory_id), [], "restored", restore=True)
                if moved is None:
                    facts = [f for f in facts_in("invalidated") if self._forgotten_fact(f)]
            else:
                raise ValueError("Hindsight update supports forget and restore only")
            if moved is not None:
                facts, changed = [], [{"id": i} for i in moved]
            for at, f in enumerate(facts):
                try:
                    changed += [f] if self._set_state(f, change) else []
                except Exception as e:
                    e.facts = self._split(facts, changed, at, e, restore=change["state"] == "valid")
                    raise
            if facts and not changed:   # written anew since they were read: the same words are live under other ids
                if one:
                    raise FactGone
                raise RuntimeError("nothing was changed: this memory was written anew meanwhile, try again")
        except Exception as e:
            e.queued_save_dropped = dropped   # that much was done
            raise
        # A restore of a document takes every fact a forget hid, also one that was forgotten on its own before.
        named = self._curate and one is None and change["state"] == "valid"
        return {"id": memory_id, "facts": len(changed), **({"queued_save_dropped": True} if dropped else {}),
                **({"facts_restored": [f"{_FACT}{f['id']}" for f in changed]} if named else {})}

    def _hide(self, facts: List[dict], **why: str) -> Optional[List[str]]:
        """Forget these facts of one document in one request, with a ``note`` or the ``successor`` that replaced them; see
        ``_retire_route`` for the answer. Not asked for what the route refuses and one PATCH a fact can do. The store keeps
        this agent's name with it (``retired_by``)."""
        if not facts or len(facts) > _RETIRE_MAX or _NOT_A_NOTE.match(why.get("note", "")):
            return None
        if _RETIRED_BY.fullmatch(self._agent_id):
            why["retired_by"] = self._agent_id
        return self._retire_route(facts[0]["document_id"], facts, "retired", fact_ids=[f["id"] for f in facts],
                                  kind="forgotten", **{k: v for k, v in why.items() if v})

    def _retire_route(self, doc: str, facts: List[dict], answer: str, **body) -> Optional[List[str]]:
        """``POST /ext/fleet/retire`` (hindsight/ext/fleet_ops.py): the ids it moved. None when it moved nothing and the facts are
        to be changed one by one: the store has no such route now, or one that takes no ``note`` (either can change at any
        time, so every call asks), or the document or one of the facts is gone. An error has ``facts``, as ``_split`` gives them.
        A 200 without a list of ids, for a forget of ids that were asked, is no clear answer."""
        try:
            done = self._request("POST", "/ext/fleet/retire", body={"bank_id": self.bank, "document_id": doc, **body},
                                 missing_ok=True, timeout=_RETIRE_TIMEOUT_S)
            if done is None:
                return None
            moved = done[answer]
            if not isinstance(moved, list) or not all(isinstance(i, str) for i in moved) or facts and not {f["id"] for f in facts}.issuperset(moved):
                raise ValueError(f"a 200 whose {answer!r} is not a list of the ids")
            return moved
        except Exception as e:
            if getattr(e, "no_route", False):
                return None
            moved = getattr(e, "moved", None)
            if moved is None:
                split = self._split(facts, [], 0, e, restore=True, asked=len(facts))
            else:
                rest = [f["id"] for f in facts if f["id"] not in moved["changed"] + moved["unknown"]]
                split = {k: [f"{_FACT}{i}" for i in ids] for k, ids in {**moved, "unchanged": rest}.items()}
            if moved["unknown"] if moved else not self._never_done(e):
                # Without the store's words: "503" or "connection reset" would be told to the caller as "was NOT applied".
                logger.warning("hindsight: no clear answer from the retire route: %s", e)
                e = RuntimeError("Hindsight POST failed: no clear answer")
            e.facts = split   # ty: ignore[unresolved-attribute]
            raise e

    @staticmethod
    def _never_done(e: Exception) -> bool:
        """The store refused it, or the connection was never made."""
        return getattr(e, "rejected", False) or isinstance(getattr(e.__cause__, "reason", None), (ConnectionRefusedError, socket.gaierror))

    @staticmethod
    def _split(facts: List[dict], changed: List[dict], at: int, e: Exception, *, restore: bool, asked: int = 1) -> Dict[str, List[str]]:
        """The ids of ``facts`` when the change of number ``at`` failed: those ``changed``, the ``unchanged``, and the one whose
        state is ``unknown`` because the store may have done it before the answer was lost (the ``asked`` ones, when one request
        named several). For a ``restore`` only a refusal by the store or a connection that was never made proves that it did
        not: a live fact called not restored stays live."""
        from .capture_drain import _classify_add_error, _status_from_msg
        refused = HindsightClient._never_done(e)
        if not restore:
            refused = refused or _classify_add_error(e) == "not_sent" or _status_from_msg(str(e).lower()) == 503

        def ids(fs):
            return [f"{_FACT}{f['id']}" for f in fs]
        return {"changed": ids(changed), "unchanged": ids(facts[at if refused else at + asked:]),
                "unknown": [] if refused else ids(facts[at:at + asked])}

    @staticmethod
    def delete_limits() -> Dict[str, float]:
        """Of one tool call, for all the ids it deletes: how long it may still wait, and when it starts no other delete."""
        return {"wait": _DELETE_WAIT_S, "until": time.monotonic() + _DELETE_CALL_S}

    def delete(self, memory_id, delete_linked=False, limits: Optional[Dict[str, float]] = None,
               version: str = "", linked: bool = False):
        """``version``: the one that was confirmed; the store refuses another (Changed). ``linked``: nobody named this memory, it
        was found as a replaced one; the store refuses it when it is live (KeptLive)."""
        if self._curate:
            fact = self._fact(memory_id) if self._is_fact(memory_id) else None
            if self._is_fact(memory_id) and not fact:
                raise FactGone
            limits = limits or self.delete_limits()
            while True:
                if is_interrupted():   # the caller was already told that the call is cancelled
                    raise NotApplied("not applied: the call was stopped")
                if time.monotonic() >= limits["until"]:
                    raise NotApplied("not applied, retry: this call ran out of time")
                began = time.monotonic()
                # A queued turn may still wait for its secret scrub: its whole document may go, one fact of it not yet.
                done = self._delete_now(f"{_FACT}{fact['id']}" if fact else str(memory_id),
                                        fact["document_id"] if fact else memory_id, erase=not fact,
                                        terms={**({"version": version} if version else {}), **({"linked": True} if linked else {})})
                if done is not False:
                    return done
                if limits["wait"] <= 0:
                    raise NotApplied("not applied, retry: this memory is still being written")
                time.sleep(_DELETE_POLL_S)
                limits["wait"] -= time.monotonic() - began
        if is_interrupted():
            raise NotApplied("not applied: the call was stopped")
        held = self._hold_queued(memory_id, erase=True)
        if held is None:
            raise RuntimeError("this memory is still being written: try again in a few minutes")
        try:
            self._delete_document(memory_id)
        except Exception as e:
            self._end_hold_after(e, memory_id, held)
            raise
        self._end_hold(memory_id, held, keep=False)   # deleted, whatever the look at the archive says
        try:
            self._none_kept(memory_id)
        except Exception as e:
            if held:
                e.queued_save_dropped = True   # ty: ignore[unresolved-attribute]
            raise
        return {"queued_save_dropped": True} if held else {}

    def _delete_now(self, memory_id: str, doc: str, *, erase: bool, terms: Dict[str, Any]) -> Any:
        """One try: the memory, and the writes of its document that are queued here; the store's answer. False: a write
        is on its way, here or in the store, and nothing was changed. The queued row is held while the store answers, so
        no worker sends it in between (_hold_queued). It goes back when nothing was deleted, and is dropped when that is not
        known: the store may have deleted it, and a queued write must not bring it back. The queue is never locked during the
        request. ``terms``: what the store checks as it deletes. With them, a write that is queued here is not what was shown or
        confirmed: it is not taken out, and the memory is left alone."""
        self._require_writable()
        if terms and self.has_queued(doc):
            raise (KeptLive if terms.get("linked") else Changed)(_QUEUED_HERE, doc)
        held = 0.0 if terms else self._hold_queued(doc, erase=erase)
        if held is None:
            return False
        try:
            done = self._request("POST", "/ext/fleet/memory-delete", body={"bank_id": self.bank, "id": memory_id, **terms},
                                 missing_ok=True, busy_ok=True, doc=doc)
        except Exception as e:
            self._end_hold_after(e, doc, held)
            raise
        if done is None and memory_id.startswith(_FACT):
            # Its document was written anew since: the same words may be live under another id.
            self._end_hold(doc, held, keep=True)
            raise FactGone
        self._end_hold(doc, held, keep=done is False)
        return done if done is False else {**(done or {}), **({"queued_save_dropped": True} if held else {})}

    def _hold_queued(self, doc: str, *, erase: bool) -> Optional[float]:
        """Keep the queued write of ``doc`` (any with ``erase``, else a deliberate one) from the workers while the store is asked:
        leased, until the time returned. Only this delete gives it back (``_end_hold``), when nothing was deleted. If the process
        dies first, the queue's reaper drops it when the lease ends and says so in this profile's ledger. 0: none is queued. None,
        and nothing held, when it is being sent, or is a turn that may not be dropped."""
        self._require_writable()  # the queue holds other profiles' saves too
        if not os.path.exists(path := default_queue_path()):
            return 0.0
        from hermes_constants import get_hermes_home
        mark = held_by_delete(get_hermes_home() / "mem0-destructive-ledger.jsonl", self._agent_id)
        conn = sqlite3.connect(path, timeout=30.0, isolation_level=None)
        until = time.time() + _HOLD_S
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status, kind " + self._QUEUED + "status IN ('pending','inflight')",
                               {"doc": doc, "target": self._target}).fetchone()   # idem_key is the primary key
            free = row and row[0] == "pending" and (erase or row[1] == KIND_CONCLUDE)
            if free:
                conn.execute("UPDATE capture_queue SET status='inflight', leased_until=?, model_verdict=? WHERE idem_key=?", (until, mark, doc))
            conn.execute("COMMIT")
            return until if free else None if row else 0.0
        finally:
            conn.close()

    def _end_hold(self, doc: str, until: float, *, keep: bool) -> None:
        if until:
            self._on_queue(doc, ("UPDATE capture_queue SET status='pending', leased_until=NULL, model_verdict=NULL" if keep else "DELETE FROM capture_queue")
                           + " WHERE idem_key=:doc AND status='inflight' AND leased_until=:until", until=until)

    def _end_hold_after(self, e: Exception, doc: str, until: float) -> None:
        """The delete failed: the write goes back when nothing was deleted, and stays out when that is not known."""
        from .capture_drain import _classify_add_error
        keep = getattr(e, "not_applied", False) or getattr(e, "rejected", False) or _classify_add_error(e) == "not_sent"
        self._end_hold(doc, until, keep=keep)
        if until and not keep:
            e.queued_save_dropped = True   # for the reply and the ledger
            logger.error("hindsight: a delete may have been applied; the queued write of that memory stays dropped")

    def linked(self, memory_id: str, *, deadline=None) -> Optional[dict]:
        """The memories this one replaced, over every step, the last link first: ``ids``, and the counts of
        what the store left alone: links it could not attribute (``ambiguous``, ``unattributed``) and memories of
        ``other_agents`` or ``untagged`` ones. ``about``: when each was last saved, whether it is live, and its version.
        None: switched off."""
        body = {"bank_id": self.bank, "id": str(memory_id), "agent_id": self._agent_id}
        if deadline is not None:
            try:
                return self._lookup("/ext/fleet/linked", body, deadline) or {"ids": []}
            except RuntimeError as e:
                if getattr(e, "missing", False):
                    raise NotApplied(f"{memory_id}: memory not found") from None
                raise
        if not self._curate:
            return None
        return self._request("POST", "/ext/fleet/linked", missing_ok=True, timeout=120.0, body=body) or {"ids": []}

    def changed(self, versions: Dict[str, str]) -> List[str]:
        """The ids of these that are stored and not in the version given; all of them when that cannot be asked
        (switched off since). One that is gone is not a change: it is deleted."""
        if not self._curate:
            return list(versions)
        return [i for i, was in versions.items() if self.version(i) not in (None, was)]

    def version(self, memory_id: str, timeout: float = 120.0) -> Optional[str]:
        """The store's version of this memory now; None when it has none."""
        about = (self._request("POST", "/ext/fleet/linked", missing_ok=True, timeout=timeout, body={
            "bank_id": self.bank, "id": memory_id, "agent_id": self._agent_id, "chain": False}) or {}).get("about", {})
        return (about.get(memory_id) or about.get(memory_id.lower()) or {}).get("version")   # it writes a fact's id in lower case

    # The rows of the queue that are a write of document (:doc) into this bank on this host; one queued before targets were
    # recorded is any host's (capture_queue._scope_clause). The queue file is shared by every profile.
    _QUEUED = "FROM capture_queue WHERE idem_key=:doc AND target IN ('', :target) AND "

    def has_queued(self, doc: str) -> bool:
        """A write of this document waits here or is being sent. A captured turn counts with ``hindsight_curate`` only:
        without it the tools say of a turn that is not stored yet that it is not found, as they always did."""
        return bool(self._on_queue(doc, "SELECT 1 " + self._QUEUED + "status IN ('pending','inflight') AND (:turns OR kind=:save)",
                                   turns=self._curate))

    def save_waits(self, doc: str) -> bool:
        return bool(self._on_queue(doc, "SELECT 1 " + self._QUEUED + "status='pending' AND kind=:save"))

    def drop_waiting_save(self, doc: str) -> bool:
        """A deliberate save of this document that still waits would bring back what is being forgotten: drop it."""
        self._require_writable()  # the queue holds other profiles' saves too
        return bool(self._on_queue(doc, "DELETE " + self._QUEUED + "status='pending' AND kind=:save RETURNING 1"))

    def _on_queue(self, doc: str, sql: str, *, timeout: float = 30.0, **values) -> list:
        path = default_queue_path()
        try:
            os.stat(path)
        except FileNotFoundError:
            return []
        conn = sqlite3.connect(path, timeout=timeout, isolation_level=None)
        try:
            return conn.execute(sql, {"doc": doc, "target": self._target, "save": KIND_CONCLUDE, **values}).fetchall()
        finally:
            conn.close()

    def _drop_queued(self, doc: str, *, erase: bool) -> bool:
        """A write of this document that is still queued (its first try may have landed, or it was
        re-issued since) would bring back what is being forgotten or deleted: drop it, and say whether
        there was one. Raise while one is being sent, or when a forget would drop a turn whose secret scrub is unfinished."""
        self._require_writable()
        dropped = self._on_queue(doc, "DELETE " + self._QUEUED + "status='pending' AND (:erase OR kind=:save) RETURNING 1", erase=erase)
        if self._on_queue(doc, "SELECT 1 " + self._QUEUED + "status IN ('pending','inflight')"):
            raise RuntimeError("this memory is still being written: try again in a few minutes")
        return bool(dropped)

    def _set_state(self, fact: dict, change: dict) -> bool:
        """False: the store no longer has the fact."""
        return self._request("PATCH", f"{self._bank_path}/memories/{fact['id']}", body=change,
                             missing_ok=True) is not None

    # ---- a correction and the fact it replaces ------------------------------
    def _is_one_fact(self, fact: dict) -> bool:
        """The memory of this live fact is that one fact, and nobody told its claims apart. Not so when another fact of it was
        hidden since the memory was last stored: the two were live together. One hidden before that may be a copy from an
        earlier store, in whatever words (v1.3.2 drops those when the text changed, and makes no fact when it did not). A fact
        that is the whole saved text makes every claim of the memory, whatever was hidden beside it. In doubt: one fact, so
        nothing is hidden at once."""
        doc, text = fact["document_id"], " ".join(fact["text"].split())
        if len(self._facts(document_id=doc)[0]) > 1:
            return False
        others = [f for f in self._facts(document_id=doc, state="invalidated")[0] if " ".join(f["text"].split()) != text]
        stored = (self._request("GET", self._doc_path(doc), missing_ok=True) or {}) if others else {}
        if not stored.get("updated_at") or " ".join(str(stored.get("original_text") or "").split()) == text:
            return True
        try:   # the two times come from two routes: one may lack its offset, or be no time at all
            last = datetime.fromisoformat(stored["updated_at"])
            return max(datetime.fromisoformat(f.get("invalidated_at") or "") for f in others) <= last
        except (TypeError, ValueError):
            return True

    def find_superseded(self, text: str) -> Tuple[List[dict], str]:
        """([the live fact to retire], "") when ``text`` names exactly one of this agent, else ([], why). It names one fact
        of several by its ``fact:`` id or by its text, with or without the " | When: ..." details the extraction appends.
        A statement (or captured turn) that holds or held other facts, named by what was saved or by its facts joined as
        a search returns them, says nothing of which one is wrong: (its live facts, SEVERAL), and none may go. Nor does
        the text or fact id of a memory that is one fact say that all of it is wrong: ([it], ONE_SAVE), until it is
        named by its ``whole:`` id."""
        want = " ".join(text.split())
        mine = {"tags": f"agent_id:{self._agent_id}", "tags_match": "any_strict"}
        if want.startswith(_WHOLE):
            live = self._facts(document_id=want[len(_WHOLE):], **mine)[0]
            if not live:
                return [], NOT_FOUND
            return live, "" if self._is_one_fact(live[0]) else SEVERAL
        if want.startswith(_FACT):
            fact = self._fact(want) or {}
            live = [f for f in self._facts(document_id=fact["document_id"], **mine)[0] if f["id"] == fact["id"]] if fact else []
            return live, NOT_FOUND if not live else ONE_SAVE if self._is_one_fact(live[0]) else ""
        # The filter is an ILIKE: spaces match any run, the text's own wildcards match themselves.
        like = "%".join(re.sub(r"([\\%_])", r"\\\1", w) for w in want.split())
        facts, all_facts = self._facts(cap=_NAMED_CAP, page=_NAMED_CAP, q=like, **mine)
        page = self._request("GET", f"{self._bank_path}/documents", params={
            "q": text.strip(), "limit": _NAMED_CAP, **mine})
        if not all_facts or int(page.get("total") or 0) > _NAMED_CAP:
            return [], "that text is too common to name one stored fact"
        near = self.search(text, filters={"agent_id": self._agent_id}, top_k=5, no_recall_log=True)["results"]
        saved: Dict[str, List[dict]] = {}  # document -> its live facts
        for doc in dict.fromkeys(d["id"] for d in [*(page.get("items") or []), *near]):
            live = self._facts(document_id=doc, **mine)[0]
            if live and (_is_joined(want, live) or " ".join(self._saved_text(doc).split()) == want):
                saved[doc] = live

        def has_that_text(f):
            return (" ".join(f["text"].split()) + " | ").startswith(want + " | ")
        named = list(saved.values())
        named += [[f] for f in facts if f.get("document_id") not in saved and has_that_text(f)]
        if len(named) != 1:
            return [], (f"{len(named)} stored memories have that text" if named
                        else NOT_FOUND)
        live, = named
        if self._is_one_fact(live[0]):
            return live, ONE_SAVE
        # One fact is left of a statement whose others were hidden: the whole text may mean one of those.
        return live, SEVERAL if len(live) > 1 or not has_that_text(live[0]) else ""

    def retire(self, facts: List[dict], by: str) -> int:
        """Forget ``facts``, all of one document, and record the document that replaced them.
        ``memory_forget`` restores them. All or none: raises when one could not be hidden, and the error has
        ``maybe_hidden``, the ids of those that could not be set back either."""
        self._drop_queued(facts[0]["document_id"], erase=False)
        done: List[dict] = []
        try:
            hidden = self._hide(facts, successor=by)
            if hidden is not None:
                return len(hidden)
            for at, f in enumerate(facts):
                try:
                    if self._set_state(f, {"state": "invalidated", "reason": f"{_FORGOTTEN_PREFIX} superseded_by:{by}"}):
                        done.append(f)
                except Exception as e:
                    # ``restore``: only proof that this one was not hidden keeps it out of what is set back.
                    e.facts = self._split(facts, done, at, e, restore=True)   # ty: ignore[unresolved-attribute]
                    raise
            return len(done)
        except Exception as e:
            # Not the route's own restore: that brings back whatever a forget ever hid in this document.
            back = e.facts["changed"] + e.facts["unknown"]   # ty: ignore[unresolved-attribute]
            try:
                while back:
                    self._set_state({"id": back[0].removeprefix(_FACT)}, {"state": "valid"})
                    back.pop(0)
            except Exception:   # the store is down: hundreds of facts would each wait for their own timeout
                logger.exception("hindsight: these facts may stay hidden after a failed correction: %s", ", ".join(back))
            e.maybe_hidden = back   # ty: ignore[unresolved-attribute]
            raise

    def _none_kept(self, doc: str) -> None:
        if self._facts(document_id=doc, state="invalidated")[0]:
            raise RuntimeError("Hindsight kept archived facts of a deleted document")

    def _delete_document(self, doc: str) -> None:
        # Hindsight's document delete leaves forgotten and superseded facts in its archive table, and
        # no route deletes them there: move them back first, so they go with the document.
        hidden, asked = [], False
        try:
            hidden = self._facts(document_id=doc, state="invalidated")[0]
            for f in hidden:
                self._set_state(f, {"state": "valid"})
            asked = True
            self._request("DELETE", self._doc_path(doc), missing_ok=True)
        except Exception as failed:
            if not asked:   # so a queued write of it goes back
                failed.not_applied = True   # ty: ignore[unresolved-attribute]
            for f in hidden:  # the document stays: what was forgotten stays forgotten
                try:
                    self._set_state(f, {"state": "invalidated", "reason": f.get("invalidation_reason")})
                except Exception as e:
                    logger.error("hindsight: a fact of %s is live again after a failed delete: %s", doc, e)
            raise


def corrected(client: HindsightClient, named: str) -> Tuple[List[dict], str, str, str]:
    """What a correction replaces: find_superseded's answer, the id of the memory when that is one fact (else ""), and the
    words with which the saved row names it. The caller's own text was scanned for secrets, what the store holds was not: a
    secret in it is neither quoted nor shown. The correction is not refused for it: a held one would stop the window's replay."""
    old, why = client.find_superseded(named)
    if not old:
        return old, why, "", named
    old = [{**f, "text": "[withheld: secret-shaped]"} if secret_scan(f["text"]) else f for f in old]
    one = why == ONE_SAVE or named.startswith(_WHOLE) and not why
    return old, why, old[0]["document_id"] if one else "", old[0]["text"] if one or named.startswith(_FACT) else named


def retire_superseded(provider: Mem0MemoryProvider, client: HindsightClient, old: list, why: str, saved: list) -> Dict[str, Any]:
    """Forget what a stored correction replaces; the reply's fields. The correction is stored by
    now, so a failure here is reported and never raised. ``old`` with a ``why``: find_superseded's SEVERAL or ONE_SAVE."""
    if why == ONE_SAVE:
        return {"result": f"Fact stored. Nothing was retired: {why}.", "not_retired": why,
                "old_save": {"id": f"{_WHOLE}{old[0]['document_id']}", "memory": old[0]["text"]}}
    if old and why:
        return {"result": f"Fact stored. Nothing was retired: {why}.", "not_retired": why,
                "live_facts": [{"id": f"{_FACT}{f['id']}", "memory": f["text"]} for f in old]}
    if old and not saved:
        why = "no fact could be extracted from the new one"
    elif old:
        entry = {"op": "forget", "mode": "supersedes", "id": old[0]["document_id"], "by": saved[0]["id"]}
        failed: Dict[str, Any] = {"outcome": "fail"}
        try:
            provider._ledger_append({**entry, "outcome": "pending"})
            if n := client.retire(old, saved[0]["id"]):
                provider._ledger_append({**entry, "rows": 1, "facts": n, "outcome": "ok"})
                return {"result": "Fact stored. The fact it replaces is forgotten (memory_forget restores it).",
                        "retired": {"id": entry["id"], "facts": n}}
            why = "it was already gone"
        except Exception as e:  # health: allow BLE001 -- the correction is stored; the reply and the ledger carry the failure
            why = f"hiding it failed: {str(e)[:120]}"
            if left := getattr(e, "maybe_hidden", None):
                why += (f". The old memory {entry['id']} may be partly hidden: memory_forget with restore=true and "
                        "that id brings it back, with any other fact of it that was ever forgotten")
                failed = {"outcome": "partial", "rows": 1, "facts_unknown": left}
        provider._ledger_append({**entry, **failed, "error": why})
        if failed["outcome"] == "partial":
            return {"result": f"Fact stored. The fact it replaces was not retired: {why}.", "not_retired": why}
    return {"result": f"Fact stored. Nothing was retired: {why}.", "not_retired": why}


class RecallClient(_DirectRestMem0Client):
    """``recall_backend: hindsight`` with ``backend: mem0``: search only. Hindsight answers; when it
    fails, this one call asks mem0. After repeated failures it is left alone for the breaker's
    cooldown. Ids are mem0 row ids, which the import puts in every fact's metadata (``mem_id``)."""

    _ONLY = "hindsight:"

    def __init__(self, config: Dict[str, Any], *, user_id: str, agent_id: str,
                 mem0_client: Callable[[], Any], turn_wait_s: float, key_file: Optional[Path] = None):
        # its ids are mem0's, so it never names single facts
        self.hindsight = HindsightClient({**config, "hindsight_curate": False}, user_id=user_id, agent_id=agent_id, key_file=key_file)
        self._mem0_client = mem0_client
        self._turn_try_s = min(_RECALL_TRY_S, 0.6 * turn_wait_s)
        self._breaker = RecallBreaker()

    def search(self, *, deadline=None, temporal_window=None, reference_date=None, **kwargs):  # mem0 refuses a reference_date
        if not self._breaker._is_breaker_open():
            # ``deadline`` = a turn is waiting: leave mem0 a part of that wait.
            own = time.monotonic() + (_RECALL_TRY_S if deadline is None else self._turn_try_s)
            try:
                response = self.hindsight.search(
                    deadline=own if deadline is None else min(own, deadline), temporal_window=temporal_window,
                    reference_date=reference_date, **kwargs)
                self._breaker._record_success()
                for row in response["results"]:
                    row["id"] = row["metadata"].get("mem_id") or f"{self._ONLY}{row['id']}"
                return response
            except TurnEnded:   # nobody waits any more: no fault of Hindsight's, and mem0 need not be asked
                raise
            except Exception as e:
                self._breaker._record_failure()
                logger.warning("hindsight recall failed, this one reads mem0: %s", _error_fields(e))
        return self._mem0_client().search(**kwargs, **({"deadline": deadline} if deadline is not None else {}))

    def not_in_mem0(self, memory_id: Any) -> bool:
        return str(memory_id).startswith(self._ONLY)
