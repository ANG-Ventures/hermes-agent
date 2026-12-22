"""t_a8b33652: ``linear-secrets`` (local triage, no value printed) and ``linear-release-secret`` (hash-bound release).

The secret redactor refuses card text that only looks like a credential. The operator may release ONE exact text;
an edit voids it, and a text holding a value any secret store knows is refused at the release and again at the send.
Offline: Linear is W1's recorded fake. Every value here is made up.
"""
from __future__ import annotations

import contextlib
import json
import re
import sys

import pytest

import agent.redact as redact
from agent import secret_served as ss
from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_secret_release as sr
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_cli_recovery import RecoveryLinear
from tests.hermes_cli.test_kanban_linear_real_board import APPROVED, FAKE_SECRET, _board, _dump, _ops
from tests.hermes_cli.test_kanban_linear_transport import NS, TEAM
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

REAL = f'{{approved_ref: "{APPROVED}"}}'
BODY = f"Example key in the docs: {FAKE_SECRET}."          # pattern match only: no store holds it
OPAQUE = "TestOnlyOpaqueValue77"                           # made up: no pattern matches it, only a store knows it
SERVED = "Kd7Qx2m"                                         # made up: too short for the vault needles, a served one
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
    (kb.kanban_home() / "secrets" / "op-cache").mkdir(parents=True)
    (kb.kanban_home() / "config").mkdir(exist_ok=True)
    (kb.kanban_home() / "config" / "secret-classes.json").write_text(
        json.dumps({"never_print_names": {"password": "password"}}), encoding="utf-8")
    kb.operator_token_path().parent.mkdir(parents=True, exist_ok=True)
    kb.operator_token_path().write_text("operator-token-synthetic", encoding="utf-8")
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, "operator-token-synthetic")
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


def _refused(card, field="body") -> str:
    return f"pending {card}: card {card}: egress:{lt.SECRET_PATTERN}:{field}"


_N = [0]


def _vault(value, field="password") -> str:
    """An op-cache record holding ``value``; the file name."""
    _N[0] += 1
    name = f"{_N[0]:064x}.json"
    (kb.kanban_home() / "secrets" / "op-cache" / name).write_text(
        json.dumps({"ref": f"op://v/item/{field}", "value": value}), encoding="utf-8")
    return name


def _serve(value, session) -> None:
    """``value`` was served to ``session`` by op-cached-read."""
    ledger = kb.kanban_home() / "state" / "secret-served" / f"{session}.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(json.dumps({"cache_file": _vault(value, field="server"), "class": "credential"}) + "\n",
                      encoding="utf-8")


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
    assert f"{card} body rules=vendor_key length={len(BODY)} refused" in plain["stdout"], plain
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
    assert {(t["card"], t["state"], tuple(t["rules"])) for t in got["texts"]} == {
        (card, "released", ("vendor_key",)), (known, "refused", ("known_secret",))}
    assert (got["released"], got["refused"]) == (1, 1)


@pytest.mark.parametrize("text", [
    BODY, "eyJ" + "a" * 30 + "." + "b" * 20, "Authorization: Bearer " + "q1W2" * 8, "x-api-key: abcdef",
    "Bearer " + "q1W2" * 8, "postgres://u:pw123@db/x", "https://" + "tok3n" * 4 + "@github.com/x", "call +14155550123",
    "ssn 123-45-6789", "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----", "12345678:" + "Ab3" * 12,
    "API_KEY=" + "Ab3" * 8, "password: hunter2", '{"token": "' + "Ab3" * 8 + '"}', "a=1&token=zzz",
    '{\n "ssn": [\n  123456789\n ]\n}', "Nothing here.", "a plain list: 1, 2, 3"])
def test_a_rule_is_named_exactly_when_the_redactor_changes_the_text(text):
    assert bool(redact.egress_rules(text)) == (redact.redact_for_egress(text) != text)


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
        monkeypatch.setattr(redact, "_CREDENTIAL_REDACTION_VALUES", {})
        redact.register_credential_redaction_value("mcp:demo.token", OPAQUE)
    else:
        _serve(value, "s-here" if where == "this_session" else "s-elsewhere")
    step = _release(card)
    assert step["exit"] == 2 and "linear_known_secret" in step["stderr"] and _no_part_of(value, step), step
    assert _refused(card) in cli("linear-sync")["stdout"] and value not in board.sent_text()


@pytest.mark.parametrize("where", ["vault", "another_session", "guard_off", "no_store"])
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
    else:
        (kb.kanban_home() / "secrets" / "op-cache").rmdir()
    assert _refused(card) in cli("linear-sync")["stdout"]
    assert not MUTATING & set(_ops(board)) and value not in board.sent_text()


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
    monkeypatch.setattr(redact, "_CREDENTIAL_REDACTION_VALUES", {})
    if body.startswith(BODY):                                                # B refused it first: the row predates A
        assert _refused(card) in cli("linear-sync")["stdout"]
    redact.register_credential_redaction_value("mcp:demo.token", OPAQUE)     # A
    assert _refused(card) in cli("linear-sync")["stdout"]
    monkeypatch.setattr(redact, "_CREDENTIAL_REDACTION_VALUES", {})          # B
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
