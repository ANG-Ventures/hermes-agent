"""t_14d686fc: values scripts/op-cached-read served this session are masked by exact match.

The contract (hermes-home t_07e0f878): op-cached-read appends {"cache_file", "class", "ts"} to
<fleet root>/state/secret-served/<session>.jsonl; the value is in <fleet root>/secrets/op-cache/<cache_file>.
"""

import json
import logging
import os
import time

import pytest

from agent.redact import redact_sensitive_text, redact_terminal_output
from agent.redact_vault_values import redact_registered_vault_values

SID = "20261209_150000_abcdef"
CODES = ["k7Qp2xRa", "m3Vt9LzB", "p8Wn4HcD", "r2Ys6JfE", "t5Xu1KgF", "w9Zb3MhG"]


def _ss():
    from agent import secret_served
    return secret_served


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    root = tmp_path / "fleet"
    (root / "state" / "secret-served").mkdir(parents=True)
    (root / "secrets" / "op-cache").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root / "profiles" / "worker"))
    (root / "profiles" / "worker").mkdir(parents=True)
    monkeypatch.setenv("HERMES_SESSION_ID", SID)
    monkeypatch.delenv("HERMES_SESSION_KEY", raising=False)
    monkeypatch.delenv("OP_CACHE_DIR", raising=False)
    try:
        _ss().clear_served_values()
    except ImportError:
        pass
    yield root
    try:
        _ss().clear_served_values()
    except ImportError:
        pass


def _record(root, name, value):
    p = root / "secrets" / "op-cache" / name
    p.write_text(json.dumps({"ref": "op://v/i/f", "value": value, "fetched_at": time.time()}))
    os.chmod(p, 0o600)


_TICK = [0]


def _serve(root, name, cls="recovery"):
    p = root / "state" / "secret-served" / f"{SID}.jsonl"
    with open(p, "a") as f:
        f.write(json.dumps({"cache_file": name, "class": cls, "ts": int(time.time())}) + "\n")
    os.chmod(p, 0o600)
    # Force a visible mtime change even on coarse-mtime filesystems.
    _TICK[0] += 1
    st = os.stat(p)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + _TICK[0] * 1_000_000_000))


def test_backup_code_block_masked_code_by_code(fleet):
    _record(fleet, "aaa.json", "\n".join(CODES))
    _serve(fleet, "aaa.json")
    out = redact_terminal_output(f"Your codes: blah {CODES[3]} and more text after it\n", "cat notes.txt")
    assert CODES[3] not in out
    assert "Your codes: blah" in out and "more text after it" in out
    out2 = redact_sensitive_text(json.dumps({"stdout": " ".join(CODES)}))
    assert not any(c in out2 for c in CODES)


def test_printable_class_not_registered(fleet):
    _record(fleet, "user.json", "ace.gierczyk")
    _serve(fleet, "user.json", cls="printable")
    assert redact_sensitive_text("login as ace.gierczyk now") == "login as ace.gierczyk now"


def test_short_value_not_registered(fleet):
    _record(fleet, "pin.json", "48213")
    _serve(fleet, "pin.json", cls="pin")
    _record(fleet, "ans.json", "abc 12345 qw3rtyu9")  # tokens under 8 chars are never registered alone
    _serve(fleet, "ans.json")
    out = redact_sensitive_text("pin 48213 abc then 12345 then qw3rtyu9")
    assert out.startswith("pin 48213 abc then 12345 then ")
    assert "qw3rtyu9" not in out


def test_page_secret_prose_tokens_not_masked(fleet):
    # Ace 2026-12-11: a page-secret with no digits (a name, a price label, button text) must not
    # explode into per-word masks for the rest of the session. Whole-value masking still applies.
    _record(fleet, "page.json", "Alex Gierczyk")
    _serve(fleet, "page.json", cls="page-secret")
    out = redact_sensitive_text("surname Gierczyk appears")
    assert "Gierczyk" in out  # the surname alone is never a mask needle
    out2 = redact_sensitive_text("Alex Gierczyk")
    assert "Alex Gierczyk" not in out2  # the whole value is still masked when it reappears verbatim


def test_page_secret_digit_value_still_tokenized(fleet):
    # Backup codes and other digit-bearing page secrets keep per-token masking.
    _record(fleet, "code.json", "AB12CD78 EF34GH56")
    _serve(fleet, "code.json", cls="page-secret")
    out = redact_sensitive_text("code AB12CD78 here")
    assert "AB12CD78" not in out


def test_letter_only_recovery_codes_of_16_chars_still_tokenized(fleet):
    # Prism d183e8180b3c: the digit gate is scoped to page-secret only. A recovery block of letter-only
    # codes (class "recovery") still masks code by code, from 16 letters on (t_93a33a06: under 16 is a word).
    _record(fleet, "rec.json", "abcdefghabcdefgh ijklmnopijklmnop")
    _serve(fleet, "rec.json", cls="recovery")
    out = redact_sensitive_text("code abcdefghabcdefgh here")
    assert "abcdefghabcdefgh" not in out
    out2 = redact_sensitive_text("code ijklmnopijklmnop here")
    assert "ijklmnopijklmnop" not in out2


def test_list_gains_a_line_mid_session(fleet):
    _record(fleet, "one.json", "FirstSecret-1")
    _serve(fleet, "one.json")
    assert "FirstSecret-1" not in redact_sensitive_text("x FirstSecret-1 y")
    assert "Mothers-Maiden" in redact_sensitive_text("x Mothers-Maiden y")  # not served yet
    _record(fleet, "two.json", "Mothers-Maiden")
    _serve(fleet, "two.json")
    out = redact_sensitive_text("x Mothers-Maiden y FirstSecret-1")
    assert "Mothers-Maiden" not in out and "FirstSecret-1" not in out


def test_off_switch_registers_nothing(fleet):
    _record(fleet, "aaa.json", "\n".join(CODES))
    _serve(fleet, "aaa.json")
    (fleet / "state" / "secret-guard-off").write_text("")
    assert redact_sensitive_text(f"code {CODES[0]}") == f"code {CODES[0]}"
    assert _ss().served_values() == ()


def test_missing_or_unreadable_list_and_record(fleet, caplog):
    ss = _ss()
    before = dict(ss.WARNINGS)
    # no list at all
    assert redact_sensitive_text("plain tool output 12345678") == "plain tool output 12345678"
    assert ss.WARNINGS.get("list_missing", 0) == before.get("list_missing", 0) + 1
    # list names a record that does not exist, and one that is not JSON
    _serve(fleet, "gone.json")
    (fleet / "secrets" / "op-cache" / "bad.json").write_text("{not json")
    _serve(fleet, "bad.json")
    with caplog.at_level(logging.WARNING, logger="agent.secret_served"):
        assert redact_sensitive_text("still returns") == "still returns"
    assert ss.WARNINGS.get("record_unreadable", 0) >= before.get("record_unreadable", 0) + 2
    # unreadable list (a directory where the file should be)
    ss.clear_served_values()
    p = fleet / "state" / "secret-served" / f"{SID}.jsonl"
    p.unlink()
    p.mkdir()
    assert redact_sensitive_text("still returns") == "still returns"
    assert ss.WARNINGS.get("list_unreadable", 0) >= before.get("list_unreadable", 0) + 1


def test_logs_never_carry_a_value(fleet, caplog):
    _record(fleet, "aaa.json", "\n".join(CODES))
    _serve(fleet, "aaa.json")
    _serve(fleet, "missing.json")
    with caplog.at_level(logging.DEBUG, logger="agent.secret_served"):
        redact_sensitive_text("anything")
    text = caplog.text
    assert not any(c in text for c in CODES)
    assert not any(c[:3] in text for c in CODES)


def test_session_key_named_list(fleet, monkeypatch):
    # op-cached-read prefers HERMES_SESSION_KEY and replaces non [\w.-] chars with "_".
    monkeypatch.setenv("HERMES_SESSION_KEY", "agent:main:discord:123")
    _record(fleet, "k.json", "KeyNamedSecret-1")
    p = fleet / "state" / "secret-served" / "agent_main_discord_123.jsonl"
    p.write_text(json.dumps({"cache_file": "k.json", "class": "recovery", "ts": 1}) + "\n")
    assert "KeyNamedSecret-1" not in redact_sensitive_text("v KeyNamedSecret-1")


def test_refreshed_record_keeps_earlier_value_masked(fleet):
    # Prism 9b2db33e3cba: a cache record refreshed in place must not unmask what was served before.
    _record(fleet, "one.json", "FirstSecret-1")
    _serve(fleet, "one.json")
    assert "FirstSecret-1" not in redact_sensitive_text("x FirstSecret-1 y")
    _record(fleet, "one.json", "SecondSecret-2")
    _serve(fleet, "one.json")
    out = redact_sensitive_text("x FirstSecret-1 y SecondSecret-2 z")
    assert "FirstSecret-1" not in out and "SecondSecret-2" not in out


def test_removed_record_keeps_earlier_value_masked(fleet):
    # Prism 2126fb6d83f0: a list refresh never drops a value already loaded.
    _record(fleet, "gone.json", "GoneSecret-9")
    _serve(fleet, "gone.json")
    assert "GoneSecret-9" not in redact_sensitive_text("x GoneSecret-9 y")
    (fleet / "secrets" / "op-cache" / "gone.json").unlink()
    _record(fleet, "two.json", "OtherSecret-3")
    _serve(fleet, "two.json")
    out = redact_sensitive_text("x GoneSecret-9 y OtherSecret-3 z")
    assert "GoneSecret-9" not in out and "OtherSecret-3" not in out


def test_absolute_cache_path_from_routed_profile(fleet, tmp_path):
    # Prism 8c143e00f8d9: a routed profile's own OP_CACHE_DIR; the row names the absolute record path.
    other = tmp_path / "other-cache"
    other.mkdir()
    rec = other / "rt.json"
    rec.write_text(json.dumps({"ref": "op://v/i/f", "value": "RoutedSecret-7", "fetched_at": time.time()}))
    p = fleet / "state" / "secret-served" / f"{SID}.jsonl"
    with open(p, "a") as f:
        f.write(json.dumps({"cache_file": "rt.json", "cache_path": str(rec), "class": "recovery",
                            "ts": int(time.time())}) + "\n")
    assert "RoutedSecret-7" not in redact_sensitive_text("x RoutedSecret-7 y")


def _row(root, row):
    p = root / "state" / "secret-served" / f"{SID}.jsonl"
    with open(p, "a") as f:
        f.write(json.dumps(row) + "\n")
    _TICK[0] += 1
    st = os.stat(p)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + _TICK[0] * 1_000_000_000))


@pytest.mark.parametrize("fault", ["list_is_directory", "list_read_oserror", "nul_cache_path_row"])
def test_fail_keep_never_drops_loaded_values(fleet, monkeypatch, fault):
    # Prism 1b710f846949 / 607fa50290f6 / 60b8c12d6c1d: grow-only AND fail-keep. An error reading the
    # list or one bad row keeps every value already loaded; the other rows still load.
    ss = _ss()
    _record(fleet, "one.json", "FirstSecret-1")
    _serve(fleet, "one.json")
    assert "FirstSecret-1" not in redact_sensitive_text("x FirstSecret-1 y")
    (fleet / "secrets" / "op-cache" / "one.json").unlink()  # the record is gone: memory is all that is left
    _record(fleet, "two.json", "LaterSecret-2")
    p = fleet / "state" / "secret-served" / f"{SID}.jsonl"
    if fault == "list_is_directory":
        p.unlink()
        p.mkdir()
    elif fault == "list_read_oserror":
        _serve(fleet, "two.json")
        real_open = open

        def flaky(file, *a, **k):
            if str(file) == str(p):
                raise OSError("injected read failure")
            return real_open(file, *a, **k)
        monkeypatch.setattr("builtins.open", flaky)
    else:
        _row(fleet, {"cache_file": "x.json", "cache_path": "/tmp/a\u0000b", "class": "recovery", "ts": 1})
        _serve(fleet, "two.json")
    out = redact_sensitive_text("x FirstSecret-1 y LaterSecret-2 z")
    assert "FirstSecret-1" not in out
    if fault == "nul_cache_path_row":
        assert "LaterSecret-2" not in out  # one bad row never stops the others
    if fault == "list_read_oserror":
        monkeypatch.setattr("builtins.open", real_open)
        _record(fleet, "two.json", "LaterSecret-2")
        out = redact_sensitive_text("x FirstSecret-1 y LaterSecret-2 z")  # retried on the next call
        assert "FirstSecret-1" not in out and "LaterSecret-2" not in out
    assert ss.WARNINGS


def test_filename_only_row_tries_routed_profile_cache_dir(fleet, tmp_path, monkeypatch):
    # Prism 8c143e00f8d9 (best effort until the writer carries cache_path): a bound profile scope's
    # OP_CACHE_DIR is tried before the launch one.
    from agent.secret_scope import reset_secret_scope, set_secret_scope
    routed = tmp_path / "routed-cache"
    routed.mkdir()
    (routed / "code.json").write_text(json.dumps({"ref": "op://v/i/f", "value": "RoutedSecret-7"}))
    _serve(fleet, "code.json")
    tok = set_secret_scope({"OP_CACHE_DIR": str(routed)})
    try:
        assert "RoutedSecret-7" not in redact_sensitive_text("code RoutedSecret-7")
    finally:
        reset_secret_scope(tok)


def test_ledger_read_failure_logs_once_per_kind(fleet, caplog):
    # Apollo send-back / Prism acc9ae1677ba: a persistent ledger read failure must not make every redactor
    # call (including the one formatting the warning) log again. Each kind logs at most once per process.
    ss = _ss()
    p = fleet / "state" / "secret-served" / f"{SID}.jsonl"
    p.mkdir()
    before = ss.WARNINGS.get("list_unreadable", 0)
    with caplog.at_level(logging.DEBUG, logger="agent.secret_served"):
        for _ in range(1000):
            assert redact_sensitive_text("still returns") == "still returns"
    recs = [r for r in caplog.records if r.name == "agent.secret_served"]
    assert len(recs) == 1, [r.getMessage() for r in recs]
    assert ss.WARNINGS.get("list_unreadable", 0) >= before + 1000  # the counter keeps counting silently


def test_json_escaped_value_masked_in_terminal_output(fleet):
    # Apollo send-back / Prism 9e534fc8d623, 6f23aee92e80: a value as it appears inside JSON text.
    _record(fleet, "q.json", 'north"gate')
    _serve(fleet, "q.json")
    out = redact_terminal_output(json.dumps({"stdout": 'north"gate'}), "cat result.json")
    assert "north" not in json.loads(out)["stdout"]
    _record(fleet, "u.json", "caf\u00e9-kodeword")
    _serve(fleet, "u.json")
    out = redact_terminal_output(json.dumps({"stdout": "caf\u00e9-kodeword"}), "cat result.json")
    assert "kodeword" not in json.loads(out)["stdout"]


def test_deeply_nested_row_is_skipped_and_known_values_kept(fleet):
    # Apollo send-back / Prism 4e4a5be285c5: RecursionError on one row is a bad row, not a lost session.
    _record(fleet, "one.json", "FirstSecret-1")
    _serve(fleet, "one.json")
    assert "FirstSecret-1" not in redact_sensitive_text("x FirstSecret-1 y")
    (fleet / "secrets" / "op-cache" / "one.json").unlink()
    p = fleet / "state" / "secret-served" / f"{SID}.jsonl"
    with open(p, "a") as f:
        f.write("[" * 200000 + "]" * 200000 + "\n")
    _record(fleet, "two.json", "LaterSecret-2")
    _serve(fleet, "two.json")
    out = redact_sensitive_text("x FirstSecret-1 y LaterSecret-2 z")
    assert "FirstSecret-1" not in out and "LaterSecret-2" not in out


def test_sessions_without_a_list_take_no_slot(fleet, monkeypatch):
    # Apollo send-back / Prism d4ca81a1f4d8: many list-less sessions must not evict the one holding values.
    ss = _ss()
    _record(fleet, "one.json", "FirstSecret-1")
    _serve(fleet, "one.json")
    assert "FirstSecret-1" not in redact_sensitive_text("x FirstSecret-1 y")
    (fleet / "secrets" / "op-cache" / "one.json").unlink()  # memory is all that is left
    for i in range(ss._MAX_SESSIONS + 50):
        monkeypatch.setenv("HERMES_SESSION_ID", f"other_{i}")
        redact_sensitive_text("x FirstSecret-1 y")
    assert len(ss._SESSIONS) == 1
    monkeypatch.setenv("HERMES_SESSION_ID", SID)
    assert "FirstSecret-1" not in redact_sensitive_text("x FirstSecret-1 y")


def test_eviction_never_drops_the_current_session(fleet, monkeypatch):
    ss = _ss()
    monkeypatch.setattr(ss, "_MAX_SESSIONS", 2)
    for i in range(3):
        sid = f"s{i}"
        p = fleet / "state" / "secret-served" / f"{sid}.jsonl"
        _record(fleet, f"{sid}.json", f"SessSecret-{i}")
        p.write_text(json.dumps({"cache_file": f"{sid}.json", "class": "recovery", "ts": 1}) + "\n")
        monkeypatch.setenv("HERMES_SESSION_ID", sid)
        assert f"SessSecret-{i}" not in redact_sensitive_text(f"x SessSecret-{i} y")
    assert len(ss._SESSIONS) == 2
    assert any(k.endswith("s2.jsonl") for k in ss._SESSIONS)


def test_notes_tokens_never_masked_on_any_path_but_the_whole_note_is(fleet):
    """t_0c30bfb4: a served ``notes`` value's whitespace tokens are ordinary words. They reached the general
    exact pass (replies sent to the platform, every tool result) and masked words like a brand name for the
    rest of the session. Only the whole note and each full line are mask forms, on every path."""
    note = "alpha-brand tablets changes living room"
    # A capitalised word plus digits is a word too, not a code (operator ruling on #893).
    words = ("Windows11", "macOS15", "iPhone16", "Bedroom2", "Level3")
    _record(fleet, "note.json", note + "\nwall tablet on " + " ".join(words) + " here")
    _serve(fleet, "note.json", cls="notes")
    reply = "The alpha-brand app changes the tablets in the living room."
    assert redact_sensitive_text(reply) == reply  # outbound reply / general exact pass
    tool = "lights: alpha-brand tablets\nscene changes\n"
    assert redact_terminal_output(tool, "ha list") == tool  # model-facing tool result
    ss = _ss()
    home = str(fleet / "profiles" / "worker")
    assert ss.redact_served_in_stored(reply, SID, home) == reply
    for w in words:
        text = f"Update {w} first."
        assert redact_sensitive_text(text) == text
        assert redact_terminal_output(text + "\n", "cat x") == text + "\n"
        assert ss.redact_served_in_stored(text, SID, home) == text
    for word in ("alpha-brand", "tablets", "changes") + words:
        assert word not in ss.served_values()
    assert ss.MASK in redact_sensitive_text(f"note: {note}")
    assert note not in redact_terminal_output(f"note: {note}\n", "cat note")


def test_notes_codes_stay_masked_on_their_own(fleet):
    """Prism 97f116dfe0c6: a note can hold backup codes. A code-shaped token stays a mask form on its own;
    the note's words, model numbers, dates and addresses do not (t_0c30bfb4)."""
    _record(fleet, "codes.json", "Backup codes: k7Qp2xRa m3Vt9LzB 482139075 a1b2c-3d4e5\n"
                                  "Hub BT-B10 set 2026-12-10 at 192.168.1.25, ok")
    _serve(fleet, "codes.json", cls="notes")
    for code in ("k7Qp2xRa", "m3Vt9LzB", "482139075", "a1b2c-3d4e5"):
        assert code not in redact_sensitive_text(f"use {code} now")  # outbound reply / general exact pass
        assert code not in redact_terminal_output(f"code: {code}\n", "cat x")  # model-facing tool result
    plain = "Backup the hub BT-B10 on 2026-12-10 at 192.168.1.25, then the codes."
    assert redact_sensitive_text(plain) == plain
    assert redact_terminal_output(plain + "\n", "cat x") == plain + "\n"
    out = _ss().redact_served_in_stored("code m3Vt9LzB", SID, str(fleet / "profiles" / "worker"))
    assert "m3Vt9LzB" not in out


def test_notes_grouped_numeric_codes_masked_but_timestamps_never(fleet):
    """Prism f3464d0550d0: hyphen-joined digit groups in a note are codes and stay masked on their own.
    Prism 1dba6ce8cd3c: a date or ISO timestamp in a note is not a code, on any path (t_0c30bfb4)."""
    _record(fleet, "grouped.json", "Backup codes: 8246-1953 3762-5481\n"
                                    "Last used 2026-12-10T22:41:00Z on 2026-12-10, before 12-10-2026")
    _serve(fleet, "grouped.json", cls="notes")
    home = str(fleet / "profiles" / "worker")
    for code in ("8246-1953", "3762-5481"):
        assert code not in redact_terminal_output(f"Selected code: {code}\n", "cat result")
        assert code not in redact_sensitive_text(f"use {code} now")
        assert code not in _ss().redact_served_in_stored(f"code {code}", SID, home)
    plain = "Synced at 2026-12-10T22:41:00Z (2026-12-10, 12-10-2026)."
    assert redact_sensitive_text(plain) == plain
    assert redact_terminal_output(plain + "\n", "date") == plain + "\n"
    assert _ss().redact_served_in_stored(plain, SID, home) == plain


def test_notes_grouped_codes_with_a_dates_widths_but_no_possible_date_stay_masked(fleet):
    """Prism f3464d0550d0 (carried): ``8246-19-53`` has a date's digit widths and is not a date (month 19,
    day 53), so it is a code; a real date beside it is still never a mask form."""
    _record(fleet, "g422.json", "Backup code: 8246-19-53 and 53-19-8246\nRenewed 2026-12-10, 31-12-2026, 12-31-2026")
    _serve(fleet, "g422.json", cls="notes")
    home = str(fleet / "profiles" / "worker")
    for code in ("8246-19-53", "53-19-8246"):
        assert code not in redact_terminal_output(f"Selected code: {code}\n", "cat result")
        assert code not in redact_sensitive_text(f"use {code} now")
        assert code not in _ss().redact_served_in_stored(f"Use {code}", SID, home)
    plain = "Renewal dates 2026-12-10, 31-12-2026 and 12-31-2026."
    assert redact_sensitive_text(plain) == plain
    assert _ss().redact_served_in_stored(plain, SID, home) == plain


# ── t_c1db3ed9: free text of any class that is not a token class (``unknown`` first) ─────────────────────

_PROSE_NOTE = ("Old login was revoked on the media box, the new one printed and rotated; it holds the earlier answers.\n"
               "Status DEAD since 2026-11-15, replaced 2026-12-07 on ACE-AI. Backup codes k7Qp2xRa and 8246-1953 apply.")
_PROSE_WORDS = ("revoked", "printed", "rotated;", "rotated", "answers.", "answers", "earlier", "Status",
                "2026-11-15,", "2026-12-07", "ACE-AI.", "ACE-AI", "replaced", "Backup")


@pytest.mark.parametrize("cls", ["unknown", "card", "a-class-this-build-never-heard-of", ""])
def test_free_text_of_a_non_token_class_never_masks_its_words(fleet, cls):
    """Measured 2026-12-23: two prose fields (a rotation note, a status line) were served with class ``unknown``
    and each of their 6+ char words became a mask for the session: ordinary nouns and verbs, a host name, a
    date. Only the whole value, each line and the code-shaped tokens are mask forms, on every path."""
    _record(fleet, "prose.json", _PROSE_NOTE)
    _serve(fleet, "prose.json", cls=cls)
    ss = _ss()
    home = str(fleet / "profiles" / "worker")
    reply = ("Two answers, both checked just now. The label was printed and rotated on ACE-AI; "
             "see Closeout (2026-12-07). Status: the old one was revoked earlier and replaced. Backup is fine.")
    assert redact_sensitive_text(reply) == reply                      # outbound reply / general exact pass
    assert redact_terminal_output(reply + "\n", "cat x") == reply + "\n"  # model-facing tool result
    assert ss.redact_served_in_stored(reply, SID, home) == reply      # stored assistant row
    for word in _PROSE_WORDS:
        assert word not in ss.served_values()
    # the codes inside it are still masked on their own, the lines and the whole value too
    for code in ("k7Qp2xRa", "8246-1953"):
        assert code not in redact_sensitive_text(f"use {code} now")
        assert code not in redact_terminal_output(f"code: {code}\n", "cat x")
        assert code not in ss.redact_served_in_stored(f"code {code}", SID, home)
    first = _PROSE_NOTE.splitlines()[0]
    assert first not in redact_sensitive_text(f"it says: {first}")
    assert ss.MASK in redact_terminal_output(f"note: {_PROSE_NOTE}\n", "cat note")


@pytest.mark.parametrize("cls", ["unknown", "card", "a-class-this-build-never-heard-of"])
def test_one_token_value_of_a_non_token_class_is_still_masked_whole(fleet, cls):
    """A field nobody classed usually holds one token (an app key, an account number): it is its own whole
    value and stays masked."""
    for name, value in (("key.json", "sk-live-zzTOKENzz-0123456789"), ("mixed.json", "hunter2hunter")):
        _record(fleet, name, value)
        _serve(fleet, name, cls=cls)
        assert value not in redact_sensitive_text(f"it is {value} here")
        assert value not in redact_terminal_output(f"value: {value}\n", "cat x")
        assert value not in _ss().redact_served_in_stored(f"it is {value}", SID, str(fleet / "profiles" / "worker"))


@pytest.mark.parametrize("cls", ["password", "credential", "recovery", "identity", "pin", "key", "otp"])
def test_token_classes_still_mask_token_by_token(fleet, cls):
    """The vault's token classes keep the per-token forms: every token of such a value is the secret
    (a letter-only code block, a passphrase), so the free-text rule must not reach them."""
    _record(fleet, "tok.json", "abcdefghabcdefgh ijklmnopijklmnop")
    _serve(fleet, "tok.json", cls=cls)
    assert "abcdefghabcdefgh" not in redact_sensitive_text("code abcdefghabcdefgh here")
    assert "ijklmnopijklmnop" not in redact_terminal_output("code ijklmnopijklmnop here\n", "cat x")


@pytest.mark.parametrize("cls", ["unknown", "notes"])
def test_free_text_version_string_is_not_masked_without_its_full_stop(fleet, cls):
    """Prism 74a27b099fc6: a token is registered as written only. ``v1.2.30.`` ends a sentence in the served
    text; a later bare ``v1.2.30`` is an ordinary version string and stays."""
    _record(fleet, "ver.json", "Installed v1.2.30.")
    _serve(fleet, "ver.json", cls=cls)
    home = str(fleet / "profiles" / "worker")
    plain = "Use v1.2.30 next"
    assert redact_sensitive_text(plain) == plain
    assert redact_terminal_output(plain + "\n", "cat x") == plain + "\n"
    assert _ss().redact_served_in_stored(plain, SID, home) == plain
    assert "v1.2.30" not in _ss().served_values()


@pytest.mark.parametrize("cls", ["unknown", "notes"])
def test_free_text_fixed_width_hex_recovery_code_is_masked(fleet, cls):
    """Prism e760bde5920a: ``bcdef-83925`` has two letter/digit runs, so the run rule missed it. Equal-width
    hex groups of 4+ chars holding a digit and a letter are a recovery code; nothing wider is."""
    _record(fleet, "hex.json", "Backup code: bcdef-83925\nSecond 4f2a-9c1e-77b0 on spark-e047, msa2-1, dead-beef, WF-7820 and abc-1234 fine")
    _serve(fleet, "hex.json", cls=cls)
    ss = _ss()
    home = str(fleet / "profiles" / "worker")
    for code in ("bcdef-83925", "4f2a-9c1e-77b0"):
        assert redact_sensitive_text(f"Use {code} now") == f"Use {ss.MASK} now"
        assert code not in redact_terminal_output(f"code: {code}\n", "cat x")
        assert ss.redact_served_in_stored(f"Use {code} now", SID, home) == f"Use {ss.MASK} now"
    plain = "Hosts spark-e047 and msa2-1, word dead-beef, model WF-7820, part abc-1234, Second Backup."
    assert redact_sensitive_text(plain) == plain
    assert ss.redact_served_in_stored(plain, SID, home) == plain


@pytest.mark.parametrize("tok, code", [
    ("bcdef-83925", True), ("4f2a-9c1e-77b0", True), ("ABCD-12EF", True), ("(bcdef-83925).", True),
    ("spark-e047", False), ("msa2-1", False), ("dead-beef", False), ("abc-1234", False), ("abcd-12345", False),
    ("WF-7820", False), ("2026-12-10", False), ("deadbeef1234", False), ("ace-ai", False)])
def test_code_token_hex_group_shape_is_narrow(tok, code):
    assert _ss()._code_token(tok) is code


# ── t_93a33a06: the shape floor. Ordinary text is never a mask form, whatever class it was served under ──

_FLOOR_CLASSES = ["password", "page-secret", "unknown"]
_ORDINARY = [
    ("word", "tulip"), ("word", "Hunterhunter"), ("word", "ABCDEFGHIJKLMNO"),
    ("number", "482139"), ("number", "20261209"),
    ("money", "$1,234.56"), ("money", "1234567.89"), ("money", "12,500 USD"),
    ("date", "2026-12-10"), ("date", "12/10/2026"), ("date", "09/2031"), ("date", "December 2026"),
    ("date", "2026-12-10T22:41:00Z"), ("date", "2026-12-10T22:41"), ("date", "2026-12-10T22:41:00.123456-08:00"),
    ("date", "2026-12-10T224100+0000"),
    ("percent", "12.34567%"),
    ("phone", "(805) 555-0142"), ("phone", "+1 805-555-0142"), ("phone", "8055550142"), ("phone", "+18055550142"),
    ("phone", "+44 20 7946 0958"), ("phone", "+44 (0)20-7946.0958"), ("phone", "+442079460958"),
    ("email", "someone@example.com"),
    ("url", "https://example.com/account/settings"), ("url", "https://example.com/help/reset-your-password-here"),
    ("short", "ab12c-7"),
]


def _all_paths(root, text):
    """``text`` after each pass that masks served values: reply / tool result / stored row / log line."""
    home = str(root / "profiles" / "worker")
    return (_ss().redact_served_values(text), redact_registered_vault_values(text),
            _ss().redact_served_in_stored(text, SID, home), _ss().redact_served_in_log(text, (SID,), home))


@pytest.mark.parametrize("cls", _FLOOR_CLASSES)
@pytest.mark.parametrize("shape, value", _ORDINARY)
def test_ordinary_value_is_never_masked(fleet, cls, shape, value):
    _record(fleet, "v.json", value)
    _serve(fleet, "v.json", cls=cls)
    text = f"it is {value} here"
    assert set(_all_paths(fleet, text)) == {text}
    assert _ss()._ordinary_shape(value) == shape


# All made up.
_SECRETS = ["vQ7-mZp2!xRt9_LkW4sB8", "4242424242424242", "9f8e7d6c5b4a39281706f5e4d3c2b1a0", "JBSWY3DPEHPK3PXPJBSWY3DP",
            "a7f2-9kd4-x3m8", "123456789", "0123456789",
            "https://example.com/s/9f8e7d6c5b4a39281706", "https://example.com/reset?code=ab12",
            "https://demo:Ab3dE5gH@example.test/dashboard", "https://demo:Ab3dE5gH@example.test"]


@pytest.mark.parametrize("cls", _FLOOR_CLASSES)
@pytest.mark.parametrize("value", _SECRETS)
def test_secret_shaped_value_is_still_masked(fleet, cls, value):
    """A link that carries a token (a query, or a mixed path segment of 16+) is masked whole."""
    _record(fleet, "v.json", value)
    _serve(fleet, "v.json", cls=cls)
    assert set(_all_paths(fleet, f"it is {value} here")) == {f"it is {_ss().MASK} here"}


@pytest.mark.parametrize("cls", _FLOOR_CLASSES)
@pytest.mark.parametrize("value", ["(805)555 0142", "+1(805)555 0142", "(805)555 0142\n$1,234.56 USD", "12.34567 %"])
def test_pieces_of_an_ordinary_line_are_never_masked(fleet, cls, value):
    """``12.34567`` has no ordinary shape of its own; it is no mask form when its whole line is a percentage."""
    _record(fleet, "v.json", value)
    _serve(fleet, "v.json", cls=cls)
    text = f"call {value.splitlines()[0]} now"
    assert set(_all_paths(fleet, text)) == {text}


@pytest.mark.parametrize("cls", _FLOOR_CLASSES)
@pytest.mark.parametrize("line", ["2026-12-10T22:41:00Z k7Qp2xRa", "2026-12-10T k7Qp2xRa", "2026-12-10Tk7Qp2xRa"])
def test_secret_after_a_timestamp_is_still_masked(fleet, cls, line):
    """Prism c0b2b8d71155: a date with other text after it is not a date, so what follows it is still a form."""
    _record(fleet, "v.json", line)
    _serve(fleet, "v.json", cls=cls)
    secret = line.split()[-1]
    assert set(_all_paths(fleet, f"use {secret} now")) == {f"use {_ss().MASK} now"}


@pytest.mark.parametrize("cls", _FLOOR_CLASSES)
@pytest.mark.parametrize("value", ["2026-12-10T22:41:00-987654321", "2026-12-10T22:41:00/987654321"])
def test_digits_after_a_timestamp_are_not_its_fraction(fleet, cls, value):
    """Prism fc353997ba50: only a literal dot starts fractional seconds."""
    _record(fleet, "v.json", value)
    _serve(fleet, "v.json", cls=cls)
    assert set(_all_paths(fleet, f"it is {value} here")) == {f"it is {_ss().MASK} here"}


@pytest.mark.parametrize("cls", _FLOOR_CLASSES)
@pytest.mark.parametrize("value", ["(805)555 0142\n$1,234.56 USD", "(805)555 0142\n\n  $1,234.56 USD\n"])
def test_block_of_ordinary_lines_is_never_masked(fleet, cls, value):
    _record(fleet, "v.json", value)
    _serve(fleet, "v.json", cls=cls)
    for text in (f"it is {value} here", json.dumps({"v": value})):
        assert set(_all_paths(fleet, text)) == {text}


def test_block_with_one_secret_line_is_still_masked_whole(fleet):
    _record(fleet, "v.json", "(805)555 0142\nk7Qp2xRa")
    _serve(fleet, "v.json", cls="password")
    assert set(_all_paths(fleet, "is (805)555 0142\nk7Qp2xRa here")) == {f"is {_ss().MASK} here"}


def test_plus_number_outside_8_to_15_digits_is_no_phone():
    assert _ss()._ordinary_shape("+4242 4242 4242 4242") == ""
    assert _ss()._ordinary_shape("442079460958") == ""  # bare digits are not relaxed


def test_block_of_short_codes_is_still_masked_whole(fleet):
    _record(fleet, "v.json", "k7Q-p2\nm3V-t9")
    _serve(fleet, "v.json", cls="recovery")
    assert set(_all_paths(fleet, "is k7Q-p2\nm3V-t9 here")) == {f"is {_ss().MASK} here"}


def test_secret_token_beside_an_ordinary_line_is_still_masked(fleet):
    _record(fleet, "v.json", "(805)555 0142\ncode k7Qp2xRa")
    _serve(fleet, "v.json", cls="password")
    assert set(_all_paths(fleet, "is k7Qp2xRa here")) == {f"is {_ss().MASK} here"}


def test_short_form_masks_only_as_its_own_token(fleet):
    _record(fleet, "v.json", "k7Qp2xRa")
    _serve(fleet, "v.json", cls="password")
    for text in ("id xk7Qp2xRa9", "file /tmp/k7Qp2xRa/log", "job run-k7Qp2xRa-3", "name a_k7Qp2xRa"):
        assert set(_all_paths(fleet, text)) == {text}
    for text in ("pw=k7Qp2xRa", '{"pw":"k7Qp2xRa"}', "is k7Qp2xRa.", "u:k7Qp2xRa@host", "a\\nk7Qp2xRa\\n"):
        assert set(_all_paths(fleet, text)) == {text.replace("k7Qp2xRa", _ss().MASK)}


@pytest.mark.parametrize("around", ["\u00ab%s\u00bb", "a\n%s\n", "a\t%s\t", 'a"%s"'])
def test_short_form_beside_a_json_escape_is_masked(fleet, around):
    """Prism 9984ed033b25: the b of ``\\u00ab`` ends an escape, it is no letter before the value. The tool-result
    pass may rewrite the escapes, so only the secret is compared."""
    _record(fleet, "v.json", "k7Qp2xRa")
    _serve(fleet, "v.json", cls="password")
    for out in _all_paths(fleet, json.dumps({"pw": around % "k7Qp2xRa"})):
        assert "k7Qp2xRa" not in out and _ss().MASK in out


def test_long_form_masks_inside_a_longer_string(fleet):
    _record(fleet, "v.json", _SECRETS[2])
    _serve(fleet, "v.json", cls="key")
    assert _SECRETS[2] not in _ss().redact_served_values(f"pre{_SECRETS[2]}post")


def test_floor_counts_and_logs_class_and_shape_only(fleet, caplog):
    before = _ss().WARNINGS.get("shape_floor", 0)
    for name, value, cls in (("a.json", "tulip", "password"), ("b.json", "8055550142", "page-secret")):
        _record(fleet, name, value)
        _serve(fleet, name, cls=cls)
    with caplog.at_level(logging.DEBUG, logger="agent.secret_served"):
        _ss().served_values()
    assert _ss().WARNINGS["shape_floor"] == before + 2
    assert "shape_floor skipped page-secret/phone=1, password/word=1" in caplog.text
    assert "tulip" not in caplog.text and "8055550142" not in caplog.text
