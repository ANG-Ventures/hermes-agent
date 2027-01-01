"""Capture in a process that serves several profiles: each profile's own MEM0_CAPTURE decides, in the turn and on the drain
thread, and a queued turn is stored under the agent that had it, whichever profile's worker sends it (t_de54eed8)."""
import json
import threading
from contextlib import contextmanager

import pytest

from agent import secret_scope
from plugins.memory.mem0 import Mem0MemoryProvider
from plugins.memory.mem0.capture_drain import CaptureDrainWorker
from tests.plugins.memory import test_mem0_hindsight_backend as backend
from hermes_constants import reset_hermes_home_override, set_hermes_home_override

stores, make = backend.stores, backend.make   # its fixtures
REAL_START = CaptureDrainWorker.start         # the fixtures switch it off


@pytest.fixture
def served(stores, make):
    """The launch profile captures; ``served(MEM0_CAPTURE)`` is a provider of the profile argus beside it, whose setting
    is in its .env only, and the scope its turns run in."""
    _, _, home = stores
    launch = make("hindsight")
    other = home / "profiles" / "argus"
    other.mkdir(parents=True)
    cfg = json.loads((home / "mem0.json").read_text())
    (other / "mem0.json").write_text(json.dumps({k: v for k, v in cfg.items() if k not in ("capture", "agent_id")}))

    @contextmanager
    def scope(capture):
        home_token = set_hermes_home_override(str(other))
        token = secret_scope.set_secret_scope({"MEM0_CAPTURE": capture, "MEM0_AGENT_ID": "argus"}, profile_home=str(other))
        try:
            yield
        finally:
            secret_scope.reset_secret_scope(token)
            reset_hermes_home_override(home_token)

    def build(capture):
        with scope(capture):
            p = Mem0MemoryProvider()
            p.initialize("s")
        return p, scope(capture)

    secret_scope.set_multiplex_active(True)
    build.launch = launch
    yield build
    secret_scope.set_multiplex_active(False)


@pytest.mark.parametrize("capture, queued", [("off", 0), ("auto", 1)])
def test_a_served_profiles_own_setting_decides(served, capture, queued):
    p, scope = served(capture)
    with scope:
        p.sync_turn("the NAS is at .10", "noted", session_id="s")
        assert p._get_capture_pipeline()._queue.counts()["pending"] == queued


def test_the_drain_thread_keeps_the_setting_of_its_own_profile(served, monkeypatch):
    """Started from outside the scope, as a promoted standby is: it must not lease turns on the launch profile's setting."""
    p, scope = served("off")
    with scope:
        worker = p._get_capture_pipeline()._worker
    kinds, done = [], threading.Event()

    def loop(self, stop_event):
        kinds.append(self._leasable_kinds())
        done.set()
    monkeypatch.setattr(CaptureDrainWorker, "_loop", loop)
    worker._become_owner_locked()
    assert done.wait(10) and kinds == [("conclude",)]


def test_a_profile_with_capture_off_does_not_hold_up_the_turns_of_another(served, monkeypatch):
    """It drains its own queued saves; the launch profile's worker still gets a thread of its own."""
    p, scope = served("off")
    with scope:
        off = p._get_capture_pipeline()._worker
    on = served.launch._get_capture_pipeline()._worker
    release, ran = threading.Event(), set()

    def loop(self, stop_event):
        ran.add(self)
        release.wait(10)
    monkeypatch.setattr(CaptureDrainWorker, "_loop", loop)
    monkeypatch.setattr(CaptureDrainWorker, "start", REAL_START)
    off.start()
    on.start()
    release.set()
    for worker in (off, on):
        worker._thread.join(10)
    assert ran == {off, on}


def test_a_turn_is_stored_under_the_agent_that_had_it(stores, make):
    _, hs, _ = stores
    make("hindsight").sync_turn("the NAS is at .10", "noted", session_id="s")
    drainer = make("hindsight", agent_id="aegis")
    drainer._get_capture_pipeline()._worker.drain_once()
    assert ["agent_id:apollo" in d["tags"] for d in hs.docs.values()] == [True]
