"""Tests for the experience lane (work-history events with identifiers kept).

Run: PYTHONPATH=<worktree>/plugins/memory/mem0 pytest plugins/memory/mem0/test_capture_experience.py -q

No network, no 1Password: the bridge is a fake http_fn, as in test_capture_router.py.
"""
import json
from datetime import datetime, timezone

import capture_experience as ce
from capture_router import BridgeExtractor, CaptureRouter, build_router_from_config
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
                 "https://github.com/o/r/pull/5"):
        assert ce.has_identifier(text), text
    for text in ("I like dark roast coffee", "it took 12 minutes at 3 pm", "deadbeef",
                 "set the thermostat to 68"):
        assert not ce.has_identifier(text), text


def test_id_guard_keeps_verbatim_and_rephrased_ids_drops_invented_ones():
    src = TURN_USER + "\n" + TURN_ASSISTANT
    assert ce.id_in_source("3f9c2ab7", src)
    assert ce.id_in_source("hermes-agent#1320", src)      # anchors 1320 present
    assert not ce.id_in_source("#1321", src)               # invented number
    assert not ce.id_in_source("3f9c2ab7e1", src)          # "completed" sha
    assert not ce.id_in_source("some-branch", src)         # no anchor, not verbatim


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
    path = tmp_path / "exp-staged" / "2026-12-08" / "t1.md"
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


# -- config ----------------------------------------------------------------------

def test_build_router_lane_default_off_and_bad_block_keeps_router(tmp_path):
    base = {"mem0_capture_router": {"enabled": True, "staging_dir": str(tmp_path / "s")}}
    r = build_router_from_config(base)
    assert r is not None and r._experience is None
    on = {"mem0_capture_router": dict(base["mem0_capture_router"], experience_lane={
        "enabled": True, "staging_dir": str(tmp_path / "e"), "max_events_per_turn": 2})}
    r = build_router_from_config(on)
    assert r._experience is not None and r._experience.max_events == 2
    assert "work-history" in r._experience.prompt
    bad = {"mem0_capture_router": dict(base["mem0_capture_router"], experience_lane={
        "enabled": True, "max_events_per_turn": "many"})}
    r = build_router_from_config(bad)
    assert r is not None and r._experience is None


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
                           scrub_fn=lambda f: (f, []), router=_router(tmp_path, FakeHTTP([GOOD]), lane))
    assert w.drain_once() is True
    assert q.counts()["done"] == 1
    files = list((tmp_path / "exp-staged").glob("*/*.md"))
    assert len(files) == 1
    want = datetime.fromtimestamp(created, tz=timezone.utc).isoformat()
    assert f"occurred_at: {want}" in files[0].read_text(encoding="utf-8-sig")
