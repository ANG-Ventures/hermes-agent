import sys; sys.path.insert(0,'../w')
from res import *
import subprocess
F='gateway/session_lifecycle.py'
open(F,'w').write(open('../w/theirs_session_lifecycle.py').read())
sub(F,'''    started_at = entry.active_turn_started_at
    if not entry.active_turn_token or started_at is None or entry.suspended:
        return False
''','''    started_at = entry.active_turn_started_at
    if not entry.active_turn_token or started_at is None or entry.suspended:
        return False
    if entry.user_stopped_at is not None:
        # The user killed this turn on purpose; a crash marker left behind by the same stop must
        # not revive it.
        return False
''')
s=open(F).read()
i=s.index('    def mark_resume_pending(self'); j=s.index('    def snapshot_stop_targets(')
s=s[:i]+'''    def mark_resume_pending(
        self, session_key: str, reason: str = "restart_timeout", *,
        resume_kind: Optional[str] = None, resume_handoff: Optional[str] = None,
        resume_request_id: Optional[str] = None,
    ) -> bool:
        """Mark a session resumable after a restart interruption (keeps the session_id/transcript,
        unlike ``suspend_session``). True if marked. The in-memory mark lives in
        ``_mark_resume_pending_in_memory_locked`` (legacy-alias redirect, never re-arms a
        suspended or /stop'd session); every hedge mark flows through it."""
        self._ensure_loaded()
        with self._lock:
            if not self._mark_resume_pending_in_memory_locked(
                session_key, reason, resume_kind=resume_kind, resume_handoff=resume_handoff,
                resume_request_id=resume_request_id,
            ):
                return False
            if getattr(self, "_resume_mark_batch_depth", 0):
                self._resume_mark_batch_dirty = True
                return True
        self._save_index()
        return True

    def begin_resume_mark_batch(self) -> None:
        """Defer the routing-index save of every ``mark_resume_pending`` until the matching
        ``end_resume_mark_batch``. A shutdown pass marks every running session, and a per-mark
        save rewrites the whole index each time (11.1 s for 10 sessions, t_edfc146c).
        Nests; only the outermost end saves."""
        with self._lock:
            self._resume_mark_batch_depth = getattr(self, "_resume_mark_batch_depth", 0) + 1

    def end_resume_mark_batch(self) -> bool:
        """Close a batch; the outermost close persists the deferred marks with ONE full save.

        Returns True when it saved. A failed save is logged and retried ONCE; a second failure
        propagates. No state survives the batch: parity with the pre-batch per-mark saves, where a
        failed save was only covered by the next mark's full rewrite in the same pass.
        """
        with self._lock:
            depth = max(0, getattr(self, "_resume_mark_batch_depth", 0) - 1)
            self._resume_mark_batch_depth = depth
            if depth:
                return False
            dirty = getattr(self, "_resume_mark_batch_dirty", False)
            self._resume_mark_batch_dirty = False
        if not dirty:
            return False
        try:
            self._save_index()
        except Exception as e:
            logger.warning("batched resume-mark save failed, retrying once: %s", e)
            self._save_index()
        return True

    def clear_resume_pending(self, session_key: str, **kw) -> bool:
        """Clear the resume-pending flag after a successful resumed turn; True if cleared.

        ``marked_at`` (optional): the ``last_resume_marked_at`` the caller's turn started from.
        When given, a mark written AFTER that snapshot (a concurrent shutdown drain) is left in
        place — it is not the mark this turn recovered from (FleetReview #1043).
        """
        def _ours(entry: SessionEntry) -> bool:
            if not entry.resume_pending:
                return False
            if "marked_at" in kw and entry.last_resume_marked_at != kw["marked_at"]:
                logger.info(
                    "Keeping resume mark for %s: re-marked during the turn (%s -> %s)",
                    session_key, kw["marked_at"], entry.last_resume_marked_at)
                return False
            return True

        def _prepare(entry: SessionEntry):
            if not _ours(entry):
                return ("abort", None, None)
            # Save first (off-lock via _persist_entry_candidate). Clearing in memory before a save
            # that fails would let a retry see the flag as cleared and send, while the next boot
            # loads it as still set.
            candidate = entry.to_dict()
            candidate.update(RESUME_RESET)
            return ("write", candidate, entry.last_resume_marked_at)

        def _publish(current: SessionEntry, marked_at: Any) -> bool:
            # A mark written while the clear was being saved is newer than it: prepare again.
            if current.last_resume_marked_at != marked_at or not _ours(current):
                return False
            _reset_resume(current)
            return True

        return self._persist_entry_candidate(session_key, _prepare, _publish)

'''+s[j:]
open(F,'w').write(s)
