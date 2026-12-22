"""Fork canary: ``web_extract`` stops calling a backend that is out of credits (audit L06).

Surface: ``tools/web_tools_extract.py::_breaker_extract`` (upstream's file), the only place page extraction
consults ``tools/web_backend_breaker.py`` (fork-only). The search half is held by
``tests/tools/test_web_backend_breaker.py``; without the extract half every page read pays a doomed call to the
dead vendor first, and nothing fails.
"""

from __future__ import annotations

import json

import pytest

from tests.tools.test_web_backend_breaker import PAYMENT, Provider, setup  # noqa: F401 -- ``setup`` is a fixture
from tools import web_backend_breaker as bb
from tools import web_tools

_PAGE = [{"content": "page text", "error": None}]


class _Dead(Provider):
    """A vendor whose extract call itself is refused (billing), as firecrawl's client raises it."""

    def extract(self, urls, **kwargs):
        self.calls.append(self.name)
        if self._extract == "dead":
            raise RuntimeError(PAYMENT)
        return [dict(r, url=u) for r, u in zip(self._extract * len(urls), urls)]


async def _read(url):
    out = json.loads(await web_tools.web_extract_tool([url]))
    assert out["results"][0]["content"] == "page text", out


@pytest.mark.asyncio
async def test_dead_backend_is_tried_once_then_skipped(setup):  # noqa: F811
    """RED-PROVABLE: in ``_breaker_extract`` drop the ``open_until`` read, or the ``record_failure`` call in its
    ``except Exception``: the second page read calls firecrawl again."""
    calls, providers, _cfg, _home = setup
    providers.update(firecrawl=_Dead("firecrawl", calls, extract="dead"), exa=Provider("exa", calls, extract=_PAGE))
    await _read("https://a.example/1")
    await _read("https://a.example/2")
    assert calls == ["firecrawl", "exa", "exa"]


@pytest.mark.asyncio
async def test_a_recovered_backend_closes_the_outage(setup, monkeypatch):  # noqa: F811
    """RED-PROVABLE: drop ``record_success`` in ``_breaker_extract``: a vendor that answers again stays listed as
    dead, so its next outage is not announced as a new one."""
    calls, providers, _cfg, _home = setup
    vendor = _Dead("firecrawl", calls, extract="dead")
    providers.update(firecrawl=vendor, exa=Provider("exa", calls, extract=_PAGE))
    now = [1_000_000.0]
    monkeypatch.setattr(bb.time, "time", lambda: now[0])
    await _read("https://a.example/1")
    now[0] += 3601  # cooldown over, credits refilled
    vendor._extract = _PAGE
    await _read("https://a.example/2")
    assert calls == ["firecrawl", "exa", "firecrawl"]
    assert bb.record_failure("firecrawl", PAYMENT) is True, "the next outage was not a new episode"
