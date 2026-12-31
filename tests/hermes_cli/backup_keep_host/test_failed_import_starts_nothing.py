"""An import that did not finish never starts a stopped gateway: it would run on what the import left behind."""

import contextlib
import sqlite3
import zipfile

import pytest

import hermes_cli.gateway_setup_service as service_setup
from cron import jobs as cj
from cron import runtime_state as rs

from .helpers import _backup, _run


@contextlib.contextmanager
def _held(db):
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        yield


def _archive_with(archive, extra, drop=()):
    """*archive* without the members in *drop* and with *extra* added."""
    out = archive.with_name("pre-transfer-edited.zip" if _UNDO.items() <= extra.items() else "edited.zip")
    with zipfile.ZipFile(archive) as src, zipfile.ZipFile(out, "w") as dst:
        for name in src.namelist():
            if name not in drop:
                dst.writestr(name, src.read(name))
        for name, data in extra.items():
            dst.writestr(name, data)
    return out


# An undo point: any other backup without a job list is refused before the first write where there are jobs.
_UNDO = {".keep-host-profiles.json": b"[]"}
# id: (held database, archive members dropped, archive members added, keep_host, what the import reports)
_REFUSALS = {
    "prune-refused": ("cron/runtime_state.db", ["cron/jobs.json"], _UNDO, True, "removing files the backup does not have"),
    "cron-replacement-refused": ("cron/runtime_state.db", [], {}, True, "  cron: "),
    "cron-replacement-refused-plain": ("cron/runtime_state.db", [], {}, False, "  cron: "),
    "cron-pair-refused": (None, ["cron/jobs.json"], {**_UNDO, "cron/runtime_state.db": b""}, True, "has no jobs.json"),
    "database-not-put-back": ("state.db", [], {}, True, "  state.db: "),
    "member-refused": (None, [], {"../outside.txt": b"x"}, False, "path traversal blocked"),
    "external-file-refused": (None, [], {"_external/.other/a.json": b"{}"}, False, "no installed memory provider"),
}


@pytest.mark.parametrize("held, drop, extra, keep_host, reported", _REFUSALS.values(), ids=_REFUSALS)
def test_an_import_that_did_not_finish_starts_no_gateway(
        homes, monkeypatch, capsys, held, drop, extra, keep_host, reported):
    src, dst, tmp = homes
    archive = _archive_with(_backup(monkeypatch, src, tmp / "src.zip"), extra, drop)
    monkeypatch.setenv("HERMES_HOME", str(dst))
    with cj.use_cron_store(dst):
        cj.create_job(prompt="p", schedule="every 5m", name="mine")
    rs.release_anchor(dst / "cron")
    monkeypatch.setattr(rs, "BUSY_TIMEOUT_S", 0.2)
    started = []  # the service start itself, so every way to it counts
    monkeypatch.setattr(service_setup, "ensure_gateway_service", lambda **kw: started.append(kw))

    with _held(dst / held) if held else contextlib.nullcontext():
        assert _run(monkeypatch, dst, archive, keep_host=keep_host) == 1

    out = capsys.readouterr().out
    assert reported in out
    assert started == []
    assert "did not start a stopped gateway" in out and "hermes gateway start" in out

    if held:  # the same import, once nothing holds the database, finishes and starts it
        assert _run(monkeypatch, dst, archive, keep_host=keep_host) is None
        assert started == [{"context": "import"}]
