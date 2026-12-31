"""The session store of a kanban worker's CLI, which writes its own transcript (fork, operator ruling 2026-12-22).

``hermes_state.SessionDB`` is upstream's stand-in for outside plugins and carries only the plugin guide's methods, so
the CLI's resume, title and empty-session paths raised on it. This adds the reads every other classic CLI gets from
``GatewaySessionStore``, over the same handle. ``rewind_user_turn`` (/undo, /retry) is not here: a worker runs ``-q``."""
from hermes_cli.gateway_session_store import SurfaceLabelReader
from hermes_state import _media_root, _SessionDB

_READS = frozenset({"assert_resume_safe", "get_compression_tip", "get_resume_conversations", "get_session_by_title",
                    "get_session_title", "is_kanban_owned_session", "resolve_resume_session_id"})


class WorkerSessionStore(_SessionDB):
    def __getattr__(self, name):
        if name not in _READS:
            return super().__getattr__(name)

        def read(*args, **kwargs):
            self._enter()
            try:
                return getattr(SurfaceLabelReader(self._store), name)(*args, **kwargs)
            finally:
                self._leave()
        return read

    def create_session_with_transcript(self, messages, *, live, session_id, source, **fields):
        """Create the session holding *messages* (live message dicts), there whole or not at all. *live*: the messages
        they were made from, which the caller goes on with; one whose files were gone loses their paths as its copy did."""
        from agent.transcript_repair import adopt_content
        from persistence.conversation.messages import NewMessage
        from persistence.conversation.sessions import NewSession
        self._enter()
        try:
            copied = self._store.sessions.create_with_transcript(
                NewSession(session_id=session_id, source=source, **fields), [NewMessage.from_live(m) for m in messages])
            for message, outcome in zip(live, copied.outcomes):
                if outcome.canonical_row:
                    adopt_content(message, outcome.canonical_row)
        finally:
            self._leave()

    def delete_session_if_empty(self, session_id, sessions_dir=None):
        self._enter()
        try:
            return bool(self._store.sessions.delete_if_empty(session_id, media_root=_media_root()))
        finally:
            self._leave()
