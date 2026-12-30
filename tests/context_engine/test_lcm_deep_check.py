"""A plain doctor never clones lcm.db: it reports the last deep check on record. ``hermes lcm check-copy`` deep-checks a
backup's copy and puts the result there (t_d44ec599)."""

import argparse
import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing

import pytest

from plugins.context_engine.lcm import cli, db_bootstrap, deep_check, fts_integrity
from plugins.context_engine.lcm import tools as lcm_tools
from plugins.context_engine.lcm.command import handle_lcm_command
from plugins.context_engine.lcm.config import INTEGRITY_CHECK_INTERVAL_ENV, LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.store import build_message_fts_spec

SPEC = build_message_fts_spec()


@pytest.fixture
def engine(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv(INTEGRITY_CHECK_INTERVAL_ENV, "-1")
    monkeypatch.setenv(db_bootstrap.PARITY_CHECK_INTERVAL_ENV, "-1")
    engine = LCMEngine(config=LCMConfig(), hermes_home=str(home))
    engine._store.append_batch("s", [{"role": "user", "content": f"word{n} common"} for n in range(20)])
    yield engine
    engine.shutdown()


def _forget(engine):
    engine._store._conn.execute("DELETE FROM metadata WHERE key LIKE 'fts_%'")
    engine._store._conn.commit()


def _age_messages(engine, seconds):
    engine._store._conn.execute("UPDATE messages SET timestamp = ?1, ingested_at = ?1", (time.time() - seconds,))
    engine._store._conn.commit()


def _tool(engine):
    checks = {c["check"]: c for c in json.loads(lcm_tools.lcm_doctor({}, engine=engine))["checks"]}
    return checks["messages_fts_integrity"]


def _copy(engine, path, *, damaged=False):
    with closing(sqlite3.connect(path)) as copy:
        engine._store._conn.backup(copy)
        if damaged:  # same row count, wrong text: only the deep check sees it
            copy.execute("DROP TRIGGER msg_fts_update")
            copy.execute("UPDATE messages SET search_content = 'changed behind the index' WHERE store_id = 3")
            copy.commit()
        copy.execute("PRAGMA journal_mode=WAL")
    return path


def _files(engine):
    root = os.path.dirname(engine._store.db_path)
    return sorted(os.path.join(at, name) for at, _dirs, names in os.walk(root) for name in names)


def _check_copy(path):
    parser = argparse.ArgumentParser()
    cli.register_cli(parser)
    return cli.lcm_command(parser.parse_args(["check-copy", str(path)]))


def test_a_plain_doctor_makes_no_clone_and_reports_the_last_check(engine, monkeypatch):
    """Red on base: the command and the tool each cloned the live file for both indexes."""
    clones = []

    def refuse(source, _target):
        clones.append(source)
        raise fts_integrity.NoSnapshot("no clones in this test")

    monkeypatch.setattr(fts_integrity, "COPY_IN_MEMORY_MAX_BYTES", 0)
    monkeypatch.setattr(fts_integrity, "_clone_file", refuse)
    _forget(engine)
    text = handle_lcm_command("doctor", engine)
    assert "messages_fts: unchecked: index not checked here; last check-copy: none on record; `hermes lcm check-copy FILE`" in text
    assert _tool(engine)["status"] == "warn"

    db_bootstrap._record_integrity_checked(engine._store._conn, SPEC, now=time.time() - 5 * 3600)
    engine._store._conn.commit()
    assert "messages_fts: ok: index not checked here; last deep check: 5.0 hours ago, pass\n" in handle_lcm_command("doctor", engine)
    assert _tool(engine) == {"check": "messages_fts_integrity", "status": "pass", "detail": "index not checked here; last deep check: 5.0 hours ago, pass"}
    assert clones == []

    handle_lcm_command("doctor deep", engine)
    assert clones


def test_a_deep_check_asked_for_is_kept_for_the_next_plain_doctor(engine):
    _forget(engine)
    assert "messages_fts: ok\n" in handle_lcm_command("doctor deep", engine)
    assert "messages_fts: ok: index not checked here; last deep check: 0.0 hours ago, pass\n" in handle_lcm_command("doctor", engine)


def test_a_plain_doctor_still_sees_a_broken_or_lagging_index(engine):
    engine._store._conn.execute("DROP TRIGGER msg_fts_insert")
    engine._store.append("s", {"role": "user", "content": "not indexed"})
    text = handle_lcm_command("doctor", engine)
    assert "messages_fts: fail: structural repair needed: row counts differ" in text and "issues: messages_fts" in text


@pytest.mark.parametrize("damaged, status, code", [(False, "pass", 0), (True, "fail", 1)])
def test_a_copy_is_checked_and_the_doctor_reads_the_result(engine, tmp_path, capsys, damaged, status, code):
    _forget(engine)
    _age_messages(engine, 7200)
    copy = _copy(engine, tmp_path / "lcm.snapshot.db", damaged=damaged)
    os.chmod(copy, 0o400)
    before = hashlib.sha256(copy.read_bytes()).hexdigest()
    assert _check_copy(copy) == code
    lines = [line.split("\t")[:2] for line in capsys.readouterr().out.splitlines()]
    assert lines == [["messages_fts", status], ["nodes_fts", "pass"]]
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith("lcm")] == ["lcm.snapshot.db"]
    assert hashlib.sha256(copy.read_bytes()).hexdigest() == before

    word = "ok" if status == "pass" else "fail"
    text = handle_lcm_command("doctor", engine)
    assert f"messages_fts: {word}: index not checked here; last check-copy: 2.0 hours ago, {status} ({copy.resolve()})" in text
    assert _tool(engine)["status"] == status
    assert db_bootstrap.load_integrity_failed(engine._store._conn, SPEC) is None, "search keeps using the live index"

    db_bootstrap._record_integrity_checked(engine._store._conn, SPEC)  # as a rebuild after the copy was made does
    engine._store._conn.commit()
    assert "messages_fts: ok: index not checked here; last deep check: 0.0 hours ago, pass\n" in handle_lcm_command("doctor", engine)


def test_a_copy_with_its_wal_is_checked_whole_and_left_alone(engine, tmp_path):
    copy = _copy(engine, tmp_path / "lcm.snapshot.db")
    writer = sqlite3.connect(copy)
    writer.execute("DROP TRIGGER msg_fts_update")
    writer.execute("UPDATE messages SET search_content = 'only in the wal' WHERE store_id = 3")
    writer.commit()
    still = tmp_path / "still.db"
    for suffix in ("", "-wal"):
        (tmp_path / f"still.db{suffix}").write_bytes((tmp_path / f"lcm.snapshot.db{suffix}").read_bytes())
    writer.close()
    wal = (tmp_path / "still.db-wal").read_bytes()
    assert _check_copy(still) == 1
    assert (tmp_path / "still.db-wal").read_bytes() == wal and not (tmp_path / "still.db-shm").exists()


def test_a_live_database_is_refused_by_every_name(engine, tmp_path, monkeypatch, capsys):
    from hermes_constants import get_default_hermes_root

    monkeypatch.setattr(deep_check, "check_still_file", lambda *_: pytest.fail("checked a live database"))
    live = tmp_path / "home" / "lcm.db"
    (tmp_path / "link.db").symlink_to(live)
    os.link(live, tmp_path / "hard.db")
    other = get_default_hermes_root() / "profiles" / "other" / "lcm.db"
    other.parent.mkdir(parents=True)
    _copy(engine, other)
    for name in (live, tmp_path / "link.db", tmp_path / "hard.db", other):
        assert _check_copy(name) == 2
        assert "this is a live database" in capsys.readouterr().out


def test_another_profiles_database_at_a_path_of_its_own_is_refused(engine, tmp_path, monkeypatch, capsys):
    """Prism 4fb3d65f79c5: only this profile's LCM_DATABASE_PATH was looked at."""
    from hermes_constants import get_default_hermes_root

    monkeypatch.setattr(deep_check, "check_still_file", lambda *_: pytest.fail("checked a live database"))
    moved = _copy(engine, tmp_path / "moved.sqlite")
    other = get_default_hermes_root() / "profiles" / "other"
    other.mkdir(parents=True)
    (other / ".env").write_text(f"LCM_DATABASE_PATH={moved}\n")
    assert _check_copy(moved) == 2
    assert "this is a live database" in capsys.readouterr().out


def test_an_older_copy_does_not_hide_a_newer_failure(engine, tmp_path, capsys):
    """Prism 471d42f31e08 and 4ccc89b82a82: the last check run won, and a plain ``cp`` made an old backup look new."""
    _forget(engine)
    _age_messages(engine, 7200)
    old = _copy(engine, tmp_path / "old.db")
    failed = {"status": "fail", "detail": "checksum mismatch"}
    deep_check.record(str(tmp_path / "home" / "lcm.db"), SPEC, failed, data_at=time.time() - 3600)
    assert _check_copy(old) == 0  # its mtime is now
    assert "a check of newer data, or a failure of equally old data, is on record" in capsys.readouterr().out
    assert "messages_fts: fail: index not checked here; last deep check: 1.0 hours ago, fail: checksum mismatch" in handle_lcm_command("doctor", engine)


def test_of_two_equally_old_copies_the_failure_stays_in_either_order(engine, tmp_path):
    """Prism 471d42f31e08: nothing in them says which was made first, so the later check won."""
    _forget(engine)
    healthy = _copy(engine, tmp_path / "healthy.db")
    damaged = _copy(engine, tmp_path / "damaged.db", damaged=True)
    for order in ((damaged, healthy), (healthy, damaged)):
        _forget(engine)
        assert sorted(_check_copy(copy) for copy in order) == [0, 1]
        assert "messages_fts: fail: index not checked here; last check-copy: " in handle_lcm_command("doctor", engine)


def test_a_replayed_message_does_not_make_a_newer_copy_look_older(engine, tmp_path):
    """Prism 4ccc89b82a82: the age came from the message's own timestamp, which a replay keeps."""
    _forget(engine)
    old = _copy(engine, tmp_path / "old.db")
    yesterday = {"role": "user", "content": "replayed", "timestamp": time.time() - 86400}
    engine._store.append_batch("s", [yesterday])
    assert _check_copy(_copy(engine, tmp_path / "new.db", damaged=True)) == 1
    assert _check_copy(old) == 0
    assert "messages_fts: fail: index not checked here; last check-copy: " in handle_lcm_command("doctor", engine)


def test_a_copy_from_before_write_times_is_as_old_as_its_last_message(engine, tmp_path):
    copy = _copy(engine, tmp_path / "legacy.db")
    with closing(sqlite3.connect(copy)) as conn:
        conn.execute("ALTER TABLE messages DROP COLUMN ingested_at")
        conn.execute("UPDATE messages SET timestamp = 1000.0")
        conn.execute("DELETE FROM metadata WHERE key LIKE 'fts_%'")
        conn.commit()
        assert deep_check._data_at(conn, SPEC) == 1000.0


def test_a_failing_copy_made_after_a_passed_check_counts_without_newer_messages(engine, tmp_path):
    _forget(engine)
    _age_messages(engine, 7200)
    db_bootstrap._record_integrity_checked(engine._store._conn, SPEC, now=time.time() - 3600)
    engine._store._conn.commit()
    assert _check_copy(_copy(engine, tmp_path / "copy.db", damaged=True)) == 1
    assert "messages_fts: fail: index not checked here; last check-copy: " in handle_lcm_command("doctor", engine)


def test_checking_a_copy_deletes_nothing_beside_it(engine, tmp_path):
    """Prism f3364199cce0: the live file's sweep for leftover clones ran in the backup's folder."""
    copy = _copy(engine, tmp_path / "nightly.db")
    kept = tmp_path / "nightly.db.check-manual"
    kept.mkdir()
    (kept / "restore.db").write_text("mine")
    os.utime(kept, (time.time() - 7200,) * 2)
    assert _check_copy(copy) == 0
    assert (kept / "restore.db").read_text() == "mine"


def test_a_file_that_is_no_copy_of_lcm_db_is_refused(engine, tmp_path, capsys):
    (tmp_path / "text.db").write_text("no database" * 100)
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        conn.execute("CREATE TABLE messages (id)")
    _forget(engine)
    for name in ("text.db", "state.db", "missing.db"):
        assert _check_copy(tmp_path / name) == 2
        assert "Refused" in capsys.readouterr().out
    assert deep_check.last_deep_check(engine._store._conn, SPEC) is None


@pytest.mark.parametrize("command, does", [("doctor deep", "clones"), ("doctor repair", "clones"),
                                           ("doctor repair apply", "full copy"), ("backup", "full copy")])
def test_a_command_that_copies_the_live_file_stops_while_a_gateway_runs(engine, monkeypatch, command, does):
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda _home: 4242)
    before = _files(engine)
    text = handle_lcm_command(command, engine)
    assert text.startswith(f"LCM {command}\nstatus: refused\nreason: a gateway is running (pid 4242) and this ")
    assert does in text and f"`/lcm {command} --i-know`" in text
    assert _files(engine) == before
    assert "refused" not in handle_lcm_command(f"{command} --i-know", engine)

    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda _home: None)
    assert "refused" not in handle_lcm_command(command, engine)


def test_the_gateway_of_the_root_counts_for_a_profile_it_may_serve(engine, tmp_path, monkeypatch):
    profile = tmp_path / "home" / "profiles" / "other"
    profile.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(profile))
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda home: 7 if home == tmp_path / "home" else None)
    assert "pid 7" in handle_lcm_command("backup", engine)


def test_an_engine_start_long_after_the_last_check_makes_no_clone_at_default_settings(engine, tmp_path, monkeypatch):
    """Red on base: the daily check cloned the live file once per index."""
    monkeypatch.delenv(INTEGRITY_CHECK_INTERVAL_ENV)
    db_bootstrap._record_integrity_checked(engine._store._conn, SPEC, now=time.time() - 25 * 3600)
    engine._store._conn.commit()
    checked = []
    monkeypatch.setattr(db_bootstrap, "check_external_content_fts_integrity",
                        lambda _conn, spec: checked.append(spec.table_name) or {"status": "pass", "detail": "ok"})
    LCMEngine(config=LCMConfig(), hermes_home=str(tmp_path / "home")).shutdown()
    db_bootstrap.join_background_integrity_scans(30)
    assert checked == []
