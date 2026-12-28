"""``hindsight_key_refresh`` (t_920b1672): a rotated or rolled back Hindsight key reaches a running client on its next 401."""

import json
import logging
import threading

import pytest

from agent.redact import redact_sensitive_text
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _drain, make, stores  # noqa: F401


@pytest.fixture
def gate(stores):  # noqa: F811
    """The fake store accepts one key, ``gate["key"]``, and counts what it was sent."""
    _, hs, home = stores
    state, handle = {"key": "hs-key", "home": home}, hs.handle

    def keyed(method, path, body, params):
        return handle(method, path, body, params) if state["sent"]()[-1] == state["key"] else (401, {"detail": "Invalid API key"})
    state["sent"] = lambda: [c[4].get("Authorization", "").removeprefix("Bearer ") for c in hs.calls]
    hs.handle = keyed
    return state


def _file(gate, **change):
    path = gate["home"] / "mem0.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **change}))


@pytest.mark.parametrize("backend,recall", [("hindsight", None), (None, "hindsight")])
def test_a_new_key_and_the_old_one_again_each_cost_one_retry(stores, make, gate, caplog, backend, recall):  # noqa: F811
    _, hs, _ = stores
    hs.retain({"document_id": "row-1", "content": "the NAS is at .10"})
    p = make(backend, recall, hindsight_key_refresh=True)
    want = [{"id": "row-1", "memory": "the NAS is at .10"}]

    def search():
        return [{k: r[k] for k in ("id", "memory")} for r in _call(p, "mem0_search", query="NAS")["results"]]
    with caplog.at_level(logging.DEBUG):
        for old, new in (("hs-key", "hs-key-2"), ("hs-key-2", "hs-key")):   # the second: rolled back
            gate["key"] = new
            _file(gate, hindsight_api_key=new)
            n = len(hs.calls)
            if recall:   # its ids are mem0's: only the store's own log shows who answered
                p._recall_client.search(query="NAS", filters={})
                p._recall_client.search(query="NAS", filters={})
            else:
                assert search() == want and search() == want
            assert gate["sent"]()[n:] == [old, new, new]
    assert "hs-key" not in caplog.text


def test_the_refreshed_key_is_masked_like_the_first(gate, request, monkeypatch):
    monkeypatch.setattr("agent.redact_vault_values._CREDENTIAL_REDACTION_VALUES", {})
    first, second = "e2e" + "5c1d" * 15 + "f", "e2e" + "2b8e" * 15 + "s"   # no vendor prefix: only registration masks them
    p = request.getfixturevalue("make")("hindsight", hindsight_key_refresh=True, hindsight_api_key=first)
    assert first not in redact_sensitive_text(f"the value is {first} here", force=True)
    assert second in redact_sensitive_text(f"the value is {second} here", force=True)
    gate["key"] = second
    _file(gate, hindsight_api_key=second)
    assert "error" not in _call(p, "mem0_search", query="NAS")
    assert second not in redact_sensitive_text(f"the value is {second} here", force=True)


def test_a_save_thread_masks_the_new_key_for_its_own_profile(gate, request, monkeypatch, tmp_path):
    """One gateway, started as profile A, serves profile B. B's save thread, which has no profile bound, meets the first 401."""
    monkeypatch.setattr("agent.redact_vault_values._CREDENTIAL_REDACTION_VALUES", {})
    first, second = "e2e" + "5c1d" * 15 + "f", "e2e" + "2b8e" * 15 + "s"
    b = gate["home"]                       # where ``make`` writes mem0.json
    a = tmp_path / "profile-a"
    a.mkdir()
    (b / "state").mkdir()
    (b / "state" / "secret-guard-off").touch()   # the mask that reads mem0.json itself: here the registration alone counts
    bound = set_hermes_home_override(b)
    try:
        p = request.getfixturevalue("make")("hindsight", hindsight_key_refresh=True, hindsight_api_key=first)
        monkeypatch.setenv("HERMES_HOME", str(a))
        gate["key"] = second
        _file(gate, hindsight_api_key=second)
        saver = threading.Thread(target=lambda: p._get_client().add([{"role": "user", "content": "the NAS is at .10"}]))
        saver.start()
        saver.join(30)
        assert gate["sent"]() == [first, second]
        assert second not in redact_sensitive_text(f"the value is {second} here", force=True)
    finally:
        reset_hermes_home_override(bound)
    assert second in redact_sensitive_text(f"the value is {second} here", force=True)   # A does not have this key


def test_one_retry_at_most_and_none_without_a_new_key(stores, make, gate):  # noqa: F811
    p = make("hindsight", hindsight_key_refresh=True)
    gate["key"] = "nobody has it"
    assert "error" in _call(p, "mem0_search", query="NAS")
    assert gate["sent"]() == ["hs-key"]                     # the file has the refused key
    _file(gate, hindsight_api_key="hs-key-2")
    assert "error" in _call(p, "mem0_search", query="NAS")
    assert gate["sent"]() == ["hs-key", "hs-key", "hs-key-2"]
    (gate["home"] / "mem0.json").write_text('{"hindsight_api')   # half written
    assert "error" in _call(p, "mem0_search", query="NAS")
    assert gate["sent"]()[3:] == ["hs-key-2"]


@pytest.mark.parametrize("change", [{"hindsight_host": "http://127.0.0.1:9"}, {"hindsight_bank": "other", "pin_user_id": True}])
def test_a_key_written_for_another_address_is_never_sent(stores, make, gate, change):  # noqa: F811
    p = make("hindsight", hindsight_key_refresh=True)
    gate["key"] = "hs-key-2"
    _file(gate, hindsight_api_key="hs-key-2", **change)
    assert "error" in _call(p, "mem0_search", query="NAS")
    assert gate["sent"]() == ["hs-key"]


def test_a_queued_save_lands_once_after_the_rotation(stores, make, gate):  # noqa: F811
    _, hs, _ = stores
    p = make("hindsight", hindsight_key_refresh=True)
    gate["key"] = "hs-key-2"                                # the store changed first, the file not yet
    _call(p, "mem0_conclude", conclusion="the NAS is at .10")
    _drain(p._get_capture_pipeline())
    counts = p._get_capture_pipeline()._queue.counts()
    assert (counts["pending"], counts["dead"], hs.docs) == (1, 0, {})
    _file(gate, hindsight_api_key="hs-key-2")
    p._consecutive_failures = 0
    _drain(p._get_capture_pipeline())
    counts = p._get_capture_pipeline()._queue.counts()
    assert (counts["pending"], counts["dead"], len(hs.docs)) == (0, 0, 1)
    assert len({d["document_id"] for c in hs.calls if c[0] == "POST" and c[1].endswith("/memories") for d in c[2]["items"]}) == 1


def test_off_by_default(stores, make, gate):  # noqa: F811
    p = make("hindsight")
    gate["key"] = "hs-key-2"
    _file(gate, hindsight_api_key="hs-key-2")
    assert "error" in _call(p, "mem0_search", query="NAS")
    assert gate["sent"]() == ["hs-key"]
