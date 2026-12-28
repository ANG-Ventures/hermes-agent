"""``hermes sessions prepare | heat | fold | release``: one line per session, and a refusal under any other provider."""
from __future__ import annotations

import argparse
import os
import sqlite3
from contextlib import closing

import pytest

import persistence_assembly
from hermes_cli.sessions_cmd import cmd_sessions
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.persistence_sqlite.conftest import profile_home


@pytest.fixture
def home(monkeypatch):
    """A profile under ``sqlite-sessions`` holding three sessions of two messages, as the command's own profile."""
    home = profile_home("files")
    (home / "config.yaml").write_text("persistence:\n  provider: sqlite-sessions\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    with persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home)) as store:
        for session_id in ("a", "b", "c"):
            seed_session(store, session_id, "cli")
            seed_messages(store, session_id, {"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"})
    persistence_assembly.close_all_stores()
    return home


def _run(capsys, action, **kwargs) -> tuple[int, list[str]]:
    defaults = {"session_id": None, "all": False, "offline": False, "accept_loss": False, "discard_file": False}
    code = cmd_sessions(argparse.Namespace(sessions_action=action, **{**defaults, **kwargs}))
    persistence_assembly.close_all_stores()
    return code, capsys.readouterr().out.strip().splitlines()


def _parsed(*argv) -> argparse.Namespace:
    """The arguments as the real ``hermes sessions`` parser reads them."""
    from hermes_cli.subcommands.sessions import build_sessions_parser

    parser = argparse.ArgumentParser()
    build_sessions_parser(parser.add_subparsers(dest="command"), cmd_sessions=cmd_sessions)
    return parser.parse_args(["sessions", *argv])


def _states(home) -> dict:
    with closing(sqlite3.connect(home / "state.db")) as conn:
        return dict(conn.execute("SELECT id, file_state FROM sessions"))


def _prepared(home) -> bool:
    return (home / "sessions" / "00").is_dir()  # ``sessions/`` itself is also where a profile keeps its transcripts


def _files(home) -> list[str]:
    return sorted(path.name for path in (home / "sessions").glob("??/*.db"))


def test_prepare_and_heat_refuse_under_the_sqlite_provider(home, capsys):
    (home / "config.yaml").write_text("persistence:\n  provider: sqlite\n", encoding="utf-8")
    for action in ("prepare", "heat"):
        code, out = _run(capsys, action, session_id="a", accept_loss=True)
        assert code == 1 and "sqlite-sessions" in out[0]
    assert not _prepared(home) and set(_states(home).values()) == {None}


def _back_to_sqlite(home, capsys) -> None:
    """``a`` and ``b`` heated, ``a`` given a row only its file has, then the provider set back to ``sqlite``."""
    _run(capsys, "prepare")
    for session_id in ("a", "b"):
        _run(capsys, "heat", session_id=session_id)
    with closing(sqlite3.connect(next((home / "sessions").glob("??/a.db")))) as conn:
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid) "
                     "VALUES ('a', 'user', 'only in the file', 9.0, 'u1')")
        conn.commit()
    (home / "config.yaml").write_text("persistence:\n  provider: sqlite\n", encoding="utf-8")


def test_a_delete_and_a_prune_under_the_sqlite_provider_say_what_to_run_and_the_fold_still_works(home, capsys):
    """Reader F8 (card t_9efd679a): with a session still in its file and the provider set back, ``fold`` refused
    because of the provider, so there was no way back, and ``sessions delete`` ended in a traceback."""
    with closing(sqlite3.connect(home / "state.db")) as conn:  # old enough for a prune to pick
        conn.execute("UPDATE messages SET timestamp = 1.0")
        conn.execute("UPDATE sessions SET started_at = 1.0, ended_at = 2.0, effective_last_active = 2.0, "
                     "last_activity_at = 2.0, end_reason = 'done'")
        conn.commit()
    _back_to_sqlite(home, capsys)
    code, out = _run(capsys, "delete", session_id="a", yes=True)
    assert code == 1 and "hermes sessions fold --all" in out[-1] and _states(home)["a"] == "file"
    code, out = _run(capsys, "prune", older_than=1, yes=True, force=True, dry_run=False, owner_endpoint=None)
    assert code == 1 and "hermes sessions fold --all" in out[-1] and _states(home)["b"] == "file"
    code, out = _run(capsys, "fold", all=True)
    assert code == 0 and [line.split("\t")[::3] for line in out] == [["a", "folded"], ["b", "folded"]]
    assert set(_states(home).values()) == {None}
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE content = 'only in the file'").fetchone()[0] == 1
    assert _run(capsys, "delete", session_id="a", yes=True)[0] is None and "a" not in _states(home)


def test_a_release_runs_under_the_sqlite_provider_too(home, capsys):
    _back_to_sqlite(home, capsys)
    for path in (home / "sessions").glob("??/b.db*"):
        path.unlink()
    code, out = _run(capsys, "release", session_id="b", accept_loss=True)
    assert code == 0 and out[-1].split("\t")[::3] == ["b", "released"] and _states(home)["b"] is None


def test_prepare_heat_and_fold_print_one_line_per_session(home, capsys):
    assert _run(capsys, "heat", session_id="a")[0] == 1 and not _prepared(home)  # not prepared: refused
    code, out = _run(capsys, "prepare")
    assert code == 0 and "257 made" in out[0]
    code, out = _run(capsys, "heat", session_id="a")
    assert code == 0 and len(out) == 1 and out[0].split("\t")[::3] == ["a", "heated"] and "2 rows" in out[0]
    assert _run(capsys, "heat", session_id="b")[0] == 0 and _files(home) == ["a.db", "b.db"]
    code, out = _run(capsys, "heat", session_id="a")
    assert code == 1 and "refused" in out[0]
    assert _run(capsys, "fold")[0] == 1 and _run(capsys, "fold", session_id="a", all=True)[0] == 1  # one or --all
    code, out = _run(capsys, "fold", session_id="a")
    assert code == 0 and out[0].split("\t")[::3] == ["a", "folded"]
    assert _run(capsys, "heat", session_id="c")[0] == 0
    code, out = _run(capsys, "fold", all=True)
    assert code == 0 and [line.split("\t")[::3] for line in out] == [["b", "folded"], ["c", "folded"]]
    assert set(_states(home).values()) == {None}
    assert _run(capsys, "fold", all=True) == (0, [])


def test_an_offline_fold_runs_with_no_other_holder_and_is_refused_with_one(home, capsys, monkeypatch):
    _run(capsys, "prepare")
    _run(capsys, "heat", session_id="a")
    admin_type = type(persistence_assembly.open_store_admin(home / "state.db", read_only=True))
    with monkeypatch.context() as patch:
        patch.setattr(admin_type, "foreign_holders", lambda self: [(4242, str(home / "state.db"))])
        code, out = _run(capsys, "fold", all=True, offline=True)
    assert code == 1 and "pid 4242" in out[0] and _states(home)["a"] == "file"
    code, out = _run(capsys, "fold", all=True, offline=True)
    assert code == 0 and out[0].split("\t")[::3] == ["a", "folded"] and _states(home)["a"] is None


def test_release_needs_the_flag_and_gives_a_session_whose_file_is_gone_back_to_the_store(home, capsys):
    _run(capsys, "prepare")
    _run(capsys, "heat", session_id="a")
    _run(capsys, "heat", session_id="b")
    code, out = _run(capsys, "release", session_id="a", accept_loss=True)
    assert code == 1 and "fold the session instead" in out[0] and _states(home)["a"] == "file"  # the file is there
    next((home / "sessions").glob("??/a.db")).unlink()
    code, out = _run(capsys, "fold", session_id="a")
    assert code == 1 and "hermes sessions release a --accept-loss" in out[0]  # the typed error names the way out
    code, out = _run(capsys, "release", session_id="a")
    # What is lost is said first, with or without the flag (the reader's S7); without it nothing changes.
    assert code == 1 and "state.db holds 2 message rows" in out[0] and "is lost" in out[0] and "--accept-loss" in out[1]
    assert _states(home)["a"] == "file"
    code, out = _run(capsys, "release", session_id="a", accept_loss=True)
    assert code == 0 and "state.db holds 2 message rows" in out[0] and "is lost" in out[0]
    assert out[1].split("\t")[::3] == ["a", "released"] and "2 rows" in out[1]
    assert _states(home) == {"a": None, "b": "file", "c": None} and _files(home) == ["b.db"]
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = 'a'").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM session_file_positions WHERE session_id = 'a'").fetchone()[0] == 0
    assert _run(capsys, "heat", session_id="a")[0] == 0  # and it can have a file again


def test_a_fold_of_a_damaged_file_says_the_file_was_set_aside_and_the_store_holds_the_session(home, capsys):
    """Prism 1217ac45a84e: the fold already gave the session back and moved the file; the line may not say refused."""
    _run(capsys, "prepare")
    _run(capsys, "heat", session_id="a")
    _run(capsys, "heat", session_id="b")
    next((home / "sessions").glob("??/a.db")).write_bytes(b"not a database, and long enough to be read as a header" * 4)
    code, out = _run(capsys, "fold", all=True)
    assert code == 1 and [line.split("\t")[0] for line in out] == ["a", "b"]
    assert "damaged" in out[0] and "sessions/.trash" in out[0] and "state.db holds the session again" in out[0]
    assert "refused" not in out[0] and out[1].split("\t")[::3] == ["b", "folded"]
    assert _states(home) == {"a": None, "b": None, "c": None} and _files(home) == ["b.db"]  # b's goes at the sweep
    assert [entry.name.split(".")[0] for entry in (home / "sessions" / ".trash").iterdir() if entry.name.endswith(".damaged")] == ["a"]


def test_an_empty_file_is_given_up_only_by_release_with_the_flag(home, capsys):
    """Operator ruling on the reader's S6: a file of 0 bytes is not given up without a flag."""
    _run(capsys, "prepare")
    _run(capsys, "heat", session_id="a")
    path = next((home / "sessions").glob("??/a.db"))
    path.write_bytes(b"")
    code, out = _run(capsys, "fold", session_id="a")
    assert code == 1 and "refused" in out[0] and "hermes sessions release a --accept-loss" in out[0]
    assert _run(capsys, "release", session_id="a")[0] == 1
    assert _states(home)["a"] == "file" and _files(home) == ["a.db"] and not list((home / "sessions" / ".trash").iterdir())
    code, out = _run(capsys, "release", session_id="a", accept_loss=True)
    assert code == 0 and out[1].split("\t")[::3] == ["a", "released"]
    trashed = [entry for entry in (home / "sessions" / ".trash").iterdir() if not entry.name.endswith(("-wal", "-shm"))]
    assert _states(home)["a"] is None and _files(home) == [] and len(trashed) == 1 and trashed[0].stat().st_size == 0
    assert _run(capsys, "heat", session_id="a")[0] == 0


@pytest.mark.platforms("posix")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes a read-only file")
def test_fold_all_goes_on_past_a_session_whose_file_fails_with_a_raw_sqlite_error(home, capsys):
    """Reader's report on #1860: with one read-only file ``fold --all`` printed a traceback and the sessions after it
    were not folded."""
    _run(capsys, "prepare")
    for session_id in ("a", "b", "c"):
        _run(capsys, "heat", session_id=session_id)
    path = next((home / "sessions").glob("??/b.db"))
    os.chmod(path, 0o400)
    try:
        code, out = _run(capsys, "fold", all=True)
    finally:
        for side in path.parent.glob("b.db*"):  # SQLite gave the sidecars it made the file's mode
            os.chmod(side, 0o600)
    assert code == 1 and [line.split("\t")[0] for line in out] == ["a", "b", "c"] and "refused" in out[1]
    assert _states(home) == {"a": None, "b": "file", "c": None}
    assert _run(capsys, "fold", all=True)[0] == 0 and _states(home)["b"] is None


def test_release_with_discard_file_says_what_each_side_holds_and_keeps_the_file(home, capsys):
    """The one way out of a fold that refuses (card t_b3219f37, fault D)."""
    _run(capsys, "prepare")
    _run(capsys, "heat", session_id="a")
    with closing(sqlite3.connect(next((home / "sessions").glob("??/a.db")))) as conn:
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid) "
                     "VALUES ('a', 'user', 'only in the file', 9.0, 'u1')")
        conn.commit()
    code, out = _run(capsys, "release", session_id="a", discard_file=True)
    assert code == 1 and "its file holds 3 message rows: 1 only the file has" in out[0] and "0 only state.db has" in out[0]
    assert _states(home)["a"] == "file" and _files(home) == ["a.db"]
    code, out = _run(capsys, "release", session_id="a", discard_file=True, accept_loss=True)
    assert code == 0 and out[1].split("\t")[::3] == ["a", "released"] and _states(home)["a"] is None and _files(home) == []
    assert [entry.name.split(".")[0] for entry in (home / "sessions" / ".trash").iterdir()
            if entry.name.endswith(".released")] == ["a"]


def test_the_command_line_itself_takes_discard_file_and_offline(home, capsys):
    """The reader removed ``--discard-file`` from the parser and every test stayed green: they all built the
    arguments by hand."""
    for argv in (("prepare",), ("heat", "a"), ("heat", "b")):
        assert cmd_sessions(_parsed(*argv)) == 0
    persistence_assembly.close_all_stores()
    with closing(sqlite3.connect(next((home / "sessions").glob("??/a.db")))) as conn:
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid) "
                     "VALUES ('a', 'user', 'only in the file', 9.0, 'u1')")
        conn.commit()
    assert cmd_sessions(_parsed("release", "a", "--discard-file")) == 1 and _states(home)["a"] == "file"
    assert cmd_sessions(_parsed("release", "a", "--discard-file", "--accept-loss")) == 0 and _states(home)["a"] is None
    persistence_assembly.close_all_stores()
    assert [entry.name.split(".")[0] for entry in (home / "sessions" / ".trash").iterdir()
            if entry.name.endswith(".released")] == ["a"]
    assert cmd_sessions(_parsed("fold", "--all", "--offline")) == 0 and _states(home)["b"] is None
    capsys.readouterr()
