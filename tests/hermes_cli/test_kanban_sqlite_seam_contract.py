"""SQLite record-store seam + per-board backend setting (kanban store slice 1, S1-B).

``test_sqlite_seam_contract`` is the card's one proving test. It checks, on real
isolated homes, the real config loader and real opened board handles:

1. the setting ``kanban.backend.boards.<slug>`` is read only from the board
   owner's ``kanban_home()/config.yaml``: a named built value is ``set``; a
   missing, malformed, wrong-typed, unknown, typo'd, unbuilt, default-wide,
   profile-only or unreadable entry resolves to ``hermes`` with its status,
   and resolving opens no board, writes no file and imports no network module;
   ``kanban.backend.boards.<slug>`` is a recognised config key, a default-wide
   key is not;
2. ``kanban_db.SqliteRecordStore`` has exactly the audited ``record`` callees
   as methods, each forwarding the caller's handle and its exact arguments to
   the LIVE module attribute (a monkeypatch made after construction is the one
   called), returning its value and raising its exception;
3. a card lifecycle driven through the store and the same lifecycle driven by
   direct ``kanban_db.<fn>(conn, ...)`` calls on a second fresh board issue the
   same SQL statements in the same order, leave the same transaction state and
   commit the same rows, and the store opens no connection of its own; the
   worker tools' ``_board`` hook still yields ``(kb, conn)`` the store wraps;
4. a CLI verb run with the setting written imports exactly what it imports
   with it absent, never imports the setting module and prints the same output.
"""

from __future__ import annotations

import ast
import importlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from tests.hermes_cli import kanban_callsite_census as census
from tests.hermes_cli import kanban_public_oracle as oracle

REPO = Path(__file__).resolve().parents[2]
SETTING_MODULE = "hermes_cli.kanban_backend_setting"
NETWORK_MODULE_PREFIXES = ("http", "urllib", "requests", "httpx", "aiohttp", "ssl", "websocket", "gql")

# (case, board-home kanban section or raw text, profile-own kanban section, board, status, requested)
SETTING_CASES = (
    ("named", {"backend": {"boards": {"alpha": "hermes"}}}, None, "alpha", "set", "hermes"),
    ("named_slug_normalised", {"backend": {"boards": {"alpha": "hermes"}}}, None, "  ALPHA ", "set", "hermes"),
    ("named_other_board", {"backend": {"boards": {"beta": "hermes"}}}, None, "alpha", "missing", None),
    ("default_board_named", {"backend": {"boards": {"default": "hermes"}}}, None, None, "set", "hermes"),
    ("missing_file", None, None, "alpha", "missing", None),
    ("missing_key", {"max_spawn": 4}, None, "alpha", "missing", None),
    ("missing_boards", {"backend": {}}, None, "alpha", "missing", None),
    ("malformed_list", {"backend": ["hermes"]}, None, "alpha", "malformed", ["hermes"]),
    ("malformed_null", {"backend": None}, None, "alpha", "malformed", None),
    ("typo_subkey", {"backend": {"board": {"alpha": "hermes"}}}, None, "alpha", "malformed", None),
    ("typo_beside_named", {"backend": {"boards": {"alpha": "hermes"}, "bords": {}}}, None, "alpha",
     "malformed", None),
    ("wrong_type_boards", {"backend": {"boards": ["alpha"]}}, None, "alpha", "wrong_type", ["alpha"]),
    ("wrong_type_int", {"backend": {"boards": {"alpha": 1}}}, None, "alpha", "wrong_type", 1),
    ("wrong_type_bool", {"backend": {"boards": {"alpha": True}}}, None, "alpha", "wrong_type", True),
    ("wrong_type_null", {"backend": {"boards": {"alpha": None}}}, None, "alpha", "wrong_type", None),
    ("unknown_case_variant", {"backend": {"boards": {"alpha": "Hermes"}}}, None, "alpha", "unknown", "Hermes"),
    ("unknown_padded", {"backend": {"boards": {"alpha": " hermes"}}}, None, "alpha", "unknown", " hermes"),
    ("typo_value", {"backend": {"boards": {"alpha": "velorn"}}}, None, "alpha", "unknown", "velorn"),
    ("env_reference_literal", {"backend": {"boards": {"alpha": "${KANBAN_SEAM_TEST_BACKEND}"}}}, None, "alpha",
     "unknown", "${KANBAN_SEAM_TEST_BACKEND}"),
    ("unbuilt_mirror", {"backend": {"boards": {"alpha": "linear-mirror"}}}, None, "alpha", "unknown",
     "linear-mirror"),
    # linear is built (t_5d679c8f) but resolves to hermes without kanban.linear.boards.<slug>
    ("linear_unconfigured", {"backend": {"boards": {"alpha": "linear"}}}, None, "alpha", "linear_unconfigured",
     "linear"),
    ("default_wide_scalar", {"backend": "hermes"}, None, "alpha", "disallowed_default", "hermes"),
    ("default_wide_scalar_unbuilt", {"backend": "linear-mirror"}, None, "alpha", "disallowed_default",
     "linear-mirror"),
    ("default_wide_key", {"backend": {"default": "hermes"}}, None, "alpha", "disallowed_default", "hermes"),
    ("default_wide_beside_named", {"backend": {"default": "hermes", "boards": {"alpha": "hermes"}}}, None,
     "alpha", "disallowed_default", "hermes"),
    ("profile_only", None, {"backend": {"boards": {"alpha": "hermes"}}}, "alpha", "profile_only", None),
    ("profile_does_not_override_home", {"backend": {"boards": {"alpha": "Hermes"}}},
     {"backend": {"boards": {"alpha": "hermes"}}}, "alpha", "unknown", "Hermes"),
    ("unreadable", "kanban: [unclosed\n", None, "alpha", "unreadable", None),
    ("invalid_board", {"backend": {"boards": {"alpha": "hermes"}}}, None, "Not A Slug!", "invalid_board", None),
)


def _write_section(path: Path, section) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(section, str):
        path.write_text(section, encoding="utf-8")
    elif section is not None:
        path.write_text(yaml.safe_dump({"kanban": section}), encoding="utf-8")


def _tree_state(root: Path) -> dict[str, tuple[int, int]]:
    return {str(p.relative_to(root)): (p.stat().st_size, p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}


def _check_setting_matrix(tmp_path: Path, monkeypatch) -> None:
    from hermes_cli import kanban_backend_setting as kbs
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli.config import DEFAULT_CONFIG, _validate_config_key

    def refuse_open(*_a, **_k):
        raise AssertionError("resolving the backend setting opened a board")

    monkeypatch.setenv("KANBAN_SEAM_TEST_BACKEND", "hermes")  # validated literally, never expanded
    seen = set()
    for case, home_section, profile_section, board, status, requested in SETTING_CASES:
        assert case not in seen
        seen.add(case)
        root = tmp_path / "setting" / case / ".hermes"
        profile_home = root / "profiles" / "worker"
        profile_home.mkdir(parents=True)
        _write_section(root / "config.yaml", home_section)          # the board owner's file
        _write_section(profile_home / "config.yaml", profile_section)  # the profile's own file
        monkeypatch.setenv("HERMES_HOME", str(profile_home))
        monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
        from hermes_cli import kanban_db as kb
        assert kb.kanban_home().resolve() == root.resolve(), case

        before_files = _tree_state(root)
        before_modules = set(sys.modules)
        with monkeypatch.context() as m:
            m.setattr(kbc, "_sqlite_connect", refuse_open)
            m.setattr(sqlite3, "connect", refuse_open)
            got = kbs.resolve_backend(board)
        new_modules = set(sys.modules) - before_modules
        assert got.backend == "hermes", (case, got)
        assert got.status == status, (case, got)
        assert got.requested == requested, (case, got)
        assert _tree_state(root) == before_files, case
        assert not [n for n in new_modules if n.split(".")[0].startswith(NETWORK_MODULE_PREFIXES)], (
            case, sorted(new_modules))
    assert {c[4] for c in SETTING_CASES} == {
        "set", "missing", "malformed", "wrong_type", "unknown", "disallowed_default", "profile_only",
        "unreadable", "invalid_board", "linear_unconfigured"}
    assert kbs.BUILT_BACKENDS == ("hermes", "linear")

    # The root profile's config.yaml IS the board owner's file: its entry is honoured, not "profile only".
    root = tmp_path / "setting" / "root_profile" / ".hermes"
    _write_section(root / "config.yaml", {"backend": {"boards": {"alpha": "hermes"}}})
    monkeypatch.setenv("HERMES_HOME", str(root))
    assert kbs.resolve_backend("alpha").status == "set"

    # config typing: the board-owner key is recognised, default-wide forms are not.
    assert DEFAULT_CONFIG["kanban"]["backend"] == {"boards": {}}
    assert _validate_config_key("kanban.backend.boards.alpha") == (True, None)
    assert _validate_config_key("kanban.backend.default")[0] is False
    assert _validate_config_key("kanban.backend.bords.alpha")[0] is False


def _record_names() -> dict[str, str]:
    """``name -> module`` of every callee the audited census classes ``record``."""
    out = {}
    for full, cls in census.CALLEE_CLASS.items():
        if cls == "record":
            module, _, name = full.rpartition(".")
            assert name not in out, full
            out[name] = module
    return out


def _check_delegation(kb, conn, monkeypatch) -> None:
    import importlib

    store_cls = kb.SqliteRecordStore
    records = _record_names()
    methods = {n for n, v in vars(store_cls).items() if callable(v) and not n.startswith("_")}
    assert methods == set(records), (sorted(methods ^ set(records)))
    assert records["set_asap"] == "hermes_cli.kanban_priority"
    assert {m for n, m in records.items() if n != "set_asap"} == {"hermes_cli.kanban_db"}

    # existing local policy: classified off the record class, never a method
    assert store_cls.LOCAL_POLICY == {"_validate_comment_args", "dedupe_notify_subs"}
    for name in store_cls.LOCAL_POLICY:
        assert census.CALLEE_CLASS[f"hermes_cli.kanban_db.{name}"] in ("local_policy", "local_only")
        assert not hasattr(store_cls, name)

    # return annotations match the delegated function's
    trees = {}
    for name, module in records.items():
        # kanban_db re-exports schedule_task from its split module; look in the module it names first
        homes = [module, getattr(importlib.import_module(module), name).__module__]
        for home in homes:
            path = REPO / (home.replace(".", "/") + ".py")
            tree = trees.setdefault(path, ast.parse(path.read_text(encoding="utf-8")))
            target = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name), None)
            if target is not None:
                break
        assert target is not None, f"{name} is defined in none of {homes}"
        if target.returns is not None:
            assert store_cls.__dict__[name].__annotations__["return"] == ast.unparse(target.returns), name

    # The store itself never touches the handle (no execute, commit, rollback, close, context
    # manager, cursor, attribute read): the delegated function alone does.
    handle = _HandleProbe()
    store = store_cls(handle)
    assert store.conn is handle
    for name, module_name in sorted(records.items()):
        module = importlib.import_module(module_name)
        calls = []
        result = object()

        class Boom(Exception):
            pass

        def recorder(*a, **k):
            calls.append((a, k))
            if k.get("boom"):
                raise Boom
            return result

        with monkeypatch.context() as m:
            m.setattr(module, name, recorder)  # patched AFTER the store was built
            assert getattr(store, name)("arg1", 2, key="v") is result, name
            with pytest.raises(Boom):
                getattr(store, name)(boom=True)
        assert calls == [((handle, "arg1", 2), {"key": "v"}), ((handle,), {"boom": True})], name
        assert handle.touched == [], (name, handle.touched)
    assert kb.SqliteRecordStore(conn).conn is conn


class _HandleProbe:
    """Stands in for the caller's connection; records anything done to it."""

    def __init__(self) -> None:
        object.__setattr__(self, "touched", [])

    def __getattr__(self, name):
        self.touched.append(name)
        raise AttributeError(name)

    def __setattr__(self, name, value):
        self.touched.append(f"set:{name}")

    def __enter__(self):
        self.touched.append("__enter__")
        return self

    def __exit__(self, *exc):
        self.touched.append("__exit__")
        return False


class _Arm:
    """One fresh isolated board, its own handle, every statement it runs recorded."""

    def __init__(self, home: Path, monkeypatch, clock: "oracle.VirtualClock") -> None:
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc

        home.mkdir(parents=True)
        monkeypatch.setenv("HERMES_HOME", str(home))
        self.home = home
        self.norm = oracle.Normalizer(home)
        self.statements: list[str] = []
        self.conn = kbc.connect()
        oracle._pin_sql_clock(self.conn, clock)
        self.conn.set_trace_callback(self.statements.append)
        self.kb = kb

    def take(self) -> list[str]:
        out, self.statements[:] = list(self.statements), []
        return [self.norm.text(s) for s in out]

    def rows(self) -> dict:
        dump = {}
        for t in ("tasks", "task_links", "task_comments", "task_events", "task_runs", "task_status_audit"):
            cur = self.conn.execute(f"SELECT * FROM {t} ORDER BY rowid")
            cols = [d[0] for d in cur.description]
            dump[t] = [self.norm.value(dict(zip(cols, r))) for r in cur.fetchall()]
        return dump


def _lifecycle(call, ids: dict) -> list:
    """Card-record steps; ``call(name, *args, **kwargs)`` runs one record operation."""
    steps = [
        ("create_p", lambda: ids.__setitem__("p", call("create_task", title="parent", assignee="alpha"))),
        ("create_c", lambda: ids.__setitem__("c", call("create_task", title="child", assignee="alpha",
                                                        parents=[ids["p"]]))),
        ("comment", lambda: call("add_comment", ids["c"], "alpha", "a comment")),
        ("edit", lambda: call("edit_task", ids["c"], title="child renamed")),
        ("priority", lambda: call("set_task_priority", ids["c"], 5)),
        ("unlink", lambda: call("unlink_tasks", ids["p"], ids["c"])),
        ("link", lambda: call("link_tasks", ids["p"], ids["c"])),
        ("recompute", lambda: call("recompute_ready")),
        ("block", lambda: call("block_task", ids["p"], kind="needs_input", reason="waiting on a decision")),
        ("unblock", lambda: call("unblock_task", ids["p"])),
        ("get", lambda: call("get_task", ids["c"])),
        ("list", lambda: call("list_tasks")),
        ("comments", lambda: call("list_comments", ids["c"])),
        ("events", lambda: call("list_events", ids["c"])),
        ("parents", lambda: call("parent_ids", ids["c"])),
        ("graph", lambda: call("task_graph_context", ids["c"])),
        ("archive", lambda: call("archive_task", ids["c"])),
    ]
    return steps


def _run_arm(arm: _Arm, via_store: bool, monkeypatch) -> list[dict]:
    from hermes_cli import kanban_db_connect as kbc

    store = arm.kb.SqliteRecordStore(arm.conn) if via_store else None

    def call(name, *a, **k):
        if via_store:
            return getattr(store, name)(*a, **k)
        return getattr(arm.kb, name)(arm.conn, *a, **k)

    def refuse_open(*_a, **_k):
        raise AssertionError("the record store opened a connection")

    ids: dict = {}
    trace = []
    arm.take()
    with monkeypatch.context() as m:
        if via_store:
            m.setattr(kbc, "_sqlite_connect", refuse_open)
        for step, fn in _lifecycle(call, ids):
            try:
                out = fn()
                err = None
            except Exception as exc:  # a refusal is part of the observable contract
                out, err = None, f"{type(exc).__name__}: {exc}"
            trace.append({"step": step, "out": arm.norm.value(_plain(out)), "err": arm.norm.text(err),
                          "sql": arm.take(), "in_transaction": arm.conn.in_transaction})
    return trace


def _plain(v):
    if hasattr(v, "__dataclass_fields__"):
        return {k: _plain(getattr(v, k)) for k in v.__dataclass_fields__}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items()}
    return v


def _check_no_sql_drift(tmp_path: Path, monkeypatch) -> None:
    clock = oracle.VirtualClock(1_800_000_000)
    monkeypatch.setattr(time, "time", clock.time)
    monkeypatch.setattr(time, "time_ns", clock.time_ns)
    direct = _Arm(tmp_path / "arm-direct" / ".hermes", monkeypatch, clock)
    trace_direct = _run_arm(direct, False, monkeypatch)
    rows_direct = direct.rows()
    direct.conn.close()

    clock.now = 1_800_000_000
    store = _Arm(tmp_path / "arm-store" / ".hermes", monkeypatch, clock)
    trace_store = _run_arm(store, True, monkeypatch)
    rows_store = store.rows()

    # the fixture is live: every step ran, wrote or read, and the record changed
    assert all(s["err"] is None for s in trace_direct), [s for s in trace_direct if s["err"]]
    assert all(s["sql"] for s in trace_direct), [s["step"] for s in trace_direct if not s["sql"]]
    assert any(st.startswith("BEGIN") for s in trace_direct for st in s["sql"])
    assert rows_direct["task_comments"] and rows_direct["task_links"]
    for a, b in zip(trace_direct, trace_store):
        assert a == b, f"store diverged from direct calls at step {a['step']}"
    assert len(trace_direct) == len(trace_store)
    assert rows_direct == rows_store

    # the existing worker-tool hook still yields (kb, conn), and the store wraps that handle
    from tools import kanban_tools as kt

    with kt._board("default", verb="show") as (kb, conn):
        tid = kb.list_tasks(conn)[0].id
        assert kb.SqliteRecordStore(conn).get_task(tid) == kb.get_task(conn, tid)
        _check_delegation(kb, conn, monkeypatch)
    store.conn.close()


_IMPORT_PROBE = r"""
import argparse, codecs, contextlib, io, json, sys
# Opening a board reads the host's mount table (sqlite_support._mountinfo_fstype), which decodes a mount path holding
# a space or backslash with this codec. Any process may mount one between the two probes, so load it in both.
codecs.lookup("unicode_escape")
from hermes_cli import kanban as kc
wrap = argparse.ArgumentParser(prog="hermes", add_help=False)
parser = kc.build_parser(wrap.add_subparsers(dest="_top"))
outs = []
for argv in (["--board", "default", "create", "probe card", "--assignee", "alpha", "--session", "probe-s1",
              "--json"], ["--board", "default", "list", "--json"]):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        rc = kc.kanban_command(parser.parse_args(argv))
    outs.append([rc, out.getvalue()])
print(json.dumps({"modules": sorted(sys.modules), "outs": outs}))
"""


def _probe(home: Path, backend) -> dict:
    home.mkdir(parents=True)
    section = {"dispatch_load_gate": {"enabled": False}}
    if backend is not None:
        section["backend"] = backend
    _write_section(home / "config.yaml", section)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home.parent),
        "HERMES_HOME": str(home),
        "PYTHONPATH": str(REPO),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for key in ("TZ", "LANG", "LC_ALL", "SYSTEMROOT", "TMPDIR"):
        if key in os.environ:
            env[key] = os.environ[key]
    proc = subprocess.run([sys.executable, "-c", _IMPORT_PROBE], cwd=str(REPO), env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=600)
    assert proc.returncode == 0, proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _check_verb_path(tmp_path: Path) -> None:
    unset = _probe(tmp_path / "probe-unset" / ".hermes", None)
    named = _probe(tmp_path / "probe-set" / ".hermes",
                   {"boards": {"default": "linear-mirror", "alpha": "hermes"}})
    assert unset["outs"][0][0] == 0 and unset["outs"][1][0] == 0, unset["outs"]
    for probe in (unset, named):
        assert SETTING_MODULE not in probe["modules"]
        assert "hermes_cli.kanban_db" in probe["modules"]
    assert sorted(set(unset["modules"]) ^ set(named["modules"])) == []  # names the modules only one probe loaded
    norm = lambda s: re.sub(r"\b(t_[0-9a-f]{8}|1[0-9]{9}(\.[0-9]+)?)\b", "<v>", s)  # noqa: E731
    assert [[rc, norm(o)] for rc, o in unset["outs"]] == [[rc, norm(o)] for rc, o in named["outs"]]


def test_sqlite_seam_contract(tmp_path, monkeypatch):
    for pin in oracle.KANBAN_PATH_PINS:
        monkeypatch.delenv(pin, raising=False)
    _check_setting_matrix(tmp_path, monkeypatch)
    _check_no_sql_drift(tmp_path, monkeypatch)
    _check_verb_path(tmp_path)
