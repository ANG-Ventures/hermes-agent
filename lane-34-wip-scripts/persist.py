import sys; sys.path.insert(0,'../w')
from res import *
F='gateway/session_persistence.py'
C=[]
# 0 strip mirror
C.append('''        with self._state.save_lock:  # never interleaves with a full save's write
            # A snapshot queued before the fence still carries the route: let the writer thread land
            # it first. Holding ``save_lock`` keeps any new one from being queued meanwhile.
            self.drain_sessions_json_writes()
''')
C.append('t')  # 1 routing_persistence
C.append('''    def hint_session_owner(self, session_id: Optional[str], session_key: Optional[str]) -> None:
        """Keep *session_id* resolvable to *session_key*'s store after the route moves on (a /new
        rotates the entry while a write for the old session is still due). The published index
        still wins while it names an owner (``_owner_key_for_session_id`` reads it first)."""
        if session_id and session_key:
            self._state.session_owner_hints[session_id] = session_key

    def _persistence_for_session_id(self, session_id: Optional[str]):
        """The storage interface handle on the store holding *session_id*'s row (owner from the index or a
        pre-published hint; unknown ids fall back to the ambient store)."""
''')
C.append('t') # 3 load rows
C.append('t') # 4 docstring
C.append('t') # 5 loaded branch
C.append('t') # 6 reads
C.append('t') # 7 import
C.append('''        self._state.routing_fallback_baseline = None if db_load_succeeded else self._routing_data_locked()
        retired_keys, conflicted = self._settle_loaded_routes(self._entries)
''')
C.append('t') # 9 import signature
C.append('t') # 10 prune head
C.append('t') # 11 loop
C.append('''                row = store.sessions.get(entry.session_id)
                if row is None:
                    if self._is_never_persisted_stub(entry):
                        logger.warning(
                            "gateway.session: pruning old inert routing entry %r -> %s; session "
                            "row was never persisted", key, entry.session_id)
                        stale_keys.append(key)
                    continue
                if row.end_reason is None:
''')
C.append('t') # 13
C.append('t') # 14
C.append('t') # 15 _save
C.append('t') # 16 reconcile
C.append('t') # 17
C.append('t') # 18
def persist(o,b,t):
    t=t.replace('''        """Snapshot for ``_persist_routing_data`` once ``_lock`` is released, numbered after every earlier
        write.''','''        """Snapshot for ``_persist_routing_data`` once ``_lock`` is released, numbered after every earlier
        write. Refuses (``SessionKeyConflict``) an index that spells one chat two ways.''')
    t=t.replace('''        for key in replaced:
            self._state.bump_key_revision_locked(key)
''','''        self._assert_unique_session_routes()
        for key in replaced:
            self._state.bump_key_revision_locked(key)
''')
    t=t.replace('''    def _persist_routing_data(self, data: dict[str, Any], generation: int) -> bool:
''','''    def _persist_routing_data(
        self, data: dict[str, Any], generation: int, *, require_primary: bool = False, retired_keys=(),
    ) -> bool:
''')
    t=t.replace('''        store then owes a retry (``_routing_db_sync_pending``), which ``_ensure_loaded`` runs."""
''','''        store then owes a retry (``_routing_db_sync_pending``), which ``_ensure_loaded`` runs.
        ``require_primary``: a caller that demands a durable state.db commit (clearing a /model
        override) sees the failure instead of a silent JSON-only fallback that reverses after a
        restart. ``retired_keys``: alias keys the routing-identity guard must accept as retired."""
        from agent.interrupt_compat import _accepts_keyword
        from gateway.routing_identity import SessionKeyConflict
''')
    return t
C.append(persist) #19
C.append('''                    replacer = store.routing.replace_routing_entries
                    kwargs: dict[str, Any] = {"routing_scope": self._routing_scope()}
                    if retired_keys and _accepts_keyword(replacer, "retired_keys"):
                        kwargs["retired_keys"] = retired_keys
                    retired = replacer({k: json.dumps(v) for k, v in data.items()}, **kwargs)
''')
def tail(o,b,t):
    t=t.replace('self._write_routing_mirror(data, db_saved)','self._write_routing_mirror(data, db_saved, generation, retired_keys=retired_keys)')
    t=t.replace('            state.persisted_routing_generation = generation\n','            state.persisted_routing_generation = generation\n            self._valid_routing_keys = set(data)\n')
    return '''                    if require_primary:
                        raise
'''+t
C.append(tail) #21
C.append(lambda o,b,t:t) #22 save_entry .. end
resolve(F,C)
