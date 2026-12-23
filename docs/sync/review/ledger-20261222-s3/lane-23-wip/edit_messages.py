"""Put the fork's transcript behaviour into upstream's _store/messages.py (exact-match edits, each must hit once)."""
import re
R = '/Volumes/fleet-scratch/workspaces/default/t_6ec47c3a/repo/'
P = R + 'persistence/sqlite/conversation/_store/messages.py'
s = open(P).read()


def sub(old, new, count=1):
    global s
    assert s.count(old) == count, (s.count(old), old[:120])
    s = s.replace(old, new)


# ── imports ──
sub("import json\nimport sqlite3\nimport time\n", "import json\nimport os\nimport sqlite3\nimport sys\nimport time\n")
sub("from session_rules.checkpoints import", "from session_rules.fork_markers import OVERSIZED_USER_PROMPT, STEER_ORIGIN_HEADER, UNANSWERED_VOICE_NOTE_KEY\nfrom session_rules.checkpoints import")
sub("    restates_inflight_request, sidecar_steer_text, stamp_message_uid, STEER_DISPLAY_KIND,\n)",
    "    restates_inflight_request, sidecar_steer_text, stamp_message_uid, STEER_DISPLAY_KIND, WITHHELD_PROMPT,\n)")
sub("from persistence.sqlite._holder import ReadHolder, StoreHolder\n",
    "from persistence.sqlite._holder import ReadHolder, StoreHolder\n"
    "from persistence.sqlite._last_active import (\n"
    "    _bump_effective_last_active_for_message, _recompute_effective_last_active_for_session,\n)\n")
sub("from persistence.sqlite.conversation._store.messages_sql import (\n    DISPLAY_VISIBLE_SQL,",
    "from persistence.sqlite.conversation._store.messages_sql import (\n    ACTIVE_CLONES_SQL, ACTIVE_USER_ROW_BY_UID_SQL, DISPLAY_VISIBLE_SQL,")
sub("_LIVE_IDENTITY_SQL, _MESSAGE_SCHEMA_KEYS, _MESSAGE_WRITE_COLUMNS, _RESET_COUNTERS_SQL,",
    "_LIVE_IDENTITY_SQL, _MESSAGE_SCHEMA_KEYS, _MESSAGE_WRITE_COLUMNS, _RECONCILE_KEY_COLUMNS, _RESET_COUNTERS_SQL,")
sub("from persistence.sqlite.conversation._store.tool_preview import build_tool_preview_select\n",
    "from persistence.sqlite.conversation._store.tool_preview import build_tool_preview_select\n\n\n"
    "_SERVED_MASK_FAULTS = [0]  # t_6561e4ed: served-value masking faults (row written unmasked)\n")

# ── served-secret masking ──
sub("def _message_row_params(holder: StoreHolder,", '''def _mask_served_secrets(holder: StoreHolder, session_id: str, msg: dict[str, Any]) -> None:
    """t_6561e4ed: an assistant row never STORES a value scripts/op-cached-read served to its session
    (``agent/secret_served.py``, switch ``security.redact_served_in_replies_and_logs``). Masks content,
    api_content and the string fields of the Responses-API ``codex_message_items`` copy in place, so the
    dict and the row stay identical for the identity/digest checks. What a platform already showed
    is not changed. Never fails a write: any fault leaves the row unmasked and is counted (logged once).
    Read from ``sys.modules``: the store imports nothing from the agent, and a process that never loaded
    the module served nothing."""
    served = sys.modules.get("agent.secret_served")
    if served is None:
        return
    try:
        values = served.stored_reply_values(session_id, os.path.dirname(os.path.abspath(str(holder.db_path))))
        if not values:
            return
        updates = {}
        for key in ("content", "api_content"):
            value = msg.get(key)
            masked = served.mask_text(value, values)
            if masked is not value:
                updates[key] = masked
        items = msg.get("codex_message_items")
        masked = served.mask_stored_items(items, values)
        if masked is not items:
            updates["codex_message_items"] = masked
    except Exception:  # health: allow BLE001 -- masking never fails a transcript write
        _SERVED_MASK_FAULTS[0] += 1
        if _SERVED_MASK_FAULTS[0] == 1:
            logger.warning("secret-served: masking an assistant row failed; written unmasked "
                           "(further faults counted silently)")
        return
    msg.update(updates)


def _message_row_params(holder: StoreHolder,''')
sub('''    ``message_id`` (yuanbao's message-dict convention)."""
    _str_or_none''', '''    ``message_id`` (yuanbao's message-dict convention). Every INSERT and the repair compare bind here,
    so it is the one place assistant text is masked (``_mask_served_secrets``)."""
    if role == "assistant":
        _mask_served_secrets(holder, session_id, msg)
    _str_or_none''')

# ── append ──
sub('''        _bump_session_counters(conn, session_id, 1, _tool_calls_count(tool_calls), unit=True)
        return msg_id
''', '''        _bump_session_counters(conn, session_id, 1, _tool_calls_count(tool_calls), unit=True)
        _bump_effective_last_active_for_message(conn, session_id, message_timestamp)
        return msg_id
''')
sub('''    _batch_index: Optional[MutableMapping[str, Any]] = None, _seed_tail: Optional[bool] = None) -> int:
    """Append *messages* in ONE write txn; ``chunk_rows`` bounds txn size for large copies."""
    if not messages: return 0
''', '''    _batch_index: Optional[MutableMapping[str, Any]] = None, _seed_tail: Optional[bool] = None,
    row_ids_out: Optional[list[Optional[int]]] = None, recompute_last_active: bool = False) -> int:
    """Append *messages* in ONE write txn; ``chunk_rows`` bounds txn size for large copies.
    ``recompute_last_active``: also run the session's effective_last_active recompute in this txn (the
    turn flush), so a contended store is waited on once, not twice; its failure never loses the rows.
    ``row_ids_out`` receives one entry per element of *messages*, in order, once the write committed: the
    row id of an inserted message or of the row a message was repaired into, else ``None``."""
    if not messages: return 0
''')
sub('''                _batch_index=shared_index, _seed_tail=(start == 0 and needs_seed))
''', '''                _batch_index=shared_index, _seed_tail=(start == 0 and needs_seed),
                row_ids_out=row_ids_out, recompute_last_active=recompute_last_active)
''')
sub('''    return _execute_transcript_write(holder, lambda conn: _append_messages_in_transaction(holder,
        conn, session_id, messages, compression_lock_holder=compression_lock_holder,
        turn_lease_holder=turn_lease_holder, turn_lease_ttl_seconds=turn_lease_ttl_seconds,
        batch_index=_batch_index, seed_tail=_seed_tail),
        messages, patience_s=holder._TRANSCRIPT_WRITE_PATIENCE_S)
''', '''    inserted = _execute_transcript_write(holder, lambda conn: _append_messages_in_transaction(holder,
        conn, session_id, messages, compression_lock_holder=compression_lock_holder,
        turn_lease_holder=turn_lease_holder, turn_lease_ttl_seconds=turn_lease_ttl_seconds,
        batch_index=_batch_index, seed_tail=_seed_tail, recompute_last_active=recompute_last_active),
        messages, patience_s=holder._TRANSCRIPT_WRITE_PATIENCE_S)
    if row_ids_out is not None:  # after the commit: a retried or rolled-back attempt leaves no phantom ids
        row_ids_out.extend(rid if isinstance(rid := msg.get("_row_id"), int) else None for msg in messages)
    return inserted
''')
sub('''        batch_index: Optional[MutableMapping[str, Any]] = None, seed_tail: Optional[bool] = None):
    _check_transcript_write_guards(holder, conn, session_id, compression_lock_holder,
        turn_lease_holder=turn_lease_holder, turn_lease_ttl_seconds=turn_lease_ttl_seconds)
''', '''        batch_index: Optional[MutableMapping[str, Any]] = None, seed_tail: Optional[bool] = None,
        recompute_last_active: bool = False):
    _check_transcript_write_guards(holder, conn, session_id, compression_lock_holder,
        turn_lease_holder=turn_lease_holder, turn_lease_ttl_seconds=turn_lease_ttl_seconds)
    for msg in messages:  # before the repair pass: its blank-row fill writes content without a bind
        if msg.get("role") == "assistant":
            _mask_served_secrets(holder, session_id, msg)
''')
sub('''    _bump_session_counters(conn, session_id, inserted, tool_calls_total, unit=False)
    return inserted


''', '''    _bump_session_counters(conn, session_id, inserted, tool_calls_total, unit=False)
    if recompute_last_active:
        _recompute_last_active_best_effort(conn, session_id)
    return inserted


def _recompute_last_active_best_effort(conn, session_id: str) -> None:
    """Denorm recompute inside the caller's txn; a failure rolls back only itself (savepoint)."""
    conn.execute("SAVEPOINT recompute_last_active")
    try:
        _recompute_effective_last_active_for_session(conn, session_id)
    except Exception as e:  # health: allow BLE001 -- the rows matter more than the list order
        conn.execute("ROLLBACK TO recompute_last_active")
        logger.warning("Session DB effective_last_active recompute failed: %s", e)
    conn.execute("RELEASE recompute_last_active")


''')
sub('''        _stamp_tool_call_uids(msg, tool_calls, batch_tool_index)
        stored = durable_copy(''', '''        _stamp_tool_call_uids(msg, tool_calls, batch_tool_index)
        if originals and role == "assistant":  # the bind below masks the copy it stores; mask the live dict too
            _mask_served_secrets(holder, session_id, msg)
        stored = durable_copy(''')
sub('''        inserted += 1
        tool_calls_total += _tool_calls_count(tool_calls)
''', '''        inserted += 1
        _bump_effective_last_active_for_message(conn, session_id, message_timestamp)
        tool_calls_total += _tool_calls_count(tool_calls)
''')

# ── clear / replace / clone ──
sub('''        conn.execute(_RESET_COUNTERS_SQL, (session_id,))
    holder._execute_write(_do)
''', '''        conn.execute(_RESET_COUNTERS_SQL, (session_id,))
        _recompute_effective_last_active_for_session(conn, session_id)
    holder._execute_write(_do)
''')
sub('''                 (kept + inserted, kept_tool_calls + inserted_tool_calls, session_id))
''', '''                 (kept + inserted, kept_tool_calls + inserted_tool_calls, session_id))
    _recompute_effective_last_active_for_session(conn, session_id)
''')
sub('''        [session_id, *tail_ids] if retarget else tail_ids)
''', '''        [session_id, *tail_ids] if retarget else tail_ids)
    if session_id is not None:
        # Every INSERT path keeps ``effective_last_active`` correct for the receiving session (a
        # same-session clone is covered by its caller's final recompute).
        _recompute_effective_last_active_for_session(conn, session_id)
''')

# ── compaction ──
PRE = "Optional[dict[int, tuple[bytes, bytes]]]"
sub('''merged_away: set[int], originals: dict, legacy: tuple, replacements: dict[int, int],
) -> int:''', f'''merged_away: set[int], originals: dict, legacy: tuple, replacements: dict[int, int],
    display_prescan: {PRE} = None,
) -> int:''')
sub("    _reconcile_display_orders(holder, conn, session_id)\n    link_legacy_display_copies(conn, session_id, legacy)\n",
    "    _reconcile_display_orders(holder, conn, session_id, display_prescan)\n    link_legacy_display_copies(conn, session_id, legacy)\n", 2)
sub('''    return _execute_transcript_write(holder, lambda conn: _archive_and_compact_on_conn(holder,
''', '''    # Read/hash work happens here, before BEGIN IMMEDIATE; the transaction re-checks each row (t_d63a8ca8).
    display_prescan = _prescan_display_identities(holder, session_id)
    return _execute_transcript_write(holder, lambda conn: _archive_and_compact_on_conn(holder,
''')
sub('''        unresolved_held=unresolved_held, held_for_cas=held_for_cas), compacted_messages)
''', '''        unresolved_held=unresolved_held, held_for_cas=held_for_cas,
        display_prescan=display_prescan), compacted_messages)
''')
sub('''        held_for_cas: Optional[list[dict[str, Any]]] = None) -> int:
    """:meth:`archive_and_compact` on''', f'''        held_for_cas: Optional[list[dict[str, Any]]] = None,
        display_prescan: {PRE} = None) -> int:
    """:meth:`archive_and_compact` on''')
sub('''    from persistence.sqlite.conversation._store.prune_rewrite import held_row_mismatches
    from persistence.sqlite.conversation._store.sessions import _merge_model_config_json
''', '''    from persistence.sqlite.conversation._store.fork_undo import _active_duplicate_tool_result_ids
    from persistence.sqlite.conversation._store.prune_rewrite import held_row_mismatches
    from persistence.sqlite.conversation._store.sessions import _merge_model_config_json
''')
sub('''    replacements = refuse_stale_replacements(holder, conn, session_id,
''', '''    # One-result-per-tool-call invariant (t_aace5343): remember which keys were already
    # duplicated in the live set so only a duplicate this compaction INTRODUCES fails the commit.
    preexisting_dup_tool_results = _active_duplicate_tool_result_ids(conn, session_id)
    replacements = refuse_stale_replacements(holder, conn, session_id,
''')
sub('''        return _archive_named_rows(holder,
            conn,''', '''        inserted = _archive_named_rows(holder,
            conn,''')
sub('''            merged_away=proved[1], originals=originals, legacy=legacy, replacements=replacements)
''', '''            merged_away=proved[1], originals=originals, legacy=legacy, replacements=replacements,
            display_prescan=display_prescan)
        _raise_if_compaction_introduced_duplicate_results(conn, session_id, preexisting_dup_tool_results)
        _recompute_effective_last_active_for_session(conn, session_id)
        return inserted
''')
sub('''    conn.execute(f"{_SET_COUNTERS_SQL}{', model_config = ?' if patch else ''} WHERE id = ?",
        (inserted, tool_calls_total, *((patched_model_config,) if patch else ()), session_id))
    return inserted


''', '''    _raise_if_compaction_introduced_duplicate_results(conn, session_id, preexisting_dup_tool_results)
    conn.execute(f"{_SET_COUNTERS_SQL}{', model_config = ?' if patch else ''} WHERE id = ?",
        (inserted, tool_calls_total, *((patched_model_config,) if patch else ()), session_id))
    _recompute_effective_last_active_for_session(conn, session_id)
    return inserted


def _raise_if_compaction_introduced_duplicate_results(conn, session_id: str, preexisting: dict[str, int]) -> None:
    """Roll back a compaction that would publish a tool_call_id with MORE active result rows than
    the live set already had (a pre-existing duplicate carried unchanged is tolerated)."""
    from persistence.core.errors import TranscriptInvariantError
    from persistence.sqlite.conversation._store.fork_undo import _active_duplicate_tool_result_ids
    introduced = {
        tc_id for tc_id, n in _active_duplicate_tool_result_ids(conn, session_id).items()
        if n > preexisting.get(tc_id, 1)
    }
    if introduced:
        raise TranscriptInvariantError(
            f"archive_and_compact({session_id!r}) would publish {len(introduced)} tool_call_id(s) "
            f"with more than one active result row (e.g. {sorted(introduced)[:3]}); rolled back")


''')

# ── single-row edits ──
sub('''def set_user_message_content(holder: StoreHolder, session_id: str, row_id: int, content: Any,
                             display_metadata: Optional[dict[str, Any]] = None) -> int:''',
'''def _update_row_with_metadata(holder: StoreHolder, sql: str, params: tuple, row_id: int,
                              display_metadata_patch: Optional[dict[str, Any]]) -> int:
    """One UPDATE plus, when it matched and ``display_metadata_patch`` is given, the patch merged into
    that row's ``display_metadata``: one transaction, so the two can never land apart."""
    return holder._execute_write(
        lambda conn: _update_row_with_metadata_on_conn(conn, sql, params, row_id, display_metadata_patch))


def _update_row_with_metadata_on_conn(conn, sql: str, params: tuple, row_id: int,
                                      display_metadata_patch: Optional[dict[str, Any]]) -> int:
    """:func:`_update_row_with_metadata` on the caller's transaction (the worker receipts share it)."""
    rowcount = conn.execute(sql, params).rowcount
    if rowcount is None or rowcount < 0:
        rowcount = conn.execute("SELECT changes()").fetchone()[0]
    if rowcount > 0 and display_metadata_patch:
        conn.execute(f"UPDATE messages SET display_metadata = {_MERGE_DISPLAY_META} WHERE id = ?",
                     (_encode_display_metadata(display_metadata_patch), row_id))
    return rowcount


def active_user_row_by_message_uid(holder: StoreHolder, session_id: str, message_uid: str) -> Optional[tuple[int, Any, Any]]:
    """``(row id, content, api_content)`` of the active user row carrying *message_uid*, else ``None``.
    For a live dict replayed without ``_row_id`` (gateway history): the uid is restored on every load."""
    if not session_id or not isinstance(message_uid, str) or not message_uid:
        return None
    row = holder._read_one(ACTIVE_USER_ROW_BY_UID_SQL, (session_id, message_uid))
    return None if row is None else (int(row[0]), _decode_content(row[1]), row[2])


def set_user_message_content(holder: StoreHolder, session_id: str, row_id: int, content: Any,
                             display_metadata: Optional[dict[str, Any]] = None, *,
                             display_metadata_patch: Optional[dict[str, Any]] = None,
                             clear_api_content: bool = False) -> int:''')
sub('''is merge-patched in (``None`` deletes; reactions survive)."""''',
    '''is merge-patched in (``None`` deletes; reactions survive)
    and clears ``api_content``. ``display_metadata_patch`` merges in the same transaction without touching
    the sidecar, and ``clear_api_content`` drops the sidecar without metadata."""''')
sub('''    if display_metadata is None:
        return holder._write_rowcount(
            "UPDATE messages SET content = ? WHERE id = ? AND session_id = ? AND role = 'user' AND active = 1",
            (_encode_content(content), row_id, session_id))
    return holder._write_rowcount(
''', '''    if display_metadata is None:
        clear_sidecar = ", api_content = NULL" if clear_api_content else ""
        return _update_row_with_metadata(holder,
            f"UPDATE messages SET content = ?{clear_sidecar} WHERE id = ? AND session_id = ? AND role = 'user' AND active = 1",
            (_encode_content(content), row_id, session_id), row_id, display_metadata_patch)
    return _update_row_with_metadata(holder,
''')
sub('''        (_encode_content(content), _encode_display_metadata(display_metadata), row_id, session_id))
''', '''        (_encode_content(content), _encode_display_metadata(display_metadata), row_id, session_id),
        row_id, display_metadata_patch)
''')
sub('''    clones = holder._read_all(
        "SELECT c.id FROM messages c JOIN messages o ON o.id = ? "
        "WHERE c.session_id = ? AND c.active = 1 AND c.id > o.id AND c.role = o.role "
        "AND c.content IS o.content AND c.timestamp = o.timestamp",
        (row_id, session_id))
''', '''    clones = holder._read_all(ACTIVE_CLONES_SQL, (row_id, session_id))
''')

# ── display reconcile: hash outside the write lock ──
sub('''def _fold_summary_carrier(row, key: Any, first_by_uid: dict) -> Any:''',
    '''def _fold_summary_carrier(row, key: Any, first_by_uid: dict, restated_uids: Optional[tuple[str, ...]] = None) -> Any:''')
sub('''    re-stated in-flight request is likewise a copy of the request it repeats (#131104)."""''',
    '''    re-stated in-flight request is likewise a copy of the request it repeats (#131104). *restated_uids*:
    :func:`_restated_uids` of *row* when the caller already has it (*row* may then lack its body)."""''')
sub('''    restated = (first_by_uid[u] for u in _restated_uids(row) if u in first_by_uid)
''', '''    restated_uids = _restated_uids(row) if restated_uids is None else restated_uids
    restated = (first_by_uid[u] for u in restated_uids if u in first_by_uid)
''')
a = s.index("def _reconcile_display_orders(")
b = s.index("def _ensure_display_order(")
s = s[:a] + f'''def _prescan_display_identities(holder: StoreHolder, session_id: str) -> dict[int, tuple[bytes, bytes]]:
    """``{{row id: (stored display_identity, recomputed identity)}}`` for the session's visible rows, read
    OUTSIDE the write lock. Recomputing every identity (decode + handoff split + sha256 over the whole
    history) was most of an ``archive_and_compact`` hold: 30 of 37 s on a 112k-row session (t_d63a8ca8).
    The stored value is the watermark :func:`_reconcile_display_orders` checks in the transaction: the
    ``messages_display_identity_update`` trigger NULLs it whenever an identity column changes, so a row
    whose stored value still equals the prescanned one has the bytes this hash was computed from.
    Left out, so the transaction reads them whole: rows without a stored value, steer rows (keyed on
    ``api_content``, which the trigger does not watch) and rows that restate another message.
    Best-effort: a failed read returns what it has and the transaction recomputes the rest."""
    found: dict[int, tuple[bytes, bytes]] = {{}}
    last_id = 0
    try:
        while True:
            rows = holder._read_all(
                f"SELECT {{_RECONCILE_KEY_COLUMNS}}, display_identity, message_uid, absorbed_message_uids, "
                "_compressed_summary FROM messages INDEXED BY idx_messages_session_id "
                "WHERE session_id = ? AND id > ? AND (active = 1 OR compacted = 1) ORDER BY id LIMIT 1000",
                (session_id, last_id))
            if not rows:
                return found
            for row in rows:
                if (stored := row["display_identity"]) is not None and row["display_kind"] != STEER_DISPLAY_KIND \\
                        and not row["_compressed_summary"] and not _restated_uids(row):
                    found[row["id"]] = (stored, _display_identity(_display_dedupe_key(holder, row)))
            last_id = rows[-1]["id"]
    except sqlite3.Error as exc:
        logger.debug("display-identity prescan for %s stopped early: %s", session_id, exc)
        return found


def _reconcile_display_orders(holder: StoreHolder, conn, session_id: str,
                              prescan: {PRE} = None) -> None:
    """Re-fold split display generations by the recomputed display key.

    A removed steer row gets its identity again too (its slot is never read): one stored before the
    steer sidecar was keyed holds the prompt's identity, which the removed-row reads compare by.

    *prescan* (:func:`_prescan_display_identities`) supplies identities hashed before the transaction; one
    is used only when the stored value read with it already equaled the hash AND the row still stores that
    value, so drifted rows and every row a concurrent writer inserted or edited are recomputed here."""
    prescan = prescan or {{}}
    listing: list[Any] = []
    last_id = 0
    while True:
        batch = conn.execute(
            "SELECT id, display_order, display_identity, message_uid, _compressed_summary, active, compacted, "
            f"instr(COALESCE(display_metadata, ''), '{{INFLIGHT_TASK_RESTATEMENT}}') AS _restates "
            "FROM messages INDEXED BY idx_messages_session_id "
            f"WHERE session_id = ? AND id > ? AND (active = 1 OR compacted = 1 OR display_kind = '{{STEER_DISPLAY_KIND}}') "
            "ORDER BY id LIMIT 1000",
            (session_id, last_id)).fetchall()
        if not batch:
            break
        listing.extend(batch)
        last_id = batch[-1]["id"]
    keyed: dict[int, tuple[bytes, tuple[str, ...]]] = {{}}  # row id -> (identity, the uids it restates)
    misses = []
    for row in listing:
        stored, cached = row["display_identity"], prescan.get(row["id"])
        # A drifted stored value (cached[0] != cached[1]) is no watermark: a concurrent edit plus
        # reconcile can restore exactly that value over different bytes (ABA), so recompute it here.
        if cached is not None and cached[0] == stored == cached[1] and not row["_restates"]:
            keyed[row["id"]] = (cached[1], ())
        else:
            misses.append(row["id"])
    for chunk in _id_chunks(misses):
        for row in conn.execute(
                f"SELECT {{_RECONCILE_KEY_COLUMNS}}, api_content, message_uid, absorbed_message_uids, _compressed_summary "
                f"FROM messages WHERE id IN ({{_placeholders(chunk)}})", tuple(chunk)):
            keyed[row["id"]] = (_display_identity(_display_dedupe_key(holder, row)), _restated_uids(row))

    first_id: dict[bytes, int] = {{}}
    uid_identity: dict[str, bytes] = {{}}  # message_uid -> its first copy's identity (the carrier rule)
    uid_slots: dict[tuple[str, bytes], int] = {{}}
    multiple = {{r[0] for r in conn.execute(
        "SELECT message_uid FROM messages WHERE session_id = ? AND active = 1 AND message_uid IS NOT NULL "
        "GROUP BY message_uid HAVING COUNT(*) > 1", (session_id,))}}
    owners: dict[int, str] = {{}}
    # display_* updates fire no trigger and change no row a later step reads, so one pass at the end
    # writes what per-batch passes wrote.
    updates = []
    for row in listing:
        row_id = row["id"]
        identity, restated = keyed[row_id]
        if not row["active"] and not row["compacted"]:
            if identity != row["display_identity"]:
                updates.append((row["display_order"], identity, row_id))
            continue
        identity = _fold_summary_carrier(row, identity, uid_identity, restated)
        if not row["active"] and (row["display_order"] or 0) > row_id:
            continue  # explicitly linked legacy display copy
        kept = row["display_order"] if row["display_identity"] == identity else None
        order = first_id.setdefault(identity, row_id if kept is None else kept)
        # A payload hash can point at a different turn on the same clock tick. Preserve
        # legacy carriers but never assign an identified message another uid's slot.
        if uid := row["message_uid"]:
            if order in owners and owners[order] != uid and not restated:
                order = row_id
            order = uid_slots.setdefault((uid, identity), order)
            owners.setdefault(order, uid)
        if not uid or (row["active"] and uid in multiple):
            order = row_id
        if order != row["display_order"] or identity != row["display_identity"]:
            updates.append((order, identity, row_id))
    if updates:
        conn.executemany(
            "UPDATE messages SET display_order = ?, display_identity = ? WHERE id = ?", updates)


''' + s[b:]

# ── row decode ──
sub('''def _row_to_message_dict(holder: StoreHolder, row, *, warn_context: str, summary_flag: bool) -> dict[str, Any]:
    """``dict(row)`` with content/tool_calls/display_metadata decoded; *summary_flag* keeps
    ``_compressed_summary`` only as ``True``."""
''', '''def _row_to_message_dict(holder: StoreHolder, row, *, warn_context: str, summary_flag: bool,
                         preserve_unparseable_tool_calls: bool = False) -> dict[str, Any]:
    """``dict(row)`` with content/tool_calls/display_metadata decoded; *summary_flag* keeps
    ``_compressed_summary`` only as ``True``. ``preserve_unparseable_tool_calls``: corrupt tool_calls
    JSON becomes the ``{"unparseable": True}`` sentinel instead of ``[]`` — the auto-resume mutation
    gate must distinguish "no tool calls" from ambiguous state so its classifier fails closed."""
''')
sub('''            msg["tool_calls"], [], f"Failed to deserialize tool_calls in {warn_context}, falling back to []")
''', '''            msg["tool_calls"], {"unparseable": True} if preserve_unparseable_tool_calls else [],
            f"Failed to deserialize tool_calls in {warn_context}, falling back to []")
''')
sub('''    return [
        _row_to_message_dict(holder, row, warn_context="verified delete", summary_flag=True)
''', '''    return [
        _restore_withheld_display_prompt(_row_to_message_dict(holder, row, warn_context="verified delete", summary_flag=True))
''')
sub('''def get_messages(holder: StoreHolder,''', '''def _restore_withheld_display_prompt(message: dict[str, Any]) -> dict[str, Any]:
    """Restore an oversized prompt's original only on explicit display-history reads, never on model replay."""
    content = message.get("content")
    if message.get("role") == "user" and isinstance(content, str) and content.endswith(OVERSIZED_USER_PROMPT):
        original = (message.get("display_metadata") or {}).get(WITHHELD_PROMPT)
        if isinstance(original, str):
            message["content"] = content[:-len(OVERSIZED_USER_PROMPT)] + original
    return message


def user_message_contains(holder: StoreHolder, session_ids: list[str], needle: str, *, since: float = 0.0,
                          session_key: str = "") -> bool:
    """True when any user row (any active state) at or after ``since`` contains ``needle``, in
    ``session_ids`` or in any session of ``session_key`` still open or ended since (a wake retargeted
    from an idle-ended parent runs in the key's current session): the consumption receipt for an
    admitted gateway wake (t_97a879af). ``needle`` must be followed by a newline, a CR, a space or
    the end of the content, so ``Event: X:g1`` never matches ``Event: X:g10`` (t_506536db) while a batch
    wake's ``Event: X   Total duration: Ns`` line still matches."""
    ids = [sid for sid in session_ids if sid]
    if session_key:
        ids += [row[0] for row in holder._read_all(
            "SELECT id FROM sessions WHERE session_key = ? AND (ended_at IS NULL OR ended_at >= ?)",
            (session_key, since))]
    if not ids or not needle:
        return False
    row = holder._read_one(
        f"SELECT 1 FROM messages WHERE session_id IN ({_placeholders(ids)}) AND role = 'user'"
        " AND timestamp >= ? AND (instr(content || char(10), ?) > 0 OR instr(content, ?) > 0"
        " OR instr(content, ?) > 0) LIMIT 1",
        (*ids, since, needle + "\\n", needle + " ", needle + "\\r"))
    return row is not None


def get_messages(holder: StoreHolder,''')
sub('''                 extra_whole_tool_names: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    """Load messages in insertion order''', '''                 extra_whole_tool_names: frozenset[str] = frozenset(),
                 preserve_unparseable_tool_calls: bool = False) -> list[dict[str, Any]]:
    """Load messages in insertion order''')
sub('''    ``latest`` pages back from the newest but returns chronological order; ``after_id``: keyset paging.
''', '''    ``preserve_unparseable_tool_calls``: see :func:`_row_to_message_dict` (gateway auto-resume gate).
    ``latest`` pages back from the newest but returns chronological order; ``after_id``: keyset paging.
''')
sub('''        extra_whole_tool_names=extra_whole_tool_names, with_pagination=False,
    )
    return rows
''', '''        extra_whole_tool_names=extra_whole_tool_names, with_pagination=False,
        preserve_unparseable_tool_calls=preserve_unparseable_tool_calls,
    )
    return rows


def get_messages_by_ids(holder: StoreHolder, session_id: str, row_ids: list[int]) -> list[dict[str, Any]]:
    """The ACTIVE rows of *session_id* among *row_ids*, in id order (the same rows ``get_messages`` returns
    for those ids): one bounded read per id chunk."""
    rows = [row for chunk in _id_chunks(sorted({int(i) for i in row_ids})) for row in holder._read_all(
        f"SELECT * FROM messages WHERE session_id = ? AND active = 1 AND id IN ({_placeholders(chunk)}) "
        "ORDER BY id ASC", (session_id, *chunk))]
    return [_row_to_message_dict(holder, row, warn_context="get_messages_by_ids", summary_flag=True) for row in rows]
''')

# ── replay projection ──
sub('''                                 include_row_ids: bool = False,
                                 include_compacted: bool = False) -> list[dict[str, Any]]:''',
    '''                                 include_row_ids: bool = False,
                                 include_compacted: bool = False,
                                 include_timestamp: bool = True) -> list[dict[str, Any]]:''')
sub('''    cannot merge with an original user turn; the stored transcript is never mutated."""
    display = include_compacted''', '''    cannot merge with an original user turn; the stored transcript is never mutated.
    ``include_timestamp=False`` leaves the stored arrival time out of the dicts."""
    display = include_compacted''')
sub('''    return _rows_to_conversation(holder, rows, session_id=session_id, include_ancestors=include_ancestors and (not display or len(segments) > 1),
        repair_alternation=repair_alternation, include_row_ids=include_row_ids,
        include_summary_markers=repair_alternation)
''', '''    messages = _rows_to_conversation(holder, rows, session_id=session_id, include_ancestors=include_ancestors and (not display or len(segments) > 1),
        repair_alternation=repair_alternation, include_row_ids=include_row_ids,
        include_summary_markers=repair_alternation)
    if include_compacted:
        for message in messages:
            _restore_withheld_display_prompt(message)
    if not include_timestamp:  # last: the replay dedupe above keys on it
        for message in messages:
            message.pop("timestamp", None)
    return messages
''')
sub('''        if replay_index is not None and replay_index.skip(messages, msg):
''', '''        if repair_alternation and role == "user" and (msg.get("display_metadata") or {}).get(UNANSWERED_VOICE_NOTE_KEY):
            # Never sent to a model; its replay carries it. Out before repair, which would merge it
            # into the next user row (the replay's own, or an unrelated message) under its flag.
            continue
        if replay_index is not None and replay_index.skip(messages, msg):
''')

# ── rewind ──
sub('''def rewind_to_message(holder: StoreHolder, session_id: str, target_message_id: int, *, preserve_compaction_handoff: bool = False,
''', '''def rewind_to_message(holder: StoreHolder, session_id: str, target_message_id: int, require_user_role: bool = True, *,
                      preserve_compaction_handoff: bool = False,
''')
sub('''    pre-fills it as the next prompt). Returns ``{"rewound_count", "target_message", "new_head_id"}``, plus
''', '''    pre-fills it as the next prompt). Returns ``{"rewound_count", "target_message", "new_head_id",
    "rewound_ids"}`` (``rewound_ids``: the rows newly flipped active=1 -> 0, what stacked undo/redo restores
    by id), plus
''')
sub('''    inserts its hidden handoff scaffold as the new head). ``ValueError``: target missing or not ``user``.
''', '''    inserts its hidden handoff scaffold as the new head). ``ValueError``: target missing or, while
    ``require_user_role`` holds, not ``user`` (half-turn undo rewinds to an assistant row).
    ``RewindWouldOrphanError`` before any mutation when the id-range rewind would deactivate an assistant
    owner while leaving one of its tool result rows active.
''')
sub('''    from persistence.sqlite.conversation._store.mutation_transcript import rewind_in_transaction
    def _do(conn):
        target_row, ids, head_id, replacement_id = rewind_in_transaction(
            holder, conn, session_id, target_message_id,
            preserve_compaction_handoff=preserve_compaction_handoff,
''', '''    from persistence.sqlite.conversation._store.fork_undo import _raise_if_rewind_would_orphan_tool
    from persistence.sqlite.conversation._store.mutation_transcript import rewind_in_transaction
    def _do(conn):
        _raise_if_rewind_would_orphan_tool(holder, session_id, target_message_id, conn=conn)
        target_row, ids, head_id, replacement_id = rewind_in_transaction(
            holder, conn, session_id, target_message_id,
            preserve_compaction_handoff=preserve_compaction_handoff, require_user_role=require_user_role,
''')
sub('''    return {"rewound_count": len(rewound), "target_message": target_row, "new_head_id": new_head_id,
''', '''    return {"rewound_count": len(rewound), "target_message": target_row, "new_head_id": new_head_id,
            "rewound_ids": rewound,
''')

# ── platform message id probes ──
a = s.index("def has_platform_message_id(")
b = s.index("def _is_explicit_fork_child_row(")
s = s[:a] + '''def has_platform_message_id(holder: StoreHolder, session_id: str, platform_message_id: str,
                            unless_flag: Optional[str] = None) -> bool:
    """True when *platform_message_id* exists (partial-index probe; the gateway's transient-failure dedupe).

    Uses the idx_messages_platform_msg_id partial index for efficient lookup. Used by the gateway's
    transient-failure dedupe guard (#47237) to skip re-persisting a user message that was already saved
    on a prior retry of the same inbound platform message. ``unless_flag``: rows whose
    ``display_metadata`` sets that flag do not count (restart redelivery: an unanswered voice note).
    """
    if not unless_flag:
        return holder._read_one(
            "SELECT 1 FROM messages WHERE session_id = ? AND platform_message_id = ? LIMIT 1",
            (session_id, platform_message_id)) is not None
    return holder._read_one(
        "SELECT 1 FROM messages WHERE session_id = ? AND platform_message_id = ? "
        "AND NOT COALESCE(CASE WHEN json_valid(display_metadata) "
        "THEN json_extract(display_metadata, '$.' || ?) END, 0) LIMIT 1",
        (session_id, platform_message_id, unless_flag)) is not None


def active_user_row_ids_flagged(holder: StoreHolder, session_id: str, platform_message_id: str, flag: str) -> list[int]:
    """Ids of the active user rows carrying *platform_message_id* whose ``display_metadata`` sets
    *flag* (the gateway's post-/stop voice note, upgraded in place once STT finishes)."""
    return [int(r[0]) for r in holder._read_all(
        "SELECT id FROM messages WHERE session_id = ? AND platform_message_id = ? AND role = 'user' "
        "AND active = 1 AND CASE WHEN json_valid(display_metadata) "
        "THEN json_extract(display_metadata, '$.' || ?) END ORDER BY id",
        (session_id, platform_message_id, flag))]


def has_steered_platform_message_id(holder: StoreHolder, session_id: str, platform_message_id: str) -> bool:
    """True when a user row carries *platform_message_id* inside the gateway steer origin envelope.

    A message delivered by ``/steer`` (a mid-turn ``display_kind='steer'`` row, or a leftover steer
    that ran as the next turn) is persisted without ``platform_message_id``: its only record of the
    inbound id is the ``"message_id": "<id>"`` field of ``_steer_text_with_origin``'s JSON header.
    Restart redelivery (Discord backfill, Telegram redelivery) must count that as present, or it
    replays an already-answered message as a new turn (2026-10-18 #hypercube double answer).
    A steer row whose content holds the turn's prompt (#132165) keeps the envelope in ``api_content``.
    ``instr`` is an exact substring match (no LIKE wildcards); the header is ``json.dumps`` output,
    so the id is a quoted string or a bare int.
    """
    mid = str(platform_message_id)
    quoted, bare = f'"message_id": "{mid}"', f'"message_id": {mid},'
    return holder._read_one(
        "SELECT 1 FROM messages WHERE session_id = ?1 AND role = 'user' AND ("
        "(instr(content, ?2) > 0 AND (instr(content, ?3) > 0 OR instr(content, ?4) > 0)) OR "
        "(display_kind = ?5 AND instr(api_content, ?2) > 0 "
        "AND (instr(api_content, ?3) > 0 OR instr(api_content, ?4) > 0))) LIMIT 1",
        (session_id, STEER_ORIGIN_HEADER, quoted, bare, STEER_DISPLAY_KIND)) is not None


''' + s[b:]
open(P, 'w').write(s)

# ── messages_sql ──
P2 = R + 'persistence/sqlite/conversation/_store/messages_sql.py'
s = open(P2).read()
sub('''_LIVE_IDENTITY_SQL = (''', '''# The columns ``_display_dedupe_key`` and ``_restated_uids`` read of a row that is not a steer: the columns the
# ``messages_display_identity_update`` trigger watches, plus the metadata.
_RECONCILE_KEY_COLUMNS = ("id, role, content, timestamp, tool_call_id, tool_calls, tool_name, display_kind, "
                          "display_metadata")


_LIVE_IDENTITY_SQL = (''')
sub('''_SET_DISPLAY_META_SQL = ''', '''# Shared by the store functions and the worker receipts (workers/_lifecycle.py), so the two cannot drift.
ACTIVE_CLONES_SQL = (
    "SELECT c.id FROM messages c JOIN messages o ON o.id = ? "
    "WHERE c.session_id = ? AND c.active = 1 AND c.id > o.id AND c.role = o.role "
    "AND c.content IS o.content AND c.timestamp = o.timestamp")


ACTIVE_USER_ROW_BY_UID_SQL = (
    "SELECT id, content, api_content FROM messages WHERE session_id = ? AND message_uid = ? "
    "AND role = 'user' AND active = 1 ORDER BY id DESC LIMIT 1")


_SET_DISPLAY_META_SQL = ''')
open(P2, 'w').write(s)
print('ok')
