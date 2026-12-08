"""Tests for the experience lane (work-history events with identifiers kept).

Run: PYTHONPATH=<worktree>/plugins/memory/mem0 pytest plugins/memory/mem0/test_capture_experience.py -q

No network, no 1Password: the bridge is a fake http_fn, as in test_capture_router.py.
"""
import json
from datetime import datetime, timezone

import capture_experience as ce
import capture_router
import capture_scrub
from capture_router import (BridgeExtractor, CaptureRouter, build_experience_lane,
                            build_router_from_config, experience_lane_for_profile)
from capture_queue import CaptureQueue, idem_key
from capture_drain import CaptureDrainWorker

TURN_USER = "did the fix land?"
TURN_ASSISTANT = ("Yes. PR #1320 in ANG-Ventures/hermes-agent merged as 3f9c2ab7; "
                  "card t_21aeb357 is done.")


def _resp(cands):
    return json.dumps({"choices": [{"message": {"content": json.dumps({"candidates": cands})}}],
                       "usage": {"prompt_tokens": 10, "completion_tokens": 5}})


class FakeHTTP:
    """Answers by the pass's system prompt: experience / world / prefs."""

    def __init__(self, exp_cands=None):
        self.exp_cands = exp_cands or []
        self.prompts = []

    def __call__(self, url, body, headers, timeout):
        sys_prompt = json.loads(body)["messages"][0]["content"]
        self.prompts.append(sys_prompt)
        if "work-history" in sys_prompt:
            return _resp(self.exp_cands)
        return _resp([])


def _lane(tmp_path, **kw):
    return ce.ExperienceLane(prompt="work-history experience prompt",
                             staging_dir=str(tmp_path / "exp-staged"),
                             brain_dir=str(tmp_path / "exp-brain"), **kw)


def _router(tmp_path, http, lane=None):
    return CaptureRouter(
        extractor=BridgeExtractor(http_fn=http, auth_fn=lambda ref: "x"),
        prefs_prompt="preference|ops_state prompt", world_prompt="world_entity|event prompt",
        staging_dir=str(tmp_path / "staged"), brain_inbox_dir=str(tmp_path / "inbox"),
        now_fn=lambda: datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc),
        experience_lane=lane)


GOOD = {"content": "PR #1320 merged as 3f9c2ab7", "class": "experience",
        "ids": ["#1320", "3f9c2ab7"], "outcome": "merged", "occurred": "2026-12-07",
        "confidence": 0.9}


# -- pure helpers --------------------------------------------------------------

def test_prefilter_sees_identifiers_and_ignores_plain_numbers():
    for text in ("merged PR #1320", "see t_21aeb357", "commit 3f9c2ab7 is bad", "run 4471 failed",
                 "ANG-Ventures/hermes-agent#88", "bumped to v1.3.1",
                 "https://github.com/o/r/pull/5", "PR #7 merged", "closed #7", "PR 7 is in"):
        assert ce.has_identifier(text), text
    for text in ("I like dark roast coffee", "it took 12 minutes at 3 pm", "deadbeef",
                 "set the thermostat to 68"):
        assert not ce.has_identifier(text), text


def test_id_guard_needs_the_whole_token_and_stores_the_source_spelling():
    src = TURN_USER + "\n" + TURN_ASSISTANT
    assert ce.source_spelling("3F9C2AB7", src) == "3f9c2ab7"      # case aside; turn's spelling
    assert ce.source_spelling("t_21aeb357", src) == "t_21aeb357"  # before a sentence-ending word
    assert ce.id_in_source("#1320", src)
    assert not ce.id_in_source("#1321", src)               # invented number
    assert not ce.id_in_source("3f9c2ab7e1", src)          # "completed" sha
    assert not ce.id_in_source("3f9c2ab", src)             # shortened sha
    assert not ce.id_in_source("hermes-agent#1320", src)  # re-qualified: not in the turn
    assert not ce.id_in_source("some-branch", src)
    # Prism 9c4b87cdc46b repros
    assert not ce.id_in_source("#132", "PR #1320 merged")
    assert not ce.id_in_source("other/repo#1320", "PR #1320 merged")
    assert not ce.id_in_source("repo#1320", "fixed in owner/repo#1320 today")
    assert ce.id_in_source("owner/repo#1320", "fixed in owner/repo#1320.")
    assert not ce.id_in_source("owner/repo#1320", "fixed in other/repo#1320.")
    assert ce.id_in_source("#7", "PR #7: merged")


def test_ground_events_drops_no_id_class_secret_and_caps():
    src = TURN_ASSISTANT
    cands = [
        GOOD,
        {"content": "fixed a thing", "class": "experience", "ids": ["#999"]},   # id not in turn
        {"content": "general chatter", "class": "experience", "ids": []},
        {"content": "world fact", "class": "world_entity", "ids": ["#1320"]},
        {"content": "card t_21aeb357 done", "class": "experience", "ids": ["t_21aeb357"]},
    ]
    g = ce.ground_events(cands, src, max_events=1, is_secret=lambda s: False)
    assert [e["ids"] for e in g["kept"]] == [["#1320", "3f9c2ab7"]]
    assert g["dropped_no_id"] == 2 and g["dropped_class"] == 1 and g["dropped_cap"] == 1
    g = ce.ground_events([GOOD], src, is_secret=lambda s: "3f9c" in s)
    assert g["kept"] == [] and g["dropped_secret"] == 1


def test_outcome_is_held_to_the_enum_and_every_written_field_is_scrubbed():
    """Prism 84db4efd28cb: a secret in `outcome` must never reach the markdown."""
    secret = "AKIA" + "0" * 16
    assert capture_scrub.is_secret(secret)
    src = "PR #1320 merged"
    base = {"content": "PR #1320 merged", "class": "experience", "ids": ["#1320"]}
    g = ce.ground_events([dict(base, outcome=secret)], src, is_secret=capture_scrub.is_secret)
    assert [e["outcome"] for e in g["kept"]] == ["other"]
    md = ce.render_markdown(g["kept"], turn_id="t", session="s", occurred_at="x", staged_at="x")
    assert secret not in md and "[experience/other]" in md
    g = ce.ground_events([dict(base, outcome="Merged "), dict(base, outcome="exploded"),
                          dict(base, outcome=None)], src, max_events=3)
    assert [e["outcome"] for e in g["kept"]] == ["merged", "other", "other"]
    # every written field goes through the scrubber: content, ids, outcome, occurred
    seen = []
    ce.ground_events([dict(base, outcome="merged", occurred="2026-12-07")], src,
                     is_secret=lambda v: seen.append(v) or False)
    assert set(seen) == {"PR #1320 merged", "#1320", "merged", "2026-12-07"}


def test_markdown_keeps_ids_verbatim_with_type_and_turn_time():
    md = ce.render_markdown([dict(GOOD)], turn_id="abc", session="s1",
                            occurred_at="2026-12-07T23:00:00+00:00", staged_at="x")
    assert "type: experience" in md and "occurred_at: 2026-12-07T23:00:00+00:00" in md
    assert 'ids: ["#1320", "3f9c2ab7"]' in md
    assert "`#1320`" in md and "`3f9c2ab7`" in md


# -- router wiring ---------------------------------------------------------------

def test_lane_off_router_makes_two_calls_and_no_experience_key(tmp_path):
    http = FakeHTTP([GOOD])
    res = _router(tmp_path, http).route_turn(TURN_USER, TURN_ASSISTANT, turn_id="t1", session="s")
    assert len(http.prompts) == 2
    assert "experience" not in res
    assert not (tmp_path / "exp-staged").exists()


def test_lane_on_stages_grounded_events_with_turn_time(tmp_path):
    http = FakeHTTP([GOOD, {"content": "x", "class": "experience", "ids": ["#4242"]}])
    lane = _lane(tmp_path)
    occurred = datetime(2026, 12, 7, 23, 30, tzinfo=timezone.utc).timestamp()
    res = _router(tmp_path, http, lane).route_turn(TURN_USER, TURN_ASSISTANT, turn_id="t1",
                                                   session="s", occurred_at=occurred)
    assert len(http.prompts) == 3
    exp_prompt = [p for p in http.prompts if "work-history" in p][0]
    assert exp_prompt.rstrip().endswith("Event Date: 2026-12-07")   # turn date, not drain date
    exp = res["experience"]
    assert exp["dropped_no_id"] == 1 and len(exp["events"]) == 1
    path = tmp_path / "exp-staged" / "2026-12-08" / "t1.experience.md"
    assert exp["staged_path"] == str(path)
    text = path.read_text(encoding="utf-8-sig")
    assert "occurred_at: 2026-12-07T23:30:00+00:00" in text and "`3f9c2ab7`" in text
    assert lane.stats["events_staged"] == 1
    # world/prefs result unchanged by the lane
    assert res["world_facts"] == [] and res["prefs_facts"] == []


def test_lane_on_prefilter_skips_turns_without_identifiers(tmp_path):
    http = FakeHTTP([GOOD])
    lane = _lane(tmp_path)
    res = _router(tmp_path, http, lane).route_turn("I prefer tea", "Noted, tea it is.",
                                                   turn_id="t2", session="s")
    assert len(http.prompts) == 2
    assert res["experience"]["skipped"] == "no_identifier"
    assert lane.stats["turns_prefiltered"] == 1


def test_lane_on_staging_mode_off_targets_brain_dir_and_retry_is_idempotent(tmp_path):
    http = FakeHTTP([GOOD])
    lane = _lane(tmp_path, staging_mode=False)
    r = _router(tmp_path, http, lane)
    res = r.route_turn(TURN_USER, TURN_ASSISTANT, turn_id="t3", session="s")
    assert res["experience"]["staged_path"].startswith(str(tmp_path / "exp-brain"))
    n = len(http.prompts)
    res2 = r.route_turn(TURN_USER, TURN_ASSISTANT, turn_id="t3", session="s")
    assert res2["experience"]["skipped"] == "already_staged"
    assert len(http.prompts) == n + 2        # world/prefs re-run as before; experience not


def test_lane_failure_never_breaks_the_turn(tmp_path):
    def http(url, body, headers, timeout):
        if "work-history" in json.loads(body)["messages"][0]["content"]:
            raise TimeoutError("both bridges down")
        return _resp([])
    res = _router(tmp_path, http, _lane(tmp_path)).route_turn(
        TURN_USER, TURN_ASSISTANT, turn_id="t4", session="s")
    assert res["error"] is None and res["experience"]["events"] == []
    assert res["experience"]["error"]


def test_lane_whose_roots_overlap_the_routers_world_roots_is_skipped(tmp_path):
    http = FakeHTTP([GOOD])
    lane = ce.ExperienceLane(prompt="work-history", staging_dir=str(tmp_path / "staged"),
                             brain_dir=str(tmp_path / "exp-brain"))
    res = _router(tmp_path, http).route_turn(TURN_USER, TURN_ASSISTANT, turn_id="t5", session="s",
                                             experience_lane=lane)
    assert res["experience"]["skipped"] == "dir_collision" and len(http.prompts) == 2


# -- config ----------------------------------------------------------------------

def test_build_lane_default_off_explicit_dirs_and_bad_block(tmp_path):
    base = {"enabled": True, "staging_dir": str(tmp_path / "s")}
    assert build_experience_lane(base, home=str(tmp_path / "home")) is None
    lane = build_experience_lane(dict(base, experience_lane={
        "enabled": True, "staging_dir": str(tmp_path / "e"), "max_events_per_turn": 2}))
    assert lane.max_events == 2 and lane.staging_dir == str(tmp_path / "e")
    assert "work-history" in lane.prompt
    assert build_experience_lane(dict(base, experience_lane={
        "enabled": True, "max_events_per_turn": "many"}), home=str(tmp_path)) is None
    # the router built from config never carries a lane: the drain resolves it per row
    r = build_router_from_config({"mem0_capture_router": dict(base, experience_lane={
        "enabled": True, "staging_dir": str(tmp_path / "e")})})
    assert r is not None and r._experience is None


def test_default_staging_dir_is_under_the_owning_profiles_home(tmp_path):
    """Prism 6534a3730cd0: never the OS home's ~/.hermes."""
    home = tmp_path / "profiles" / "coder"
    lane = build_experience_lane({"experience_lane": {"enabled": True}}, home=str(home))
    assert lane.staging_dir == str(home / "state" / "capture-experience-staged")


def test_lane_whose_roots_collide_with_the_world_lane_is_refused(tmp_path):
    """Prism f7d7842fe156: same root (or one inside the other) => lane off."""
    world = {"staging_dir": str(tmp_path / "w"), "brain_inbox_dir": str(tmp_path / "inbox")}
    for exp in ({"staging_dir": str(tmp_path / "w")},
                {"staging_dir": str(tmp_path / "w" / "exp")},
                {"staging_dir": str(tmp_path / "e"), "brain_dir": str(tmp_path / "inbox")},
                {"staging_dir": str(tmp_path)}):
        cfg = dict(world, experience_lane=dict(exp, enabled=True))
        assert build_experience_lane(cfg, home=str(tmp_path)) is None, exp
    cfg = dict(world, experience_lane={"enabled": True, "staging_dir": str(tmp_path / "e"),
                                       "brain_dir": str(tmp_path / "brain-exp")})
    assert build_experience_lane(cfg, home=str(tmp_path)) is not None


# -- drain -----------------------------------------------------------------------

def test_drain_hands_the_queue_row_time_to_the_lane(tmp_path):
    q = CaptureQueue(str(tmp_path / "q.db"))
    key = idem_key("s", 1, TURN_USER, TURN_ASSISTANT)
    q.enqueue(key, {"user": TURN_USER, "assistant": TURN_ASSISTANT, "session_id": "s"})
    import sqlite3
    with sqlite3.connect(str(tmp_path / "q.db")) as c:
        created = c.execute("SELECT created_at FROM capture_queue").fetchone()[0]
    lane = _lane(tmp_path)
    w = CaptureDrainWorker(q, add_fn=lambda m, k: {"results": []}, recall_idem_fn=lambda k: 0,
                           scrub_fn=lambda f: (f, []), router=_router(tmp_path, FakeHTTP([GOOD])),
                           experience_lane_fn=lambda p: (lane, "on"))
    assert w.drain_once() is True
    assert q.counts()["done"] == 1
    files = list((tmp_path / "exp-staged").glob("*/*.experience.md"))
    assert len(files) == 1
    want = datetime.fromtimestamp(created, tz=timezone.utc).isoformat()
    assert f"occurred_at: {want}" in files[0].read_text(encoding="utf-8-sig")


# -- drain: one drain, several profiles (Prism ee59ccf93c39) ----------------------

def _profile_home(root, name, lane_on):
    home = root if name == "default" else root / "profiles" / name
    home.mkdir(parents=True, exist_ok=True)
    cfg = {"mem0_capture_router": {"enabled": True, "staging_dir": str(home / "world-staged"),
                                   "brain_inbox_dir": str(home / "world-inbox"),
                                   "experience_lane": {"enabled": lane_on}}}
    (home / "mem0.json").write_text(json.dumps(cfg), encoding="utf-8")
    return home, cfg


def _staged(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*.experience.md"))


def test_drain_applies_each_rows_own_profile_lane_in_both_owner_orders(tmp_path, monkeypatch):
    for owner in ("alpha", "beta"):
        root = tmp_path / owner / "root"
        monkeypatch.setenv("HERMES_HOME", str(root))
        homes = {"alpha": _profile_home(root, "alpha", True), "beta": _profile_home(root, "beta", False)}
        assert experience_lane_for_profile("alpha")[1] == "on"
        assert experience_lane_for_profile("beta") == (None, "off")
        # the drain owner's router comes from the OWNER's config (lane on or off there)
        router = build_router_from_config(homes[owner][1])
        router._extractor = BridgeExtractor(http_fn=FakeHTTP([GOOD]), auth_fn=lambda ref: "x")
        q = CaptureQueue(str(tmp_path / owner / "q.db"))
        for i, prof in enumerate(("alpha", "beta", "ghost", None)):
            payload = {"user": TURN_USER, "assistant": TURN_ASSISTANT, "session_id": "s"}
            if prof:
                payload["profile"] = prof
            q.enqueue(idem_key("s", i, TURN_USER, TURN_ASSISTANT), payload)
        w = CaptureDrainWorker(q, add_fn=lambda m, k: {"results": []}, recall_idem_fn=lambda k: 0,
                               scrub_fn=lambda f: (f, []), router=router)
        while w.drain_once():
            pass
        assert q.counts()["done"] == 4
        # alpha (on) wrote exactly one file, under ITS OWN home; beta (off) wrote nothing;
        # the unresolved rows (unknown profile, no profile) skipped the lane and were counted
        staged = _staged(tmp_path / owner)
        assert len(staged) == 1, staged
        assert staged[0].startswith("root/profiles/alpha/state/capture-experience-staged/"), staged
        assert w.stats["experience_unresolved"] == 2


def test_unresolvable_profile_config_fails_closed(tmp_path, monkeypatch):
    root = tmp_path / "root"
    monkeypatch.setenv("HERMES_HOME", str(root))
    home, _ = _profile_home(root, "gamma", True)
    (home / "mem0.json").write_text("{not json", encoding="utf-8")
    assert experience_lane_for_profile("gamma") == (None, "unresolved")
    assert experience_lane_for_profile("../etc") == (None, "unresolved")
    assert experience_lane_for_profile("") == (None, "unresolved")
