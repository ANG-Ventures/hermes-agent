BEGIN TRANSACTION;
CREATE TABLE compression_locks (
    session_id TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    acquired_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    role TEXT NOT NULL,
    content TEXT,
    tool_call_id TEXT,
    tool_calls TEXT,
    tool_name TEXT,
    effect_disposition TEXT,
    timestamp REAL NOT NULL,
    token_count INTEGER,
    finish_reason TEXT,
    reasoning TEXT,
    reasoning_content TEXT,
    reasoning_details TEXT,
    codex_reasoning_items TEXT,
    codex_message_items TEXT,
    platform_message_id TEXT,
    observed INTEGER DEFAULT 0,
    _compressed_summary INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    compacted INTEGER NOT NULL DEFAULT 0,
    api_content TEXT,
    display_kind TEXT,
    display_metadata TEXT,
    display_identity BLOB,
    display_order INTEGER,
    message_uid TEXT,
    absorbed_message_uids TEXT,
    tool_call_uids TEXT,
    tool_call_uid TEXT,
    origin TEXT
);
INSERT INTO "messages" VALUES(1,'s','user','hello',NULL,NULL,NULL,NULL,1798380256.6932757,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,0,0,1,0,NULL,NULL,NULL,X'74125093DF030EBB0A1DD4517AF4E9EB91F4A78E05DB0DE6E052C4AB0513B95A',1,'0c3896414f7a4f98b4ab32ca83040e2b',NULL,NULL,NULL,NULL);
INSERT INTO "messages" VALUES(2,'s','assistant','hi',NULL,NULL,NULL,NULL,1798380256.6963525,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,0,0,1,0,NULL,NULL,NULL,X'3E4EDC8A44462C21D55CD771E54ADF89AFE5B7AD6BE106471AFB011A0BEAF868',2,'9365218276da4dc4bb88af4bdd75c752',NULL,NULL,NULL,NULL);
INSERT INTO "messages" VALUES(3,'s','user','more',NULL,NULL,NULL,NULL,1798380256.6980345,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,0,0,1,0,NULL,NULL,NULL,X'FAE37D9A1E109F09ED9227ED1D6CE8AFA2B71803F69353548A4899CBE01C337D',3,'b2d35d1e570e4166a8479f8c32cb247b',NULL,NULL,NULL,NULL);
CREATE TABLE schema_version (
    version INTEGER NOT NULL
);
INSERT INTO "schema_version" VALUES(4);
CREATE TABLE session_copy_clock (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    base INTEGER NOT NULL,
    start INTEGER NOT NULL,
    version INTEGER NOT NULL
);
INSERT INTO "session_copy_clock" VALUES(1,1798380256864,1798380257280,1798380257280);
CREATE TABLE session_copy_format (
    format INTEGER NOT NULL,
    triggers TEXT NOT NULL
);
INSERT INTO "session_copy_format" VALUES(1,'7714e33eb68d38c480725cdebeaa02809e273afd04bb732c70cb7b80df0e1760');
CREATE TABLE session_copy_marks (
    version INTEGER PRIMARY KEY,
    mark INTEGER NOT NULL
);
INSERT INTO "session_copy_marks" VALUES(1798380257280,-2032163854985136466);
CREATE TABLE session_copy_rows (
    row_id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    created INTEGER NOT NULL,
    version INTEGER NOT NULL
);
CREATE TABLE session_copy_sessions (
    session_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE session_file_block (first_id INTEGER NOT NULL, heat INTEGER);
INSERT INTO "session_file_block" VALUES(16777216,4611686018427387905);
CREATE TABLE session_file_retired (retired_at REAL NOT NULL);
CREATE TABLE session_model_usage (
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    billing_provider TEXT NOT NULL DEFAULT '',
    billing_base_url TEXT NOT NULL DEFAULT '',
    billing_mode TEXT NOT NULL DEFAULT '',
    task TEXT NOT NULL DEFAULT '',
    api_call_count INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0,
    actual_cost_usd REAL NOT NULL DEFAULT 0,
    cost_status TEXT,
    cost_source TEXT,
    first_seen REAL,
    last_seen REAL,
    -- UNKNOWN != 0, absorbing per (session, route, task) bucket. See the
    -- sessions-table comment: the integer counters stay ints, these flags
    -- say which of them are not measurements. DEFAULT 0 → legacy rows and
    -- providers that never declare an unknown read back as measured.
    input_tokens_unknown INTEGER NOT NULL DEFAULT 0,
    output_tokens_unknown INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens_unknown INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens_unknown INTEGER NOT NULL DEFAULT 0,
    usage_unknown INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (session_id, model, billing_provider, billing_base_url, billing_mode, task)
);
INSERT INTO "session_model_usage" VALUES('s','m1','','','','',0,7,3,0,0,0,0.0,0.0,NULL,NULL,1798380256.7037718,1798380256.7037718,0,0,0,0,0);
CREATE TABLE session_turn_leases (
    conversation_id TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    acquired_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    runtime_revision INTEGER NOT NULL DEFAULT 0,
    runtime_generation INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL,
    created_source TEXT,
    user_id TEXT,
    session_key TEXT,
    chat_id TEXT,
    chat_type TEXT,
    thread_id TEXT,
    display_name TEXT,
    origin_json TEXT,
    expiry_finalized INTEGER DEFAULT 0,
    model TEXT,
    model_config TEXT,
    system_prompt TEXT,
    system_prompt_hash TEXT,
    parent_session_id TEXT,
    started_at REAL NOT NULL,
    effective_last_active REAL,
    ended_at REAL,
    end_reason TEXT,
    message_count INTEGER DEFAULT 0,
    tool_call_count INTEGER DEFAULT 0,
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0,
    cache_write_tokens INTEGER DEFAULT 0,
    reasoning_tokens INTEGER DEFAULT 0,
    cwd TEXT,
    last_turn_input_tokens INTEGER,
    last_turn_output_tokens INTEGER,
    last_turn_cache_read_tokens INTEGER,
    last_turn_cache_write_tokens INTEGER,
    last_turn_reasoning_tokens INTEGER,
    git_branch TEXT,
    git_repo_root TEXT,
    git_metadata_generation INTEGER NOT NULL DEFAULT 0,
    billing_provider TEXT,
    billing_base_url TEXT,
    billing_mode TEXT,
    estimated_cost_usd REAL,
    actual_cost_usd REAL,
    cost_status TEXT,
    cost_source TEXT,
    pricing_version TEXT,
    title TEXT,
    title_source TEXT,
    last_activity_at REAL,
    last_activity_description TEXT,
    last_activity_provenance TEXT,
    api_call_count INTEGER DEFAULT 0,
    handoff_state TEXT,
    handoff_platform TEXT,
    handoff_error TEXT,
    compression_failure_cooldown_until REAL,
    compression_failure_error TEXT,
    compression_skew_history TEXT,
    compression_fallback_streak INTEGER NOT NULL DEFAULT 0,
    compression_ineffective_count INTEGER NOT NULL DEFAULT 0,
    compression_recovery_deadline REAL,
    compression_overload_streak INTEGER NOT NULL DEFAULT 0,
    profile_name TEXT,
    transport_profile TEXT,
    rewind_count INTEGER NOT NULL DEFAULT 0,
    -- Intentionally asymmetric: rewind_count bumps per rewind_to_message call;
    -- redo_count bumps once per /redo command, regardless of M.
    redo_count INTEGER,
    archived INTEGER NOT NULL DEFAULT 0,
    auto_archived INTEGER NOT NULL DEFAULT 0,
    pinned INTEGER NOT NULL DEFAULT 0,
    hidden INTEGER NOT NULL DEFAULT 0,
    last_read_at REAL,
    -- UNKNOWN != 0 (agent/usage_pricing.py USAGE_UNKNOWN_FIELDS). A provider
    -- can declare a term UNMEASURED rather than zero; the integer counters
    -- above stay ints so every arithmetic consumer is untouched and these
    -- flags are the discriminator. The cumulative ones are ABSORBING (OR'd
    -- per delta): once any call in the session was unmeasured for a term,
    -- the session total for that term is not a measurement. DEFAULT 0 means
    -- every legacy row reads back "measured", which is the correct reading
    -- for providers that never speak this dialect.
    input_tokens_unknown INTEGER NOT NULL DEFAULT 0,
    output_tokens_unknown INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens_unknown INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens_unknown INTEGER NOT NULL DEFAULT 0,
    usage_unknown INTEGER NOT NULL DEFAULT 0,
    -- Last-turn snapshot flags: last-write-wins (NOT absorbing), mirroring
    -- the last_turn_*_tokens columns they discriminate.
    last_turn_input_tokens_unknown INTEGER,
    last_turn_output_tokens_unknown INTEGER,
    last_turn_cache_read_tokens_unknown INTEGER,
    last_turn_cache_write_tokens_unknown INTEGER,
    last_turn_usage_unknown INTEGER,
    tool_names TEXT,
    system_prompt_static_len INTEGER,
    transcript_revision INTEGER NOT NULL DEFAULT 0,
    prompt_cache_clock TEXT,
    project_id TEXT,
    FOREIGN KEY (parent_session_id) REFERENCES sessions(id),
    FOREIGN KEY (system_prompt_hash) REFERENCES system_prompts(hash)
);
INSERT INTO "sessions" VALUES('s',0,0,'telegram','telegram',NULL,NULL,NULL,NULL,NULL,NULL,NULL,0,'m1',NULL,NULL,'0a8b3d748b511f668cb45e89b5e5fff460aa5b166f8d4523d63b043457cea07d',NULL,1798380256.6899276,1798380256.6980345,NULL,NULL,3,0,7,3,0,0,0,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,0,NULL,NULL,NULL,0.0,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,0,NULL,NULL,NULL,NULL,NULL,NULL,0,0,NULL,0,'profile-a',NULL,0,NULL,0,0,0,0,NULL,0,0,0,0,0,NULL,NULL,NULL,NULL,NULL,NULL,NULL,0,NULL,NULL);
CREATE TABLE system_prompts (
    hash TEXT PRIMARY KEY,
    prompt TEXT NOT NULL
);
INSERT INTO "system_prompts" VALUES('0a8b3d748b511f668cb45e89b5e5fff460aa5b166f8d4523d63b043457cea07d','prompt of s');
CREATE TABLE tool_attempts (
    request_row INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    call_uid TEXT NOT NULL,
    attempt_uid TEXT NOT NULL,
    PRIMARY KEY (request_row, call_uid, attempt_uid)
);
CREATE INDEX idx_messages_session_uid
    ON messages(session_id, message_uid) WHERE active = 1;
CREATE INDEX idx_messages_session_any_uid ON messages(session_id, message_uid) WHERE message_uid IS NOT NULL;
CREATE INDEX idx_messages_platform_msg_id ON messages(session_id, platform_message_id) WHERE platform_message_id IS NOT NULL;
CREATE INDEX idx_messages_display_identity
    ON messages(session_id, display_identity, display_order)
    WHERE display_identity IS NOT NULL AND (active = 1 OR compacted = 1);
CREATE INDEX idx_messages_display_page
    ON messages(session_id, display_order, active DESC, id DESC)
    WHERE active = 1 OR compacted = 1;
CREATE TRIGGER messages_id_block AFTER INSERT ON messages WHEN new.id NOT BETWEEN (SELECT first_id FROM session_file_block) AND (SELECT first_id FROM session_file_block) + 16777215 BEGIN SELECT RAISE(ABORT, 'session_file_block_full'); END;
CREATE TRIGGER messages_id_block_update AFTER UPDATE OF id ON messages WHEN new.id NOT BETWEEN (SELECT first_id FROM session_file_block) AND (SELECT first_id FROM session_file_block) + 16777215 BEGIN SELECT RAISE(ABORT, 'session_file_block: a message id of this file stays inside its block'); END;
CREATE TRIGGER messages_transcript_revision_update
AFTER UPDATE OF role, content, api_content, tool_calls, tool_call_id, tool_name, reasoning, reasoning_content,
    reasoning_details ON messages
BEGIN
    -- An in-place rewrite (prompt expansion, multimodal context, a redaction) moves neither the
    -- active row count nor the highest id; this write-side revision is what a transcript-derived
    -- cache keys on (conversation_revision). Whoever wrote the row, old builds included.
    UPDATE sessions SET transcript_revision = transcript_revision + 1 WHERE id = new.session_id;
END;
CREATE TRIGGER messages_display_revision_update
AFTER UPDATE OF codex_reasoning_items, codex_message_items, display_kind, display_metadata ON messages
BEGIN
    -- A reaction, a display rewrite or checkpoint pruning: a transcript poller's cursor
    -- (transcript_cursor_state) keys on these too. Its own name, so an older build's open, which
    -- recreates the trigger above with that build's column list, leaves this one in place.
    UPDATE sessions SET transcript_revision = transcript_revision + 1 WHERE id = new.session_id;
END;
CREATE TRIGGER messages_message_uid_insert
AFTER INSERT ON messages WHEN new.message_uid IS NULL
BEGIN
    -- Every row carries a message_uid, whoever wrote it: a build that predates the column binds NULL, so
    -- the store mints one on its behalf (the current build always binds a uid; this never fires for it).
    -- The note lives inside the body: a comment before DROP/CREATE would defeat the settled-trigger skip.
    UPDATE messages SET message_uid = lower(hex(randomblob(16))) WHERE id = new.id;
END;
CREATE TRIGGER messages_display_order_insert
AFTER INSERT ON messages WHEN new.display_order IS NULL
BEGIN
    UPDATE messages SET display_order = COALESCE((
        SELECT display_order FROM messages
        WHERE session_id = new.session_id AND id <> new.id
          AND (active = 1 OR compacted = 1)
          AND display_identity = new.display_identity AND display_order IS NOT NULL
        ORDER BY display_order LIMIT 1
    ), new.id) WHERE id = new.id;
END;
CREATE TRIGGER messages_display_visibility_update
AFTER UPDATE OF active, compacted ON messages
WHEN (new.active = 1 OR new.compacted = 1) <> (old.active = 1 OR old.compacted = 1)
BEGIN
    UPDATE messages SET display_order = MIN(new.id, COALESCE((
        SELECT display_order FROM messages
        WHERE session_id = new.session_id AND id <> new.id
          AND (active = 1 OR compacted = 1)
          AND display_identity = new.display_identity AND display_order IS NOT NULL
        ORDER BY display_order LIMIT 1
    ), new.id)) WHERE id = new.id
      AND (new.active = 1 OR new.compacted = 1);
    UPDATE messages SET display_order = (SELECT display_order FROM messages WHERE id = new.id)
    WHERE session_id = new.session_id AND id <> new.id AND (active = 1 OR compacted = 1)
      AND display_identity = new.display_identity
      AND (new.active = 1 OR new.compacted = 1);
    UPDATE messages SET display_order = (
        SELECT MIN(peer.id) FROM messages AS peer
        WHERE peer.session_id = old.session_id AND (peer.active = 1 OR peer.compacted = 1)
          AND peer.display_identity = old.display_identity
    ) WHERE session_id = old.session_id AND (active = 1 OR compacted = 1)
      AND display_identity = old.display_identity
      AND NOT (new.active = 1 OR new.compacted = 1);
END;
CREATE TRIGGER messages_display_identity_update
AFTER UPDATE OF role, content, timestamp, tool_call_id, tool_calls, tool_name,
                display_kind ON messages
WHEN new.role IS NOT old.role
  OR new.content IS NOT old.content
  OR new.timestamp IS NOT old.timestamp
  OR new.tool_call_id IS NOT old.tool_call_id
  OR new.tool_calls IS NOT old.tool_calls
  OR new.tool_name IS NOT old.tool_name
  OR (new.display_kind IS NOT old.display_kind AND new.role = 'user')
BEGIN
    -- display_kind keys only a user row (steer / handoff): settling a held reply keeps its slot.
    UPDATE messages SET display_identity = NULL, display_order = NULL
    WHERE id = new.id OR (
        session_id = old.session_id AND display_identity = old.display_identity
        AND (active = 1 OR compacted = 1)
    );
END;
CREATE TRIGGER messages_display_identity_delete
AFTER DELETE ON messages WHEN old.active = 1 OR old.compacted = 1
BEGIN
    UPDATE messages SET display_order = (
        SELECT MIN(peer.id) FROM messages AS peer
        WHERE peer.session_id = old.session_id AND (peer.active = 1 OR peer.compacted = 1)
          AND peer.display_identity = old.display_identity
    ) WHERE session_id = old.session_id AND (active = 1 OR compacted = 1)
      AND display_identity = old.display_identity;
END;
CREATE INDEX session_copy_rows_by_version ON session_copy_rows (session_id, version);
CREATE INDEX session_copy_sessions_by_version ON session_copy_sessions (version);
CREATE TRIGGER session_copy_message_insert AFTER INSERT ON messages BEGIN
    UPDATE session_copy_clock SET version = version + 1;
    INSERT INTO session_copy_marks VALUES ((SELECT version FROM session_copy_clock), random());
    DELETE FROM session_copy_marks WHERE version = (SELECT version FROM session_copy_clock) - 4096 AND version % 1024 <> 0;
    INSERT INTO session_copy_rows VALUES (new.id, new.session_id, (SELECT version FROM session_copy_clock), (SELECT version FROM session_copy_clock))
    ON CONFLICT (row_id) DO UPDATE SET session_id = excluded.session_id, created = excluded.created,
        version = excluded.version;
    INSERT INTO session_copy_sessions VALUES (new.session_id, (SELECT version FROM session_copy_clock)) ON CONFLICT (session_id) DO UPDATE SET version = excluded.version;
END;
CREATE TRIGGER session_copy_message_update AFTER UPDATE ON messages BEGIN
    UPDATE session_copy_clock SET version = version + 1;
    INSERT INTO session_copy_marks VALUES ((SELECT version FROM session_copy_clock), random());
    DELETE FROM session_copy_marks WHERE version = (SELECT version FROM session_copy_clock) - 4096 AND version % 1024 <> 0;
    DELETE FROM session_copy_rows WHERE row_id = old.id AND old.id <> new.id;
    INSERT INTO session_copy_rows VALUES (new.id, new.session_id, CASE WHEN new.session_id IS old.session_id
        AND new.id = old.id THEN (SELECT base FROM session_copy_clock) + new.id ELSE (SELECT version FROM session_copy_clock) END, (SELECT version FROM session_copy_clock))
    ON CONFLICT (row_id) DO UPDATE SET session_id = excluded.session_id, version = excluded.version,
        created = CASE WHEN new.session_id IS old.session_id THEN created ELSE excluded.created END;
    INSERT INTO session_copy_sessions VALUES (old.session_id, (SELECT version FROM session_copy_clock)) ON CONFLICT (session_id) DO UPDATE SET version = excluded.version;
    INSERT INTO session_copy_sessions VALUES (new.session_id, (SELECT version FROM session_copy_clock)) ON CONFLICT (session_id) DO UPDATE SET version = excluded.version;
END;
CREATE TRIGGER session_copy_message_delete AFTER DELETE ON messages BEGIN
    UPDATE session_copy_clock SET version = version + 1;
    INSERT INTO session_copy_marks VALUES ((SELECT version FROM session_copy_clock), random());
    DELETE FROM session_copy_marks WHERE version = (SELECT version FROM session_copy_clock) - 4096 AND version % 1024 <> 0;
    DELETE FROM session_copy_rows WHERE row_id = old.id;
    INSERT INTO session_copy_sessions VALUES (old.session_id, (SELECT version FROM session_copy_clock)) ON CONFLICT (session_id) DO UPDATE SET version = excluded.version;
END;
CREATE TRIGGER session_copy_session_insert AFTER INSERT ON sessions BEGIN
    UPDATE session_copy_clock SET version = version + 1;
    INSERT INTO session_copy_marks VALUES ((SELECT version FROM session_copy_clock), random());
    DELETE FROM session_copy_marks WHERE version = (SELECT version FROM session_copy_clock) - 4096 AND version % 1024 <> 0;
    INSERT INTO session_copy_sessions VALUES (new.id, (SELECT version FROM session_copy_clock)) ON CONFLICT (session_id) DO UPDATE SET version = excluded.version;
END;
CREATE TRIGGER session_copy_session_update AFTER UPDATE ON sessions BEGIN
    UPDATE session_copy_clock SET version = version + 1;
    INSERT INTO session_copy_marks VALUES ((SELECT version FROM session_copy_clock), random());
    DELETE FROM session_copy_marks WHERE version = (SELECT version FROM session_copy_clock) - 4096 AND version % 1024 <> 0;
    INSERT INTO session_copy_sessions VALUES (new.id, (SELECT version FROM session_copy_clock)) ON CONFLICT (session_id) DO UPDATE SET version = excluded.version;
END;
CREATE TRIGGER session_copy_usage_insert AFTER INSERT ON session_model_usage BEGIN
    UPDATE session_copy_clock SET version = version + 1;
    INSERT INTO session_copy_marks VALUES ((SELECT version FROM session_copy_clock), random());
    DELETE FROM session_copy_marks WHERE version = (SELECT version FROM session_copy_clock) - 4096 AND version % 1024 <> 0;
    INSERT INTO session_copy_sessions VALUES (new.session_id, (SELECT version FROM session_copy_clock)) ON CONFLICT (session_id) DO UPDATE SET version = excluded.version;
END;
CREATE TRIGGER session_copy_usage_update AFTER UPDATE ON session_model_usage BEGIN
    UPDATE session_copy_clock SET version = version + 1;
    INSERT INTO session_copy_marks VALUES ((SELECT version FROM session_copy_clock), random());
    DELETE FROM session_copy_marks WHERE version = (SELECT version FROM session_copy_clock) - 4096 AND version % 1024 <> 0;
    INSERT INTO session_copy_sessions VALUES (old.session_id, (SELECT version FROM session_copy_clock)) ON CONFLICT (session_id) DO UPDATE SET version = excluded.version;
    INSERT INTO session_copy_sessions VALUES (new.session_id, (SELECT version FROM session_copy_clock)) ON CONFLICT (session_id) DO UPDATE SET version = excluded.version;
END;
CREATE TRIGGER session_copy_usage_delete AFTER DELETE ON session_model_usage BEGIN
    UPDATE session_copy_clock SET version = version + 1;
    INSERT INTO session_copy_marks VALUES ((SELECT version FROM session_copy_clock), random());
    DELETE FROM session_copy_marks WHERE version = (SELECT version FROM session_copy_clock) - 4096 AND version % 1024 <> 0;
    INSERT INTO session_copy_sessions VALUES (old.session_id, (SELECT version FROM session_copy_clock)) ON CONFLICT (session_id) DO UPDATE SET version = excluded.version;
END;
CREATE TRIGGER session_file_attempt_insert AFTER INSERT ON tool_attempts BEGIN UPDATE session_copy_clock SET version = version + 1;
    INSERT INTO session_copy_marks VALUES ((SELECT version FROM session_copy_clock), random());
    DELETE FROM session_copy_marks WHERE version = (SELECT version FROM session_copy_clock) - 4096 AND version % 1024 <> 0; END;
CREATE TRIGGER session_file_attempt_update AFTER UPDATE ON tool_attempts BEGIN UPDATE session_copy_clock SET version = version + 1;
    INSERT INTO session_copy_marks VALUES ((SELECT version FROM session_copy_clock), random());
    DELETE FROM session_copy_marks WHERE version = (SELECT version FROM session_copy_clock) - 4096 AND version % 1024 <> 0; END;
CREATE TRIGGER session_file_attempt_delete AFTER DELETE ON tool_attempts BEGIN UPDATE session_copy_clock SET version = version + 1;
    INSERT INTO session_copy_marks VALUES ((SELECT version FROM session_copy_clock), random());
    DELETE FROM session_copy_marks WHERE version = (SELECT version FROM session_copy_clock) - 4096 AND version % 1024 <> 0; END;
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('messages',16777215);
COMMIT;
