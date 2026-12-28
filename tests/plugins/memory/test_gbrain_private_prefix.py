"""A gbrain page under a private slug prefix is listed only in the chats that own it (t_89413267).

Drives the real initialize(), queue_prefetch()/prefetch() and memory_search; only gbrain's HTTP answer is faked.
"""
import json
import logging

import pytest

from plugins.memory.mem0 import Mem0MemoryProvider, config_schema
from plugins.memory.mem0 import gbrain_recall as gr

PRIVATE = {"slug": "acme/x", "page_id": 1, "title": "Private Case", "score": 1.05}
PUBLIC = {"slug": "notes/y", "page_id": 2, "title": "Public Note", "score": 0.9}
KEY = {"acme/": ["111"]}
QUERY = "where did we decide the local dns split"
BOTH = ("## Local Docs (gbrain)\n- acme/x \u2014 Private Case (105%)\n- notes/y \u2014 Public Note (90%)")
PUBLIC_ONLY = "## Local Docs (gbrain)\n- notes/y \u2014 Public Note (90%)"
EARLIER = "\n(Matched to an earlier message, not this one.)"  # prefetch_on_current_turn only
UNSET = object()


class _Store:
    def search(self, **kw):
        return []


@pytest.fixture
def gbrain(monkeypatch):
    """A gbrain that answers with the first `limit` of its rows. Yields {"rows", "limits"}."""
    state = {"rows": [PRIVATE, PUBLIC], "limits": []}

    def post(base_url, path, body, headers, timeout_s, sock_state=None, lock=None):
        limit = json.loads(body)["params"]["arguments"]["limit"]
        state["limits"].append(limit)
        text = json.dumps(state["rows"][:limit])
        return 200, json.dumps({"result": {"content": [{"type": "text", "text": text}]}})

    monkeypatch.setattr(gr, "_get_token", lambda *a, **k: "t")
    monkeypatch.setattr(gr, "_http_post", post)
    return state


@pytest.fixture
def provider(monkeypatch, tmp_path, gbrain):
    def build(private=UNSET, current_turn=True, block="mem0_gbrain", **identity):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.delenv("MEM0_API_KEY", raising=False)
        leg = {"enabled": True, "url": "http://127.0.0.1:1", "creds_path": "unused"}
        if private is not UNSET:
            leg["private_slug_prefixes"] = private
        (tmp_path / "mem0.json").write_text(json.dumps({
            "host": "http://mem0.test", "admin_api_key": "k", "user_id": "u", "capture": "off",
            "prefetch_on_current_turn": current_turn, block: leg}), encoding="utf-8")
        p = Mem0MemoryProvider()
        p.initialize("s1", **identity)
        p._get_client = lambda: _Store()
        return p
    return build


def _next_turn_block(p):
    p.queue_prefetch(QUERY, session_id="s1")
    if p._prefetch_future:
        p._prefetch_future.result(timeout=5)
    handle = p.on_turn_start(2, QUERY, session_id="s1")
    return p.prefetch(QUERY, session_id="s1", turn_handle=handle)


def _docs(p):
    return [d["file"] for d in json.loads(p.handle_tool_call("memory_search", {"query": QUERY})).get("docs", [])]


@pytest.mark.parametrize("current_turn", [True, False])
@pytest.mark.parametrize("identity, listed", [
    ({"chat_id": "222"}, False),
    ({"chat_id": "222", "thread_id": "333"}, False),
    ({}, False),
    ({"chat_id": "111"}, True),
    ({"chat_id": "222", "thread_id": "111"}, True),
    ({"chat_id": 111}, True),
])
def test_only_a_listed_chat_or_thread_sees_the_page(provider, identity, listed, current_turn):
    p = provider(KEY, current_turn=current_turn, **identity)
    block = _next_turn_block(p)
    assert block.replace(EARLIER, "") == (BOTH if listed else PUBLIC_ONLY)
    assert ("acme" in block) is listed
    assert _docs(p) == (["acme/x", "notes/y"] if listed else ["notes/y"])


def test_empty_list_hides_the_page_from_every_chat(provider):
    assert _docs(provider({"acme/": []}, chat_id="111")) == ["notes/y"]


def test_nested_prefixes_need_every_matching_list(provider):
    assert _docs(provider({"acme/": ["111"], "acme/x": ["222"]}, chat_id="111")) == ["notes/y"]


def test_match_ignores_case(provider):
    assert _docs(provider({"Acme/": ["111"]}, chat_id="222")) == ["notes/y"]


def test_fallback_block_name_is_filtered_too(provider):
    assert _docs(provider(KEY, block="gbrain", chat_id="222")) == ["notes/y"]


def test_private_pages_take_no_slot(provider, gbrain):
    gbrain["rows"] = [dict(PRIVATE, slug=f"acme/{i}") for i in range(10)] + [
        dict(PUBLIC, slug=f"notes/{i}") for i in range(10)]
    p = provider(KEY, chat_id="222")
    assert _next_turn_block(p).count("- notes/") == 3  # prefetch_limit
    assert _docs(p) == [f"notes/{i}" for i in range(5)]  # search_limit


@pytest.mark.parametrize("private", [UNSET, {}])
def test_no_key_changes_neither_the_request_nor_the_output(provider, gbrain, private):
    p = provider(private, current_turn=False, chat_id="222")
    assert _next_turn_block(p) == BOTH
    assert _docs(p) == ["acme/x", "notes/y"]
    assert gbrain["limits"] == [3, 5]


@pytest.mark.parametrize("private", [None, [], "acme/", ["acme/"], {"acme/": "111"},
                                     {"acme/": None}, {"acme/": [None]}, {"": ["111"]}])
def test_malformed_value_turns_the_leg_off_with_one_error(provider, gbrain, caplog, private):
    caplog.set_level(logging.ERROR)
    p = provider(private, chat_id="111")
    assert "Local Docs" not in _next_turn_block(p)
    assert _docs(p) == []
    assert gbrain["limits"] == []
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and "mem0_gbrain.private_slug_prefixes" in errors[0]
    found = [f for f in config_schema.validate({"mem0_gbrain": {"private_slug_prefixes": private}})
             if f[:2] == ("error", "mem0_gbrain.private_slug_prefixes")]
    assert found


def test_schema_accepts_a_good_value():
    assert not [f for f in config_schema.validate({"mem0_gbrain": {"private_slug_prefixes": KEY}})
                if f[1].startswith("mem0_gbrain")]
