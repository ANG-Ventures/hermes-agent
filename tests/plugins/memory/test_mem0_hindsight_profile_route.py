"""Whole saved documents through ``GET /ext/fleet/profile`` (backend: hindsight), and the fact reads that stand in for it
on a store that is older than the route or has it switched off."""
import pytest

from tests.plugins.memory import test_mem0_hindsight_backend as backend

stores, make = backend.stores, backend.make   # its fixtures

ROUTE, LIST = "/ext/fleet/profile", "/v1/default/banks/ace/memories/list"
OLD_STORE, SWITCHED_OFF = (404, {"detail": "Not Found"}), (200, {"enabled": False})
TYPED = "typed: the NAS is at .10, the UPS is a PR3000"
AT = "2026-12-22T00:00:00+00:00"


class _Profiled(backend._Hindsight):
    profile = OLD_STORE   # what the route answers

    def handle(self, method, path, body, params):
        return self.profile if (method, path) == ("GET", ROUTE) else super().handle(method, path, body, params)


@pytest.fixture
def hs(stores):
    """Document d: two extracted facts of agent apollo. Document e: one of agent other."""
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "the NAS is at .10\nthe UPS is a PR3000", "tags": ["agent_id:apollo"], "metadata": {"k": "v"}})
    hs.retain({"document_id": "e", "content": "the DNS is AdGuard", "tags": ["agent_id:other"]})
    return hs


@pytest.fixture(autouse=True)
def profiled_store(monkeypatch):
    monkeypatch.setattr(backend, "_Hindsight", _Profiled)


@pytest.fixture
def client(hs, make):
    client = make("hindsight")._get_client()
    hs.calls.clear()
    return client


def _items(*texts):
    return 200, {"enabled": True, "items": [{"id": f"f{i}", "document_id": "d", "text": t, "metadata": {"k": "v"}, "mentioned_at": AT}
                                            for i, t in enumerate(texts)]}


def _row(doc, text, **metadata):
    return {"id": doc, "created_at": AT, "metadata": metadata, "score": 0, "memory": text}


def _reads(hs, path):
    return [c[3] for c in hs.calls if c[1] == path]


def test_the_listing_shows_what_the_route_answers(hs, client):
    hs.profile = _items(TYPED)
    assert client.get_all(filters={"agent_id": "apollo"}, limit=7, offset=3) == {"results": [_row("d", TYPED, k="v")]}
    assert _reads(hs, ROUTE) == [{"bank_id": "ace", "agent_id": "apollo", "limit": "7", "offset": "3"}] and not _reads(hs, LIST)


def test_a_listing_the_route_answers_empty_is_empty(hs, client):
    """The store withheld what it has; the facts must not be shown in its place."""
    hs.profile = _items()
    assert client.get_all() == {"results": []} and not _reads(hs, LIST)


@pytest.mark.parametrize("answer", [OLD_STORE, SWITCHED_OFF], ids=["older-store", "switched-off"])
def test_without_the_route_the_listing_is_made_of_the_facts(hs, client, answer):
    hs.profile = answer
    d, e = _row("d", "the NAS is at .10 the UPS is a PR3000", k="v"), _row("e", "the DNS is AdGuard")
    assert client.get_all() == {"results": [d, e]}
    assert client.get_all(filters={"agent_id": "apollo"}, limit=7) == {"results": [d]}
    assert client.get_all(limit=2, offset=2) == {"results": [e]}
    assert _reads(hs, LIST)[1] == {"limit": "7", "offset": "0", "tags": "agent_id:apollo", "tags_match": "any_strict"}


def test_one_document_is_what_the_route_answers(hs, client):
    hs.profile = _items(TYPED)
    assert client.get("d") == _row("d", TYPED, k="v")
    assert _reads(hs, ROUTE) == [{"bank_id": "ace", "document_id": "d"}] and not _reads(hs, LIST)


def test_one_document_the_route_does_not_have_is_not_read_from_its_live_facts(hs, client):
    """Its forgotten facts are still looked up, so that a forgotten memory is named as such."""
    hs.profile = _items()
    assert client.get("d") == {"id": "d", "memory": "", "metadata": {}} and client.get("none") == {}
    assert {r.get("state") for r in _reads(hs, LIST)} == {"invalidated"}


@pytest.mark.parametrize("answer", [OLD_STORE, SWITCHED_OFF], ids=["older-store", "switched-off"])
def test_without_the_route_one_document_is_made_of_its_facts(hs, client, answer):
    hs.profile = answer
    assert client.get("d") == _row("d", "the NAS is at .10 the UPS is a PR3000", k="v")
    assert [r.get("document_id") for r in _reads(hs, LIST)] == ["d"]


@pytest.mark.parametrize("read", [lambda c: c.get_all(), lambda c: c.get("d")], ids=["listing", "one-document"])
@pytest.mark.parametrize("answer, said", [((500, {"detail": "Not Found"}), "HTTP 500"), ((404, {"detail": "bank not found"}), r"\(404\)"),
                                          ((404, {}), r"\(404\)")], ids=["500", "404-other-detail", "404-no-detail"])
def test_any_other_error_of_the_route_is_raised(hs, client, read, answer, said):
    hs.profile = answer
    with pytest.raises(RuntimeError, match=said):
        read(client)
    assert not _reads(hs, LIST)


def test_a_fact_route_that_is_missing_too_is_an_error_and_not_an_empty_listing(hs, client):
    hs.no_route = "GET"
    with pytest.raises(RuntimeError, match=r"\(404\)"):
        client.get_all()
