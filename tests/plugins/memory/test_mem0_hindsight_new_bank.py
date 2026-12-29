"""A new user's bank exists only after the first write to it: the queue's look before a write must not wait for it."""

from tests.plugins.memory import test_mem0_hindsight_backend as backend
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _drain

stores, make = backend.stores, backend.make   # its fixtures


def test_the_first_writes_of_a_new_user_create_the_bank(stores, make, monkeypatch):
    """v1.3.2 answers 404 to every read of a bank that has had no write, and a write creates it."""
    _, hs, _ = stores
    p, real, banks = make("hindsight"), hs.handle, set()

    def handle(method, path, *a):
        bank = path.split("/")[4] if path.startswith("/v1/default/banks/") else None
        if bank and method == "POST":
            banks.add(bank)
        return (404, {"detail": f"Bank '{bank}' not found"}) if bank and bank not in banks else real(method, path, *a)

    monkeypatch.setattr(hs, "handle", handle)
    hs.stop()   # an outage puts the save in the queue too
    _call(p, "memory_conclude", conclusion="the NAS is at .10")
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    hs.start()
    p._consecutive_failures = 0
    _drain(p._get_capture_pipeline())
    counts = p._get_capture_pipeline()._queue.counts()
    assert (counts["done"], counts["pending"], counts["dead"]) == (2, 0, 0)
    assert banks == {"ace"} and len(hs.docs) == 2


def test_an_unknown_404_still_keeps_the_turn_queued(stores, make, monkeypatch):
    """Only the store's own word that this bank is not there counts, not a proxy's or a wrong route's 404."""
    _, hs, _ = stores
    p = make("hindsight")
    monkeypatch.setattr(hs, "handle", lambda *a: (404, {"detail": "Bank 'other' not found"}))
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    _drain(p._get_capture_pipeline())
    assert p._get_capture_pipeline()._queue.counts()["pending"] == 1
    assert not [c for c in hs.calls if c[0] == "POST" and c[1].endswith("/memories")]
