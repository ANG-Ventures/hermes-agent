import sys; sys.path.insert(0,'../w')
from res import *
F='gateway/session_persistence.py'
sub(F,'''                self._write_sessions_json_unlocked(kept)
''','''                atomic_json_write(sessions_file, kept, mode=0o600)
''')
s=open(F).read()
# cold load
old='''        deferred_reopens: list[tuple[str, str]] = []
        pre_prune_entries = dict(loaded_entries)
        stale_keys, recovered_keys = self._prune_stale_entries_dict(
            loaded_entries, loaded_held, defer_reopens=deferred_reopens)
        needs_save = bool((mirror_retired and db_load_succeeded) or stale_keys or recovered_keys)
'''
new='''        deferred_reopens: list[tuple[str, str]] = []
        # After the baseline: a folded alias reads as a local edit, so recovery cannot bring it back.
        retired_keys, conflicted = self._settle_loaded_routes(loaded_entries)
        pre_prune_entries = dict(loaded_entries)
        stale_keys, recovered_keys = ([], 0) if conflicted else self._prune_stale_entries_dict(
            loaded_entries, loaded_held, defer_reopens=deferred_reopens)
        # The write guard refuses a full save of a conflicted index until its migration has run.
        needs_save = not conflicted and bool(
            retired_keys or (mirror_retired and db_load_succeeded) or stale_keys or recovered_keys)
'''
assert s.count(old)==1; s=s.replace(old,new)
old='''            self._loaded = True
            self._routing_db_loaded = db_load_succeeded
            self._state.routing_fallback_baseline = pre_prune_baseline
'''
assert s.count(old)==1
s=s.replace(old,'''            self._loaded = True
            self._valid_routing_keys = set(self._entries)
            self._routing_db_loaded = db_load_succeeded
            self._state.routing_fallback_baseline = pre_prune_baseline
''')
old='''        if save is not None:
            self._persist_routing_data(*save)
        if mirror_retired and db_load_succeeded and not getattr(self, "_write_sessions_json", True):
            try:
                self.strip_retired_mirror_routes()
            except Exception:
                logger.warning("gateway.session: could not strip retired routes from sessions.json", exc_info=True)
'''
assert s.count(old)==1
s=s.replace(old,'''        if save is not None:
            self._persist_routing_data(*save, retired_keys=retired_keys)
            self._retire_mirror_aliases(retired_keys)
        if mirror_retired and db_load_succeeded and (conflicted or not getattr(self, "_write_sessions_json", True)):
            self._strip_mirror_after_load()
''')
# locked load
i=s.index('        self._loaded = True\n        self._valid_routing_keys = set(self._entries)\n        self._seed_chat_model_pins_locked()')
j=s.index('    def _heal_missing_origins')
s=s[:i]+'''        self._loaded = True
        self._valid_routing_keys = set(self._entries)
        self._routing_db_loaded = db_load_succeeded
        # Heal before the fallback baseline: a heal after it reads as a caller edit, and recovery
        # would then keep the stale mirror entry over the newer DB row.
        self._heal_missing_origins(self._entries.values())
        self._state.routing_fallback_baseline = None if db_load_succeeded else self._routing_data_locked()
        retired_keys, conflicted = self._settle_loaded_routes(self._entries)
        if not conflicted and (retired_keys or (mirror_retired and db_load_succeeded)):
            # Rewrite the mirror while the fences that kept those routes out still hold: a prune's
            # ages out, and the import would then restore the retired route.
            self._persist_routing_data(*self._routing_save_locked(), retired_keys=retired_keys)
            self._retire_mirror_aliases(retired_keys)
        if mirror_retired and db_load_succeeded and (conflicted or not getattr(self, "_write_sessions_json", True)):
            # No full save rewrites an existing mirror here: strip the routes from it directly,
            # or every later start imports them again.
            self._strip_mirror_after_load()
        # A hard crash skips graceful shutdown and leaves sessions.json pointing at ended sessions.
        if not conflicted:
            self._prune_stale_sessions_locked()

    def _settle_loaded_routes(self, entries: dict[str, Any]) -> tuple[set, bool]:
        """What every load does to the index it read, *entries*, before anyone can route by it: seed the
        chat model pins, then fold the legacy spellings the resolver already retires (Discord ``channel``
        -> ``group``) into their canonical keys. The adapter-driven migration runs only after every
        platform connects (76s live on 2026-09-09) while the startup-restore gate releases inbound
        replay at 30s, so an alias still loaded then made the write guard refuse the user's own chat.
        Returns the retired alias keys, and whether two spellings of one chat are still left."""
        self._seed_chat_model_pins(entries)
        retired_keys: set = set()
        try:
            _, retired_keys = self._redirect_legacy_alias_routes(entries)
        except Exception:
            logger.warning("Legacy session alias redirect failed", exc_info=True)
        conflicted = self._find_session_key_conflict(entries=entries) is not None
        if conflicted:
            logger.warning("Legacy duplicate session routes await canonical migration")
        return retired_keys, conflicted

    def _strip_mirror_after_load(self) -> None:  # noqa: atomic-write-on-loop loop-conditional guard: runs on a worker thread whenever a loop is running
        """Best-effort :meth:`strip_retired_mirror_routes`; file I/O, so never on an event loop (the first
        load can happen inside an adapter coroutine)."""
        if self._loop_is_running():
            threading.Thread(target=self._strip_mirror_after_load, name="sessions-json-strip", daemon=True).start()
            return
        try:
            self.strip_retired_mirror_routes()
        except Exception:
            logger.warning("gateway.session: could not strip retired routes from sessions.json", exc_info=True)

'''+s[j:]
# import legacy: back to upstream's body
t=open('../w/theirs_session_persistence.py').read()
def fn(src,name):
    m=re.search(r'^    def '+name+r'\(.*?(?=^    (?:def|@)|\Z)',src,re.S|re.M); return m.group(0)
s=s.replace(fn(s,'_import_legacy_sessions_json_into'),fn(t,'_import_legacy_sessions_json_into'))
# mirror writer
i=s.index('    def _write_routing_mirror('); j=s.index('    def _save_entries(self)')
s=s[:i]+'''    def _write_routing_mirror(
        self, data: dict[str, Any], db_saved: bool, generation: int, *, retired_keys=(),
    ) -> None:
        """Write the sessions.json mirror of a full save (on a loop thread, through the writer thread once
        state.db has the save); a failure raises only when state.db was not written."""
        from gateway.routing_identity import SessionKeyConflict
        try:
            self._dispatch_sessions_json_save(
                dict(data), generation, retired_keys=retired_keys, must_be_synchronous=not db_saved)
        except SessionKeyConflict as exc:
            self._reject_session_key_conflict(exc)
        except Exception as exc:
            if not db_saved:
                raise
            # state.db is authoritative: a failed legacy mirror must not report the
            # already-committed primary write as failed.
            logger.warning(
                "gateway.session: sessions.json mirror save failed after state.db commit: "
                "%s", exc)

    def _save_sessions_json(self, data: dict[str, Any], *, retired_keys=()) -> None:
        """Write the legacy sessions.json mirror of the routing index (atomic + fsync), guarded
        by a cross-process lock and the routing-identity uniqueness check before replace."""
        from gateway.status import _try_acquire_file_lock, _release_file_lock
        from gateway.routing_identity import assert_unique_routing_entries

        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        with (self.sessions_dir / ".sessions.lock").open("a+b") as lock:
            if not _try_acquire_file_lock(lock):
                raise OSError("Session routing file is locked by another writer")
            try:
                path = self.sessions_dir / "sessions.json"
                existing = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
                assert_unique_routing_entries(data, existing, retired_keys=retired_keys)
                atomic_json_write(path, {"_README": _SESSIONS_JSON_README, **data}, mode=0o600)
            finally:
                _release_file_lock(lock)

    def _save_index(self, *, retired_keys=()) -> None:
        """Full save by a caller that does NOT hold ``_lock``. A recovered state.db is reconciled first, off
        ``_lock``, so the full write keeps its DB-only routes."""
        self._ensure_loaded()
        with self._lock:
            save = self._routing_save_locked()
        self._persist_routing_data(*save, retired_keys=retired_keys)

'''+s[j:]
# save_entry
old=fn(s,'_save_entry')
n=old
def r(a,b,c=1):
    global n
    assert n.count(a)==c,(n.count(a),a); n=n.replace(a,b)
r('lock_held: bool = False, revision: Optional[int] = None) -> bool:','lock_held: bool = False, revision: Optional[int] = None,\n        timings: Optional[dict[str, float]] = None) -> bool:')
r('''        persists a candidate BEFORE it is published (failure-atomic transitions)."""
''','''        persists a candidate BEFORE it is published (failure-atomic transitions). ``timings`` receives
        ``save_lock_s`` / ``upsert_s`` / ``fallback_s`` (see ``mark_user_stopped``)."""
        from agent.interrupt_compat import _accepts_keyword
        from gateway.routing_identity import SessionKeyConflict
''')
r('''                    return False
                serialized = dict''','''                    return False
                self._assert_unique_session_routes()
                serialized = dict''')
r('''            try:
                with state.save_lock:
                    if state.persisted''','''            try:
                asked = time.monotonic()
                with state.save_lock:
                    if timings is not None:
                        timings["save_lock_s"] = time.monotonic() - asked
                    if state.persisted''')
r('''                    store.routing.upsert_routing_entry(session_key, entry_json, routing_scope=scope)
''','''                    upsert = store.routing.upsert_routing_entry
                    kwargs: dict[str, Any] = {"routing_scope": scope}
                    if timings is not None and _accepts_keyword(upsert, "timings"):
                        kwargs["timings"] = timings
                    started = time.monotonic()
                    try:
                        upsert(session_key, entry_json, **kwargs)
                    finally:
                        if timings is not None:
                            timings["upsert_s"] = time.monotonic() - started
                    self._lazy("_valid_routing_keys", set).add(session_key)
''')
r('''            except Exception as exc:
                logger.warning(
                    "gateway.session: single-entry''','''            except SessionKeyConflict as exc:
                self._reject_session_key_conflict(exc)
            except Exception as exc:
                logger.warning(
                    "gateway.session: single-entry''')
i=n.index('        if entry_data is not None:\n            # Full-snapshot fallback')
n=n[:i]+'''        started = time.monotonic()
        try:
            if entry_data is not None:
                # Full-snapshot fallback carrying the candidate transition (fenced by per-key revision).
                with guard:
                    if state.key_revisions.get(session_key, revision) != revision:
                        return False
                    fallback_data = self._routing_data_locked()
                    state.last_full_snapshot_generation = max(state.last_full_snapshot_generation, revision)
                fallback_data[session_key] = dict(entry_data)
                self._persist_routing_data(fallback_data, revision)
            else:
                self._save_entries()
        finally:
            if timings is not None:
                timings["fallback_s"] = time.monotonic() - started
        return True

    def _save_entry_durably(self, session_key: str, *, timings: Optional[dict[str, float]] = None) -> None:
        """``_save_entry`` that returns only once a row serialized at or after this call is on disk.
        ``_save_entry`` gives way to a newer write of the key that may still be in flight, which is not
        enough for a caller that acknowledges the change (``/stop``)."""
        while not self._save_entry(session_key, timings=timings):
            with self._lock:
                if session_key not in self._entries:
                    return

'''
s=s.replace(old,n)
old='''                    observed = entry
                    revision = self._state.bump_key_revision_locked(session_key)
'''
assert s.count(old)==1
s=s.replace(old,'''                    observed = entry
                    self._assert_unique_session_routes()
                    revision = self._state.bump_key_revision_locked(session_key)
''')
# reset dict
old='''RESUME_RESET: dict[str, Any] = dict(
    resume_pending=False, resume_reason=None, last_resume_marked_at=None)
'''
assert s.count(old)==1
s=s.replace(old,'''RESUME_RESET: dict[str, Any] = dict(
    resume_pending=False, resume_reason=None, last_resume_marked_at=None,
    resume_kind=None, resume_handoff=None, resume_request_id=None)
''')
s=s.replace('import asyncio\nimport contextlib\nimport functools\nimport logging\nimport json\n','import contextlib\nimport functools\nimport logging\nimport json\nimport threading\nimport time\n')
s=s.replace('from gateway.session_routing_state import SessionStoreHost\n','from gateway.session_routing_state import SessionStoreHost\nfrom utils.files import atomic_json_write\n',1)
open(F,'w').write(s)
