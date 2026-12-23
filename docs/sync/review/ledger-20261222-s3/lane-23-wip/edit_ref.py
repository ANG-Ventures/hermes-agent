"""The in-memory reference backend: the same fork verbs and arguments as the SQLite one."""
exec(open('/Volumes/fleet-scratch/workspaces/default/t_6ec47c3a/w/edit_rest.py').read().split("open(R + 'session_rules")[0])
C = R + 'tests/contracts/_reference/'

f = F(C + 'conversation/messages_writes.py')
f.sub('''                     turn_lease_ttl_seconds: float = 300.0) -> BatchAppendResult:
''', '''                     turn_lease_ttl_seconds: float = 300.0, recompute_last_active: bool = False) -> BatchAppendResult:
        # ``recompute_last_active`` refreshes a derived SQLite column; this backend derives recency on read.
''')
f.sub('''content: JsonValue, display_metadata: Optional[Mapping[str, JsonValue]] = None) -> bool:
        scope = self._backend.scope
        row = self._active_row(scope, session_id, message_id, "user")
''', '''content: JsonValue, display_metadata: Optional[Mapping[str, JsonValue]] = None, *,
                                 display_metadata_patch: Optional[Mapping[str, JsonValue]] = None, clear_api_content: bool = False) -> bool:
        scope = self._backend.scope
        row = self._active_row(scope, session_id, message_id, "user")
''')
f.sub('''display_metadata=stored.display_metadata, api_content=None)
        self._bump_transcript_revision(scope, session_id)
''', '''display_metadata=stored.display_metadata, api_content=None)
        if clear_api_content:
            row.message = replace(row.message, api_content=None)
        self._patch_metadata(row, display_metadata_patch)
        self._bump_transcript_revision(scope, session_id)
''')
f.sub('''content: JsonValue, api_content: str) -> bool:
        scope = self._backend.scope
        row = self._active_row(scope, session_id, message_id, "user")
        return row is not None and self._stamp_api_content(scope, session_id, row, content, api_content)
''', '''content: JsonValue, api_content: str,
                                display_metadata_patch: Optional[Mapping[str, JsonValue]] = None) -> bool:
        scope = self._backend.scope
        row = self._active_row(scope, session_id, message_id, "user")
        if row is None or not self._stamp_api_content(scope, session_id, row, content, api_content):
            return False
        self._patch_metadata(row, display_metadata_patch)
        return True

    @staticmethod
    def _patch_metadata(row: _StoredRow, patch: Optional[Mapping[str, JsonValue]]) -> None:
        if patch:
            merged = _merge_patch(row.message.display_metadata or {}, patch)
            row.message = replace(row.message, display_metadata=_payload(replace(row.message, display_metadata=merged)).display_metadata)
''')
f.save()

f = F(C + 'conversation/messages_reads.py')
f.sub('''        rows = tuple(row.as_transcript_row(sid) for sid, row in page)
        if request.tool_preview_chars is not None:
''', '''        rows = tuple(row.as_transcript_row(sid) for sid, row in page)
        if request.view is TranscriptView.DISPLAY:
            rows = tuple(_with_withheld_prompt(row) for row in rows)
        if request.tool_preview_chars is not None:
''')
f.sub('''class MessageReadsMixin(MessageBase):''', '''def _with_withheld_prompt(row: TranscriptRow) -> TranscriptRow:
    """A display read shows an oversized prompt's original, kept in the row's display metadata."""
    original = (row.display_metadata or {}).get(WITHHELD_PROMPT)
    if row.role == "user" and isinstance(row.content, str) and row.content.endswith(OVERSIZED_USER_PROMPT) and isinstance(original, str):
        return replace(row, content=row.content[:-len(OVERSIZED_USER_PROMPT)] + original)
    return row


def _holds_word(text: Any, needle: str) -> bool:
    return isinstance(text, str) and any(needle + end in text + "\\n" for end in ("\\n", " ", "\\r"))


class MessageReadsMixin(MessageBase):''')
f.sub("from session_rules.media import ARCHIVE_POINTER_MARKERS\n",
      "from session_rules.fork_markers import OVERSIZED_USER_PROMPT, STEER_ORIGIN_HEADER\nfrom session_rules.media import ARCHIVE_POINTER_MARKERS\nfrom session_rules.turns import STEER_DISPLAY_KIND, WITHHELD_PROMPT\n")
f.sub('''platform_message_id: str) -> bool:
        scope = self._backend.scope
        transcript = self._transcript(scope, session_id)
        return transcript is not None and any(row.message.platform_message_id == platform_message_id for row in transcript.rows)
''', '''platform_message_id: str, unless_flag: Optional[str] = None) -> bool:
        scope = self._backend.scope
        transcript = self._transcript(scope, session_id)
        return transcript is not None and any(
            row.message.platform_message_id == platform_message_id
            and not (unless_flag and (row.message.display_metadata or {}).get(unless_flag))
            for row in transcript.rows)

    def _active_users(self, session_id: SessionId) -> list[_StoredRow]:
        transcript = self._transcript(self._backend.scope, session_id)
        return [row for row in (transcript.active() if transcript else ()) if row.message.role == "user"]

    def active_user_row_by_message_uid(self, session_id: SessionId, message_uid: str) -> Optional[tuple[MessageId, Any, Optional[str]]]:
        found = [row for row in self._active_users(session_id) if message_uid and row.message.message_uid == message_uid]
        return (MessageId(found[-1].id), found[-1].message.content, found[-1].message.api_content) if found else None

    def user_message_contains(self, session_ids: Sequence[SessionId], needle: str, *, since: float = 0.0,
                              session_key: str = "") -> bool:
        scope = self._backend.scope
        ids = [str(sid) for sid in session_ids if sid]
        if session_key:
            ids += [sid for sid, record in self._sessions(scope).items()
                    if record["session_key"] == session_key and (record["ended_at"] is None or record["ended_at"] >= since)]
        return bool(needle) and any(row.message.role == "user" and (row.message.timestamp or 0.0) >= since and _holds_word(row.message.content, needle)
                                    for _sid, row in self._pairs(scope, ids))

    def get_messages_by_ids(self, session_id: SessionId, row_ids: Sequence[MessageId]) -> tuple[TranscriptRow, ...]:
        wanted, transcript = {int(i) for i in row_ids}, self._transcript(self._backend.scope, session_id)
        return tuple(row.as_transcript_row(str(session_id)) for row in (transcript.active() if transcript else ()) if row.id in wanted)

    def active_user_row_ids_flagged(self, session_id: SessionId, platform_message_id: str, flag: str) -> tuple[MessageId, ...]:
        return tuple(MessageId(row.id) for row in self._active_users(session_id)
                     if row.message.platform_message_id == platform_message_id and (row.message.display_metadata or {}).get(flag))

    def has_steered_platform_message_id(self, session_id: SessionId, platform_message_id: str) -> bool:
        transcript = self._transcript(self._backend.scope, session_id)
        ids = (f'"message_id": "{platform_message_id}"', f'"message_id": {platform_message_id},')

        def named(text: Any) -> bool:
            return isinstance(text, str) and STEER_ORIGIN_HEADER in text and any(i in text for i in ids)
        return transcript is not None and any(
            row.message.role == "user" and (named(row.message.content)
                                            or (row.message.display_kind == STEER_DISPLAY_KIND and named(row.message.api_content)))
            for row in transcript.rows)
''')
f.save()

f = F(C + 'conversation/transcript_store.py')
f.sub('''        if include_lineage:
            skip, clone_key''', '''        if repair_alternation and role == "user" and (row.message.display_metadata or {}).get(UNANSWERED_VOICE_NOTE_KEY):
            continue  # never sent to a model: restart redelivery replays it as its own turn
        if include_lineage:
            skip, clone_key''')
i = f.s.index("from session_rules.") if "from session_rules." in f.s else f.s.index("from persistence")
f.s = f.s[:i] + "from session_rules.fork_markers import UNANSWERED_VOICE_NOTE_KEY\n" + f.s[i:]
f.save()

f = F(C + 'conversation/messages_turns.py')
f.sub("tuple[int, Optional[_StoredRow]]:", "tuple[tuple[MessageId, ...], Optional[_StoredRow]]:")
f.sub("tuple[int, Optional[_StoredRow], _StoredRow]:", "tuple[tuple[MessageId, ...], Optional[_StoredRow], _StoredRow]:")
f.sub("return len(rewound), scaffold, target", "return tuple(MessageId(row.id) for row in rewound), scaffold, target")
f.sub("rewound_count=rewound, turns_undone=len(plan.durable_user) - plan.user_ordinal)",
      "rewound_count=len(rewound), turns_undone=len(plan.durable_user) - plan.user_ordinal,\n                              rewound_ids=rewound)")
f.save()

f = F(C + 'authority/mutation_commands.py')
f.sub('''    if row is None or row.visibility is not RowVisibility.ACTIVE or row.message.role != "user":
        if _summ''', '''    roles = ("user", "assistant", "tool") if payload.get("half_turn", False) else ("user",)
    if row is None or row.visibility is not RowVisibility.ACTIVE or row.message.role not in roles:
        if _summ''')
f.sub('''    rewound = [r for r in transcript.active() if r.id >= row.id]
''', '''    rewound = [r for r in transcript.active() if r.id >= row.id]
    calls = {call.get("id") for r in rewound for call in r.message.tool_calls or () if isinstance(call, dict)}
    if payload.get("half_turn", False) and any(r.id < row.id and r.message.role == "tool" and r.message.tool_call_id in calls
                                               for r in transcript.active()):
        raise AuthorityRefusal("session_busy")
''')
f.sub('''{"rewound_count": len(rewound), "target_message"''', '''{"rewound_count": len(rewound), "rewound_ids": [r.id for r in rewound], "target_message"''')
f.sub('''def _import(repo: Any,''', '''def _restore(repo: Any, session_id: str, payload: Mapping[str, Any]) -> tuple[set[str], dict[str, Any]]:
    """The restore handler: the named rewound rows return, all or none, unless a user turn or a summary follows the cut."""
    store, authority, tables = _ctx(repo)
    physical = rows.physical_target(store, authority, tables, session_id)
    guards.require_idle(store, authority, tables, list(dict.fromkeys([session_id, physical])))
    transcript = tables.get("messages", {}).get("transcripts", {}).get(physical)
    ids = sorted(set(payload["message_ids"]))
    found = [transcript.find(i) for i in ids] if transcript is not None else [None]
    moved_on = transcript is not None and any(
        r.message.role == "user" and r.id > ids[0] and (r.message.compressed_summary or policy.user_originated_turn_view(
            _replay_dict(r, include_row_ids=True, include_summary_markers=True, stamp_snapshot=False)) is not None)
        for r in transcript.active())
    if moved_on or any(r is None or r.visibility is not RowVisibility.REWOUND for r in found):
        return {session_id, physical}, {"restored_count": 0}
    for r in found:
        r.visibility = RowVisibility.ACTIVE
    transcript.recount()
    session_runtime(authority, session_id)["generation"] += 1
    return {session_id, physical}, {"restored_count": len(ids)}


def _import(repo: Any,''')
f.sub('''        return _rewind(repo, session_id, payload)
''', '''        return _rewind(repo, session_id, payload)
    if command.operation == "restore":
        return _restore(repo, session_id, payload)
''')
f.save()
print('ok')
