import sys; sys.path.insert(0,'../w')
from res import *
P='gateway/session_persistence.py'
sub(P,'''        data, generation = self._snapshot_routing_locked()
        self._persist_routing_data(
            data, generation, require_primary=require_primary, retired_keys=retired_keys)
''','''        self._persist_routing_data(*self._snapshot_routing_locked())
''')
sub(P,'from utils.files import atomic_json_write\n','')
sub(P,'from typing import TYPE_CHECKING, Any, Dict, Optional\n','from typing import TYPE_CHECKING, Any, Dict, Optional\nfrom utils import atomic_json_write\n')
sub(P,'''        write. Refuses (``SessionKeyConflict``) an index that spells one chat two ways. Each *replaced* key's revision moves on, superseding a ``_save_entry`` still running for
        its old route.''','''        write. Refuses (``SessionKeyConflict``) an index that spells one chat two ways. Each *replaced*
        key's revision moves on, superseding a ``_save_entry`` still running for its old route.''')
F='gateway/session.py'
C=[]
C.append('import re\nimport sqlite3\n')
C.append('''from gateway.session_identity import BROADCAST_DM_PLATFORMS, receiving_bridge_home, transport_profile_of
from gateway.session_persistence import SessionPersistenceMixin, _DB_UNPINNED, _SESSIONS_JSON_README
''')
C.append('from gateway.session_room_shape import SessionRoomShapeMixin\nfrom gateway.session_routing_state import RoutingIndexState\n')
C.append('t')
C.append(lambda o,b,t:t+'''        self._valid_routing_keys: set[str] = set()
        self._reported_session_key_conflicts: set[tuple[str, str]] = set()
        self.on_session_key_conflict: Optional[Callable[[Any], None]] = None
        self.source_resolver: Optional[Callable[[SessionSource], None]] = None
'''+o[o.index('        # --- sessions.json mirror writer'):])
# get_or_create checks
C.append('''            stale = self._routing_entry_staleness_in_db(observed)
            tip = self._compression_tip_for_session_id(sid)
            tip_moved = bool(tip and tip != sid)
            unbound = ((stale or tip_moved) and self._local_receipt_target(observed) is None
                       and not self._api_bound(observed))
            if not unbound:
                stale = None
            reset_reason = self._route_reset_reason(observed)
''')
C.append('t')
C.append('t')
C.append('t')
C.append('''                    # had_any_turn is the durable "had a real conversation" signal — set on the
                    # first real turn and never zeroed by transcript compression. Fall back to
                    # last_prompt_tokens > 0 for rows persisted before had_any_turn existed.
                    decision.schedule_reset(
                        reset_reason, entry, entry.had_any_turn or entry.last_prompt_tokens > 0
                    )
                self._state.drop_routes_locked([session_key])
''')
C.append('o')
C.append(lambda o,b,t:o+'        self._ensure_loaded()\n')
C.append('''        self._ensure_loaded()
        with self._lock:
            if session_key not in self._entries:
                return
            pin_key = self._chat_pin_key(session_key)

'''+'''        def _prepare(entry):
            if entry.model_override == cleaned:
                return "noop", None, None
            return "write", replace(entry, model_override=cleaned).to_dict(), None

        def _publish(entry, _state):
            entry.model_override = cleaned
            return True

        # Published only after persistence, so a failed clear remains retryable: it raises here, before
        # the chat pin below would record a clear that never landed.
        self._persist_entry_candidate(session_key, _prepare, _publish)
        if pin_key and (override is None or sanitize_model_override_identity(override)):
            # chat-model-pins.sqlite3 write: outside ``_lock`` (t_cc8533d1).
            from gateway.chat_model_pins import ChatModelPins
            ChatModelPins(self.sessions_dir).set(*pin_key, override)
''')
C.append('''            pin_key = self._chat_pin_key(session_key)
        if pin_key:
            # chat-model-pins.sqlite3 read: outside ``_lock`` (t_cc8533d1).
            from gateway.chat_model_pins import ChatModelPins
            present, pin = ChatModelPins(self.sessions_dir).get(*pin_key)
            if present and pin is None:
                return None
        with self._lock:
            entry = self._entries.get(session_key)
''')
C.append(lambda o,b,t:o+'        self._ensure_loaded()\n')
def reset(o,b,t):
    i=o.index('                model_override_identity=preserved'); j=o.index('            )\n            self._discard_turn_handoff(session_key)\n',i)
    extra=''.join('    '+l+'\n' for l in o[i:j].rstrip('\n').split('\n'))
    t=t.replace('                    is_fresh_reset=True,\n','                    is_fresh_reset=True,\n'+extra)
    t=t.replace('''        if local:
''','''        self._discard_turn_handoff(session_key)
        if local:
''')
    return t
C.append(reset)
C.append('''        # Snapshot first: a refused one (SessionKeyConflict) leaves nothing pending.
        save = self._routing_save_locked(session_key)
        self._rows_pending.add(session_id)
        return new_entry, save
''')
print(len(C)); resolve(F,C)
sub(F,'''            if expected_session_id is not None and entry.session_id != expected_session_id:
                return
            if touch_activity:
                entry.updated_at = _now()
            if last_prompt''','''            if touch_activity:
                entry.updated_at = _now()
            if last_prompt''')
sub(F,'''            return old_entry

            self._discard_turn_handoff(session_key)

        try:
''','''            return old_entry
        self._discard_turn_handoff(session_key)

        try:
''')
sub(F,'''        with self._lock:
            entry = self._entry_locked(session_key)
            if entry is None:
                return False
            if expected_session_id is not None''','''        self._ensure_loaded()
        with self._lock:
            entry = self._entries.get(session_key)
            if entry is None:
                return False
            if expected_session_id is not None''')
