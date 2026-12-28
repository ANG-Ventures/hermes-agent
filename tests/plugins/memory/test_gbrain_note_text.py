"""`mem0_gbrain.text_chars`: recall hands over the matched passage, for this turn's own message (t_cb71887e).

Drives the real initialize(), on_turn_start()/prefetch(), queue_prefetch() and memory_search; only gbrain's HTTP answer
and the memory store are faked. All notes are made up.
"""
import json
import threading
import time

import pytest

from plugins.memory.mem0 import Mem0MemoryProvider, config_schema
from plugins.memory.mem0 import gbrain_recall as gr

NOTES = {
    "kettle": {"slug": "office/kettle", "page_id": 1, "title": "Kettle", "score": 0.9,
               "chunk_text": "# Kettle\n\n- The tea kettle is called Bramblewick.\n- Descale it on the 9th."},
    "ferry": {"slug": "travel/ferry", "page_id": 2, "title": "Ferry", "score": 0.8,
              "chunk_text": "The wombat ferry leaves at 07:40. " * 20},
}
KETTLE_Q = "what is the tea kettle called"
FERRY_Q = "when does the wombat ferry leave"


class _Store:
    def search(self, **kw):
        return [{"memory": "a saved memory", "score": 1.0}]


@pytest.fixture
def provider(monkeypatch, tmp_path):
    """build(**leg) -> a provider whose gbrain ranks the note the query names first. `.asked`, `.gate` on it."""
    def build(current_turn=True, **leg):
        asked, gate = [], threading.Event()
        gate.set()

        def post(base_url, path, body, headers, timeout_s, state=None, lock=None):
            args = json.loads(body)["params"]["arguments"]
            asked.append(args["query"])
            gate.wait(timeout=10)
            rows = sorted(NOTES.values(), key=lambda r: r["title"].lower() not in args["query"])
            text = json.dumps(rows[:args["limit"]])
            return 200, json.dumps({"result": {"content": [{"type": "text", "text": text}]}})

        monkeypatch.setattr(gr, "_get_token", lambda *a, **k: "t")
        monkeypatch.setattr(gr, "_http_post", post)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.delenv("MEM0_API_KEY", raising=False)
        (tmp_path / "mem0.json").write_text(json.dumps({
            "host": "http://mem0.test", "admin_api_key": "k", "user_id": "u", "capture": "off", "rerank": "off",
            "prefetch_on_current_turn": current_turn, "prefetch_wait_s": 0.6,
            "mem0_gbrain": {"enabled": True, "url": "http://127.0.0.1:1", "creds_path": "unused", **leg},
        }), encoding="utf-8")
        p = Mem0MemoryProvider()
        p.initialize("s1", chat_id="222")
        p._get_client = lambda: _Store()
        p.asked, p.gate = asked, gate
        return p
    return build


def _turn(p, message):
    handle = p.on_turn_start(1, message, session_id="s1")
    out = p.prefetch(message, session_id="s1", turn_handle=handle)
    p.queue_prefetch(message, session_id="s1")
    if p._prefetch_future:
        p._prefetch_future.result(timeout=5)
    return out


def _search(p, query):
    return json.loads(p.handle_tool_call("memory_search", {"query": query}))["docs"]


def test_the_first_question_of_a_chat_gets_the_answer_not_only_the_name(provider):
    p = provider(text_chars=3000)
    out = _turn(p, KETTLE_Q)
    assert "a saved memory" in out
    assert "- office/kettle — Kettle (90%)\n  | # Kettle\n  | - The tea kettle is called Bramblewick." in out
    assert "earlier message" not in out


def test_each_turn_gets_the_documents_of_its_own_message(provider):
    p = provider(text_chars=400)
    _turn(p, KETTLE_Q)
    out = _turn(p, FERRY_Q)
    assert out.index("travel/ferry") < out.index("office/kettle") and "07:40" in out
    assert p.asked == [KETTLE_Q, FERRY_Q]  # one search per message, none after the turn


def test_memory_search_returns_the_passage(provider):
    docs = _search(provider(text_chars=3000), KETTLE_Q)
    assert docs[0]["file"] == "office/kettle" and "Bramblewick" in docs[0]["text"]


@pytest.mark.parametrize("value", [None, 0, -5, "many"])
def test_without_a_budget_recall_stays_names_only(provider, value):
    p = provider(text_chars=value)
    assert "Local Docs" not in _turn(p, KETTLE_Q)
    out = _turn(p, FERRY_Q)  # still the documents of the message before, labelled so
    assert "(Matched to an earlier message, not this one.)\n- office/kettle" in out
    assert "Bramblewick" not in out
    assert all(set(d) == {"file", "title", "score", "line", "docid"} for d in _search(p, KETTLE_Q))


def test_the_budget_covers_all_hits_together_best_first(provider):
    docs = _search(provider(text_chars=300), FERRY_Q)
    assert docs[0]["file"] == "travel/ferry" and len(docs[0]["text"]) <= 300 + len(" [cut]")
    assert docs[0]["text"].endswith(" [cut]") and "text" not in docs[1]


def test_a_private_page_gives_no_text_in_a_foreign_chat(provider):
    p = provider(text_chars=3000, private_slug_prefixes={"office/": ["111"]})
    assert "Bramblewick" not in _turn(p, KETTLE_Q) + json.dumps(_search(p, KETTLE_Q))


def test_slow_documents_never_hold_the_turn_past_its_wait(provider):
    p = provider(text_chars=3000)
    p.gate.clear()
    t0 = time.monotonic()
    handle = p.on_turn_start(1, KETTLE_Q, session_id="s1")
    out = p.prefetch(KETTLE_Q, session_id="s1", turn_handle=handle)
    waited = time.monotonic() - t0
    p.gate.set()
    assert "a saved memory" in out and "Local Docs" not in out
    assert waited < 5  # the gate holds 10 s; the wait is 0.6 s


@pytest.mark.parametrize("consumer", ["s2", "", None])
def test_note_text_stays_in_the_session_that_searched_it(provider, consumer):
    p = provider(text_chars=3000)
    handle = p.on_turn_start(1, KETTLE_Q, session_id="s1")
    out = p.prefetch(KETTLE_Q, session_id=consumer, turn_handle=handle)
    assert "a saved memory" in out and "Local Docs" not in out


def test_previous_message_recall_carries_no_note_text(provider):
    """Without prefetch_on_current_turn the waiting block belongs to no session, so a new chat could read it."""
    p = provider(current_turn=False, text_chars=3000)
    p.queue_prefetch(KETTLE_Q, session_id="s1")
    p._prefetch_future.result(timeout=5)
    out = p.prefetch("hello again", session_id="s2")
    assert "- office/kettle" in out and "Bramblewick" not in out
    assert "Bramblewick" in _search(p, KETTLE_Q)[0]["text"]


def test_an_instruction_to_act_starts_no_document_search(provider):
    p = provider(text_chars=3000)
    assert "Local Docs" not in _turn(p, "fix the tea kettle") and p.asked == []


def test_the_schema_knows_the_key():
    leg = {"enabled": True, "url": "http://127.0.0.1:1", "creds_path": "x"}
    base = {"host": "http://mem0.test", "admin_api_key": "k", "user_id": "u"}

    def levels(value):
        return {lvl for lvl, key, _ in config_schema.validate({**base, "mem0_gbrain": {**leg, "text_chars": value}})
                if key == "mem0_gbrain.text_chars"}
    assert levels(3000) == set() and levels("3000") == {"error"}
