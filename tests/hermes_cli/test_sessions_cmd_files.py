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
    defaults = {"session_id": None, "all": False, "offline": False, "accept_loss": False, "discard_file": False,
                "accept_set_aside": False}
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
    assert code == 1 and [line.split("\t")[0] for line in out[:2]] == ["a", "b"]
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
    assert code == 1 and [line.split("\t")[0] for line in out[:3]] == ["a", "b", "c"] and "refused" in out[1]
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


# ── status, purge and what a fold --all leaves in the way of a backup (card t_7a997dfd, round 6) ──


def _trash(home) -> list:
    return sorted(path for path in (home / "sessions" / ".trash").iterdir() if not path.name.endswith(("-wal", "-shm")))


def _released(home, capsys, session_id: str, *, turn: str | None = None) -> None:
    """Heat a session and release it without its file, which is then set aside: a copy of what state.db holds,
    or with ``turn`` the only place that message is."""
    _run(capsys, "prepare")
    assert _run(capsys, "heat", session_id=session_id)[0] == 0
    if turn is not None:
        (path,) = (home / "sessions").glob(f"??/{session_id}.db")
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES (?, 'user', ?, 9.0, ?)",
                         (session_id, turn, turn))
            conn.commit()
    assert _run(capsys, "release", session_id=session_id, discard_file=True, accept_loss=True)[0] == 0


def _provider(home) -> str:
    return (home / "config.yaml").read_text(encoding="utf-8")


def test_leave_sets_the_provider_back_only_when_no_session_is_in_a_file_and_a_heat_is_then_refused(home, capsys):
    """Ruling 3 (round 7): the switch back is the one gate."""
    _run(capsys, "prepare")
    assert _run(capsys, "heat", session_id="a")[0] == 0
    code, lines = _run(capsys, "leave")
    assert code == 1 and "was not changed (it is sqlite-sessions)" in lines[0]
    assert "1 session(s) are in a file of their own (a): run `hermes sessions fold --all`" in lines[1]
    assert "sqlite-sessions" in _provider(home) and _files(home) == ["a.db"]
    assert _run(capsys, "status")[1][-1].startswith("persistence.provider: sqlite-sessions. Backup, import, snapshot "
                                                    "and restore REFUSE")
    assert _run(capsys, "fold", all=True)[0] == 0
    code, lines = _run(capsys, "leave")
    assert code == 0 and lines[0].startswith("set aside in sessions/.trash:") and lines[1].startswith("✓")
    assert "provider: sqlite\n" in _provider(home) and _files(home) == [] and len(_trash(home)) == 1
    assert _run(capsys, "status")[1][-1] == ("persistence.provider: sqlite. Backup, import, snapshot and restore run "
                                             "on this profile")
    code, lines = _run(capsys, "heat", session_id="a")
    assert code == 1 and "needs `persistence.provider: sqlite-sessions`" in lines[0] and _states(home)["a"] is None


def test_fold_all_then_leave_is_a_way_out_after_state_db_dropped_a_message_the_fold_brought_home(home, capsys):
    """Reader 4, F4: one undo after the fold made the file the fold left "the only copy" and blocked for good.
    A fold FINISHED at the version the file is at, so what state.db lacks was taken out of state.db since: the
    file is set aside, with the message still in it, and the profile leaves."""
    _run(capsys, "prepare")
    assert _run(capsys, "heat", session_id="a")[0] == 0 and _run(capsys, "fold", all=True)[0] == 0
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.execute("DELETE FROM messages WHERE id = (SELECT MAX(id) FROM messages WHERE session_id = 'a')")
        conn.commit()
    code, lines = _run(capsys, "leave")
    assert code == 0 and "provider: sqlite\n" in _provider(home) and _files(home) == []
    (aside,) = _trash(home)
    with closing(sqlite3.connect(aside)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2


def test_leave_refuses_on_a_file_no_row_names_that_holds_a_turn_state_db_never_had(home, capsys):
    """A state.db put back from before the heat names no file, and no fold of that file finished: its turn is in
    the file alone. Nothing is switched and nothing is moved."""
    import shutil

    _run(capsys, "prepare")
    before = home.parent / "state.before"
    with closing(sqlite3.connect(home / "state.db")) as source, closing(sqlite3.connect(before)) as target:
        source.backup(target)
    assert _run(capsys, "heat", session_id="a")[0] == 0
    (path,) = (home / "sessions").glob("??/a.db")
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES ('a', 'user', 'x', 9.0, 'x')")
        conn.commit()
    for side in ("-wal", "-shm"):
        (home / f"state.db{side}").unlink(missing_ok=True)
    shutil.copy(before, home / "state.db")
    code, lines = _run(capsys, "leave")
    assert code == 1 and str(path) in lines[1] and "1 message(s) of session a that state.db does not have" in lines[1]
    assert "sqlite-sessions" in _provider(home) and _files(home) == ["a.db"] and _trash(home) == []
    assert any(line.startswith("persistence.provider: sqlite-sessions") for line in _run(capsys, "status")[1])
    # Set aside by a restore, the turn is still nowhere else: in the way there too, until a person says so.
    door = persistence_assembly.open_profile_repair(persistence_assembly.profile_scope(home=home), read_only=False)
    aside = door.set_session_file_aside("a")
    persistence_assembly.close_all_stores()
    code, lines = _run(capsys, "leave")
    assert code == 1 and str(aside) in lines[1] and "--accept-set-aside" in lines[1] and "sqlite-sessions" in _provider(home)
    code, lines = _run(capsys, "leave", accept_set_aside=True)
    assert code == 0 and "provider: sqlite\n" in _provider(home) and _trash(home) == [aside]


def test_a_file_that_holds_a_tool_attempt_state_db_lacks_is_not_a_copy(home, capsys):
    """Reader 4, F6: the copy test compared messages only, and the purge deleted such a file."""
    _released(home, capsys, "a")
    (aside,) = _trash(home)
    with closing(sqlite3.connect(aside)) as conn:
        columns = [(row[1], row[2]) for row in conn.execute("PRAGMA table_info(tool_attempts)") if row[3] and row[4] is None or row[1] == "request_row"]
        request = conn.execute("SELECT MAX(id) FROM messages").fetchone()[0]
        conn.execute(f"INSERT INTO tool_attempts ({', '.join(name for name, _ in columns)}) VALUES ({', '.join('?' * len(columns))})",
                     [request if name == "request_row" else ("x" if "TEXT" in kind else 1) for name, kind in columns])
        conn.commit()
    code, lines = _run(capsys, "purge", dry_run=False)
    assert code == 0 and "KEPT: it holds 1 tool attempt(s) of session a that state.db does not hold" in lines[0] and aside.exists()


def test_a_released_file_and_a_deleted_sessions_file_are_not_in_the_way_of_leave(home, capsys):
    """Reader 4, F4: a person let those go. Each holds a turn state.db lacks, and stays in the trash."""
    _released(home, capsys, "a", turn="only in the file")
    assert _run(capsys, "heat", session_id="b")[0] == 0 and _run(capsys, "fold", all=True)[0] == 0
    door = persistence_assembly.open_profile_repair(persistence_assembly.profile_scope(home=home), read_only=False)
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.execute("DELETE FROM messages WHERE session_id = 'b'")
        conn.execute("DELETE FROM sessions WHERE id = 'b'")
        conn.commit()
    assert door.remove_session_files(["b"]) == 1
    persistence_assembly.close_all_stores()
    assert sorted(path.name.rsplit(".", 1)[1] for path in _trash(home)) == ["deleted", "released"]
    code, lines = _run(capsys, "leave")
    assert code == 0 and "provider: sqlite\n" in _provider(home) and len(_trash(home)) == 2


def test_a_heat_asks_the_provider_under_the_write_lock_at_the_claim_and_at_the_registration(home, capsys):
    """Ruling 3: nothing heats between the gate and a backup. The command's first look at the provider is not
    under any lock; the claim's and the registration's are, on every handle the assembly gives out."""
    from persistence.core.errors import SessionFileRefused

    _run(capsys, "prepare")
    door = persistence_assembly.open_profile_repair(persistence_assembly.profile_scope(home=home), read_only=False)
    on, off = _provider(home), "persistence:\n  provider: sqlite\n"
    (home / "config.yaml").write_text(off, encoding="utf-8")
    steps: list[str] = []
    with pytest.raises(SessionFileRefused) as refused:
        door.heat_session("a", on_step=steps.append)
    assert refused.value.reason == "provider" and steps == []  # at the claim: no file was made, no block taken
    (home / "config.yaml").write_text(on, encoding="utf-8")  # ``leave`` runs between the claim and the registration
    with pytest.raises(SessionFileRefused) as refused:
        door.heat_session("a", on_step=lambda step: step == "heat:2" and (home / "config.yaml").write_text(off, encoding="utf-8"))
    persistence_assembly.close_all_stores()
    assert refused.value.reason == "provider" and _states(home)["a"] is None and _files(home) == []
    assert not list((home / "sessions").glob("??/.*.heating"))


def test_status_warns_of_a_provider_set_back_by_hand_with_a_session_still_in_its_file(home, capsys):
    """Reader 4, F3 and ruling 4: never "1 session in a file" beside "run on this home"."""
    _run(capsys, "prepare")
    assert _run(capsys, "heat", session_id="a")[0] == 0
    (home / "config.yaml").write_text("model: x\n", encoding="utf-8")
    lines = _run(capsys, "status")[1]
    assert lines[0] == "sessions in a file of their own: 1" and lines[-1].startswith("⚠ persistence.provider: sqlite, set by hand")
    assert not any("run on this" in line for line in lines)


@pytest.mark.parametrize("action", ["purge", "heat", "fold", "leave"])
def test_each_is_refused_while_the_home_is_reserved_and_a_purge_dry_run_is_not(home, capsys, action):
    """The purge, a heat, a fold and ``leave`` hold the reservation an import and a restore hold: neither
    replaces state.db under them, and none of them runs beside another."""
    import threading

    from gateway.runtime_ownership import exclusive_maintenance

    _released(home, capsys, "c")
    (aside,) = _trash(home)
    reserved, done = threading.Event(), threading.Event()

    def hold() -> None:
        with exclusive_maintenance([home.absolute(), home.resolve()]):
            reserved.set()
            done.wait(60)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert reserved.wait(60)
        code, lines = _run(capsys, action, dry_run=False, session_id="a")
        assert code == 1 and "Nothing was changed" in lines[0] and aside.exists() and _states(home)["a"] is None
        code, lines = _run(capsys, "purge", dry_run=True)
        assert code == 0 and lines[0].endswith("would delete") and aside.exists()
    finally:
        done.set()
        holder.join(60)
    code, lines = _run(capsys, "purge", dry_run=False)
    assert code == 0 and lines[0].endswith("deleted") and not aside.exists()
