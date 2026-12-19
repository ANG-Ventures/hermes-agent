"""t_6bc68fc2: the Linear egress decision for a text is the same in every process.

An operator shell (a session that op-cached-read served a value to) refused a card body that the sync cron (no
session) sent a minute later: the check masked values served to the CURRENT session. The check now uses only the
pattern list and the whole-vault values. Every value here is made up.
"""

import json
import os
import time

import pytest

from agent.redact import redact_for_egress
from hermes_cli import kanban_linear_transport as lt

SID = "20261218_182100_abcdef"
SERVED = "Marigoldia"  # made up: a first name used as a label, served to the operator session
BODY = f"Profile tile label: {SERVED} (the one on the left)."
PATTERN_SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # made up, GitHub-token shaped


def _ss():
    from agent import secret_served
    return secret_served


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    root = tmp_path / "fleet"
    (root / "state" / "secret-served").mkdir(parents=True)
    (root / "secrets" / "op-cache").mkdir(parents=True)
    (root / "profiles" / "worker").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root / "profiles" / "worker"))
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_KEY", raising=False)
    monkeypatch.delenv("OP_CACHE_DIR", raising=False)
    rec = root / "secrets" / "op-cache" / "aaa.json"
    rec.write_text(json.dumps({"ref": "op://v/i/f", "value": SERVED, "fetched_at": time.time()}))
    os.chmod(rec, 0o600)
    lst = root / "state" / "secret-served" / f"{SID}.jsonl"
    lst.write_text(json.dumps({"cache_file": "aaa.json", "class": "recovery", "ts": int(time.time())}) + "\n")
    os.chmod(lst, 0o600)
    _ss().clear_served_values()
    yield root
    _ss().clear_served_values()


def _decide(field, text):
    try:
        lt._project(field, text, real_text=True)
        return ""
    except lt.TransportRefused as refused:
        return refused.code


def _in_operator_session(monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", SID)
    _ss().clear_served_values()


def _in_cron(monkeypatch):
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    _ss().clear_served_values()


def test_served_word_decides_the_same_with_and_without_the_session(fleet, monkeypatch):
    _in_operator_session(monkeypatch)
    assert SERVED not in redact_for_egress(BODY)  # the session really holds the value: the old check refused
    operator = {f: _decide(f, BODY) for f in ("title", "body", "comment")}
    _in_cron(monkeypatch)
    assert redact_for_egress(BODY) == BODY
    cron = {f: _decide(f, BODY) for f in ("title", "body", "comment")}
    assert operator == cron == {"title": "", "body": "", "comment": ""}


def test_pattern_secret_is_refused_in_both(fleet, monkeypatch):
    text = f"{BODY} token {PATTERN_SECRET}"
    _in_operator_session(monkeypatch)
    operator = _decide("body", text)
    _in_cron(monkeypatch)
    cron = _decide("body", text)
    assert operator == cron == f"egress:{lt.SECRET_PATTERN}:body"
