"""Fork canary: memory_remember's duplicate check embeds through the fleet embeddings door (t_aca4c736).

The door spends free grant credit first. A merge that restores the hard-coded api.openai.com URL turns no other
test red and puts the spend back on the shared OPENAI_API_KEY. So does a "helpful" direct retry when the door
answers 503.

The tool is called through the real dispatcher. A loopback server plays the mem0 store; only the embeddings
request is answered in-process, whichever host it names, so a request to the wrong host is recorded, not sent.
"""

import io
import json
import logging
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from tests.fork_canaries._fake_mem0 import FakeMem0, write_home

DOOR = "http://127.0.0.1:18829/c/dedup/v1/embeddings"
DIRECT = "https://api.openai.com/v1/embeddings"
STORED = "Ace uses Alfred, not Raycast."
SIMILAR = "Ace uses Alfred rather than Raycast."


@pytest.fixture
def lane(tmp_path, monkeypatch):
    """``lane.embeds`` holds (url, authorization, body) of every embeddings request; ``lane.status`` answers them."""
    store = FakeMem0()
    home = tmp_path / "user" / ".hermes"
    write_home(home, monkeypatch, store.url, capture="off")
    with (home / "config.yaml").open("a", encoding="utf-8") as fh:
        fh.write("  background_review_mem0_write: true\n")
    monkeypatch.setenv("OPENAI_API_KEY", "direct-key")
    monkeypatch.delenv("OPENAI_ELR_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_ELR_KEY", raising=False)
    monkeypatch.delenv("OPENAI_DOOR_KEY_DEDUP", raising=False)

    store.embeds, store.status = [], 200
    real_urlopen = urllib.request.urlopen

    def urlopen(request, *args, **kwargs):
        if not request.full_url.endswith("/embeddings"):
            return real_urlopen(request, *args, **kwargs)
        body = json.loads(request.data)
        store.embeds.append((request.full_url, request.get_header("Authorization"), body))
        if store.status != 200:
            raise urllib.error.HTTPError(request.full_url, store.status, "embeddings_pool_unavailable",
                                         {"Retry-After": "30"}, io.BytesIO(b"{}"))
        return io.BytesIO(json.dumps({"data": [{"embedding": [1.0, 0.0]} for _ in body["input"]]}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    # A relay lane's opener (this machine only, no proxy, no redirect); the store's requests do not use it.
    monkeypatch.setattr("agent.fork_ext.loopback_transport.loopback_opener", lambda *_a: SimpleNamespace(open=urlopen))
    from tools import mem0_remember_tool
    from tools.registry import invalidate_check_fn_cache
    invalidate_check_fn_cache()
    mem0_remember_tool._providers.clear()
    yield store
    mem0_remember_tool._providers.clear()
    invalidate_check_fn_cache()
    store.close()


def _wire_door(monkeypatch, base="http://127.0.0.1:18829/v1"):
    monkeypatch.setenv("OPENAI_ELR_BASE_URL", base)
    monkeypatch.setenv("OPENAI_ELR_KEY", "door-key")


def _remember(fact):
    from tools.calls import handle_function_call
    from tools.skill_provenance import reset_current_write_origin, set_current_write_origin

    token = set_current_write_origin("background_review")
    try:
        return json.loads(handle_function_call("memory_remember", {"fact": fact}))
    finally:
        reset_current_write_origin(token)


@pytest.mark.parametrize("base", ["http://127.0.0.1:18829/v1", "http://127.0.0.1:18829/v1/", "http://127.0.0.1:18829"])
def test_duplicate_check_goes_through_the_door(lane, monkeypatch, base):
    # RED if _dedup_embed names api.openai.com again or sends OPENAI_API_KEY.
    _wire_door(monkeypatch, base)
    assert _remember(STORED)["verdict"] == "stored"
    assert _remember(SIMILAR)["verdict"] == "deduped_similar"  # the door's vectors decided it
    assert lane.embeds == [(DOOR, "Bearer door-key", {"model": "text-embedding-3-small", "input": [SIMILAR, STORED]})]


@pytest.mark.parametrize("own, sent", [("dedup-key", "dedup-key"), ("", "door-key"), ("  ", "door-key")])
def test_the_duplicate_check_has_a_door_key_of_its_own(lane, monkeypatch, caplog, own, sent):
    # t_9d9a28c2. RED if the check sends the agents' chat key while OPENAI_DOOR_KEY_DEDUP is set.
    _wire_door(monkeypatch)
    monkeypatch.setenv("OPENAI_DOOR_KEY_DEDUP", own)
    lane.status = 503  # the path that logs
    with caplog.at_level(logging.DEBUG):
        assert _remember(STORED)["verdict"] == "stored"
        assert _remember(SIMILAR)["verdict"] == "stored"
    assert [(url, auth) for url, auth, _ in lane.embeds] == [(DOOR, f"Bearer {sent}")]
    assert "embeddings door failed" in caplog.text
    assert "dedup-key" not in caplog.text and "door-key" not in caplog.text


def test_a_door_failure_is_logged_once_and_never_retried_direct(lane, monkeypatch, caplog):
    # RED if a door failure falls back to the direct URL, or stops the write (today's fail-open on an OpenAI error).
    _wire_door(monkeypatch)
    lane.status = 503
    assert _remember(STORED)["verdict"] == "stored"
    with caplog.at_level(logging.WARNING, logger="plugins.memory.mem0"):
        assert _remember(SIMILAR)["verdict"] == "stored"
    assert [url for url, _, _ in lane.embeds] == [DOOR]
    lines = [r.getMessage() for r in caplog.records if "embeddings door" in r.getMessage()]
    assert len(lines) == 1 and "503" in lines[0]
    assert "door-key" not in caplog.text


def test_an_unusable_door_url_does_not_stop_the_write(lane, monkeypatch):
    _wire_door(monkeypatch, "door-host/v1")  # no scheme: urllib refuses to build the request
    assert _remember(STORED)["verdict"] == "stored"
    assert _remember(SIMILAR)["verdict"] == "stored"
    assert lane.embeds == []


@pytest.mark.parametrize("base", ["https://relay.example/v1", "http://192.168.1.20:18829/v1"])
def test_an_off_host_door_gets_neither_the_key_nor_the_text(lane, monkeypatch, caplog, base):
    # t_8a7e6c81. RED if the caller key and the stored facts go wherever OPENAI_ELR_BASE_URL points.
    _wire_door(monkeypatch, base)
    assert _remember(STORED)["verdict"] == "stored"
    with caplog.at_level(logging.WARNING, logger="plugins.memory.mem0"):
        assert _remember(SIMILAR)["verdict"] == "stored"
    assert lane.embeds == []
    assert "OPENAI_ELR_BASE_URL" in caplog.text and "door-key" not in caplog.text


@pytest.mark.parametrize("only", [None, "OPENAI_ELR_BASE_URL", "OPENAI_ELR_KEY"])
def test_without_both_door_variables_the_direct_call_is_unchanged(lane, monkeypatch, only):
    if only:
        monkeypatch.setenv(only, "http://127.0.0.1:18829/v1" if only.endswith("URL") else "door-key")
    assert _remember(STORED)["verdict"] == "stored"
    assert _remember(SIMILAR)["verdict"] == "deduped_similar"
    assert [(url, auth) for url, auth, _ in lane.embeds] == [(DIRECT, "Bearer direct-key")]
