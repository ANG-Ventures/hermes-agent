"""Keys are masked when a message is SAVED, with the read path's masker (t_1481197e).

Follow-up of t_66d769d6: the read path masks every LCM tool, but MessageStore saved keys raw (105 key-bearing rows on
the Studio store since 2026-12-01). The store now masks content, search_content and tool_calls with
secret_mask.mask_text (agent.redact, JSON-aware) before encryption, as same-length non-reusable labels.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

from agent import redact
from plugins.context_engine.lcm import secret_mask, storage_security
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.store import MessageStore

J = "".join
# The key shapes t_66d769d6 found in the Studio store. Built from parts so no literal key sits in the source.
KEYS = {
    "sk-": J(["sk-", "proj-", "A1b2C3d4" * 6]),
    "AIza": J(["AIza", "Sy", "B" * 33]),
    "ghp_": J(["ghp_", "x" * 36]),
    "AKIA": J(["AKIA", "ABCDEFGHIJKLMNOP"]),
    "hf_": J(["hf_", "Q" * 34]),
    "pypi-": J(["pypi-", "AgEIcHlwaS5vcmc", "z" * 40]),
    "mem0_": J(["mem0_", "k" * 40]),
}
ALL_KEYS = list(KEYS.values())
# A PEM block built from parts, so the secret scanner does not read the fixture as a private key.
PEM_FIXTURE = J(["-----BEGIN RSA ", "PRIVATE KEY-----", "\nMIIEowIBAAKCAQEA\n", "-----END RSA ", "PRIVATE KEY-----"])

_SCRUB_PATH = Path(__file__).resolve().parents[2] / "scripts" / "lcm_scrub_stored_keys.py"


def _scrub_module():
    spec = importlib.util.spec_from_file_location("lcm_scrub_stored_keys_for_ingest_test", _SCRUB_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _store(tmp_path, **cfg) -> MessageStore:
    db = tmp_path / "lcm.db"
    return MessageStore(db, ingest_protection_config=LCMConfig(database_path=str(db), **cfg))


def _raw_row(store: MessageStore, store_id: int) -> tuple[str | None, str | None, str | None]:
    conn = sqlite3.connect(str(store.db_path))
    try:
        return conn.execute(
            "SELECT content, search_content, tool_calls FROM messages WHERE store_id = ?", (store_id,)
        ).fetchone()
    finally:
        conn.close()


def _leaks(*values) -> list[str]:
    return [k for k in ALL_KEYS for v in values if isinstance(v, str) and k in v]


def _tool_messages(key: str) -> list[dict]:
    return [
        {"role": "user", "content": f"my key is {key} thanks"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call_1",
                "type": "function",
                "function": {"name": "terminal", "arguments": json.dumps({"command": f"export GITHUB_TOKEN={key}"})},
            }],
        },
        # A key right after a JSON escape: the encoded row reads ``\\n<key>``.
        {"role": "tool", "tool_call_id": "call_1", "content": json.dumps({"output": f"line\n{key}\nend", "exit_code": 0})},
    ]


@pytest.mark.parametrize("label", sorted(KEYS))
def test_append_saves_no_key_in_any_column(tmp_path, label):
    store = _store(tmp_path)
    key = KEYS[label]
    ids = [store.append("s1", msg) for msg in _tool_messages(key)]
    for sid in ids:
        assert _leaks(*_raw_row(store, sid)) == []
    # The label names the kind, never the key's head or tail.
    content = _raw_row(store, ids[0])[0]
    assert f"«redacted:{label}…»" in content
    assert key[-4:] not in content


@pytest.mark.parametrize("label", sorted(KEYS))
def test_append_batch_saves_no_key_in_any_column(tmp_path, label):
    store = _store(tmp_path)
    ids = store.append_batch("s1", _tool_messages(KEYS[label]))
    for sid in ids:
        assert _leaks(*_raw_row(store, sid)) == []


def test_masked_columns_keep_length_offsets_and_json(tmp_path):
    store = _store(tmp_path)
    key = KEYS["ghp_"]
    msgs = _tool_messages(key)
    ids = store.append_batch("s1", msgs)
    user, assistant, tool = (_raw_row(store, sid) for sid in ids)
    # Same length as the source, every unmasked char at its source offset.
    src = msgs[0]["content"]
    assert len(user[0]) == len(src)
    at = src.index(key)
    assert user[0][:at] == src[:at] and user[0][at + len(key):] == src[at + len(key):]
    # The label is the scrub script's, so ingest and --apply write the same bytes.
    assert user[0][at:at + len(key)] == _scrub_module().fixed_width_mask(key)
    assert user[1] == user[0]
    # The tool row stays valid JSON, its escape intact.
    decoded = json.loads(tool[0])
    assert decoded["output"].startswith("line\n«redacted:ghp_…»") and decoded["output"].endswith("\nend")
    assert len(tool[0]) == len(msgs[2]["content"])
    # tool_calls stay valid JSON; the key inside the arguments string is masked.
    calls = json.loads(assistant[2])
    assert "GITHUB_TOKEN=«redacted:ghp_…»" in calls[0]["function"]["arguments"]
    json.loads(calls[0]["function"]["arguments"])


def test_get_range_reads_back_masked(tmp_path):
    store = _store(tmp_path)
    store.append_batch("s1", _tool_messages(KEYS["sk-"]))
    rows = store.get_range("s1", limit=10)
    assert len(rows) == 3
    assert _leaks(*(json.dumps(r, default=str) for r in rows)) == []


def test_config_key_turns_it_off(tmp_path):
    store = _store(tmp_path, ingest_key_mask_enabled=False)
    key = KEYS["ghp_"]
    sid = store.append("s1", {"role": "user", "content": f"key {key}"})
    assert key in _raw_row(store, sid)[0]


def test_config_key_reads_env(monkeypatch):
    monkeypatch.setenv("LCM_INGEST_KEY_MASK_ENABLED", "false")
    assert LCMConfig.from_env().ingest_key_mask_enabled is False
    monkeypatch.delenv("LCM_INGEST_KEY_MASK_ENABLED")
    assert LCMConfig.from_env().ingest_key_mask_enabled is True


def test_masker_error_stores_row_masked_by_plain_text_pass(tmp_path, monkeypatch):
    def boom(_text):
        raise RuntimeError("json masker broke")

    monkeypatch.setattr(secret_mask, "mask_text", boom)
    store = _store(tmp_path)
    key = KEYS["AIza"]
    ids = store.append_batch("s1", _tool_messages(key))
    assert len(ids) == 3
    for sid in ids:
        row = _raw_row(store, sid)
        assert _leaks(*row) == []
    assert "«redacted:AIza…»" in _raw_row(store, ids[0])[0]


def test_both_maskers_failing_still_stores_row_with_prefix_mask(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("masker broke")

    monkeypatch.setattr(secret_mask, "mask_text", boom)
    monkeypatch.setattr(secret_mask, "redact_sensitive_text", boom)
    store = _store(tmp_path)
    key = KEYS["hf_"]
    sid = store.append("s1", {"role": "user", "content": f"token {key} end"})
    content = _raw_row(store, sid)[0]
    assert key not in content and content.startswith("token «redacted:hf_…»") and content.endswith(" end")


def test_masking_a_stored_row_again_is_a_no_op():
    texts = []
    for key in ALL_KEYS:
        texts += [
            f"key {key} ok",
            f"GITHUB_TOKEN={key}",
            json.dumps({"output": f"a\n{key}\nb", "exit_code": 0}),
            json.dumps({"output": f"a\n{key}\nb é"}, ensure_ascii=False),
            json.dumps([{"function": {"arguments": json.dumps({"command": f"export TOKEN={key}"})}}]),
            f'{{"api_key": "{key}"}}',
        ]
    for text in texts:
        once = secret_mask.mask_for_storage(text)
        assert len(once) == len(text)
        assert _leaks(once) == []
        assert secret_mask.mask_for_storage(once) == once


def test_formatting_only_json_differences_are_not_masked():
    # Re-encoding a JSON row can change escapes and spacing; only the key span may change.
    key = KEYS["hf_"]
    text = '{"a":  1, "url": "http:\\/\\/example.com", "k": "%s"}' % key
    out = secret_mask.mask_for_storage(text)
    assert out.startswith('{"a":  1, "url": "http:\\/\\/example.com", "k": "«redacted:hf_…»')
    assert key not in out and len(out) == len(text)


def test_encrypted_rows_are_masked_before_encryption(tmp_path):
    if not storage_security.aead_available():
        pytest.skip("cryptography AESGCM is not available in this environment")
    profile = tmp_path / "profile"
    cfg = LCMConfig(
        database_path=str(profile / "lcm.db"),
        encryption_enabled=True,
        encryption_key_path=str(profile / "lcm-row.key"),
    )
    engine = LCMEngine(config=cfg, hermes_home=str(profile))
    engine.on_session_start("s-enc", conversation_id="c-enc")
    key = KEYS["ghp_"]
    ids = engine._store.append_batch("s-enc", _tool_messages(key))
    cipher = engine._store._cipher
    for sid in ids:
        content, search_content, tool_calls = _raw_row(engine._store, sid)
        for field, value in (("content", content), ("tool_calls", tool_calls)):
            if value is None:
                continue
            assert value.startswith(storage_security.AEAD_PREFIX)  # ciphertext, not a masked ciphertext
            plain = cipher.decrypt_text(value, field=field)
            assert key not in plain
        assert _leaks(search_content) == []
    user_plain = cipher.decrypt_text(_raw_row(engine._store, ids[0])[0], field="content")
    assert "«redacted:ghp_…»" in user_plain


@pytest.mark.parametrize(
    "text",
    [
        "api_key=abcdefghijkl0123456789",
        '"api_key": "abcdefghijkl0123456789"',
        "client_secret: abcdefghijkl0123456789",
        "Authorization: Bearer abcdefghijklmnop0123456789",
        "password=hunter2hunter2",
        '{"password": "hunter2hunter2"}',
        PEM_FIXTURE,
    ],
)
def test_default_sensitive_pattern_shapes_are_masked_with_lcm_patterns_off(tmp_path, text):
    """lcm.sensitive_patterns_enabled stays off: the ingest mask covers its default list's assignment, header-Bearer
    and PEM shapes. A bare ``Bearer <token>`` outside an Authorization header is the one shape agent.redact does not
    mask (read path included); see the handback."""
    store = _store(tmp_path)
    assert store._ingest_protection_config.sensitive_patterns_enabled is False
    sid = store.append("s1", {"role": "user", "content": text})
    content = _raw_row(store, sid)[0]
    assert content != text and len(content) == len(text)
    secret = text.split("=")[-1].split(": ")[-1].strip('"').split("\n")[1 if "BEGIN" in text else 0]
    assert secret not in content
    assert "LCM sensitive redaction" not in content  # one masker, not two


def _ingest_twice(tmp_path, *, first_mask: bool) -> list[tuple]:
    db = tmp_path / "lcm.db"
    key = KEYS["ghp_"]
    msgs = _tool_messages(key) + [{"role": "assistant", "content": "done"}]
    first = LCMEngine(config=LCMConfig(database_path=str(db), ingest_key_mask_enabled=first_mask), hermes_home=str(tmp_path))
    first.on_session_start("s1", conversation_id="c1")
    first.ingest(list(msgs))
    # Restart: a new engine replays the same transcript plus one new message.
    second = LCMEngine(config=LCMConfig(database_path=str(db)), hermes_home=str(tmp_path))
    second.on_session_start("s1", conversation_id="c1")
    second.ingest(list(msgs) + [{"role": "user", "content": "next"}])
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute("SELECT role, content FROM messages ORDER BY store_id").fetchall()
    finally:
        conn.close()


def test_restart_replay_matches_masked_rows_no_duplicates(tmp_path):
    rows = _ingest_twice(tmp_path, first_mask=True)
    assert [r[0] for r in rows] == ["user", "assistant", "tool", "assistant", "user"]
    assert _leaks(*(r[1] for r in rows)) == []


def test_restart_replay_matches_legacy_raw_rows_no_duplicates(tmp_path):
    # Rows saved raw before this change must still match the (now masked) replay.
    rows = _ingest_twice(tmp_path, first_mask=False)
    assert [r[0] for r in rows] == ["user", "assistant", "tool", "assistant", "user"]


def test_session_end_prefix_compare_matches_masked_row(tmp_path):
    db = tmp_path / "lcm.db"
    engine = LCMEngine(config=LCMConfig(database_path=str(db)), hermes_home=str(tmp_path))
    engine.on_session_start("s1", conversation_id="c1")
    msgs = _tool_messages(KEYS["sk-"])
    engine.ingest(list(msgs))
    assert engine._session_end_store_prefix_count("s1", list(msgs), conversation_id="c1") == len(msgs)


def test_redact_prefix_matcher_is_read_at_call_time():
    # The fallback reads agent.redact._PREFIX_RE through the module: a plugin pattern registered later counts.
    assert secret_mask._redact is redact


# -- Externalized payloads (lcm-large-outputs) and summary nodes (operator scope add, 2026-12-08) -----------------


def _payload_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.json") if "lcm-large-outputs" in p.parts)


def test_externalized_tool_output_payload_is_saved_masked(tmp_path):
    db = tmp_path / "lcm.db"
    cfg = LCMConfig(
        database_path=str(db),
        large_output_externalization_enabled=True,
        large_output_externalization_threshold_chars=200,
    )
    engine = LCMEngine(config=cfg, hermes_home=str(tmp_path))
    engine.on_session_start("s1", conversation_id="c1")
    key = KEYS["pypi-"]
    big = json.dumps({"output": "x" * 400 + "\n" + key + "\n" + "y" * 400, "exit_code": 0})
    msgs = _tool_messages(KEYS["ghp_"])[:2] + [{"role": "tool", "tool_call_id": "call_1", "content": big}]
    ids = engine._store.append_batch("s1", msgs)
    tool_content = _raw_row(engine._store, ids[2])[0]
    assert "Externalized" in tool_content  # the row is a placeholder; the payload went to a file
    files = _payload_files(tmp_path)
    assert files, "no externalized payload written"
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert _leaks(text) == [], path.name
        payload = json.loads(text)
        assert payload["content_chars"] == len(big)  # same-length mask: placeholder metadata unchanged
        assert "«redacted:pypi-…»" in payload["content"]
    # The placeholder still resolves, and the same content finds its payload again (no duplicate file).
    from plugins.context_engine.lcm.externalize import find_externalized_payload_for_message

    found = find_externalized_payload_for_message(
        big, tool_call_id="call_1", session_id="s1", kind="tool_result", role="tool", config=cfg, hermes_home=str(tmp_path)
    )
    assert found is not None and found["ref"] == files[0].name


def test_externalize_ingest_payload_is_saved_masked(tmp_path):
    from plugins.context_engine.lcm.externalize import externalize_ingest_payload, maybe_externalize_payload

    cfg = LCMConfig(database_path=str(tmp_path / "lcm.db"), large_output_externalization_enabled=True,
                    large_output_externalization_threshold_chars=10)
    key = KEYS["mem0_"]
    a = externalize_ingest_payload(f"payload {key} end", field_path="content", config=cfg, hermes_home=str(tmp_path))
    b = maybe_externalize_payload(f"other {key} end", kind="raw_payload", config=cfg, hermes_home=str(tmp_path))
    for res in (a, b):
        text = Path(res["path"]).read_text(encoding="utf-8")
        assert key not in text and "«redacted:mem0_…»" in text


def test_externalized_payload_raw_when_mask_off(tmp_path):
    from plugins.context_engine.lcm.externalize import maybe_externalize_payload

    cfg = LCMConfig(database_path=str(tmp_path / "lcm.db"), large_output_externalization_enabled=True,
                    large_output_externalization_threshold_chars=10, ingest_key_mask_enabled=False)
    key = KEYS["hf_"]
    res = maybe_externalize_payload(f"other {key} end", kind="raw_payload", config=cfg, hermes_home=str(tmp_path))
    assert key in Path(res["path"]).read_text(encoding="utf-8")


def test_summary_nodes_are_built_from_masked_text(tmp_path, monkeypatch):
    db = tmp_path / "lcm.db"
    cfg = LCMConfig(
        database_path=str(db),
        leaf_chunk_tokens=120,
        condensation_fanin=2,
        fresh_tail_count=2,
        context_threshold=0.05,
    )
    engine = LCMEngine(config=cfg, hermes_home=str(tmp_path))
    engine.on_session_start("s-sum")
    seen: list[str] = []
    real = engine._serialize_messages

    def spy(messages):
        out = real(messages)
        seen.append(out)
        return out

    monkeypatch.setattr(engine, "_serialize_messages", spy)
    key = KEYS["ghp_"]
    msgs = []
    for i in range(30):
        if i == 7:
            msgs += _tool_messages(key)
            msgs.append({"role": "assistant", "content": f"noted {i}"})
            continue
        msgs.append({"role": "user", "content": f"benign message number {i} " + "z" * 40})
        msgs.append({"role": "assistant", "content": f"ok {i}"})
    engine.compress(msgs, current_tokens=10**9)
    assert seen, "compaction never serialized a chunk for the summarizer"
    assert _leaks(*seen) == []
    assert any("«redacted:ghp_…»" in s for s in seen)
    conn = sqlite3.connect(str(db))
    try:
        nodes = conn.execute("SELECT summary, expand_hint FROM summary_nodes").fetchall()
    finally:
        conn.close()
    assert nodes, "no summary node written"
    assert _leaks(*(v for row in nodes for v in row)) == []


def test_serialize_messages_masks_live_messages(tmp_path):
    # The summarizer input is masked even for messages that never went through the store.
    engine = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db")), hermes_home=str(tmp_path))
    engine.on_session_start("s1")
    key = KEYS["AKIA"]
    text = engine._serialize_messages(_tool_messages(key) + [{"role": "assistant", "content": "ok"}])
    assert key not in text and "«redacted:AKIA…»" in text


def test_prefix_net_catches_a_key_the_alignment_missed(monkeypatch):
    # On one real Studio row (escaped test fixtures in tool_calls) the token alignment resynced on a repeated run and
    # left a masked key outside every span. The redactor's prefix patterns run over the result as a net.
    key = KEYS["sk-"]
    text = f'"a": "{key}", "b": "x"'
    monkeypatch.setattr(
        secret_mask, "masked_segments",
        lambda content, mask=None: (secret_mask.Segment(0, len(content), None),),  # "nothing masked here"
    )
    out = secret_mask.mask_for_storage(text)
    assert key not in out and "«redacted:sk-…»" in out and len(out) == len(text)


def test_key_after_a_literal_escape_in_plain_text_is_masked():
    # Not JSON, so the JSON-aware pass cannot decode it; the escape-aware prefix pass masks it, as the scrub does.
    key = KEYS["ghp_"]
    text = f"log line: token\\n{key} end"
    out = secret_mask.mask_for_storage(text)
    assert key not in out and out.endswith(" end") and len(out) == len(text)


# -- Prism round 1 on hermes-agent#781 ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, secret",
    [
        # Re-encoding drops the space before the colon in the same span as the value (Prism 5f7c896d2e41).
        ('{"api_key" : "abcdefghijkl0123456789"}', "abcdefghijkl0123456789"),
        # Mixed separators: the masked span opens on the value's quote (Prism b4daebf9317a).
        ('{"a":"b", "password" : "hunter2 hunter2"}', "hunter2"),
        # PHP-style ``\/`` escape before the secret.
        ('{"url":"a\\/b","password":"hunter2hunter2"}', "hunter2hunter2"),
    ],
)
def test_masked_json_row_stays_valid_json(tmp_path, text, secret):
    store = _store(tmp_path)
    sid = store.append("s1", {"role": "user", "content": text})
    content = _raw_row(store, sid)[0]
    assert secret not in content and len(content) == len(text)
    decoded = json.loads(content)  # the JSON syntax outside the credential survives
    assert set(decoded) == set(json.loads(text))


def test_password_already_holding_dots_is_masked(tmp_path):
    # The read masker shows ``abcdef...5678``; the source already has one ``...`` (Prism 8be6638f7ae2).
    pw = "abcdef123...uvwxyz5678"
    store = _store(tmp_path)
    sid = store.append("s1", {"role": "user", "content": json.dumps({"password": pw})})
    content, search_content, _ = _raw_row(store, sid)
    for value in (content, search_content):
        assert "uvwxyz" not in value and "abcdef123" not in value
    assert json.loads(content)["password"] != pw


def test_placeholder_shaped_text_is_not_exempt_from_masking():
    # Only the LCM catalog's exact placeholder is kept; bracketed text that merely starts like one is scanned
    # (Prism 111500734576).
    token = J(["Zq9Wv8", "Xt7Ys6", "Ur5Tq4Pp3"])  # built from parts: not a literal key for the secret scanner
    text = f"x [LCM sensitive redaction: api_key={token}] y"
    out = secret_mask.mask_for_storage(text)
    assert token not in out and len(out) == len(text)
    real = "[LCM sensitive redaction: name=api_key; chars=22; bytes=22; sha256=0123456789abcdef]"
    assert secret_mask.mask_for_storage(f"k {real} v") == f"k {real} v"


def test_mask_off_reconcile_never_reads_the_digest_column(tmp_path, monkeypatch):
    # Switch off is main: nothing masked, no digest written, the replay_digest column never read (operator ruling
    # on PR 781, item 3).
    from plugins.context_engine.lcm.store import MessageStore

    reads = []
    real = MessageStore.replay_digests_after
    monkeypatch.setattr(MessageStore, "replay_digests_after", lambda self, sid: reads.append(sid) or real(self, sid))
    db = tmp_path / "lcm.db"
    msgs = _tool_messages(KEYS["ghp_"]) + [{"role": "assistant", "content": "done"}]
    off = LCMConfig(database_path=str(db), ingest_key_mask_enabled=False)
    for extra in ([], [{"role": "user", "content": "next"}]):
        engine = LCMEngine(config=off, hermes_home=str(tmp_path))
        engine.on_session_start("s1", conversation_id="c1")
        engine.ingest(list(msgs) + extra)
        assert engine._session_end_store_prefix_count("s1", list(msgs), conversation_id="c1") == len(msgs)
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute("SELECT role, content, replay_digest FROM messages ORDER BY store_id").fetchall()
    finally:
        conn.close()
    assert [r[0] for r in rows] == ["user", "assistant", "tool", "assistant", "user"]
    assert any(KEYS["ghp_"] in (r[1] or "") for r in rows)  # stored raw, as on main
    assert [r[2] for r in rows] == [None] * 5
    assert reads == []


def test_raw_spill_matches_its_masked_durable_payload(tmp_path):
    # The payload file is saved masked with the sha256 of its raw text; the live Hermes spill read back on restart
    # holds the raw key and matches by that digest (Prism 2970968d9fd5, d68ea7e8a689). Nothing is masked to compare.
    from plugins.context_engine.lcm.externalize import (
        find_externalized_tool_result_content_for_call,
        load_externalized_payload,
        maybe_externalize_payload,
    )

    write_cfg = LCMConfig(database_path=str(tmp_path / "lcm.db"), large_output_externalization_enabled=True,
                          large_output_externalization_threshold_chars=10)
    raw = "preview line\n" + "x" * 300 + "\n" + KEYS["ghp_"] + "\nend"
    res = maybe_externalize_payload(raw, kind="tool_result", tool_call_id="c7", session_id="s1", config=write_cfg,
                                    hermes_home=str(tmp_path))
    payload = load_externalized_payload(Path(res["path"]).name, config=write_cfg, hermes_home=str(tmp_path))
    assert KEYS["ghp_"] not in payload["content"]
    durable = find_externalized_tool_result_content_for_call(
        tool_call_id="c7", session_id="s1", config=write_cfg, hermes_home=str(tmp_path)
    )
    assert durable == payload["content"]
    engine = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db")), hermes_home=str(tmp_path))
    assert engine._recovered_content_matches_durable_identity(raw, durable) is True
    assert engine._recovered_content_matches_durable_identity(raw + "changed", durable) is False
    other_key = raw.replace(KEYS["ghp_"], "ghp_" + "Z" * 36)  # same vendor, same length, different key
    assert engine._recovered_content_matches_durable_identity(other_key, durable) is False


def test_legacy_raw_payload_is_still_found(tmp_path):
    # A payload saved raw (before this change, or with the mask off) is found by a lookup with the mask on
    # (Prism 73c3cc131ae3).
    from plugins.context_engine.lcm.externalize import find_externalized_payload_for_message, maybe_externalize_payload

    off = LCMConfig(database_path=str(tmp_path / "lcm.db"), large_output_externalization_enabled=True,
                    large_output_externalization_threshold_chars=10, ingest_key_mask_enabled=False)
    on = LCMConfig(database_path=str(tmp_path / "lcm.db"), large_output_externalization_enabled=True,
                   large_output_externalization_threshold_chars=10)
    raw = "legacy " + KEYS["hf_"] + " " + "q" * 50
    res = maybe_externalize_payload(raw, kind="tool_result", tool_call_id="c9", session_id="s1", config=off,
                                    hermes_home=str(tmp_path))
    found = find_externalized_payload_for_message(raw, tool_call_id="c9", session_id="s1", kind="tool_result",
                                                  config=on, hermes_home=str(tmp_path))
    assert found is not None and found["ref"] == Path(res["path"]).name


def test_serialize_messages_masks_structured_content_and_dict_arguments(tmp_path):
    # Structured text blocks and dict tool arguments are flattened after the old str-only mask (Prism da9a40522838).
    engine = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db")), hermes_home=str(tmp_path))
    engine.on_session_start("s1")
    key = KEYS["ghp_"]
    text = engine._serialize_messages([
        {"role": "user", "content": [{"type": "text", "text": "my key is " + key}]},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "", "type": "function",
                            "function": {"name": "terminal", "arguments": {"command": "export T=" + key}}}],
        },
    ])
    assert key not in text and "«redacted:ghp_…»" in text


# -- Prism round 2 on hermes-agent#781 ------------------------------------------------------------------------------


def test_password_of_only_json_punctuation_is_masked(tmp_path):
    # A detected password with no run between JSON punctuation chars kept every char (Prism 5f7c896d2e41, round 2).
    pw = "{[,]},::,[]{}"
    text = json.dumps({"password": pw, "a": 1})
    out = secret_mask.mask_for_storage(text)
    assert len(out) == len(text)
    decoded = json.loads(out)
    assert decoded["password"] != pw and decoded["a"] == 1


def test_punctuation_only_span_keeps_the_colon_between_strings():
    # Prism 5f7c896d2e41 round 3 repro: a punctuation-only span that holds the key/value colon keeps it.
    out = secret_mask._mask_runs('":"{[]}"', '{"password', len('{"password'))
    assert json.loads('{"password' + out + "}") == {"password": "****"}
    # Starting inside the value string, the whole span is masked.
    assert secret_mask._mask_runs('{[,]}"', '{"password":"', len('{"password":"')) == '*****"'


def test_compact_json_password_keeps_its_quotes():
    # Prism b4daebf9317a repro, run: compact separators before the value, default after it.
    text = '{"password":"hunter2 hunter2", "a": 1}'
    out = secret_mask.mask_for_storage(text)
    assert "hunter2" not in out and len(out) == len(text)
    assert json.loads(out)["a"] == 1


def _spill_marker(path, preview):
    return (
        "<persisted-output>\nThis tool result was too large (104,100 characters, 101.7 KB).\n"
        f"Full output saved to: {path}\n"
        "Use the read_file tool with offset and limit to access specific sections of this output.\n\n"
        f"Preview (first 1500 chars):\n{preview}\n...\n</persisted-output>"
    )


def test_restart_replay_of_spilled_tool_result_with_key_appends_only_new_row(tmp_path, monkeypatch, with_key=True):
    # Prism 2970968d9fd5 / d68ea7e8a689 repro, end to end: externalization on, an unchanged Hermes spill holding a
    # key after its preview, restart, replay the exchange plus one new user message.
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    preview = '{"success": true, "name": "spill-preview"}'
    spill = tmp_path / "hermes-results" / "call_sp1.txt"
    spill.parent.mkdir()
    body = preview + "x" * 2000 + "\n" + (KEYS["ghp_"] if with_key else "z" * len(KEYS["ghp_"])) + "\n"
    spill.write_text(body + "y" * (104_100 - len(body)))
    cfg = LCMConfig(database_path=str(tmp_path / "lcm.db"), large_output_externalization_enabled=True,
                    large_output_externalization_threshold_chars=500)
    msgs = [
        {"role": "user", "content": "read the spill"},
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": "call_sp1", "type": "function",
            "function": {"name": "terminal", "arguments": json.dumps({"command": "cat big"})},
        }]},
        {"role": "tool", "tool_call_id": "call_sp1", "content": _spill_marker(spill, preview)},
        {"role": "assistant", "content": "read it"},
    ]
    first = LCMEngine(config=cfg, hermes_home=str(tmp_path))
    first.on_session_start("s1", conversation_id="c1")
    first.ingest([dict(m) for m in msgs])
    conn = sqlite3.connect(str(tmp_path / "lcm.db"))
    try:
        n0 = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
        assert _leaks(*(r[0] for r in conn.execute("SELECT content FROM messages"))) == []
    finally:
        conn.close()
    second = LCMEngine(config=cfg, hermes_home=str(tmp_path))
    second.on_session_start("s1", conversation_id="c1")
    second.ingest([dict(m) for m in msgs] + [{"role": "user", "content": "next"}])
    conn = sqlite3.connect(str(tmp_path / "lcm.db"))
    try:
        n1 = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
    finally:
        conn.close()
    assert n1 == n0 + 1


# --- Operator send-back on PR 781 (independent read deleg_7e7eb0fb): replay identity never masks. ---


def _engine(db, home, **cfg) -> LCMEngine:
    engine = LCMEngine(config=LCMConfig(database_path=str(db), **cfg), hermes_home=str(home))
    engine.on_session_start("s1", conversation_id="c1")
    return engine


def _rows(db) -> list[tuple]:
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute("SELECT role, content, replay_digest FROM messages ORDER BY store_id").fetchall()
    finally:
        conn.close()


def _deploy_turn(key: str) -> list[dict]:
    return [{"role": "user", "content": f"set the deploy token to {key} please"}, {"role": "assistant", "content": "Saved."}]


KEY_B = J(["ghp_", "y" * 36])  # same vendor and length as KEYS["ghp_"], a different key


def test_rotated_same_shape_key_after_restart_is_not_lost(tmp_path):
    # The read's case E: the host replays only the new turn, which differs from the stored one only by a rotated key
    # of the same vendor and length. Masked equality took it for a replay and dropped both rows; main stores 4.
    db = tmp_path / "lcm.db"
    _engine(db, tmp_path).ingest(_deploy_turn(KEYS["ghp_"]))
    _engine(db, tmp_path).ingest(_deploy_turn(KEY_B))
    rows = _rows(db)
    assert [r[0] for r in rows] == ["user", "assistant", "user", "assistant"]
    assert _leaks(*(r[1] for r in rows)) == [] and KEY_B not in str(rows)
    assert rows[0][2] and rows[2][2] and rows[0][2] != rows[2][2]  # masked rows carry their raw digest
    assert rows[1][2] is None and rows[3][2] is None  # nothing masked: no digest, compares raw


def test_identical_retype_after_restart_matches_its_row_as_on_main(tmp_path):
    # Control H of the read: the same key retyped is the same message; base drops it too.
    db = tmp_path / "lcm.db"
    _engine(db, tmp_path).ingest(_deploy_turn(KEYS["ghp_"]))
    _engine(db, tmp_path).ingest(_deploy_turn(KEYS["ghp_"]))
    assert [r[0] for r in _rows(db)] == ["user", "assistant"]


def test_restart_replay_masks_nothing(tmp_path, monkeypatch):
    # No masking call in reconcile, dedup, spill-match or the session-end compare: a restart that replays the stored
    # transcript plus one plain message masks only the one new row.
    db = tmp_path / "lcm.db"
    msgs = _tool_messages(KEYS["sk-"]) + [{"role": "assistant", "content": "done"}]
    _engine(db, tmp_path).ingest(list(msgs))
    calls = []
    real = secret_mask.mask_for_storage
    monkeypatch.setattr(secret_mask, "mask_for_storage", lambda text, mask=None: calls.append(text) or real(text, mask))
    second = _engine(db, tmp_path)
    second.ingest(list(msgs) + [{"role": "user", "content": "next"}])
    assert second._session_end_store_prefix_count("s1", list(msgs), conversation_id="c1") == len(msgs)
    assert [r[0] for r in _rows(db)] == ["user", "assistant", "tool", "assistant", "user"]
    assert calls == ["next"]  # the one new row (search_content is its content), nothing replayed


def test_session_end_compare_tells_two_same_shape_keys_apart(tmp_path):
    db = tmp_path / "lcm.db"
    engine = _engine(db, tmp_path)
    engine.ingest(_deploy_turn(KEYS["ghp_"]))
    assert engine._session_end_store_prefix_count("s1", _deploy_turn(KEYS["ghp_"]), conversation_id="c1") == 2
    assert engine._session_end_store_prefix_count("s1", _deploy_turn(KEY_B), conversation_id="c1") is None


def test_masked_payload_lookup_tells_two_same_shape_keys_apart(tmp_path):
    # Prism 8902edcce8e4: a spill holding a different same-length key is not the saved payload.
    from plugins.context_engine.lcm.externalize import find_externalized_payload_for_message, maybe_externalize_payload

    cfg = LCMConfig(database_path=str(tmp_path / "lcm.db"), large_output_externalization_enabled=True,
                    large_output_externalization_threshold_chars=10)
    raw = "out " + KEYS["ghp_"] + " " + "q" * 50
    res = maybe_externalize_payload(raw, kind="tool_result", tool_call_id="c9", session_id="s1", config=cfg,
                                    hermes_home=str(tmp_path))
    kw = dict(tool_call_id="c9", session_id="s1", kind="tool_result", config=cfg, hermes_home=str(tmp_path))
    assert find_externalized_payload_for_message(raw, **kw)["ref"] == Path(res["path"]).name
    assert find_externalized_payload_for_message(raw.replace(KEYS["ghp_"], KEY_B), **kw) is None


def test_externalized_row_with_masked_payload_replays_without_duplicate(tmp_path):
    # The row is a placeholder (no key in it) for a payload saved masked: it still carries the raw digest.
    db = tmp_path / "lcm.db"
    cfg = dict(large_output_externalization_enabled=True, large_output_externalization_threshold_chars=200)
    msgs = [
        {"role": "user", "content": "run it"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call_9", "type": "function",
                                                             "function": {"name": "terminal", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_9", "content": "head\n" + "z" * 400 + "\n" + KEYS["hf_"] + "\ntail"},
        {"role": "assistant", "content": "done"},
    ]
    _engine(db, tmp_path, **cfg).ingest(list(msgs))
    _engine(db, tmp_path, **cfg).ingest(list(msgs) + [{"role": "user", "content": "next"}])
    rows = _rows(db)
    assert [r[0] for r in rows] == ["user", "assistant", "tool", "assistant", "user"]
    assert "ref=" in rows[2][1] and rows[2][2]
    assert _leaks(*(r[1] for r in rows)) == []


def _fuzz_rows(n: int, seed: int) -> list[str]:
    import random

    rnd = random.Random(seed)
    alphabet = "abcXYZ019_-./:{}[],'\"=*\\ "
    names = ["API_TOKEN", "password", "CLOUDFLARE_API_TOKEN", "secret", "DB_PASSWORD", "session_key"]
    out = []
    for i in range(n):
        value = J(rnd.choice(alphabet) for _ in range(rnd.randint(1, 24)))
        key = rnd.choice(ALL_KEYS + [""])
        text = f"{rnd.choice(names)}={value} {key} tail{i}"
        out.append(text)
        out.append(json.dumps({"command": text, "password": value, "n": i}))
        out.append(f'login.password={value},{{let e=a}} op:{value}' + "{" + value + "}")
    return out


def test_masking_is_idempotent_on_fuzzed_rows():
    # mask(mask(x)) == mask(x). The read found 5 of 3,000 real rows where a second pass ate the ``{ } [ ] , '`` left
    # between ``*`` padding (shapes rebuilt here: ``password=«redacted-secret»,***,***}``, ``op:…{***}***``).
    bad = []
    for text in _fuzz_rows(400, seed=781):
        once = secret_mask.mask_for_storage(text)
        if secret_mask.mask_for_storage(once) != once:
            bad.append(text)
    assert bad == []


def test_masking_is_idempotent_on_the_read_shapes():
    for text in (
        'l(l().login.password="a,b,c},{x",{let e=a})',
        'env CLOUDFLARE_API_TOKEN=\\"op://v1/item{field}tail\\" npx',
        '.execute(\\"select id from sessions where session_key=?,s[1],k}\\n',
    ):
        once = secret_mask.mask_for_storage(text)
        assert secret_mask.mask_for_storage(once) == once


def test_scrubbed_old_row_replays_without_duplicates(tmp_path):
    # A row saved raw before this change, then masked by scripts/lcm_scrub_stored_keys.py --apply, must still match
    # the raw transcript the host replays after a restart: the scrub writes the digest of the pre-scrub row.
    db = tmp_path / "lcm.db"
    msgs = _tool_messages(KEYS["ghp_"]) + [{"role": "assistant", "content": "done"}]
    _engine(db, tmp_path, ingest_key_mask_enabled=False).ingest(list(msgs))
    report = _scrub_module().run(str(db), apply=True, changed_ids_path=str(tmp_path / "ids.txt"), since=None)
    assert report["rows_changed"] == 3
    rows = _rows(db)
    assert _leaks(*(r[1] for r in rows)) == [] and all(r[2] for r in rows[:3])
    second = _engine(db, tmp_path)
    second.ingest(list(msgs) + [{"role": "user", "content": "next"}])
    assert [r[0] for r in _rows(db)] == ["user", "assistant", "tool", "assistant", "user"]
    assert second._session_end_store_prefix_count("s1", list(msgs), conversation_id="c1") == len(msgs)
