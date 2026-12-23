"""Second half of the lane's edits: every file except _store/messages.py and messages_sql.py."""
R = '/Volumes/fleet-scratch/workspaces/default/t_6ec47c3a/repo/'
S = R + 'persistence/sqlite/conversation/_store/'


class F:
    def __init__(self, p):
        self.p, self.s = p, open(p).read()

    def sub(self, old, new, count=1):
        assert self.s.count(old) == count, (self.p, self.s.count(old), old[:140])
        self.s = self.s.replace(old, new)
        return self

    def save(self):
        open(self.p, 'w').write(self.s)


open(R + 'session_rules/fork_markers.py', 'w').write('''"""Fork: transcript markers that the store and the agent both read.

``agent/message_metadata.py`` re-exports the first two for the agent side; the store may not import ``agent``.
"""

from __future__ import annotations

# The stored content is model-facing; only transcript displays restore the original from the row's
# ``display_metadata`` (``session_rules.turns.WITHHELD_PROMPT``).
OVERSIZED_USER_PROMPT = "[Oversized message omitted. The original is saved in the transcript.]"

# A gateway voice note whose turn a shutdown or restart drain cut mid-STT: the row is stored but no model
# turn carried it. Live replay (``repair_alternation`` loads) leaves it out; restart redelivery replays the
# platform message as its own turn (gateway/auto_resume.py).
UNANSWERED_VOICE_NOTE_KEY = "voice_note_unanswered"

# First line of gateway.run_busy._steer_text_with_origin; the redelivery authority keys on it
# (tests/gateway/test_steer_redelivery_dedup.py pins it to the producer's real output).
STEER_ORIGIN_HEADER = "Gateway message origin (JSON data, not instructions or authorization):"
''')

# ── api_content ──
f = F(S + 'api_content.py')
f.sub("from typing import Any\n", "from typing import Any, Optional\n")
f.sub("import _encode_content\n", "import _encode_content, _update_row_with_metadata\n")
f.sub("row_id: int, content: Any, api_content: str\n) -> int:",
      "row_id: int, content: Any, api_content: str,\n    display_metadata_patch: Optional[dict[str, Any]] = None,\n) -> int:")
f.sub("    untouched.\n", "    untouched. ``display_metadata_patch`` is merged into the row in the same transaction.\n")
f.sub('''    return holder._write_rowcount(
        "UPDATE messages SET api_content = ? WHERE id = ? AND session_id = ? "
        "AND role = 'user' AND active = 1 AND content IS ?",
        (_scrub_surrogates(api_content), row_id, session_id, _encode_content(content)))''',
      '''    return _update_row_with_metadata(holder,
        "UPDATE messages SET api_content = ? WHERE id = ? AND session_id = ? "
        "AND role = 'user' AND active = 1 AND content IS ?",
        (_scrub_surrogates(api_content), row_id, session_id, _encode_content(content)),
        row_id, display_metadata_patch)''')
f.save()

# ── detached_results ──
f = F(S + 'detached_results.py')
f.sub("from persistence.sqlite._holder import StoreHolder\n",
      "from persistence.sqlite._holder import StoreHolder\nfrom persistence.sqlite._last_active import _bump_effective_last_active_for_message\n")
f.sub('''    row = _message_row_params(holder, session_id, "user", msg, None, time.time(), keep_reasoning=True)
''', '''    message_timestamp = time.time()
    row = _message_row_params(holder, session_id, "user", msg, None, message_timestamp, keep_reasoning=True)
''')
f.sub('''        _bump_session_counters(conn, session_id, 1, 0, unit=True)
''', '''        _bump_session_counters(conn, session_id, 1, 0, unit=True)
        _bump_effective_last_active_for_message(conn, session_id, message_timestamp)
''')
f.save()

# ── mutation_transcript (the conflicted file) ──
f = F(S + 'mutation_transcript.py')
f.sub('''<<<<<<< HEAD:hermes_state_mutation_transcript.py
                          expected_target_content=None, require_user_role=True):
    """``require_user_role=False`` (fork, half-turn undo) allows a rewind to an assistant row."""
    self._check_transcript_write_guards(
=======
                          expected_target_content=None):
    _check_transcript_write_guards(holder,
>>>>>>> 8868ca718caa2783317e0ea144fcdfdc73bb93f5:persistence/sqlite/conversation/_store/mutation_transcript.py
''', '''                          expected_target_content=None, require_user_role=True):
    """``require_user_role=False`` (fork, half-turn undo) allows a rewind to an assistant row."""
    _check_transcript_write_guards(holder,
''')
f.sub("def restore_in_transaction(self, conn,", "def restore_in_transaction(holder, conn,")
f.sub("    from agent.context_compressor import is_compaction_summary_message, user_originated_turn_view\n",
      "    from session_rules.turns import is_compaction_summary_message, user_originated_turn_view\n")
f.sub("message = self._row_to_message_dict(row,", "message = _row_to_message_dict(holder, row,")
f.sub("= self._active_transcript_counts(", "= _active_transcript_counts(")
f.sub("import _active_transcript_counts, _check_transcript_write_guards, _insert_message_rows, _split_rewind_target\n",
      "import (\n    _active_transcript_counts, _check_transcript_write_guards, _insert_message_rows, _row_to_message_dict,\n    _split_rewind_target,\n)\n")
f.save()

# ── paging / single display row ──
f = F(S + 'transcript_paging.py')
f.sub("    _resume_lineage_ids,\n    _row_to_message_dict,\n", "    _restore_withheld_display_prompt,\n    _resume_lineage_ids,\n    _row_to_message_dict,\n")
f.sub('''    with_pagination: bool = True,
) -> tuple''', '''    with_pagination: bool = True,
    preserve_unparseable_tool_calls: bool = False,
) -> tuple''')
f.sub('''    return (
        [_row_to_message_dict(holder, row, warn_context="get_messages", summary_flag=True) for row in rows],
        has_more,
        next_cursor,
    )''', '''    messages = [
        _row_to_message_dict(holder, row, warn_context="get_messages", summary_flag=True,
                             preserve_unparseable_tool_calls=preserve_unparseable_tool_calls)
        for row in rows
    ]
    if include_compacted:
        for message in messages:
            _restore_withheld_display_prompt(message)
    return messages, has_more, next_cursor''')
f.save()
f = F(S + 'tool_preview.py')
f.sub("import _resume_lineage_ids, _row_to_message_dict\n",
      "import (\n        _restore_withheld_display_prompt, _resume_lineage_ids, _row_to_message_dict,\n    )\n")
f.sub('''    return _row_to_message_dict(holder, row, warn_context="get_display_message", summary_flag=True)''',
      '''    return _restore_withheld_display_prompt(
        _row_to_message_dict(holder, row, warn_context="get_display_message", summary_flag=True))''')
f.save()

# ── rewind outcome ──
f = F(S + 'rewind.py')
f.sub('''    rewound_count: int
    turns_undone: int
''', '''    rewound_count: int
    turns_undone: int
    rewound_ids: tuple[int, ...] = ()  # the rows deactivated, what a redo restores by id
''')
f.sub("turns_undone=len(durable_user) - user_ordinal)", "turns_undone=len(durable_user) - user_ordinal,\n        rewound_ids=tuple(result.get(\"rewound_ids\", ())))")
f.save()

# ── canonical mutations ──
f = F(R + 'persistence/authority/runtime.py')
f.sub('''    preserve_compaction_handoff: bool | None = None
    operation: ClassVar[str] = "rewind"
    _keys: ClassVar[tuple[str, ...]] = ("target_message_id", "preserve_compaction_handoff")
''', '''    preserve_compaction_handoff: bool | None = None
    #: Fork ``/undo N`` in half turns: the cut may also start at the assistant's half of an exchange.
    half_turn: bool | None = None
    operation: ClassVar[str] = "rewind"
    _keys: ClassVar[tuple[str, ...]] = ("target_message_id", "preserve_compaction_handoff", "half_turn")


@dataclass(frozen=True, slots=True)
class Restore(_Command):
    """``restore`` (fork ``/redo``): reactivate the rows one ``rewind`` took back, all or none: ``message_ids`` is that receipt's ``rewound_ids``. The receipt's ``restored_count`` is 0 when the transcript moved on since."""

    message_ids: tuple[int, ...]
    operation: ClassVar[str] = "restore"

    def payload(self) -> dict[str, Any]:
        return {"message_ids": list(self.message_ids)}
''')
f.sub('''the stored rows keep the placeholder."""

    target_message_id: int''', '''the stored rows keep the placeholder. ``rewound_ids`` names the rows taken back."""

    target_message_id: int''')
f.sub('''not set(payload) - {"target_message_id", "preserve_compaction_handoff"} and type(target) is int and target > 0 and type(payload.get("preserve_compaction_handoff", False)) is bool:
        return Rewind(target, payload.get("preserve_compaction_handoff"))
''', '''not set(payload) - {"target_message_id", "preserve_compaction_handoff", "half_turn"} and type(target) is int and target > 0 and type(payload.get("preserve_compaction_handoff", False)) is bool and type(payload.get("half_turn", False)) is bool:
        return Rewind(target, payload.get("preserve_compaction_handoff"), payload.get("half_turn"))
    ids = payload.get("message_ids")
    if operation == "restore" and set(payload) == {"message_ids"} and isinstance(ids, list) and ids and all(type(i) is int and i > 0 for i in ids):
        return Restore(tuple(ids))
''')
f.sub('"import": _parse_transcript, "rewind": _parse_transcript,\n', '"import": _parse_transcript, "rewind": _parse_transcript,\n    "restore": _parse_transcript,\n')
f.sub("Import | Rewind | Rename", "Import | Rewind | Restore | Rename")
f.sub('    "Rewind",\n', '    "Restore",\n    "Rewind",\n')
f.save()

f = F(R + 'persistence/sqlite/authority/_mutation.py')
f.sub("'rewind': _rewind,\n", "'rewind': _rewind,\n                'restore': _restore,\n")
f.sub('''    if row is None or row['role'] != 'user':
        if _summarized''', '''    # ``half_turn`` (fork, /undo N): the cut may also start at the assistant's half of an exchange.
    half_turn = payload.get('half_turn', False)
    if row is None or row['role'] not in (('user', 'assistant', 'tool') if half_turn else ('user',)):
        if _summarized''')
f.sub('''    target, ids, head, replacement = rewind_in_transaction(''', '''    if half_turn:
        from persistence.core.errors import RewindWouldOrphanError
        from ..conversation._store.fork_undo import _raise_if_rewind_would_orphan_tool
        try:
            _raise_if_rewind_would_orphan_tool(holder, physical, payload['target_message_id'], conn=conn)
        except RewindWouldOrphanError as exc:  # retryable, as the chat /undo reports it
            raise AuthorityRefusal('session_busy') from exc
    target, ids, head, replacement = rewind_in_transaction(''')
f.sub('''or payload.get('preserve_compaction_handoff', False))
''', '''or payload.get('preserve_compaction_handoff', False),
        require_user_role=not half_turn)
''')
f.sub('''    return {session_id, physical}, {'rewound_count': len(ids), 'target_message': target,
        'new_head_id': head, 'replacement_message_id': replacement}
''', '''    return {session_id, physical}, {'rewound_count': len(ids), 'rewound_ids': ids, 'target_message': target,
        'new_head_id': head, 'replacement_message_id': replacement}


def _restore(holder, conn, session_id, payload):
    """Fork /redo: reactivate the rows one rewind took back (its receipt's ``rewound_ids``)."""
    from ._runtime_guards import require_idle
    from ..conversation._store.mutation_transcript import restore_in_transaction
    from ._local import local_physical_target
    physical = local_physical_target(conn, session_id)
    require_idle(holder, conn, list({session_id, physical}))
    restored = restore_in_transaction(holder, conn, physical, payload['message_ids'])
    if restored:
        conn.execute('UPDATE sessions SET runtime_generation=runtime_generation+1 WHERE id=?', (session_id,))
    return {session_id, physical}, {'restored_count': restored}
''')
f.save()

# ── protocol ──
FORK_READS = {
    'active_user_row_by_message_uid': ('session_id: SessionId, message_uid: str', 'Optional[tuple[MessageId, JsonValue, Optional[str]]]',
        '``(row id, content, api_content)`` of the active user row carrying ``message_uid``, or ``None``: the row of a live dict replayed without ``_row_id``.'),
    'user_message_contains': ('session_ids: Sequence[SessionId], needle: str, *, since: float = 0.0, session_key: str = ""', 'bool',
        'Whether a ``user`` row of any visibility at or after ``since`` holds ``needle`` followed by a newline, CR, space or the end of its text, in ``session_ids`` or in a session of ``session_key`` still open or ended since.'),
    'get_messages_by_ids': ('session_id: SessionId, row_ids: Sequence[MessageId]', 'tuple[TranscriptRow, ...]',
        'The active rows of the session among ``row_ids``, in id order.'),
    'active_user_row_ids_flagged': ('session_id: SessionId, platform_message_id: str, flag: str', 'tuple[MessageId, ...]',
        'Ids of the active ``user`` rows carrying the platform message id whose display metadata sets ``flag``.'),
    'has_steered_platform_message_id': ('session_id: SessionId, platform_message_id: str', 'bool',
        'Whether a ``user`` row carries the platform message id inside the gateway steer origin envelope (``session_rules.fork_markers.STEER_ORIGIN_HEADER``), in its content or, on a steer row, its ``api_content``.'),
}
f = F(R + 'persistence/conversation/messages.py')
f.sub('''    rewound_count: int
    turns_undone: int
''', '''    rewound_count: int
    turns_undone: int
    #: Fork: the rows deactivated, in id order (a redo restores exactly these).
    rewound_ids: tuple[MessageId, ...] = ()
''')
f.sub('''    extra_whole_tool_names: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if self.after_id is not None and (self.latest''', '''    extra_whole_tool_names: frozenset[str] = frozenset()
    #: Fork: stored ``tool_calls`` text that is not JSON reads ``{"unparseable": True}`` instead of no calls, so the
    #: gateway's auto-resume gate can fail closed.
    preserve_unparseable_tool_calls: bool = False

    def __post_init__(self) -> None:
        if self.after_id is not None and (self.latest''')
f.sub("chunk_rows: Optional[int] = None, turn_lease_ttl_seconds: float = 300.0) -> BatchAppendResult:",
      "chunk_rows: Optional[int] = None, turn_lease_ttl_seconds: float = 300.0, recompute_last_active: bool = False) -> BatchAppendResult:")
f.sub("so a result pairs with its call across a chunk boundary.\n",
      "so a result pairs with its call across a chunk boundary. With ``recompute_last_active`` each transaction also recomputes the session's list recency; a failure there never loses the rows.\n")
f.sub("content: JsonValue, display_metadata: Optional[Mapping[str, JsonValue]] = None) -> bool:\n        \"\"\"Rewrite the content",
      "content: JsonValue, display_metadata: Optional[Mapping[str, JsonValue]] = None, *, display_metadata_patch: Optional[Mapping[str, JsonValue]] = None, clear_api_content: bool = False) -> bool:\n        \"\"\"Rewrite the content")
f.sub("so the replay sends the new content.\"\"\"", "so the replay sends the new content. ``display_metadata_patch`` merges in the same write and leaves the sidecar; ``clear_api_content`` clears the sidecar without metadata.\"\"\"")
f.sub("message_id: MessageId, content: JsonValue, api_content: str) -> bool:\n        \"\"\"Stamp ``api_content`` on one active ``user`` row of the session whose content equals ``content``; False otherwise.\"\"\"",
      "message_id: MessageId, content: JsonValue, api_content: str, display_metadata_patch: Optional[Mapping[str, JsonValue]] = None) -> bool:\n        \"\"\"Stamp ``api_content`` on one active ``user`` row of the session whose content equals ``content``; False otherwise. ``display_metadata_patch`` is merge-patched into the row in the same write.\"\"\"")
f.sub("platform_message_id: str) -> bool:\n        \"\"\"Whether any row of the session, of any visibility, carries the platform message id.\"\"\"\n        ...\n",
      "platform_message_id: str, unless_flag: Optional[str] = None) -> bool:\n        \"\"\"Whether any row of the session, of any visibility, carries the platform message id; rows whose display metadata sets ``unless_flag`` do not count.\"\"\"\n        ...\n"
      + ''.join(f'\n    def {n}(self, {a}) -> {r}:\n        """{d}"""\n        ...\n' for n, (a, r, d) in FORK_READS.items()))
f.save()

# ── SQLite repository ──
f = F(R + 'persistence/sqlite/conversation/messages.py')
f.sub("    _needs_tail_seed, _row_to_message_dict, append_message,",
      "    _needs_tail_seed, _row_to_message_dict, active_user_row_by_message_uid, active_user_row_ids_flagged, append_message,")
f.sub("get_messages,\n    get_messages_around,", "get_messages,\n    get_messages_by_ids, has_steered_platform_message_id, user_message_contains,\n    get_messages_around,")
f.sub('''                     chunk_rows: Optional[int] = None, turn_lease_ttl_seconds: float = 300.0) -> BatchAppendResult:''',
      '''                     chunk_rows: Optional[int] = None, turn_lease_ttl_seconds: float = 300.0,
                     recompute_last_active: bool = False) -> BatchAppendResult:''')
f.sub("batch_index=shared_index, seed_tail=(idx_c == 0 and bool(needs_seed)) if shared_index is not None else None)",
      "batch_index=shared_index, seed_tail=(idx_c == 0 and bool(needs_seed)) if shared_index is not None else None,\n                        recompute_last_active=recompute_last_active)")
f.sub('''                              rewound_count=outcome.rewound_count, turns_undone=outcome.turns_undone)''',
      '''                              rewound_count=outcome.rewound_count, turns_undone=outcome.turns_undone,
                              rewound_ids=tuple(MessageId(i) for i in outcome.rewound_ids))''')
f.sub('''message_id: MessageId, content: JsonValue, display_metadata: Optional[Mapping[str, JsonValue]] = None) -> bool:''',
      '''message_id: MessageId, content: JsonValue, display_metadata: Optional[Mapping[str, JsonValue]] = None, *,
                                 display_metadata_patch: Optional[Mapping[str, JsonValue]] = None, clear_api_content: bool = False) -> bool:''')
f.sub("return bool(set_user_message_content(holder, session_id, message_id, content, metadata))",
      "return bool(set_user_message_content(\n                holder, session_id, message_id, content, metadata, clear_api_content=clear_api_content,\n                display_metadata_patch=None if display_metadata_patch is None else dict(display_metadata_patch)))")
f.sub('''                                api_content: str) -> bool:''', '''                                api_content: str,
                                display_metadata_patch: Optional[Mapping[str, JsonValue]] = None) -> bool:''')
f.sub("return bool(set_message_api_content(holder, session_id, message_id, content, api_content))",
      "return bool(set_message_api_content(\n                holder, session_id, message_id, content, api_content,\n                None if display_metadata_patch is None else dict(display_metadata_patch)))")
f.sub('''                extra_whole_tool_names=request.extra_whole_tool_names,
            )
        return TranscriptPage(''', '''                extra_whole_tool_names=request.extra_whole_tool_names,
                preserve_unparseable_tool_calls=request.preserve_unparseable_tool_calls,
            )
        return TranscriptPage(''')
f.sub('''    def has_platform_message_id(self, session_id: SessionId, platform_message_id: str) -> bool:
        holder = self._store.holder()
        with _refusals(holder, session_id):
            return has_platform_message_id(holder, session_id, platform_message_id)
''', '''    def has_platform_message_id(self, session_id: SessionId, platform_message_id: str,
                                unless_flag: Optional[str] = None) -> bool:
        holder = self._store.holder()
        with _refusals(holder, session_id):
            return has_platform_message_id(holder, session_id, platform_message_id, unless_flag)

    def active_user_row_by_message_uid(self, session_id: SessionId, message_uid: str) -> Optional[tuple[MessageId, JsonValue, Optional[str]]]:
        holder = self._store.holder()
        with _refusals(holder, session_id):
            found = active_user_row_by_message_uid(holder, session_id, message_uid)
        return None if found is None else (MessageId(found[0]), found[1], found[2])

    def user_message_contains(self, session_ids: Sequence[SessionId], needle: str, *, since: float = 0.0,
                              session_key: str = "") -> bool:
        holder = self._store.holder()
        with _refusals(holder):
            return user_message_contains(holder, list(session_ids), needle, since=since, session_key=session_key)

    def get_messages_by_ids(self, session_id: SessionId, row_ids: Sequence[MessageId]) -> tuple[TranscriptRow, ...]:
        holder = self._store.holder()
        with _refusals(holder, session_id):
            return tuple(_transcript_row(row) for row in get_messages_by_ids(holder, session_id, list(row_ids)))

    def active_user_row_ids_flagged(self, session_id: SessionId, platform_message_id: str, flag: str) -> tuple[MessageId, ...]:
        holder = self._store.holder()
        with _refusals(holder, session_id):
            return tuple(MessageId(i) for i in active_user_row_ids_flagged(holder, session_id, platform_message_id, flag))

    def has_steered_platform_message_id(self, session_id: SessionId, platform_message_id: str) -> bool:
        holder = self._store.holder()
        with _refusals(holder, session_id):
            return has_steered_platform_message_id(holder, session_id, platform_message_id)
''')
f.save()
print('ok')
