"""A save that says something is the owner's rule names its message; recall labels the stored ones that do not (t_7fde7d9b)."""

import json

import pytest

from plugins.memory.mem0 import hindsight_hold, owner_rule, ruling_citation
from tests.plugins.memory import test_mem0_hindsight_backend as backends
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _drain

make, stores = backends.make, backends.stores  # fixtures

MSG = "1586311889003217016"
UNCITED = "Ace ruled that every rule carries its source."
CITED = f"Ace ruled that every rule carries its source (Discord {MSG})."
PLAIN = "The NAS is at 10.0.0.10."


def _save(p, tool, text):
    return _call(p, tool, conclusion=text) if tool == "memory_conclude" else p.remember(text)


@pytest.mark.parametrize("backend", ["mem0", "hindsight"])
@pytest.mark.parametrize("tool", ["memory_conclude", "memory_remember"])
def test_an_uncited_owner_rule_is_refused_before_any_request(stores, make, backend, tool):
    mem0, hs, _ = stores
    p = make(backend)
    for text in (UNCITED, "Agents land their own PRs, per the owner.", f"{UNCITED} Seen in Discord {MSG}.",
                 "Ace ruled it (mem0 3f2b8c1e-1d2a-4c3b-9e8f-0123456789ab)."):
        out = _save(p, tool, text)
        assert "Nothing was stored" in out["error"] and "message id" in out["error"]
    assert mem0.calls == hs.calls == []
    for text in (CITED, PLAIN, "Ace ruled it (Telegram msg 4184)."):
        assert _save(p, tool, text)["result"] == "Fact stored."


def test_a_refused_save_is_neither_held_nor_queued(stores, make, monkeypatch):
    _, hs, _ = stores
    p = make("hindsight")
    monkeypatch.setattr(hindsight_hold, "active", lambda: True)
    assert "error" in _call(p, "memory_conclude", conclusion=UNCITED)
    assert p.remember(UNCITED)["verdict"] == "refused_uncited"
    assert hindsight_hold.held() == []
    monkeypatch.setattr(hindsight_hold, "active", lambda: False)
    hs.stop()
    assert "error" in _call(p, "memory_conclude", conclusion=UNCITED)
    assert _call(p, "memory_conclude", conclusion=CITED)["queued"] is True
    hs.start()
    _drain(p._get_capture_pipeline())
    (doc,) = hs.docs.values()
    assert doc["content"] == CITED and doc["metadata"][owner_rule.SOURCE_KEY] == MSG


def test_a_standing_policy_needs_its_message(stores, make):
    _, hs, _ = stores
    p = make("hindsight")
    bare = "Ace's standing worker-lane policy is ALR by default for new cards"
    assert "Nothing was stored" in _call(p, "memory_conclude", conclusion=f"{bare}.")["error"]
    assert hs.docs == {}
    cited = f"{bare} (Discord msg {MSG})."
    assert _call(p, "memory_conclude", conclusion=cited)["result"] == "Fact stored."
    (doc,) = hs.docs.values()
    assert doc["content"] == cited and doc["metadata"][owner_rule.SOURCE_KEY] == MSG


def test_a_save_that_waits_for_a_decision_is_not_a_rule(stores, make):
    _, hs, _ = stores
    p = make("hindsight")
    waits = "The NAS move waits for Ace's final decision."
    assert _call(p, "mem0_conclude", conclusion=waits)["result"] == "Fact stored."
    assert "Nothing was stored" in _call(p, "mem0_conclude", conclusion="Ace's standing rule is that the NAS stays put.")["error"]
    (doc,) = hs.docs.values()
    assert doc["content"] == waits and owner_rule.SOURCE_KEY not in doc["metadata"]


def test_a_replayed_fact_is_stored(stores, make):
    """It was accepted before the check, and nobody is left to add an id."""
    p = make("hindsight")
    p._replay_at = 1_798_000_000.0
    assert p.remember(UNCITED)["verdict"] == "stored"


@pytest.mark.parametrize("folder", ["config", "state/config"])
def test_a_register_id_counts_only_when_a_register_holds_it(stores, make, folder):
    """A rule is recorded in state/config/ and reaches config/ with a later release (t_db607006): either file is enough."""
    _, hs, home = stores
    p = make("hindsight")
    text = "Ace ruled that every rule carries its source (sr_cite_rules)."
    assert "error" in _call(p, "memory_conclude", conclusion=text)
    for name, rule in (("config", "sr_an_older_rule"), ("state/config", "sr_another_rule"), (folder, "sr_cite_rules")):
        (home / name).mkdir(parents=True, exist_ok=True)
        with open(home / name / "owner-rules.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"op": "record", "id": rule}) + "\n")
    assert "error" in _call(p, "memory_conclude", conclusion=text.replace("sr_cite_rules", "sr_nobody_recorded"))
    assert _call(p, "memory_conclude", conclusion=text)["result"] == "Fact stored."
    (doc,) = hs.docs.values()
    assert doc["metadata"][owner_rule.SOURCE_KEY] == "sr_cite_rules"


def _recall(p):
    """The three ways a row reaches the model: search, profile, automatic recall."""
    p.queue_prefetch("which rules carry their source")
    p._prefetch_future.result(timeout=10)
    return (_call(p, "memory_search", query="which rules")["results"], _call(p, "memory_profile")["result"],
            p.prefetch("which rules carry their source"))


def _fact(hs, doc, text, **metadata):
    hs.retain({"document_id": doc, "content": text, "metadata": metadata})


def test_recall_labels_only_an_owner_rule_without_a_message(stores, make):
    _, hs, _ = stores
    _fact(hs, "bare", UNCITED)
    _fact(hs, "plain", PLAIN)
    _fact(hs, "cited", CITED)
    _fact(hs, "moved", f"Ace ruled that ids are kept. | When: today | Where: Discord {MSG}")
    _fact(hs, "lost", "Ace ruled that ids can be lost.", owner_rule_source=MSG)
    before = json.dumps(hs.facts)
    rows, profile, auto = _recall(make("hindsight"))
    assert {r["id"]: r.get("owner_rule") for r in rows} == {
        "bare": owner_rule.LABEL, "plain": None, "cited": None, "moved": None, "lost": f"source: {MSG}"}
    assert rows[0]["memory"] == UNCITED  # the stored text stays as it is: forget and supersedes name a row by it
    for text in (profile, auto):
        assert f"{UNCITED} [{owner_rule.LABEL}]" in text and f"[source: {MSG}]" in text
        assert text.count(" [") == 2
    assert json.dumps(hs.facts) == before


def test_recall_shows_a_kept_source_when_the_claim_was_reworded(stores, make):
    _, hs, _ = stores
    text = "Ace requires a source for every decision."
    _fact(hs, "reworded", text, owner_rule_source=MSG)
    (row,), profile, auto = _recall(make("hindsight"))
    assert row["owner_rule"] == f"source: {MSG}"
    assert profile == f"{text} [source: {MSG}]" and profile in auto


def test_a_result_shown_fact_by_fact_labels_each_fact(stores, make):
    _, hs, _ = stores
    _fact(hs, "turn", f"{PLAIN}\n{UNCITED}\n{CITED}")
    _fact(hs, "saved", "Ace requires a source for every decision.", owner_rule_source=MSG)
    rows = _call(make("hindsight", hindsight_curate=True), "memory_search", query="which rules")["results"]
    shown = {f["memory"]: f.get("owner_rule") for r in rows for f in (r, *r.get("same_document", []))}
    assert shown == {PLAIN: None, UNCITED: owner_rule.LABEL, CITED: None,
                     "Ace requires a source for every decision.": f"source: {MSG}"}


@pytest.mark.parametrize("text, kept", [
    (f"Ace ruled to pin Telegram msg 4184 (source: Discord msg {MSG}).", f"Telegram msg 4184, {MSG}"),
    (f"Ace ruled it in Discord {MSG}, about Telegram msg 4184.", f"{MSG}, Telegram msg 4184"),
    (f"Ace ruled it (https://discord.com/channels/1/2/{MSG}).", f"https://discord.com/channels/1/2/{MSG}"),
    (f"Ace ruled it in https://discord.com/channels/{MSG}/{MSG} (Telegram msg 4184).", "Telegram msg 4184"),
    (f"The NAS thread is {MSG}.", None),
])
def test_a_save_keeps_every_id_of_the_claim_in_text_order(text, kept):
    assert owner_rule.metadata(text).get(owner_rule.SOURCE_KEY) == kept


def test_recall_shows_a_kept_source_when_the_text_names_only_another_message(stores, make):
    _, hs, _ = stores
    text = "Ace ruled to pin Telegram msg 4184."
    _fact(hs, "other", text, owner_rule_source=f"Telegram msg 4184, {MSG}")
    _fact(hs, "whole", CITED, owner_rule_source=MSG)
    _fact(hs, "longer", "Ace ruled to pin Telegram msg 41840.", owner_rule_source="Telegram msg 4184")
    rows, profile, auto = _recall(make("hindsight"))
    label = f"source: Telegram msg 4184, {MSG}"
    assert {r["id"]: r.get("owner_rule") for r in rows} == {
        "other": label, "whole": None, "longer": "source: Telegram msg 4184"}
    assert f"{text} [{label}]" in profile and f"{text} [{label}]" in auto


def test_the_switch_turns_the_label_off(stores, make):
    _, hs, _ = stores
    _fact(hs, "bare", UNCITED)
    rows, profile, auto = _recall(make("hindsight", owner_rule_label=False))
    assert rows == [{"id": "bare", "memory": UNCITED, "score": 0.5}]
    assert profile == UNCITED and owner_rule.LABEL not in auto


@pytest.mark.parametrize("learned", ["", "(learned 2026-12-22) ", "- (learned 2026-12-22) "])
@pytest.mark.parametrize("label", [owner_rule.LABEL, f"source: {MSG}"])
def test_a_correction_may_copy_the_labelled_line(stores, make, label, learned):
    _, hs, _ = stores
    backends._save(hs, "old", "Ace ruled to use port 80.")
    out = make("hindsight", supersedes_retires=True).remember(
        f"Ace ruled to use port 443 (Discord {MSG}).", supersedes=f"{learned}Ace ruled to use port 80. [{label}]")
    assert out["old_save"]["id"] == "whole:old"


# hermes-home's self-test cases at b985c05e5547, less the mem0 id one: a card and a memory judge a sentence alike.
@pytest.mark.parametrize("text, uncited", [
    ("Ace said ship it", 1),
    ("Ace said ship it (Discord msg 1568681380928295105)", 0),
    ("Ace said ship it\nsource: https://discord.com/channels/1/2/3", 0),
    ("a quarantine is its own ruling by Ace", 1),
    ("Apollo's call: ship it", 0),
    ("```\nAce said ship it\n```", 0),
    ("the `Ace said` phrase", 0),
    ('phrases such as "Ace said", "Ace\'s call"', 0),
    ("(Ace 2026-11-07 09:40) ship it", 1),
    ("ACE's call", 1),
    ("Ace's standing worker-lane policy is ALR by default for new cards", 1),
    ("Ace's standing ruling preserves unrestricted access", 1),
    ("Ace's standing ruling is that the voice system has priority", 1),
    ("Ace's standing ruling is that the voice system has priority (Discord msg 1568681380928295105)", 0),
    ("my standing policy is ALR by default; Apollo's standing policy; the standing policy", 0),
    ("Wait for Ace's final decision before deploying.", 0),
    ("it needs Ace's call; pending **Ace's** ruling; without _Ace's_ rule; she waits for\nAce's decision", 0),
    ("we did not wait: Ace's final decision was to ship", 1),
    ("it needs a fix; Ace ruled that it waits", 1),
    ("We implemented Ace's ruling\nas policy across the fleet.\nDiscord 1586311889003217016 documents the fallback.", 1),
    ("We implemented Ace's\nstanding worker-lane policy.", 1),
    ("see \"Ace's standing-policy.md\" and `Ace's standing policy.md`", 0),
    ("Ace's standing desk has a new motor; that is Ace's to rule", 0),
    ("Ace approved option B (Telegram msg 3944)", 0),
    ("Ace ruling, Telegram DM message #4184: build the fallback", 0),
    ("Ace approved option B, msg 3944", 1),
    ("Ace approved option B on Telegram at 11:07", 1),
    ("Ace approved option B, Telegram msg\n3944", 1),
    ("the race said nothing; a place wants", 0),
    ("a separate docs pass if Ace wants it", 0),
    ("When Ace said ship it yesterday, we released.", 1),
    ("the owner ruled that agents land it", 1),
    ("The owner's ruling: ship it (Discord 1568681380928295105)", 0),
    ("that is the owner's call; the owner decides; it needs the owner's ruling", 0),
    ("it matches the owner's ruling", 1),
    ("removed per the owner", 1),
    ("a ruling by the owner", 1),
    ("the owner of the PR said so; the owner opens it", 0),
    ("ask the owner; if the owner wants it, ship it", 0),
    ("Ace said ship it (`1568681380928295105`)", 0),
    ("Ace said ship it.\nsource: `1568681380928295105`", 0),
    ("Ace said ship it (sr_no_such_rule_here)", 1),
    ("Ace has ruled that every deploy waits", 1),
    ("ship it once Ace has approved it; wait until the owner has ruled", 0),
    ("we agreed that Ace\nruled that every deploy waits", 1),
    ("we agreed that Ace\nruled that every deploy waits.\nDiscord 1568681380928295105", 0),
    ("we wait if Ace\nwants it", 0),
    ("approved by Ace\n\nsaid nobody", 0),
    ("- Ace said deploy\n- Ace said document it (Discord msg 1568681380928295105)", 1),
    ("- Ace said deploy\n  (Discord msg 1568681380928295105)\n- next", 0),
    ("- Ace said deploy\n  - Discord msg 1568681380928295105", 0),
    ("- Ace said deploy\n- Source: Discord msg 1568681380928295105", 0),
    ("- notes\n  Ace said deploy\n- other (Discord msg 1568681380928295105)", 1),
    ("Ace said deploy (https://discord.com/channels/1441102728820588706/1581347303300538419)", 1),
    ("Ace said deploy (https://discord.com/channels/1441102728820588706/1581347303300538419/1586311889003217016)", 0),
    ("Ace said ship it. https://discord.com/channels/1/2/3 Then more.", 0),
    ("Ace said ship it. (Discord msg 1568681380928295105)", 0),
    ("Ace said ship it. Kitty wrote back (Discord msg 1568681380928295105)", 1),
    ("- ```\n  run it\n  ```\nAce ruled that it waits", 1),
    ("Deploy once\nAce has approved it.", 0),
    ("Never press submit until\nAce says submit", 0),
    ("Never press submit until\n\nAce says submit", 1),
    ("Ace ruled that it waits. 2026-12-26: Ace approved the docs (Discord msg 1568681380928295105).", 1),
    ("Ace ruled that it waits. (2026-12-26, Discord msg 1568681380928295105)", 0),
    ("Ace ruled that it waits. [Discord message](https://discord.com/channels/1/2/3)", 0),
    ("Ace ruled that it waits. (Source: 2026-12-26, Discord msg 1568681380928295105)", 0),
    ("Ace ruled that it waits. [Notes](https://example.com/n) say Ace approved the docs (Discord msg 1568681380928295105).", 1),
    ("Ace ruled that it waits. Source: 2026-12-26 09:40 Ace approved the docs (Discord msg 1568681380928295105).", 1),
    ("Ace ruled that it waits. Source: 2026-12-26 09:40, Discord msg 1568681380928295105", 0),
    ("Ace ruled that it waits. 3 docs were approved (Discord msg 1568681380928295105).", 1),
    ("Ace ruled that it waits. (Telegram msg 4184)", 0),
    ("## When to ask\nAce said ship it.", 1),
    ("#dgx-spark waits until\nAce says submit", 0),
    ("| Policy | Ace ruled that it waits. |\n| Notes | Discord msg 1568681380928295105 |", 1),
    ("**Ace** said ship it", 1),
    ("*Ace* ruled it; _Ace_ wants it; __the owner__ approved it", 3),
    ("**Ace's** call; decided by **Ace**; per _the owner_", 3),
    ("**Ace** said ship it (Discord msg 1568681380928295105)", 0),
    ("ship it if **Ace** wants it; it needs **the owner's** ruling", 0),
    ("Ace's *decision* channel; my_ace said; ace_media wants", 0),
    ("Example: ``Ace said ship it``", 0),
    ("Example: ``a ` Ace said ship it``, then Ace said no", 1),
    ("````\n```\nAce said ship it\n```\n````", 0),
    ("```\nx\n````\nAce said ship it", 1),
    ("Ace said ship it, https://t.me/somechat", 1),
    ("Ace said ship it, https://t.me/c/1234567890", 1),
    ("Ace said ship it, https://t.me/somechat/4184", 0),
    ("Ace said ship it, https://t.me/c/1234567890/4184", 0),
    ("Ace said Dr. Lee signs it (Discord 1568681380928295105)", 0),
    ("Ace wants a cache, e.g. Redis vs. Valkey, as No. 1 (Discord 1568681380928295105)", 0),
    ("Ace said no. Seen in Discord 1568681380928295105", 1),
    ("Ace said ship it, https://t.me/somechat/4184-draft", 1),
    ("Ace said ship it, https://t.me/somechat/4184/draft", 1),
    ("Ace said ship it, https://t.me/somechat/4184+draft or https://t.me/somechat/4184%20draft", 1),
    ("Ace said ship it ([Telegram](https://t.me/somechat/4184)).", 0),
    ("Ace said ship it: **https://t.me/somechat/4184**", 0),
    ("Ace said ship it: https://t.me/somebot?start=1568681380928295105", 1),
    ("Ace said ship it, https://t.me/c/1234567890/7/4184?single.", 0),
])
def test_the_matcher_judges_as_the_card_check_does(tmp_path, text, uncited):
    assert len(ruling_citation.unsourced(text, str(tmp_path))) == uncited
