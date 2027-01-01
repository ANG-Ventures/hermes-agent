"""A damaged runtime row is replaced by the mirror's copy, and its text can still be read afterwards."""
import json
import os
import signal
import socket
import sqlite3

import pytest

from cron import damaged_rows
from cron import jobs as cj
from cron import runtime_state as rs
from cron import store_pair

MIRROR = {"next_run_at": "2099-01-01T00:00:00+00:00", "last_run_at": "2026-01-01T00:00:00+00:00"}
TORN = b'{"last_run_at":"2026-02-'
NOT_UTF8 = b'{"last_error":"\xff\xfe"}'
TOO_DEEP = b"[" * 500_000  # RecursionError in json.loads; 3.14 still takes 50,000


def _job(jid, **over):
    return {"id": jid, "name": jid, "prompt": "do it", "schedule": {"kind": "interval", "minutes": 5},
            "repeat": {"times": None}, "enabled": True, "state": "scheduled", **over}


def _damage(conn, jid, text):
    conn.execute("INSERT OR REPLACE INTO job_runtime VALUES (?, CAST(? AS TEXT), NULL, NULL, 1)", (jid, text))


def _kept(cron_dir):
    entries = json.loads((cron_dir / damaged_rows.FILE_NAME).read_text())
    return {jid: e["text"].encode("utf-8", "surrogateescape") for jid, e in entries.items()}


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Jobs hidden, shown and fine, each with runtime in the mirror."""
    monkeypatch.setattr("cron.env_settings.launch_only_settings", lambda *_: [])
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", "only")
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    cron_dir = tmp_path / "cron"
    cron_dir.mkdir()
    ids = ("hidden", "shown", "fine")
    (cron_dir / "jobs.json").write_text(json.dumps({"jobs": [_job(j) for j in ids]}))
    (cron_dir / rs.RUNTIME_MIRROR_NAME).write_text(json.dumps({"jobs": [_job(j, **MIRROR) for j in ids]}))
    with rs.transaction(cron_dir) as conn:
        conn.execute('INSERT INTO job_override(job_id, "group", value_json, at, base_digest) '
                     "VALUES ('hidden', 'pause', 'torn', '1', 'old')")
    return cron_dir


@pytest.mark.parametrize("text", [TORN, NOT_UTF8, TOO_DEEP], ids=["torn", "not-utf8", "too-deep"])
def test_the_mirror_wins_and_the_damaged_text_is_kept(store, text):
    with rs.transaction(store) as conn:
        _damage(conn, "hidden", text)
        _damage(conn, "shown", text + b" ")
    shown = {j["id"]: j for j in cj.load_jobs()}
    assert shown.keys() == {"shown", "fine"} and all(j.items() >= MIRROR.items() for j in shown.values())
    assert rs.read_all(store)["hidden"] == MIRROR
    size = damaged_rows.MAX_BYTES
    assert _kept(store) == {"hidden": text[:size], "shown": (text + b" ")[:size]}
    assert (store / damaged_rows.FILE_NAME).stat().st_mode & 0o077 == 0


def test_a_save_over_a_damaged_row_without_a_mirror_copy_keeps_it_too(store):
    (store / rs.RUNTIME_MIRROR_NAME).unlink()
    with rs.transaction(store) as conn:
        _damage(conn, "shown", TORN)
    cj.mark_job_run("shown", True)
    assert rs.read_all(store)["shown"]["last_run_at"]
    assert _kept(store) == {"shown": TORN}


def test_the_file_goes_to_the_owner_of_the_folder(tmp_path, monkeypatch):
    """Root's file would be unreadable to the gateway, whose next entry would then replace all of root's."""
    chowned = []
    monkeypatch.setattr("os.chown", lambda path, uid, gid, **_: chowned.append((path, uid, gid)))
    with rs.transaction(tmp_path) as conn:
        _damage(conn, "a", TORN)
        chowned.clear()
        rs.upsert_rows(conn, {"a": MIRROR})
    folder = tmp_path.stat()
    assert chowned == [(tmp_path / damaged_rows.FILE_NAME, folder.st_uid, folder.st_gid)]


@pytest.mark.require_symlinks
@pytest.mark.platforms("posix")
def test_a_link_swapped_in_for_the_file_does_not_give_its_target_away(tmp_path, monkeypatch):
    """Who can write the folder can swap the published file before root hands it over."""
    cron_dir, secret = tmp_path / "cron", tmp_path / "secret"
    cron_dir.mkdir()
    secret.write_text("root's")
    archive = cron_dir / damaged_rows.FILE_NAME
    write, given = damaged_rows.atomic_json_write, []

    def write_then_swap(path, *args, **kwargs):
        write(path, *args, **kwargs)
        path.unlink()
        path.symlink_to(secret)

    def chown(path, _uid, _gid, *, follow_symlinks=True):
        given.append(path.resolve() if follow_symlinks else path)

    with rs.transaction(cron_dir) as conn:
        _damage(conn, "a", TORN)
        monkeypatch.setattr(damaged_rows, "atomic_json_write", write_then_swap)
        monkeypatch.setattr("os.chown", chown)
        rs.upsert_rows(conn, {"a": MIRROR})
    assert archive.is_symlink() and given == [archive]


@pytest.mark.require_symlinks
@pytest.mark.parametrize("there", [True, False], ids=["existing", "dangling"])
def test_a_link_at_the_archives_name_is_refused(tmp_path, caplog, there):
    """Root would read and write the file it points at. The row is still replaced."""
    cron_dir, target = tmp_path / "cron", tmp_path / "target.json"
    cron_dir.mkdir()
    if there:
        target.write_text("{}")
    (cron_dir / damaged_rows.FILE_NAME).symlink_to(target)
    with rs.transaction(cron_dir) as conn:
        _damage(conn, "a", TORN)
        rs.upsert_rows(conn, {"a": MIRROR})
    assert rs.read_all(cron_dir)["a"] == MIRROR
    assert (target.read_text() == "{}") if there else not target.exists()
    assert "is a link" in caplog.text and "2026-02-" not in caplog.text


@pytest.mark.require_symlinks
def test_a_link_planted_between_the_read_and_the_write_is_not_followed(tmp_path, monkeypatch):
    """Who can write the folder can plant it at any step: it is replaced, and the text is still kept."""
    cron_dir, secret = tmp_path / "cron", tmp_path / "secret"
    cron_dir.mkdir()
    secret.write_text("root's")
    archive, read = cron_dir / damaged_rows.FILE_NAME, damaged_rows.read_json_or_empty

    def read_then_plant(path, **kwargs):
        kept = read(path, **kwargs)
        archive.symlink_to(secret)
        return kept

    monkeypatch.setattr(damaged_rows, "read_json_or_empty", read_then_plant)
    with rs.transaction(cron_dir) as conn:
        _damage(conn, "a", TORN)
        rs.upsert_rows(conn, {"a": MIRROR})
    assert secret.read_text() == "root's"
    assert not archive.is_symlink() and _kept(cron_dir) == {"a": TORN}


def _put_fifo(path):
    os.mkfifo(path)


def _put_socket(path):
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(os.path.relpath(path))  # sun_path is short


def _put_too_big(path):
    path.touch()
    os.truncate(path, 1 << 28)  # sparse


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("put, why", [(_put_fifo, "is not a regular file"), (_put_socket, "is not a regular file"),
                                      (_put_too_big, "over the limit")], ids=["fifo", "socket", "too-big"])
def test_what_cannot_be_read_in_bounded_time_is_refused(tmp_path, monkeypatch, caplog, put, why):
    """The read runs inside the write transaction: a FIFO would hold the database until somebody writes to it."""
    monkeypatch.chdir(tmp_path)
    archive = tmp_path / damaged_rows.FILE_NAME
    put(archive)
    there = archive.stat()

    def expired(*_):
        pytest.fail("the read of the archive did not return")

    before = signal.signal(signal.SIGALRM, expired)
    signal.alarm(20)
    try:
        with rs.transaction(tmp_path) as conn:
            _damage(conn, "a", TORN)
            rs.upsert_rows(conn, {"a": MIRROR})
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)
    assert rs.read_all(tmp_path)["a"] == MIRROR
    assert archive.stat().st_ino == there.st_ino
    assert "could not be kept" in caplog.text and why in caplog.text


def test_an_archive_nested_too_deep_is_replaced(tmp_path):
    """Its RecursionError would undo the write, at every load."""
    (tmp_path / damaged_rows.FILE_NAME).write_bytes(TOO_DEEP)
    with rs.transaction(tmp_path) as conn:
        _damage(conn, "a", TORN)
        rs.upsert_rows(conn, {"a": MIRROR})
    assert rs.read_all(tmp_path)["a"] == MIRROR and _kept(tmp_path) == {"a": TORN}


def test_the_largest_file_it_writes_is_read_back(tmp_path, monkeypatch):
    """Refusing its own file would end the archive for good."""
    monkeypatch.setattr(damaged_rows, "MAX_JOBS", 3)
    ids = [f"{n}" + "\x01" * 254 for n in range(3)]  # escaped to six bytes each, as is every byte of the text
    for jid in (*ids, ids[0]):
        with rs.transaction(tmp_path) as conn:
            _damage(conn, jid, b"\xff" * (damaged_rows.MAX_BYTES + 1))
            rs.upsert_rows(conn, {jid: MIRROR})
    assert _kept(tmp_path).keys() == set(ids)
    size = (tmp_path / damaged_rows.FILE_NAME).stat().st_size
    assert size <= damaged_rows._max_file_bytes() < size * 1.01


def test_one_bounded_entry_per_job(tmp_path, monkeypatch):
    monkeypatch.setattr(damaged_rows, "MAX_JOBS", 2)
    monkeypatch.setattr(damaged_rows, "MAX_BYTES", 4)
    for jid, text in (("a", b"first"), ("b", b"b"), ("a", b"second"), ("c", b"c")):
        with rs.transaction(tmp_path) as conn:
            _damage(conn, jid, text)
            rs.upsert_rows(conn, {jid: MIRROR})
    assert _kept(tmp_path) == {"a": b"seco", "c": b"c"}
    assert json.loads((tmp_path / damaged_rows.FILE_NAME).read_text())["a"]["bytes"] == 6


def test_a_file_that_cannot_be_written_does_not_stop_the_load(store, monkeypatch, caplog):
    def full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(damaged_rows, "atomic_json_write", full)
    with rs.transaction(store) as conn:
        _damage(conn, "shown", TORN)
    assert {j["id"]: j for j in cj.load_jobs()}["shown"].items() >= MIRROR.items()
    assert "could not be kept" in caplog.text and "2026-02-" not in caplog.text


def test_a_copy_in_memory_keeps_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.executescript(rs._SCHEMA)
    _damage(conn, "a", TORN)
    rs.upsert_rows(conn, {"a": MIRROR})
    conn.close()
    assert not list(tmp_path.glob(f"**/{damaged_rows.FILE_NAME}"))


def test_an_export_does_not_ship_the_text(tmp_path):
    """It is raw runtime (prompts, errors), which an export carries only through the scrubbed jobs.json."""
    (tmp_path / "cron").mkdir()
    (tmp_path / "cron" / "jobs.json").write_text('{"jobs": []}')
    (tmp_path / "cron" / damaged_rows.FILE_NAME).write_text("{}")
    store_pair.scrub(tmp_path)
    assert [f.name for f in (tmp_path / "cron").iterdir()] == ["jobs.json"]
