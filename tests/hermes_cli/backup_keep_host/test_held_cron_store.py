"""``hermes import --keep-host`` of the undo point of an agent that had no cron store, while another process holds this agent's."""

import contextlib
import sqlite3

from cron import jobs as cj
from cron import runtime_state as rs

from .helpers import _backup, _import, _run, _undo_point


def test_a_held_cron_store_ends_in_the_refusal_not_a_traceback(homes, monkeypatch, capsys):
    src, dst, tmp = homes
    _import(monkeypatch, dst, _backup(monkeypatch, src, tmp / "src.zip"), keep_host=True)
    archive = _undo_point(dst)
    monkeypatch.setenv("HERMES_HOME", str(dst))
    with cj.use_cron_store(dst):
        cj.create_job(prompt="p", schedule="every 5m", name="mine")
    rs.release_anchor(dst / "cron")
    revived = []
    monkeypatch.setattr("hermes_cli.backup._revive_gateway_after_import", revived.append)

    with contextlib.closing(sqlite3.connect(dst / "cron/runtime_state.db", isolation_level=None)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        assert _run(monkeypatch, dst, archive, keep_host=True) == 1

    out = capsys.readouterr().out
    assert "removing files the backup does not have: cannot check cron retirements: database is locked" in out
    assert "The restore did not finish. To put this agent back: hermes import " in out
    assert (dst / "cron/jobs.json").exists()
    assert not revived  # a stopped gateway would run the jobs this restore was to remove

    assert _run(monkeypatch, dst, archive, keep_host=True) is None  # the holder is gone
    assert revived == [dst]
