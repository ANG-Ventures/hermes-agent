"""scripts/lcm_scrub_stored_keys.py: dry run counts only and writes nothing; --apply masks only the key spans (t_66d769d6)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine

_ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("lcm_scrub_stored_keys", _ROOT / "scripts" / "lcm_scrub_stored_keys.py")
scrub = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scrub)

_GHP = "ghp_" + "Zq7Xw2Lm9Pv4Rt8Ks1Hd6Jf3Nb5Cg0Yaq1Bc"
_AIZA = "AIza" + "SyD8Qm2Lx7Wv4Rt9Ks1Hd6Jf3Nb5Cg0Ya"
_SHA = "683aadae39f1c2b3d4e5f60718293a4b5c6d7e8f"


@pytest.fixture
def store(tmp_path: Path):
    db = tmp_path / "lcm.db"
    eng = LCMEngine(config=LCMConfig(database_path=str(db)), hermes_home=str(tmp_path))
    rows = [
        ("user", f"deploy with {_GHP} please"),
        ("tool", json.dumps({"stdout": "ready\n" + _AIZA, "rc": 0})),  # key after an escaped newline
        ("assistant", f"commit {_SHA} nothing secret"),
    ]
    ids = eng._store.append_batch("s1", [{"role": r, "content": "x"} for r, _ in rows])
    for sid, (_, text) in zip(ids, rows):
        eng._store._conn.execute(
            "UPDATE messages SET content = ?, search_content = ? WHERE store_id = ?", (text, text, sid))
    eng._store._conn.commit()
    eng.shutdown()
    return db, ids, rows


def _digest(db: Path) -> str:
    return hashlib.sha256(db.read_bytes()).hexdigest()


def test_dry_run_counts_and_writes_nothing(store, capsys):
    db, ids, _ = store
    before = _digest(db)
    assert scrub.main(["--db", str(db), "--since", "2000-01-01"]) == 0
    out = capsys.readouterr().out
    report = json.loads(out)
    assert report["mode"] == "dry-run"
    assert report["rows_with_key_shape"] == 2 and report["rows_with_key_shape_since"] == 2
    # the escaped-newline key _PREFIX_RE alone misses, once in content and once in search_content
    assert report["spans_after_json_escape"] == 2
    assert report["by_prefix"] == {"ghp_": 1, "AIza": 1}
    assert _GHP not in out and _AIZA not in out and "deploy" not in out  # counts only
    assert _digest(db) == before


def test_apply_masks_only_the_spans_and_lists_ids(store, tmp_path, capsys):
    db, ids, rows = store
    changed = tmp_path / "changed.txt"
    assert scrub.main(["--db", str(db), "--apply", "--changed-ids", str(changed)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["rows_changed"] == 2
    assert changed.read_text().split() == [str(ids[0]), str(ids[1])]
    conn = sqlite3.connect(db)
    got = dict(conn.execute("SELECT store_id, content FROM messages").fetchall())
    ghp_mask = "«redacted:ghp_…»".ljust(len(_GHP), "*")
    aiza_mask = "«redacted:AIza…»".ljust(len(_AIZA), "*")
    assert got[ids[0]] == f"deploy with {ghp_mask} please"
    assert json.loads(got[ids[1]]) == {"stdout": "ready\n" + aiza_mask, "rc": 0}
    assert got[ids[2]] == rows[2][1]  # untouched
    for sid in ids[:2]:
        search = conn.execute("SELECT search_content FROM messages WHERE store_id = ?", (sid,)).fetchone()[0]
        assert search == got[sid]
    # The full-text index followed the update: the key's body is no longer findable.
    assert conn.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH ?",
                        ('"Zq7Xw2Lm9Pv4Rt8Ks1Hd6Jf3Nb5Cg0Yaq1Bc"',)).fetchone()[0] == 0
    conn.close()
    # Idempotent: a second dry run finds nothing.
    scrub.main(["--db", str(db)])
    assert json.loads(capsys.readouterr().out)["rows_with_key_shape"] == 0


def test_apply_requires_changed_ids(store):
    db, _, _ = store
    with pytest.raises(SystemExit):
        scrub.main(["--db", str(db), "--apply"])


# --- Prism round 1 on #773 (f92d6be1fb69) ------------------------------------------------------------------------

def test_changed_ids_never_overwrites_an_existing_file(store):
    db, _, _ = store
    before = _digest(db)
    with pytest.raises(SystemExit):
        scrub.main(["--db", str(db), "--apply", "--changed-ids", str(db)])
    assert _digest(db) == before


def _seed_one(db: Path, text: str) -> int:
    conn = sqlite3.connect(db)
    sid = conn.execute("SELECT max(store_id) FROM messages").fetchone()[0]
    conn.execute("UPDATE messages SET content = ?, search_content = ? WHERE store_id = ?", (text, text, sid))
    conn.commit()
    conn.close()
    return sid


def test_encrypted_envelopes_are_skipped_not_rewritten(store, tmp_path, capsys):
    db, _, _ = store
    envelope = "lcm-aead-v1:sk-" + "Ab1_" * 12
    sid = _seed_one(db, envelope)
    assert scrub.main(["--db", str(db), "--apply", "--changed-ids", str(tmp_path / "c.txt")]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["encrypted_values_skipped"] >= 1
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT content FROM messages WHERE store_id = ?", (sid,)).fetchone()[0] == envelope
    conn.close()


def test_literal_backslash_n_is_not_a_json_newline():
    rx = scrub.key_regex()
    literal = json.dumps({"path": "C:\\logs\\nghp_" + "A" * 36})  # decoded: ...\\nghp_ (letter n before ghp_)
    assert scrub.scrub_text(literal, rx) == (literal, [])
    real = json.dumps({"out": "ready\n" + "ghp_" + "A" * 36})
    assert scrub.scrub_text(real, rx)[1] == ["ghp_"]


def test_aead_prefix_matches_the_store():
    from plugins.context_engine.lcm.storage_security import AEAD_PREFIX
    assert scrub.AEAD_PREFIX == AEAD_PREFIX


def test_apply_keeps_source_offsets(tmp_path, capsys):
    """Prism 921171f7ece3: a saved offset after the key still points at the same text after --apply."""
    db = tmp_path / "lcm.db"
    eng = LCMEngine(config=LCMConfig(database_path=str(db)), hermes_home=str(tmp_path))
    text = "head " + _GHP + " tail-marker"
    sid = eng._store.append_batch("s1", [{"role": "tool", "content": "x"}])[0]
    eng._store._conn.execute("UPDATE messages SET content = ?, search_content = ? WHERE store_id = ?", (text, text, sid))
    eng._store._conn.commit()
    eng.shutdown()
    at = text.index("tail-marker")
    assert scrub.main(["--db", str(db), "--apply", "--changed-ids", str(tmp_path / "ids.txt")]) == 0
    capsys.readouterr()
    conn = sqlite3.connect(db)
    got = conn.execute("SELECT content FROM messages WHERE store_id = ?", (sid,)).fetchone()[0]
    conn.close()
    assert len(got) == len(text) and got[at:] == "tail-marker" and _GHP[4:] not in got


@pytest.mark.parametrize("token", [_GHP, _AIZA, "sk-" + "a" * 10])
def test_fixed_width_mask_keeps_length(token):
    masked = scrub.fixed_width_mask(token)
    assert len(masked) == len(token) and token[4:] not in masked
    assert scrub.scrub_text(masked, scrub.key_regex()) == (masked, [])


# --- operator send-back on #773: per-batch id list, refuse while the store is open, count the rest -------------

def test_changed_ids_are_appended_after_each_committed_batch(store, tmp_path, monkeypatch):
    db, ids, _ = store
    ids_file = tmp_path / "changed.txt"
    monkeypatch.setattr(scrub, "BATCH", 1)
    real = scrub.scrub_text
    calls = {"n": 0}

    def crash_on_second_row(text, rx):
        if "ready" in text:  # row 2 (batch 2): the run dies before that batch commits
            raise RuntimeError("simulated crash")
        calls["n"] += 1
        return real(text, rx)

    monkeypatch.setattr(scrub, "scrub_text", crash_on_second_row)
    with pytest.raises(RuntimeError):
        scrub.run(str(db), apply=True, changed_ids_path=str(ids_file), since=None)
    assert ids_file.read_text().split() == [str(ids[0])]  # batch 1 committed, so its id is already listed
    conn = sqlite3.connect(db)
    assert _GHP not in conn.execute("SELECT content FROM messages WHERE store_id = ?", (ids[0],)).fetchone()[0]


def test_apply_refuses_while_another_process_has_the_store_open(store, tmp_path, capsys):
    import subprocess
    import sys
    db, ids, _ = store
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import sqlite3,sys,time; c=sqlite3.connect(sys.argv[1]); c.execute('select 1 from messages').fetchone();"
         " print('open', flush=True); time.sleep(60)", str(db)],
        stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "open"
        assert holder.pid in scrub.open_holders(str(db))
        with pytest.raises(SystemExit) as exc:
            scrub.main(["--db", str(db), "--apply", "--changed-ids", str(tmp_path / "a.txt")])
        assert exc.value.code == 2 and str(holder.pid) in capsys.readouterr().err
        assert not (tmp_path / "a.txt").exists()
        assert scrub.main(["--db", str(db), "--apply", "--changed-ids", str(tmp_path / "b.txt"), "--force"]) == 0
        assert json.loads(capsys.readouterr().out)["rows_changed"] == 2
    finally:
        holder.kill()
        holder.wait()
    assert scrub.open_holders(str(db)) == []


def test_dry_run_counts_summary_nodes_and_externalized_files(store, tmp_path, capsys):
    import time
    db, ids, _ = store
    conn = sqlite3.connect(db)
    for text in (f"summary with {_GHP} inside", "plain summary"):
        conn.execute("INSERT INTO summary_nodes (session_id, depth, summary, created_at) VALUES ('s1', 0, ?, ?)",
                     (text, time.time()))
    conn.commit()
    conn.close()
    ext = tmp_path / "lcm-large-outputs"
    ext.mkdir()
    (ext / "a.json").write_text(json.dumps({"content": "out\n" + _AIZA}))
    (ext / "b.json").write_text(json.dumps({"content": "nothing"}))
    before = _digest(db)
    assert scrub.main(["--db", str(db)]) == 0
    out = capsys.readouterr().out
    report = json.loads(out)
    assert report["summary_nodes_scanned"] == 2 and report["summary_nodes_with_key_shape"] == 1
    assert report["externalized_files_scanned"] == 2 and report["externalized_files_with_key_shape"] == 1
    assert _GHP not in out and _AIZA not in out and _digest(db) == before
