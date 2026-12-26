"""A card of 1,795 comments without attribution, and without the compact index (t_eb9d3edf)."""
import contextlib
import sys

import pytest

from hermes_cli import kanban_linear_out as lo
from tests.hermes_cli.linear_fake import Clock
from tests.hermes_cli.test_kanban_linear_comment_attribution import ATTR
from tests.hermes_cli.linear_busiest_card import (
    _SLOW, _check_busiest_card, _ops, _seed, _stored_meta)
from tests.hermes_cli.test_kanban_linear_large_enrollment import DEFERRED, PROFILE, _configured
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")


@_SLOW
def test_busiest_card_enrolls_and_retry_is_read_only(tmp_path, monkeypatch, all_assignees_spawnable):
    _check_busiest_card(tmp_path, monkeypatch, 1795, attributed=False)


@pytest.mark.slow_test(180, reason="seeds and enrolls a large card; 52 s alone, past 60 s under load on ci-box")
def test_default_large_unchanged_attributed_refusal(tmp_path, monkeypatch, all_assignees_spawnable):
    """Without the compact index the large profile behaves as before: plain dict on the wire, 1,537 of 1,795."""
    monkeypatch.setattr(lo, "LARGE_MAX_CARDS", 647)
    monkeypatch.setattr(lo, "LARGE_MAX_COMMENTS", 2154)
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + PROFILE + ATTR)
    with contextlib.closing(conn):
        _seed(conn, [1795])
    clock = Clock.install(monkeypatch)
    r1, _ = clock.sync(cli)
    clock.sleep(60)
    assert r1["exit"] == 3 and len(fake.comments) == 1537
    assert isinstance(_stored_meta(fake)["comments"], dict)
    start = len(fake.requests)
    assert cli("linear-sync")["exit"] == 3 and _ops(fake, start) == []
