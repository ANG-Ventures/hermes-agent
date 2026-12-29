"""D2 P1: the body projection and every board writer, with no placement cutover."""
import sqlite3

import pytest

from hermes_cli import kanban_db as kb, record_switch
from hermes_cli import kanban_db_attrs as attrs
from hermes_cli import kanban_records as records
from tests.hermes_cli import test_kanban_linear_in as inbound
from tests.hermes_cli import test_kanban_placement_block as placement
from tests.hermes_cli.test_kanban_linear_out import board, held, lo  # noqa: F401


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(record_switch, "mode", lambda name: "on" if name == "attrs" else "off")


def pairs(conn, tid):
    return [(r.name, r.value) for r in attrs.read_attrs(conn, tid) if r.source == "body"]


@pytest.mark.parametrize("seconds", [(1, 2, 3), (1, 1, 1)], ids=["19a7dcbbac5d", "684d614a0548"])
def test_latest_host(board, seconds, monkeypatch):
    _, conn = board
    for second, host in zip(seconds, ("ci-a", "ci-b", "ci-a")):
        monkeypatch.setattr(attrs.time, "time", lambda: second)
        attrs.set_attr(conn, "t", "host", host, source="reroute")
    assert attrs.requirements(conn, "t").host == "ci-a"


def test_remove_canonical_00a7855473be(board):
    _, conn = board
    attrs.set_attr(conn, "t", "repo", " Org/Repo ", source="flag")
    assert attrs.read_attrs(conn, "t")[0].value == "org/repo"
    assert attrs.remove_attr(conn, "t", "repo", " Org/Repo ") == 1
    assert not attrs.read_attrs(conn, "t")
