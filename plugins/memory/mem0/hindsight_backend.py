"""Hindsight side of the mem0 plugin (mem0.json ``backend: dual | hindsight``; README "Backends").

Unused while the backend is ``mem0``. Three pieces:

  HindsightClient    the ``_DirectRestMem0Client`` interface over Hindsight v1.3.2 plus our
                     ``POST /ext/fleet/recall`` route (mem0-selfhost-deploy ``hindsight/``), so the
                     provider's recall, capture, forget and delete code runs unchanged against it.
  HindsightWriter    Hindsight's OWN durable queue file and drain worker, the mem0 id -> document
                     id map, and the write operations backend ``dual`` hands over.
  dual_client_class  the mem0 client that also hands each write it lands to the writer.

Ids: every id this module returns is a Hindsight document id. An imported row's document id is its
mem0 row id, a deliberate save made in ``dual`` uses the new mem0 row id, a captured turn uses its
capture key; ``id_map`` covers the mem0 rows whose document carries another id.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
import urllib.error
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from . import _FORGOTTEN_PREFIX, Mem0MemoryProvider, _DirectRestMem0Client
from .capture_drain import _classify_add_error
from .capture_pipeline import CapturePipeline
from .capture_queue import KIND_CONCLUDE, CaptureQueue, conclude_idem_key

logger = logging.getLogger(__name__)

# A synchronous retain runs the extraction before it answers (measured p50 6.9 s with our hooks).
# Below the drain worker's 120 s lease, so a slow retain is not leased twice.
_RETAIN_TIMEOUT_S = 100.0
_PAGE = 1000            # Hindsight trims a list page to 1,000 rows
_PROFILE_LIMIT = 20     # mem0's own default page for GET /memories
_FACTS_PER_ROW = 3      # recall returns facts; one row per document joins at most this many
_STALE_S = 7 * 86400.0  # a write still queued after this is counted and logged, never dropped
_DOC_NAMESPACE = uuid.UUID("5b0f6a3e-5d0c-4a57-9f0e-9cd88a900001")


def queue_path(home: Any) -> str:
    """One queue per profile: ``home`` is its HERMES_HOME."""
    return os.path.join(str(home), "state", "mem0-capture", "hindsight_queue.db")


def _iso(ts: Optional[float]) -> str:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return datetime.fromtimestamp(time.time(), tz=timezone.utc).isoformat()


def _fact_rows(facts: Iterable[dict], limit: int = 0, per_row: int = 0) -> List[dict]:
    """Facts -> one mem0-shaped row per document, in fact order; a document's facts are joined."""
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
            row["_facts"].append(f.get("text") or "")
    for row in rows.values():
        row["memory"] = " ".join(t for t in row.pop("_facts") if t)
    return list(rows.values())


class HindsightClient(_DirectRestMem0Client):
    _LABEL = "Hindsight"

    def __init__(self, config: Dict[str, Any], *, user_id: str, agent_id: str,
                 resolve_id: Callable[[str], str] = lambda i: i):
        super().__init__(str(config.get("hindsight_host") or ""), "", agent_id, user_id,
                         ca_bundle=str(config.get("ca_bundle") or ""))
        self._key = str(config.get("hindsight_api_key") or "").strip()
        # The bank IS the user scope: another user_id is another bank, never a filter to forget.
        # `hindsight_bank` renames the bank of the one user mem0.json pins. Unpinned, every gateway
        # sender is a user of their own, and one fixed bank would show each the others' memories.
        pinned = (Mem0MemoryProvider._truthy(config.get("pin_user_id", False))
                  and user_id == str(config.get("user_id") or "").strip())
        self.bank = str((pinned and config.get("hindsight_bank")) or user_id).strip()
        self._resolve = resolve_id
        self._bank_path = f"/v1/default/banks/{urllib.parse.quote(self.bank, safe='')}"

    # ---- transport ---------------------------------------------------------
    def _request(self, method, path, *, body=None, params=None, headers=None, missing_ok=False, **extra):
        headers = {"X-Fleet-Caller": self._agent_id, **(headers or {})}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        try:
            return self._request_once(method, path, body=body, params=params, headers=headers,
                                      follow_redirects=False, **extra)
        except urllib.error.HTTPError as e:
            if e.code == 404 and missing_ok and self._object_missing(e):
                return None
            if e.code in (401, 403, 404):
                # A wrong key, bank or route is ours to fix, not a verdict on the payload. Worded
                # without "HTTP <code>" and "refused": the drain gives up on a row for either.
                raise RuntimeError(f"Hindsight {method} not accepted: auth or route problem ({e.code})") from None
            # No response body: a 422 echoes the text it rejected.
            raise RuntimeError(f"Hindsight {method} failed: HTTP {e.code} {e.reason}") from None

    @staticmethod
    def _object_missing(error: urllib.error.HTTPError) -> bool:
        """True for v1.3.2's own "no such document / memory unit" 404. An unknown route or bank, or a
        proxy, answers 404 too, and reading that as "already gone" would leave the fact live."""
        try:
            detail = json.loads(error.read())["detail"]
        except Exception:
            return False
        return str(detail).startswith(("Document ", "Memory unit "))

    def _doc_path(self, doc: str) -> str:
        return f"{self._bank_path}/documents/{urllib.parse.quote(doc, safe='')}"

    def _facts(self, *, cap: int = 0, **params) -> Tuple[List[dict], bool]:
        """(facts, complete) from the list route, paged to the end or to ``cap`` facts."""
        out: List[dict] = []
        while True:
            page = self._request("GET", f"{self._bank_path}/memories/list",
                                 params={**params, "limit": _PAGE, "offset": len(out)})
            items = page.get("items") or []
            out += items
            if not items or len(out) >= int(page.get("total") or 0):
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
               temporal_window=None, **kwargs):
        """``POST /ext/fleet/recall``. ``rerank`` and ``keyword_search`` have no per-request switch
        there (both always run; the route itself keeps literals out of the reranker).
        ``rerank_deadline_ms`` bounds the whole exchange, since it cannot bound the rerank alone."""
        body: Dict[str, Any] = {"bank_id": self.bank, "query": query or "",
                                "types": ["world", "experience"], "budget": "mid",
                                "max_tokens": 4096, "include": {"entities": None}}
        if agent := (filters or {}).get("agent_id"):
            body.update(tags=[f"agent_id:{agent}"], tags_match="all_strict")
        if reference_date:
            body["query_timestamp"] = str(reference_date)
        if temporal_window is not None:
            body["temporal_window"] = {"start": temporal_window[0].isoformat(),
                                       "end": temporal_window[1].isoformat()}
        if rerank_deadline_ms:
            own = time.monotonic() + float(rerank_deadline_ms) / 1000.0
            deadline = own if deadline is None else min(deadline, own)
        response = self._request("POST", "/ext/fleet/recall", body=body, deadline=deadline,
                                 headers={"X-Mem0-No-Recall-Log": "1"} if no_recall_log else None)
        return {"results": _fact_rows(response.get("results") or [], int(top_k or 0), _FACTS_PER_ROW)}

    def search_meta_filtered(self, query, meta_filters, top_k=5):
        """The two metadata lookups the plugin makes: one row per live fact, id = document id."""
        filters = dict(meta_filters or {})
        if set(filters) == {"capture_idem"}:
            facts, _ = self._facts(document_id=filters["capture_idem"])
        elif set(filters) == {"dedup_hash"}:
            facts, _ = self._facts(tags=f"dedup_hash:{filters['dedup_hash']}", tags_match="any_strict")
        else:
            raise ValueError(f"unsupported metadata lookup: {sorted(filters)}")
        return {"results": [_fact_rows([f])[0] for f in facts[:top_k]]}

    def get_all(self, filters=None, limit=None, offset=None, **kwargs):
        params = {"limit": int(limit or _PROFILE_LIMIT), "offset": int(offset or 0)}
        if agent := (filters or {}).get("agent_id"):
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

    def get(self, memory_id):
        """The document as one row, {} when there is none. Forgotten = its facts are all invalidated."""
        *mapped, own = self._docs(memory_id)
        doc = next((d for d in mapped if self.document_exists(d)), own)
        facts, _ = self._facts(document_id=doc)
        forgotten = False
        if not facts:
            facts, _ = self._facts(document_id=doc, state="invalidated")
            forgotten = any(self._forgotten_fact(f) for f in facts)
        if not facts:
            # No text: callers copy a row's text into the tool result and the ledger, and all this
            # document has is the raw turn, which no scrub has read.
            return {"id": memory_id, "memory": "", "metadata": {}} if self.document_exists(doc) else {}
        row = _fact_rows(facts)[0]
        meta = dict(row["metadata"])
        if forgotten:
            meta.update(forgotten=True, original_text=row["memory"])
        return {**row, "id": memory_id, "metadata": meta}

    @staticmethod
    def _forgotten_fact(fact: dict) -> bool:
        return str(fact.get("invalidation_reason") or "").startswith(_FORGOTTEN_PREFIX)

    def document_exists(self, doc: str) -> bool:
        return self._request("GET", self._doc_path(doc), missing_ok=True) is not None

    # ---- writes ------------------------------------------------------------
    def add(self, messages, *, user_id=None, agent_id=None, metadata=None, document_id=None,
            wait=None, **kwargs):
        """Retain one item. A captured turn (``capture_idem``) waits for the extraction, so its facts
        can be scrubbed at once; a deliberate save is acknowledged and extracted by Hindsight's own
        worker. ``infer``/``prompt``/``model`` are mem0's: the bank config decides extraction."""
        meta = dict(metadata or {})
        agent = agent_id or self._agent_id
        turn = meta.get("capture_idem")
        wait = bool(turn) if wait is None else wait
        if turn:
            content = "\n\n".join(f"{m['role']}: {m['content']}" for m in messages if m.get("content"))
        else:
            content = "\n".join(m["content"] for m in messages)
        # Same agent + same fact = same document: a retry replaces it, never adds a second one.
        doc = document_id or turn or str(uuid.uuid5(_DOC_NAMESPACE, f"{agent}\x1f{' '.join(content.split())}"))
        tags = [f"write_kind:{meta.get('write_kind') or 'auto'}", f"agent_id:{agent}"]
        if meta.get("dedup_hash"):
            tags.append(f"dedup_hash:{meta['dedup_hash']}")
        meta["agent_id"] = agent
        item = {"content": content, "document_id": doc, "tags": tags,
                "metadata": {k: v if isinstance(v, str) else json.dumps(v)
                             for k, v in meta.items() if v is not None}}
        if meta.get("source_turn_at"):
            item["timestamp"] = meta["source_turn_at"]
        self._request("POST", f"{self._bank_path}/memories", body={"items": [item], "async": not wait},
                      timeout=_RETAIN_TIMEOUT_S if wait else 30)
        if not wait:
            return {"results": [{"id": doc, "event": "ADD"}]}
        facts, _ = self._facts(document_id=doc)
        if not facts and not turn:
            logger.warning("hindsight: document %s was retained but yielded no fact, so recall cannot "
                           "find it (bank config retain_strategies.fleet_chunks missing?)", doc)
        return {"results": [{"id": doc, "event": "ADD"} for _ in facts]}

    def update(self, memory_id, text=None, metadata=None, timestamp=None, **kwargs):
        """Forget, restore, or erase a scrubbed secret: the only updates the plugin makes."""
        meta = metadata or {}
        if meta.get("capture_scrubbed"):
            # Invalidating would keep the secret in the archive and in the document's own text.
            return self.delete(memory_id)
        docs = self._docs(memory_id)
        if meta.get("forgotten") is True:
            facts = [f for d in docs for f in self._facts(document_id=d)[0]]
            change = {"state": "invalidated", "reason": text or _FORGOTTEN_PREFIX}
        elif meta.get("forgotten") is False:
            # Only what a forget hid: a fact Hindsight superseded stays superseded.
            facts = [f for d in docs for f in self._facts(document_id=d, state="invalidated")[0]
                     if self._forgotten_fact(f)]
            change = {"state": "valid"}
        else:
            raise ValueError("Hindsight update supports forget and restore only")
        for f in facts:
            self._set_state(f, change)
        return {"id": memory_id, "facts": len(facts)}

    def delete(self, memory_id, delete_linked=False):
        for doc in self._docs(memory_id):
            self._delete_document(doc)
        return {}

    def _docs(self, memory_id) -> List[str]:
        """The document mapped to a mem0 row id, and the one an import may have made under the id."""
        return list(dict.fromkeys((self._resolve(str(memory_id)), str(memory_id))))

    def _set_state(self, fact: dict, change: dict) -> None:
        self._request("PATCH", f"{self._bank_path}/memories/{fact['id']}", body=change, missing_ok=True)

    def _delete_document(self, doc: str) -> None:
        # Hindsight's document delete leaves forgotten and superseded facts in its archive table, and
        # no route deletes them there: move them back first, so they go with the document.
        hidden = self._facts(document_id=doc, state="invalidated")[0]
        try:
            for f in hidden:
                self._set_state(f, {"state": "valid"})
            self._request("DELETE", self._doc_path(doc), missing_ok=True)
        except Exception:
            for f in hidden:  # the document stays: what was forgotten stays forgotten
                try:
                    self._set_state(f, {"state": "invalidated", "reason": f.get("invalidation_reason")})
                except Exception as e:
                    logger.error("hindsight: a fact of %s is live again after a failed delete: %s", doc, e)
            raise
        if self._facts(document_id=doc, state="invalidated")[0]:
            raise RuntimeError("Hindsight kept archived facts of a deleted document")


class HindsightWriter:
    """Hindsight's durable queue, drain worker and id map. Its file is not mem0's, so neither
    store's outage, backlog or dead letters can hold up the other's."""

    def __init__(self, config, *, home, user_id, agent_id, write_filters, capture_on_fn,
                 breaker_open_fn=None, on_success=None, router=None):
        from . import capture_scrub
        self._db = queue_path(home)
        self._stale_checked = 0.0
        self._on_success = on_success or (lambda: None)
        self._agent_id = agent_id
        self.client = HindsightClient(config, user_id=user_id, agent_id=agent_id, resolve_id=self.document_id)
        # Rows are leased by target, so a profile with another bank never drains them.
        self.target = f"{self.client._host}#{self.client.bank}"

        def _lookup(key):
            self._log_stale()
            return self.client.search_meta_filtered("", {"capture_idem": key}, top_k=_PAGE)["results"]

        def _add(messages, kwargs):
            stored = self.client.add(messages, **kwargs)["results"]
            self._on_success()
            return len(stored)

        self.pipe = CapturePipeline(
            capture_on_fn=capture_on_fn, add_fn=_add,
            recall_idem_fn=lambda key: len(_lookup(key)), get_written_fn=_lookup,
            scrub_fn=capture_scrub.filter_facts, forget_fn=self.client.delete,
            write_filters=write_filters, model="", breaker_open_fn=breaker_open_fn,
            alert_fn=lambda m: logger.warning("HINDSIGHT-CAPTURE-ALERT %s", m),
            queue_path=self._db, router=router, target=self.target,
            conclude_exists_fn=self._wait_for_older, conclude_add_fn=self._apply,
            retention=config.get("capture_retention"), thread_name="hindsight-capture-drain")

    def _sql(self, sql: str, args: tuple = ()) -> list:
        conn = sqlite3.connect(self._db, timeout=30.0, isolation_level=None)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS id_map (mem0_id TEXT PRIMARY KEY, document_id TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS marks (name TEXT PRIMARY KEY, at REAL NOT NULL)")
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    # ---- queue age ---------------------------------------------------------
    def stats(self) -> Dict[str, Any]:
        return {**self.pipe.stats(), "pending_over_7d": self._stale()}

    def _stale(self) -> int:
        return self._sql("SELECT COUNT(*) FROM capture_queue WHERE status IN ('pending','inflight') "
                         "AND target=? AND created_at<?", (self.target, time.time() - _STALE_S))[0][0]

    def _log_stale(self) -> None:
        """One error line a day per queue file while writes older than 7 days are waiting."""
        now = time.time()
        if now - self._stale_checked < 3600:
            return
        self._stale_checked = now
        if (count := self._stale()) and self._sql(
                "INSERT INTO marks VALUES ('stale',?) ON CONFLICT(name) DO UPDATE SET at=excluded.at "
                "WHERE at<=excluded.at-86400 RETURNING at", (now,)):
            logger.error("hindsight: %d queued write(s) have waited more than 7 days (%s)", count, self._db)

    # ---- id map ------------------------------------------------------------
    def map_ids(self, mem0_ids: Iterable[Optional[str]], document_id: str) -> None:
        for mid in mem0_ids:
            if mid and mid != document_id:
                self._sql("INSERT OR REPLACE INTO id_map VALUES (?,?)", (str(mid), document_id))

    def document_id(self, memory_id: str) -> str:
        """The document of a mem0 row id; an id with no entry is its own document (imported rows)."""
        hit = self._sql("SELECT document_id FROM id_map WHERE mem0_id=?", (memory_id,))
        return hit[0][0] if hit else memory_id

    def origin(self, document_id: str) -> Dict[str, str]:
        """Where a save's Hindsight copy goes: mem0's queue is shared by the profiles of a host, so
        the one that lands the save in mem0 may have another bank and queue (``settle_outage_save``)."""
        return {"doc": document_id, "queue": self._db, "target": self.target}

    # ---- enqueue -----------------------------------------------------------
    def start_pending(self) -> None:
        self._log_stale()
        self.pipe.maybe_start_pending()

    def enqueue_turn(self, user: str, assistant: str, *, session_id: str, turn_ordinal: int,
                     key_host: Optional[str], turn_at: Optional[float] = None,
                     provenance_fn: Callable[[], Optional[dict]] = lambda: None) -> None:
        # Always dated: Hindsight ranks by date, and a turn drained after an outage is not from today.
        self.pipe.enqueue_turn(user, assistant, session_id=session_id, turn_ordinal=turn_ordinal,
                               key_host=key_host,
                               provenance=provenance_fn() or {"source_turn_at": _iso(turn_at)})

    def _add_key(self, doc: str) -> str:
        # The bank is part of it: two banks on this host may save the same fact, and a document id
        # is unique only inside its bank.
        return f"add:{self.target}:{doc}"

    def _enqueue(self, key: str, payload: dict) -> None:
        # A finished row under the same key would keep its old place in the order and its old age.
        self._sql("DELETE FROM capture_queue WHERE idem_key=? AND status IN ('done','dead')", (key,))
        self.pipe._queue.enqueue(key, {**payload, "key": key}, kind=KIND_CONCLUDE, target=self.target)
        self.pipe.start()

    def enqueue_add(self, text: str, metadata: dict, *, agent_id: str, doc: Optional[str] = None,
                    if_missing: bool = False) -> None:
        doc = doc or str(uuid.uuid5(_DOC_NAMESPACE, f"{agent_id}\x1f{' '.join(text.split())}"))
        meta = {"source_turn_at": _iso(None), **metadata}
        self._enqueue(self._add_key(doc), {"op": "add", "doc": doc, "text": text, "agent_id": agent_id, "metadata": meta,
                                          "if_missing": if_missing})

    def enqueue_change(self, op: str, memory_id: str, *, text: Optional[str] = None,
                       metadata: Optional[dict] = None, outage_doc: Optional[str] = None) -> None:
        """op ``update`` (forget / restore / scrub) or ``delete`` of a mem0 row id. ``metadata`` is
        the mem0 row's: it names the document of a row another host wrote (no local id_map entry)."""
        meta = metadata or {}
        flags = {k: meta[k] for k in ("forgotten", "capture_scrubbed") if k in meta}
        # A restore's text is the memory itself; Hindsight still holds it, so it is not queued.
        reason = text if flags.get("forgotten") is True else None
        self._enqueue(f"{op}:{uuid.uuid4()}", {
            "op": op, "doc": str(memory_id), "text": reason, "metadata": flags,
            "alt_doc": meta.get("capture_idem"), "outage_doc": outage_doc})

    # ---- drain -------------------------------------------------------------
    def _docs(self, payload: dict) -> List[str]:
        """Every document id the row may be stored under, resolved now rather than at enqueue."""
        doc = payload["doc"]
        ids = (doc,) if payload["op"] == "add" else (
            self.document_id(doc), doc, payload.get("alt_doc"), payload.get("outage_doc"))
        return list(dict.fromkeys(i for i in ids if i))

    def _wait_for_older(self, payload: dict) -> bool:
        """Raise (= retry later) while an older queued write to the same document is outstanding:
        retries back off separately, so a forget could otherwise overtake the save it undoes."""
        self._log_stale()
        docs = self._docs(payload)
        marks = ",".join("?" * len(docs))
        older = self._sql(
            "SELECT 1 FROM capture_queue WHERE status IN ('pending','inflight') AND target=? "
            "AND rowid < (SELECT rowid FROM capture_queue WHERE idem_key=?) "
            f"AND (idem_key IN ({marks}) OR (kind=? AND (json_extract(payload,'$.doc') IN ({marks}) "
            f"OR json_extract(payload,'$.alt_doc') IN ({marks})))) LIMIT 1",
            (self.target, payload["key"], *docs, KIND_CONCLUDE, *docs, *docs))
        if older:
            raise RuntimeError("waits for an older queued write to the same document")
        return False

    def _apply(self, payload: dict) -> None:
        op, doc, client = payload["op"], payload["doc"], self.client
        if op == "add":
            if not (payload.get("if_missing") and client.document_exists(doc)):
                client.add([{"role": "user", "content": payload["text"]}], agent_id=payload["agent_id"],
                           metadata=payload["metadata"], document_id=doc, wait=True)
        elif op == "settle":
            # The mem0 row has its own document: the outage copy is a duplicate that no forget by
            # mem0 id would reach. It has none: the outage copy is its document.
            if client.document_exists(payload["alt_doc"]):
                client.delete(doc)
                self._sql("DELETE FROM id_map WHERE document_id=?", (doc,))
            else:
                self.map_ids([payload["alt_doc"]], doc)
        else:
            docs = self._docs(payload)
            held = [d for d in docs if client.document_exists(d)]
            for d in held:
                if op == "delete":
                    client.delete(d)
                else:
                    client.update(d, text=payload["text"], metadata=payload["metadata"])
            # Not retained by this queue = a row the import has not brought over yet. Dropping the
            # forget would let the import revive it, so it waits. Retained here and gone = done.
            keys = docs + [self._add_key(d) for d in docs]
            if not held and not self._sql(
                    "SELECT 1 FROM capture_queue WHERE status='done' AND target=? "
                    f"AND idem_key IN ({','.join('?' * len(keys))})", (self.target, *keys)):
                raise RuntimeError(f"{op} waits: the document is not in Hindsight yet (import pending)")
        self._on_success()


def settle_outage_save(origin: Dict[str, str], mem0_id: str) -> None:
    """A save queued for both stores during a mem0 outage is now the mem0 row ``mem0_id``. Queued for
    the profile that made the save, and decided when it drains, after the older writes of both
    documents (``HindsightWriter._apply``)."""
    key = f"settle:{uuid.uuid4()}"
    CaptureQueue(origin["queue"]).enqueue(
        key, {"op": "settle", "doc": origin["doc"], "alt_doc": mem0_id, "key": key},
        kind=KIND_CONCLUDE, target=origin["target"])


def dual_client_class(mirror: Callable[..., None]) -> type:
    """The mem0 client for backend ``dual``: reads untouched, each write also handed to ``mirror``
    (``Mem0MemoryProvider._mirror``, which never raises)."""

    class DualClient(_DirectRestMem0Client):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._rows: Dict[str, dict] = {}

        def add(self, messages, *, from_queue=False, **kwargs):
            response = super().add(messages, **kwargs)
            meta = kwargs.get("metadata") or {}
            if from_queue or meta.get("capture_idem"):
                return response  # has its own Hindsight row, or comes from a profile without Hindsight
            rows = response.get("results") if isinstance(response, dict) else response
            ids = [r.get("id") for r in rows or [] if isinstance(r, dict) and r.get("id")]
            mirror("enqueue_add", messages[0]["content"], meta,
                   agent_id=kwargs.get("agent_id") or self._agent_id, doc=ids[0] if ids else None)
            return response

        def get(self, memory_id):
            row = super().get(memory_id)
            if isinstance(row, dict) and row:
                if len(self._rows) >= 1000:
                    self._rows.clear()
                self._rows[str(memory_id)] = row
            return row

        def _known(self, memory_id) -> dict:
            """The row as the forget or delete handler just read it: what names its documents is
            gone from mem0 once the row is. {} when it cannot be read; the id alone still finds the
            document of a save or an imported row."""
            try:
                return self._rows.pop(str(memory_id), None) or super().get(memory_id) or {}
            except Exception:
                return {}

        def _outage_doc(self, row: dict) -> Optional[str]:
            """The document of this row if it was saved while mem0 was down (``_queue_conclude``)."""
            meta = row.get("metadata") or {}
            text = meta.get("original_text") or row.get("memory")
            agent = row.get("agent_id") or meta.get("agent_id") or self._agent_id
            return conclude_idem_key(self._user_id, agent, text, self._host) if text else None

        def _changed(self, call, *change, **kwargs):
            try:
                result = call()
            except Exception as e:
                # A timeout or 5xx may have committed in mem0, and a second try would then find
                # nothing to change: hand it over. A refusal or an unsent request changed nothing.
                if _classify_add_error(e) == "possibly_written":
                    mirror("enqueue_change", *change, **kwargs)
                raise
            mirror("enqueue_change", *change, **kwargs)
            return result

        def update(self, memory_id, text=None, metadata=None, timestamp=None, **kwargs):
            row = self._known(memory_id)
            return self._changed(
                lambda: super(DualClient, self).update(memory_id, text=text, metadata=metadata),
                "update", memory_id, text=text, metadata=metadata, outage_doc=self._outage_doc(row))

        def delete(self, memory_id, delete_linked=False):
            row = self._known(memory_id)
            return self._changed(
                lambda: super(DualClient, self).delete(memory_id, delete_linked=delete_linked),
                "delete", memory_id, metadata=row.get("metadata"), outage_doc=self._outage_doc(row))

    return DualClient


def window_add_fn(config: Dict[str, Any], backend: str, home: str,
                  mem0_add: Optional[Callable[[dict], Any]]) -> Callable[[dict], Any]:
    """window.py's journal replay for ``dual`` (mem0, then Hindsight's queue) and ``hindsight``."""
    writers: Dict[tuple, HindsightWriter] = {}

    def _add(entry: dict) -> Any:
        user, agent = str(entry.get("user_id") or ""), str(entry.get("agent_id") or "")
        meta = {"write_kind": "deliberate", "dedup_hash": Mem0MemoryProvider._bgr_norm_hash(entry["text"])}
        if entry.get("ts"):
            meta["source_turn_at"] = entry["ts"]
        if (user, agent) not in writers:
            writers[user, agent] = HindsightWriter(
                config, home=home, user_id=user, agent_id=agent, write_filters={}, capture_on_fn=lambda: False)
        writer = writers[user, agent]
        if backend == "hindsight":
            return writer.client.add([{"role": "user", "content": entry["text"]}], metadata=meta, wait=True)
        result = mem0_add(entry)
        # Already in mem0 = maybe an earlier replay that failed right here, so the row as mem0 has it
        # is queued too, for a document that is missing only. A captured turn's row has its turn's.
        row = result.get("row") if isinstance(result, dict) else None
        ids = [r.get("id") for r in ([row] if row else Mem0MemoryProvider._unwrap_results(result))]
        held = (row or {}).get("metadata") or {}
        if not held.get("capture_idem"):
            doc = writer.document_id(ids[0]) if ids else None
            writer.enqueue_add((row or {}).get("memory") or entry["text"], {**meta, **held}, agent_id=agent,
                               doc=doc, if_missing=bool(row))
        return result
    return _add
