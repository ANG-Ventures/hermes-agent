"""t_3fe03113: the live panel, driven through the real kanban parser against the recorded GraphQL fake."""
from __future__ import annotations

import contextlib
import json
import re

import pytest

from hermes_cli import kanban_backend_setting as kbs, kanban_continuation as placement, kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd, kanban_linear_checkpoint as cp, kanban_linear_out as lo, kanban_linear_panel as lp
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.linear_fake import NS, OTHER_TEAM, PERSON, TEAM, RecoveryLinear, RewritingLinear, linear_markdown
from tests.hermes_cli.test_kanban_linear_checkpoint import cold, matched
from tests.hermes_cli.test_kanban_linear_secret_release import OPAQUE, _vault
from tests.hermes_cli.test_kanban_linear_transport import _cli_board
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

REF = "12345678901234567"
REAL = f'        real_text: {{approved_ref: "{REF}"}}\n'
PANEL = f'        live_panel: {{approved_ref: "{REF}", team_id: {TEAM}, namespace: {NS}}}\n'
MASKED = "        withheld_texts: true\n        masked_texts: true\n"
WORKER, HOST = "synthetic-worker", "synthetic-host"
SECRET = "ghp_" + "a1B2" * 9
PR = "https://github.com/example-owner/example-repo/pull/7"

pytestmark = pytest.mark.usefixtures("all_assignees_spawnable")


def _config(old: str, new: str = "") -> None:
    cfg = kb.kanban_home() / "config.yaml"
    text = cfg.read_text(encoding="utf-8")
    cfg.write_text(text.replace(old, new) if old else text + new, encoding="utf-8")


def _board(tmp_path, monkeypatch, *, cards=1, panel=PANEL, deferred=True, fake=None, checkpoint=True, body="synthetic note"):
    fake = fake or RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn:
        _config("", REAL + ("        recovery_checkpoint: true\n" if checkpoint else "") + ("        send: deferred\n" if deferred else "") + panel)
        ids = [kb.create_task(conn, title=f"card {n}", body=body, assignee=WORKER) for n in range(cards)]
    return fake, ids


def _sync(*argv, code=0) -> str:
    step = cli("linear-sync", *argv)
    assert step["exit"] == code, step
    return step["stdout"]


def _panel(fake, card):
    return next((a for i in fake.issues.values() for u, a in i["attachments"].items()
                 if u == f"{lp.URL_ROOT}{NS}/{card}"), None)


def _issue(fake, card):
    return next(i for i in fake.issues.values() if f"{lt.URL_ROOT}{NS}/{card}" in i["attachments"])


def _said(panel):
    meta = panel["metadata"]
    return {a["name"]: a["value"] for a in meta["attributes"]}, {m["subject"]: m["body"] for m in meta["messages"]}


def _writes(fake, start=0):
    return [v["input"]["url"] for op, v in fake.requests[start:]
            if op == "AttachmentCreate" and v["input"]["url"].startswith(lp.URL_ROOT)]


def _claim(card, host=HOST):
    step = cli("claim", card)
    assert step["exit"] == 0, step
    with contextlib.closing(kb.connect()) as conn:   # what the dispatcher writes around a spawn
        run = kb.get_task(conn, card).current_run_id
        assert placement.record_placement(conn, card, run, host)
        with kb.write_txn(conn):
            kb._append_event(conn, card, "spawned", {"pid": 1}, run_id=run)


def _digest():
    return cp.read(cp._path(kb.kanban_db_path().resolve()))["digest"]


# --- the switch -----------------------------------------------------------------------------------------------------

def test_the_setting_needs_real_text_and_names_its_destination():
    base = {"namespace": NS, "team_id": TEAM, "workspace_id": "org", "real_text": {"approved_ref": REF}}
    good = {"approved_ref": REF, "team_id": TEAM, "namespace": NS}
    assert not kbs.live_panel_approved(base) and kbs.live_panel_approved({**base, "live_panel": good})
    for bad in ({**good, "team_id": "team-elsewhere"}, {**good, "namespace": "sandbox-other"}, {**good, "approved_ref": "1"},
                {"approved_ref": REF}, {**good, "extra": "x"}, True, REF):
        assert not kbs.live_panel_approved({**base, "live_panel": bad}), bad
    assert not kbs.live_panel_approved({**base, "live_panel": good, "real_text": None})
    section = {"linear": {"boards": {"b": {**base, "live_panel": good}, "off": base}}}
    assert kbs._linear_entry(section, "b")["live_panel"] is True and "live_panel" not in kbs._linear_entry(section, "off")


def test_off_makes_no_panel_request_and_no_table(tmp_path, monkeypatch):
    fake, (card,) = _board(tmp_path, monkeypatch, panel="")
    out = _sync()
    _claim(card)
    out += _sync()
    assert "panel" not in out and "PanelIssues" not in fake.http and not _writes(fake)
    with contextlib.closing(kb.connect()) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (lp.TABLE,)).fetchone()


def test_the_url_is_outside_the_record_prefix():
    assert not lp.URL_ROOT.startswith(lt.URL_ROOT) and lp.SCHEMA != lt.SCHEMA and lp.TABLE in lo.OUT_TABLES


# --- what it shows ---------------------------------------------------------------------------------------------------

def test_every_handoff_changes_the_panel_on_the_next_sync(tmp_path, monkeypatch):
    fake, (card,) = _board(tmp_path, monkeypatch)
    _sync()
    assert _panel(fake, card)["title"] == "Waiting for a worker"
    assert _panel(fake, card)["subtitle"] == "No worker has run this card"

    _claim(card)
    _sync()
    panel = _panel(fake, card)
    attributes, messages = _said(panel)
    assert (panel["title"], panel["subtitle"]) == (f"{WORKER} on {HOST}", "Running, started {startedAt__since}")
    assert re.fullmatch(r"20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d\.000Z", panel["metadata"]["startedAt"])
    assert attributes.pop("Panel written at").endswith(" UTC") and not messages
    assert attributes == {"State": "Running", "Worker": WORKER, "Host": HOST, "Assignee": WORKER}

    reason = "Need: a colour\nWhy: the page\nHow to reply: red or blue\nunblock_when: ruling:colour"
    assert cli("block", card, reason, "--kind", "needs_input")["exit"] == 0
    _sync()
    panel = _panel(fake, card)
    attributes, messages = _said(panel)
    assert panel["title"] == "Blocked" and messages == {"Why it is blocked": reason}
    assert panel["subtitle"] == f"Last worker: {WORKER} on {HOST}, stopped {{stoppedAt__since}}"
    assert attributes["Unblocks when"] == "ruling:colour"

    assert cli("unblock", card)["exit"] == 0
    _sync()
    attributes, messages = _said(_panel(fake, card))
    assert _panel(fake, card)["title"] == "Waiting for a worker" and not messages and "Unblocks when" not in attributes

    _claim(card, "synthetic-host-two")
    step = cli("request-review", card, "--summary", "synthetic summary", "--metadata", json.dumps({"pr_url": PR}),
               "--reviewer", "human")
    assert step["exit"] == 0, step
    _sync()
    assert _panel(fake, card)["title"] == "In review"
    assert _said(_panel(fake, card))[1] == {"Pull requests": PR}
    assert _said(_panel(fake, card))[0]["Host"] == "synthetic-host-two"

    assert cli("complete", card, "--summary", "synthetic summary")["exit"] == 0
    _sync()
    assert _panel(fake, card)["title"] == "Done"
    attributes, _ = _said(_panel(fake, card))   # the person who approved it did not work on it
    assert (attributes["Worker"], attributes["Host"]) == (WORKER, "synthetic-host-two")
    n = len(_writes(fake))
    assert n == 6 and cli("archive", card)["exit"] == 0   # the last panel of a closed card is its last
    _sync()
    assert len(_writes(fake)) == n


def test_a_card_that_blocks_again_and_again_says_why_in_triage(tmp_path, monkeypatch):
    fake, (card,) = _board(tmp_path, monkeypatch)
    _sync()
    for _ in range(kb.BLOCK_RECURRENCE_LIMIT):
        _claim(card)
        assert cli("block", card, "synthetic wall", "--kind", "capability")["exit"] == 0
        _sync()
        with contextlib.closing(kb.connect()) as conn:
            if kb.get_task(conn, card).status == "triage":
                break
        assert cli("unblock", card)["exit"] == 0
        _sync()
    assert _panel(fake, card)["title"] == "In triage"
    assert _said(_panel(fake, card))[1] == {"Why it is blocked": "synthetic wall"}


@pytest.mark.parametrize("block_kind", [None, "capability"])
def test_a_park_after_failures_shows_neither_the_error_nor_an_older_reason(tmp_path, monkeypatch, block_kind):
    fake, (card,) = _board(tmp_path, monkeypatch)
    _sync()
    _claim(card)
    assert cli("block", card, "an older question", "--kind", "capability")["exit"] == 0
    assert cli("unblock", card)["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        assert kbd._record_task_failure(conn, card, "workspace /srv/internal/repo is gone", outcome="crashed",
                                        force_trip=True, block_kind=block_kind)
    _sync()
    assert _said(_panel(fake, card))[1] == {"Why it is blocked": lp.GAVE_UP}


def test_a_secret_is_withheld_and_the_rest_is_sent(tmp_path, monkeypatch):
    fake, (card,) = _board(tmp_path, monkeypatch)
    _sync()
    _claim(card, host=SECRET)
    # the secret starts before the cut and ends after it: judged whole, never as the harmless half
    reason = "x " * ((lp.REASON_MAX - 10) // 2) + SECRET + "\nunblock_when: ruling:colour"
    assert cli("block", card, reason, "--kind", "capability")["exit"] == 0
    _sync(code=3)   # `block` also writes the reason as a comment, which the send path refuses as before
    attributes, messages = _said(_panel(fake, card))
    assert messages == {"Why it is blocked": "reason withheld"} and attributes["Host"] == "withheld"
    assert attributes["Worker"] == WORKER and "Unblocks when" not in attributes
    assert SECRET[:12] not in fake.sent_text()


def _known_secret(monkeypatch):
    """:data:`OPAQUE` is in the vault; its record, to unlink."""
    store = kb.kanban_home() / "secrets" / "op-cache"
    store.mkdir(parents=True)
    (kb.kanban_home() / "config").mkdir(exist_ok=True)
    (kb.kanban_home() / "config" / "secret-classes.json").write_text(
        json.dumps({"never_print_names": {"password": "password"}}), encoding="utf-8")
    monkeypatch.setattr("agent.secret_served._STORES_FILES_S", 0.0)
    return store / _vault(OPAQUE)


def test_a_reason_refused_as_a_comment_stays_withheld(tmp_path, monkeypatch):
    fake, (card,) = _board(tmp_path, monkeypatch, panel="")
    _sync()
    record = _known_secret(monkeypatch)
    assert cli("block", card, f"the box answers to {OPAQUE}", "--kind", "capability")["exit"] == 0
    _sync(code=3)   # the comment `block` wrote is refused; no panel has judged the bare reason yet
    record.unlink()
    _config("", PANEL)
    _sync(code=3)
    assert _said(_panel(fake, card))[1] == {"Why it is blocked": "reason withheld"} and OPAQUE not in fake.sent_text()


def test_a_withheld_secret_stays_withheld_after_it_left_the_store(tmp_path, monkeypatch):
    fake, (card,) = _board(tmp_path, monkeypatch)
    _sync()
    record = _known_secret(monkeypatch)
    _claim(card, host=OPAQUE)
    _sync()
    assert _panel(fake, card)["title"] == f"{WORKER} on withheld"
    record.unlink()
    assert cli("block", card, "synthetic wall", "--kind", "capability")["exit"] == 0
    _sync()
    assert _said(_panel(fake, card))[0]["Host"] == "withheld" and OPAQUE not in fake.sent_text()


@pytest.mark.parametrize("value", ["Zq8vTn3kLw5xRb7p", "ab1!"], ids=["long", "short"])
def test_a_value_masked_on_its_card_is_in_no_text_of_its_panel(tmp_path, monkeypatch, value):
    fake, (card, other) = _board(tmp_path, monkeypatch, cards=2, body=f"Fix the login job.\nDB_PASSWORD={value}")
    _config("", MASKED)
    with contextlib.closing(kb.connect()) as conn:
        kb.edit_task(conn, other, body="plain")
    assert "masked=1" in _sync()
    for one in (card, other):
        _claim(one, host=f"box {value}")
        pr = PR if value.endswith("!") else f"https://github.com/example-owner/{value}/pull/7"
        with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
            kb._append_event(conn, one, "completion_blocked_open_pr", {"pr_url": pr})
        assert cli("block", one, f"it answers to {value}\nunblock_when: ruling:{value}", "--kind", "capability")["exit"] == 0
    cli("linear-sync")
    attributes, messages = _said(_panel(fake, card))
    assert messages["Why it is blocked"] == "reason withheld" and "Unblocks when" not in attributes
    assert attributes["Host"] == "withheld" and attributes["Worker"] == WORKER
    assert value not in json.dumps(_panel(fake, card))
    attributes, messages = _said(_panel(fake, other))   # another card: as before
    assert attributes["Host"] == f"box {value}" and value in messages["Why it is blocked"]


def test_a_long_reason_is_cut(tmp_path, monkeypatch):
    fake, (card,) = _board(tmp_path, monkeypatch)
    _sync()
    assert cli("block", card, "word " * 1000, "--kind", "capability")["exit"] == 0
    _sync()
    assert len(_said(_panel(fake, card))[1]["Why it is blocked"]) == lp.REASON_MAX


def test_unreadable_secret_stores_hold_every_panel(tmp_path, monkeypatch):
    fake, (card,) = _board(tmp_path, monkeypatch, panel="")
    _sync()
    _config("", PANEL)
    with monkeypatch.context() as m:
        m.setattr("agent.redact.known_secret_classes", lambda text: None)
        assert "panels: failed" in cli("linear-sync")["stdout"]
    assert not _panel(fake, card)   # not a panel of withheld names
    assert "panels: sent=1" in _sync()


# --- what it costs ---------------------------------------------------------------------------------------------------

def test_heartbeats_write_no_panel(tmp_path, monkeypatch):
    fake, (card,) = _board(tmp_path, monkeypatch)
    _sync()
    _claim(card)
    _sync()
    start, http = len(fake.requests), len(fake.http)
    for _ in range(100):
        assert cli("heartbeat", card)["exit"] == 0
    assert "panels" not in _sync()
    assert not _writes(fake, start) and "PanelIssues" not in fake.http[http:]


def test_51_changed_cards_take_two_requests(tmp_path, monkeypatch):
    fake, cards = _board(tmp_path, monkeypatch, cards=51)
    sizes = []
    write = fake._write_batch

    def record(query, v):
        inputs = [x["url"] for x in v.values() if isinstance(x, dict) and "url" in x]
        if inputs and all(u.startswith(lp.URL_ROOT) for u in inputs):
            sizes.append(len(inputs))
        return write(query, v)

    fake._write_batch = record
    assert "panels: sent=51" in _sync()
    assert sizes == [50, 1] and all(_panel(fake, c) for c in cards)


def test_a_request_over_the_byte_limit_is_split(tmp_path, monkeypatch):
    fake, cards = _board(tmp_path, monkeypatch, cards=8)
    monkeypatch.setattr(lt, "LARGE_REQUEST_BYTES", 3000)
    assert "panels: sent=8" in _sync()
    panels = [op for op in fake.http if op == "PanelIssues"]
    assert all(_panel(fake, c) for c in cards) and len(panels) > 1   # each request asks for its own issues


def test_the_first_run_fills_open_cards_only(tmp_path, monkeypatch):
    fake, (open_card, closed) = _board(tmp_path, monkeypatch, cards=2, panel="")
    _sync()
    assert cli("complete", closed, "--summary", "synthetic")["exit"] == 0
    _sync()
    _config("", PANEL)
    assert "panels: sent=1" in _sync() and _panel(fake, open_card) and not _panel(fake, closed)


# --- what it must not touch --------------------------------------------------------------------------------------------

def test_sync_claim_checkpoint_and_rebuild_ignore_panels(tmp_path, monkeypatch):
    fake, (a, b) = _board(tmp_path, monkeypatch, cards=2, panel="")
    _sync()
    before = _digest()
    records = {i: dict(x["attachments"]) for i, x in fake.issues.items()}
    texts = {i: (x["title"], x["description"], x["state"]) for i, x in fake.issues.items()}
    _config("", PANEL)
    assert "checkpoint: confirmed" in _sync() and _digest() == before
    assert _panel(fake, a) and _panel(fake, b)
    assert texts == {i: (x["title"], x["description"], x["state"]) for i, x in fake.issues.items()}
    assert all(fake.issues[i]["attachments"][u] == att for i, r in records.items() for u, att in r.items())
    out = _sync()
    assert "checkpoint: confirmed" in out and "panels" not in out and _digest() == before
    _claim(b)
    assert "checkpoint: confirmed" in _sync() and _panel(fake, b)["title"] == f"{WORKER} on {HOST}"
    cold(tmp_path, monkeypatch)
    matched()


@pytest.mark.parametrize("how", ["lost reply", "refused", "no read"])
def test_a_failed_panel_leaves_the_exit_code_and_goes_next_time(tmp_path, monkeypatch, how):
    fake, (card,) = _board(tmp_path, monkeypatch, panel="")
    _sync()
    before = _digest()
    _config("", PANEL)
    if how == "no read":
        fake.lose.add("PanelIssues")
    elif how == "refused":
        fake.fail_alias["AttachmentCreate"] = "synthetic refusal"
    else:
        fake.lose.add("WriteBatch")
    out = _sync()
    assert out.count("panels: failed, the next run tries again") == 1 and "panels: sent" not in out
    assert "checkpoint: confirmed" in out and _digest() == before
    assert "panels: sent=1" in _sync() and _panel(fake, card)


def test_one_refused_panel_does_not_hold_the_others(tmp_path, monkeypatch):
    fake, cards = _board(tmp_path, monkeypatch, cards=3, panel="")
    _sync()
    _config("", PANEL)
    fake.atomic = True
    fake.fail_alias["AttachmentCreate"] = "synthetic refusal"
    out = _sync()
    assert "panels: sent=2" in out and "panels: failed" in out
    assert [bool(_panel(fake, c)) for c in sorted(cards)] == [False, True, True]
    assert "panels: sent=1" in _sync()


def test_one_refused_panel_does_not_hold_the_next_batch(tmp_path, monkeypatch):
    fake, cards = _board(tmp_path, monkeypatch, cards=3, panel="")
    _sync()
    _config("", PANEL)
    monkeypatch.setattr(lp, "BATCH", 2)
    fake.atomic = True
    fake.fail_alias["AttachmentCreate"] = "synthetic refusal"
    out = _sync()
    assert "panels: sent=2" in out and f"{min(cards)}: synthetic refusal" in out
    assert [bool(_panel(fake, c)) for c in sorted(cards)] == [False, True, True]


def test_two_panels_linear_never_takes_do_not_hold_the_next_batch(tmp_path, monkeypatch):
    fake, cards = _board(tmp_path, monkeypatch, cards=5, panel="")
    _sync()
    _config("", PANEL)
    monkeypatch.setattr(lp, "BATCH", 4)
    fake.atomic = fake.abort_after_error = True   # Linear names the first refused write only
    a, b, *_others, last = sorted(cards)
    create = fake._AttachmentCreate
    monkeypatch.setattr(fake, "_AttachmentCreate", lambda v: (
        ({"attachmentCreate": None}, "synthetic refusal") if v["input"]["url"].endswith((a, b)) else create(v)))
    out = _sync()
    assert f"{a}: synthetic refusal; {b}: synthetic refusal (2 more of its request not sent)" in out
    assert "panels: sent=1" in out and _panel(fake, last)


def test_no_panel_spends_the_quota_kept_for_claims(tmp_path, monkeypatch):
    fake, (card, other) = _board(tmp_path, monkeypatch, cards=2)
    _sync()
    _claim(card)
    with contextlib.closing(kb.connect()) as conn:
        assert kb.edit_task(conn, other, title="edited on the board")
    fake.drain(fake.hourly * 0.04)
    http = len(fake.http)
    out = _sync()
    assert "quota: 2 card(s) wait for a later run" in out and "panels: 1 wait for a later run: linear_quota_paced" in out
    assert not {"PanelIssues", "WriteBatch"} & set(fake.http[http:])
    fake.drain(fake.hourly)
    assert "panels: sent=1" in _sync() and _panel(fake, card)["title"] == f"{WORKER} on {HOST}"


def test_an_issue_that_left_the_team_is_never_written(tmp_path, monkeypatch):
    fake, (moved, stays) = _board(tmp_path, monkeypatch, cards=2, panel="")
    _sync()
    _config("", PANEL)
    _issue(fake, moved)["team"] = OTHER_TEAM
    out = _sync()
    assert f"no issue in the team for {moved}" in out and not _panel(fake, moved) and _panel(fake, stays)
    http = len(fake.http)
    _sync()
    assert "PanelIssues" not in fake.http[http:]   # not asked again on every run


def _at_the_first_panel_write(monkeypatch, fake, act, *, limited=False):
    """``act()`` once the panel's team read is answered and before its write lands. ``limited``: Linear refuses that
    write for the operation's own limit, so ``act`` falls into the time a resend would wait."""
    write = fake._write_batch

    def between(query, v):
        if not any(isinstance(x, dict) and x.get("url", "").startswith(lp.URL_ROOT) for x in v.values()):
            return write(query, v)
        monkeypatch.setattr(fake, "_write_batch", write)
        act()
        return (429, {"retry-after": "0", "x-ratelimit-endpoint-name": "WriteBatch"}, b"{}") if limited else write(query, v)

    monkeypatch.setattr(fake, "_write_batch", between)


@pytest.mark.parametrize("limited", [False, True])
@pytest.mark.parametrize("field, text", [("title", "card renamed in Linear"), ("description", "rewritten by a person")])
def test_a_persons_edit_just_before_a_panel_write_is_imported(tmp_path, monkeypatch, limited, field, text):
    fake, (card,) = _board(tmp_path, monkeypatch)
    _sync()
    _claim(card)
    iid = _issue(fake, card)["id"]
    _at_the_first_panel_write(monkeypatch, fake, lambda: fake.person_edit(iid, **{field: text}), limited=limited)
    out = _sync()
    assert ("rate limited" in out and fake.issues[iid]["history"][-1][1] == PERSON) if limited else (
        "panels: sent=1" in out and fake.issues[iid]["history"][-1][1] != PERSON)   # hidden: we are the last editor
    _sync()
    with contextlib.closing(kb.connect()) as conn:
        task = kb.get_task(conn, card)
        assert (task.title if field == "title" else task.body).endswith(text)
        assert conn.execute("SELECT 1 FROM task_events WHERE task_id = ? AND kind = 'edited' AND actor_profile = ?",
                            (card, f"linear:{PERSON}")).fetchone()
    assert _panel(fake, card)["title"] == f"{WORKER} on {HOST}"


def test_an_edit_hidden_by_the_last_panel_is_imported_after_the_key_is_removed(tmp_path, monkeypatch):
    fake, (card,) = _board(tmp_path, monkeypatch)
    _sync()
    _claim(card)
    iid = _issue(fake, card)["id"]
    _at_the_first_panel_write(monkeypatch, fake, lambda: fake.person_edit(iid, title="card renamed in Linear"))
    assert "panels: sent=1" in _sync() and fake.issues[iid]["history"][-1][1] != PERSON
    _config(PANEL)
    http = len(fake.http)
    assert "panel" not in _sync() and "PanelIssues" not in fake.http[http:]
    with contextlib.closing(kb.connect()) as conn:
        assert kb.get_task(conn, card).title == "card renamed in Linear"


def test_an_edit_made_between_two_pages_of_the_poll_is_imported(tmp_path, monkeypatch):
    fake, cards = _board(tmp_path, monkeypatch, cards=2, panel="")
    _sync()
    _config("", PANEL)
    monkeypatch.setattr(lt, "PAGE", 1)
    pages, issues = [], fake._Issues

    def paged(v):   # after the first page: its issue is edited, then the other one, so the next page is newer than both
        got = issues(v)
        if not pages:
            first = got[0]["issues"]["nodes"][0]["id"]
            fake.person_edit(first, title="edited behind the poll")
            fake.person_edit(next(i for i in fake.issues if i != first), title="edited ahead of it")
            pages.append(next(c for c in cards if _issue(fake, c)["id"] == first))
        return got

    monkeypatch.setattr(fake, "_Issues", paged)
    _sync()
    _sync()
    with contextlib.closing(kb.connect()) as conn:
        assert {c: kb.get_task(conn, c).title for c in cards} == {
            c: "edited behind the poll" if c == pages[0] else "edited ahead of it" for c in cards}


def test_a_title_put_back_just_before_a_panel_write_is_imported(tmp_path, monkeypatch):
    """Without checkpoints our record keeps the first title, so it cannot say that the title moved back to it."""
    fake, (card,) = _board(tmp_path, monkeypatch, panel="", checkpoint=False)
    _sync()
    iid = _issue(fake, card)["id"]
    fake.person_edit(iid, title="another title")
    _sync()
    assert _issue(fake, card)["attachments"][f"{lt.URL_ROOT}{NS}/{card}"]["metadata"]["card"]["title"] == "card 0"
    _config("", PANEL)
    _at_the_first_panel_write(monkeypatch, fake, lambda: fake.person_edit(iid, title="card 0"))
    assert "panels: sent=1" in _sync()
    _sync()
    with contextlib.closing(kb.connect()) as conn:
        assert kb.get_task(conn, card).title == "card 0"


def test_a_sign_flipped_in_a_diff_just_before_a_panel_write_is_imported(tmp_path, monkeypatch):
    fake, (card,) = _board(tmp_path, monkeypatch, panel="", body="```diff\n+ enable backups\n```")
    _sync()
    _config("", PANEL)
    iid = _issue(fake, card)["id"]
    _at_the_first_panel_write(monkeypatch, fake, lambda: fake.person_edit(
        iid, description=fake.issues[iid]["description"].replace("+ enable", "- enable")))
    assert "panels: sent=1" in _sync()
    _sync()
    with contextlib.closing(kb.connect()) as conn:
        assert "\n- enable backups\n" in kb.get_task(conn, card).body


def test_a_panel_does_not_import_linears_own_rewriting(tmp_path, monkeypatch):
    _board(tmp_path, monkeypatch, cards=0, fake=RewritingLinear())
    body = "# heading\nsee https://example.com/a_b\n* one\n    more"
    assert linear_markdown(body) != body
    with contextlib.closing(kb.connect()) as conn:
        card = kb.create_task(conn, title="card", body=body, assignee=WORKER)
        stored = kb.get_task(conn, card).body
    _sync()
    _claim(card)
    _sync()
    assert "applied=0" in _sync()
    with contextlib.closing(kb.connect()) as conn:
        assert kb.get_task(conn, card).body == stored


def test_a_rate_limited_panel_is_not_sent_into_another_team(tmp_path, monkeypatch):
    fake, (card,) = _board(tmp_path, monkeypatch, panel="")
    _sync()
    _config("", PANEL)
    issue = _issue(fake, card)
    _at_the_first_panel_write(monkeypatch, fake, lambda: issue.update(team=OTHER_TEAM), limited=True)
    assert "rate limited" in _sync() and not _panel(fake, card)
    assert "no issue in the team" in _sync() and not _panel(fake, card)


def test_an_issue_that_moved_before_the_resend_gets_no_panel(tmp_path, monkeypatch):
    fake, cards = _board(tmp_path, monkeypatch, cards=2, panel="")
    _sync()
    _config("", PANEL)
    refused, moved = sorted(cards)
    fake.atomic = True
    fake.fail_alias["AttachmentCreate"] = "synthetic refusal"
    write = fake._write_batch

    def then_move(query, v):
        reply = write(query, v)
        _issue(fake, moved)["team"] = OTHER_TEAM
        return reply

    monkeypatch.setattr(fake, "_write_batch", then_move)
    out = _sync()
    assert f"{refused}: synthetic refusal" in out and f"no issue in the team for {moved}" in out
    assert not _panel(fake, moved)


def test_a_failed_poll_sends_no_panel(tmp_path, monkeypatch):
    fake, (card,) = _board(tmp_path, monkeypatch, panel="")
    _sync()
    _config("", PANEL)
    fake.lose.add("Issues")
    assert "poll: failed" in _sync(code=3) and not _panel(fake, card)
    _sync()
    assert _panel(fake, card)


def test_dry_run_lists_panels_and_sends_none(tmp_path, monkeypatch):
    fake, (card,) = _board(tmp_path, monkeypatch, panel="")
    _sync()
    _config("", PANEL)
    http = len(fake.http)
    out = _sync("--dry-run")
    assert f"panel: {card}: Waiting for a worker" in out and "would send panels=1" in out
    assert "PanelIssues" not in fake.http[http:] and not _writes(fake)
    assert "panels: sent=1" in _sync()


def test_unenrol_archives_the_table(tmp_path, monkeypatch):
    _fake, _ = _board(tmp_path, monkeypatch)
    _sync()
    step = cli("linear-unenrol")
    assert step["exit"] == 0, step
    with contextlib.closing(kb.connect()) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert lp.TABLE not in names and any(re.fullmatch(r"kanban_linear_out_unenrolled_.+_panel", n) for n in names)
