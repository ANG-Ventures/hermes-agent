"""t_a8b33652: ``linear-secrets`` (local triage, no value printed) and ``linear-release-secret`` (hash-bound release).

The secret redactor refuses card text that only looks like a credential. The operator may release ONE exact text;
an edit voids it, and a text holding a known secret value is refused at the release and again at the send. What is known
(ruling R1) is what the vault's own policy calls a secret, the same in every process, not what a session was served.
Offline: Linear is W1's recorded fake. Every value here is made up.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import agent.redact as redact
from agent import redact_vault_values, secret_served as ss
from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_intake as kli
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_secret_release as sr
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_cli_recovery import RecoveryLinear
from tests.hermes_cli.test_kanban_linear_native_intake import NATIVE, _native
from tests.hermes_cli.test_kanban_linear_real_board import APPROVED, FAKE_SECRET, _board, _dump, _ops
from tests.hermes_cli.test_kanban_linear_transport import NS, ORG, PERSON, TEAM
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

REAL = f'{{approved_ref: "{APPROVED}"}}'
BODY = f"Example key in the docs: {FAKE_SECRET}."          # pattern match only: no store holds it
OPAQUE = "TestOnlyOpaqueValue77"                           # made up: no pattern matches it, only a store knows it
SERVED = "Kd7Qx2mP9tLw4"                                   # made up: only a served list names it
LABEL = "Kestrel7Display"                                  # made up: served too, but the vault calls it no secret
WHY = "documentation example, not a live key"
MUTATING = {"IssueCreate", "IssueUpdate", "CommentCreate", "AttachmentCreate"}


@pytest.fixture
def board(tmp_path, monkeypatch, all_assignees_spawnable):
    """A real_text board not yet enrolled, an empty op cache, the operator token presented."""
    for var in ("HERMES_SESSION_ID", "HERMES_SESSION_KEY", "OP_CACHE_DIR"):
        monkeypatch.delenv(var, raising=False)
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, real_text=REAL).close()
    (kb.kanban_home() / "config" / "secret-classes.json").write_text(
        json.dumps({"never_print_names": {"password": "password"}}), encoding="utf-8")
    kb.operator_token_path().parent.mkdir(parents=True, exist_ok=True)
    kb.operator_token_path().write_text("operator-token-synthetic", encoding="utf-8")
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, "operator-token-synthetic")
    monkeypatch.setattr(redact, "known_needles", ss.known_needles)           # the real stores, not conftest's
    monkeypatch.setattr(ss, "_STORES_FILES_S", 0.0)
    ss.clear_served_values()
    yield fake
    ss.clear_served_values()


def _card(title="Build box deploy", body=BODY, **kw) -> str:
    with contextlib.closing(kb.connect()) as conn:
        return kb.create_task(conn, title=title, body=body, **kw)


def _comment(card, body, author="lane-a") -> int:
    with contextlib.closing(kb.connect()) as conn:
        return kb.add_comment(conn, card, author, body)


def _edit(card, **fields) -> None:
    with contextlib.closing(kb.connect()) as conn:
        kb.edit_task(conn, card, **fields)


def _release(card, field="body", reason=WHY) -> dict:
    return cli("linear-release-secret", card, "--field", field, "--reason", reason)


def _state(card) -> str:
    with contextlib.closing(kb.connect()) as conn:
        return lo.card_state(conn, card)


def _refused(card, field="body", code=lt.SECRET_PATTERN) -> str:
    return f"pending {card}: card {card}: egress:{code}:{field}"


def _plant(kind, key, field, text) -> None:
    """A row of ``kanban_linear_out_secret`` as the old rule wrote it."""
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute(lo.SECRET_SCHEMA)
        conn.execute("INSERT INTO kanban_linear_out_secret VALUES (?, ?, ?, ?)", (kind, key, field, lo.text_hash(text)))


def _hashes(table) -> set:
    with contextlib.closing(kb.connect()) as conn:
        return {r[0] for r in conn.execute(f"SELECT hash FROM {table}")} if sr._has(conn, table) else set()


_N = [0]


def _vault(value, field="password") -> str:
    """An op-cache record holding ``value``; the file name."""
    _N[0] += 1
    name = f"{_N[0]:064x}.json"
    (kb.kanban_home() / "secrets" / "op-cache" / name).write_text(
        json.dumps({"ref": f"op://v/item/{field}", "value": value}), encoding="utf-8")
    return name


def _serve(value, session, cls="credential") -> str:
    """``value`` was served to ``session`` by op-cached-read as a ``cls`` value; its record's name (a field the class
    table does not name, so only the served list says what it is)."""
    ledger, name = kb.kanban_home() / "state" / "secret-served" / f"{session}.jsonl", _vault(value, field="server")
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"cache_file": name, "class": cls}) + "\n")
    return name


def _taken_in(fake, text) -> str:
    """A person's Linear issue with the description ``text``, taken in and confirmed; the card."""
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + f'        intake_creators: ["{PERSON}"]\n        intake_scope: dedicated-team\n')
    _native(fake, title="Wall screen", description=text)
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    with contextlib.closing(kb.connect()) as conn:
        (card,) = [r[0] for r in conn.execute("SELECT id FROM tasks")]
    return card


def _no_part_of(secret, *steps, size=5) -> bool:
    out = "".join(s["stdout"] + s["stderr"] for s in steps)
    return not any(secret[i:i + size] in out for i in range(len(secret) - size + 1))


# --- 1. triage ------------------------------------------------------------------------------------------------------

def test_triage_lists_the_cohort_of_a_never_enrolled_board_and_prints_no_part_of_the_value(board):
    card = _card(title=f"rotate {FAKE_SECRET}")
    clean = _card(title="Clean card", body="Nothing to hide here.")
    comment = _comment(clean, f"DB_PASSWORD={FAKE_SECRET[4:]}")
    author = _comment(clean, "fine", author=FAKE_SECRET)
    done = _card(title="Finished", body=BODY)
    with contextlib.closing(kb.connect()) as conn:
        kb.complete_task(conn, done, summary="done")
        before = _dump(conn)
    step, plain = cli("linear-secrets", "--json"), cli("linear-secrets")
    assert step["exit"] == 0 and plain["exit"] == 0, (step, plain)
    got = json.loads(step["stdout"])
    assert {(t["card"], t["field"]) for t in got["texts"]} == {
        (card, "title"), (card, "body"), (clean, f"comment:{comment}"), (clean, f"author:{author}")}   # not ``done``
    by = {t["field"]: t for t in got["texts"]}
    assert by["body"]["length"] == len(BODY) and by["body"]["rules"] == ["vendor_key"]
    assert by[f"comment:{comment}"]["rules"] == ["assignment"]
    assert all(t["state"] == "refused" for t in got["texts"]) and got["refused"] == 4 and got["released"] == 0
    assert all(t["known"] == [] and t["releasable"] is True for t in got["texts"])
    assert f"{card} body rules=vendor_key known=- length={len(BODY)} refused releasable=yes" in plain["stdout"], plain
    assert _no_part_of(FAKE_SECRET, step, plain) and "Example key" not in step["stdout"] + plain["stdout"]
    with contextlib.closing(kb.connect()) as conn:
        assert _dump(conn) == before and lo.linear_settings(conn) is None
    assert board.requests == []                                              # local: no network


def test_triage_names_a_known_value_and_a_released_text(board):
    card = _card()
    known = _card(title="Known", body=f"the box password is {OPAQUE}")
    _vault(OPAQUE)
    assert _release(card)["exit"] == 0
    got = json.loads(cli("linear-secrets", "--json")["stdout"])
    assert {(t["card"], t["state"], *t["rules"], *t["known"], t["releasable"]) for t in got["texts"]} == {
        (card, "released", "vendor_key", True), (known, "refused", "password", False)}
    assert (got["released"], got["refused"]) == (1, 1)
    assert f"{known} body rules=- known=password length=" in cli("linear-secrets")["stdout"]


_TRIAGE = """import json, sys
from tests.hermes_cli.test_kanban_linear_w5 import cli
from agent.redact import redact_for_egress
print(json.dumps([cli("linear-secrets", "--json"), redact_for_egress(sys.argv[1]) != sys.argv[1]]))"""


def test_two_processes_with_different_sessions_print_the_same_list(board):
    """R1 rule 4: the operator's shell (served a username) and the sync cron (no session) answer alike."""
    label = _card(title="Label", body=f"the wall screen is {LABEL}")          # not a secret: in neither list
    both, known = _card(body=f"{BODY} on {LABEL}"), _card(title="Known", body=f"it is {SERVED}")
    _serve(LABEL, "s-shell", cls="unknown")
    _serve(SERVED, "s-elsewhere", cls="password")
    out, root = [], Path(__file__).parents[2]
    for session in ({"HERMES_SESSION_ID": "s-shell"}, {}):
        run = subprocess.run([sys.executable, "-c", _TRIAGE, f"see {LABEL}"], capture_output=True, text=True, cwd=root,
                             env={**os.environ, "PYTHONPATH": str(root), **session}, timeout=120)
        assert run.returncode == 0, run.stderr
        out.append(json.loads(run.stdout.splitlines()[-1]))
    (shell, shell_masks), (cron, cron_masks) = out
    assert (shell_masks, cron_masks) == (True, False)                        # the live masks do differ
    assert shell == cron and shell["exit"] == 0, out
    got = json.loads(shell["stdout"])["texts"]
    assert {(t["card"], *t["rules"], *t["known"], t["releasable"]) for t in got} == {
        (both, "vendor_key", True), (known, "password", False)} and label not in shell["stdout"]


def test_triage_judges_a_card_from_linear_on_the_text_sync_judges(board):
    """Stored, each line is quoted on its own, so a value of two lines shows only in the text that leaves."""
    value = "amber\nlantern"
    text = f"it is {value}"
    card = _taken_in(board, text)
    _serve(value, "s-a", cls="page-secret")
    with contextlib.closing(kb.connect()) as conn:
        stored = kb.get_task(conn, card).body
    assert redact.known_secret_classes(stored) == () and redact.known_secret_classes(text) == ("page-secret",)
    (got,) = json.loads(cli("linear-secrets", "--json")["stdout"])["texts"]
    assert got == {"card": card, "field": "body", "rules": [], "known": ["page-secret"], "length": len(text),
                   "state": "refused", "releasable": False} and not _hashes(sr.KNOWN_TABLE)
    assert cli("linear-unenrol", "--name", card)["exit"] == 0                # the receipt outlives the enrollment
    assert json.loads(cli("linear-secrets", "--json")["stdout"])["texts"] == [got]


def test_triage_says_when_the_stores_cannot_be_read(board):
    _card()
    (kb.kanban_home() / "config" / "secret-classes.json").unlink()
    step = cli("linear-secrets")
    assert step["exit"] == 2 and "linear_secret_store_unreadable" in step["stderr"], step


@pytest.mark.parametrize("text", [
    BODY, "eyJ" + "a" * 30 + "." + "b" * 20, "Authorization: Bearer " + "q1W2" * 8, "x-api-key: abcdef",
    "Bearer " + "q1W2" * 8, "postgres://u:pw123@db/x", "https://" + "tok3n" * 4 + "@github.com/x",     "ssn 123-45-6789", "-----" + "BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----", "12345678:" + "Ab3" * 12,
    "API_KEY=" + "Ab3" * 8, "password: hunter2", '{"token": "' + "Ab3" * 8 + '"}', "a=1&token=zzz",
    '{\n "ssn": [\n  123456789\n ]\n}', "Nothing here.", "a plain list: 1, 2, 3"])
def test_a_rule_is_named_exactly_when_the_redactor_changes_the_text(text):
    """But for the harmless shapes and phone numbers it spares: tests/agent/test_redact_egress_decision.py."""
    assert bool(redact.egress_rules(text)) == (redact.redact_for_egress(text) != text)


@pytest.mark.parametrize("text", [
    f'{{\n "{LABEL}": 1,\n "ssn": [\n  123456789\n ]\n}}', f'{{"ssn": "{LABEL}"}}', f"API_KEY={LABEL}", f"see {LABEL}",
    BODY])
def test_the_pattern_rules_do_not_depend_on_what_the_session_was_served(board, monkeypatch, text):
    before = redact.egress_rules(text)
    _serve(LABEL, "s-here", cls="unknown")
    monkeypatch.setenv("HERMES_SESSION_ID", "s-here")
    assert redact.redact_for_egress(f"see {LABEL}") != f"see {LABEL}"         # every other caller keeps the mask
    assert redact.egress_rules(text) == before


def test_a_text_held_for_a_harmless_shape_leaves_at_the_next_sync_and_a_known_value_in_that_shape_does_not(board):
    """t_9ab6df44: no release is needed, for a text refused under the old rules (its row is planted) or a new one."""
    episode = f"Inbox episode: inbox-ack:8183784c2d88:1798003578:{'0a1b2c3d' * 8}"
    body = f"SUMMARY calls=12 sim_pass=12, call +14155550123, Put `X_API_KEY=local-eval-key` in it. {episode}"
    card, known = _card(body=body), _card(title="Known", body="Put `X_API_KEY=local-test-key` in it.")
    _plant("card", card, "body", body)
    _vault("local-test-key")
    out = cli("linear-sync")["stdout"]
    assert _state(card) == lo.CONFIRMED and _refused(card) not in out, out
    assert [i["description"] for i in board.issues.values()] == [body]
    assert _refused(known) in out and "local-test-key" not in board.sent_text()


# --- ruling R1: a known secret is what the vault calls one, in every process ----------------------------------------

@pytest.mark.parametrize("value,cls", [(LABEL, "unknown"), (LABEL, ""), (LABEL, "unclassified"),
                                       ("https://wall.example.com/?view=Kd7Qx2m", "password"), ("Kestrel-ville", "card")])
def test_a_value_merely_served_to_the_asking_session_does_not_refuse_a_text(board, monkeypatch, value, cls):
    body = f"the wall screen is {value}"
    card = _card(body=body)
    _serve(value, "s-here", cls=cls)
    monkeypatch.setenv("HERMES_SESSION_ID", "s-here")
    assert redact.redact_for_egress(body) != body
    assert "linear_not_refused" in _release(card)["stderr"]
    step = cli("linear-sync")
    assert step["exit"] == 0 and _state(card) == lo.CONFIRMED, step
    assert [i["description"] for i in board.issues.values()] == [body]


@pytest.mark.parametrize("cls", ["password", "credential", "otp", "notes", "identity", "recovery", "pin", "key", "card",
                                 "page-secret"])
def test_a_secret_class_served_to_any_session_refuses_the_text_in_every_process(board, monkeypatch, cls):
    body = f"it is {SERVED} today"
    card = _card(body=body)
    _serve(SERVED, "s-elsewhere", cls=cls)
    for session in ("", "s-here"):
        monkeypatch.setenv("HERMES_SESSION_ID", session)
        assert redact.known_secret_classes(body) == (cls,)
        assert _refused(card) in cli("linear-sync")["stdout"]
    assert SERVED not in board.sent_text() and _hashes(sr.KNOWN_TABLE) == {lo.text_hash(body)}


@pytest.mark.parametrize("value,holds,free", [
    ("quiet amber lantern", "say quiet amber lantern", "an amber lantern, quietly"),
    ("correcthorsebattery", "it is correcthorsebattery", "it is correct"),
    ("Issued 2026-10-27. Password Kd7Qx2mP9tLw4 Continue", "use Kd7Qx2mP9tLw4", "Continue since 2026-10-27. Password"),
    ("Your login\nquiet amber lantern", "say quiet amber lantern", "Your Login"),
    ("Issued\n2026-12-22\nKd7Qx2mP9tLw4", "use Kd7Qx2mP9tLw4", "Meeting on 2026-12-22")])
def test_a_page_secret_counts_whole_and_its_page_text_by_the_noise_rule(board, value, holds, free):
    _serve(value, "s-a", cls="page-secret")
    assert redact.known_secret_classes(holds) == ("page-secret",) and redact.known_secret_classes(free) == ()


def test_a_known_value_written_with_json_escapes_is_refused(board):
    _vault(OPAQUE)
    body = '{"note": "x", "v": "\\u0054' + OPAQUE[1:] + '"}'
    assert OPAQUE not in body and json.loads(body)["v"] == OPAQUE
    assert redact.known_secret_classes(body) == ("password",)
    card = _card(body=body)
    assert _refused(card) in cli("linear-sync")["stdout"] and not board.issues


def test_a_list_row_appended_and_a_record_changed_in_place_are_seen(board):
    text = f"{SERVED} {OPAQUE}"
    _serve("Unrelated9Value", "s-a")
    record = kb.kanban_home() / "secrets" / "op-cache" / _vault("Another9Value")
    assert redact.known_secret_classes(text) == ()
    _serve(SERVED, "s-a")
    assert redact.known_secret_classes(text) == ("credential",)
    record.write_text(json.dumps({"ref": "op://v/item/password", "value": OPAQUE}), encoding="utf-8")
    assert redact.known_secret_classes(text) == ("credential", "password")


def test_a_record_outside_the_cache_dirs_is_followed_by_a_process_that_loaded_already(board, tmp_path):
    """A served row may name its record by absolute path: a warm process (a gateway) answers like a new one."""
    ledger, record = kb.kanban_home() / "state" / "secret-served" / "s-a.jsonl", tmp_path / "elsewhere.json"
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps({"cache_path": str(record), "class": "credential"}) + "\n", encoding="utf-8")
    text = f"{SERVED} {OPAQUE}"

    def write(value):
        record.write_text(json.dumps({"value": value}), encoding="utf-8")

    for change, want in ((lambda: None, ()), (lambda: write(SERVED), ("credential",)),
                         (lambda: write("Unrelated9Val"), ()), (lambda: write(OPAQUE), ("credential",)),
                         (lambda: record.write_text("not json", encoding="utf-8"), None), (record.unlink, ()),
                         (lambda: record.symlink_to(tmp_path / "nowhere"), None)):
        change()
        warm = redact.known_secret_classes(text)
        ss.clear_served_values()
        assert warm == redact.known_secret_classes(text) == want


def _count_readings(monkeypatch) -> list:
    """One entry per reading of the secret stores from here on."""
    readings = []
    monkeypatch.setattr(redact, "known_needles", lambda: readings.append(1) or ss.known_needles())
    return readings


def test_a_batch_judges_its_texts_on_one_reading_of_the_stores(board, monkeypatch):
    """The stores were read again for every text, about 14 times per comment sent: twice the time of a big card."""
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + "        recovery_checkpoint: true\n")
    _vault(OPAQUE)
    card = _card(body="Nothing to hide here.")
    for n in range(2 * lt.BATCH):
        _comment(card, f"note {n}")
    readings = _count_readings(monkeypatch)
    step = cli("linear-sync")
    assert step["exit"] == 0 and _state(card) == lo.CONFIRMED and len(board.comments) == 2 * lt.BATCH, step
    assert "checkpoint: confirmed" in step["stdout"]
    assert 1 < len(readings) <= 5, len(readings)      # the card and its comments fill three batches, then the checkpoint


@pytest.mark.parametrize("change,code", [(lambda: _vault(OPAQUE), lt.SECRET_PATTERN),
                                         (lambda: (kb.kanban_home() / "config" / "secret-classes.json").unlink(),
                                          sr.UNREADABLE)])
def test_a_store_that_changes_during_a_run_counts_from_its_next_batch(board, monkeypatch, change, code):
    """An agent may read a credential and write it on a card while a long first sync is under way."""
    card = _card(body="Nothing to hide here.")
    for n in range(1, lt.BATCH + 3):                                         # sent in the text order of the ids: 9 last
        assert _comment(card, f"it is {OPAQUE}" if n == 9 else f"note {n}") == n
    post, changed = board.post, []

    def during(url, body, headers, timeout):
        if board.comments and not changed:
            changed.append(change())
        return post(url, body, headers, timeout)

    monkeypatch.setattr(board, "post", during)
    step = cli("linear-sync")
    assert changed and f"egress:{code}:comment" in step["stdout"] and step["exit"] == 3, step
    assert lt.BATCH - 1 <= len(board.comments) < lt.BATCH + 2 and OPAQUE not in board.sent_text()


def test_a_reading_ends_with_its_block(board):
    text = f"it is {OPAQUE}"
    with pytest.raises(RuntimeError), redact.one_store_reading():
        assert redact.known_secret_classes(text) == ()
        _vault(OPAQUE)
        assert redact.known_secret_classes(text) == ()                       # this block's one basis
        assert redact.known_secret_classes("other") == ()
        raise RuntimeError
    assert redact.known_secret_classes(text) == ("password",)
    with redact.one_store_reading():
        assert redact.known_secret_classes(text) == ("password",)            # the next block reads again


@pytest.mark.parametrize("released", [False, True])
def test_a_remembered_refusal_is_judged_again(board, released):
    """R1 rule 3: rows written under the old rule (the refusing session was merely served the value) go; a row whose
    text holds a real secret, or an unreleased pattern match, stays."""
    label, secret = f"the wall screen is {LABEL}", f"the box password is {SERVED}"
    clean, held, pattern = _card(body=label), _card(title="Held", body=secret), _card(title="Pattern")
    comment = _comment(clean, "fine", author=LABEL)
    for row in (("card", clean, "body", label), ("card", held, "body", secret), ("card", pattern, "body", BODY),
                ("comment", lo.text_hash(LABEL), "author", LABEL)):
        _plant(*row)
    _serve(LABEL, "s-old", cls="unknown")
    name = _serve(SERVED, "s-old", cls="password")
    if released:
        assert _release(pattern)["exit"] == 0
    out = cli("linear-sync")["stdout"]
    assert _refused(held) in out and _refused(clean) not in out and (_refused(pattern) in out) is not released
    assert _state(clean) == lo.CONFIRMED and f"comment {comment}" not in out
    assert {i["description"] for i in board.issues.values()} == {label, *([BODY] if released else [])}
    assert _hashes("kanban_linear_out_secret") == {lo.text_hash(secret), lo.text_hash(BODY)}
    assert _hashes(sr.KNOWN_TABLE) == {lo.text_hash(secret)}
    (kb.kanban_home() / "secrets" / "op-cache" / name).unlink()              # the value leaves the store: still barred
    assert _refused(held) in cli("linear-sync")["stdout"] and SERVED not in board.sent_text()
    got = {t["card"]: t for t in json.loads(cli("linear-secrets", "--json")["stdout"])["texts"]}
    assert got[held]["known"] == ["recorded"] and got[held]["releasable"] is False and clean not in got


def test_json_beside_a_json_credential_leaves_and_a_barred_text_stays_barred(board):
    """t_4cf76753: the keys and punctuation of a credential stored as JSON are no known secret; its value is."""
    _vault(json.dumps({"access": OPAQUE, "type": "service_account"}))
    shape = 'the file reads {"access": null, "type": "service_account"} here'
    free, barred, held = _card(body=shape), _card(body=shape + ", noted"), _card(body=f"it was {OPAQUE} then")
    with contextlib.closing(kb.connect()) as conn:
        sr._mark_known(conn, lo.text_hash(shape + ", noted"))
    out = cli("linear-sync")["stdout"]
    assert _refused(free) not in out and _refused(barred) in out and _refused(held) in out, out
    assert [i["description"] for i in board.issues.values()] == [shape] and OPAQUE not in board.sent_text()
    got = {t["card"]: t["known"] for t in json.loads(cli("linear-secrets", "--json")["stdout"])["texts"]}
    assert got == {barred: ["recorded"], held: ["password"]}


def test_a_remembered_refusal_stays_while_the_stores_cannot_be_read(board):
    body = f"the wall screen is {LABEL}"
    card = _card(body=body)
    _plant("card", card, "body", body)
    (kb.kanban_home() / "secrets" / "op-cache" / ("f" * 64 + ".json")).write_text("not json", encoding="utf-8")
    assert _refused(card) in cli("linear-sync")["stdout"] and not board.issues
    assert _hashes("kanban_linear_out_secret") == {lo.text_hash(body)} and not _hashes(sr.KNOWN_TABLE)


def test_a_remembered_refusal_of_a_card_from_linear_is_judged_on_the_text_that_leaves(board):
    stored = "the stored, encoded form"
    card = _card(body=stored)
    _plant("card", card, "body", stored)
    _vault(OPAQUE)

    class Transport:
        def refusal(self, rev, *, texts=True):
            return ""

        def _wired(self, rev):
            state = {**rev.payload["state"], "body": f"plain {OPAQUE}"}
            return lo.Revision(rev.kind, rev.key, rev.generation, rev.remote_id, {**rev.payload, "state": state})

    with contextlib.closing(kb.connect()) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS kanban_linear_out_text (card TEXT, field TEXT, hash TEXT)")
        rev = lo.Revision("card", card, 1, "", lo._payload("card", card, lo.cap._state(conn, "card", card)))
        assert lo._refusal(conn, Transport(), rev).endswith(f"{lt.SECRET_PATTERN}:body")
    assert _hashes(sr.KNOWN_TABLE) == {lo.text_hash(stored), lo.text_hash(f"plain {OPAQUE}")}


def test_the_first_refusal_of_a_card_from_linear_records_the_value_in_the_text_that_leaves(board):
    """Stored encoded, the value does not show; it is known now and gone from the store at the next flush."""
    stored = "the stored, encoded form"
    card = _card(body=stored)
    record = kb.kanban_home() / "secrets" / "op-cache" / _vault(OPAQUE)

    class Transport:
        def refusal(self, rev, *, texts=True):
            return lt.egress_refusal(self._wired(rev), real_text=True)

        def _wired(self, rev):
            state = {**rev.payload["state"], "body": f"plain {OPAQUE}"}
            return lo.Revision(rev.kind, rev.key, rev.generation, rev.remote_id, {**rev.payload, "state": state})

    with contextlib.closing(kb.connect()) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS kanban_linear_out_text (card TEXT, field TEXT, hash TEXT)")
        rev = lo.Revision("card", card, 1, "", lo._payload("card", card, lo.cap._state(conn, "card", card)))
        assert lo._refusal(conn, Transport(), rev).endswith(f"{lt.SECRET_PATTERN}:body")
        record.unlink()
        assert redact.known_secret_classes(f"plain {OPAQUE}") == ()
        assert lo._refusal(conn, Transport(), rev).endswith(f"{lt.SECRET_PATTERN}:body")


# --- 2. release -----------------------------------------------------------------------------------------------------

def test_a_release_sends_exactly_that_text_and_the_card_becomes_claimable(board):
    card = _card(assignee="lane-a")
    other = _card(title="Second", body=f"also {FAKE_SECRET}")
    comment = _comment(card, f"seen {FAKE_SECRET} again")
    step = cli("linear-sync")
    assert step["exit"] == 3 and _refused(card) in step["stdout"], step
    assert "secret texts: released=0 refused=2" in step["stdout"], step
    assert _state(card) == lo.PENDING and cli("claim", card)["exit"] == 1    # refused text holds the card
    done = _release(card), _release(card, f"comment:{comment}")
    assert all(s["exit"] == 0 for s in done) and _no_part_of(FAKE_SECRET, *done), done
    dry = cli("linear-sync", "--dry-run")
    assert "secret texts: released=2 refused=1" in dry["stdout"] and "cards=1 comments=1" in dry["stdout"], dry
    step = cli("linear-sync")
    assert "secret texts: released=2 refused=1" in step["stdout"] and _refused(other) in step["stdout"], step
    assert [i["description"] for i in board.issues.values()] == [BODY]
    assert [c["body"] for c in board.comments.values()] == [f"seen {FAKE_SECRET} again"]
    assert _state(card) == lo.CONFIRMED
    _edit(card, priority=90)                                                 # a later send of the same text still goes
    assert _refused(card) not in cli("linear-sync")["stdout"] and _state(card) == lo.CONFIRMED
    with contextlib.closing(kb.connect()) as conn:
        assert lo.linear_gate(conn).claim_refusal(conn, card) is None
    assert cli("claim", card)["exit"] == 0


def test_a_body_with_the_kernel_origin_header_is_released_and_sent_without_it(board, monkeypatch):
    """The hash the release records is the hash the send path compares: the body as Linear gets it, header off."""
    card = _card(body=f"origin: discord chat 1 session s-1\n\n{BODY}")
    assert _release(card)["exit"] == 0
    asked, real = [], sr.released

    def spy(conn, kind, key, field, text):
        asked.append((kind, key, field, lo.text_hash(text), real(conn, kind, key, field, text)))
        return asked[-1][-1]

    monkeypatch.setattr(sr, "released", spy)
    step = cli("linear-sync")
    assert step["exit"] == 0 and _state(card) == lo.CONFIRMED, step
    assert [i["description"] for i in board.issues.values()] == [BODY] and "origin:" not in board.sent_text()
    (recorded,) = _hashes(sr.TABLE)
    assert asked and set(asked) == {("card", card, "body", recorded, True)} and recorded == lo.text_hash(BODY)


def test_a_card_bound_to_a_linear_issue_is_refused_by_name(board):
    card = _card()
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute(kli._DDL)
        conn.execute("INSERT INTO linear_intake_receipts (enrollment_id, workspace_id, team_id, issue_id, task_id,"
                     " created_at) VALUES ('e', ?, ?, 'i', ?, 1)", (ORG, TEAM, card))
    step = _release(card)
    assert step["exit"] == 2 and "linear_native_text" in step["stderr"] and not _hashes(sr.TABLE), step
    (text,) = json.loads(cli("linear-secrets", "--json")["stdout"])["texts"]
    assert text["releasable"] is False and text["known"] == []


def test_an_edit_voids_the_release_even_when_the_text_comes_back(board):
    card = _card()
    assert _release(card)["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:                           # the send path compares the text itself
        assert sr.released(conn, "card", card, "body", BODY)
        assert not sr.released(conn, "card", card, "body", BODY + " ")
    _edit(card, body=BODY + " ")
    assert _refused(card) in cli("linear-sync")["stdout"]
    _edit(card, body=BODY)
    assert _refused(card) in cli("linear-sync")["stdout"]
    assert FAKE_SECRET not in board.sent_text() and not board.issues


def test_an_edit_refused_for_its_origin_line_voids_the_release_too(board):
    card = _card()
    assert _release(card)["exit"] == 0
    _edit(card, body="origin: one\n\norigin: two\n\nmore")
    assert lo.ORIGIN_LINE_EGRESS in cli("linear-sync")["stdout"] and not _hashes(sr.TABLE)
    _edit(card, body=BODY)
    assert _refused(card) in cli("linear-sync")["stdout"] and not board.issues


def test_the_largest_comment_id_can_be_released(board):
    card, big = _card(body="clean"), 2 ** 63 - 1
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("INSERT INTO task_comments (id, task_id, author, body, created_at) VALUES (?, ?, 'lane-a', ?, 1)",
                     (big, card, BODY))
    assert _release(card, f"comment:{big}")["exit"] == 0
    assert "linear_release_field" in _release(card, f"comment:{big + 1}")["stderr"]


def test_a_release_covers_one_field_of_one_card(board):
    card = _card(title=f"rotate {FAKE_SECRET}")
    twin = _card(title="Twin")
    assert _release(card)["exit"] == 0
    out = cli("linear-sync")["stdout"]
    assert _refused(card, "title") in out and _refused(twin) in out and not board.issues


def test_the_release_survives_unenrol_and_re_enrol(board):
    card = _card()
    assert cli("linear-sync")["exit"] == 3
    assert _release(card)["exit"] == 0
    assert cli("linear-unenrol", "--name", card)["exit"] == 0
    step = cli("linear-sync")                                                # enrols again
    assert step["exit"] == 0 and _state(card) == lo.CONFIRMED, step
    assert [i["description"] for i in board.issues.values()] == [BODY]


def test_an_author_label_release_and_a_checkpoint_and_cold_recovery(board, tmp_path, monkeypatch):
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + "        recovery_checkpoint: true\n        comment_attribution: "
                   f'{{approved_ref: "{APPROVED}", team_id: {TEAM}, namespace: {NS}}}\n')
    card = _card()
    comment = _comment(card, "fine", author=FAKE_SECRET)
    assert f"comment {comment}: egress:{lt.SECRET_PATTERN}:author" in (
        _release(card), cli("linear-sync"))[1]["stdout"]
    assert _release(card, f"author:{comment}")["exit"] == 0
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    rebuilt = cli("linear-sync", "--rebuild")
    assert rebuilt["exit"] == 0 and "staged=1 comments=1" in rebuilt["stdout"], rebuilt


# --- 3. a value a secret store knows is never releasable and never sent ---------------------------------------------

@pytest.mark.parametrize("where", ["vault", "this_session", "another_session", "registered"])
def test_a_known_value_is_refused_by_name(board, monkeypatch, where):
    value = SERVED if "session" in where else OPAQUE
    card = _card(body=f"{BODY} and {value}")
    monkeypatch.setenv("HERMES_SESSION_ID", "s-here")
    if where == "vault":
        _vault(OPAQUE)
    elif where == "registered":
        monkeypatch.setattr(redact_vault_values, "_CREDENTIAL_REDACTION_VALUES", {})
        redact.register_credential_redaction_value("mcp:demo.token", OPAQUE)
    else:
        _serve(value, "s-here" if where == "this_session" else "s-elsewhere")
    step = _release(card)
    assert step["exit"] == 2 and "linear_known_secret" in step["stderr"] and _no_part_of(value, step), step
    assert _refused(card) in cli("linear-sync")["stdout"] and value not in board.sent_text()


@pytest.mark.parametrize("where", ["vault", "another_session", "guard_off", "no_store", "no_class_table"])
def test_a_release_is_not_honoured_once_the_value_is_known_or_the_stores_cannot_be_read(board, where):
    value = SERVED if where == "another_session" else OPAQUE
    card = _card(body=f"{BODY} and {value}")
    assert _release(card)["exit"] == 0
    if where == "vault":
        _vault(OPAQUE)
    elif where == "another_session":
        _serve(value, "s-elsewhere")
    elif where == "guard_off":
        (kb.kanban_home() / "state").mkdir(exist_ok=True)
        (kb.kanban_home() / "state" / "secret-guard-off").touch()
    elif where == "no_store":
        (kb.kanban_home() / "secrets" / "op-cache").rmdir()
    else:
        (kb.kanban_home() / "config" / "secret-classes.json").unlink()
    unreadable = where not in ("vault", "another_session")                   # then no text at all may leave
    assert (_refused(card, "title", sr.UNREADABLE) if unreadable else _refused(card)) in cli("linear-sync")["stdout"]
    assert _hashes(sr.KNOWN_TABLE) == (set() if unreadable else {lo.text_hash(f"{BODY} and {value}")})
    assert not _hashes("kanban_linear_out_secret")                           # unreadable says nothing about the text
    assert not MUTATING & set(_ops(board)) and value not in board.sent_text()


def test_a_value_found_by_the_release_verb_first_stays_barred(board):
    card = _card(body=f"{BODY} and {OPAQUE}")
    record = kb.kanban_home() / "secrets" / "op-cache" / _vault(OPAQUE)
    assert "linear_known_secret" in _release(card)["stderr"]                 # no sync has seen the text yet
    record.unlink()
    assert "linear_known_secret" in _release(card)["stderr"]
    assert _refused(card) in cli("linear-sync")["stdout"] and OPAQUE not in board.sent_text()


def test_a_later_comment_does_not_send_a_card_text_that_became_known_again(board):
    """The issue's record carries the card's text, so a comment or link write sends it again."""
    card = _card(body=f"{BODY} and {OPAQUE}")
    assert _release(card)["exit"] == 0 and cli("linear-sync")["exit"] == 0
    _vault(OPAQUE)
    comment, n = _comment(card, "all fine"), len(board.requests)
    assert f"pending {card}: comment {comment}: egress:{lt.SECRET_PATTERN}:body" in cli("linear-sync")["stdout"]
    assert not MUTATING & set(_ops(board, n))
    _edit(card, body="the key moved to the vault")
    steps = cli("linear-sync"), cli("linear-sync")                           # the edit goes first, then the comment
    assert steps[1]["exit"] == 0 and [c["body"] for c in board.comments.values()] == ["all fine"], steps


def test_a_later_comment_does_not_send_a_card_text_barred_for_good(board):
    """The value has left the store since: only the recorded hash still says the card's text holds one."""
    body = f"the box answers to {OPAQUE}"
    card = _card(body=body)
    assert cli("linear-sync")["exit"] == 0
    record = kb.kanban_home() / "secrets" / "op-cache" / _vault(OPAQUE)
    assert "linear_known_secret" in _release(card)["stderr"]
    record.unlink()
    comment, n = _comment(card, "all fine"), len(board.requests)
    assert f"pending {card}: comment {comment}: egress:{lt.SECRET_PATTERN}:body" in cli("linear-sync")["stdout"]
    assert not MUTATING & set(_ops(board, n))


def test_a_later_comment_that_finds_the_value_bars_the_card_text_for_good(board):
    """No one but this comment write saw the value in the card's text; then the value leaves the store."""
    body = f"the box answers to {OPAQUE}"
    card = _card(body=body)
    assert cli("linear-sync")["exit"] == 0
    record = kb.kanban_home() / "secrets" / "op-cache" / _vault(OPAQUE)
    comment, n = _comment(card, "all fine"), len(board.requests)
    for _ in range(2):
        assert f"pending {card}: comment {comment}: egress:{lt.SECRET_PATTERN}:body" in cli("linear-sync")["stdout"]
        assert not MUTATING & set(_ops(board, n)) and _hashes(sr.KNOWN_TABLE) == {lo.text_hash(body)}
        record.unlink(missing_ok=True)


@pytest.mark.parametrize("why", ["known", "stores", "redactor"])
def test_a_record_write_bars_both_forms_of_a_text_from_linear_and_only_for_a_known_value(board, monkeypatch, why):
    body = f"the box answers to {OPAQUE}"
    card = _taken_in(board, body)
    if why == "known":
        _vault(OPAQUE)
    elif why == "stores":
        (kb.kanban_home() / "config" / "secret-classes.json").unlink()
    else:
        monkeypatch.setattr(redact, "redact_sensitive_text", lambda *a, **k: 1 / 0)
    with contextlib.closing(kb.connect()) as conn:
        stored, n = lo.split_body(kb.get_task(conn, card).body)[1], len(board.requests)   # kernel header off
        tr = lt.LinearTransport(conn, TEAM, NS, lambda: "token-synthetic", ORG, post=board.post, real_text=True)
        with pytest.raises(lt.TransportRefused):
            tr._put_meta(NATIVE, card, {"card": {"id": card, "body": body}})
    assert stored != body and not MUTATING & set(_ops(board, n))
    assert _hashes(sr.KNOWN_TABLE) == ({lo.text_hash(body), lo.text_hash(stored)} if why == "known" else set())


def test_a_release_does_not_stand_in_for_a_redactor_that_fails(board, monkeypatch):
    card = _card()
    assert _release(card)["exit"] == 0
    with monkeypatch.context() as m:
        m.setattr(redact, "redact_sensitive_text", lambda *a, **k: 1 / 0)
        assert redact.redact_for_egress(BODY) == redact.REDACTION_UNAVAILABLE
        assert _refused(card, "title") in cli("linear-sync")["stdout"] and not board.issues
        assert sr.verdict(BODY, lambda: True) == sr.PATTERN
        assert "linear_secret_store_unreadable" in _release(card)["stderr"]
        got = json.loads(cli("linear-secrets", "--json")["stdout"])
        assert got["released"] == 0 and not any(t["releasable"] for t in got["texts"])
    assert cli("linear-sync")["exit"] == 0 and _state(card) == lo.CONFIRMED  # the release itself was kept


def test_a_served_directory_that_cannot_be_listed_is_not_an_empty_one(board):
    ledgers = kb.kanban_home() / "state" / "secret-served"
    assert redact.known_secret_classes("x") == ()                            # none yet: nothing was served
    ledgers.parent.mkdir(exist_ok=True)
    ledgers.write_text("", encoding="utf-8")                                 # fails to list for root too
    assert redact.known_secret_classes("x") is None


def test_the_suite_default_covers_only_a_home_without_stores(tmp_path, monkeypatch):
    """``conftest._readable_secret_stores``: a store that is there and broken still refuses every text."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(ss, "_STORES_FILES_S", 0.0)
    assert redact.known_secret_classes("x") == ()
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "secret-guard-off").touch()
    assert redact.known_secret_classes("x") is None
    (tmp_path / "state" / "secret-guard-off").unlink()
    cache = tmp_path / "secrets" / "op-cache"
    cache.mkdir(parents=True)
    (cache / ("f" * 64 + ".json")).write_text("not json", encoding="utf-8")
    assert redact.known_secret_classes("x") is None


@pytest.mark.parametrize("broken", ["row", "record"])
def test_a_served_row_or_record_that_cannot_be_read_refuses_every_text(board, tmp_path, broken):
    card = _card()
    _serve(SERVED, "s-a")
    elsewhere = tmp_path / "elsewhere.json"                                  # a record outside the scanned caches
    ledger = kb.kanban_home() / "state" / "secret-served" / "s-a.jsonl"
    row = json.dumps({"cache_path": str(elsewhere), "class": "credential"})
    ledger.write_text(row + "\n", encoding="utf-8")
    assert redact.known_secret_classes("x") == ()                            # a record that is gone: nothing to look for
    if broken == "record":
        elsewhere.write_text("not json", encoding="utf-8")
    else:
        ledger.write_text(row[:-4] + "\n", encoding="utf-8")
    assert redact.known_secret_classes("x") is None
    assert "linear_secret_store_unreadable" in _release(card)["stderr"]


def test_the_stores_must_be_readable_to_release(board):
    card = _card()
    bad = kb.kanban_home() / "secrets" / "op-cache" / ("f" * 64 + ".json")
    bad.write_text("not json", encoding="utf-8")
    step = _release(card)
    assert step["exit"] == 2 and "linear_secret_store_unreadable" in step["stderr"], step
    bad.unlink()
    assert _release(card)["exit"] == 0


@pytest.mark.parametrize("body", [f"the token is {OPAQUE}", f"{BODY} and {OPAQUE}"])
def test_a_value_only_another_process_knew_is_never_releasable(board, monkeypatch, body):
    """E1's other half: process A registered the value, B did not; B sees a clean text, or only the false match."""
    card = _card(body=body)
    monkeypatch.setattr(redact_vault_values, "_CREDENTIAL_REDACTION_VALUES", {})
    if body.startswith(BODY):                                                # B refused it first: the row predates A
        assert _refused(card) in cli("linear-sync")["stdout"]
    redact.register_credential_redaction_value("mcp:demo.token", OPAQUE)     # A
    assert _refused(card) in cli("linear-sync")["stdout"]
    monkeypatch.setattr(redact_vault_values, "_CREDENTIAL_REDACTION_VALUES", {})          # B
    step = _release(card)
    assert step["exit"] == 2 and "linear_known_secret" in step["stderr"], step
    assert _refused(card) in cli("linear-sync")["stdout"] and OPAQUE not in board.sent_text()


def test_a_value_that_left_the_store_after_a_refusal_stays_barred(board, monkeypatch):
    card = _card(body=f"{BODY} and {OPAQUE}")
    assert _release(card)["exit"] == 0
    record = kb.kanban_home() / "secrets" / "op-cache" / _vault(OPAQUE)
    assert _refused(card) in cli("linear-sync")["stdout"]
    record.unlink()
    ss.clear_served_values()                                                 # a new process, the value is gone
    assert _refused(card) in cli("linear-sync")["stdout"] and OPAQUE not in board.sent_text()
    assert "linear_known_secret" in _release(card)["stderr"]


def test_another_op_cache_dir_does_not_hide_the_fleet_one(board, tmp_path, monkeypatch):
    card = _card(body=f"{BODY} and {OPAQUE}")
    _vault(OPAQUE)
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.setenv("OP_CACHE_DIR", str(tmp_path / "elsewhere"))
    assert "linear_known_secret" in _release(card)["stderr"]


# --- 4. who may release, and what -----------------------------------------------------------------------------------

def test_only_the_operator_releases(board, monkeypatch):
    card = _card()
    out = kc.run_slash(f"linear-release-secret {card} --field body --reason '{WHY}'", chat_admin=False)
    assert "/kanban linear-release-secret refused" in out and "Nothing was changed" in out, out
    for token in ("wrong", None):
        monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, token) if token else monkeypatch.delenv(kb.OPERATOR_TOKEN_ENV)
        step = _release(card)
        assert step["exit"] == 2 and "operator" in step["stderr"], step
    monkeypatch.setenv(kc.WEB_CHAT_ENV, "1")
    assert "/kanban linear-release-secret refused" in _release(card)["stderr"]
    monkeypatch.delenv(kc.WEB_CHAT_ENV)
    assert _refused(card) in cli("linear-sync")["stdout"] and not board.issues


def test_release_refusals_name_the_reason_and_record_nothing(board):
    card, clean = _card(), _card(title="Clean card", body="Nothing to hide here.")
    foreign = _comment(clean, BODY)
    for step, code in ((_release(card, reason="too short"), "20"), (_release("t_00000000"), "linear_no_text"),
                       (_release(card, f"comment:{foreign}"), "linear_no_text"), (_release(card, "status"), "--field"),
                       (_release(card, "comment:x"), "--field"), (_release(clean), "linear_not_refused")):
        assert step["exit"] == 2 and code in step["stderr"], (code, step)
    with contextlib.closing(kb.connect()) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'kanban_linear_out_secret_release'").fetchone()
    assert _release(card)["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        (row,) = conn.execute("SELECT kind, key, field, hash, reason, operator, released_at "
                              "FROM kanban_linear_out_secret_release").fetchall()
    assert tuple(row)[:5] == ("card", card, "body", lo.text_hash(BODY), WHY) and row[5] and row[6] > 0
    assert re.fullmatch(r"[0-9a-f]{64}", row[3])
