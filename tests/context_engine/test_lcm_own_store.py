"""A delete takes nothing out of an ``lcm.db`` that is not this home's own (t_a031365f)."""
import ast
import json
import logging
import re
import sqlite3
import subprocess
import time
import zlib
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

import session_retention
from gateway.run_housekeeping_disk import housekeeping_settled_results
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from plugins.context_engine import lcm
from plugins.context_engine.lcm.command import handle_lcm_command
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from hermes_cli import profiles

ROOT = Path(__file__).resolve().parents[2]


def _said(path, table="messages"):
    with closing(sqlite3.connect(path)) as conn:
        rows = [content for (content,) in conn.execute(f"SELECT content FROM {table}")]
    return sorted(zlib.decompress(row).decode() if isinstance(row, bytes) else row for row in rows)


def _write(path, home, session_id="a"):
    """*home* stores a message of its chat in the file, and the file is as a release before 2026-12-30 left it: without a
    list of the homes that use it."""
    engine = LCMEngine(config=LCMConfig(database_path=str(path)), hermes_home=str(home))
    engine._store.append(session_id, {"role": "user", "content": f"of {home.name}"}, source="cli")
    engine._store.connection.execute("DROP TABLE lcm_homes")
    engine._store.connection.commit()
    engine._store.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    engine.shutdown()


def _chat(home, session_id="a"):
    home.mkdir(parents=True, exist_ok=True)
    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(NewSession(session_id=session_id, source="cli"))


@pytest.fixture
def two(chats, tmp_path, monkeypatch):
    """This home and the home ``b``, each with a chat ``a``, and a file outside both."""
    chats.engine.shutdown()
    for file in chats.home.glob("lcm.db*"):
        file.unlink()
    b = chats.home / "profiles" / "b"
    _chat(b)
    chats.store.sessions.create(NewSession(session_id="a", source="cli"))
    return SimpleNamespace(chats=chats, home=chats.home, b=b, file=tmp_path / "shared.db", tmp=tmp_path,
                           env=lambda path: monkeypatch.setenv("LCM_DATABASE_PATH", str(path)), chdir=monkeypatch.chdir)


def _both_use(two, path=None):
    two.env(path or two.file)
    for home in (two.b, two.home):
        _write(two.file, home)
    return two.file


def two_homes_on_one_file(two):
    return _both_use(two)


def a_renamed_home(two):
    file = _both_use(two)
    two.b.rename(two.b.with_name("c"))
    return file


def a_copy_on_a_disk_that_is_not_mounted(two):
    file = _both_use(two)
    two.b.rename(two.tmp / "away")
    return file


def its_env_is_a_directory(two):
    (two.b / ".env").mkdir()
    return _both_use(two)


def this_homes_env_is_a_directory(two):
    """What it would say of LCM_DATABASE_PATH is unknown."""
    (two.home / ".env").mkdir()
    for home in (two.b, two.home):
        _write(two.home / "lcm.db", home)
    return two.home / "lcm.db"


def a_relative_path(two):
    two.chdir(two.tmp)
    return _both_use(two, two.file.name)


def a_relative_path_into_the_other_home(two):
    two.chdir(two.b)
    two.file = two.b / "lcm.db"
    return _both_use(two, "lcm.db")


def a_link_to_the_other_homes_file(two):
    for home in (two.b, two.home):
        _write(two.b / "lcm.db", home)
    (two.home / "lcm.db").symlink_to(two.b / "lcm.db")
    return two.b / "lcm.db"


def an_archive_that_is_a_link(two):
    """``lcm.db`` is this home's own; the messages moved out of it are in the other home's file."""
    _write(two.home / "lcm.db", two.b)
    two.chats.move("a")
    (two.home / "lcm-archive.db").rename(two.b / "lcm-archive.db")
    (two.home / "lcm-archive.db").symlink_to(two.b / "lcm-archive.db")
    return two.b / "lcm-archive.db"


def an_archive_without_its_lcm_db(two):
    file = two.tmp / "lcm.db"
    two.env(file)
    _write(two.home / "lcm.db", two.b)
    two.chats.move("a")
    (two.home / "lcm.db").unlink()
    (two.home / "lcm-archive.db").rename(two.tmp / "lcm-archive.db")
    return two.tmp / "lcm-archive.db"


def a_link_that_is_relative_and_goes_over_another(two):
    file = _both_use(two)
    two.env("")
    (two.tmp / "hop.db").symlink_to(two.file.name)
    (two.home / "lcm.db").symlink_to(two.tmp / "hop.db")
    return file


SHARED = [two_homes_on_one_file, a_renamed_home, a_copy_on_a_disk_that_is_not_mounted, its_env_is_a_directory,
          this_homes_env_is_a_directory, a_relative_path, a_relative_path_into_the_other_home,
          a_link_to_the_other_homes_file, a_link_that_is_relative_and_goes_over_another, an_archive_that_is_a_link,
          an_archive_without_its_lcm_db]


@pytest.mark.parametrize("case", SHARED, ids=lambda case: case.__name__)
def test_a_delete_leaves_the_other_homes_chat(two, monkeypatch, case):
    file = case(two)
    two.chats.delete("a")
    monkeypatch.setattr(session_retention, "CONTEXT_FORGET_CONFIRM_S", 0)
    for _ in range(3):
        housekeeping_settled_results()
    assert "of b" in _said(file, "archived_messages" if file.name == "lcm-archive.db" else "messages")


def test_a_delete_in_a_copy_of_this_home_leaves_this_homes_chat(chats, tmp_path):
    """The copy is not under ``profiles/``, so its store cannot be bound: this home's was used."""
    chats.say("a", "of this home")
    copy = tmp_path / "copy"
    _chat(copy)
    _write(copy / "lcm.db", copy)
    with open_persistence(profile_scope(home=copy)) as store:
        removed = store.sessions.delete("a", media_root=str(copy / "media"))
        session_retention.after_sessions_removed(store, copy, removed, reason="delete")
    assert chats.rows("a") == 1 and _said(copy / "lcm.db") == []


def _noted(caplog):
    return [record.getMessage() for record in caplog.records if "LCM deletes nothing from" in record.getMessage()]


def test_the_log_says_once_that_the_chat_stays(two, caplog):
    caplog.set_level(logging.INFO, logger="plugins.context_engine.lcm")
    file = two_homes_on_one_file(two)
    two.chats.store.state_meta.set(session_retention.CONTEXT_SWEEP, json.dumps({"began": time.time()}))  # it logs its own
    two.chats.delete("a")
    for _ in range(3):
        housekeeping_settled_results()
    assert len(said := _noted(caplog)) == 1 and str(file) in said[0]
    assert not two.chats.store.maintenance.context_forget_due() and two.chats.text_left() is None


def test_the_weekly_look_leaves_a_shared_store(two):
    file = two_homes_on_one_file(two)
    assert lcm.held_sessions({"a"}, str(two.home)) == set()
    two.chats.delete("a")
    two.chats.store.state_meta.set(session_retention.CONTEXT_SWEEP, json.dumps({"began": 0.0}))
    for _ in range(3):
        housekeeping_settled_results()
    assert two.chats.store.maintenance.deleted_chats() == ("a",) and _said(file) == sorted(["of b", f"of {two.home.name}"])
    assert json.loads(two.chats.store.state_meta.get(session_retention.CONTEXT_SWEEP))["began"] > 0


@pytest.mark.parametrize("layout", ["unset", "set to the default place", "the home is behind a link"])
def test_the_own_store_is_cleared(chats, monkeypatch, tmp_path, layout):
    chats.summarize("a", "of a", chats.say("a", "the walrus"))
    chats.move("a")
    chats.say("a", "the walrus again")
    chats.say("b", "the heron")
    if layout == "set to the default place":
        monkeypatch.setenv("LCM_DATABASE_PATH", str(chats.home / "lcm.db"))
    elif layout == "the home is behind a link":
        (tmp_path / "alias").symlink_to(chats.home)
        monkeypatch.setenv("LCM_DATABASE_PATH", str(tmp_path / "alias" / "lcm.db"))
    chats.delete("a")
    assert chats.rows("a") == 0 and chats.summaries() == set() and chats.moved() == {} and chats.rows("b") == 1


# -- the other paths that delete

def _engine(two, **config):
    engine = LCMEngine(config=LCMConfig(database_path=str(two.file), **config), hermes_home=str(two.home))
    two.chats.engine = engine
    return engine


@pytest.mark.parametrize("retain, goes_on", [(0, set()), (2, {"high"}), (-1, {"high", "low"})])
def test_new_leaves_the_lower_summaries_with_the_old_chat(two, retain, goes_on):
    """The new chat starts with the summaries it gets in an own store, and no others."""
    engine = _engine(two, new_session_retain_depth=retain)
    engine.on_session_start("old", platform="cli", context_length=200_000)
    low = two.chats.summarize("old", "low", two.chats.say("old", "x"))
    two.chats.summarize("old", "high", [low], "nodes", depth=2)
    engine.on_session_reset()
    engine.on_session_start("new", platform="cli", context_length=200_000)
    engine.carry_over_new_session_context("old", "new")
    assert {node.summary for node in engine._dag.get_session_nodes("new")} == goes_on
    assert two.chats.summaries() == {"high", "low"}
    engine.shutdown()


@pytest.mark.parametrize("command", ["doctor clean apply", "doctor clean lifecycle apply"])
def test_a_clean_up_by_pattern_is_refused_on_a_shared_store(two, command):
    engine = _engine(two, doctor_clean_apply_enabled=True, ignore_session_patterns=["cron*"])
    two.chats.say("cron_1", "of b")
    engine._lifecycle.bind_session("empty")
    said = handle_lcm_command(command, engine)
    assert "status: denied" in said and str(two.file) in said and two.chats.rows("cron_1") == 1
    assert engine._lifecycle.row_count() == 1
    engine.shutdown()


def test_an_open_store_stays_the_file_it_was_opened_as(two):
    """``/resume`` changes the working directory, and a relative path then names this home's own file."""
    two.chdir(two.b)
    two.file = Path("lcm.db")
    engine = _engine(two, new_session_retain_depth=0, doctor_clean_apply_enabled=True)
    engine.on_session_start("old", platform="cli", context_length=200_000)
    two.chats.summarize("old", "low", two.chats.say("old", "x"))
    two.chdir(two.home)
    engine.on_session_reset()
    assert two.chats.summaries() == {"low"} and "status: denied" in handle_lcm_command("doctor clean apply", engine)
    engine.shutdown()


@pytest.mark.parametrize("own", [True, False])
def test_the_rows_of_chats_without_messages_are_pruned_in_an_own_store_only(chats, tmp_path, own):
    path = chats.home / "lcm.db" if own else tmp_path / "shared.db"
    engine = LCMEngine(config=LCMConfig(database_path=str(path), empty_lifecycle_gc_threshold=0, empty_lifecycle_gc_max_age_hours=0),
                       hermes_home=str(chats.home))
    engine._lifecycle.bind_session("empty")
    engine.on_session_start("now", platform="cli", context_length=200_000)
    assert engine._lifecycle.row_count() == (1 if own else 2)
    engine.shutdown()


def test_deleting_a_profile_removes_its_link_and_not_the_file(two):
    _write(two.file, two.home)
    (two.b / "lcm.db").symlink_to(two.file)
    profiles._rmtree_with_retry(two.b, None)
    assert not two.b.exists() and _said(two.file) == [f"of {two.home.name}"]


# -- no delete goes round the decision

#: These delete the messages, summaries or lifecycle rows of a chat and leave the question to whoever calls them.
CALLER_ASKS = {"_delete_clean_candidates_atomically", "delete_messages_in_steps", "delete_node_batch", "_delete_nodes_batched",
               "delete_session_nodes", "delete_below_depth", "forget", "_forget_moved", "_forget_in_store",
               "prune_empty_sessions"}
#: No delete by a user: a session that comes from another computer takes the place of its old copy. Not guarded.
IMPORT = {"import_session_tree", "_import_lifecycle"}
#: Upstream's, called by nothing here; a caller has to ask.
UNUSED = {"delete_session_messages", "delete_safe_rows_for_sessions"}
#: What LCM derives from those rows, its bookkeeping, and temporary tables. Any other table counts.
NOT_A_CHATS_ROWS = re.compile(r"metadata$|temp\.|lcm_(deleted|gone)_|lcm_(embedding|chunk|rollup|query|trajectory|assertion)|"
                              r"\{(_[A-Z_]+_TABLE|lifecycle_scope|quoted)\}$")


def _delete_without_asking(source):
    """The functions that delete a chat's rows, or call one of those above, and ask neither ``is_own_store`` nor the one
    that asks it for ``doctor clean``."""
    found, tree = set(), ast.parse(source)
    units = [tree, *(node for node in ast.walk(tree) if isinstance(node, ast.ClassDef))]
    for function in (node for unit in units for node in unit.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))):
        code = ast.unparse(function)
        uses = {getattr(node, "id", getattr(node, "attr", None)) for node in ast.walk(function)}
        tables = [table for table in re.findall(r"DELETE\s+FROM\s+([\w.{}]+)", code) if not NOT_A_CHATS_ROWS.match(table)]
        if (tables or uses & (CALLER_ASKS | UNUSED)) and not uses & {"is_own_store", "_clean_denied"}:
            found.add(function.name)
    return found


def test_every_delete_of_a_chats_rows_asks_whose_the_store_is():
    names = subprocess.run(["git", "grep", "-lE", r"context_engine[./]lcm|context_engine import lcm", "--", "*.py", ":!tests"],
                           cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    files = {ROOT / name for name in names} | set((ROOT / "plugins/context_engine/lcm").glob("*.py"))
    found = set().union(*(_delete_without_asking(file.read_text(encoding="utf-8")) for file in files))
    assert found == CALLER_ASKS | UNUSED | IMPORT


@pytest.mark.parametrize("new", ["conn.execute('DELETE FROM messages WHERE session_id = ?', ('a',))", "conn.execute(f'DELETE FROM {table}')",
                                 "conn.execute('DELETE FROM a_new_table')", "engine._dag.delete_session_nodes('a')"])
def test_a_new_delete_that_does_not_ask_is_found(new):
    assert _delete_without_asking(f"def purge(conn, engine, table):\n    {new}") == {"purge"}
    assert not _delete_without_asking(f"def purge(conn, engine, table):\n    if is_own_store('lcm.db', 'home'):\n        {new}")
